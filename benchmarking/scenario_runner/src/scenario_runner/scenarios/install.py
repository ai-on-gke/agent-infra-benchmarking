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

"""The `install` in a case's type's mapping: what the scenario-runner installs
on its cluster before running it, a mapping of each to its own settings,
nothing when left out. Apart from cases, which the runners that read it are
imported by."""

from __future__ import annotations

from ..control_planes.worker_pool import SANDBOX_CONFIGS

INSTALL = "install"
SUBSTRATE = "substrate"
AGENT_SANDBOX = "agent-sandbox"
# The control planes, of which a case installs one at most.
CONTROL_PLANES = [SUBSTRATE, AGENT_SANDBOX]
# Each's class of the case's workers, which substrate is installed with too.
SANDBOX_CLASS = "sandbox-class"
# substrate's podcertificate-controller settings, a mapping of PODCERT_KEYS,
# left at the install's defaults when left out.
PODCERT = "podcert"
PODCERT_KEYS = {"workers-per-signer", "kube-api-qps", "kube-api-burst"}
KEYS = {SUBSTRATE: {SANDBOX_CLASS}, AGENT_SANDBOX: {SANDBOX_CLASS}}
OPTIONAL = {SUBSTRATE: {PODCERT}, AGENT_SANDBOX: set()}


def check_install(given: object) -> None:
    """Raises ValueError, its message what is wrong with the case's `install`."""
    if not isinstance(given, dict):
        raise ValueError(f"must be a mapping of {', '.join(KEYS)} to their settings, got {given!r}")
    unknown = given.keys() - KEYS.keys()
    if unknown:
        raise ValueError(f"has unknown {', '.join(sorted(unknown))}")
    if len(given.keys() & set(CONTROL_PLANES)) > 1:
        raise ValueError(f"may name one of {', '.join(CONTROL_PLANES)} at most")
    for name, settings in given.items():
        if not isinstance(settings, dict) or not KEYS[name] <= settings.keys() <= KEYS[name] | OPTIONAL[name]:
            keys = ", ".join([*sorted(KEYS[name]), *(f"optionally {key}" for key in sorted(OPTIONAL[name]))])
            raise ValueError(f"`{name}` must be a mapping of {keys}, got {settings!r}")
        if settings[SANDBOX_CLASS] not in SANDBOX_CONFIGS:
            raise ValueError(f"`{name}.{SANDBOX_CLASS}` must be one of {', '.join(SANDBOX_CONFIGS)}")
        if PODCERT in settings:
            check_podcert(f"{name}.{PODCERT}", settings[PODCERT])
    # Nothing installs a microvm runtime without substrate.
    if AGENT_SANDBOX in given and given[AGENT_SANDBOX][SANDBOX_CLASS] != "gvisor":
        raise ValueError(f"`{AGENT_SANDBOX}.{SANDBOX_CLASS}` must be gvisor")


def check_podcert(where: str, given: object) -> None:
    if not isinstance(given, dict) or not given or not given.keys() <= PODCERT_KEYS:
        raise ValueError(f"`{where}` must be a mapping of any of {', '.join(sorted(PODCERT_KEYS))}, got {given!r}")
    for key, value in given.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"`{where}.{key}` must be a whole number from 1, got {value!r}")


def installs(case: dict) -> dict:
    return (case.get(case["type"]) or {}).get(INSTALL) or {}


def control_plane(case: dict) -> str | None:
    """The control plane the case installs, None for none."""
    return next((name for name in CONTROL_PLANES if name in installs(case)), None)


def sandbox_class(case: dict) -> str | None:
    """The class of the case's workers, None without a control plane."""
    plane = control_plane(case)
    return installs(case)[plane][SANDBOX_CLASS] if plane else None


def podcert(case: dict) -> dict:
    """The case's substrate podcertificate-controller settings, empty for the
    install's defaults."""
    return (installs(case).get(SUBSTRATE) or {}).get(PODCERT) or {}
