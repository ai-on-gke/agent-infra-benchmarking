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

"""Deploys the benchmark ActorTemplates of
workloads/manifests/<name>-template.yaml.tmpl onto the worker pool, with what
they call (mock-llm, for openclaw and claude-code), and waits for their golden snapshots; or
deletes them."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from contextlib import contextmanager
from string import Template
from typing import Callable, Iterator

from .. import RUNNER_DIR, images
from ..control_planes import substrate, worker_pool
from ..infra.cluster import Cluster
from ..log import log
from ..process import output, stream
from . import openclaw

MANIFESTS_DIR = RUNNER_DIR.parent / "workloads" / "manifests"
NAMESPACE = worker_pool.NAMESPACE
ATESPACE = "benchmark-workloads"
# The templates whose image is neither ko:// nor a literal, but one of ours.
TEMPLATE_IMAGES = {
    "openclaw": "openclaw-workload",
    "claude-code": "claude-code-workload",
    "sweperf-astropy-7336": "sweperf-workload",
    "sweperf-django-11099": "sweperf-workload",
    "sweperf-matplotlib-20826": "sweperf-workload",
    "sweperf-sphinx-8638": "sweperf-workload",
    "sweperf-sympy-13647": "sweperf-workload",
}
# The templates whose actors call mock-llm rather than a real LLM, which needs
# a node pool of its own (cluster_configs.MOCK_LLM_POOL).
MOCK_LLM_TEMPLATES = {"openclaw", "claude-code"}
# The smallest microvm admits, so actors don't get kata's 2 GiB and its page
# cache in every snapshot.
DEFAULT_ACTOR_MEMORY = "256Mi"
# A case's `actor-memory` unless it states one, by workload.
DEFAULT_ACTOR_MEMORY_BY_WORKLOAD = {"openclaw": "2Gi", "claude-code": "1Gi"}
# Every actor's cpu limit, which substrate requires; one vCPU is what a microvm
# guest got before it did.
ACTOR_CPU = "1"
# The least memory a workload's actors can do their work in, by workload and
# sandbox class. openclaw's Node.js agent is OOM-killed at 256Mi under gVisor,
# and at 1Gi in a microvm.
MIN_ACTOR_MEMORY_MIB = {"openclaw": {"gvisor": 1024, "microvm": 2048}}
# Kubernetes quantity suffixes, in bytes.
# A Kubernetes cpu quantity as a case quotes it, such as "2" or "1500m".
CPU_RE = re.compile(r"[1-9][0-9]*m?|[0-9]*\.[0-9]+")
QUANTITY_UNITS = {"": 1,"k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}
DEFAULT_TIMEOUT_SECS = 300
POLL_SECS = 5
PROGRESS_EVERY_SECS = 30

KubectlAte = Callable[..., list[str]]


class WorkloadError(RuntimeError):
    pass


def missing_requirements() -> list[str]:
    missing = [tool for tool in ("kubectl", "go", "git", "gcloud") if not shutil.which(tool)]
    # kubectl-ate is substrate's, built in the submodule.
    return missing + substrate.missing_submodule()


def templates() -> list[str]:
    return sorted(p.name.removesuffix("-template.yaml.tmpl") for p in MANIFESTS_DIR.glob("*-template.yaml.tmpl"))


def check_templates(names: list[str]) -> None:
    unknown = [name for name in names if name not in templates()]
    if unknown:
        raise ValueError(f"no workload template {', '.join(unknown)}; there are {', '.join(templates())}")


@contextmanager
def kubectl_ate(cluster: Cluster) -> Iterator[KubectlAte]:
    """Builds kubectl-ate once, as it runs on every poll, and yields what makes
    a command of it for the cluster."""
    with tempfile.TemporaryDirectory() as tmp:
        binary = f"{tmp}/kubectl-ate"
        stream(["go", "build", "-o", binary, "./cmd/kubectl-ate"], cwd=substrate.SUBSTRATE_DIR)
        yield lambda *args: [binary, *args, f"--kubeconfig={cluster.kubeconfig}"]


def default_actor_memory(workload: str | None) -> str:
    if workload and workload.startswith("sweperf"):
        return "4Gi"
    return DEFAULT_ACTOR_MEMORY_BY_WORKLOAD.get(workload or "", DEFAULT_ACTOR_MEMORY)


def min_actor_memory_mib(workload: str | None, sandbox_class: str) -> int | None:
    return MIN_ACTOR_MEMORY_MIB.get(workload or "", {}).get(sandbox_class)


def pinned_image(image_repo: str, name: str) -> str:
    """The image built from this tree into image_repo, pinned."""
    return images.pin(images.image_ref(images.WORKLOADS_IMAGES, image_repo, name))


def otlp_endpoint(cluster: Cluster) -> str:
    """The endpoint the control plane sends its telemetry to, so the actors
    follow it on any kind of cluster."""
    get = cluster.kubectl(
        "get",
        "configmap",
        "ate-otel-config",
        "-o=jsonpath={.data.OTEL_EXPORTER_OTLP_ENDPOINT}",
        namespace="ate-system",
    )
    try:
        endpoint = output(get).strip()
    except subprocess.CalledProcessError:
        endpoint = ""
    # No default: it would send the actors' telemetry to the wrong collector
    # without a word.
    if not endpoint:
        raise WorkloadError(
            "no OTEL_EXPORTER_OTLP_ENDPOINT in ate-system's ate-otel-config ConfigMap;"
            " install substrate first, or pass otlp"
        )
    return endpoint


def check_worker_pool(cluster: Cluster, sandbox_class: str, timeout: int) -> None:
    """The golden snapshots are taken on the pool's workers."""
    try:
        pool_class = output(
            cluster.kubectl(
                "get", "workerpool", worker_pool.NAME, "-o=jsonpath={.spec.sandboxClasses[*].name}", namespace=NAMESPACE
            )
        ).strip()
    except subprocess.CalledProcessError:
        raise WorkloadError(f"no {worker_pool.NAME} WorkerPool in {NAMESPACE}") from None
    if pool_class != sandbox_class:
        raise WorkloadError(f"the {worker_pool.NAME} WorkerPool is {pool_class}, not {sandbox_class}")
    rollout = ["rollout", "status", f"deployment/{worker_pool.NAME}", f"--timeout={timeout}s"]
    stream(cluster.kubectl(*rollout, namespace=NAMESPACE))


def render_template(
    cluster: Cluster, name: str, actor_memory: str, otlp: str, image_repo: str, workload_timeout: str | None = None
) -> str:
    text = (MANIFESTS_DIR / f"{name}-template.yaml.tmpl").read_text()
    values = {
        "PROJECT_ID": cluster.project_id,
        "OTLP_ENDPOINT": otlp,
        "ACTOR_MEMORY_BYTES": memory_bytes(actor_memory),
        "ACTOR_CPU_MILLICORES": cpu_millicores(ACTOR_CPU),
    }
    if "${EXEC_TIMEOUT_SECS}" in text:
        values["EXEC_TIMEOUT_SECS"] = openclaw.exec_timeout_secs(workload_timeout)
    if name in TEMPLATE_IMAGES:
        values["IMAGE_WITH_DIGEST"] = pinned_image(image_repo, TEMPLATE_IMAGES[name])
    return Template(text).substitute(values)


def ensure_atespace(ate: KubectlAte, atespace: str) -> None:
    """Creates the atespace unless it exists: the store wants a template's
    atespace to exist when the template is created."""
    if subprocess.run(ate("create", "atespace", atespace), capture_output=True).returncode:
        output(ate("get", "atespace", atespace))


def delete_template(ate: KubectlAte, name: str, atespace: str = ATESPACE) -> None:
    subprocess.run(ate("delete", "actor-template", name, "-a", atespace), capture_output=True)


def golden_tag(template: dict) -> str | None:
    """The golden snapshot's tag name in a deployed template's status, or
    None while the controller has not published one."""
    golden = ((template.get("status") or {}).get("goldenSnapshotStatus") or {})
    return (golden.get("goldenTag") or {}).get("name") or None


def _get_template(ate: KubectlAte, name: str, atespace: str) -> tuple[dict | None, str]:
    """The deployed template, or (None, why it could not be read)."""
    proc = subprocess.run(ate("get", "actor-template", name, "-a", atespace, "-o", "json"),
                          capture_output=True, text=True)
    if proc.returncode != 0:
        return None, proc.stderr.strip()
    try:
        return json.loads(proc.stdout), ""
    except ValueError:
        return None, f"unreadable output: {proc.stdout.strip()}"


def wait_golden_snapshots(
    ate: KubectlAte,
    cluster: Cluster,
    names: list[str],
    timeout: int,
    atespace: str = ATESPACE,
    pool: tuple[str, str] = (NAMESPACE, worker_pool.NAME),
) -> None:
    """Ready once the controller publishes every golden tag, which is when an
    actor can be restored from it; the snapshot existing is not enough. All
    are polled in one loop, so a slow one does not delay noticing another's
    readiness or failure. pool is the namespace and name of the WorkerPool
    the golden actors run on."""
    started = time.monotonic()
    pending: dict[str, dict] = {
        name: {"status": None, "error": "", "next_report": started + PROGRESS_EVERY_SECS} for name in names
    }
    while pending and (elapsed := int(time.monotonic() - started)) < timeout:
        for name in list(pending):
            state = pending[name]
            template, error = _get_template(ate, name, atespace)
            if template is not None:
                state["error"] = ""
                state["status"] = template.get("status") or {}
                golden = state["status"].get("goldenSnapshotStatus") or {}
                if golden_tag(template):
                    tag = (golden.get("goldenTag") or {})["name"]
                    log(f"  {name}: golden snapshot ready after {elapsed}s, tag {golden['goldenTag'].get('atespace', '')}/{tag}")
                    del pending[name]
                    continue
                if golden.get("errorMessage"):
                    raise WorkloadError(f"actor template {atespace}/{name} failed: {golden['errorMessage']}")
            else:
                # Kept, or a get failing every time looks like a slow snapshot.
                state["error"] = error
            if time.monotonic() >= state["next_report"]:
                if state["error"]:
                    log(f"  {name}: {elapsed}s/{timeout}s, get failing: {state['error']}")
                else:
                    due = (state["status"] or {}).get("goldenSnapshotStatus", {}).get("takeGoldenSnapshotAt")
                    log(f"  {name}: {elapsed}s/{timeout}s, no golden snapshot yet{f' (due at {due})' if due else ''}")
                state["next_report"] += PROGRESS_EVERY_SECS
        if pending:
            time.sleep(POLL_SECS)

    if not pending:
        return
    name, state = next(iter(pending.items()))
    if state["error"]:
        log(f"  {name}: every get failed, the last with: {state['error']}", "ERROR")
    elif state["status"] is not None:
        log(f"  {name}: neither a snapshot nor an error; last status: {json.dumps(state['status'])}", "ERROR")
    # The golden actors' snapshots are published as tags under the bucket.
    namespace, pool_name = pool
    waiting = f" (also waiting: {', '.join(pending)})" if len(pending) > 1 else ""
    raise WorkloadError(
        f"no golden snapshot of {atespace}/{name} within {timeout}s{waiting}; check that gs://{cluster.bucket}/ exists"
        f" and the workers can write to it, then the workers: kubectl get pods -n {namespace}"
        f" --kubeconfig={cluster.kubeconfig}; kubectl logs -n {namespace} deployment/{pool_name} --tail=50"
        f" --kubeconfig={cluster.kubeconfig}"
    )


def wait_golden_snapshot(
    ate: KubectlAte,
    cluster: Cluster,
    name: str,
    timeout: int,
    atespace: str = ATESPACE,
    pool: tuple[str, str] = (NAMESPACE, worker_pool.NAME),
) -> None:
    wait_golden_snapshots(ate, cluster, [name], timeout, atespace, pool)


def deployment_key(manifests: dict[str, str], sandbox_class: str, recording: str | None, replay_timing: str) -> str:
    """What a deploy() on this cluster can reuse: the hash of the resolved
    manifests (every image in them pinned by digest, the actor memory and
    timeouts rendered in), the sandbox class, and mock-llm's recording.
    Anything that changes what an actor runs changes this key."""
    payload = {
        "manifests": {name: hashlib.sha256(manifest.encode()).hexdigest() for name, manifest in sorted(manifests.items())},
        "sandbox_class": sandbox_class,
        "recording": recording,
        "replay_timing": replay_timing,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def deploy(
    cluster: Cluster,
    names: list[str],
    sandbox_class: str,
    image_repo: str,
    actor_memory: str = DEFAULT_ACTOR_MEMORY,
    otlp: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECS,
    workload_timeout: str | None = None,
    recording: str | None = None,
    replay_timing: str = "instant",
) -> None:
    """image_repo holds the workload images built from this tree. otlp is where an instrumented actor sends its telemetry; by
    default the control plane's endpoint. workload_timeout is the case's, which openclaw's actors end a turn before.
    recording is what mock-llm replays, at replay_timing (openclaw.deploy_mock_llm).

    On a cluster this process already deployed exactly these templates on
    (a warm-up and its repeats share one), they and their golden snapshots
    are reused instead of deleted and recreated: the key is deployment_key,
    verified against the templates the cluster still holds. The WorkerPool
    is not reused with them -- locust recreates it per run, so no repeat
    starts on workers the last one warmed."""
    if not names:
        raise ValueError("no workload template to deploy")
    check_templates(names)
    check_worker_pool(cluster, sandbox_class, timeout)
    otlp = otlp or otlp_endpoint(cluster)
    # A template that sets its own limit ignores actor_memory.
    sized = [n for n in names if "${ACTOR_MEMORY_BYTES}" in (MANIFESTS_DIR / f"{n}-template.yaml.tmpl").read_text()]
    log(
        f"workloads: deploying {', '.join(names)} (sandbox_class={sandbox_class},"
        f" actor_memory={actor_memory} for {', '.join(sized) or 'none of them'}, actor_cpu={ACTOR_CPU},"
        f" otlp_endpoint={otlp}, snapshots=gs://{cluster.bucket}/{substrate.SNAPSHOT_PREFIX}/, substrate={substrate.revision()})"
    )
    manifests = {
        name: substrate.resolve(
            cluster, render_template(cluster, name, actor_memory, otlp, image_repo, workload_timeout)
        )
        for name in names
    }
    mock_llm = bool(MOCK_LLM_TEMPLATES & set(names))
    key = deployment_key(manifests, sandbox_class, recording if mock_llm else None,
                         replay_timing if mock_llm else "")
    cached = cluster.deployed_workloads if isinstance(cluster.deployed_workloads, dict) else {}

    with kubectl_ate(cluster) as ate:
        if cached.get("key") == key and cached.get("names") == tuple(names):
            # Reused only while every template is still there, golden tag
            # published; anything else falls through to a full deploy.
            reusable = True
            for name in names:
                template, _ = _get_template(ate, name, ATESPACE)
                golden = ((template or {}).get("status") or {}).get("goldenSnapshotStatus") or {}
                if template is None or not golden_tag(template) or golden.get("errorMessage"):
                    reusable = False
                    break
            if reusable:
                log(f"workloads: reusing {', '.join(names)} as deployed on this cluster (unchanged)")
                return
            log(f"workloads: {', '.join(names)} no longer usable as deployed, deploying again")
        if mock_llm:
            openclaw.deploy_mock_llm(cluster, image_repo, timeout, recording, replay_timing)
        ensure_atespace(ate, ATESPACE)
        for name in names:
            # Templates are immutable, and the endpoint and class change between
            # runs. Deleting one also deletes its golden actor and snapshot.
            delete_template(ate, name)
            stream(ate("create", "actor-template", "-f", "-"), input=manifests[name])
        log(f"workloads: waiting for the {ATESPACE} golden snapshots of {', '.join(names)} (timeout {timeout}s)")
        wait_golden_snapshots(ate, cluster, names, timeout)
    if isinstance(cluster.deployed_workloads, dict):
        cluster.deployed_workloads.update({"key": key, "names": tuple(names)})
    log(f"workloads: all {len(names)} golden snapshots ready")


def deployed_template(cluster: Cluster, name: str, atespace: str = ATESPACE) -> dict:
    """The ActorTemplate as substrate holds it."""
    with kubectl_ate(cluster) as ate:
        try:
            return json.loads(output(ate("get", "actor-template", name, "-a", atespace, "-o", "json")))
        except subprocess.CalledProcessError:
            raise WorkloadError(f"no actor template {atespace}/{name}; deploy the workloads first") from None


def egress_hosts(template: dict) -> tuple[list[str], list[str]]:
    """The hosts of the URLs in the template's container env: what its actors
    are configured to call, such as the OTLP collector and openclaw's mock-llm.
    Substrate refuses every connection from an actor without an egress policy,
    and the worker gives each one a policy that allows these: the first list's
    over cleartext HTTP (gRPC included), the second's, from https:// URLs,
    over TLS, which a cleartext rule does not let through."""
    cleartext, tls = set(), set()
    for container in template.get("containers") or []:
        for env in container.get("env") or []:
            url = urllib.parse.urlsplit(env.get("value") or "")
            if url.scheme and url.hostname:
                (tls if url.scheme == "https" else cleartext).add(url.hostname)
    return sorted(cleartext), sorted(tls)


def memory_mib(quantity: str) -> float | None:
    """A Kubernetes memory quantity in MiB, or None if it cannot be read."""
    match = re.fullmatch(r"([0-9.]+)([A-Za-z]*)", quantity or "")
    if not match or match[2] not in QUANTITY_UNITS:
        return None
    return float(match[1]) * QUANTITY_UNITS[match[2]] / 2**20


def memory_bytes(quantity: str) -> int:
    """A Kubernetes memory quantity in bytes, as ActorTemplates take it."""
    return round(memory_mib(quantity) * 2**20)


def cpu_millicores(quantity: str) -> int:
    """A Kubernetes cpu quantity in millicores, as ActorTemplates take it."""
    return round(cpu_cores(quantity) * 1000)


def cpu_cores(quantity: str) -> float:
    """A Kubernetes cpu quantity, such as "2" or "1500m", in cores."""
    return int(quantity[:-1]) / 1000 if quantity.endswith("m") else float(quantity)


def check_deployed(template: dict, name: str, actor_memory: str) -> None:
    """Refuses a deployed template whose memory limit is not the case's
    actor-memory. Matters when the templates were not deployed by this run
    (--no-deploy-workloads)."""
    have = ((template.get("resources") or {}).get("limits") or {}).get("memoryBytes")
    if have and int(have) != memory_bytes(actor_memory):
        raise WorkloadError(
            f"actor template {ATESPACE}/{name} limits actors to {int(have)} bytes, but the case's actor-memory is"
            f" {actor_memory}; deploy it again"
        )


def delete(cluster: Cluster, names: list[str] | None = None) -> None:
    """Deletes the named templates, by default all, then their atespace unless
    other templates are left in it, and mock-llm with any template that calls it."""
    check_templates(names or [])
    log("workloads: deleting")
    with kubectl_ate(cluster) as ate:
        for name in names or templates():
            delete_template(ate, name)
        if subprocess.run(ate("delete", "atespace", ATESPACE), capture_output=True).returncode:
            log(f"workloads: atespace {ATESPACE} not deleted; it may not exist or not be empty")
    if MOCK_LLM_TEMPLATES & set(names or templates()):
        openclaw.delete_mock_llm(cluster)
