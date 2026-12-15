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

"""Runs a case of type swebench: SWE-bench Verified RL simulated trainer or
evaluation benchmark driving ate-env-api or Substrate directly via
swebench-loader."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
from pathlib import Path
from string import Template
from typing import Callable

from ... import LABEL_RE, RUNNER_DIR, images, reports, workloads
from ...control_planes import worker_pool
from ...infra.cluster import Cluster
from ...infra.cluster_configs import ClusterConfig, from_infra
from ...log import log
from ...process import output, stream
from ...reports import run_info
from ...scenarios.install import AGENT_SANDBOX, INSTALL, SUBSTRATE, control_plane, sandbox_class
from .. import jobs
from .. import ate_env

TYPE = "swebench"
JOB = "swebench-loader"
NAMESPACE = jobs.NAMESPACE
MANIFEST = Path(__file__).resolve().parent / "manifests" / "job.yaml.tmpl"

# Available execution modes
MODES = ("eval", "steps", "open-loop")
ACCESS_PATHS = ("ate-env-api", "direct", "sdk")
BACKENDS = ("substrate", "agent-sandbox")
STRATEGIES = ("none", "naive", "sliding", "pipelined")
PARK_MODES = ("suspend", "suspend-sync", "suspend-async", "delete", "fork", "none")

DEFAULT_MODE = "eval"
DEFAULT_ACCESS = "ate-env-api"
DEFAULT_BACKEND = "substrate"
DEFAULT_PARK = "suspend"
DEFAULT_WIDTH = 5
DEFAULT_IMAGES = 5
DEFAULT_TASKS_PER_IMAGE = 1
DEFAULT_ROLLOUTS = 2
DEFAULT_STEPS = 4
DEFAULT_TRAJECTORY = "swebench-gold"
DEFAULT_DATASET = "/app/data/dataset-smoke.jsonl"
DEFAULT_EXCLUDE_FILE = "/app/data/offline-exclusions.txt"
DEFAULT_ACTOR_MEMORY = "4Gi"
DEFAULT_ACTOR_CPU = "2"
DEFAULT_TIMEOUT_SECS = 3600
POD_START_TIMEOUT_SECS = 300

LOADER_IMAGE_NAME = "swebench-loader"
IMAGE_FILES = [images.WORKLOADS_IMAGES]

KEYS = {
    "infra",
    INSTALL,
    "access",
    "backend",
    "mode",
    "images",
    "tasks-per-image",
    "rollouts",
    "steps",
    "strategy",
    "window-size",
    "park",
    "park-each",
    "width",
    "trajectory",
    "dataset",
    "exclude-file",
    "workers",
    "actor-memory",
    "actor-cpu",
    "timeout",
    "extra-args",
}


class SwebenchError(RuntimeError):
    pass


class SwebenchTimeout(SwebenchError):
    pass


def missing_requirements() -> list[str]:
    loader = next(image for image in images.read_images(*IMAGE_FILES) if image.name == LOADER_IMAGE_NAME)
    submodules = [f"the {submodule} submodule" for submodule in images.missing_submodules(loader)]
    return images.missing_requirements() + ate_env.missing_requirements() + submodules


def check_case(name: str, case: dict, deploy_workloads: bool) -> dict:
    if not LABEL_RE.fullmatch(name):
        raise ValueError(f"case name {name!r} is not a valid label value")
    options = case.get(TYPE)
    if not isinstance(options, dict):
        raise ValueError(f"case {name} has no `{TYPE}` mapping")
    unknown = options.keys() - KEYS
    if unknown:
        raise ValueError(f"case {name}'s `{TYPE}` has unknown {', '.join(sorted(unknown))}")
    if control_plane(case) is None:
        raise ValueError(f"case {name}'s `{TYPE}.{INSTALL}` must name {SUBSTRATE} or {AGENT_SANDBOX}, which run it")

    mode = options.get("mode", DEFAULT_MODE)
    if mode not in MODES:
        raise ValueError(f"case {name}'s `{TYPE}.mode` must be one of {', '.join(MODES)}, got {mode!r}")

    access = options.get("access", DEFAULT_ACCESS)
    if access not in ACCESS_PATHS:
        raise ValueError(f"case {name}'s `{TYPE}.access` must be one of {', '.join(ACCESS_PATHS)}, got {access!r}")

    backend = options.get("backend", DEFAULT_BACKEND)
    if backend not in BACKENDS:
        raise ValueError(f"case {name}'s `{TYPE}.backend` must be one of {', '.join(BACKENDS)}, got {backend!r}")

    park = options.get("park", DEFAULT_PARK)
    if park not in PARK_MODES:
        raise ValueError(f"case {name}'s `{TYPE}.park` must be one of {', '.join(PARK_MODES)}, got {park!r}")

    strategy = options.get("strategy")
    if strategy and strategy not in STRATEGIES:
        raise ValueError(f"case {name}'s `{TYPE}.strategy` must be one of {', '.join(STRATEGIES)}, got {strategy!r}")

    workers = options.get("workers", {})
    if not isinstance(workers, dict):
        raise ValueError(f"case {name}'s `{TYPE}.workers` must be a mapping")
    worker_count = workers.get("count", DEFAULT_WIDTH)
    if not isinstance(worker_count, int) or isinstance(worker_count, bool) or worker_count < 1:
        raise ValueError(f"case {name}'s `{TYPE}.workers.count` must be a positive integer, got {worker_count!r}")

    return {
        **case,
        TYPE: {
            "mode": mode,
            "access": access,
            "backend": backend,
            "park": park,
            "width": options.get("width", DEFAULT_WIDTH),
            "images": options.get("images", DEFAULT_IMAGES),
            "tasks-per-image": options.get("tasks-per-image", DEFAULT_TASKS_PER_IMAGE),
            "rollouts": options.get("rollouts", DEFAULT_ROLLOUTS),
            "steps": options.get("steps", DEFAULT_STEPS),
            "strategy": strategy,
            "window-size": options.get("window-size"),
            "park-each": options.get("park-each", False),
            "trajectory": options.get("trajectory", DEFAULT_TRAJECTORY),
            "dataset": options.get("dataset", DEFAULT_DATASET),
            "exclude-file": options.get("exclude-file", DEFAULT_EXCLUDE_FILE),
            "workers": {"count": worker_count, **workers},
            "actor-memory": options.get("actor-memory", DEFAULT_ACTOR_MEMORY),
            "actor-cpu": options.get("actor-cpu", DEFAULT_ACTOR_CPU),
            "timeout": options.get("timeout", DEFAULT_TIMEOUT_SECS),
            "extra-args": options.get("extra-args", []),
            **{k: v for k, v in options.items() if k not in ("mode", "access", "backend", "park", "workers")},
        },
    }


def cluster_config(name: str, case: dict) -> ClusterConfig:
    return from_infra(name, f"{TYPE}.infra", case[TYPE].get("infra"))


def loader_run_id(run_id: str) -> str:
    """swebench-loader requires -run-id to be a DNS label of at most 20 characters."""
    clean = run_id.lower().replace("_", "-")
    if len(clean) <= 20:
        return clean
    import hashlib
    h = hashlib.sha256(clean.encode()).hexdigest()[:6]
    prefix = clean[:13].rstrip("-")
    return f"{prefix}-{h}"


def build_loader_args(options: dict, run_id: str) -> list[str]:
    endpoint = "ate-env-api.ate-env.svc.cluster.local:7777" if options["access"] == "ate-env-api" else "api.ate-system.svc.cluster.local:443"
    args = [
        f"-endpoint={endpoint}",
        f"-access={options['access']}",
        f"-backend={options['backend']}",
        f"-mode={options['mode']}",
        f"-dataset={options['dataset']}",
        f"-exclude-file={options['exclude-file']}",
        f"-trajectory={options['trajectory']}",
        f"-images={options['images']}",
        f"-width={options['width']}",
        f"-run-id={loader_run_id(run_id)}",
        "-out=/work/events.jsonl",
    ]
    if options["mode"] == "eval":
        args.append(f"-tasks-per-image={options['tasks-per-image']}")
    elif options["mode"] == "steps":
        args.append(f"-rollouts={options['rollouts']}")
        if options.get("strategy"):
            args.append("-steps=1")
            args.append(f"-strategy={options['strategy']}")
            if options.get("window-size"):
                args.append(f"-window-size={options['window-size']}")
        else:
            args.append(f"-steps={options['steps']}")
            args.append(f"-park={options['park']}")
        if options.get("park-each"):
            args.append("-park-each")

    for extra in options.get("extra-args", []):
        args.append(extra)

    return args


def wait_started(cluster: Cluster, job_name: str) -> None:
    log(f"swebench: waiting for {job_name} pod to start")
    deadline = time.monotonic() + POD_START_TIMEOUT_SECS
    phase = cluster.kubectl(
        "get", "pods", f"--selector=job-name={job_name}", "-o=jsonpath={.items[0].status.phase}", namespace=NAMESPACE
    )
    while time.monotonic() < deadline:
        res = subprocess.run(phase, capture_output=True, text=True)
        if res.stdout in ("Running", "Succeeded", "Failed"):
            return
        time.sleep(2)
    raise SwebenchError(f"the {job_name} pod did not start within {POD_START_TIMEOUT_SECS}s")


def wait_for_job(cluster: Cluster, job_name: str, timeout: int, stop_logs: Callable[[int], None]) -> None:
    log("swebench: waiting for the run to finish")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            ended = jobs.job_status(cluster, job_name, NAMESPACE)
        except jobs.StatusUnread:
            ended = None
        if ended:
            stop_logs(10)
            if ended == "Failed":
                raise SwebenchError(f"{job_name} failed: {jobs.logs_hint(cluster, job_name, NAMESPACE)}")
            log(f"swebench: {job_name} completed successfully")
            return
        time.sleep(5)
    raise SwebenchTimeout(f"swebench timed out after {timeout}s; the Job is left running")


def generate_readme(summary_path: Path, report_path: Path, run_id: str, case_name: str) -> str:
    lines = [f"# swebench, run {run_id}", ""]
    if summary_path.is_file():
        try:
            data = json.loads(summary_path.read_text())
            lines.append(f"- **Result:** passed (exit 0)")
            lines.append(f"- **Mode:** {data.get('mode', '-')}")
            lines.append(f"- **Tasks:** {data.get('tasks', 0)} (failed: {data.get('failed', 0)}, rewarded: {data.get('rewarded', 0)})")
            lines.append(f"- **Reward Rate:** {data.get('reward_rate', 0):.3f}")
            lines.append(f"- **Run Duration:** {data.get('run_ms', 0) / 1000.0:.1f}s")
            lines.append("")
            lines.append("## Results")
            lines.append("")
            lines.append("| Metric / Event | Count | Failed | p50 (ms) | p90 (ms) | p95 (ms) | Max (ms) |")
            lines.append("|---|---|---|---|---|---|---|")
            for stat in data.get("stats", []):
                name = stat.get("name") or stat.get("event", "-")
                lines.append(
                    f"| `{name}` | {stat.get('count', 0)} | {stat.get('failed', 0)} | "
                    f"{stat.get('p50_ms', 0):.1f} | {stat.get('p90_ms', 0):.1f} | {stat.get('p95_ms', 0):.1f} | {stat.get('max_ms', 0):.1f} |"
                )
            if "rl_step_breakdown" in data:
                rl = data["rl_step_breakdown"]
                lines.append("")
                lines.append("### RL Step Breakdown")
                lines.append(f"- **Rollout Gen p50:** {rl.get('rollout_gen_p50_ms', 0):.1f} ms")
                lines.append(f"- **Env Wait p50:** {rl.get('env_wait_p50_ms', 0):.1f} ms")
                lines.append(f"- **Env Overhead:** {rl.get('env_overhead_pct', 0)}%")
                lines.append(f"- **Dominant Bottleneck:** {rl.get('dominant_bottleneck', '-')}")
        except Exception:
            pass

    if report_path.is_file():
        lines.append("")
        lines.append("```text")
        lines.append(report_path.read_text().strip())
        lines.append("```")

    return "\n".join(lines) + "\n"


def run(
    cluster: Cluster,
    name: str,
    case: dict,
    run_id: str | None = None,
    *,
    image_repo: str,
    deploy_workloads: bool = True,
    report_bucket: str | None = None,
    report_prefix: str = reports.REPORT_PREFIX,
    test_case: str | None = None,
    repeat: int = 0,
    warmup: int = 0,
    keeps_bucket: bool = False,
    **_kwargs: object,
) -> None:
    case = check_case(name, case, deploy_workloads)
    options = case[TYPE]
    run_id = run_id or f"swebench-{int(time.time())}"
    bucket = report_bucket or cluster.bucket
    job_name = f"{JOB}-{name}".lower().replace("_", "-")[:50]

    reports.refuse_reused(bucket, report_prefix, run_id, name)

    # 1. Deploy ate-env if required
    on_env = options["access"] == "ate-env-api"
    if on_env and deploy_workloads:
        ate_env.deploy_base(
            cluster,
            image_repo,
            sandbox_class(case),
            options["workers"]["count"],
            actor_memory=options["actor-memory"],
            actor_cpu=options["actor-cpu"],
        )

    # 2. Pin swebench-loader image
    loader_image = images.pin(images.image_ref(images.WORKLOADS_IMAGES, image_repo, LOADER_IMAGE_NAME))

    # 3. Format Job template values
    loader_args = build_loader_args(options, run_id)
    values = {
        "JOB_NAME": job_name,
        "NAMESPACE": NAMESPACE,
        "RUNNER_KSA": cluster.runner_ksa,
        "LOADER_IMAGE": loader_image,
        "LOADER_ARGS": json.dumps(loader_args),
        "ACTIVE_DEADLINE_SECS": str(options["timeout"]),
        "SUBSTRATE_ENV_AUTH_TOKEN": "",
        "BENCHMARK_REPORT_BUCKET": bucket,
        "BENCHMARK_REPORT_PREFIX": report_prefix,
        "BENCHMARK_RUN_ID": run_id,
        "BENCHMARK_REPORT_FOLDER": name,
    }

    cluster.apply_namespace(NAMESPACE)

    # 4. Clean up any previous job
    log(f"swebench: deleting any previous {job_name}")
    stream(
        cluster.kubectl(
            "delete", "job", job_name, "--ignore-not-found", "--cascade=foreground", "--wait", namespace=NAMESPACE
        )
    )

    log(
        f"swebench: running {name} ({options['mode']} mode, {options['images']} images, width {options['width']}):\n"
        f"  loader: {loader_image}\n"
        f"  args: {' '.join(loader_args)}\n"
        f"  reports: gs://{bucket}/{report_prefix}/{run_id}/{name}/"
    )

    # 5. Apply Job
    job_manifest = Template(MANIFEST.read_text()).substitute(values)
    stream(cluster.kubectl("apply", "-f", "-"), input=job_manifest)

    # 6. Stream logs and wait for completion
    try:
        wait_started(cluster, job_name)
        with jobs.follow_logs(cluster, job_name, NAMESPACE) as stop_logs:
            wait_for_job(cluster, job_name, options["timeout"], stop_logs)
    finally:
        # Collect logs and reports
        reports.upload_logs(cluster, NAMESPACE, (job_name,), bucket, report_prefix, run_id, name)
        reports.download_reports(bucket, report_prefix, run_id, name)

        local_dir = reports.REPORTS_DIR / run_id / name
        readme_path = local_dir / "README.md"
        summary_file = local_dir / "summary.json"
        summary_jsonl = local_dir / "summary.jsonl"
        report_file = local_dir / "report.txt"
        if not readme_path.is_file() and (summary_file.is_file() or report_file.is_file()):
            readme_path.write_text(generate_readme(summary_file, report_file, run_id, name))
        if summary_file.is_file():
            try:
                data = json.loads(summary_file.read_text())
                jsonl_content = json.dumps(data) + "\n"
                if not summary_jsonl.is_file():
                    summary_jsonl.write_text(jsonl_content)
                if bucket:
                    from google.cloud import storage
                    storage.Client().bucket(bucket).blob(f"{report_prefix}/{run_id}/{name}/summary.jsonl").upload_from_string(jsonl_content)
            except Exception as e:
                log(f"swebench: could not prepare summary.jsonl: {e}", "WARNING")
