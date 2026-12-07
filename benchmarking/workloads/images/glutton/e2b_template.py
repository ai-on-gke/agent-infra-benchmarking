# /// script
# requires-python = ">=3.11"
# dependencies = ["e2b==2.56.0"]
# ///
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

"""Builds the E2B template the boomer worker's e2b provider runs glutton
from: glutton built from the substrate submodule, on E2B's base image,
serving HTTP on port 8080. Needs E2B_API_KEY and Go; run it with

    uv run benchmarking/workloads/images/glutton/e2b_template.py
"""

from __future__ import annotations

import argparse
import os
import subprocess
import tempfile
from pathlib import Path

from e2b import Template, default_build_logger, wait_for_url

ROOT = Path(__file__).resolve().parents[4]
SUBSTRATE_DIR = ROOT / "dependency-repos" / "substrate"
# The case's worker --workload-template.
DEFAULT_NAME = "boomer-glutton"
# The case's worker --e2b-port. Not 80, which the template's user cannot bind.
PORT = 8080


def build_glutton(out: Path) -> None:
    env = {**os.environ, "CGO_ENABLED": "0", "GOOS": "linux", "GOARCH": "amd64"}
    build = ["go", "build", "-o", str(out), "./cmd/benchmarking/glutton"]
    subprocess.run(build, cwd=SUBSTRATE_DIR, env=env, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name", default=DEFAULT_NAME, help="the template's name")
    parser.add_argument("--cpu", type=int, default=2, help="vCPUs a sandbox gets unless the worker's --e2b-cpu says")
    parser.add_argument("--memory-mb", type=int, default=1024, help="MiB a sandbox gets unless --e2b-memory-mb says")
    args = parser.parse_args()
    if not os.environ.get("E2B_API_KEY"):
        parser.error("E2B_API_KEY is not set")
    with tempfile.TemporaryDirectory() as context:
        build_glutton(Path(context) / "glutton")
        template = (
            Template(file_context_path=context)
            .from_base_image()
            .copy("glutton", "/usr/local/bin/glutton", mode=0o755)
            .set_start_cmd(
                f"glutton --mode=http --grpc-listen-addr=:{PORT} --metrics-listen-addr=:9090 --data-dir=/tmp/glutton",
                wait_for_url(f"http://localhost:{PORT}/readyz"),
            )
        )
        Template.build(
            template, args.name, cpu_count=args.cpu, memory_mb=args.memory_mb, on_build_logs=default_build_logger()
        )
    print(f"built E2B template {args.name}")


if __name__ == "__main__":
    main()
