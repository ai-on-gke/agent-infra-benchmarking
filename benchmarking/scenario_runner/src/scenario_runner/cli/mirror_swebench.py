#!/usr/bin/env python3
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

"""Pre-mirrors SWE-bench Verified container images from Docker Hub into Google
Artifact Registry using crane, avoiding unauthenticated Docker Hub pull rate
limits during large benchmark runs."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

DEFAULT_DATASET = Path("benchmarking/workloads/images/swebench-loader/swebench-verified.jsonl")


def find_crane() -> str:
    """Finds crane on PATH or in standard Go bin directories."""
    candidates = [
        Path.home() / "go" / "bin" / "crane",
        Path.home() / ".local" / "bin" / "crane",
    ]
    w = shutil.which("crane")
    if w:
        candidates.insert(0, Path(w))
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    raise RuntimeError(
        "crane not found. Please install it with:\n"
        "  go install github.com/google/go-containerregistry/cmd/crane@latest\n"
        "and ensure $(go env GOPATH)/bin is on your PATH."
    )


def authenticate_ar(crane: str, dest_repo: str) -> None:
    """Logs crane into Google Artifact Registry using gcloud access token."""
    host = dest_repo.split("/", 1)[0]
    token_proc = subprocess.run(["gcloud", "auth", "print-access-token"], capture_output=True, text=True)
    if token_proc.returncode != 0 or not token_proc.stdout.strip():
        raise RuntimeError("Failed to get gcloud access token. Please run 'gcloud auth login'.")
    token = token_proc.stdout.strip()
    # On stdin, not in argv, where any local process could read it.
    proc = subprocess.run(
        [crane, "auth", "login", host, "-u", "oauth2accesstoken", "--password-stdin"],
        input=token,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"crane failed to log in to Artifact Registry ({host}): {proc.stderr}")
    print(f"Authenticated crane to Google Artifact Registry: {host}")


def authenticate_dockerhub(crane: str, user: str | None = None, token: str | None = None) -> None:
    """Logs crane into Docker Hub."""
    user = user or os.environ.get("DOCKER_USERNAME") or os.environ.get("DOCKERHUB_USERNAME")
    token = token or os.environ.get("DOCKER_PASSWORD") or os.environ.get("DOCKER_TOKEN") or os.environ.get("DOCKERHUB_TOKEN")

    if not user and sys.stdin.isatty():
        try:
            user = input("Enter your Docker Hub username (press Enter to skip): ").strip()
        except (EOFError, OSError):
            user = None

    if not user:
        print("Using credentials already in ~/.docker/config.json (or unauthenticated if not logged in)...")
        return

    if not token and sys.stdin.isatty():
        try:
            token = getpass.getpass("Enter your Docker Hub password or Personal Access Token: ").strip()
        except (EOFError, OSError):
            token = None

    if not token:
        print("No password provided; using existing ~/.docker/config.json credentials.")
        return

    proc = subprocess.run(
        [crane, "auth", "login", "index.docker.io", "-u", user, "--password-stdin"],
        input=token,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        print(f"Warning: Docker Hub authentication failed: {proc.stderr.strip()}")
    else:
        print(f"Successfully authenticated crane to Docker Hub as '{user}'.")


def check_existing_digest(crane: str, dst_ref: str) -> str | None:
    """Checks if dst_ref already exists in Artifact Registry without hitting Docker Hub."""
    proc = subprocess.run([crane, "digest", dst_ref], capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip().startswith("sha256:"):
        return proc.stdout.strip()
    return None


def copy_image(crane: str, src_ref: str, dst_ref: str, inst_id: str) -> tuple[bool, str, str | None]:
    """Copies one image from src_ref to dst_ref using crane.

    Returns:
        (success, message, new_digest_if_successful)
    """
    # 1. First check if it already exists in the destination to save Docker Hub pull quota
    existing = check_existing_digest(crane, dst_ref)
    if existing:
        return True, "already exists in destination (skipped pull)", existing

    print(f"-> Starting copy for {inst_id} ({src_ref} -> {dst_ref})...", flush=True)
    t0 = time.time()
    timeout_value = 1200
    try:
        proc = subprocess.run(
            [crane, "copy", src_ref, dst_ref, "--platform=linux/amd64"],
            capture_output=True,
            text=True,
            timeout=timeout_value,
        )
    except subprocess.TimeoutExpired:
        return False, f"copy timed out after {timeout_value}s", None

    dur = time.time() - t0
    if proc.returncode == 0:
        digest = check_existing_digest(crane, dst_ref)
        return True, f"copied in {dur:.1f}s", digest

    err = proc.stderr.strip()
    if "TOOMANYREQUESTS" in err:
        return False, "Docker Hub rate limit reached (TOOMANYREQUESTS)", None
    return False, f"copy failed: {err}", None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--dest-repo",
        default="us-east4-docker.pkg.dev/akvelon-gke-aieco/swebench",
        help="Target Artifact Registry repository path (e.g., us-east4-docker.pkg.dev/PROJECT/REPO)",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET,
        help="Path to swebench-verified.jsonl manifest",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum number of images to copy in this batch (0 = all; e.g. 180 to stay safely under 200/6h free limit)",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="Number of concurrent copy workers (default: 4)",
    )
    parser.add_argument(
        "--docker-user",
        help="Docker Hub username",
    )
    parser.add_argument(
        "--docker-token",
        help="Docker Hub token or password",
    )
    parser.add_argument(
        "--status-only",
        action="store_true",
        help="Check and print how many images are currently mirrored vs remaining, without copying",
    )
    args = parser.parse_args()

    crane = find_crane()
    dest_repo = args.dest_repo.rstrip("/")
    dataset_path = args.dataset

    if not dataset_path.is_file():
        sys.exit(f"Dataset manifest not found: {dataset_path}")

    with dataset_path.open() as f:
        records = [json.loads(line) for line in f if line.strip()]

    print(f"Loaded {len(records)} task instances from {dataset_path}")
    print(f"Destination repository: {dest_repo}")

    # Authenticate to Artifact Registry
    authenticate_ar(crane, dest_repo)

    if args.status_only:
        print("\nChecking mirroring status across all tasks...")
        mirrored = 0
        new_digests = {}
        with ThreadPoolExecutor(max_workers=15) as ex:
            futures = {}
            for r in records:
                inst_id = r["instance_id"]
                inst_1776 = inst_id.replace("__", "_1776_")
                dst_ref = f"{dest_repo}/sweb.eval.x86_64.{inst_1776}:latest"
                futures[ex.submit(check_existing_digest, crane, dst_ref)] = (r, inst_id, inst_1776)
            for fut in as_completed(futures):
                r, inst_id, inst_1776 = futures[fut]
                digest = fut.result()
                if digest:
                    mirrored += 1
                    new_digests[inst_id] = f"{dest_repo}/sweb.eval.x86_64.{inst_1776}@{digest}"
        print(f"\nStatus: {mirrored} of {len(records)} images already mirrored in {dest_repo} ({len(records) - mirrored} remaining)")

        if new_digests:
            for r in records:
                if r["instance_id"] in new_digests:
                    r["image"] = new_digests[r["instance_id"]]
            with dataset_path.open("w") as f:
                for r in records:
                    f.write(json.dumps(r) + "\n")
            mirrored_records = [r for r in records if r["image"].startswith(dest_repo)]
            mirrored_path = dataset_path.parent / "swebench-mirrored.jsonl"
            with mirrored_path.open("w") as f:
                for r in mirrored_records:
                    f.write(json.dumps(r) + "\n")
            print(f"Updated {dataset_path} and wrote {mirrored_path} with {len(mirrored_records)} mirrored tasks.")
        return

    # Authenticate to Docker Hub
    authenticate_dockerhub(crane, args.docker_user, args.docker_token)

    tasks_to_copy = []
    for r in records:
        inst_id = r["instance_id"]
        inst_1776 = inst_id.replace("__", "_1776_")
        src_ref = f"swebench/sweb.eval.x86_64.{inst_1776}:latest"
        dst_ref = f"{dest_repo}/sweb.eval.x86_64.{inst_1776}:latest"
        tasks_to_copy.append((r, src_ref, dst_ref))

    print(f"\nStarting copy of images (concurrency: {args.concurrency})...\n")

    mirrored_count = 0
    skipped_count = 0
    failed_count = 0
    rate_limited = False
    new_digests: dict[str, str] = {}

    limit = args.limit if args.limit > 0 else len(tasks_to_copy)
    copied_this_batch = 0

    with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
        future_map = {}
        for r, src_ref, dst_ref in tasks_to_copy:
            inst_id = r["instance_id"]
            future = executor.submit(copy_image, crane, src_ref, dst_ref, inst_id)
            future_map[future] = (r, src_ref, dst_ref)

        idx = 0
        for future in as_completed(future_map):
            idx += 1
            r, src_ref, dst_ref = future_map[future]
            inst_id = r["instance_id"]
            inst_1776 = inst_id.replace("__", "_1776_")
            ok, msg, digest = future.result()

            if ok:
                if "already exists" in msg:
                    skipped_count += 1
                    print(f"[{idx}/{len(tasks_to_copy)}] {inst_id}: SKIP (already in Artifact Registry)")
                else:
                    mirrored_count += 1
                    copied_this_batch += 1
                    print(f"[{idx}/{len(tasks_to_copy)}] {inst_id}: COPIED ({msg})")
                if digest:
                    # Record new image reference
                    new_digests[inst_id] = f"{dest_repo}/sweb.eval.x86_64.{inst_1776}@{digest}"
            else:
                failed_count += 1
                print(f"[{idx}/{len(tasks_to_copy)}] {inst_id}: FAIL ({msg})", file=sys.stderr)
                if "rate limit" in msg.lower():
                    rate_limited = True
                    print("\n[!] Docker Hub pull rate limit encountered.", file=sys.stderr)
                    # Cancel remaining futures if possible
                    for f_pending in future_map:
                        f_pending.cancel()
                    break

            if args.limit > 0 and copied_this_batch >= args.limit:
                print(f"\nReached batch limit of {args.limit} copied images. Stopping.")
                break

    # Update dataset manifest for successfully mirrored images
    if new_digests or any(r["image"].startswith(dest_repo) for r in records):
        updated = 0
        for r in records:
            if r["instance_id"] in new_digests:
                r["image"] = new_digests[r["instance_id"]]
                updated += 1
        with dataset_path.open("w") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
        mirrored_records = [r for r in records if r["image"].startswith(dest_repo)]
        mirrored_path = dataset_path.parent / "swebench-mirrored.jsonl"
        with mirrored_path.open("w") as f:
            for r in mirrored_records:
                f.write(json.dumps(r) + "\n")
        print(f"\nUpdated {dataset_path} ({updated} updated) and wrote {mirrored_path} ({len(mirrored_records)} mirrored tasks).")

    print("\n" + "=" * 50)
    print("MIRROR SUMMARY:")
    print(f"  Total tasks in manifest: {len(records)}")
    print(f"  Already in Artifact Registry: {skipped_count}")
    print(f"  Newly copied this run:      {mirrored_count}")
    print(f"  Failed:                     {failed_count}")
    print("=" * 50)

    if rate_limited:
        print(
            "\nNote: Free Docker Hub accounts permit up to 200 pulls per 6-hour rolling window.\n"
            "Because this script is resumable and skips already-mirrored images without hitting Docker Hub,\n"
            "you can run this script again in the next window to continue with the remaining images.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
