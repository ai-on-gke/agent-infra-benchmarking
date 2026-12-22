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

"""Runs a case of type locust as the locust master and boomer worker Jobs of
locust/manifests/, on a worker pool and workload deployed for it, or on a
cloud provider of PROVIDER_KEYS that its worker's `provider` names, and waits
for both. Every key of the case's `locust.master` and `locust.worker` becomes
`--key=value` on that process, or `--key` for true."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from string import Template
from typing import Callable

from .. import LABEL_RE, RUNNER_DIR, images, reports, workloads
from ..control_planes import agent_sandbox, worker_pool
from ..infra.cluster import Cluster
from ..infra.cluster_configs import CommonCluster, MockLlmCluster, from_infra
from ..log import ON_CLOUD_RUN, log
from ..phases import around
from ..process import stream
from ..reports import run_info
from ..workloads import openclaw
from ..scenarios.install import AGENT_SANDBOX, INSTALL, SUBSTRATE, control_plane, sandbox_class
from . import jobs

MANIFESTS_DIR = RUNNER_DIR.parent / "locust" / "manifests"
# The master image's tests/: a locustfile per user class, and the modules they
# share, named with a leading underscore.
LOCUSTFILES_DIR = RUNNER_DIR.parent / "locust" / "master-image" / "tests"
# Have to match metadata.name and namespace in the manifests.
MASTER_JOB = "locust-master"
WORKER_JOB = "boomer-worker"
# The ConfigMap the master reads its run-info from, applied after its Job.
RUN_INFO_CONFIGMAP = "benchmark-run-info"
NAMESPACE = jobs.NAMESPACE
MASTER_HOST = f"{MASTER_JOB}.{NAMESPACE}.svc.cluster.local"
# The user class a case runs unless it states its own `user-class`: the
# master's locustfile and the worker's --user-class.
DEFAULT_USER_CLASS = "runworkload"
POD_START_TIMEOUT_SECS = 300
# How long an early-applied master waits for its boomer workers: it starts
# before the worker pool and golden snapshots deploy (minutes), so the
# usual pod-start budget would expire before the worker Job is applied.
EXPECT_WORKERS_MAX_WAIT_SECS = 1800
WAIT_TIMEOUT_SECS = 3600
# How long the Jobs' status may be unreadable before the run is given up on;
# a zonal cluster's API is down for minutes while GKE patches its control plane.
STATUS_ERROR_LIMIT_SECS = 600
# How long a stopped run's master gets to stop the worker, write its CSVs and
# upload them: its terminationGracePeriodSeconds and a margin.
STOP_TIMEOUT_SECS = 150
# The share of requests, 0 to 1, a case may fail before its run counts as
# failed, unless it states its own `max-failure-ratio`. With
# --exit-code-on-error 0 one failed request no longer fails the run; this does.
DEFAULT_MAX_FAILURE_RATIO = 0.01
# The worker's --atespace default, which its actors are created in unless the
# case's `worker` sets `atespace`.
ACTOR_ATESPACE = "benchmark"
# The worker's --suspend-mode values on substrate, the first unless the case's
# `worker` sets one, so the run records it.
SUSPEND_MODES = ("async", "sync")
# The case's mapping of its type, and what it may state.
TYPE = "locust"
KEYS = {
    "infra",
    INSTALL,
    "user-class",
    "workers",
    "locust-workers",
    "actor-memory",
    "max-failure-ratio",
    "recording",
    "master",
    "worker",
}
# What `workers` may state: the pool's replicas and each one's limits.
WORKERS_KEYS = {"count", "limits"}
RECORDING_KEYS = {"name", "timing"}
# The workloads whose worker can send a recorded conversation's turns.
RECORDING_WORKLOADS = {"claude-code", "openclaw"}
WORKER_LIMITS = ("cpu", "memory")
# Of a worker's memory limit, what substrate keeps out of the room its actors
# share.
WORKER_RESERVED_MIB = 64
# The images.json files of the images a run pulls.
IMAGE_FILES = [images.LOCUST_IMAGES, images.WORKLOADS_IMAGES]
# The cloud providers a case's `worker.provider` may name, and the API keys
# each needs, read from the scenario-runner's environment and handed to the
# worker in the Secret PROVIDER_SECRET; have to match worker-job.yaml's env.
PROVIDER_KEYS = {"e2b": ("E2B_API_KEY",), "modal": ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET")}
PROVIDER_SECRET = "boomer-worker-providers"
# The worker's --e2b-api-url default.
E2B_API_URL = "https://api.e2b.app"
# What only a case on a control plane may state: its sandboxes are the cloud
# provider's, sized by the worker's flags.
CONTROL_PLANE_KEYS = {INSTALL, "workers", "actor-memory", "recording"}


class LocustError(RuntimeError):
    pass


class LocustStillRunning(LocustError):
    """The run may still be going: it outlived WAIT_TIMEOUT_SECS, or its Jobs'
    status could not be read. Its actors are left alone. On a dev infra the
    next run would recreate the pool under it, so a series on one stops here."""


class LocustTimeout(LocustStillRunning):
    """The run outlived WAIT_TIMEOUT_SECS."""


def missing_requirements() -> list[str]:
    missing = images.missing_requirements() + worker_pool.missing_requirements()
    return list(dict.fromkeys(missing + workloads.missing_requirements()))


def user_classes() -> list[str]:
    """The user classes the master has a locustfile for."""
    return sorted(path.stem for path in LOCUSTFILES_DIR.glob("*.py") if not path.name.startswith("_"))


def provider_name(case: dict) -> str | None:
    """The cloud provider the case's worker names, or else the control plane it
    installs; None for neither."""
    worker = case[TYPE].get("worker") or {}
    return worker.get("provider") if worker.get("provider") in PROVIDER_KEYS else control_plane(case)


def flag_value(value: object) -> str:
    # As jq's string interpolation spells it: false, null, compact JSON.
    return value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))


def flags(values: dict) -> list[str]:
    return [f"--{key}" if value is True else f"--{key}={flag_value(value)}" for key, value in values.items()]


def check_case(name: str, case: dict, deploy_workloads: bool) -> dict:
    """The case with its defaults filled in."""
    if not LABEL_RE.fullmatch(name):
        raise ValueError(f"case name {name!r} is not a valid label value")
    options = case.get(TYPE)
    if not isinstance(options, dict):
        raise ValueError(f"case {name} has no `{TYPE}` mapping")
    unknown = options.keys() - KEYS
    if unknown:
        raise ValueError(f"case {name}'s `{TYPE}` has unknown {', '.join(sorted(unknown))}")
    worker = options.get("worker")
    if worker is None:
        worker = {}
    if not isinstance(worker, dict):
        raise ValueError(f"case {name}'s `{TYPE}.worker` must be a mapping of flags")
    if "provider" in worker:
        return check_cloud_case(name, case, worker)
    if control_plane(case) is None:
        raise ValueError(
            f"case {name}'s `{TYPE}.{INSTALL}` must name {SUBSTRATE} or {AGENT_SANDBOX}, which run it, or its"
            f" `{TYPE}.worker.provider` one of {', '.join(PROVIDER_KEYS)}"
        )
    master = check_common(name, options)
    template = worker.get("workload-template") or worker.get("workload-name") or worker.get("sweperf-template")
    if deploy_workloads:
        if not template:
            raise ValueError(
                f"case {name}'s `{TYPE}.worker` names no `workload-template`, `workload-name`, or `sweperf-template` to deploy"
            )
        workloads.check_templates([template])
    workload = worker.get("workload-name") or template
    memory = options.get("actor-memory", workloads.default_actor_memory(workload))
    if not isinstance(memory, str) or workloads.memory_mib(memory) is None:
        raise ValueError(
            f"case {name}'s `{TYPE}.actor-memory` must be a Kubernetes memory quantity such as 512Mi, got {memory!r}"
        )
    on = sandbox_class(case)
    need = workloads.min_actor_memory_mib(workload, on)
    if need and workloads.memory_mib(memory) < need:
        raise ValueError(
            f"case {name}'s `{TYPE}.actor-memory` {memory} is less than {workload} needs on {on}, {need}Mi"
        )
    workers = check_workers(name, options.get("workers"), memory, control_plane(case), on)
    recording = check_recording(name, options.get("recording"), workload)
    if recording:
        worker = {**worker, f"{workload}-turns-url": openclaw.recording_turns_url(recording["name"])}
    if control_plane(case) == SUBSTRATE:
        worker = {"suspend-mode": SUSPEND_MODES[0], **worker}
        if worker["suspend-mode"] not in SUSPEND_MODES:
            raise ValueError(
                f"case {name}'s `{TYPE}.worker.suspend-mode` must be {' or '.join(SUSPEND_MODES)},"
                f" got {worker['suspend-mode']!r}"
            )
    elif "suspend-mode" in worker:
        raise ValueError(f"case {name}'s `{TYPE}.worker.suspend-mode` is substrate's, and {control_plane(case)} has none")
    config = cluster_config(name, case)
    # mock-llm's pods select and tolerate only its pool, and stay pending without it.
    if template in workloads.MOCK_LLM_TEMPLATES and not isinstance(config, MockLlmCluster):
        raise ValueError(
            f"case {name}'s workload {template} calls mock-llm, which runs on a pool of its own:"
            f" set `{TYPE}.infra.cluster.configuration: {MockLlmCluster.CONFIGURATION}`"
        )
    filled = {"workers": workers, "actor-memory": memory, **({"recording": recording} if recording else {})}
    return checked(case, master, worker, **filled)


def check_cloud_case(name: str, case: dict, worker: dict) -> dict:
    """check_case's case of a cloud provider, whose worker creates its
    sandboxes from the provider's own template: nothing is installed or
    deployed for it."""
    options = case[TYPE]
    if worker["provider"] not in PROVIDER_KEYS:
        raise ValueError(
            f"case {name}'s `{TYPE}.worker.provider` must be one of {', '.join(PROVIDER_KEYS)}, got"
            f" {worker['provider']!r}; {SUBSTRATE} and {AGENT_SANDBOX} are named by `{TYPE}.{INSTALL}`"
        )
    stated = options.keys() & CONTROL_PLANE_KEYS
    if stated:
        raise ValueError(
            f"case {name}'s `{TYPE}` states {', '.join(sorted(stated))}, which {worker['provider']} has none of"
        )
    if not worker.get("workload-name") or not worker.get("workload-template"):
        raise ValueError(
            f"case {name}'s `{TYPE}.worker` must state `workload-name` and `workload-template`, the"
            f" {worker['provider']} template that runs it"
        )
    if "suspend-mode" in worker:
        raise ValueError(
            f"case {name}'s `{TYPE}.worker.suspend-mode` is substrate's, and {worker['provider']} has none"
        )
    master = check_common(name, options)
    cluster_config(name, case)
    return checked(case, master, worker)


def check_common(name: str, options: dict) -> dict:
    """Checks what every case states, and returns its master's flags."""
    user_class = options.get("user-class", DEFAULT_USER_CLASS)
    if user_class not in user_classes():
        raise ValueError(
            f"case {name}'s `{TYPE}.user-class` must be one the master has a locustfile for,"
            f" {' or '.join(user_classes())}, got {user_class!r}"
        )
    master = options.get("master")
    if not isinstance(master, dict):
        raise ValueError(f"case {name}'s `{TYPE}.master` must be a mapping of flags")
    if "run-time" not in master or "users" not in master:
        raise ValueError(f"case {name}'s `{TYPE}.master` must state `run-time` and `users`")
    ratio = options.get("max-failure-ratio", DEFAULT_MAX_FAILURE_RATIO)
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 <= ratio <= 1:
        raise ValueError(f"case {name}'s `{TYPE}.max-failure-ratio` must be a number from 0 to 1, got {ratio!r}")
    pods = options.get("locust-workers", 1)
    if not isinstance(pods, int) or isinstance(pods, bool) or pods < 1:
        raise ValueError(f"case {name}'s `{TYPE}.locust-workers` must be a whole number from 1, got {pods!r}")
    return master


def checked(case: dict, master: dict, worker: dict, **filled: object) -> dict:
    """The case with its defaults and what was filled in. spawn-rate defaults
    to the user count, putting the whole load on at once."""
    return {
        **case,
        TYPE: {
            "user-class": DEFAULT_USER_CLASS,
            "max-failure-ratio": DEFAULT_MAX_FAILURE_RATIO,
            "locust-workers": 1,
            **case[TYPE],
            **filled,
            "master": {**master, "spawn-rate": master.get("spawn-rate", master["users"])},
            "worker": worker,
        },
    }


def check_workers(name: str, workers: object, actor_memory: str, provider: str, on: str | None = None) -> dict:
    """The case's `workers` with its count filled in, 1 by default. Its
    `limits` are substrate's alone, as agent-sandbox has no workers of its
    own to bound."""
    where = f"case {name}'s `{TYPE}.workers"
    workers = {} if workers is None else workers
    if not isinstance(workers, dict) or workers.keys() - WORKERS_KEYS:
        raise ValueError(f"{where}` must be a mapping of {', '.join(sorted(WORKERS_KEYS))}, got {workers!r}")
    count = workers.get("count", 1)
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise ValueError(f"{where}.count` must be a whole number, got {count!r}")
    limits = workers.get("limits")
    if limits is None:
        return {"count": count}
    if not isinstance(limits, dict) or not limits or limits.keys() - set(WORKER_LIMITS):
        raise ValueError(f"{where}.limits` must be a mapping of {' or '.join(WORKER_LIMITS)}, got {limits!r}")
    if provider != SUBSTRATE:
        raise ValueError(f"{where}.limits` are substrate's worker limits, and {provider} has none")
    cpu, memory = limits.get("cpu"), limits.get("memory")
    if cpu is not None and (not isinstance(cpu, str) or not workloads.CPU_RE.fullmatch(cpu)):
        raise ValueError(f"{where}.limits.cpu` must be a quoted cpu quantity such as \"2\" or \"1500m\", got {cpu!r}")
    if memory is not None:
        if not isinstance(memory, str) or workloads.memory_mib(memory) is None:
            raise ValueError(f"{where}.limits.memory` must be a Kubernetes memory quantity such as 1Gi, got {memory!r}")
        # The scheduler would find no worker with room for any actor.
        room, booked = workloads.memory_mib(memory) - WORKER_RESERVED_MIB, booked_mib(actor_memory, on)
        if room < booked:
            raise ValueError(
                f"{where}.limits.memory` {memory} leaves no room for one actor of {actor_memory}, which books"
                f" {booked:g}Mi on {on}; substrate keeps {WORKER_RESERVED_MIB}Mi of each worker's limit"
            )
    return {"count": count, "limits": limits}


def check_recording(name: str, recording: object, workload: str | None) -> dict | None:
    """The case's `recording` with its timing filled in: the conversation,
    recorded with the recorder's run.sh, that mock-llm replays and the worker
    sends the turns of."""
    if recording is None:
        return None
    where = f"case {name}'s `{TYPE}.recording"
    if not isinstance(recording, dict) or recording.keys() - RECORDING_KEYS or not isinstance(recording.get("name"), str):
        raise ValueError(f"{where}` must be a mapping of a `name` and optionally `timing`, got {recording!r}")
    timing = recording.get("timing", openclaw.REPLAY_TIMINGS[0])
    if timing not in openclaw.REPLAY_TIMINGS:
        raise ValueError(f"{where}.timing` must be {' or '.join(openclaw.REPLAY_TIMINGS)}, got {timing!r}")
    if workload not in RECORDING_WORKLOADS:
        raise ValueError(f"{where}` is for {' or '.join(sorted(RECORDING_WORKLOADS))}, not {workload}")
    return {"name": recording["name"], "timing": timing}


def booked_mib(actor_memory: str, on: str | None) -> float:
    """What placing an actor of actor_memory books of its worker's memory: its
    limit, and on microvm the VMM's 128Mi plus 8Mi per GiB of it."""
    mib = workloads.memory_mib(actor_memory)
    return mib + 128 + 8 * mib / 1024 if on == "microvm" else mib


def cluster_config(name: str, case: dict) -> CommonCluster:
    """The cluster the case runs on: its `locust.infra.cluster`, common or
    openclaw."""
    return from_infra(
        name,
        f"{TYPE}.infra",
        case[TYPE].get("infra"),
        (CommonCluster, MockLlmCluster),
    )


def master_args(options: dict, expect_workers_max_wait: int = POD_START_TIMEOUT_SECS) -> list[str]:
    """The master's arguments, of the case's checked `locust`."""
    return [
        "-f",
        f"/app/tests/{options['user-class']}.py",
        "--headless",
        "--master",
        "--expect-workers",
        str(options["locust-workers"]),
        "--expect-workers-max-wait",
        str(expect_workers_max_wait),
        # run_master.py judges the run by its max-failure-ratio instead.
        "--exit-code-on-error",
        "0",
        *flags(options["master"]),
    ]


def worker_args(options: dict) -> list[str]:
    return [f"--master-host={MASTER_HOST}", f"--user-class={options['user-class']}", *flags(options["worker"])]


def apply(cluster: Cluster, manifest: str) -> None:
    # Without --namespace, which kubectl would refuse worker-job.yaml's
    # RoleBinding in ate-system over.
    stream(cluster.kubectl("apply", "-f", "-"), input=manifest)


def render(manifest: str, values: dict[str, str]) -> str:
    return Template((MANIFESTS_DIR / manifest).read_text()).substitute(values)


def wait_master_ready(cluster: Cluster) -> None:
    """Boomer tries the master once at startup and doesn't retry, so the worker
    goes in only once this returns."""
    log(f"locust: waiting for the {MASTER_JOB} pod to be ready")
    deadline = time.monotonic() + POD_START_TIMEOUT_SECS
    ready = cluster.kubectl(
        "get",
        "pods",
        f"--selector=job-name={MASTER_JOB}",
        '-o=jsonpath={.items[0].status.conditions[?(@.type=="Ready")].status}',
        namespace=NAMESPACE,
    )
    while time.monotonic() < deadline:
        if subprocess.run(ready, capture_output=True, text=True).stdout == "True":
            return
        try:
            ended = jobs.job_status(cluster, MASTER_JOB, NAMESPACE)
        except jobs.StatusUnread:
            ended = None
        if ended:
            hint = jobs.logs_hint(cluster, MASTER_JOB, NAMESPACE)
            raise LocustError(f"{MASTER_JOB} ended before it was ready: {hint}")
        time.sleep(2)
    try:
        stream(cluster.kubectl("describe", "job", MASTER_JOB, namespace=NAMESPACE))
    except subprocess.CalledProcessError:
        pass
    raise LocustError(f"the {MASTER_JOB} pod was not ready within {POD_START_TIMEOUT_SECS}s")


def wait_for_jobs(cluster: Cluster, stop_logs: Callable[[int], None]) -> None:
    """Waits for both Jobs to end rather than the first to fail, as each one's
    log is part of the run. Gives up as LocustStillRunning once the Jobs
    cannot be read for STATUS_ERROR_LIMIT_SECS, rather than wait out the hour
    on a run whose state is unknown."""
    log("locust: waiting for the run to finish")
    deadline = time.monotonic() + WAIT_TIMEOUT_SECS
    unread_since = None
    while time.monotonic() < deadline:
        try:
            statuses = {job: jobs.job_status(cluster, job, NAMESPACE) for job in (MASTER_JOB, WORKER_JOB)}
        except jobs.StatusUnread as exc:
            unread_since = unread_since or time.monotonic()
            if time.monotonic() - unread_since >= STATUS_ERROR_LIMIT_SECS:
                raise LocustStillRunning(
                    f"the Jobs' status could not be read for {STATUS_ERROR_LIMIT_SECS}s ({exc}); they may still be"
                    " running"
                ) from None
            time.sleep(5)
            continue
        unread_since = None
        if all(statuses.values()):
            stop_logs(10)
            failed = [job for job, status in statuses.items() if status != "Complete"]
            if failed:
                hints = "; ".join(jobs.logs_hint(cluster, job, NAMESPACE) for job in failed)
                raise LocustError(f"{' and '.join(failed)} failed: {hints}")
            log(f"locust: {MASTER_JOB} and {WORKER_JOB} completed: {jobs.logs_hint(cluster, MASTER_JOB, NAMESPACE)}")
            return
        time.sleep(5)
    raise LocustTimeout(f"timed out after {WAIT_TIMEOUT_SECS}s; the Jobs are left running")


def stop_run(cluster: Cluster) -> bool:
    """Stops a run the scenario-runner was interrupted in, and returns whether
    both Jobs are gone. Deleting the master Job sends its pod SIGTERM:
    run_master.py stops locust, which stops the worker and has it delete its
    actors, then writes and uploads the reports before the pod goes. The worker
    Job ends once its master is gone."""
    log(f"locust: interrupted; stopping {MASTER_JOB} so it can upload what it recorded")
    return jobs.stop(cluster, (MASTER_JOB, WORKER_JOB), NAMESPACE, STOP_TIMEOUT_SECS)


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
) -> None:
    """Runs the case, recorded under name, as part of run_id, by default a UTC
    timestamp and the commit, with the images built from this tree into
    image_repo. test_case and repeat say which case it is a repeat of; repeat
    is 0 for a case run once, or a warm-up, which warmup numbers. Without
    deploy_workloads, uses the mock-llm and ActorTemplates already deployed.
    The worker pool is recreated either way.
    The reports go under report_prefix in report_bucket, by default the
    cluster's own, which keeps_bucket says outlives the run, as a dev infra's
    does. Expects the cluster's credentials in its kubeconfig."""
    case = check_case(name, case, deploy_workloads)
    if sandbox_class(case) == "microvm" and not cluster.sandboxed_kvm:
        raise LocustError(
            f"case {name} is microvm, but cluster {cluster.name}'s sandboxed pool has no /dev/kvm for its guests"
        )
    if control_plane(case) == AGENT_SANDBOX and not cluster.sandboxed_gke_sandbox:
        raise LocustError(
            f"case {name} is on agent-sandbox, but cluster {cluster.name}'s sandboxed pool runs no GKE Sandbox for its"
            " pods' gVisor"
        )
    provider = provider_name(case)
    keys = PROVIDER_KEYS.get(provider, ())
    missing = [key for key in keys if not os.environ.get(key)]
    if missing:
        raise LocustError(f"case {name} is on {provider}, which needs {', '.join(missing)} in the environment")
    run_id = run_id or f"{datetime.now(timezone.utc):%Y%m%dt%H%M%Sz}-{images.commit()[:12]}"
    if not LABEL_RE.fullmatch(run_id):
        raise ValueError(f"run id {run_id!r} is not a valid label value")
    bucket = report_bucket or cluster.bucket
    cluster.phases.note_record(name)
    reports.refuse_reused(bucket, report_prefix, run_id, name)
    # By digest, so the Jobs run exactly the images built from this tree even
    # if the tag is pushed again meanwhile; run.json records them.
    image_refs = {
        image: images.pin(images.image_ref(images.LOCUST_IMAGES, image_repo, image))
        for image in ("locust-master", "boomer-worker")
    }

    cluster.apply_namespace(NAMESPACE)
    # A Job's pod template is immutable. Foreground, so their pods are gone too
    # and the job-name lookup only sees this run's.
    log(f"locust: deleting any previous {MASTER_JOB} and {WORKER_JOB}")
    delete = ["delete", "job", MASTER_JOB, WORKER_JOB, "--ignore-not-found", "--cascade=foreground", "--wait"]
    stream(cluster.kubectl(*delete, namespace=NAMESPACE))
    # A previous run's run-info, which an early master must not read as its own.
    stream(cluster.kubectl("delete", "configmap", RUN_INFO_CONFIGMAP, "--ignore-not-found", namespace=NAMESPACE))

    options = case[TYPE]
    template_name = (
        options["worker"].get("workload-template")
        or options["worker"].get("workload-name")
        or options["worker"].get("sweperf-template")
    )
    workload = options["worker"].get("workload-name") or template_name
    template = None
    # On a control plane, the master Job goes in now, before the pool and
    # workloads deploy below: its image pull overlaps that deploy, and it
    # only waits for the boomer workers (EXPECT_WORKERS_MAX_WAIT_SECS). Its
    # run-info follows in a ConfigMap once collect() has read it (below);
    # nothing the branches below change is in its manifest. A cloud
    # provider's case deploys nothing, so its master keeps the usual timing.
    master_args_json = None
    if not keys:
        master_args_json = json.dumps(master_args(options, EXPECT_WORKERS_MAX_WAIT_SECS))
        apply(cluster, render("master-job.yaml", {
            "LOCUST_IMAGE": image_refs["locust-master"],
            "BOOMER_IMAGE": image_refs["boomer-worker"],
            "BENCHMARK_RUNNER_KSA": cluster.runner_ksa,
            "BENCHMARK_RUN_ID": run_id,
            "BENCHMARK_RECORD_NAME": name,
            "BENCHMARK_CASE": test_case or name,
            "BENCHMARK_PROVIDER": provider,
            "BENCHMARK_REPEAT": str(repeat),
            "BENCHMARK_ONLY_SUMMARY": "false",
            "MAX_FAILURE_RATIO": str(options["max-failure-ratio"]),
            "BENCHMARK_REPORT_BUCKET": bucket,
            "BENCHMARK_REPORT_PREFIX": report_prefix,
            "LOCUST_WORKERS": str(options["locust-workers"]),
            "LOCUST_MASTER_ARGS": master_args_json,
            "BOOMER_WORKER_ARGS": "[]",
            "BOOMER_VOLUME_MOUNTS": "",
            "BOOMER_VOLUMES": "",
            "BOOMER_RBAC": "",
        }))  # fmt: skip
    if keys:
        # The worker creates its sandboxes in the provider's cloud, from its
        # template, and reaches them over the internet. The atespace only
        # labels them, so the run's own finds the ones it leaves.
        options = {**options, "worker": {"atespace": f"{run_id}-{name}", **options["worker"]}}
        boomer_volume_mounts = boomer_volumes = boomer_rbac = ""
        # A cloud provider's worker calls only the provider's API, so it
        # needs no Kubernetes token. Substrate's resolves ateapi through
        # endpointslices and agent-sandbox's claims sandboxes through the
        # API, so theirs keep the automounted one (the empty line below).
        boomer_automount = "      automountServiceAccountToken: false"
    elif provider == AGENT_SANDBOX:
        with around(cluster.phases, "workload_deploy"):
            if deploy_workloads:
                agent_sandbox.deploy_workload_and_pool(
                    cluster, workload, options["workers"]["count"], image_repo, sandbox_class(case),
                    workload_timeout=options["worker"].get("workload-timeout"),
                )  # fmt: skip
            else:
                agent_sandbox.recreate_warm_pool(cluster, workload, options["workers"]["count"], sandbox_class(case))
        options = {
            **options,
            "worker": {
                **options["worker"],
                "provider": "agent-sandbox",
                "router-url": "http://sandbox-router-svc.agent-sandbox-system.svc.cluster.local:8080",
                "warm-pool-name": ",".join(agent_sandbox.warm_pools(workload, options["workers"]["count"])),
                "atespace": agent_sandbox.WORKLOADS_NAMESPACE,
            },
        }
        boomer_volume_mounts = ""
        boomer_volumes = ""
        boomer_automount = ""
        boomer_rbac = f"""apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: benchmarking-job-permissions-sandbox
subjects:
- kind: ServiceAccount
  name: {cluster.runner_ksa}
  namespace: benchmarking
roleRef:
  kind: ClusterRole
  name: agent-sandbox-controller-extensions
  apiGroup: rbac.authorization.k8s.io"""
    else:
        # Always a new pool, repeats included, so no repeat starts on workers
        # the last one warmed; the templates workloads.deploy may reuse.
        with around(cluster.phases, "worker_pool_deploy"):
            worker_pool.deploy(
                cluster, options["workers"]["count"], sandbox_class(case), options["workers"].get("limits")
            )
        # The golden snapshot is taken on the pool just deployed.
        if deploy_workloads:
            recording = options.get("recording") or {}
            with around(cluster.phases, "workload_deploy"):
                workloads.deploy(cluster, [template_name], sandbox_class(case), image_repo, options["actor-memory"],
                                 workload_timeout=options["worker"].get("workload-timeout"),
                                 recording=recording.get("name"),
                                 replay_timing=recording.get("timing", openclaw.REPLAY_TIMINGS[0]))  # fmt: skip
        if template_name:
            template = workloads.deployed_template(cluster, template_name)
            workloads.check_deployed(template, template_name, options["actor-memory"])
            # A case may state its own allow-lists; otherwise the actors may call
            # what their template is configured to, and nothing else.
            cleartext, tls = workloads.egress_hosts(template)
            allow = {"actor-egress-allow": cleartext, "actor-egress-allow-tls": tls}
            worker = {**{key: ",".join(hosts) for key, hosts in allow.items() if hosts}, **options["worker"]}
            options = {**options, "worker": worker}
            log(
                f"locust: actors may connect to {worker.get('actor-egress-allow') or 'nothing'} over cleartext HTTP"
                f" and to {worker.get('actor-egress-allow-tls') or 'nothing'} over TLS"
            )
        boomer_automount = ""
        boomer_volume_mounts = """        volumeMounts:
        - name: servicedns-ca
          mountPath: /run/servicedns-ca
          readOnly: true
        - name: podidentity
          mountPath: /run/podidentity.podcert.ate.dev
          readOnly: true"""
        boomer_volumes = """      volumes:
      - name: servicedns-ca
        projected:
          sources:
          - clusterTrustBundle:
              signerName: servicedns.podcert.ate.dev/identity
              labelSelector:
                matchLabels:
                  podcert.ate.dev/canarying: live
              path: ca.crt
      - name: podidentity
        projected:
          sources:
          - podCertificate:
              signerName: podidentity.podcert.ate.dev/identity
              keyType: ECDSAP256
              credentialBundlePath: credential-bundle.pem"""
        boomer_rbac = f"""apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: benchmarking-job-permissions
  namespace: ate-system
subjects:
- kind: ServiceAccount
  name: {cluster.runner_ksa}
  namespace: benchmarking
roleRef:
  kind: Role
  name: atelet-endpointslices
  apiGroup: rbac.authorization.k8s.io"""

    # run.json records the worker's flags as run.
    case = {**case, TYPE: options}
    info = run_info.collect(cluster, case, cluster_config(name, case), template_name, template, image_refs, bucket)
    info["warmup"] = warmup or None
    # What the master writes into run.json, in the ConfigMap its Job mounts:
    # applied now that collect() has read it, read by the master at its end.
    run_info_cm = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": RUN_INFO_CONFIGMAP, "namespace": NAMESPACE},
        "data": {"run.json": json.dumps(info)},
    }
    stream(cluster.kubectl("apply", "-f", "-", namespace=NAMESPACE), input=json.dumps(run_info_cm))
    values = {
        "LOCUST_IMAGE": image_refs["locust-master"],
        "BOOMER_IMAGE": image_refs["boomer-worker"],
        "BENCHMARK_RUNNER_KSA": cluster.runner_ksa,
        "BENCHMARK_RUN_ID": run_id,
        "BENCHMARK_RECORD_NAME": name,
        "BENCHMARK_CASE": test_case or name,
        "BENCHMARK_PROVIDER": provider,
        "BENCHMARK_REPEAT": str(repeat),
        "BENCHMARK_ONLY_SUMMARY": "false",
        "MAX_FAILURE_RATIO": str(options["max-failure-ratio"]),
        # Where the master uploads its CSVs once it exits.
        "BENCHMARK_REPORT_BUCKET": bucket,
        "BENCHMARK_REPORT_PREFIX": report_prefix,
        "LOCUST_WORKERS": str(options["locust-workers"]),
        # JSON is a YAML flow sequence. An early master's args are the ones
        # it was applied with, above.
        "LOCUST_MASTER_ARGS": master_args_json or json.dumps(master_args(options)),
        "BOOMER_WORKER_ARGS": json.dumps(worker_args(options)),
        "BOOMER_AUTOMOUNT": boomer_automount,
        "BOOMER_VOLUME_MOUNTS": boomer_volume_mounts,
        "BOOMER_VOLUMES": boomer_volumes,
        "BOOMER_RBAC": boomer_rbac,
    }
    log(
        f"locust: running {name} (run {run_id}):\n"
        f"  master: {values['LOCUST_IMAGE']} {values['LOCUST_MASTER_ARGS']}\n"
        f"  worker: {values['BOOMER_IMAGE']} {values['BOOMER_WORKER_ARGS']}\n"
        f"  reports: gs://{bucket}/{report_prefix}/{run_id}/{name}/"
    )
    if keys:
        # Server-side, so no last-applied-configuration annotation copies the keys.
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": PROVIDER_SECRET, "namespace": NAMESPACE},
            "data": {key: base64.b64encode(os.environ[key].encode()).decode() for key in keys},
        }
        stream(cluster.kubectl("apply", "--server-side", "-f", "-"), input=json.dumps(secret))
    # A cloud provider's master goes in here; a control plane's went in
    # before the deploys, above.
    if keys:
        apply(cluster, render("master-job.yaml", values))
    # The actors are the run's to delete while it is still going.
    still_running = False
    downloaded = None
    try:
        wait_master_ready(cluster)
        with jobs.follow_logs(cluster, MASTER_JOB, NAMESPACE) as stop_logs:
            apply(cluster, render("worker-job.yaml", values))
            with around(cluster.phases, "load_wait"):
                wait_for_jobs(cluster, stop_logs)
    except LocustStillRunning:
        still_running = True
        raise
    except (KeyboardInterrupt, SystemExit):
        # Ctrl-C, or SIGTERM through cli.run's handler: stop the run so it
        # uploads what it recorded before the cluster goes. Once both Jobs
        # are gone, the actors they left are cleaned up as after any run.
        still_running = not stop_run(cluster)
        raise
    finally:
        if keys:
            # Best-effort: the worker read it as it started.
            subprocess.run(
                cluster.kubectl("delete", "secret", PROVIDER_SECRET, "--ignore-not-found", namespace=NAMESPACE),
                capture_output=True,
            )
        # A modal sandbox the worker leaves ends at its --modal-timeout, 5m by
        # default; Modal keeps the snapshots, which nothing can delete.
        with around(cluster.phases, "cleanup"):
            if not still_running and provider == "e2b":
                try:
                    log(f"locust: e2b cleanup: {e2b_cleanup(options['worker'])} sandboxes killed")
                except (OSError, ValueError) as exc:
                    log(f"locust: e2b cleanup failed, so the run's sandboxes may be left: {exc}", "WARNING")
            elif not still_running and not keys:
                if provider == AGENT_SANDBOX:
                    rec = agent_sandbox.cleanup(cluster, agent_sandbox.WORKLOADS_NAMESPACE)
                    log(f"locust: agent-sandbox cleanup: {rec['claims_deleted']} claims, {rec['sandboxes_deleted']} sandboxes deleted")
                else:
                    atespace = options["worker"].get("atespace") or ACTOR_ATESPACE
                    reports.record_cleanup(cluster, atespace, bucket, report_prefix, run_id, name)
        with around(cluster.phases, "log_upload"):
            reports.upload_logs(cluster, NAMESPACE, (MASTER_JOB, WORKER_JOB), bucket, report_prefix, run_id, name)
        # A failed run's reports are kept too. On Cloud Run they'd go with the
        # container, so they stay only in the bucket.
        if ON_CLOUD_RUN:
            log(f"locust: on Cloud Run, so the reports stay only in gs://{bucket}/{report_prefix}/{run_id}/{name}/")
        else:
            with around(cluster.phases, "report_download"):
                downloaded = reports.download_reports(bucket, report_prefix, run_id, name)
    if downloaded is False and report_bucket is None and keeps_bucket:
        log(f"locust: the reports stay in gs://{bucket}/{report_prefix}/{run_id}/{name}/", "WARNING")
    # The case's own bucket goes with its cluster, so the local copy is the
    # only one; without it the run recorded nothing that lasts.
    elif downloaded is False and report_bucket is None:
        raise LocustError(
            f"the reports of {name} could not be downloaded from gs://{bucket}/{report_prefix}/{run_id}/{name}/, which"
            " is destroyed with the cluster; pass --report-bucket to keep them in a bucket of your own"
        )


def e2b_cleanup(worker: dict) -> int:
    """Kills the E2B sandboxes the worker left, running or paused, found by the
    atespace it labels them with, and returns how many: a paused one has no
    lifetime to end it."""
    api = (worker.get("e2b-api-url") or E2B_API_URL).rstrip("/")
    header = {"X-API-Key": os.environ["E2B_API_KEY"]}
    query = {"metadata": urllib.parse.urlencode({"atespace": worker["atespace"]}), "state": "running,paused"}
    ids, token = [], None
    while True:
        page = {**query, **({"nextToken": token} if token else {})}
        request = urllib.request.Request(f"{api}/v2/sandboxes?{urllib.parse.urlencode(page)}", headers=header)
        with urllib.request.urlopen(request, timeout=30) as resp:
            ids += [sandbox["sandboxID"] for sandbox in json.load(resp)]
            token = resp.headers.get("x-next-token")
        if not token:
            break
    for sandbox_id in ids:
        request = urllib.request.Request(
            f"{api}/sandboxes/{urllib.parse.quote(sandbox_id)}", headers=header, method="DELETE"
        )
        try:
            urllib.request.urlopen(request, timeout=30).close()
        except urllib.error.HTTPError as exc:
            # Already gone.
            if exc.code != 404:
                raise
    return len(ids)
