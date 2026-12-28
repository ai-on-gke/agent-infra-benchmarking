# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The computesdk-bench runner entrypoint: runs ComputeSDK sandbox benchmarks
(burst_TTI, DAX, Scale, and Stealth suites) on Substrate (or cloud providers)
via ComputeSDK, produces results JSON (and SVG charts where supported), writes
run.json and computesdk_stats.csv, and uploads all artifacts to
gs://<REPORT_BUCKET>/<REPORT_PREFIX>/<BENCHMARK_RUN_ID>/<BENCHMARK_REPORT_FOLDER>/.
"""

import base64
import csv
import datetime
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from google.cloud import storage

APP_DIR = Path("/app")
REPORT_DIR = Path("/reports")
DEFAULT_PREFIX = "reports"
UPLOAD_FAILED_EXIT = 3
FAILED_EXIT = 4


@dataclass(frozen=True)
class RunnerBenchmarkSpec:
    bench_file: str
    result_rel: str
    default_iterations: int
    default_concurrency: int = 1
    svg_cmd: tuple[str, ...] | None = None
    svg_rel: str | None = None
    extra_artifact_dirs: tuple[tuple[str, str], ...] = ()
    high_concurrency: bool = False
    ready_timeout_ms: str | None = None


BENCHMARK_SPECS: dict[str, RunnerBenchmarkSpec] = {
    "burst-tti": RunnerBenchmarkSpec(
        bench_file="substrate/tti.bench.ts",
        result_rel="results/burst_tti/latest.json",
        default_iterations=5,
        default_concurrency=3,
        svg_cmd=("pnpm", "run", "generate-svg:burst"),
        svg_rel="burst_tti.svg",
    ),
    "dax": RunnerBenchmarkSpec(
        bench_file="substrate/dax.bench.ts",
        result_rel="results/sandbox-dax/latest.json",
        default_iterations=1,
        svg_cmd=("pnpm", "run", "generate-dax-svg"),
        svg_rel="dax.svg",
    ),
    "burst-survival": RunnerBenchmarkSpec(
        bench_file="substrate/burst-survival.bench.ts",
        result_rel="results/sandbox_burst_survival/latest.json",
        default_iterations=3,
    ),
    "rootfs": RunnerBenchmarkSpec(
        bench_file="substrate/rootfs.bench.ts",
        result_rel="results/sandbox_rootfs/latest.json",
        default_iterations=2,
    ),
    "fs-io": RunnerBenchmarkSpec(
        bench_file="substrate/fs-io.bench.ts",
        result_rel="results/sandbox_fs_io/latest.json",
        default_iterations=3,
    ),
    "os-capabilities": RunnerBenchmarkSpec(
        bench_file="substrate/os-capabilities.bench.ts",
        result_rel="results/os_capabilities/latest.json",
        default_iterations=3,
        extra_artifact_dirs=(("results/os_capabilities/logs", "logs"),),
    ),
    "cpu-burst": RunnerBenchmarkSpec(
        bench_file="substrate/cpu-burst.bench.ts",
        result_rel="results/sandbox_cpu_burst/latest.json",
        default_iterations=5,
    ),
    "burst-tti-1k": RunnerBenchmarkSpec(
        bench_file="substrate/burst-tti-1k.bench.ts",
        result_rel="results/sandbox_burst_tti_1k/latest.json",
        default_iterations=1,
        high_concurrency=True,
        ready_timeout_ms="240000",
    ),
    "pause-resume": RunnerBenchmarkSpec(
        bench_file="substrate/pause-resume.bench.ts",
        result_rel="results/sandbox_pause_resume/latest.json",
        default_iterations=3,
    ),
    "fs-api": RunnerBenchmarkSpec(
        bench_file="substrate/fs-api.bench.ts",
        result_rel="results/sandbox_fs_api/latest.json",
        default_iterations=20,
    ),
    "cpu": RunnerBenchmarkSpec(
        bench_file="substrate/cpu.bench.ts",
        result_rel="results/sandbox_cpu/latest.json",
        default_iterations=3,
    ),
    "ci-capabilities": RunnerBenchmarkSpec(
        bench_file="substrate/ci-capabilities.bench.ts",
        result_rel="results/sandbox_ci_capabilities/latest.json",
        default_iterations=1,
    ),
    "oci-tti": RunnerBenchmarkSpec(
        bench_file="substrate/oci-tti.bench.ts",
        result_rel="results/oci_tti/latest.json",
        default_iterations=5,
    ),
    "criu": RunnerBenchmarkSpec(
        bench_file="substrate/criu.bench.ts",
        result_rel="results/sandbox_criu/latest.json",
        default_iterations=1,
    ),
}

BENCHMARK_ALIASES = {
    "tti": "burst-tti",
}


class Stopped(Exception):
    def __init__(self, signum: int) -> None:
        super().__init__(f"stopped by signal {signum}")
        self.signum = signum


def normalize_benchmark_name(name: str) -> str:
    normalized = name.lower().replace("_", "-")
    return BENCHMARK_ALIASES.get(normalized, normalized)


def iso(t: float) -> str:
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat()


def upload(bucket_name: str, prefix: str, folder: str) -> bool:
    """Uploads every file in REPORT_DIR to GCS."""
    ok = True
    try:
        bucket = storage.Client().bucket(bucket_name)
    except Exception as exc:
        print(f"Upload failed: cannot reach bucket {bucket_name}: {exc}", flush=True)
        return False
    for path in sorted(p for p in REPORT_DIR.rglob("*") if p.is_file()):
        name = f"{prefix.strip('/')}/{folder}/{path.relative_to(REPORT_DIR).as_posix()}"
        content_type = "application/json"
        if path.suffix == ".svg":
            content_type = "image/svg+xml"
        elif path.suffix == ".csv":
            content_type = "text/csv"
        elif path.suffix in (".txt", ".log"):
            content_type = "text/plain"
        try:
            bucket.blob(name).upload_from_filename(path, content_type=content_type)
            print(f"Uploaded {path.name} to gs://{bucket_name}/{name}", flush=True)
        except Exception as exc:
            ok = False
            print(f"Upload of {path.name} failed: {exc}", flush=True)
    return ok


def write_run_json(started: float, ended: float, status: int, extra_info: dict) -> None:
    try:
        passed = json.loads(base64.b64decode(os.environ.get("BENCHMARK_RUN_INFO", "")))
    except Exception as exc:
        passed = {"run_info_errors": {"BENCHMARK_RUN_INFO": f"cannot decode: {exc}"}}

    info = {
        "run_id": os.environ.get("BENCHMARK_RUN_ID"),
        "test_case": os.environ.get("BENCHMARK_CASE") or os.environ.get("BENCHMARK_RECORD_NAME"),
        "record": os.environ.get("BENCHMARK_RECORD_NAME"),
        "repeat": int(os.environ.get("BENCHMARK_REPEAT") or 0) or None,
        "status": status,
        "started": iso(started),
        "ended": iso(ended),
        **extra_info,
        **passed,
    }
    (REPORT_DIR / "run.json").write_text(json.dumps(info, indent=2) + "\n")


def _med(summary: dict, key: str):
    val = summary.get(key)
    return val.get("median") if isinstance(val, dict) else None


def generate_stats_csv(benchmark_name: str, results_json_path: Path, out_csv_path: Path) -> None:
    """Extracts summary metrics to CSV for ingestion into BigQuery and reporting."""
    if not results_json_path.is_file():
        return
    bench = normalize_benchmark_name(benchmark_name)
    try:
        data = json.loads(results_json_path.read_text())
        if bench == "scale":
            attempted = data.get("sandboxes_attempted") or 0
            succeeded = data.get("sandboxes_succeeded") or 0
            success_rate = round(succeeded / attempted, 4) if attempted else 0.0
            alloc = data.get("latency_distribution") or {}
            first_cmd = data.get("first_command_distribution") or {}
            tti = data.get("tti_distribution") or {}
            conc = data.get("concurrency_summary") or {}
            with out_csv_path.open("w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow([
                    "provider",
                    "sandboxes_attempted",
                    "sandboxes_succeeded",
                    "partials",
                    "readiness_failures",
                    "failures",
                    "success_rate",
                    "peak_concurrent",
                    "total_run_ms",
                    "alloc_p50_ms",
                    "alloc_p95_ms",
                    "alloc_p99_ms",
                    "first_command_p50_ms",
                    "tti_p50_ms",
                    "tti_p95_ms",
                    "tti_p99_ms",
                ])
                writer.writerow([
                    data.get("provider"),
                    attempted,
                    succeeded,
                    data.get("partials"),
                    data.get("readiness_failures"),
                    data.get("failures"),
                    success_rate,
                    conc.get("peak_concurrent"),
                    conc.get("total_run_ms"),
                    alloc.get("p50_ms", data.get("p50_latency_ms")),
                    alloc.get("p95_ms"),
                    alloc.get("p99_ms", data.get("p99_latency_ms")),
                    first_cmd.get("p50_ms"),
                    tti.get("p50_ms"),
                    tti.get("p95_ms"),
                    tti.get("p99_ms"),
                ])
            return

        results = data.get("results") or []
        if not results:
            return

        with out_csv_path.open("w", newline="") as f:
            writer = csv.writer(f)
            if bench == "burst-tti":
                writer.writerow(["provider", "mode", "median_tti_ms", "p95_tti_ms", "p99_tti_ms", "composite_score", "success_rate"])
                for r in results:
                    summary = r.get("summary", {}).get("ttiMs", {})
                    writer.writerow([
                        r.get("provider"),
                        r.get("mode"),
                        summary.get("median"),
                        summary.get("p95"),
                        summary.get("p99"),
                        r.get("compositeScore"),
                        r.get("successRate"),
                    ])
            elif bench == "dax":
                writer.writerow([
                    "provider", "total_ms_median", "prepare_ms_median", "bun_download_ms_median",
                    "bun_unpack_ms_median", "clone_ms_median", "install_ms_median", "typecheck_ms_median", "success_rate",
                ])
                for r in results:
                    summary = r.get("summary", {})
                    writer.writerow([
                        r.get("provider"),
                        _med(summary, "totalMs"),
                        _med(summary, "prepareMs"),
                        _med(summary, "bunDownloadMs"),
                        _med(summary, "bunUnpackMs"),
                        _med(summary, "cloneMs"),
                        _med(summary, "installMs"),
                        _med(summary, "typecheckMs"),
                        r.get("successRate"),
                    ])
            elif bench == "burst-survival":
                writer.writerow([
                    "provider", "composite_score", "success_rate", "alive_pct_median",
                    "tti_median_ms", "tti_max_ms", "burst_create_wall_clock_ms", "liveness_ms", "destroy_ms",
                ])
                for r in results:
                    summary = r.get("summary", {})
                    writer.writerow([
                        r.get("provider"),
                        r.get("compositeScore"),
                        r.get("successRate"),
                        _med(summary, "alivePct"),
                        _med(summary, "ttiMedianMs"),
                        _med(summary, "ttiMaxMs"),
                        _med(summary, "burstCreateWallClockMs"),
                        _med(summary, "livenessMs"),
                        _med(summary, "destroyMs"),
                    ])
            elif bench == "rootfs":
                writer.writerow([
                    "provider", "composite_score", "success_rate", "create_ms_median",
                    "seq_write_mbps_median", "seq_read_mbps_median", "small_file_ops_per_sec_median", "destroy_ms_median",
                ])
                for r in results:
                    summary = r.get("summary", {})
                    writer.writerow([
                        r.get("provider"),
                        r.get("compositeScore"),
                        r.get("successRate"),
                        _med(summary, "createMs"),
                        _med(summary, "seqWriteMBps"),
                        _med(summary, "seqReadMBps"),
                        _med(summary, "smallFileOpsPerSec"),
                        _med(summary, "destroyMs"),
                    ])
            elif bench == "fs-io":
                writer.writerow([
                    "provider", "mode", "composite_score", "success_rate",
                    "total_ms_median", "total_ms_p95", "total_ms_p99", "concurrent_reads_qps_median",
                ])
                for r in results:
                    summary = r.get("summary", {})
                    total = summary.get("totalMs", {}) if isinstance(summary.get("totalMs"), dict) else {}
                    writer.writerow([
                        r.get("provider"),
                        r.get("mode"),
                        r.get("compositeScore"),
                        r.get("successRate"),
                        total.get("median"),
                        total.get("p95"),
                        total.get("p99"),
                        _med(summary, "concurrentReadsQps"),
                    ])
            elif bench == "os-capabilities":
                writer.writerow([
                    "provider", "composite_score", "success_rate", "capability_score_median",
                    "dockerd_ready", "pass_count_median", "warn_count_median", "fail_count_median", "preflight_ms_median",
                ])
                for r in results:
                    summary = r.get("summary", {})
                    meta = r.get("meta") or {}
                    writer.writerow([
                        r.get("provider"),
                        r.get("compositeScore"),
                        r.get("successRate"),
                        _med(summary, "capabilityScore"),
                        meta.get("dockerdReady"),
                        _med(summary, "passCount"),
                        _med(summary, "warnCount"),
                        _med(summary, "failCount"),
                        _med(summary, "preflightMs"),
                    ])
            elif bench == "cpu-burst":
                writer.writerow([
                    "provider", "composite_score", "success_rate",
                    "burst_headroom_median", "burst_headroom_p95", "effective_cores", "burst_detected",
                ])
                for r in results:
                    summary = r.get("summary", {})
                    headroom = summary.get("burstHeadroom", {}) if isinstance(summary.get("burstHeadroom"), dict) else {}
                    meta = r.get("meta") or {}
                    writer.writerow([
                        r.get("provider"),
                        r.get("compositeScore"),
                        r.get("successRate"),
                        headroom.get("median"),
                        headroom.get("p95"),
                        meta.get("effectiveCores"),
                        meta.get("burstDetected"),
                    ])
            elif bench == "burst-tti-1k":
                writer.writerow([
                    "provider", "composite_score", "success_rate", "ready_pct_median", "alive_pct_median",
                    "tti_median_ms", "tti_p95_ms", "tti_p99_ms", "tti_max_ms",
                    "burst_create_wall_clock_ms", "liveness_ms", "destroy_ms",
                ])
                for r in results:
                    summary = r.get("summary", {})
                    writer.writerow([
                        r.get("provider"),
                        r.get("compositeScore"),
                        r.get("successRate"),
                        _med(summary, "readyPct"),
                        _med(summary, "alivePct"),
                        _med(summary, "ttiMedianMs"),
                        _med(summary, "ttiP95Ms"),
                        _med(summary, "ttiP99Ms"),
                        _med(summary, "ttiMaxMs"),
                        _med(summary, "burstCreateWallClockMs"),
                        _med(summary, "livenessMs"),
                        _med(summary, "destroyMs"),
                    ])
            elif bench == "pause-resume":
                writer.writerow([
                    "provider", "composite_score", "success_rate", "pause_supported", "pause_model", "same_box",
                    "create_ms_median", "pause_ms_median", "pause_ms_p95",
                    "resume_ms_median", "resume_ms_p95", "destroy_ms_median", "total_ms_median",
                ])
                for r in results:
                    summary = r.get("summary", {})
                    pause_s = summary.get("pauseMs", {}) if isinstance(summary.get("pauseMs"), dict) else {}
                    resume_s = summary.get("resumeMs", {}) if isinstance(summary.get("resumeMs"), dict) else {}
                    writer.writerow([
                        r.get("provider"),
                        r.get("compositeScore"),
                        r.get("successRate"),
                        r.get("pauseSupported"),
                        r.get("pauseModel"),
                        r.get("sameBox"),
                        _med(summary, "createMs"),
                        pause_s.get("median"),
                        pause_s.get("p95"),
                        resume_s.get("median"),
                        resume_s.get("p95"),
                        _med(summary, "destroyMs"),
                        _med(summary, "totalMs"),
                    ])
            elif bench == "fs-api":
                writer.writerow([
                    "provider", "file_size", "composite_score", "success_rate",
                    "write_ms_median", "read_ms_median", "delete_ms_median",
                    "rt_ms_median", "rt_ms_p95", "max_file_bytes", "break_reason",
                ])
                for r in results:
                    summary = r.get("summary", {})
                    meta = r.get("meta") or {}
                    size = r.get("fileSize") or ""
                    rt_s = summary.get(f"size{size}Ms", {}) if isinstance(summary.get(f"size{size}Ms"), dict) else {}
                    writer.writerow([
                        r.get("provider"),
                        size,
                        r.get("compositeScore"),
                        r.get("successRate"),
                        _med(summary, f"size{size}WriteMs"),
                        _med(summary, f"size{size}ReadMs"),
                        _med(summary, f"size{size}DeleteMs"),
                        rt_s.get("median"),
                        rt_s.get("p95"),
                        meta.get("maxFileBytes"),
                        meta.get("breakReason"),
                    ])
            elif bench == "cpu":
                writer.writerow([
                    "provider", "size", "composite_score", "success_rate",
                    "single_core_mbps_median", "multi_core_mbps_median", "multi_core_per_vcpu_mbps_median",
                    "scaling_factor_median", "vcpus_median", "single_ms_median", "multi_ms_median",
                ])
                for r in results:
                    summary = r.get("summary", {})
                    writer.writerow([
                        r.get("provider"),
                        r.get("size") or data.get("size"),
                        r.get("compositeScore"),
                        r.get("successRate"),
                        _med(summary, "singleCoreMBps"),
                        _med(summary, "multiCoreMBps"),
                        _med(summary, "multiCorePerVcpuMBps"),
                        _med(summary, "scalingFactor"),
                        _med(summary, "vcpus"),
                        _med(summary, "singleMs"),
                        _med(summary, "multiMs"),
                    ])
            elif bench == "ci-capabilities":
                writer.writerow([
                    "provider", "checks_passed", "checks_total", "checks_passed_pct",
                    "dockerd_passed", "deadline_passed", "failed_checks",
                ])
                for r in results:
                    features = r.get("features") or {}
                    total = len(features)
                    passed = sum(1 for v in features.values() if isinstance(v, dict) and v.get("passed") is True)
                    pct = round((passed / total) * 100) if total else 0
                    failed = [k for k, v in features.items() if isinstance(v, dict) and v.get("passed") is not True]
                    writer.writerow([
                        r.get("provider"),
                        passed,
                        total,
                        pct,
                        (features.get("dockerd") or {}).get("passed"),
                        (features.get("deadline") or {}).get("passed"),
                        ",".join(failed),
                    ])
            elif bench == "oci-tti":
                writer.writerow([
                    "provider", "mechanism", "composite_score", "success_rate",
                    "tti_median_ms", "tti_p95_ms", "tti_p99_ms",
                    "create_ms_median", "marker_ms_median", "destroy_ms_median",
                ])
                for r in results:
                    summary = r.get("summary", {})
                    tti_s = summary.get("ttiMs", {}) if isinstance(summary.get("ttiMs"), dict) else {}
                    writer.writerow([
                        r.get("provider"),
                        r.get("mechanism"),
                        r.get("compositeScore"),
                        r.get("successRate"),
                        tti_s.get("median"),
                        tti_s.get("p95"),
                        tti_s.get("p99"),
                        _med(summary, "createMs"),
                        _med(summary, "markerMs"),
                        _med(summary, "destroyMs"),
                    ])
            elif bench == "criu":
                writer.writerow([
                    "provider", "checks_passed", "checks_total", "checks_passed_pct",
                    "criu_supported", "failed_checks",
                ])
                for r in results:
                    features = r.get("features") or {}
                    total = len(features)
                    passed = sum(1 for v in features.values() if isinstance(v, dict) and v.get("passed") is True)
                    pct = round((passed / total) * 100) if total else 0
                    criu_supported = (
                        (features.get("memory_preserved") or {}).get("passed") is True
                        and (features.get("cross_box_memory") or {}).get("passed") is True
                    )
                    failed = [k for k, v in features.items() if isinstance(v, dict) and v.get("passed") is not True]
                    writer.writerow([
                        r.get("provider"),
                        passed,
                        total,
                        pct,
                        criu_supported,
                        ",".join(failed),
                    ])
    except Exception as exc:
        print(f"Failed to generate stats CSV: {exc}", file=sys.stderr)


def build_benchmark_plan(
    benchmark_name: str,
    provider: str,
    iterations: str,
    concurrency: str,
    base_env: dict[str, str],
    app_dir: Path = APP_DIR,
) -> tuple[list[str], dict[str, str], list[str] | None, Path, Path | None, dict]:
    """Returns (cmd, env, svg_cmd, result_src, svg_src, extra_info) for a benchmark."""
    bench = normalize_benchmark_name(benchmark_name)
    env = {
        **base_env,
        "BENCHSDK_NO_INGEST": "1",
        "NODE_OPTIONS": "--no-warnings",
    }
    extra_info: dict[str, object] = {
        "benchmark_name": bench,
        "provider": provider,
        "iterations": iterations,
        "concurrency": concurrency,
    }

    if bench == "scale":
        run_id = base_env.get("BENCHMARK_RUN_ID") or f"scale-{provider}-{int(time.time())}"
        pause_ms = base_env.get("LIFECYCLE_PAUSE_MS", "0")
        # Without these the coordinator claims no BenchSDK platform worker, and
        # saves its summary to results/scale/latest.json (the image's edit of it).
        for key in ("BENCHMARK_RUN_ID", "BENCHMARKS_PLATFORM_API_KEY", "COMPUTESDK_API_KEY"):
            env.pop(key, None)
        env.update({
            "RUN_ID": run_id,
            "PROVIDER": provider,
            "CONCURRENCY_TARGET": str(concurrency),
            "LIFECYCLE_PAUSE_MS": str(pause_ms),
            "NODE_OPTIONS": "--no-warnings --max-old-space-size=12288",
            "SUBSTRATE_SKIP_EGRESS_POLICY": base_env.get("SUBSTRATE_SKIP_EGRESS_POLICY", "1"),
            "SUBSTRATE_READY_TIMEOUT_MS": base_env.get("SUBSTRATE_READY_TIMEOUT_MS", "110000"),
        })
        extra_info["pause_ms"] = pause_ms
        cmd = ["pnpm", "exec", "tsx", "substrate/scale.ts"]
        result_src = app_dir / "results" / "scale" / "latest.json"
        return cmd, env, None, result_src, None, extra_info

    spec = BENCHMARK_SPECS.get(bench)
    if spec is None:
        raise ValueError(f"Unknown benchmark name: {benchmark_name}")

    if spec.high_concurrency:
        env["NODE_OPTIONS"] = "--no-warnings --max-old-space-size=12288"
        env["SUBSTRATE_SKIP_EGRESS_POLICY"] = base_env.get("SUBSTRATE_SKIP_EGRESS_POLICY", "1")
        if spec.ready_timeout_ms:
            env["SUBSTRATE_READY_TIMEOUT_MS"] = base_env.get("SUBSTRATE_READY_TIMEOUT_MS", spec.ready_timeout_ms)

    for env_key, info_key in (
        ("BURST_COUNT", "burst_count"),
        ("IDLE_MS", "idle_ms"),
        ("BENCH_PAUSE_WAIT_MS", "pause_wait_ms"),
        ("SUBSTRATE_CPU_SIZE", "cpu_size"),
    ):
        if base_env.get(env_key):
            extra_info[info_key] = base_env[env_key]

    cmd = [
        "pnpm", "exec", "tsx", "packages/benchsdk-runner/dist/bin.js", "run",
        spec.bench_file,
        "--iterations", str(iterations),
        "--concurrency", str(concurrency),
        "--provider", provider,
        "--dry-run",
    ]
    svg_cmd = list(spec.svg_cmd) if spec.svg_cmd else None
    result_src = app_dir / spec.result_rel
    svg_src = (app_dir / spec.svg_rel) if spec.svg_rel else None
    return cmd, env, svg_cmd, result_src, svg_src, extra_info


def default_counts(benchmark_name: str) -> tuple[str, str]:
    bench = normalize_benchmark_name(benchmark_name)
    if bench == "scale":
        return "10", "10"
    spec = BENCHMARK_SPECS.get(bench)
    if spec is not None:
        return str(spec.default_iterations), str(spec.default_concurrency)
    return "1", "1"


def main() -> int:
    def handle_signal(signum: int, _) -> None:
        raise Stopped(signum)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    os.chdir(APP_DIR)

    benchmark_name = normalize_benchmark_name(os.environ.get("BENCHMARK_NAME", "burst-tti"))
    provider = os.environ.get("BENCHMARK_PROVIDER", "substrate")
    default_iterations, default_concurrency = default_counts(benchmark_name)
    iterations = os.environ.get("BENCHMARK_ITERATIONS", default_iterations)
    concurrency = os.environ.get("BENCHMARK_CONCURRENCY", default_concurrency)

    try:
        cmd, env, svg_cmd, result_src, svg_src, extra_info = build_benchmark_plan(
            benchmark_name, provider, iterations, concurrency, dict(os.environ)
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return FAILED_EXIT

    print(f"Running ComputeSDK benchmark: {' '.join(cmd)}", flush=True)
    started = time.time()
    exit_status = 0

    log_path = REPORT_DIR / "runner.log"
    proc: subprocess.Popen | None = None
    with log_path.open("w") as log_file:
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
            for line in proc.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()
                log_file.write(line)
            proc.wait()
            exit_status = proc.returncode
        except Stopped as stop:
            print(f"Interrupted by signal {stop.signum}", flush=True)
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
            exit_status = 128 + stop.signum
        except Exception as exc:
            print(f"Benchmark execution failed: {exc}", file=sys.stderr)
            exit_status = FAILED_EXIT

    ended = time.time()

    # Re-generate visual chart
    if exit_status == 0 and svg_cmd:
        try:
            print(f"Generating SVG chart: {' '.join(svg_cmd)}", flush=True)
            subprocess.run(svg_cmd, check=True, env=env)
        except Exception as exc:
            print(f"Warning: SVG generation failed: {exc}", file=sys.stderr)

    # Collect artifacts to /reports
    if result_src.is_file():
        shutil.copy2(result_src, REPORT_DIR / "results.json")
        generate_stats_csv(benchmark_name, REPORT_DIR / "results.json", REPORT_DIR / "computesdk_stats.csv")

    if svg_src and svg_src.is_file():
        shutil.copy2(svg_src, REPORT_DIR / svg_src.name)

    spec = BENCHMARK_SPECS.get(benchmark_name)
    if spec:
        for src_rel, dst_rel in spec.extra_artifact_dirs:
            src_dir = APP_DIR / src_rel
            if src_dir.is_dir():
                shutil.copytree(src_dir, REPORT_DIR / dst_rel, dirs_exist_ok=True)

    write_run_json(started, ended, exit_status, extra_info)

    # Upload to GCS if configured
    bucket = os.environ.get("REPORT_BUCKET")
    if bucket:
        prefix = os.environ.get("REPORT_PREFIX", DEFAULT_PREFIX)
        folder = os.environ.get("BENCHMARK_REPORT_FOLDER", "default")
        run_id = os.environ.get("BENCHMARK_RUN_ID", "")
        dest_folder = f"{run_id}/{folder}" if run_id else folder
        if not upload(bucket, prefix, dest_folder):
            return UPLOAD_FAILED_EXIT

    return exit_status


if __name__ == "__main__":
    sys.exit(main())
