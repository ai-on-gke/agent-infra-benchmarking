"""The same rows as the BigQuery views, read from a local reports directory.

Mirrors automation-infra/terraform/modules/reports (report_view.sql.tftpl and the
chart / sandbox_benchmark views) over the files as the runs write them:

    <root>/<run_id>/<test_case>/locust_stats_history.csv, ...        (locust cases)
    <root>/<run_id>/<test_case>/<provider>/sandbox_benchmark_*.jsonl  (sandbox cases)

A sandbox case's provider is its directory name (substrate-gvisor, e2b, ...), not
the provider field, so two substrate variants in one case stay apart.
"""

import csv
import json
import logging
import math
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

PCT_COLS = ["p50_ms", "p66_ms", "p75_ms", "p80_ms", "p90_ms", "p95_ms", "p98_ms", "p99_ms", "p99_9_ms", "p99_99_ms", "p100_ms"]
STATS_COLS = ["type", "name", "request_count", "failure_count", "median_ms", "avg_ms", "min_ms", "max_ms",
              "avg_content_size", "requests_per_sec", "failures_per_sec", *PCT_COLS]
INT_COLS = {"request_count", "failure_count", "user_count"}
# As the locust master counts a run's failures for its max-failure-ratio
# (benchmarking/locust/master-image/run_master.py): failed cycles plus actors
# that could not be started, over the whole run.
CYCLE_ROW = "CycleTime"
START_ROWS = ("CreateAtespace", "CreateActor", "CreateActorEgressPolicy")
SANDBOX_TOTAL = ["Workspace Creation", "Suspend", "Resume", "Dependency Installation", "Environment Setup", "Code Execution", "Cleanup"]
# A run or case directory name: it must not start with a dot, so "." and ".." can
# never leave the reports directory.
SAFE_PART = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")

log = logging.getLogger(__name__)


class NotFound(Exception):
    pass


def failure_ratio(cycles, failed_cycles, failed_starts):
    """The failed share of the cycles a run attempted, None for a run without cycles."""
    cycles, failed, starts = cycles or 0, failed_cycles or 0, failed_starts or 0
    attempted = cycles + starts
    return (failed + starts) / attempted if attempted else None


def _num(v, as_int=False):
    """SAFE_CAST: N/A, empty and junk become None."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f):
        return None
    return int(f) if as_int else f


def _ts(iso):
    return datetime.fromisoformat(iso).timestamp() if iso else None


def _iso(secs):
    return datetime.fromtimestamp(secs, timezone.utc).isoformat() if secs is not None else None


def _rows(path: Path):
    """A CSV's data rows, positionally (as the external tables read them)."""
    if not path.exists():
        return []
    with path.open(newline="") as f:
        r = csv.reader(f)
        next(r, None)
        return [row for row in r if row]


class LocalReports:
    def __init__(self, root: Path):
        self.root = root

    # ---------- discovery ----------
    def case_dir(self, run_id: str, test_case: str) -> Path:
        run_parts = run_id.split("/")
        if not (all(SAFE_PART.fullmatch(p) for p in run_parts) and SAFE_PART.fullmatch(test_case)):
            raise NotFound(f"{run_id}/{test_case}")
        d = (self.root / run_id / test_case).resolve()
        try:
            d.relative_to(self.root.resolve())
        except ValueError:
            raise NotFound(f"{run_id}/{test_case}")
        if not d.is_dir():
            raise NotFound(f"{run_id}/{test_case}")
        return d

    def _is_case(self, case: Path) -> bool:
        if (case / "locust_stats_history.csv").exists():
            return True
        if self._swebench_report(case):
            return True
        if self._providers(case):
            return True
        return False

    def runs(self) -> list[dict]:
        rows = []
        if not self.root.is_dir():
            return rows
        for p in sorted(p for p in self.root.iterdir() if p.is_dir() and self._listable(p)):
            try:
                subdirs = sorted(s for s in p.iterdir() if s.is_dir() and self._listable(s))
            except OSError as e:
                log.warning("skipping %s: %s", p, e)
                continue
            for s in subdirs:
                if self._is_case(s):
                    try:
                        rows.extend(self._case_rows(p.name, s))
                    except Exception as e:
                        log.warning("skipping %s/%s: %s", p.name, s.name, e)
                else:
                    try:
                        cases = sorted(c for c in s.iterdir() if c.is_dir() and self._listable(c))
                    except OSError:
                        continue
                    for c in cases:
                        if self._is_case(c):
                            run_id = f"{p.name}/{s.name}"
                            try:
                                rows.extend(self._case_rows(run_id, c))
                            except Exception as e:
                                log.warning("skipping %s/%s: %s", run_id, c.name, e)
        return rows

    @staticmethod
    def _listable(path: Path) -> bool:
        """Only names case_dir accepts are listed, so every listed case can be opened."""
        if SAFE_PART.fullmatch(path.name):
            return True
        log.warning("skipping %s: a run or case name may only have letters, digits, '.', '_' and '-', "
                    "and must not start with '.'", path)
        return False

    def _case_rows(self, run_id: str, case: Path) -> list[dict]:
        rows = []
        scenario = re.sub(r"-[0-9]+$", "", case.name)
        if (case / "locust_stats_history.csv").exists():
            w = self._window(case)
            names = sorted({r[3] for r in _rows(case / "locust_stats_history.csv") if len(r) > 3 and r[3] != "Aggregated"})
            rows.append({"kind": "locust", "run_id": run.name, "test_case": case.name, "scenario": scenario,
                         "requests": names, "start": _iso(w[0]) if w else None, "end": _iso(w[1]) if w else None,
                         **self._cycles(case)})
        provs = self._providers(case)
        if provs:
            starts, ends = [], []
            for p in provs:
                for r in self._jsonl(p / "sandbox_benchmark_run.jsonl"):
                    starts.append(r.get("started")); ends.append(r.get("ended"))
            starts = [s for s in starts if s]; ends = [e for e in ends if e]
            rows.append({"kind": "sandbox", "run_id": run_id, "test_case": case.name, "scenario": scenario,
                         "requests": [p.name for p in provs],
                         "start": min(starts, key=_ts) if starts else None, "end": max(ends, key=_ts) if ends else None})
        swe = self._swebench_report(case)
        if swe:
            stats = swe.get("stats") or []
            names = sorted({s.get("name") or s.get("event") for s in stats if (s.get("name") or s.get("event"))})
            rows.append({"kind": "swebench", "run_id": run_id, "test_case": case.name, "scenario": scenario,
                         "requests": names, "start": swe.get("start"), "end": swe.get("end")})
        return rows

    @staticmethod
    def _cycles(case: Path) -> dict:
        by = {r[1]: r for r in _rows(case / "locust_stats.csv") if len(r) > 3}
        cycle = by.get(CYCLE_ROW)
        return {"cycles": _num(cycle[2], True) if cycle else None,
                "failed_cycles": _num(cycle[3], True) if cycle else None,
                "failed_starts": sum(_num(by[n][3], True) or 0 for n in START_ROWS if n in by)}

    @staticmethod
    def _providers(case: Path) -> list[Path]:
        return sorted(p for p in case.iterdir() if p.is_dir() and (p / "sandbox_benchmark_runs.jsonl").exists())

    @staticmethod
    def _swebench_report(case: Path) -> dict | None:
        for fname in ("summary.json", "report.json", "swe-summary.json", "r2e-summary.json"):
            p = case / fname
            if p.exists():
                try:
                    data = json.loads(p.read_text())
                    if isinstance(data, dict):
                        return data
                except Exception as e:
                    log.warning("%s: failed to read swebench json: %s", p, e)
        return None

    @staticmethod
    def _jsonl(path: Path) -> list[dict]:
        """A file's JSON lines. A line that is not one, as the last of a file whose
        writer was killed, is skipped."""
        if not path.exists():
            return []
        rows = []
        for n, line in enumerate(path.read_text().splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                log.warning("%s:%d: skipping a line that is not JSON", path, n)
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows

    @staticmethod
    def _window(case: Path):
        """The steady window, or None for a case without one, as an empty or half-written
        file has no row in the BigQuery view either."""
        p = case / "locust_steady_window.json"
        if not p.exists():
            return None
        try:
            w = json.loads(p.read_text().splitlines()[0])
            return (_ts(w.get("start")), _ts(w.get("end"))) if w.get("start") and w.get("end") else None
        except (IndexError, ValueError, AttributeError):
            log.warning("%s: no usable steady window, treating the case as having none", p)
            return None

    def _timebase(self, case: Path):
        """chart_start's first second (locust_stats_history, every row) and the steady test."""
        times = [_num(r[0], True) for r in _rows(case / "locust_stats_history.csv")]
        times = [t for t in times if t is not None]
        first = min(times) if times else 0
        w = self._window(case)
        steady = (lambda t: w[0] <= t <= w[1]) if w else (lambda t: None)
        return first, steady

    # ---------- views ----------
    def latency(self, run_id, test_case):
        case = self.case_dir(run_id, test_case)
        first, steady = self._timebase(case)
        out = []
        for r in _rows(case / "locust_stats_history.csv"):
            if len(r) < 17 or r[3] == "Aggregated":
                continue
            t = _num(r[0], True)
            if t is None:
                continue
            rps, fps = _num(r[4]), _num(r[5])
            row = {"request": r[3], "elapsed_secs": t - first, "steady": steady(t), "user_count": _num(r[1], True)}
            for i, p in enumerate(PCT_COLS):
                v = _num(r[6 + i])
                row[p] = v or None  # NULLIF(p, 0)
            row.update(requests_per_sec=rps, failures_per_sec=fps,
                       successful_per_sec=None if rps is None or fps is None else rps - fps)
            out.append(row)
        out.sort(key=lambda x: (x["request"], x["elapsed_secs"]))
        return out

    def _pool_rows(self, case):
        first, steady = self._timebase(case)
        by = defaultdict(dict)
        for r in _rows(case / "cluster_vitals_history.csv"):
            if len(r) < 6 or r[5] != "worker" or r[3] not in ("CPUUtilizationPercent", "MemoryUtilizationPercent"):
                continue
            t = _num(r[0], True)
            if t is None:
                continue
            m = re.search(r"([^-]+-[^-]+)$", r[2])
            node = m.group(1) if m else r[2]
            by[(node, t)]["cpu_percent" if r[3].startswith("CPU") else "memory_percent"] = _num(r[4])
        return [{"node": n, "elapsed_secs": t - first, "steady": steady(t), **v} for (n, t), v in by.items()]

    def pool(self, run_id, test_case, per_node=False):
        rows = self._pool_rows(self.case_dir(run_id, test_case))
        if per_node:
            rows.sort(key=lambda x: (x["node"], x["elapsed_secs"]))
            return [{k: r.get(k) for k in ("node", "elapsed_secs", "cpu_percent", "memory_percent")} for r in rows]
        by = defaultdict(list)
        for r in rows:
            by[r["elapsed_secs"]].append(r)
        out = []
        for t in sorted(by):
            g = by[t]
            cpu = [r["cpu_percent"] for r in g if r.get("cpu_percent") is not None]
            mem = [r["memory_percent"] for r in g if r.get("memory_percent") is not None]
            out.append({"elapsed_secs": t, "nodes": len({r["node"] for r in g}),
                        "cpu_avg": sum(cpu) / len(cpu) if cpu else None, "cpu_max": max(cpu) if cpu else None,
                        "memory_avg": sum(mem) / len(mem) if mem else None, "memory_max": max(mem) if mem else None})
        return out

    def actors(self, run_id, test_case):
        case = self.case_dir(run_id, test_case)
        first, steady = self._timebase(case)
        names = {"ActiveActors": "active_actors", "IdleActors": "idle_actors", "Density": "density", "ActiveDensity": "active_density"}
        by = {}
        for r in _rows(case / "custom_stats_history.csv"):
            if len(r) < 5:
                continue
            t = _num(r[0], True)
            if t is None:
                continue
            row = by.setdefault(t, {"elapsed_secs": t - first, "steady": steady(t), "actors": _num(r[1], True),
                                    **{v: None for v in names.values()}})
            if r[3] in names:
                row[names[r[3]]] = _num(r[4])
        return [by[t] for t in sorted(by)]

    def summary(self, run_id, test_case, steady=True):
        case = self.case_dir(run_id, test_case)
        out = []
        for r in _rows(case / ("locust_stats_steady.csv" if steady else "locust_stats.csv")):
            row = {}
            for i, c in enumerate(STATS_COLS):
                v = r[i] if i < len(r) else None
                row[c] = v if c in ("type", "name") else _num(v, c in INT_COLS)
            out.append(row)
        out.sort(key=lambda x: (x["name"] == "Aggregated", x["name"] or ""))
        return out

    def steady_rows(self, days, test_case=""):
        """locust_stats_steady of every run, with its window start, as server.steady_rows."""
        cutoff = None if not days else datetime.now(timezone.utc).timestamp() - days * 86400
        out = []
        for row in self.runs():
            if row["kind"] != "locust" or not row["start"] or re.search(r"-warmup-[0-9]+$", row["test_case"]):
                continue
            if (test_case and row["test_case"] != test_case) or (cutoff and _ts(row["start"]) < cutoff):
                continue
            for r in self.summary(row["run_id"], row["test_case"], steady=True):
                if r["name"] == "Aggregated":
                    continue
                out.append({"run_id": row["run_id"], "test_case": row["test_case"], "start": row["start"],
                            **{k: r[k] for k in ("name", "request_count", "failure_count", "requests_per_sec", "avg_ms", *PCT_COLS)}})
        out.sort(key=lambda x: (_ts(x["start"]), x["name"] or ""))
        return out

    def sandbox(self, run_id, test_case):
        """sandbox_benchmark_comparison: per-run means, averaged, population stddev; Total Time summed."""
        case = self.case_dir(run_id, test_case)
        out = []
        for pdir in self._providers(case):
            provider = pdir.name
            per_run = defaultdict(list)  # (test, run, metric) -> values
            tests = defaultdict(lambda: [0, 0])
            for r in self._jsonl(pdir / "sandbox_benchmark_runs.jsonl"):
                tests[r["test"]][0] += 1
                tests[r["test"]][1] += bool(r.get("failed"))
                for m in r.get("metrics") or []:
                    if m.get("value_ms") is not None:
                        per_run[(r["test"], r["run"], m["name"])].append(m["value_ms"])
            means = {k: sum(v) / len(v) for k, v in per_run.items()}
            totals = defaultdict(float)
            has_total = set()
            for (test, run, metric), v in means.items():
                if metric in SANDBOX_TOTAL:
                    totals[(test, run)] += v
                    has_total.add((test, run))
            for (test, run) in has_total:
                means[(test, run, "Total Time")] = totals[(test, run)]
            by_metric = defaultdict(list)
            for (test, run, metric), v in means.items():
                by_metric[(test, metric)].append(v)
            for (test, metric), vals in by_metric.items():
                mean = sum(vals) / len(vals)
                sd = math.sqrt(sum((v - mean) ** 2 for v in vals) / len(vals))
                out.append({"test": test, "provider": provider, "metric": metric, "mean_ms": mean, "stddev_ms": sd,
                            "runs": len(vals), "test_runs": tests[test][0], "failed_runs": tests[test][1]})
        out.sort(key=lambda x: (x["test"], x["metric"], x["provider"]))
        return out

    def swebench(self, run_id, test_case):
        case = self.case_dir(run_id, test_case)
        swe = self._swebench_report(case)
        if not swe:
            raise NotFound(f"{run_id}/{test_case} (summary.json / report.json)")
        return swe
