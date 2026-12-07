# /// script
# requires-python = ">=3.11"
# dependencies = ["modal==1.7.0"]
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

"""Publishes the Modal Image the boomer worker's modal provider runs glutton
from, with --modal-published-image: glutton built from the substrate
submodule, on Modal's Debian slim image. The worker's --modal-command,
glutton_build.COMMAND, starts it. Needs MODAL_TOKEN_ID and
MODAL_TOKEN_SECRET, or ~/.modal.toml, and Go; run it with

    uv run benchmarking/workloads/images/glutton/modal_image.py
"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

import modal

from glutton_build import build_glutton

# The case's worker --workload-template.
DEFAULT_NAME = "boomer-glutton"
# The worker's --modal-app default, which builds the Image.
APP = "boomer-benchmark"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--name", default=DEFAULT_NAME, help="the name the Image is published under")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as context:
        binary = Path(context) / "glutton"
        build_glutton(binary)
        image = modal.Image.debian_slim().add_local_file(binary, "/usr/local/bin/glutton", copy=True)
        app = modal.App.lookup(APP, create_if_missing=True)
        with modal.enable_output():
            image.build(app)
        image.publish(args.name)
    print(f"published Modal Image {args.name}")


if __name__ == "__main__":
    main()
