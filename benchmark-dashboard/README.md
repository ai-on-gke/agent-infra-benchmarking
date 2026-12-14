# benchmark-dashboard

Local viewer for the benchmark reports' BigQuery views (latency_chart, pool_chart,
actors_chart, locust_stats_steady, sandbox_benchmark_comparison).

    gcloud auth application-default login   # once
    cd benchmark-dashboard && uv run benchmark-dashboard   # http://127.0.0.1:8080

Flags: --project (default akvelon-gke-aieco), --port, --host, --no-browser,
--reports DIR (local reports, default ../reports), --no-local, --no-bq.

- The local reports directory shows up as the "local reports (files)" dataset,
  read straight from <run_id>/<test_case>/ (locust CSVs) and
  <run_id>/<test_case>/<provider>/ (sandbox-benchmark JSONL), computed like the
  BigQuery views. Local cases can be overlaid with BigQuery ones. A sandbox
  provider is its directory name (substrate-gvisor, substrate-microvm, ...).
  Run and case directory names may only have letters, digits, `.`, `_` and `-`,
  and must not start with a dot; others are skipped, with a warning on the
  console. A case whose files are damaged (an empty steady window, a truncated
  JSONL line) is read as far as it goes, and never hides the other cases.
- If BigQuery is unreachable (no ADC), the local dataset still works; the
  header shows the error. Use --no-bq to skip BigQuery entirely.

- Dataset picker lists every dataset in the project that has the chart views
  (substrate_bench_auto, substrate_bench_staging, ...).
- Runs: click cases to add them (up to 8, across datasets); several overlay for comparison.
- Each locust case shows its failed share of cycles, counted as the runner does
  (failed CycleTime plus actors not started); red over the runner's default 1%
  limit. A case most of the 10 newest runs have but a run lacks is listed as
  "no results" (or "no results yet" for the newest run). "only runs with
  failures" keeps just those runs. A case-specific max-failure-ratio and load
  generator exceptions are not in BigQuery, so those failures do not show.
- Each run links to its report files in Cloud Storage and to the runner's log
  lines in Cloud Logging.
- Trends: click cases to follow them across their runs over the last 7 to 90
  days: steady latency and throughput per run, failed cycles per run against the
  limit, and the latest run against the period's median. Click a point to open
  that run.
- Compare: every dataset's cases side by side over the same period: runs, runs
  over the limit, the worst run, and the median steady p50 / p99 of Resume,
  Suspend, TTFI and CycleTime. Click a row to see its trend.
- Selection and controls live in the URL hash, so a view can be bookmarked.
- Queries are cached for 10 min server-side; "Refresh data" clears the cache.
