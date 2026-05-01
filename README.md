# crashlytics-autofix

A GitHub Action that reads Firebase Crashlytics crashes from BigQuery, uses [Claude Code](https://claude.ai/code) to analyze and fix them, and opens a pull request for each fixable issue — with a confidence level so your team knows how much to trust the fix.

```
Firebase Crashlytics
       │
       │  (BigQuery export)
       ▼
  BigQuery Table
       │
       │  fetch-crashlytics.py
       ▼
 crash_issues.json
       │
       │  claude -p "..."  (Read / Grep / Edit tools)
       ▼
  Code changes + /tmp/fix_summary.md
       │
       │  confidence gate
       ▼
   Pull Request
```

## What it does

Each run (typically daily):

1. **Fetches** the top crashes from your Crashlytics BigQuery export — new issues, high-impact unresolved issues, and regressed issues.
2. **Runs Claude Code** on each crash. Claude reads the relevant source files, traces the execution path, and attempts a fix.
3. **Gates on confidence.** Claude rates its own fix as `HIGH`, `MEDIUM`, `LOW`, or `SKIP`. You set the minimum level required to open a PR.
4. **Opens a PR** per fixable crash with an impact summary, root cause analysis, and a link to the Firebase Console.

## Supported Platforms

| Platform | Stack Trace Source | Status |
|---|---|---|
| iOS (Swift / SwiftUI) | `threads[]` (crashed thread) | Supported |
| Android (Kotlin / Java) | `exceptions[].frames` | Supported |
| React Native | `exceptions[].frames` (native layer) | Supported (with caveats — see below) |
| Flutter | — | Not yet supported |

## Prerequisites

### 1. Enable Crashlytics BigQuery Export

In the [Firebase Console](https://console.firebase.google.com):

1. Open your project → **Crashlytics** → **BigQuery Export**
2. Enable **Export Crashlytics data to BigQuery**
3. Enable **Enable streaming export** (for near-real-time data; otherwise there is a ~24h delay)

Firebase auto-creates the dataset `firebase_crashlytics` in your linked Google Cloud project.

### 2. Create a Google Cloud Service Account

```bash
# Create service account
gcloud iam service-accounts create crashlytics-autofix \
  --display-name "Crashlytics Autofix"

# Grant BigQuery read access
gcloud projects add-iam-policy-binding YOUR_PROJECT_ID \
  --member="serviceAccount:crashlytics-autofix@YOUR_PROJECT_ID.iam.gserviceaccount.com" \
  --role="roles/bigquery.dataViewer"

gcloud projects add-iam-policy-binding YOUR_PROJECT_ID \
  --member="serviceAccount:crashlytics-autofix@YOUR_PROJECT_ID.iam.gserviceaccount.com" \
  --role="roles/bigquery.jobUser"

# Create and download a JSON key
gcloud iam service-accounts keys create key.json \
  --iam-account=crashlytics-autofix@YOUR_PROJECT_ID.iam.gserviceaccount.com
```

### 3. Find your BigQuery table name

The table name is derived from your app's bundle ID / package name with dots replaced by underscores:

| App | Bundle ID | BigQuery Table |
|---|---|---|
| iOS | `com.mycompany.myapp` | `com_mycompany_myapp` |
| Android | `com.mycompany.myapp` | `com_mycompany_myapp` |

You can verify by checking **BigQuery Studio** → your project → `firebase_crashlytics` dataset.

### 4. Get a Claude Code OAuth token

You need a [Claude Code](https://claude.ai/code) subscription. After signing in via the CLI:

```bash
claude auth login
# The token is stored at ~/.claude/credentials.json
cat ~/.claude/credentials.json | jq -r '.claudeAiOauth.accessToken'
```

Store this as a GitHub secret named `CLAUDE_CODE_OAUTH_TOKEN`.

### 5. Add GitHub secrets and variables

In your repo → **Settings** → **Secrets and variables** → **Actions**:

| Name | Type | Value |
|---|---|---|
| `GCP_SA_KEY` | Secret | Contents of `key.json` |
| `CLAUDE_CODE_OAUTH_TOKEN` | Secret | Claude Code OAuth token |
| `BIGQUERY_TABLE` | Variable | Your BigQuery table name |
| `BUNDLE_ID` | Variable | (Optional) Your app bundle ID |

> The Google Cloud project ID is extracted automatically from `GCP_SA_KEY` — no separate variable needed.

## Setup

Copy [`examples/workflow.yml`](examples/workflow.yml) to `.github/workflows/crashlytics-autofix.yml` in your repo and adjust the inputs:

```yaml
- uses: your-org/crashlytics-autofix@v1
  with:
    bigquery_table:       ${{ vars.BIGQUERY_TABLE }}
    gcp_credentials_json: ${{ secrets.GCP_SA_KEY }}   # project_id extracted automatically
    claude_token:         ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
    github_token:         ${{ secrets.GITHUB_TOKEN }}
    platform:             ios
```

> **Important:** The checkout step must use `fetch-depth: 0`:
> ```yaml
> - uses: actions/checkout@v4
>   with:
>     fetch-depth: 0
> ```

## Inputs

| Input | Required | Default | Description |
|---|---|---|---|
| `bigquery_table` | Yes | — | BigQuery table name (e.g. `com_myapp_ios`) |
| `gcp_credentials_json` | Yes | — | Service account credentials JSON — `project_id` is extracted automatically |
| `claude_token` | Yes | — | Claude Code OAuth token |
| `github_token` | Yes | — | GitHub token (`secrets.GITHUB_TOKEN`) |
| `bigquery_dataset` | No | `firebase_crashlytics` | BigQuery dataset name |
| `platform` | No | `ios` | `ios` \| `android` \| `react-native` |
| `bundle_id` | No | `""` | App bundle ID — enables Firebase Console deep links in PRs |
| `lookback_hours` | No | `24` | Hours to look back for new/regressed crashes |
| `max_issues` | No | `5` | Max issues to process per run |
| `min_confidence` | No | `MEDIUM` | Minimum confidence to open a PR: `HIGH` \| `MEDIUM` \| `LOW` |
| `default_branch` | No | `main` | Base branch for fix branches and PRs |
| `pr_label` | No | `crashlytics-autofix` | Label applied to generated PRs |
| `claude_timeout` | No | `300` | Seconds before killing the Claude CLI per issue |
| `dry_run` | No | `false` | Analyse crashes and print results but do not open PRs |
| `allow_new_files` | No | `false` | Allow Claude to create new source files |

## Confidence Levels

Claude rates each fix before a PR is opened:

| Level | Meaning | Default behaviour |
|---|---|---|
| `HIGH` | Exact crash site found, root cause clear, fix unambiguous | PR opened |
| `MEDIUM` | Likely cause understood, fix may have edge cases | PR opened |
| `LOW` | Cannot confidently identify root cause | Skipped (no PR) |
| `SKIP` | Third-party crash, requires runtime data, no source available | Skipped (no PR) |

Set `min_confidence: HIGH` for a more conservative setup. `LOW` is not recommended for production repos.

## Cost Estimates

**BigQuery:** Each run executes three queries. With partition pruning on `event_timestamp`, typical cost is $0.01–$0.10 per run depending on table size. The `all_first_seen` CTE in the new-crashes query performs a full table scan — set `lookback_hours` appropriately to keep the result set small.

**Claude Code:** Each crash issue requires one Claude Code session. Sessions typically consume 5,000–50,000 tokens depending on codebase size and how many files Claude reads. At current Claude pricing, expect $0.05–$0.50 per issue.

**Total per daily run (5 issues):** roughly $0.25–$2.60.

## React Native Limitations

React Native stack traces contain both native (ObjC/Java/C++) and JavaScript frames. JavaScript frames reference compiled bundle locations rather than source files. Since source maps are typically not committed to the repo:

- Claude can fix crashes that originate in native modules (`.m`, `.java`, `.kt` files)
- Crashes originating in JavaScript will receive `Confidence: SKIP` with an explanation
- To fix JS-layer crashes, you would need to commit source maps to the repo (not recommended)

## Security

- The action runs entirely within your GitHub Actions runner — no code or crash data is sent to external services other than the Anthropic API (via the Claude Code CLI).
- Claude is given `Read`, `Glob`, `Grep`, `Edit`, and `Write` tool access to your repo. It cannot run arbitrary shell commands.
- PRs are opened against a `crashlytics-fix/*` branch. They require human review and approval before merging.
- Service account credentials are used only to query BigQuery and are never written to disk by this action.

## Troubleshooting

**`error_type` / `is_fatal` column not found**

The action auto-detects which column your Crashlytics export uses. If detection fails, it falls back to `error_type = 'FATAL'`. Check the action logs for `Fatality SQL:` to see which path was taken.

**`/tmp/fix_summary.md` not produced**

Claude timed out or encountered an error. The action emits a `::warning::` annotation with the last 20 lines of Claude's output. Increase `claude_timeout` or check if the codebase is too large for Claude to traverse within the timeout.

**`actions/checkout` fetch-depth error**

Ensure your checkout step includes `fetch-depth: 0`. Without it, `git rev-list` cannot compare the fix branch with the remote default branch, causing the PR step to be skipped.

**BigQuery permission denied**

Verify the service account has both `roles/bigquery.dataViewer` and `roles/bigquery.jobUser`. The `dataViewer` role alone is insufficient — `jobUser` is required to run queries.

**PR label creation fails**

The action creates the label automatically if it doesn't exist. If label creation fails (e.g. due to GitHub token permissions), the PR is still created without a label. Check that your `github_token` has `pull-requests: write`.

## Contributing

To add support for a new platform:

1. Add a prompt overlay at `scripts/prompts/<platform>.txt` following the pattern of existing overlays. The file must end with `$BASE_TEMPLATE`.
2. Add a case for the new platform in `scripts/process-crashes.sh` (`PLATFORM_TEMPLATE` selection).
3. Add the platform's stack trace SQL to `get_stack_trace_sql()` in `scripts/fetch-crashlytics.py`.
4. Update the `platform` input description in `action.yml` and this README.

## License

MIT
