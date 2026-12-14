"""A local dashboard over the benchmark reports' BigQuery views and a local reports directory.

Runs as you, with your Application Default Credentials
(gcloud auth application-default login). Serves a fixed set of
parameterized queries; nothing takes SQL from the browser. The local
reports directory (default: the repo's reports/) shows up as the
"local" dataset, read straight from the files.
"""

import argparse
import re
import threading
import time
import webbrowser
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from google.cloud import bigquery

from .local import CYCLE_ROW, START_ROWS, LocalReports, NotFound, failure_ratio

STATIC = Path(__file__).parent / "static"
LOCAL = "local"
DEFAULT_REPORTS = Path(__file__).resolve().parents[2] / "reports"
# A dataset is offered when it has the views the charts read.
REQUIRED_VIEWS = {"latency_chart", "pool_chart", "actors_chart", "locust_stats", "locust_steady_window"}
CACHE_TTL_SECS = 600
PERCENTILES = ["p50_ms", "p66_ms", "p75_ms", "p80_ms", "p90_ms", "p95_ms", "p98_ms", "p99_ms", "p99_9_ms", "p99_99_ms", "p100_ms"]
# The runner fails a locust case whose failed cycles are more than this share,
# unless the case sets its own max-failure-ratio, which run.json has but BigQuery does not.
DEFAULT_MAX_FAILURE_RATIO = 0.01
COMPARE_REQUESTS = ["Resume", "Suspend", "TTFI", "CycleTime"]
WARMUP = re.compile(r"-warmup-\d+$")

app = FastAPI(title="benchmark-dashboard")
state: dict = {"project": None, "client": None, "local": None, "bq": True, "bq_error": None}
_cache: dict = {}
_cache_lock = threading.Lock()


def client() -> bigquery.Client:
    if state["client"] is None:
        state["client"] = bigquery.Client(project=state["project"])
    return state["client"]


def _jsonable(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


def cached(key, fn):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_SECS:
            return hit[1]
    value = fn()
    with _cache_lock:
        _cache[key] = (now, value)
    return value


def query(sql: str, **params) -> list[dict]:
    def run():
        qp = [bigquery.ScalarQueryParameter(k, "INT64" if isinstance(v, int) else "STRING", v) for k, v in params.items()]
        job = client().query(sql, job_config=bigquery.QueryJobConfig(query_parameters=qp))
        return [{k: _jsonable(v) for k, v in row.items()} for row in job.result()]

    return cached((sql, tuple(sorted(params.items()))), run)


def bq_datasets() -> list[dict]:
    def run():
        out = []
        for ds in client().list_datasets():
            tables = {t.table_id for t in client().list_tables(ds.dataset_id)}
            if REQUIRED_VIEWS <= tables:
                out.append({"id": ds.dataset_id, "sandbox": "sandbox_benchmark_comparison" in tables,
                            "reports": reports_uri(ds.dataset_id) if "locust_stats_files" in tables else None,
                            "swebench": "swebench_summary" in tables})
        return out

    return cached(("datasets",), run)


def reports_uri(dataset: str) -> str | None:
    """gs://<bucket>/<prefix>, under which each case's files are <run_id>/<test_case>/,
    as the dataset's external table reads them."""
    try:
        uris = client().get_table(f"{state['project']}.{dataset}.locust_stats_files").external_data_configuration.source_uris
    except Exception:  # noqa: BLE001 - only the links need it
        return None
    m = re.fullmatch(r"(gs://.+)/\*/[^/]+", (uris or [""])[0])
    return m.group(1) if m else None


def datasets() -> list[dict]:
    """The BigQuery datasets, then the local one. BigQuery failing (no credentials,
    offline) leaves the local one usable."""
    out = []
    if state["bq"]:
        try:
            out = bq_datasets()
            state["bq_error"] = None
        except Exception as e:  # noqa: BLE001 - shown in the UI
            state["bq_error"] = f"{type(e).__name__}: {e}"
    if state["local"] is not None:
        out = out + [{"id": LOCAL, "sandbox": True, "swebench": True, "local": str(state["local"].root)}]
    return out


def local_call(fn, *args, **kw):
    try:
        return cached(("local", fn.__name__, args, tuple(sorted(kw.items()))), lambda: fn(*args, **kw))
    except NotFound as e:
        raise HTTPException(404, f"unknown local case {e}")


def table(dataset: str, view: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_]+", dataset) or dataset not in {d["id"] for d in datasets()}:
        raise HTTPException(404, f"unknown dataset {dataset!r}")
    return f"`{state['project']}.{dataset}.{view}`"


@app.get("/api/config")
def api_config():
    found = datasets()  # first: it is what sets bq_error
    return {"project": state["project"] if state["bq"] and not state["bq_error"] else None, "datasets": found,
            "percentiles": PERCENTILES, "bq_error": state["bq_error"],
            "max_failure_ratio": DEFAULT_MAX_FAILURE_RATIO, "compare_requests": COMPARE_REQUESTS}


@app.get("/api/runs")
def api_runs(dataset: str):
    """Every case of every run: locust ones from locust_stats, and the sandbox-benchmark ones.
    A locust case has its cycles and failed ones, counted as the runner does."""
    if dataset == LOCAL and state["local"]:
        return group_runs(local_call(state["local"].runs))
    starts = ", ".join(f"'{n}'" for n in START_ROWS)
    sql = f"""
      WITH s AS (
        SELECT run_id, test_case, ANY_VALUE(scenario) AS scenario,
          ARRAY_AGG(DISTINCT name IGNORE NULLS ORDER BY name) AS requests,
          MAX(IF(name = '{CYCLE_ROW}', request_count, NULL)) AS cycles,
          MAX(IF(name = '{CYCLE_ROW}', failure_count, NULL)) AS failed_cycles,
          SUM(IF(name IN ({starts}), failure_count, 0)) AS failed_starts
        FROM {table(dataset, "locust_stats")}
        WHERE name != 'Aggregated'
        GROUP BY run_id, test_case
      )
      SELECT 'locust' AS kind, s.*, w.start, w.`end`
      FROM s LEFT JOIN {table(dataset, "locust_steady_window")} AS w USING (run_id, test_case)
    """
    rows = query(sql)
    if any(d["id"] == dataset and d["sandbox"] for d in datasets()):
        rows = rows + query(f"""
          SELECT 'sandbox' AS kind, run_id, test_case, ANY_VALUE(scenario) AS scenario,
            ARRAY_AGG(DISTINCT provider IGNORE NULLS ORDER BY provider) AS requests,
            MIN(started) AS start, MAX(ended) AS `end`
          FROM {table(dataset, "sandbox_benchmark_run")}
          GROUP BY run_id, test_case
        """)
    if any(d["id"] == dataset and d.get("swebench") for d in datasets()):
        rows = rows + query(f"""
          SELECT 'swebench' AS kind, run_id, test_case, scenario,
            ARRAY(
              SELECT DISTINCT COALESCE(s.name, s.event)
              FROM UNNEST(stats) AS s
              WHERE COALESCE(s.name, s.event) IS NOT NULL
              ORDER BY 1
            ) AS requests,
            SAFE.PARSE_TIMESTAMP('%Y%m%dT%H%M%SZ', UPPER(REGEXP_EXTRACT(run_id, r'(\\d{{8}}t\\d{{6}}z?)'))) AS start,
            CAST(NULL AS TIMESTAMP) AS `end`
          FROM {table(dataset, "swebench_summary")}
        """)
    return group_runs(rows)


def group_runs(rows: list[dict]) -> list[dict]:
    runs: dict[str, dict] = {}
    for r in rows:
        if r["kind"] == "locust":
            r["fail_ratio"] = failure_ratio(r.get("cycles"), r.get("failed_cycles"), r.get("failed_starts"))
        run = runs.setdefault(r["run_id"], {"run_id": r["run_id"], "cases": []})
        run["cases"].append(r)
    for run in runs.values():
        run["cases"].sort(key=lambda c: c["start"] or "")
        starts = [c["start"] for c in run["cases"] if c["start"]]
        if starts:
            run["start"] = min(starts)
        else:
            m = re.search(r"(\d{4})(\d{2})(\d{2})t(\d{2})(\d{2})(\d{2})", run["run_id"], re.I)
            run["start"] = f"{m[1]}-{m[2]}-{m[3]}T{m[4]}:{m[5]}:{m[6]}Z" if m else None
    # run-YYYYMMDDtHHMMSSz sorts by time; a named run without a start goes last.
    return sorted(runs.values(), key=lambda r: (r["start"] or "", r["run_id"]), reverse=True)


@app.get("/api/latency")
def api_latency(dataset: str, run_id: str, test_case: str):
    if dataset == LOCAL and state["local"]:
        return local_call(state["local"].latency, run_id, test_case)
    cols = ", ".join(PERCENTILES)
    return query(f"""
      SELECT request, elapsed_secs, steady, user_count, {cols},
        requests_per_sec, successful_per_sec, failures_per_sec
      FROM {table(dataset, "latency_chart")}
      WHERE run_id = @run_id AND test_case = @test_case
      ORDER BY request, elapsed_secs
    """, run_id=run_id, test_case=test_case)


@app.get("/api/pool")
def api_pool(dataset: str, run_id: str, test_case: str, per_node: bool = Query(False)):
    if dataset == LOCAL and state["local"]:
        return local_call(state["local"].pool, run_id, test_case, per_node=per_node)
    if per_node:
        sql = f"""
          SELECT node, elapsed_secs, cpu_percent, memory_percent
          FROM {table(dataset, "pool_chart")}
          WHERE run_id = @run_id AND test_case = @test_case
          ORDER BY node, elapsed_secs
        """
    else:
        sql = f"""
          SELECT elapsed_secs, COUNT(DISTINCT node) AS nodes,
            AVG(cpu_percent) AS cpu_avg, MAX(cpu_percent) AS cpu_max,
            AVG(memory_percent) AS memory_avg, MAX(memory_percent) AS memory_max
          FROM {table(dataset, "pool_chart")}
          WHERE run_id = @run_id AND test_case = @test_case
          GROUP BY elapsed_secs
          ORDER BY elapsed_secs
        """
    return query(sql, run_id=run_id, test_case=test_case)


@app.get("/api/actors")
def api_actors(dataset: str, run_id: str, test_case: str):
    if dataset == LOCAL and state["local"]:
        return local_call(state["local"].actors, run_id, test_case)
    return query(f"""
      SELECT elapsed_secs, steady, actors, active_actors, idle_actors, density, active_density
      FROM {table(dataset, "actors_chart")}
      WHERE run_id = @run_id AND test_case = @test_case
      ORDER BY elapsed_secs
    """, run_id=run_id, test_case=test_case)


@app.get("/api/summary")
def api_summary(dataset: str, run_id: str, test_case: str, steady: bool = True):
    if dataset == LOCAL and state["local"]:
        return local_call(state["local"].summary, run_id, test_case, steady=steady)
    view = "locust_stats_steady" if steady else "locust_stats"
    return query(f"""
      SELECT * EXCEPT (run_id, test_case, scenario)
      FROM {table(dataset, view)}
      WHERE run_id = @run_id AND test_case = @test_case
      ORDER BY name = 'Aggregated', name
    """, run_id=run_id, test_case=test_case)


@app.get("/api/sandbox")
def api_sandbox(dataset: str, run_id: str, test_case: str):
    if dataset == LOCAL and state["local"]:
        return local_call(state["local"].sandbox, run_id, test_case)
    return query(f"""
      SELECT test, provider, metric, mean_ms, stddev_ms, runs, test_runs, failed_runs
      FROM {table(dataset, "sandbox_benchmark_comparison")}
      WHERE run_id = @run_id AND test_case = @test_case
      ORDER BY test, metric, provider
    """, run_id=run_id, test_case=test_case)


def steady_rows(dataset: str, days: int, test_case: str = "") -> list[dict]:
    """Each run's steady-window stats per request, newest window start last; warm-ups left out.
    days 0 is every run."""
    if dataset == LOCAL and state["local"]:
        return local_call(state["local"].steady_rows, days, test_case)
    cols = ", ".join(f"s.{p}" for p in PERCENTILES)
    return query(f"""
      SELECT s.run_id, s.test_case, w.start, s.name, s.request_count, s.failure_count,
        s.requests_per_sec, s.avg_ms, {cols}
      FROM {table(dataset, "locust_stats_steady")} AS s
      JOIN {table(dataset, "locust_steady_window")} AS w USING (run_id, test_case)
      WHERE s.name != 'Aggregated'
        AND NOT REGEXP_CONTAINS(s.test_case, r'-warmup-[0-9]+$')
        AND (@days = 0 OR w.start >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY))
        AND (@test_case = '' OR s.test_case = @test_case)
      ORDER BY w.start, s.name
    """, days=days, test_case=test_case)


def case_runs(dataset: str, days: int) -> dict[str, list[dict]]:
    """test_case -> its locust runs within the last days (0: all), oldest first, from api_runs."""
    cutoff = None if days == 0 else datetime.now(timezone.utc) - timedelta(days=days)
    out: dict[str, list[dict]] = {}
    for run in reversed(api_runs(dataset)):
        for c in run["cases"]:
            if c["kind"] != "locust" or WARMUP.search(c["test_case"]):
                continue
            when = c["start"] or run["start"]
            if cutoff and (not when or datetime.fromisoformat(when) < cutoff):
                continue
            out.setdefault(c["test_case"], []).append(
                {"run_id": run["run_id"], "start": when, "cycles": c.get("cycles"),
                 "failed_cycles": c.get("failed_cycles"), "failed_starts": c.get("failed_starts"),
                 "fail_ratio": c.get("fail_ratio")})
    return out


@app.get("/api/trend")
def api_trend(dataset: str, test_case: str, days: int = Query(14, ge=0)):
    """One case over its runs: steady stats per request, and each run's failed cycles."""
    return {"rows": steady_rows(dataset, days, test_case), "runs": case_runs(dataset, days).get(test_case, [])}


def _median(values: list) -> float | None:
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    mid = len(v) // 2
    return v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2


@app.get("/api/compare")
def api_compare(dataset: str, days: int = Query(14, ge=0)):
    """Per case over the last days: runs, how many failed more cycles than the default limit,
    and the median across runs of each main request's steady p50 and p99."""
    by_case = case_runs(dataset, days)
    stats: dict[tuple, dict] = {}
    for r in steady_rows(dataset, days):
        if r["name"] in COMPARE_REQUESTS:
            s = stats.setdefault((r["test_case"], r["name"]), {"p50": [], "p99": []})
            s["p50"].append(r["p50_ms"])
            s["p99"].append(r["p99_ms"])
    out = []
    for case, runs in sorted(by_case.items()):
        ratios = [r["fail_ratio"] for r in runs if r["fail_ratio"] is not None]
        row = {"test_case": case, "runs": len(runs),
               "over_limit": sum(r > DEFAULT_MAX_FAILURE_RATIO for r in ratios),
               "worst_ratio": max(ratios) if ratios else None,
               "last": runs[-1]["start"], "last_run": runs[-1]["run_id"], "requests": {}}
        for name in COMPARE_REQUESTS:
            s = stats.get((case, name))
            if s:
                row["requests"][name] = {"p50": _median(s["p50"]), "p99": _median(s["p99"]), "runs": len(s["p50"])}
        out.append(row)
    return out

@app.get("/api/swebench")
def api_swebench(dataset: str, run_id: str, test_case: str):
    if dataset == LOCAL and state["local"]:
        return local_call(state["local"].swebench, run_id, test_case)
    rows = query(f"""
      SELECT *
      FROM {table(dataset, "swebench_summary")}
      WHERE run_id = @run_id AND test_case = @test_case
      LIMIT 1
    """, run_id=run_id, test_case=test_case)
    if not rows:
        raise HTTPException(404, f"swebench case not found: {run_id}/{test_case}")
    return rows[0]


@app.post("/api/refresh")
def api_refresh():
    with _cache_lock:
        _cache.clear()
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--project", default="akvelon-gke-aieco")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--reports", type=Path, default=DEFAULT_REPORTS,
                   help=f"local reports directory, <run_id>/<test_case>/... (default {DEFAULT_REPORTS})")
    p.add_argument("--no-local", action="store_true", help="don't offer the local reports directory")
    p.add_argument("--no-bq", action="store_true", help="local reports only; don't touch BigQuery")
    args = p.parse_args()
    state["project"] = args.project
    state["bq"] = not args.no_bq
    if not args.no_local:
        state["local"] = LocalReports(args.reports.resolve())
    if not args.no_browser:
        threading.Timer(1.0, webbrowser.open, [f"http://{args.host}:{args.port}/"]).start()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
