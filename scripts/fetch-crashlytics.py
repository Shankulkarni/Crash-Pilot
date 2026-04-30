#!/usr/bin/env python3
"""
Fetch Firebase Crashlytics crash issues via BigQuery export.

Prerequisites:
  - Enable "Export Crashlytics data to BigQuery" in Firebase Console
  - Enable streaming export for near-real-time data
  - BigQuery dataset: firebase_crashlytics (auto-created by Firebase)
  - Service account needs: bigquery.dataViewer + bigquery.jobUser

Environment variables (required):
  GCP_PROJECT_ID    - Google Cloud project ID
  BIGQUERY_TABLE    - BigQuery table name (e.g. com_myapp_ios, com_myapp_android)

Environment variables (optional):
  BIGQUERY_DATASET  - BigQuery dataset name (default: firebase_crashlytics)
  PLATFORM          - App platform: ios | android | react-native (default: ios)
  LOOKBACK_HOURS    - Hours to look back for crashes (default: 24)
  MAX_ISSUES        - Maximum issues to return per category (default: 5)
"""

import json
import os
import sys

from google.cloud import bigquery


def require_env(name):
    value = os.environ.get(name)
    if not value:
        print(f"Error: required environment variable {name} is not set.", file=sys.stderr)
        sys.exit(1)
    return value


GCP_PROJECT_ID = require_env("GCP_PROJECT_ID")
BIGQUERY_TABLE = require_env("BIGQUERY_TABLE")
BIGQUERY_DATASET = os.environ.get("BIGQUERY_DATASET", "firebase_crashlytics")
PLATFORM = os.environ.get("PLATFORM", "ios").lower()
LOOKBACK_HOURS = int(os.environ.get("LOOKBACK_HOURS", "24"))
MAX_ISSUES = int(os.environ.get("MAX_ISSUES", "5"))

if MAX_ISSUES > 20:
    print(
        f"Warning: MAX_ISSUES={MAX_ISSUES} may result in high BigQuery costs. Consider <= 20.",
        file=sys.stderr,
    )

FULL_TABLE = f"`{GCP_PROJECT_ID}.{BIGQUERY_DATASET}.{BIGQUERY_TABLE}`"


# ---------------------------------------------------------------------------
# Schema detection
# ---------------------------------------------------------------------------

def detect_fatality_filter(client):
    """
    Crashlytics BigQuery schema has varied over export versions.
    Older exports use error_type STRING = 'FATAL'.
    Newer exports use is_fatal BOOL = TRUE.
    Detect which column exists and return the correct SQL filter fragment.
    """
    sql = f"""
        SELECT column_name
        FROM `{GCP_PROJECT_ID}.{BIGQUERY_DATASET}`.INFORMATION_SCHEMA.COLUMNS
        WHERE table_name = '{BIGQUERY_TABLE}'
          AND column_name IN ('error_type', 'is_fatal')
    """
    try:
        rows = list(client.query(sql, timeout=30).result())
        columns = {row["column_name"] for row in rows}
        if "is_fatal" in columns:
            return "is_fatal = TRUE"
        if "error_type" in columns:
            return "error_type = 'FATAL'"
        print(
            "Warning: could not detect fatality column. Falling back to error_type = 'FATAL'.",
            file=sys.stderr,
        )
        return "error_type = 'FATAL'"
    except Exception as e:
        print(f"Warning: schema detection failed ({e}). Falling back to error_type = 'FATAL'.", file=sys.stderr)
        return "error_type = 'FATAL'"


# ---------------------------------------------------------------------------
# Stack trace SQL fragment — differs by platform
# ---------------------------------------------------------------------------

def get_stack_trace_sql():
    """
    Returns the SQL expression that produces a newline-joined stack trace string.

    iOS:               stack lives in threads[], crashed thread frames
    Android / RN:      stack lives in exceptions[0].frames
    """
    if PLATFORM == "ios":
        return """
            ARRAY_TO_STRING(
              ARRAY(
                SELECT CONCAT(
                  COALESCE(frame.file, '<unknown>'), ':',
                  COALESCE(CAST(frame.line AS STRING), '?'), ' ',
                  COALESCE(frame.symbol, '<unknown>')
                )
                FROM UNNEST(threads) AS thread
                CROSS JOIN UNNEST(thread.frames) AS frame
                WHERE thread.crashed = TRUE
                ORDER BY frame.offset
                LIMIT 30
              ), '\\n'
            )
        """
    else:
        # Android + React Native: primary stack is in exceptions array
        return """
            ARRAY_TO_STRING(
              ARRAY(
                SELECT CONCAT(
                  COALESCE(frame.file, '<unknown>'), ':',
                  COALESCE(CAST(frame.line AS STRING), '?'), ' ',
                  COALESCE(frame.symbol, '<unknown>')
                )
                FROM UNNEST(exceptions) AS exc
                CROSS JOIN UNNEST(exc.frames) AS frame
                ORDER BY frame.offset
                LIMIT 30
              ), '\\n'
            )
        """


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

def query_new_crashes(client, fatality_filter):
    """
    Crashes whose first-ever event falls within LOOKBACK_HOURS.

    Uses a CTE to compute MIN(event_timestamp) per issue_id in a single scan,
    then joins — avoids the correlated NOT EXISTS anti-pattern that causes O(n^2) scans.
    """
    stack_sql = get_stack_trace_sql()
    sql = f"""
    WITH all_first_seen AS (
      SELECT
        issue_id,
        MIN(event_timestamp) AS first_seen
      FROM {FULL_TABLE}
      GROUP BY issue_id
    ),
    new_issue_ids AS (
      SELECT issue_id
      FROM all_first_seen
      WHERE first_seen >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {LOOKBACK_HOURS} HOUR)
    ),
    crash_events AS (
      SELECT
        e.issue_id,
        e.event_timestamp,
        e.blame_frame.file    AS blame_file,
        e.blame_frame.symbol  AS blame_symbol,
        e.blame_frame.line    AS blame_line,
        e.installation_uuid,
        {stack_sql} AS stack_trace
      FROM {FULL_TABLE} e
      INNER JOIN new_issue_ids n ON e.issue_id = n.issue_id
      WHERE
        e.event_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {LOOKBACK_HOURS} HOUR)
        AND {fatality_filter}
    )
    SELECT
      issue_id                                                          AS id,
      ANY_VALUE(blame_symbol)                                           AS title,
      ANY_VALUE(CONCAT(
        COALESCE(blame_file, ''), ':', COALESCE(CAST(blame_line AS STRING), '?')
      ))                                                                AS subtitle,
      ANY_VALUE(stack_trace)                                            AS stack_trace,
      COUNT(*)                                                          AS event_count,
      COUNT(DISTINCT installation_uuid)                                 AS user_count,
      'new'                                                             AS issue_type,
      MIN(event_timestamp)                                              AS first_seen,
      MAX(event_timestamp)                                              AS last_seen,
      ANY_VALUE(CONCAT(
        COALESCE(blame_file, ''), ':', COALESCE(CAST(blame_line AS STRING), '?'),
        ' ', COALESCE(blame_symbol, '')
      ))                                                                AS blame_frame
    FROM crash_events
    GROUP BY issue_id
    ORDER BY event_count DESC
    LIMIT {MAX_ISSUES}
    """
    return run_query(client, sql, "new crashes")


def query_top_unresolved(client, fatality_filter):
    """Highest-impact crashes still occurring in the last 7 days."""
    stack_sql = get_stack_trace_sql()
    sql = f"""
    WITH crash_events AS (
      SELECT
        issue_id,
        event_timestamp,
        blame_frame.file    AS blame_file,
        blame_frame.symbol  AS blame_symbol,
        blame_frame.line    AS blame_line,
        installation_uuid,
        {stack_sql} AS stack_trace
      FROM {FULL_TABLE}
      WHERE
        event_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 168 HOUR)
        AND {fatality_filter}
    )
    SELECT
      issue_id                                                          AS id,
      ANY_VALUE(blame_symbol)                                           AS title,
      ANY_VALUE(CONCAT(
        COALESCE(blame_file, ''), ':', COALESCE(CAST(blame_line AS STRING), '?')
      ))                                                                AS subtitle,
      ANY_VALUE(stack_trace)                                            AS stack_trace,
      COUNT(*)                                                          AS event_count,
      COUNT(DISTINCT installation_uuid)                                 AS user_count,
      'top_unresolved'                                                  AS issue_type,
      MIN(event_timestamp)                                              AS first_seen,
      MAX(event_timestamp)                                              AS last_seen,
      ANY_VALUE(CONCAT(
        COALESCE(blame_file, ''), ':', COALESCE(CAST(blame_line AS STRING), '?'),
        ' ', COALESCE(blame_symbol, '')
      ))                                                                AS blame_frame
    FROM crash_events
    GROUP BY issue_id
    ORDER BY event_count DESC
    LIMIT {MAX_ISSUES}
    """
    return run_query(client, sql, "top unresolved crashes")


def query_regressed(client, fatality_filter):
    """
    Crashes that had no events for 7+ days but reappeared in the last LOOKBACK_HOURS.

    Uses CTEs to identify:
      recent           - issue_ids with events in the last LOOKBACK_HOURS
      previously_silent - issue_ids whose last event before LOOKBACK_HOURS was > 7 days ago
    The intersection is the regressed set.
    """
    stack_sql = get_stack_trace_sql()
    sql = f"""
    WITH recent AS (
      SELECT DISTINCT issue_id
      FROM {FULL_TABLE}
      WHERE
        event_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {LOOKBACK_HOURS} HOUR)
        AND {fatality_filter}
    ),
    previously_silent AS (
      SELECT issue_id
      FROM {FULL_TABLE}
      WHERE
        event_timestamp BETWEEN
          TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 336 HOUR)
          AND TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {LOOKBACK_HOURS} HOUR)
        AND {fatality_filter}
      GROUP BY issue_id
      HAVING MAX(event_timestamp) < TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 168 HOUR)
    ),
    regressed_events AS (
      SELECT
        e.issue_id,
        e.event_timestamp,
        e.blame_frame.file    AS blame_file,
        e.blame_frame.symbol  AS blame_symbol,
        e.blame_frame.line    AS blame_line,
        e.installation_uuid,
        {stack_sql} AS stack_trace
      FROM {FULL_TABLE} e
      INNER JOIN recent r            ON e.issue_id = r.issue_id
      INNER JOIN previously_silent p ON e.issue_id = p.issue_id
      WHERE
        e.event_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL {LOOKBACK_HOURS} HOUR)
        AND {fatality_filter}
    )
    SELECT
      issue_id                                                          AS id,
      ANY_VALUE(blame_symbol)                                           AS title,
      ANY_VALUE(CONCAT(
        COALESCE(blame_file, ''), ':', COALESCE(CAST(blame_line AS STRING), '?')
      ))                                                                AS subtitle,
      ANY_VALUE(stack_trace)                                            AS stack_trace,
      COUNT(*)                                                          AS event_count,
      COUNT(DISTINCT installation_uuid)                                 AS user_count,
      'regressed'                                                       AS issue_type,
      MIN(event_timestamp)                                              AS first_seen,
      MAX(event_timestamp)                                              AS last_seen,
      ANY_VALUE(CONCAT(
        COALESCE(blame_file, ''), ':', COALESCE(CAST(blame_line AS STRING), '?'),
        ' ', COALESCE(blame_symbol, '')
      ))                                                                AS blame_frame
    FROM regressed_events
    GROUP BY issue_id
    ORDER BY event_count DESC
    LIMIT {MAX_ISSUES}
    """
    return run_query(client, sql, "regressed crashes")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def run_query(client, sql, label):
    """Execute a BigQuery query and return results as a list of dicts."""
    print(f"Querying {label}...")
    try:
        job = client.query(sql, timeout=120)
        rows = list(job.result())
        print(f"  Found {len(rows)} {label}")
        return [serialize_row(row) for row in rows]
    except Exception as e:
        print(f"  Error querying {label}: {e}", file=sys.stderr)
        raise


def serialize_row(row):
    """Convert a BigQuery Row to a JSON-serializable dict, injecting the platform field."""
    result = dict(row)
    for key, value in result.items():
        if hasattr(value, "isoformat"):
            result[key] = value.isoformat()
    result["platform"] = PLATFORM
    return result


# Deduplication priority: new > regressed > top_unresolved
ISSUE_TYPE_PRIORITY = {"new": 0, "regressed": 1, "top_unresolved": 2}


def deduplicate(all_issues):
    """
    Deduplicate by issue_id. When the same issue appears in multiple categories,
    keep the higher-priority type. Within the same priority, keep the higher event_count.
    Final list is sorted by event_count descending, capped at MAX_ISSUES.
    """
    seen = {}
    for issue in all_issues:
        issue_id = issue["id"]
        if issue_id not in seen:
            seen[issue_id] = issue
            continue
        existing_priority = ISSUE_TYPE_PRIORITY.get(seen[issue_id]["issue_type"], 99)
        current_priority = ISSUE_TYPE_PRIORITY.get(issue["issue_type"], 99)
        if current_priority < existing_priority:
            seen[issue_id] = issue
        elif current_priority == existing_priority and issue["event_count"] > seen[issue_id]["event_count"]:
            seen[issue_id] = issue
    return sorted(seen.values(), key=lambda x: x["event_count"], reverse=True)[:MAX_ISSUES]


def write_output(issues):
    """Write crash_issues.json and emit issue_count to GITHUB_OUTPUT."""
    with open("crash_issues.json", "w") as f:
        json.dump(issues, f, indent=2)

    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file:
        with open(output_file, "a") as f:
            f.write(f"issue_count={len(issues)}\n")
    else:
        # Local run — pretty print to stdout
        print(json.dumps(issues, indent=2))
        print(f"\nTotal issues: {len(issues)}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    client = bigquery.Client(project=GCP_PROJECT_ID)

    print(f"Platform:      {PLATFORM}")
    print(f"Table:         {FULL_TABLE}")
    print(f"Lookback:      {LOOKBACK_HOURS}h")
    print(f"Max issues:    {MAX_ISSUES}")

    fatality_filter = detect_fatality_filter(client)
    print(f"Fatality SQL:  {fatality_filter}\n")

    results = []
    failed_categories = []

    for label, query_fn in [
        ("new", query_new_crashes),
        ("top_unresolved", query_top_unresolved),
        ("regressed", query_regressed),
    ]:
        try:
            results.extend(query_fn(client, fatality_filter))
        except Exception as e:
            print(f"  Failed to fetch {label}: {e}", file=sys.stderr)
            failed_categories.append(label)

    issues = deduplicate(results)
    print(f"\nTotal unique issues after dedup: {len(issues)}")
    write_output(issues)

    if failed_categories:
        print(f"\nWarning: queries failed for: {', '.join(failed_categories)}", file=sys.stderr)
        if not issues:
            sys.exit(1)


if __name__ == "__main__":
    main()
