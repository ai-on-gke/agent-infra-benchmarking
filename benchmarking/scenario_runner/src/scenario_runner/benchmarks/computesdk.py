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

"""Runs a case of type computesdk: ComputeSDK burst_TTI, DAX, or Scale benchmark,
running on Substrate (or cloud providers) via the computesdk-bench-runner Job of
computesdk-bench/manifests/runner-job.yaml.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from string import Template
from typing import Callable

import yaml

from .. import LABEL_RE, RUNNER_DIR, git, images, reports, workloads
from ..control_planes import substrate, worker_pool
from ..infra.cluster import Cluster
from ..infra.cluster_configs import CommonCluster, from_infra
from ..log import ON_CLOUD_RUN, log
from ..process import output, stream
from ..reports import run_info
from ..scenarios.install import INSTALL, SANDBOX_CLASS, SUBSTRATE, control_plane, sandbox_class
from . import ate_env, jobs, node_probe

MANIFEST = RUNNER_DIR.parent / "computesdk-bench" / "manifests" / "runner-job.yaml"
COMPUTESDK_DIR = ate_env.DEPENDENCY_REPOS / "computesdk-benchmarks"
PROVIDER_DIR = RUNNER_DIR.parent / "computesdk-bench" / "image" / "substrate"
JOB = "computesdk-bench-runner"
NAMESPACE = jobs.NAMESPACE
RUNNER_IMAGE = "computesdk-bench-runner"
ROOTFS_IMAGE = "computesdk-bench-rootfs"
UBUNTU_ROOTFS_IMAGE = "computesdk-bench-ubuntu-rootfs"

POD_START_TIMEOUT_SECS = 600
WAIT_TIMEOUT_SECS = 3600
SCALE_WAIT_TIMEOUT_SECS = 7200
STOP_TIMEOUT_SECS = 150
DEFAULT_MAX_FAILURE_RATIO = 0.01

TYPE = "computesdk"
KEYS = {
    "infra",
    INSTALL,
    "benchmark",
    "provider",
    "iterations",
    "concurrency",
    "pause-ms",
    "pause-wait-ms",
    "burst-count",
    "idle-ms",
    "cpu-size",
    "actor-memory",
    "actor-cpu",
    "actor-durable-dirs",
    "max-failure-ratio",
}
IMAGE_FILES = [images.COMPUTESDK_BENCH_IMAGES]

TIER1_STEALTH_BENCHMARKS = (
    "burst-survival",
    "rootfs",
    "fs-io",
    "os-capabilities",
    "cpu-burst",
    "burst-tti-1k",
)
TIER2_STEALTH_BENCHMARKS = (
    "pause-resume",
    "fs-api",
)
TIER3_STEALTH_BENCHMARKS = (
    "cpu",
    "ci-capabilities",
    "oci-tti",
    "criu",
)
BENCHMARKS = (
    "burst-tti",
    "burst_tti",
    "dax",
    "scale",
    *TIER1_STEALTH_BENCHMARKS,
    *TIER2_STEALTH_BENCHMARKS,
    *TIER3_STEALTH_BENCHMARKS,
)
BURST_CONFIG_BENCHMARKS = ("burst-survival", "burst-tti-1k")
HIGH_CONCURRENCY_BENCHMARKS = ("scale", "burst-tti-1k")
CPU_SIZES = {
    "small": ("1", "2Gi"),
    "medium": ("2", "4Gi"),
    "large": ("4", "8Gi"),
    "xlarge": ("8", "16Gi"),
}
DEFAULT_ITERATIONS = {
    "burst-tti": 5,
    "dax": 1,
    "burst-survival": 3,
    "rootfs": 2,
    "fs-io": 3,
    "os-capabilities": 3,
    "cpu-burst": 5,
    "burst-tti-1k": 1,
    "pause-resume": 3,
    "fs-api": 20,
    "cpu": 3,
    "ci-capabilities": 1,
    "oci-tti": 5,
    "criu": 1,
}
DEFAULT_CONCURRENCY = {
    "burst-tti": 3,
    "scale": 10,
}
DEFAULT_ACTOR_MEMORY = {
    "dax": "16Gi",
    "scale": "256Mi",
    "burst-tti-1k": "256Mi",
    "fs-api": "4Gi",
    "ci-capabilities": "16Gi",
    "criu": "4Gi",
}
DEFAULT_ACTOR_CPU = {
    "dax": "4",
    "scale": "100m",
    "burst-tti-1k": "100m",
    "cpu-burst": "1",
    "ci-capabilities": "8",
    "criu": "2",
}
PROVIDERS = ("substrate", "e2b", "modal", "daytona")
PROVIDER_KEYS = {
    "e2b": ("E2B_API_KEY",),
    "daytona": ("DAYTONA_API_KEY",),
    "modal": ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"),
}
PROVIDER_SECRET = "sandbox-benchmark-providers"

COMPUTESDK_ATESPACE = "ate-env"
COMPUTESDK_TEMPLATE = "computesdk-template"
COMPUTESDK_POOL = "computesdk-workerpool"
POOL_LABELS = {"workload": "computesdk-bench"}

# Substrate's API, which the runner's provider creates each sandbox's egress
# policy through, and the name its serving certificate and tokens are for.
SUBSTRATE_API = "api.ate-system.svc"
SUBSTRATE_API_ADDR = f"{SUBSTRATE_API}:443"
API_TOKEN_DIR = "/var/run/secrets/ateapi"
API_CA_DIR = "/var/run/secrets/servicedns-ca"


class ComputeSDKError(RuntimeError):
    pass


class ComputeSDKTimeout(ComputeSDKError):
    """The run outlived WAIT_TIMEOUT_SECS and is still going."""


def missing_requirements() -> list[str]:
    missing = images.missing_requirements() + ate_env.missing_requirements()
    if not (COMPUTESDK_DIR / "package.json").is_file():
        missing.append(f"the computesdk-benchmarks submodule in {COMPUTESDK_DIR}")
    return list(dict.fromkeys(missing))


def whole(value: object, minimum: int = 1) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def check_case(name: str, case: dict, deploy_workloads: bool = True) -> dict:
    """The case with its defaults filled in."""
    if not LABEL_RE.fullmatch(name):
        raise ValueError(f"case name {name!r} is not a valid label value")
    options = case.get(TYPE)
    if not isinstance(options, dict):
        raise ValueError(f"case {name} has no `{TYPE}` mapping")
    unknown = options.keys() - KEYS
    if unknown:
        raise ValueError(f"case {name}'s `{TYPE}` has unknown {', '.join(sorted(unknown))}")

    bench = options.get("benchmark", "burst-tti")
    if bench not in BENCHMARKS:
        raise ValueError(f"case {name}'s `{TYPE}.benchmark` must be one of {', '.join(BENCHMARKS)}, got {bench!r}")
    normalized_bench = bench.replace("_", "-")

    provider = options.get("provider", "substrate")
    if normalized_bench == "scale":
        if provider != "substrate":
            raise ValueError(f"case {name}'s `{TYPE}.provider` for `scale` must be substrate, got {provider!r}")
    elif provider not in PROVIDERS:
        raise ValueError(f"case {name}'s `{TYPE}.provider` must be one of {', '.join(PROVIDERS)}, got {provider!r}")

    if normalized_bench == "scale":
        concurrency = options.get("concurrency", DEFAULT_CONCURRENCY["scale"])
        if not whole(concurrency, 1):
            raise ValueError(f"case {name}'s `{TYPE}.concurrency` must be a whole number >= 1")
        iterations = options.get("iterations", concurrency)
        if not whole(iterations, 1):
            raise ValueError(f"case {name}'s `{TYPE}.iterations` must be a whole number >= 1")
        if iterations != concurrency:
            raise ValueError(
                f"case {name}'s `{TYPE}` scale benchmark launches all sandboxes at once, "
                f"so `iterations` ({iterations}) must equal `concurrency` ({concurrency})"
            )
    else:
        iterations = options.get("iterations", DEFAULT_ITERATIONS.get(normalized_bench, 1))
        if not whole(iterations, 1):
            raise ValueError(f"case {name}'s `{TYPE}.iterations` must be a whole number >= 1")

        concurrency = options.get("concurrency", DEFAULT_CONCURRENCY.get(normalized_bench, 1))
        if not whole(concurrency, 1):
            raise ValueError(f"case {name}'s `{TYPE}.concurrency` must be a whole number >= 1")

    pause_ms = options.get("pause-ms", 0)
    if "pause-ms" in options and normalized_bench != "scale":
        raise ValueError(f"case {name}'s `{TYPE}.pause-ms` is only valid for the `scale` benchmark")
    if not whole(pause_ms, 0):
        raise ValueError(f"case {name}'s `{TYPE}.pause-ms` must be a whole number >= 0")

    if "burst-count" in options:
        if normalized_bench not in BURST_CONFIG_BENCHMARKS:
            raise ValueError(
                f"case {name}'s `{TYPE}.burst-count` is only valid for {', '.join(BURST_CONFIG_BENCHMARKS)}"
            )
        if not whole(options["burst-count"], 1):
            raise ValueError(f"case {name}'s `{TYPE}.burst-count` must be a whole number >= 1")

    if "idle-ms" in options:
        if normalized_bench not in BURST_CONFIG_BENCHMARKS:
            raise ValueError(
                f"case {name}'s `{TYPE}.idle-ms` is only valid for {', '.join(BURST_CONFIG_BENCHMARKS)}"
            )
        if not whole(options["idle-ms"], 0):
            raise ValueError(f"case {name}'s `{TYPE}.idle-ms` must be a whole number >= 0")

    if "pause-wait-ms" in options:
        if normalized_bench != "pause-resume":
            raise ValueError(f"case {name}'s `{TYPE}.pause-wait-ms` is only valid for the `pause-resume` benchmark")
        if not whole(options["pause-wait-ms"], 0):
            raise ValueError(f"case {name}'s `{TYPE}.pause-wait-ms` must be a whole number >= 0")

    cpu_size = options.get("cpu-size")
    if "cpu-size" in options:
        if normalized_bench != "cpu":
            raise ValueError(f"case {name}'s `{TYPE}.cpu-size` is only valid for the `cpu` benchmark")
        if cpu_size not in CPU_SIZES:
            raise ValueError(
                f"case {name}'s `{TYPE}.cpu-size` must be one of {', '.join(CPU_SIZES)}, got {cpu_size!r}"
            )
    elif normalized_bench == "cpu":
        cpu_size = "xlarge"

    if provider == "substrate" and control_plane(case) != SUBSTRATE:
        raise ValueError(f"case {name}'s substrate provider needs `{TYPE}.{INSTALL}.{SUBSTRATE}.{SANDBOX_CLASS}`")

    durable_dirs = options.get("actor-durable-dirs", [])
    if not isinstance(durable_dirs, list) or not all(isinstance(d, str) and d.startswith("/") for d in durable_dirs):
        raise ValueError(f"case {name}'s `{TYPE}.actor-durable-dirs` must be a list of absolute paths")

    if normalized_bench == "cpu":
        default_cpu, default_memory = CPU_SIZES[cpu_size]
    else:
        default_memory = DEFAULT_ACTOR_MEMORY.get(normalized_bench, "2Gi")
        default_cpu = DEFAULT_ACTOR_CPU.get(normalized_bench, "2")

    cluster_config(name, case)
    return {
        **case,
        TYPE: {
            **options,
            "benchmark": normalized_bench,
            "provider": provider,
            "iterations": iterations,
            "concurrency": concurrency,
            "actor-memory": options.get("actor-memory", default_memory),
            "actor-cpu": options.get("actor-cpu", default_cpu),
            "actor-durable-dirs": durable_dirs,
            "max-failure-ratio": options.get("max-failure-ratio", DEFAULT_MAX_FAILURE_RATIO),
            **({"pause-ms": pause_ms} if normalized_bench == "scale" else {}),
            **({"cpu-size": cpu_size} if normalized_bench == "cpu" else {}),
        },
    }


def cluster_config(name: str, case: dict) -> CommonCluster:
    return from_infra(name, f"{TYPE}.infra", case[TYPE].get("infra"))


def report_folder(name: str, test_case: str, case: dict) -> str:
    benchmark = case[TYPE]["benchmark"]
    provider = case[TYPE]["provider"]
    return f"{name}/{provider}-{benchmark}"


def wait_started(cluster: Cluster) -> None:
    """Waits for the Job's pod to be running, or done, as kubectl logs --follow
    of one still starting returns at once."""
    log(f"computesdk: waiting for the {JOB} pod to start")
    deadline = time.monotonic() + POD_START_TIMEOUT_SECS
    phase = cluster.kubectl(
        "get", "pods", f"--selector=job-name={JOB}", "-o=jsonpath={.items[0].status.phase}", namespace=NAMESPACE
    )
    while time.monotonic() < deadline:
        if subprocess.run(phase, capture_output=True, text=True).stdout in ("Running", "Succeeded", "Failed"):
            return
        time.sleep(2)
    try:
        stream(cluster.kubectl("describe", "job", JOB, namespace=NAMESPACE))
    except subprocess.CalledProcessError:
        pass
    raise ComputeSDKError(f"the {JOB} pod did not start within {POD_START_TIMEOUT_SECS}s")


def wait_for_job(cluster: Cluster, stop_logs: Callable[[int], None], timeout_secs: int = WAIT_TIMEOUT_SECS) -> None:
    log("computesdk: waiting for the run to finish")
    deadline = time.monotonic() + timeout_secs
    while time.monotonic() < deadline:
        try:
            ended = jobs.job_status(cluster, JOB, NAMESPACE)
        except jobs.StatusUnread:
            ended = None
        if ended:
            stop_logs(10)
            if ended == "Failed":
                raise ComputeSDKError(f"{JOB} failed: {jobs.logs_hint(cluster, JOB, NAMESPACE)}")
            log(f"computesdk: {JOB} completed: {jobs.logs_hint(cluster, JOB, NAMESPACE)}")
            return
        time.sleep(5)
    raise ComputeSDKTimeout(f"timed out after {timeout_secs}s; the Job is left running")


def commit(repo: Path) -> str | None:
    try:
        return git.head(repo) if repo.is_dir() else None
    except subprocess.CalledProcessError:
        return None


def render_stack(cluster: Cluster, sandbox_class: str, worker_count: int) -> str:
    config_name = worker_pool.SANDBOX_CONFIGS[sandbox_class]
    manifests = [
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            # Lets ate-env-api through Substrate's default-deny ingress, as env's own manifest does.
            "metadata": {"name": COMPUTESDK_ATESPACE, "labels": {"ate.dev/api-access": "true"}},
        },
        {
            "apiVersion": "ate.dev/v1",
            "kind": "WorkerPool",
            "metadata": {
                "name": COMPUTESDK_POOL,
                "namespace": COMPUTESDK_ATESPACE,
                "labels": POOL_LABELS,
            },
            "spec": {
                "replicas": worker_count,
                "sandboxClasses": [{"name": sandbox_class, "configRef": {"name": config_name}}],
                "workerImage": f"ko://go.ate.dev/substrate/cmd/ateworker-{sandbox_class}",
                "template": {
                    "nodeSelector": node_probe.NODE_SELECTOR,
                    "tolerations": [{"key": "ate.dev/sandboxClass", "operator": "Exists", "effect": "NoSchedule"}],
                },
            },
        },
    ]
    return substrate.resolve(cluster, yaml.safe_dump_all(manifests, sort_keys=False))


def sandboxed_nodes(cluster: Cluster) -> int:
    """How many nodes the cluster's sandboxed pool has, one worker for each."""
    selector = ",".join(f"{key}={value}" for key, value in node_probe.NODE_SELECTOR.items())
    nodes = output(cluster.kubectl("get", "nodes", f"--selector={selector}", "-o=name")).split()
    if not nodes:
        raise ComputeSDKError(f"cluster {cluster.name} has no sandboxed nodes")
    return len(nodes)


def render_api(cli: ate_env.AteEnv, api_image: str) -> str:
    """env's ate-env-api ServiceAccount, Deployment and Service, as `ate-env
    manifest` writes them, in the namespace render_stack makes. The runner's
    provider reaches environments through it at ate_env.API_ADDR."""
    cmd = [
        "manifest",
        f"--namespace={ate_env.NAMESPACE}",
        f"--api-image={api_image}",
        # Required by the command, but its WorkerPool is dropped for render_stack's.
        "--worker-image=ko://go.ate.dev/substrate/cmd/ateworker-gvisor",
    ]
    if ate_env.active_env_dir() == ate_env.SANDBOXENV_RL_DIR:
        cmd.append("--insecure-no-auth")
    manifest = output(cli(*cmd))
    docs = [
        doc for doc in yaml.safe_load_all(manifest)
        if doc and doc["kind"] in ("ServiceAccount", "Deployment", "Service")
    ]
    return yaml.safe_dump_all(docs, sort_keys=False)


def check_protos() -> None:
    """Refuses an env submodule whose API the provider's copies of its protos
    are not of."""
    if ate_env.active_env_dir() != ate_env.ENV_DIR:
        return
    protos = Path("proto") / "ateenv" / "v1alpha"
    for name in ("env.proto", "guest.proto"):
        if (ate_env.ENV_DIR / protos / name).read_bytes() != (
            PROVIDER_DIR / protos / name
        ).read_bytes():
            raise ComputeSDKError(f"the provider's {name} is not the env submodule's: copy it from {ate_env.ENV_DIR / protos}")


def runner_principal(cluster: Cluster) -> str:
    """Who Substrate's API takes the runner's token for."""
    return f"user:system:serviceaccount:{NAMESPACE}:{cluster.runner_ksa}"


def with_api_access(manifest: str) -> str:
    """The runner's manifest with what its provider needs to call Substrate's
    API itself: a token for it and the CA of its serving certificate, mounted
    where the provider looks, as env's manifest gives ate-env-api."""
    docs = [doc for doc in yaml.safe_load_all(manifest) if doc]
    for doc in docs:
        if doc["kind"] != "Job":
            continue
        pod = doc["spec"]["template"]["spec"]
        container = pod["containers"][0]
        container["env"].append({"name": "SUBSTRATE_API_ADDR", "value": SUBSTRATE_API_ADDR})
        container.setdefault("volumeMounts", []).extend(
            [
                {"name": "ateapi-token", "mountPath": API_TOKEN_DIR, "readOnly": True},
                {"name": "servicedns-ca", "mountPath": API_CA_DIR, "readOnly": True},
            ]
        )
        pod.setdefault("volumes", []).extend(
            [
                {
                    "name": "ateapi-token",
                    "projected": {
                        "sources": [
                            {"serviceAccountToken": {"audience": SUBSTRATE_API, "expirationSeconds": 7200, "path": "token"}}
                        ]
                    },
                },
                {
                    "name": "servicedns-ca",
                    "projected": {
                        "sources": [
                            {
                                "clusterTrustBundle": {
                                    "signerName": "servicedns.podcert.ate.dev/identity",
                                    "labelSelector": {"matchLabels": {"podcert.ate.dev/canarying": "live"}},
                                    "path": "trust-bundle.pem",
                                }
                            }
                        ]
                    },
                },
            ]
        )
    return yaml.safe_dump_all(docs, sort_keys=False)


def with_extra_env(manifest: str, extra_env: dict[str, str]) -> str:
    """Appends optional benchmark-specific environment variables to the runner Job."""
    if not extra_env:
        return manifest
    docs = [doc for doc in yaml.safe_load_all(manifest) if doc]
    for doc in docs:
        if doc["kind"] != "Job":
            continue
        container = doc["spec"]["template"]["spec"]["containers"][0]
        env_list = container.setdefault("env", [])
        for key, value in extra_env.items():
            env_list.append({"name": key, "value": value})
    return yaml.safe_dump_all(docs, sort_keys=False)


def with_scale_resources(manifest: str) -> str:
    """Gives the runner pod extra CPU/memory headroom for high-concurrency scale
    bursts (up to 100k concurrent sandboxes) while keeping scheduling requests low."""
    docs = [doc for doc in yaml.safe_load_all(manifest) if doc]
    for doc in docs:
        if doc["kind"] != "Job":
            continue
        container = doc["spec"]["template"]["spec"]["containers"][0]
        container["resources"] = {
            "requests": {"cpu": "2", "memory": "2Gi"},
            "limits": {"cpu": "8", "memory": "16Gi"},
        }
    return yaml.safe_dump_all(docs, sort_keys=False)


def render_template(
    cli: ate_env.AteEnv,
    cluster: Cluster,
    guest_image: str,
    rootfs_image: str,
    actor_memory: str,
    actor_cpu: str,
    durable_dirs: list[str] = (),
) -> str:
    manifest = output(
        cli(
            "manifest",
            "template",
            f"--template={COMPUTESDK_TEMPLATE}",
            f"--atespace={COMPUTESDK_ATESPACE}",
            f"--guest-image={guest_image}",
            f"--rootfs-image={rootfs_image}",
            f"--snapshots-bucket=gs://{cluster.bucket}/{COMPUTESDK_ATESPACE}/{COMPUTESDK_TEMPLATE}/",
        )
    )
    template_dict = yaml.safe_load(manifest)
    template_dict.pop("sandboxConfig", None)
    if "snapshotConfig" in template_dict:
        template_dict["snapshotConfig"].pop("storageLocation", None)
        template_dict["snapshotConfig"].pop("storage_location", None)
    template_dict["workerSelector"] = {"matchLabels": POOL_LABELS}
    template_dict["resources"] = {
        "limits": {
            "cpuMillicores": str(workloads.cpu_millicores(actor_cpu)),
            "memoryBytes": str(workloads.memory_bytes(actor_memory)),
        }
    }
    # A durable dir is the sandbox's memory on gvisor, rather than its root filesystem's overlay.
    for i, path in enumerate(durable_dirs):
        template_dict.setdefault("volumes", []).append({"name": f"durable-{i}", "durableDir": {}})
        template_dict["containers"][0].setdefault("volumeMounts", []).append(
            {"name": f"durable-{i}", "mountPath": path}
        )
    return yaml.safe_dump(template_dict, sort_keys=False)


def within(wanted: object, have: object) -> bool:
    """Whether have holds everything wanted does; it may hold more, as what substrate fills in."""
    if isinstance(wanted, dict):
        return isinstance(have, dict) and all(within(value, have.get(key)) for key, value in wanted.items())
    if isinstance(wanted, list):
        return isinstance(have, list) and len(wanted) == len(have) and all(map(within, wanted, have))
    return wanted == have


def template_deployed(ate: workloads.KubectlAte, wanted: dict) -> bool:
    """Whether the template substrate holds is the rendered one, with its golden snapshot taken."""
    get = ate("get", "actor-template", COMPUTESDK_TEMPLATE, "-a", COMPUTESDK_ATESPACE, "-o", "json")
    proc = subprocess.run(get, capture_output=True, text=True)
    try:
        have = json.loads(proc.stdout) if proc.returncode == 0 else None
    except ValueError:
        return False
    if not have or not have.get("status", {}).get("goldenSnapshotStatus", {}).get("goldenTag"):
        return False
    return all(within(wanted.get(key), have.get(key)) for key in ("containers", "volumes", "resources", "workerSelector"))


def rootfs_image_for(benchmark: str) -> str:
    return UBUNTU_ROOTFS_IMAGE if benchmark == "oci-tti" else ROOTFS_IMAGE


def deploy_computesdk_workload(
    cluster: Cluster,
    image_repo: str,
    sandbox_class: str,
    actor_memory: str,
    actor_cpu: str,
    durable_dirs: list[str] = (),
    rootfs_image_name: str = ROOTFS_IMAGE,
) -> None:
    """Deploys the ActorTemplate and worker pool for ComputeSDK workloads."""
    check_protos()
    api_image = ate_env.pinned_image(image_repo, "ate-env-api")
    guest_image = ate_env.pinned_image(image_repo, "ate-env-guest")
    rootfs_image = images.pin(images.image_ref(images.COMPUTESDK_BENCH_IMAGES, image_repo, rootfs_image_name))

    stack = render_stack(cluster, sandbox_class, sandboxed_nodes(cluster))

    with ate_env.ate_env() as cli:
        api = render_api(cli, api_image)
        template_yaml = render_template(cli, cluster, guest_image, rootfs_image, actor_memory, actor_cpu, durable_dirs)

    stream(cluster.kubectl("apply", "-f", "-"), input=stack)

    with workloads.kubectl_ate(cluster) as ate:
        ate_env.grant_api(ate, COMPUTESDK_ATESPACE, also=(runner_principal(cluster),))
        if ate_env.active_env_dir() == ate_env.SANDBOXENV_RL_DIR:
            ate_env.ensure_router_spiffe(cluster)
        stream(cluster.kubectl("apply", "-f", "-"), input=api)
        stream(
            cluster.kubectl(
                "rollout", "status", f"deployment/{ate_env.API}", f"--timeout={ate_env.DEFAULT_TIMEOUT_SECS}s",
                namespace=ate_env.NAMESPACE,
            )
        )
        worker_pool.wait_ready(cluster, name=COMPUTESDK_POOL, namespace=COMPUTESDK_ATESPACE)
        if template_deployed(ate, yaml.safe_load(template_yaml)):
            # Its golden snapshot stays on the nodes that restored from it, as a warm-up left it.
            log(f"computesdk: keeping {COMPUTESDK_ATESPACE}/{COMPUTESDK_TEMPLATE}, which is deployed as rendered")
            return
        workloads.delete_template(ate, COMPUTESDK_TEMPLATE, COMPUTESDK_ATESPACE)
        stream(ate("create", "actor-template", "-f", "-"), input=template_yaml)
        workloads.wait_golden_snapshot(ate, cluster, COMPUTESDK_TEMPLATE, 300, COMPUTESDK_ATESPACE, (COMPUTESDK_ATESPACE, COMPUTESDK_POOL))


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
    folder = report_folder(name, test_case or name, case)
    case = check_case(name, case)
    options = case[TYPE]
    provider = options["provider"]
    benchmark = options["benchmark"]

    if provider == "substrate" and sandbox_class(case) == "microvm" and not cluster.sandboxed_kvm:
        raise ComputeSDKError(
            f"case {name} is microvm, but cluster {cluster.name}'s sandboxed pool has no /dev/kvm for its guests"
        )

    run_id = run_id or f"{datetime.now(timezone.utc):%Y%m%dt%H%M%Sz}-{images.commit()[:12]}"
    if not LABEL_RE.fullmatch(run_id):
        raise ValueError(f"run id {run_id!r} is not a valid label value")

    bucket = report_bucket or cluster.bucket
    reports.refuse_reused(bucket, report_prefix, run_id, folder)

    runner_image = images.pin(images.image_ref(images.COMPUTESDK_BENCH_IMAGES, image_repo, RUNNER_IMAGE))
    on_substrate = provider == "substrate"
    template_data = None

    if on_substrate and deploy_workloads:
        deploy_computesdk_workload(
            cluster, image_repo, sandbox_class(case), options["actor-memory"], options["actor-cpu"],
            options["actor-durable-dirs"], rootfs_image_for(benchmark),
        )

    if on_substrate:
        template_data = workloads.deployed_template(cluster, COMPUTESDK_TEMPLATE, COMPUTESDK_ATESPACE)

    info = run_info.collect(
        cluster, case, cluster_config(name, case), COMPUTESDK_TEMPLATE if on_substrate else None, template_data,
        {RUNNER_IMAGE: runner_image}, bucket, pool=(COMPUTESDK_ATESPACE, COMPUTESDK_POOL) if on_substrate else None,
    )
    info["computesdk_benchmarks_commit"] = commit(COMPUTESDK_DIR)
    info["repeat"] = repeat or None

    values = {
        "RUNNER_IMAGE": runner_image,
        "BENCHMARK_RUNNER_KSA": cluster.runner_ksa,
        "BENCHMARK_NAME": benchmark,
        "BENCHMARK_PROVIDER": provider,
        "BENCHMARK_ITERATIONS": str(options["iterations"]),
        "BENCHMARK_CONCURRENCY": str(options["concurrency"]),
        "LIFECYCLE_PAUSE_MS": str(options.get("pause-ms", 0)),
        "SUBSTRATE_ATESPACE": COMPUTESDK_ATESPACE,
        "SUBSTRATE_TEMPLATE": COMPUTESDK_TEMPLATE,
        "SUBSTRATE_ENV_API_ADDR": ate_env.API_ADDR,
        "BENCHMARK_RUN_ID": run_id,
        "BENCHMARK_RECORD_NAME": name,
        "BENCHMARK_CASE": test_case or name,
        "BENCHMARK_REPEAT": str(repeat),
        "BENCHMARK_RUN_INFO": base64.b64encode(json.dumps(info).encode()).decode(),
        "BENCHMARK_REPORT_BUCKET": bucket,
        "BENCHMARK_REPORT_PREFIX": report_prefix,
        "BENCHMARK_REPORT_FOLDER": folder,
    }

    cluster.apply_namespace(NAMESPACE)
    if on_substrate:
        # Lets the runner through Substrate's default-deny ingress to its API.
        stream(cluster.kubectl("label", "namespace", NAMESPACE, "ate.dev/api-access=true", "--overwrite"))
    keys = PROVIDER_KEYS.get(provider, ())
    if keys:
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": PROVIDER_SECRET, "namespace": NAMESPACE},
            "data": {key: base64.b64encode(os.environ[key].encode()).decode() for key in keys},
        }
        stream(cluster.kubectl("apply", "--server-side", "-f", "-"), input=json.dumps(secret))

    log(f"computesdk: deleting previous {JOB}")
    stream(cluster.kubectl("delete", "job", JOB, "--ignore-not-found", "--cascade=foreground", "--wait", namespace=NAMESPACE))

    extra_env: dict[str, str] = {}
    if "burst-count" in options:
        extra_env["BURST_COUNT"] = str(options["burst-count"])
    if "idle-ms" in options:
        extra_env["IDLE_MS"] = str(options["idle-ms"])
    if "pause-wait-ms" in options:
        extra_env["BENCH_PAUSE_WAIT_MS"] = str(options["pause-wait-ms"])
    if "cpu-size" in options:
        extra_env["SUBSTRATE_CPU_SIZE"] = str(options["cpu-size"])

    pause_note = f", pause_ms: {options['pause-ms']}" if benchmark == "scale" else ""
    burst_note = "".join(f", {k.lower()}: {v}" for k, v in extra_env.items())
    log(
        f"computesdk: running {name} ({benchmark}) on {provider} (run {run_id}):\n"
        f"  runner: {runner_image}\n"
        f"  iterations: {options['iterations']}, concurrency: {options['concurrency']}{pause_note}{burst_note}\n"
        f"  reports: gs://{bucket}/{report_prefix}/{run_id}/{folder}/"
    )
    job_manifest = Template(MANIFEST.read_text()).substitute(values)
    if on_substrate:
        job_manifest = with_api_access(job_manifest)
    if extra_env:
        job_manifest = with_extra_env(job_manifest, extra_env)
    if benchmark in HIGH_CONCURRENCY_BENCHMARKS:
        job_manifest = with_scale_resources(job_manifest)
    started = f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
    stream(cluster.kubectl("apply", "-f", "-"), input=job_manifest)

    still_running = False
    wait_timeout = SCALE_WAIT_TIMEOUT_SECS if benchmark in HIGH_CONCURRENCY_BENCHMARKS else WAIT_TIMEOUT_SECS
    try:
        wait_started(cluster)
        with jobs.follow_logs(cluster, JOB, NAMESPACE) as stop_logs:
            wait_for_job(cluster, stop_logs, timeout_secs=wait_timeout)
    except ComputeSDKTimeout:
        still_running = True
        raise
    except (KeyboardInterrupt, SystemExit):
        log(f"computesdk: interrupted; stopping {JOB}")
        still_running = not jobs.stop(cluster, (JOB,), NAMESPACE, STOP_TIMEOUT_SECS)
        raise
    finally:
        if keys:
            subprocess.run(
                cluster.kubectl("delete", "secret", PROVIDER_SECRET, "--ignore-not-found", namespace=NAMESPACE),
                capture_output=True,
            )
        if on_substrate and not still_running:
            reports.record_cleanup(cluster, COMPUTESDK_ATESPACE, bucket, report_prefix, run_id, folder)
        reports.upload_logs(cluster, NAMESPACE, (JOB,), bucket, report_prefix, run_id, folder)
        if on_substrate:
            # Says which environments it had to wait for, and for how long.
            reports.upload_pod_logs(
                cluster, ate_env.NAMESPACE, f"app={ate_env.API}", ate_env.API, bucket, report_prefix, run_id, folder,
                since=started,
            )  # fmt: skip
        if not ON_CLOUD_RUN:
            reports.download_reports(bucket, report_prefix, run_id, folder)
