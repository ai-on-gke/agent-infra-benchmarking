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
pushes of it, on a case's cluster: the ate-env-api service and a WorkerPool,
as env's own `ate-env manifest` writes them, and a base ActorTemplate, as
`ate-env manifest template` writes it. env writes them for a stock cluster's
gVisor; what is overridden for this one is said where it is."""

from __future__ import annotations

import functools
import json
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

import yaml

from .. import RUNNER_DIR, git, images, workloads
from ..control_planes import substrate, worker_pool
from ..infra.cluster import Cluster
from ..log import log
from ..process import output, stream

DEPENDENCY_REPOS = RUNNER_DIR.parent.parent / "dependency-repos"
ENV_DIR = DEPENDENCY_REPOS / "env"
SANDBOXENV_RL_DIR = DEPENDENCY_REPOS / "sandboxenv-rl"


class EnvError(RuntimeError):
    pass


def active_env_dir() -> Path:
    """sandboxenv-rl when it is checked out, else env."""
    if (SANDBOXENV_RL_DIR / "go.mod").is_file():
        return SANDBOXENV_RL_DIR
    return ENV_DIR


def api_principal() -> str:
    """Substrate's name for ate-env-api: its dedicated ServiceAccount in
    sandboxenv-rl, or the namespace's default ServiceAccount in env."""
    sa = API if active_env_dir() == SANDBOXENV_RL_DIR else "default"
    return f"user:system:serviceaccount:{NAMESPACE}:{sa}"


PACKAGES = ["./cmd/ate-env-api", "./cmd/ate-env-guest"]
# env's defaults. ate-env-api creates the environments' atespace as it starts.
NAMESPACE = "ate-env"
ENV_ATESPACE = "ate-env"
API = "ate-env-api"
API_PORT = 7777
API_ADDR = f"{API}.{NAMESPACE}.svc.cluster.local:{API_PORT}"
# Substrate's name for ate-env-api, which env's manifest runs as the namespace's default ServiceAccount.
API_PRINCIPAL = f"user:system:serviceaccount:{NAMESPACE}:default"
DEFAULT_TIMEOUT_SECS = 300

AteEnv = Callable[..., list[str]]


def missing_requirements() -> list[str]:
    missing = [tool for tool in ("go", "git", "kubectl") if not shutil.which(tool)]
    if not (active_env_dir() / "go.mod").is_file():
        missing.append(f"the env submodule in {ENV_DIR}")
    # kubectl-ate is substrate's, built in its submodule.
    return list(dict.fromkeys(missing + workloads.missing_requirements()))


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
    it. If the atespace already has an access policy missing any of them, it is
    updated to bind them as editors."""
    workloads.ensure_atespace(ate, atespace)
    principal = api_principal()
    wanted = list(dict.fromkeys([principal, *also]))
    policy = yaml.safe_dump({"metadata": {"name": "default"}, "bindings": [{"role": "editor", "members": wanted}]})
    created = subprocess.run(
        ate("create", "access-policy", "-a", atespace, "-f", "-"), input=policy, text=True, capture_output=True
    )
    if not created.returncode:
        return
    existing = subprocess.run(ate("get", "access-policy", "-a", atespace, "-o", "yaml"), text=True, capture_output=True)
    if existing.returncode:
        raise EnvError(f"cannot create atespace {atespace}'s access policy: {created.stderr.strip()}")
    doc = yaml.safe_load(existing.stdout) or {}
    bindings = list(doc.get("bindings") or [])
    bound = {
        member
        for b in bindings
        if b.get("role") in ("editor", "owner")
        for member in (b.get("members") or ())
    }
    missing = [member for member in wanted if member not in bound]
    if not missing:
        return
    editor = next((b for b in bindings if b.get("role") == "editor"), None)
    if editor is None:
        bindings.append({"role": "editor", "members": missing})
    else:
        editor["members"] = list(dict.fromkeys([*(editor.get("members") or ()), *missing]))
    doc["bindings"] = bindings
    updated = subprocess.run(
        ate("update", "access-policy", "-a", atespace, "-f", "-"),
        input=yaml.safe_dump(doc, sort_keys=False),
        text=True,
        capture_output=True,
    )
    if not updated.returncode:
        return
    if principal in missing:
        raise EnvError(
            f"atespace {atespace}'s access policy does not bind {principal} and update failed: {updated.stderr.strip()}"
        )
    for member in missing:
        log(f"env: atespace {atespace}'s access policy does not bind {member}; add it as an editor", "WARNING")


def render_stack(
    cli: AteEnv,
    cluster: Cluster,
    sandbox_class: str,
    worker_count: int,
    api_image: str,
    template: str,
    pool_labels: dict,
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
    pool["metadata"].setdefault("labels", {}).update(pool_labels)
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

