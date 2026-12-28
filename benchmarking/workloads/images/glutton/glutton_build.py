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

"""The glutton binary e2b_template.py and modal_image.py put in their
images, built from the substrate submodule."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

SUBSTRATE_DIR = Path(__file__).resolve().parents[4] / "dependency-repos" / "substrate"
# The port the cases' worker reaches glutton on: not 80, which E2B's template
# user cannot bind.
PORT = 8080
# What starts glutton serving HTTP on PORT, the modal cases' --modal-command.
COMMAND = f"glutton --mode=http --grpc-listen-addr=:{PORT} --metrics-listen-addr=:9090 --data-dir=/tmp/glutton"


def build_glutton(out: Path) -> None:
    env = {**os.environ, "CGO_ENABLED": "0", "GOOS": "linux", "GOARCH": "amd64"}
    build = ["go", "build", "-o", str(out), "./cmd/benchmarking/glutton"]
    subprocess.run(build, cwd=SUBSTRATE_DIR, env=env, check=True)
