#!/usr/bin/env bash
# process-crashes.sh
#
# Loops over crash_issues.json, runs Claude Code on each issue,
# and opens a PR when confidence is HIGH or MEDIUM.
#
# Required environment variables (set by action.yml):
#   CRASH_JSON         - Path to crash_issues.json
#   CLAUDE_CODE_OAUTH_TOKEN
#   GH_TOKEN
#   GCP_PROJECT_ID
#   PLATFORM           - ios | android | react-native
#   BUNDLE_ID          - (optional) app bundle ID for Firebase Console deep links
#   PR_LABEL           - label to apply to PRs
#   DEFAULT_BRANCH     - base branch (e.g. main)
#   CLAUDE_TIMEOUT     - seconds before killing claude (default: 300)
#   MIN_CONFIDENCE     - HIGH | MEDIUM | LOW (default: MEDIUM)
#   DRY_RUN            - true | false
#   ALLOW_NEW_FILES    - true | false
#   ACTION_PATH        - path to the action repo (for prompt files)

set -euo pipefail

CRASH_JSON="${CRASH_JSON:-crash_issues.json}"
CLAUDE_TIMEOUT="${CLAUDE_TIMEOUT:-300}"
MIN_CONFIDENCE="${MIN_CONFIDENCE:-MEDIUM}"
DRY_RUN="${DRY_RUN:-false}"
ALLOW_NEW_FILES="${ALLOW_NEW_FILES:-false}"
DEFAULT_BRANCH="${DEFAULT_BRANCH:-main}"
PLATFORM="${PLATFORM:-ios}"
BUNDLE_ID="${BUNDLE_ID:-}"
PR_LABEL="${PR_LABEL:-crashlytics-autofix}"
ACTION_PATH="${ACTION_PATH:-.}"

# Map MIN_CONFIDENCE to numeric threshold
confidence_rank() {
  case "$1" in
    HIGH)   echo 3 ;;
    MEDIUM) echo 2 ;;
    LOW)    echo 1 ;;
    *)      echo 0 ;;
  esac
}
MIN_RANK=$(confidence_rank "$MIN_CONFIDENCE")

# ---------------------------------------------------------------------------
# Validate inputs
# ---------------------------------------------------------------------------

if [ ! -f "$CRASH_JSON" ]; then
  echo "::error::crash_issues.json not found at $CRASH_JSON"
  exit 1
fi

ISSUE_COUNT=$(jq length "$CRASH_JSON")
if [ "$ISSUE_COUNT" -eq 0 ]; then
  echo "No crash issues to process."
  exit 0
fi

echo "Processing ${ISSUE_COUNT} crash issue(s)..."
echo "Min confidence: ${MIN_CONFIDENCE}, Dry run: ${DRY_RUN}"

# ---------------------------------------------------------------------------
# Ensure the PR label exists
# ---------------------------------------------------------------------------

gh label create "$PR_LABEL" \
  --color "b60205" \
  --description "Automated Crashlytics fix via Claude" \
  2>/dev/null || true

# ---------------------------------------------------------------------------
# Assemble the prompt template for this platform
# ---------------------------------------------------------------------------

PROMPTS_DIR="${ACTION_PATH}/scripts/prompts"
BASE_TEMPLATE="${PROMPTS_DIR}/base-template.txt"

case "$PLATFORM" in
  android)       PLATFORM_TEMPLATE="${PROMPTS_DIR}/android-kotlin.txt" ;;
  react-native)  PLATFORM_TEMPLATE="${PROMPTS_DIR}/react-native.txt" ;;
  *)             PLATFORM_TEMPLATE="${PROMPTS_DIR}/ios-swift.txt" ;;
esac

if [ ! -f "$BASE_TEMPLATE" ] || [ ! -f "$PLATFORM_TEMPLATE" ]; then
  echo "::error::Prompt template files not found in ${PROMPTS_DIR}"
  exit 1
fi

# Two-pass substitution:
# Pass 1: replace $BASE_TEMPLATE placeholder in the platform overlay with the base content
# Pass 2: envsubst fills in crash-specific variables
BASE_CONTENT=$(cat "$BASE_TEMPLATE")
COMBINED_TEMPLATE=$(sed "s|\\\$BASE_TEMPLATE|${BASE_CONTENT}|g" "$PLATFORM_TEMPLATE")

# ---------------------------------------------------------------------------
# Dry-run summary table (printed at end)
# ---------------------------------------------------------------------------
DRY_RUN_ROWS=()

# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

git config user.name "github-actions[bot]"
git config user.email "github-actions[bot]@users.noreply.github.com"

for i in $(seq 0 $((ISSUE_COUNT - 1))); do
  ISSUE_ID=$(jq -r ".[$i].id" "$CRASH_JSON")
  ISSUE_TITLE=$(jq -r ".[$i].title // \"unknown crash\"" "$CRASH_JSON")
  ISSUE_SUBTITLE=$(jq -r ".[$i].subtitle // \"\"" "$CRASH_JSON")
  ISSUE_STACK_TRACE=$(jq -r ".[$i].stack_trace // \"\"" "$CRASH_JSON")
  ISSUE_EVENT_COUNT=$(jq -r ".[$i].event_count" "$CRASH_JSON")
  ISSUE_USER_COUNT=$(jq -r ".[$i].user_count" "$CRASH_JSON")
  ISSUE_TYPE=$(jq -r ".[$i].issue_type" "$CRASH_JSON")
  ISSUE_BLAME_FRAME=$(jq -r ".[$i].blame_frame // \"unknown\"" "$CRASH_JSON")

  # Sanitize issue ID for use as a branch name
  SAFE_ID=$(echo "$ISSUE_ID" | tr -cd '[:alnum:]-_')
  BRANCH_NAME="crashlytics-fix/${SAFE_ID}"

  echo ""
  echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
  echo "Issue $((i+1))/${ISSUE_COUNT}: ${ISSUE_TITLE}"
  echo "  ID:     ${ISSUE_ID}"
  echo "  Type:   ${ISSUE_TYPE} | Events: ${ISSUE_EVENT_COUNT} | Users: ${ISSUE_USER_COUNT}"
  echo "  Blame:  ${ISSUE_BLAME_FRAME}"
  echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"

  # Skip if a PR already exists (open, merged, or closed)
  EXISTING_PR=$(gh pr list --head "${BRANCH_NAME}" --state all --json number --jq 'length')
  if [ "$EXISTING_PR" -gt 0 ]; then
    echo "PR already exists for ${BRANCH_NAME} — skipping."
    continue
  fi

  # Create or resume fix branch
  git fetch origin "${BRANCH_NAME}" 2>/dev/null && BRANCH_EXISTS=true || BRANCH_EXISTS=false

  # Ensure we start from a clean DEFAULT_BRANCH
  git checkout "$DEFAULT_BRANCH"

  if [ "$BRANCH_EXISTS" = "true" ]; then
    git checkout -B "${BRANCH_NAME}" "origin/${BRANCH_NAME}"
  else
    # Delete any stale local branch before creating
    git branch -D "${BRANCH_NAME}" 2>/dev/null || true
    git checkout -b "${BRANCH_NAME}"
  fi

  # Expand prompt: fill in crash-specific env vars
  export ISSUE_ID ISSUE_TITLE ISSUE_SUBTITLE ISSUE_TYPE \
         ISSUE_EVENT_COUNT ISSUE_USER_COUNT ISSUE_BLAME_FRAME ISSUE_STACK_TRACE PLATFORM

  EXPANDED_PROMPT=$(echo "$COMBINED_TEMPLATE" | envsubst \
    '$ISSUE_ID $ISSUE_TITLE $ISSUE_SUBTITLE $ISSUE_TYPE $ISSUE_EVENT_COUNT $ISSUE_USER_COUNT $ISSUE_BLAME_FRAME $ISSUE_STACK_TRACE $PLATFORM')

  # Clean up artifacts from any previous iteration
  rm -f /tmp/fix_summary.md /tmp/claude_output.log

  # Run Claude Code
  echo "Running Claude (timeout: ${CLAUDE_TIMEOUT}s)..."
  set +e
  timeout "$CLAUDE_TIMEOUT" claude \
    -p "$EXPANDED_PROMPT" \
    --allowedTools "Read,Glob,Grep,Edit,Write" \
    2>&1 | tee /tmp/claude_output.log
  CLAUDE_EXIT=$?
  set -e

  if [ $CLAUDE_EXIT -eq 124 ]; then
    echo "::warning::Claude timed out after ${CLAUDE_TIMEOUT}s for issue ${ISSUE_ID}"
  fi

  # Parse confidence from /tmp/fix_summary.md
  CONFIDENCE="SKIP"
  if [ -f /tmp/fix_summary.md ]; then
    CONFIDENCE=$(grep -oP '(?<=## Confidence: )(HIGH|MEDIUM|LOW|SKIP)' /tmp/fix_summary.md | head -1 || echo "SKIP")
  else
    LAST_LINES=$(tail -20 /tmp/claude_output.log 2>/dev/null || echo "(no output)")
    echo "::warning::Claude did not produce /tmp/fix_summary.md for ${ISSUE_ID}. Last output:"
    echo "$LAST_LINES"
  fi

  echo "Confidence: ${CONFIDENCE}"

  ISSUE_RANK=$(confidence_rank "$CONFIDENCE")

  # Dry-run: record result and move on
  if [ "$DRY_RUN" = "true" ]; then
    DRY_RUN_ROWS+=("${ISSUE_ID}|${ISSUE_TITLE}|${CONFIDENCE}|${ISSUE_EVENT_COUNT}|${ISSUE_USER_COUNT}")
    git checkout "$DEFAULT_BRANCH"
    git branch -D "${BRANCH_NAME}" 2>/dev/null || true
    continue
  fi

  # Confidence gate
  if [ "$ISSUE_RANK" -lt "$MIN_RANK" ]; then
    echo "Confidence ${CONFIDENCE} is below minimum ${MIN_CONFIDENCE} — skipping PR."
    git checkout "$DEFAULT_BRANCH"
    git branch -D "${BRANCH_NAME}" 2>/dev/null || true
    continue
  fi

  # Stage only modified tracked files (never untracked files by default)
  if [ "$ALLOW_NEW_FILES" = "true" ]; then
    git add -A
    git reset HEAD -- '**/*.log' '.claude/' 'crash_issues.json' 2>/dev/null || true
  else
    # Only stage files git already tracks that Claude modified
    git diff --name-only | xargs -r git add -- 2>/dev/null || true
  fi

  if git diff --staged --quiet; then
    echo "No code changes were staged — skipping PR."
    git checkout "$DEFAULT_BRANCH"
    git branch -D "${BRANCH_NAME}" 2>/dev/null || true
    continue
  fi

  git commit -m "fix(crash): ${ISSUE_TITLE}"

  # Verify branch is ahead of DEFAULT_BRANCH
  git fetch origin "$DEFAULT_BRANCH"
  AHEAD=$(git rev-list --count "origin/${DEFAULT_BRANCH}..HEAD")
  if [ "$AHEAD" -eq 0 ]; then
    echo "Branch is not ahead of ${DEFAULT_BRANCH} — skipping PR."
    git checkout "$DEFAULT_BRANCH"
    git branch -D "${BRANCH_NAME}" 2>/dev/null || true
    continue
  fi

  git push -u origin "${BRANCH_NAME}"

  # Build PR body
  CONFIDENCE_COLOR="yellow"
  case "$CONFIDENCE" in
    HIGH)   CONFIDENCE_COLOR="brightgreen" ;;
    MEDIUM) CONFIDENCE_COLOR="yellow" ;;
    LOW)    CONFIDENCE_COLOR="orange" ;;
  esac
  BADGE_URL="https://img.shields.io/badge/confidence-${CONFIDENCE}-${CONFIDENCE_COLOR}"

  PR_BODY_FILE=$(mktemp)

  {
    echo "## Crashlytics Autofix"
    echo ""
    echo "| Field | Value |"
    echo "|-------|-------|"
    echo "| **Issue ID** | \`${ISSUE_ID}\` |"
    echo "| **Type** | ${ISSUE_TYPE} |"
    echo "| **Platform** | ${PLATFORM} |"
    echo "| **Events** | ${ISSUE_EVENT_COUNT} |"
    echo "| **Users affected** | ${ISSUE_USER_COUNT} |"
    echo "| **Blame frame** | \`${ISSUE_BLAME_FRAME}\` |"
    echo "| **Confidence** | ![confidence](${BADGE_URL}) |"
    echo ""

    if [ -n "$BUNDLE_ID" ] && [ -n "$GCP_PROJECT_ID" ]; then
      FIREBASE_URL="https://console.firebase.google.com/project/${GCP_PROJECT_ID}/crashlytics/app/${PLATFORM}:${BUNDLE_ID}/issues/${ISSUE_ID}"
      echo "[View in Firebase Console →](${FIREBASE_URL})"
      echo ""
    fi

    echo "## Analysis"
    echo ""
    if [ -f /tmp/fix_summary.md ]; then
      cat /tmp/fix_summary.md
    else
      echo "_No analysis summary was produced._"
    fi

    echo ""
    echo "---"
    echo "> ⚠️ AI-generated fix — review carefully before merging."
    echo "> Generated by [crashlytics-autofix](https://github.com/marketplace/actions/crashlytics-autofix)."
  } > "$PR_BODY_FILE"

  gh pr create \
    --title "fix(crash): ${ISSUE_TITLE}" \
    --body-file "$PR_BODY_FILE" \
    --label "$PR_LABEL" \
    --base "$DEFAULT_BRANCH"

  rm -f "$PR_BODY_FILE"

  echo "PR opened for ${ISSUE_TITLE}"

  # Return to DEFAULT_BRANCH for next iteration
  git checkout "$DEFAULT_BRANCH"
  git branch -D "${BRANCH_NAME}" 2>/dev/null || true
done

# ---------------------------------------------------------------------------
# Dry-run summary
# ---------------------------------------------------------------------------

if [ "$DRY_RUN" = "true" ] && [ ${#DRY_RUN_ROWS[@]} -gt 0 ]; then
  echo ""
  echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
  echo "DRY RUN SUMMARY — no PRs were created"
  echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
  printf "%-36s  %-8s  %s\n" "ISSUE ID" "CONFID." "TITLE"
  for row in "${DRY_RUN_ROWS[@]}"; do
    IFS='|' read -r id title confidence events users <<< "$row"
    printf "%-36s  %-8s  %s\n" "$id" "$confidence" "$title"
  done
fi

echo ""
echo "Done."
