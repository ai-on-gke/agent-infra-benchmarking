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

"""Deploys agent-substrate/env, from its submodule and the images builder.py
pushes of it, on a case's cluster for the sandbox-benchmark: the ate-env-api service and a WorkerPool,
as env's own `ate-env manifest` writes them, and the py312 ActorTemplate, as
`ate-env manifest template` writes it, running the benchmark's rootfs image.
env writes them for a stock cluster's gVisor; what is overridden for this
one is said where it is. Or deletes them."""

from __future__ import annotations

import functools
import json
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from typing import Callable, Iterator

import yaml

from ... import RUNNER_DIR, git, images, workloads
from ...control_planes import substrate, worker_pool
from ...infra.cluster import Cluster
from ...log import log
from ...process import output, stream

DEPENDENCY_REPOS = RUNNER_DIR.parent.parent / "dependency-repos"
ENV_DIR = DEPENDENCY_REPOS / "env"
SANDBOXENV_RL_DIR = DEPENDENCY_REPOS / "sandboxenv-rl"


def active_env_dir() -> Path:
    # An uninitialised submodule leaves its directory empty.
    if (SANDBOXENV_RL_DIR / "go.mod").is_file():
        return SANDBOXENV_RL_DIR
    return ENV_DIR


ENV_PATH = ENV_DIR.relative_to(images.ROOT).as_posix()
# Pins the env commit its ate_env client and the API it calls are from.
PROVIDER = DEPENDENCY_REPOS / "ai-sandbox-benchmark" / "providers" / "substrate.py"
PACKAGES = ["./cmd/ate-env-api", "./cmd/ate-env-guest"]
# env's defaults. ate-env-api creates the environments' atespace as it starts.
NAMESPACE = "ate-env"
ENV_ATESPACE = "ate-env"
API = "ate-env-api"
API_PORT = 7777
API_ADDR = f"{API}.{NAMESPACE}.svc.cluster.local:{API_PORT}"
# Substrate's name for ate-env-api, which env's manifest runs as the namespace's default ServiceAccount.
API_PRINCIPAL = f"user:system:serviceaccount:{NAMESPACE}:default"
# In ENV_ATESPACE, as env looks a template up in the environment's atespace.
TEMPLATE = "py312"
# ate-env manifest's name for the template's pool.
POOL = f"{TEMPLATE}-workerpool"
# What the template's workerSelector picks, so its actors keep off other pools.
POOL_LABELS = {"workload": "sandbox-benchmark-ateom"}
ROOTFS_IMAGE = "sandbox-benchmark-rootfs"
# numpy, scipy and pandas do not fit workloads' 256Mi default.
DEFAULT_ACTOR_MEMORY = "1Gi"
# The vCPUs the other providers' sandboxes get, so substrate's is no bigger.
DEFAULT_ACTOR_CPU = "2"
DEFAULT_TIMEOUT_SECS = 300

AteEnv = Callable[..., list[str]]


class EnvError(RuntimeError):
    pass


def missing_requirements() -> list[str]:
    missing = [tool for tool in ("go", "git", "kubectl") if not shutil.which(tool)]
    if not (ENV_DIR / "go.mod").is_file():
        missing.append(f"the env submodule in {ENV_DIR}")
    # kubectl-ate is substrate's, built in its submodule.
    return list(dict.fromkeys(missing + workloads.missing_requirements()))


def check_client() -> None:
    """Refuses an env submodule at another commit than the one the provider's
    client is pinned to."""
    if active_env_dir() != ENV_DIR:
        return
    pinned = re.search(r'^ENV_COMMIT = "([0-9a-f]{40})"', PROVIDER.read_text(), re.MULTILINE)
    head = git.head(ENV_DIR)
    if not pinned:
        raise EnvError(f"no ENV_COMMIT in {PROVIDER}")
    if pinned[1] != head:
        raise EnvError(f"the env submodule is at {head}, but {PROVIDER.name}'s client is pinned to {pinned[1]}")


@functools.cache
def build_version() -> str:
    """What env's images are tagged, read once per run: git describe in the
    submodule, as substrate's build version is, so they are built again only
    once it moves."""
    return git.describe(active_env_dir()) or "dev"


def image_refs(repo: str) -> list[str]:
    """ate-env-api and ate-env-guest in repo, which builder.py pushes, each
    named after the last element of its package as ko --base-import-paths
    names it."""
    repo = images.group_repo(repo, "env")
    return [images.ref(repo, package.rsplit("/", 1)[-1], build_version()) for package in PACKAGES]


def pinned_image(repo: str, name: str) -> str:
    """One of image_refs, pinned."""
    return images.pin(images.ref(images.group_repo(repo, "env"), name, build_version()))


@contextmanager
def ate_env() -> Iterator[AteEnv]:
    """Builds env's CLI once and yields what makes a command of it."""
    with tempfile.TemporaryDirectory() as tmp:
        binary = f"{tmp}/ate-env"
        stream(["go", "build", "-o", binary, "./cmd/ate-env"], cwd=active_env_dir())
        yield lambda *args: [binary, *args]


def grant_api(ate: workloads.KubectlAte, atespace: str = ENV_ATESPACE, also: tuple[str, ...] = ()) -> None:
    """Creates atespace and makes ate-env-api an editor of it, as env's README
    has a Substrate administrator do before deploying it: ate-env-api fails to
    start without access to it. The principals in also are made editors with
    it. An access policy the atespace already has is kept, and refused if it
    lacks ate-env-api; one that lacks any of also is only warned about."""
    workloads.ensure_atespace(ate, atespace)
    policy = yaml.safe_dump({"bindings": [{"role": "editor", "members": [API_PRINCIPAL, *also]}]})
    created = subprocess.run(
        ate("create", "access-policy", "-a", atespace, "-f", "-"), input=policy, text=True, capture_output=True
    )
    if not created.returncode:
        return
    existing = subprocess.run(ate("get", "access-policy", "-a", atespace, "-o", "yaml"), text=True, capture_output=True)
    if existing.returncode:
        raise EnvError(f"cannot create atespace {atespace}'s access policy: {created.stderr.strip()}")
    if API_PRINCIPAL not in existing.stdout:
        raise EnvError(f"atespace {atespace}'s access policy does not bind {API_PRINCIPAL}; add it as an editor")
    for member in also:
        if member not in existing.stdout:
            log(f"env: atespace {atespace}'s access policy does not bind {member}; add it as an editor", "WARNING")


def render_stack(
    cli: AteEnv,
    cluster: Cluster,
    sandbox_class: str,
    worker_count: int,
    api_image: str,
    template: str = TEMPLATE,
    pool_labels: dict | None = None,
) -> str:
    """env's namespace, WorkerPool and ate-env-api, with the pool fitted to the
    cluster and the case's sandbox class."""
    cmd = [
        "manifest",
        f"--namespace={NAMESPACE}",
        f"--template={template}",
        f"--api-image={api_image}",
        # substrate.resolve pins it to its image in the repository.
        f"--worker-image=ko://go.ate.dev/substrate/cmd/ateworker-{sandbox_class}",
        f"--replicas={worker_count}",
    ]
    if active_env_dir() == SANDBOXENV_RL_DIR:
        cmd.append("--insecure-no-auth")
    manifest = output(cli(*cmd))
    docs = list(yaml.safe_load_all(manifest))
    pool = next(doc for doc in docs if doc["kind"] == "WorkerPool")
    pool["apiVersion"] = "ate.dev/v1"
    pool["metadata"].setdefault("labels", {}).update(pool_labels or POOL_LABELS)
    # env's pool is gvisor-default's alone.
    config_name = worker_pool.SANDBOX_CONFIGS[sandbox_class]
    pool["spec"]["sandboxClasses"] = [{"name": sandbox_class, "configRef": {"name": config_name}}]
    # env's workers go on any node; the sandboxed nodes are the benchmarking
    # workers, tainted for any class, as in worker-pool.yaml.tmpl.
    pool["spec"]["template"] = {
        "nodeSelector": {"benchmarking-worker": "true"},
        "tolerations": [{"key": "ate.dev/sandboxClass", "operator": "Exists", "effect": "NoSchedule"}],
    }
    return substrate.resolve(cluster, yaml.safe_dump_all(docs, sort_keys=False))


def render_template(
    cli: AteEnv,
    cluster: Cluster,
    sandbox_class: str,
    guest_image: str,
    rootfs_image: str,
    actor_memory: str,
    actor_cpu: str,
) -> str:
    """env's ActorTemplate running rootfs_image, with the guest mounted into
    it, on the case's sandbox class and the pool render_stack labels."""
    manifest = output(
        cli(
            "manifest",
            "template",
            f"--template={TEMPLATE}",
            f"--atespace={ENV_ATESPACE}",
            f"--guest-image={guest_image}",
            f"--rootfs-image={rootfs_image}",
            f"--snapshots-bucket=gs://{cluster.bucket}/{ENV_ATESPACE}/{TEMPLATE}/",
        )
    )
    template = yaml.safe_load(manifest)
    template.pop("sandboxConfig", None)
    if "snapshotConfig" in template:
        template["snapshotConfig"].pop("storageLocation", None)
        template["snapshotConfig"].pop("storage_location", None)
    template["workerSelector"] = {"matchLabels": POOL_LABELS}
    template["resources"] = {
        "limits": {
            "cpuMillicores": str(workloads.cpu_millicores(actor_cpu)),
            "memoryBytes": str(workloads.memory_bytes(actor_memory)),
        }
    }
    return yaml.safe_dump(template, sort_keys=False)


def deploy(
    cluster: Cluster,
    image_repo: str,
    sandbox_class: str,
    worker_count: int,
    actor_memory: str = DEFAULT_ACTOR_MEMORY,
    actor_cpu: str = DEFAULT_ACTOR_CPU,
    timeout: int = DEFAULT_TIMEOUT_SECS,
) -> None:
    """Deploys env and the template from their images in image_repo, image_refs
    and the sandbox-benchmark's rootfs of this tree, and waits
    for the template's golden snapshot. Always a new pool, so no run starts
    on workers the last one warmed."""
    check_client()
    api_image, guest_image = pinned_image(image_repo, "ate-env-api"), pinned_image(image_repo, "ate-env-guest")
    rootfs_image = images.pin(images.image_ref(images.SANDBOX_BENCHMARK_IMAGES, image_repo, ROOTFS_IMAGE))
    with ate_env() as cli:
        stack = render_stack(cli, cluster, sandbox_class, worker_count, api_image)
        template = render_template(cli, cluster, sandbox_class, guest_image, rootfs_image, actor_memory, actor_cpu)

    worker_pool.delete(cluster, timeout, POOL, NAMESPACE)
    with workloads.kubectl_ate(cluster) as ate:
        grant_api(ate)
        log(f"env: deploying {API} and {POOL} (replicas={worker_count}, sandbox_class={sandbox_class}) in {NAMESPACE}")
        stream(cluster.kubectl("apply", "-f", "-"), input=stack)
        stream(cluster.kubectl("rollout", "status", f"deployment/{API}", f"--timeout={timeout}s", namespace=NAMESPACE))
        worker_pool.wait_ready(cluster, timeout, POOL, NAMESPACE)

        log(
            f"env: registering {ENV_ATESPACE}/{TEMPLATE} (rootfs={rootfs_image}, actor_memory={actor_memory},"
            f" actor_cpu={actor_cpu},"
            f" bucket=gs://{cluster.bucket}/{ENV_ATESPACE}/{TEMPLATE}/)"
        )
        # Templates are immutable. Deleting one also deletes its golden actor and snapshot.
        workloads.delete_template(ate, TEMPLATE, ENV_ATESPACE)
        stream(ate("create", "actor-template", "-f", "-"), input=template)
        workloads.wait_golden_snapshot(ate, cluster, TEMPLATE, timeout, ENV_ATESPACE, (NAMESPACE, POOL))
    log(f"env: {ENV_ATESPACE}/{TEMPLATE} ready")


def deploy_base(
    cluster: Cluster,
    image_repo: str,
    sandbox_class: str,
    worker_count: int,
    base_template: str = "default-template",
    actor_memory: str = "4Gi",
    actor_cpu: str = "2",
    timeout: int = DEFAULT_TIMEOUT_SECS,
) -> None:
    """Deploys ate-env-api and a WorkerPool for swebench, and registers the base
    template (default-template) without a fixed rootfs image, so ate-env-api
    derives per-image templates dynamically."""
    check_client()
    api_image, guest_image = pinned_image(image_repo, "ate-env-api"), pinned_image(image_repo, "ate-env-guest")
    labels = {"workload": f"{base_template}-workerpool"}
    with ate_env() as cli:
        stack = render_stack(
            cli, cluster, sandbox_class, worker_count, api_image, template=base_template, pool_labels=labels
        )
        tmpl_manifest = output(
            cli(
                "manifest",
                "template",
                f"--template={base_template}",
                f"--atespace={ENV_ATESPACE}",
                f"--guest-image={guest_image}",
                f"--snapshots-bucket=gs://{cluster.bucket}/{ENV_ATESPACE}/{base_template}/",
            )
        )
        template = yaml.safe_load(tmpl_manifest)
        template.pop("sandboxConfig", None)
        template["workerSelector"] = {"matchLabels": labels}
        template["resources"] = {
            "limits": {
                "cpuMillicores": str(workloads.cpu_millicores(actor_cpu)),
                "memoryBytes": str(workloads.memory_bytes(actor_memory)),
            }
        }
        template["snapshotConfig"] = {"preferredFidelity": "SNAPSHOT_FIDELITY_MEMORY"}

    pool_name = f"{base_template}-workerpool"
    worker_pool.delete(cluster, timeout, pool_name, NAMESPACE)
    log(f"env: deploying {API} and {pool_name} (replicas={worker_count}, sandbox_class={sandbox_class}) in {NAMESPACE}")
    stream(cluster.kubectl("apply", "-f", "-"), input=stack)

    # Substrate v1.0 requires ate-env-api's ServiceAccount to have editor on the atespace.
    policy = {
        "metadata": {"name": "default"},
        "bindings": [{"members": [f"user:system:serviceaccount:{NAMESPACE}:{API}"], "role": "editor"}],
    }
    with workloads.kubectl_ate(cluster) as ate:
        workloads.ensure_atespace(ate, ENV_ATESPACE)
        res = subprocess.run(
            ate("create", "access-policy", "-a", ENV_ATESPACE, "-f", "-"),
            input=json.dumps(policy),
            text=True,
            capture_output=True,
        )
        if res.returncode != 0:
            subprocess.run(
                ate("update", "access-policy", "-a", ENV_ATESPACE, "-f", "-"),
                input=json.dumps(policy),
                text=True,
                capture_output=True,
            )

    # Ensure atenet-router allows ate-env-api's SPIFFE ID on ingress
    ensure_router_spiffe(cluster)

    stream(cluster.kubectl("rollout", "status", f"deployment/{API}", f"--timeout={timeout}s", namespace=NAMESPACE))
    worker_pool.wait_ready(cluster, timeout, pool_name, NAMESPACE)

    log(f"env: registering base template {ENV_ATESPACE}/{base_template}")
    with workloads.kubectl_ate(cluster) as ate:
        workloads.ensure_atespace(ate, ENV_ATESPACE)
        workloads.delete_template(ate, base_template, ENV_ATESPACE)
        stream(ate("create", "actor-template", "-f", "-"), input=yaml.safe_dump(template, sort_keys=False))
    log(f"env: base template {ENV_ATESPACE}/{base_template} ready")


def ensure_router_spiffe(cluster: Cluster) -> None:
    """Ensures atenet-router deployment in ate-system allows ate-env-api's SPIFFE ID."""
    spiffe_id = f"spiffe://cluster.local/ns/{NAMESPACE}/sa/{API}"
    try:
        dep_proc = subprocess.run(
            cluster.kubectl("get", "deployment", "atenet-router", "-n", "ate-system", "-o", "json"),
            capture_output=True,
            text=True,
        )
        if dep_proc.returncode != 0:
            return
        dep = json.loads(dep_proc.stdout)
        containers = dep.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
        if not containers:
            return
        args = containers[0].get("args", [])
        prefix = "--ingress-allowed-spiffe-ids="
        for i, arg in enumerate(args):
            if arg.startswith(prefix):
                ids = [s for s in arg[len(prefix):].split(",") if s]
                if spiffe_id not in ids:
                    ids.append(spiffe_id)
                    args[i] = prefix + ",".join(ids)
                    patch = [{"op": "replace", "path": "/spec/template/spec/containers/0/args", "value": args}]
                    subprocess.run(
                        cluster.kubectl(
                            "patch", "deployment", "atenet-router", "-n", "ate-system", "--type=json", "-p", json.dumps(patch)
                        ),
                        capture_output=True,
                    )
                    subprocess.run(
                        cluster.kubectl("rollout", "status", "deployment/atenet-router", "-n", "ate-system", "--timeout=60s"),
                        capture_output=True,
                    )
                break
    except Exception as exc:
        log(f"env: warning: could not patch atenet-router spiffe IDs: {exc}", "WARNING")


def delete(cluster: Cluster, timeout: int = DEFAULT_TIMEOUT_SECS) -> None:
    """Deletes the template, the pool, and env's namespace. The atespace is
    left to ate-env-api, which creates it."""
    log("env: deleting")
    with workloads.kubectl_ate(cluster) as ate:
        workloads.delete_template(ate, TEMPLATE, ENV_ATESPACE)
    worker_pool.delete(cluster, timeout, POOL, NAMESPACE)
    stream(cluster.kubectl("delete", "namespace", NAMESPACE, "--ignore-not-found", "--wait=true"))
