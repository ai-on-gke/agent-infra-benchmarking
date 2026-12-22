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

"""Installs substrate on a case's cluster from the submodule's images, which
builder.py pushes ahead of the run, with its ate-setup deploy ate-system,
configured from the cluster's Terraform outputs. The gVisor SandboxConfig's
assets are then mirrored into the cluster's bucket."""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

from .. import LABEL_RE, RUNNER_DIR, git, images
from ..infra.cluster import Cluster
from ..log import log
from ..process import output, retry, stream

SUBSTRATE_DIR = RUNNER_DIR.parent.parent / "dependency-repos" / "substrate"
SUBSTRATE_PATH = SUBSTRATE_DIR.relative_to(images.ROOT).as_posix()
# What a pre-built install takes: images.Components in
# cmd/ate-setup/internal/images, less the demos.
SUBSTRATE_PACKAGES = [
    "./cmd/ate-idp-server",
    "./cmd/ateapi",
    "./cmd/atecontroller",
    "./cmd/atelet",
    "./cmd/atenet",
    "./cmd/credential-provider/kubernetes-secrets",
    "./cmd/podcertcontroller",
    "./cmd/objectstore-plugin",
    "./cmd/ateworker-gvisor",
    "./cmd/ateworker-microvm",
]
# What workloads/manifests name by ko:// reference that a pre-built install
# doesn't take.
WORKLOAD_PACKAGES = ["./cmd/benchmarking/glutton"]
KO_REF = re.compile(r"ko://go\.ate\.dev/substrate/([^\s\"',\]}]+)")
ENVOY_DATAPLANE_DIR = f"{SUBSTRATE_PATH}/cmd/dataplane/envoy"
ENVOY_DATAPLANE = images.Image(
    name="envoy-dataplane", dockerfile=f"{ENVOY_DATAPLANE_DIR}/Dockerfile", context=ENVOY_DATAPLANE_DIR
)
ATE_SETUP = ["go", "run", "./cmd/ate-setup"]
# Where the benchmark's Jobs run, as benchmarks/jobs.py names it.
RUNNER_NAMESPACE = "benchmarking"
# The SandboxConfig ate-setup lays down.
GVISOR_CONFIG = "gvisor-default"
# Where in the cluster's bucket substrate stores every snapshot.
SNAPSHOT_PREFIX = "snapshots"
# Where in the cluster's bucket its assets are mirrored to, clear of the
# snapshot locations the object-store plugin refuses assets under.
ASSET_MIRROR_PREFIX = "sandbox-assets"
PODCERT_NAMESPACE = "podcertificate-controller-system"
PODCERT_DEPLOYMENT = "podcertificate-controller"


class SubstrateError(RuntimeError):
    pass


def revision() -> str:
    """The submodule's short commit, which every failure is explained against."""
    proc = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=SUBSTRATE_DIR, capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else "unknown revision"


@functools.cache
def build_version() -> str:
    """The submodule's build version, which the cluster labels its nodes with,
    read once per run. It has to be the one ate-setup stamps on the
    atelet DaemonSet, so it is worked out as ko.BuildVersion
    (cmd/ate-setup/internal/ko/ko.go) does: VERSION if set, else git describe
    in the submodule, else "dev"."""
    missing = missing_submodule()
    if missing:
        raise SubstrateError(f"the substrate build version requires {missing[0]}")
    version = os.environ.get("VERSION") or git.describe(SUBSTRATE_DIR) or "dev"
    # ate-setup rejects one that is not a label value rather than sanitizing it.
    if not LABEL_RE.fullmatch(version):
        raise SubstrateError(f"substrate build version {version!r} is not a Kubernetes label value; set VERSION")
    return version


def image_refs(repo: str) -> list[str]:
    """What install and resolve take from repo, tagged build_version(): every
    image of a pre-built install, SUBSTRATE_PACKAGES and envoy-dataplane, and
    the ones workloads/manifests name. builder.py pushes them, each named
    after the last element of its package, as ate-setup's ko runner
    (cmd/ate-setup/internal/ko) names them."""
    names = [package.rsplit("/", 1)[-1] for package in [*SUBSTRATE_PACKAGES, *WORKLOAD_PACKAGES]]
    repo = images.group_repo(repo, "substrate")
    return [images.ref(repo, name, build_version()) for name in [*names, ENVOY_DATAPLANE.name]]


def image_repo(cluster: Cluster) -> str:
    """Where the cluster's substrate images are: the substrate folder of its
    repository, as image_refs names them."""
    if not cluster.image_docker_repo:
        raise SubstrateError(
            f"cluster {cluster.name} names no repository of substrate images; a dev infra applied before it did"
            " needs --dev-infra-update"
        )
    return images.group_repo(cluster.image_docker_repo, "substrate")


def resolve(cluster: Cluster, manifest: str) -> str:
    """The manifest with each ko:// reference to substrate replaced by the
    image of it image_refs names, pinned to its digest."""
    repo = image_repo(cluster)
    # As image_refs names them.
    return KO_REF.sub(lambda ref: images.pin(f"{repo}/{ref[1].rsplit('/', 1)[-1]}:{build_version()}"), manifest)


def missing_submodule() -> list[str]:
    return [] if (SUBSTRATE_DIR / "go.mod").is_file() else [f"the substrate submodule in {SUBSTRATE_DIR}"]


def pinned_commit() -> str:
    """The submodule commit the repo pins: in its index, which is HEAD's
    unless a new one is staged."""
    entry = output(["git", "ls-files", "--stage", "--", SUBSTRATE_PATH], cwd=images.ROOT).split()
    if len(entry) < 2 or entry[0] != "160000":
        raise SubstrateError(f"the repo pins no submodule at {SUBSTRATE_PATH}")
    return entry[1]


def check_pinned() -> None:
    """Refuses a submodule checked out at another commit than the one the
    repo pins, as after a pull without git submodule update: the run would
    build, benchmark and label that other substrate. A new pin staged with
    git add counts, and uncommitted changes in the submodule are allowed: the
    build version marks them -dirty, and run.json the repo's state."""
    missing = missing_submodule()
    if missing:
        raise SubstrateError(f"{missing[0]} is not checked out; run git submodule update --init")
    pinned, checked_out = pinned_commit(), git.head(SUBSTRATE_DIR)
    if pinned != checked_out:
        raise SubstrateError(
            f"{SUBSTRATE_PATH} is checked out at {checked_out[:12]}, but the repo pins {pinned[:12]}; run"
            f" git submodule update, or git add {SUBSTRATE_PATH} to benchmark the commit it is at"
        )
    if output(["git", "status", "--porcelain"], cwd=SUBSTRATE_DIR).strip():
        log(f"substrate: {SUBSTRATE_PATH} has uncommitted changes; its build version is {build_version()}", "WARNING")


def missing_requirements() -> list[str]:
    """What installing it takes; builder.py says what building it does."""
    missing = [tool for tool in ("go", "gcloud") if not shutil.which(tool)]
    return list(dict.fromkeys(missing + images.missing_requirements() + missing_submodule()))


def install(cluster: Cluster, microvm: bool = False) -> None:
    """From the images image_refs names, so the installer builds nothing, and
    with microvm the microvm SandboxConfig too. A failed install runs again
    from the start."""
    retry(f"substrate on cluster {cluster.name}", lambda: install_once(cluster, microvm))


def install_microvm(cluster: Cluster) -> None:
    """The microvm SandboxConfig and its assets alone, on a cluster substrate
    is installed on."""
    retry(f"substrate's microvm SandboxConfig on cluster {cluster.name}", lambda: install_microvm_once(cluster))


def install_env(cluster: Cluster) -> dict[str, str]:
    if not cluster.snapshot_transfer_gsa:
        raise SubstrateError(
            f"cluster {cluster.name} has no snapshot transfer account, which substrate requires; apply its"
            " infra again (a dev infra with --dev-infra-update)"
        )
    return {
        "SNAPSHOT_TRANSFER_GSA_NAME": cluster.snapshot_transfer_gsa,
        "SNAPSHOT_LOCATION": f"gs://{cluster.bucket}/{SNAPSHOT_PREFIX}/",
        "PROJECT_ID": cluster.project_id,
        "CLUSTER_NAME": cluster.name,
        "CLUSTER_LOCATION": cluster.location,
        "BUCKET_NAME": cluster.bucket,
        "ATE_IMAGE_REPO": image_repo(cluster),
        "ATE_IMAGE_TAG": build_version(),
        # The nodes' platform, whatever the build host's.
        "KO_DEFAULTPLATFORMS": images.DEFAULT_PLATFORM,
        # The one get_credentials wrote, internal endpoint and all, rather than
        # the developer's own, so the installer runs no get-credentials of its own.
        "KUBECTL_CONTEXT": cluster.context,
        "KUBECONFIG": str(cluster.kubeconfig),
        # A .ate-dev-env.sh in the submodule would name another cluster.
        "NO_DEV_ENV": "1",
    }


def install_once(cluster: Cluster, microvm: bool) -> None:
    cluster.get_credentials()
    env = install_env(cluster)
    log(f"substrate: installing on cluster {cluster.name}")
    # The benchmark's pods and ate-env-api call ateapi and atenet-router as these identities.
    runner = (
        f"spiffe://cluster.local/ns/{RUNNER_NAMESPACE}/sa/{cluster.runner_ksa},"
        f"spiffe://cluster.local/ns/ate-env/sa/ate-env-api"
    )
    ate_setup = [
        "deploy",
        "ate-system",
        # ate-setup stages the microvm assets in <bucket>-assets and applies
        # their SandboxConfig as well, unless told gvisor alone.
        f"--sandbox-classes={'gvisor,microvm' if microvm else 'gvisor'}",
        # Egress credential injection is off: no workload needs the bundled
        # provider, and the installer requires a choice either way.
        '--credential-provider={"enabled":false}',
        # ate-env-api's pod identity, as env's README asks for.
        f"--ingress-allowed-spiffe-ids={runner},spiffe://cluster.local/ns/ate-system/sa/atenet-client,spiffe://cluster.local/ns/ate-env/sa/default",
        # kubectl-ate's own, which the runner deploys the templates with.
        f"--ateapi-authz-bootstrap-owners=system:serviceaccount:ate-system:ate-client,{runner}",
    ]
    stream(ATE_SETUP + ate_setup, env=env, cwd=SUBSTRATE_DIR)
    mirror_gvisor_assets(cluster)


def tune_podcert(cluster: Cluster, settings: dict) -> None:
    """Sets the podcertificate-controller's workers per signer and client-go
    rate limits to a case's install.substrate.podcert, those it gives, on top
    of what the install laid down. It stays so for later cases on the
    cluster."""
    if not settings:
        return
    cluster.get_credentials()
    get = cluster.kubectl("get", "deployment", PODCERT_DEPLOYMENT, "-o=json", namespace=PODCERT_NAMESPACE)
    container = json.loads(output(get))["spec"]["template"]["spec"]["containers"][0]
    flags = {key: value for key, value in settings.items() if key != "workers-per-signer"}
    args = [arg for arg in container["args"] if arg.split("=", 1)[0].removeprefix("--") not in flags]
    args += [f"--{key}={value}" for key, value in flags.items()]
    env = container.get("env") or []
    if "workers-per-signer" in settings:
        env = [var for var in env if var["name"] != "WORKERS_PER_SIGNER"]
        env.append({"name": "WORKERS_PER_SIGNER", "value": str(settings["workers-per-signer"])})
    patch = [
        {"op": "replace", "path": "/spec/template/spec/containers/0/args", "value": args},
        {"op": "replace", "path": "/spec/template/spec/containers/0/env", "value": env},
    ]
    log(f"substrate: setting podcertificate-controller to {settings}")
    deployment = f"deployment/{PODCERT_DEPLOYMENT}"
    stream(cluster.kubectl("patch", deployment, "--type=json", f"--patch={json.dumps(patch)}", namespace=PODCERT_NAMESPACE))
    stream(cluster.kubectl("rollout", "status", deployment, "--timeout=300s", namespace=PODCERT_NAMESPACE))


def install_microvm_once(cluster: Cluster) -> None:
    cluster.get_credentials()
    log(f"substrate: installing the microvm SandboxConfig and its assets on cluster {cluster.name}")
    stream(ATE_SETUP + ["deploy", "sandboxconfig", "--sandbox-classes=microvm"], env=install_env(cluster), cwd=SUBSTRATE_DIR)


def mirror_gvisor_assets(cluster: Cluster) -> None:
    """Copies GVISOR_CONFIG's gs:// assets in other buckets into the cluster's
    bucket, and points the config at the copies. atelet's Workload Identity
    token can't read a public bucket without uniform bucket-level access, such
    as gs://gvisor, and atelet doesn't fall back to reading it anonymously
    (agent-substrate/substrate#2613)."""
    config = json.loads(output(cluster.kubectl("get", "sandboxconfig", GVISOR_CONFIG, "-o=json")))
    copies = []
    for i, version in enumerate(config["spec"]["versions"]):
        for arch, assets in (version.get("assets") or {}).items():
            for name, asset in assets.items():
                url = asset["url"]
                bucket, _, path = url.removeprefix("gs://").partition("/")
                if not url.startswith("gs://") or bucket == cluster.bucket:
                    continue
                mirror = f"gs://{cluster.bucket}/{ASSET_MIRROR_PREFIX}/{bucket}/{path}"
                patch = {"op": "replace", "path": f"/spec/versions/{i}/assets/{arch}/{name}/url", "value": mirror}
                copies.append((url, mirror, patch))

    def copy(entry: tuple[str, str, dict]) -> dict:
        url, mirror, patch = entry
        log(f"substrate: mirroring {url} to {mirror}")
        stream(["gcloud", "storage", "cp", "--no-clobber", url, mirror])
        return patch

    # The copies are independent and each is a download plus an upload, so
    # they run together; the patch below waits for all of them, as before.
    with ThreadPoolExecutor(max_workers=8) as pool:
        patch = list(pool.map(copy, copies))
    if patch:
        stream(cluster.kubectl("patch", "sandboxconfig", GVISOR_CONFIG, "--type=json", f"--patch={json.dumps(patch)}"))
