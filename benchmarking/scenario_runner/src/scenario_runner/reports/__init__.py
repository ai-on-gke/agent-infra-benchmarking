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

"""Where a run's reports go, whatever its case's type: under
<report prefix>/<run id>/<record>/ in a bucket, and copied into
REPORTS_DIR/<run id>/<record>/ on a local run; beside them the logs of the
run's Jobs and cleanup.json, what the run left in its atespace."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import time

from google.cloud import storage

from .. import RUNNER_DIR, workloads
from ..infra.cluster import Cluster
from ..log import log
from ..phases import merged
from ..process import output

# Where a local run copies the uploads to, as <run-id>/<case>/ beneath it, as
# they are under the report prefix in the bucket.
REPORTS_DIR = RUNNER_DIR.parent.parent / "reports"
# The default report prefix, which a case's own bucket deletes reports under
# after its report_retention_days.
REPORT_PREFIX = "reports"
# How long after the run its actors get to be gone before the ones left are
# recorded in cleanup.json.
ACTOR_DELETE_WAIT_SECS = 60


class ReportError(RuntimeError):
    pass


def refuse_reused(bucket: str, report_prefix: str, run_id: str, name: str) -> None:
    """Refuses a run id the case was already recorded under, whose reports
    the bucket or the local copy hold: they would be mixed with this run's."""
    prefix = f"{report_prefix}/{run_id}/{name}/"
    local = REPORTS_DIR / run_id / name
    if local.is_dir() and any(local.iterdir()):
        raise ReportError(f"{local} already holds reports of {name} under run {run_id}; pick another run id")
    try:
        found = next(iter(storage.Client().list_blobs(bucket, prefix=prefix, max_results=1)), None)
    except Exception as exc:
        raise ReportError(f"cannot check gs://{bucket}/{prefix} for an earlier run: {exc}") from None
    if found is not None:
        raise ReportError(f"gs://{bucket}/{prefix} already holds reports; pick another run id")


def record_cleanup(cluster: Cluster, atespace: str, bucket: str, report_prefix: str, run_id: str, name: str) -> None:
    """Deletes the actors a run left in its atespace and writes what it found
    as cleanup.json beside the reports, in the bucket and locally. A run
    deletes its own actors as it ends; one it lost track of, or one stuck
    DELETING (a substrate fault no delete clears), would otherwise go unrecorded
    and, on a dev infra, hold a worker the next run cannot use."""
    record = {
        "atespace": atespace,
        "listed": False,
        "deleted": 0,
        # Actor name -> the error its delete was refused with.
        "delete_failed": {},
        "wait_secs": ACTOR_DELETE_WAIT_SECS,
        "left": [],
    }
    try:
        with workloads.kubectl_ate(cluster) as ate:

            def actors() -> list[dict]:
                listed = json.loads(output(ate("get", "actors", "-a", atespace, "-o", "json")))
                return [
                    {"name": a["metadata"]["name"], "state": (a.get("status") or {}).get("state", "ACTOR_STATE_UNKNOWN")}
                    for a in listed.get("actors") or []
                ]

            # Kept current, so a list that fails later leaves the last one seen.
            left = record["left"] = actors()
            record["listed"] = True
            if left:
                log(f"reports: deleting {len(left)} leftover actor(s) in {atespace}")

                def delete_one(actor_name: str) -> tuple[str, str]:
                    proc = subprocess.run(
                        ate("delete", "actor", actor_name, "-a", atespace), capture_output=True, text=True
                    )
                    return actor_name, (proc.stderr.strip() if proc.returncode else "")

                with ThreadPoolExecutor(max_workers=16) as pool:
                    for actor_name, err in pool.map(delete_one, [a["name"] for a in left]):
                        if err:
                            record["delete_failed"][actor_name] = err
            record["deleted"] = len(left) - len(record["delete_failed"])
            deadline = time.monotonic() + ACTOR_DELETE_WAIT_SECS
            while left and time.monotonic() < deadline:
                time.sleep(5)
                left = record["left"] = actors()
    except (subprocess.CalledProcessError, OSError, ValueError, KeyError) as exc:
        log(f"reports: could not list the actors left in {atespace}: {exc}", "WARNING")
    for actor, error in record["delete_failed"].items():
        log(f"reports: could not delete actor {actor} in {atespace}: {error}", "WARNING")
    if record["left"]:
        names = ", ".join(f"{a['name']} ({a['state']})" for a in record["left"])
        log(f"reports: {len(record['left'])} actor(s) still in {atespace} {ACTOR_DELETE_WAIT_SECS}s after"
            f" deleting them: {names}", "WARNING")  # fmt: skip
    elif record["listed"]:
        log(f"reports: no actors left in {atespace} ({record['deleted']} deleted)")
    body = json.dumps(record, indent=2) + "\n"
    try:
        storage.Client().bucket(bucket).blob(f"{report_prefix}/{run_id}/{name}/cleanup.json").upload_from_string(body)
    except Exception as exc:
        log(f"reports: could not upload cleanup.json: {exc}", "WARNING")
    if not ON_CLOUD_RUN:
        local = REPORTS_DIR / run_id / name
        local.mkdir(parents=True, exist_ok=True)
        (local / "cleanup.json").write_text(body)


def upload_logs(
    cluster: Cluster, namespace: str, jobs: tuple[str, ...], bucket: str, report_prefix: str, run_id: str, name: str
) -> None:
    """Puts each Job's log, as <job>.log, beside the reports in bucket. Taken
    from the pods rather than uploaded by them so a crash is in it too.
    Best-effort: a log not uploaded is still on its pod until the Job's TTL."""
    for job in jobs:
        upload_pod_logs(cluster, namespace, f"job-name={job}", job, bucket, report_prefix, run_id, name)


def upload_pod_logs(
    cluster: Cluster,
    namespace: str,
    selector: str,
    log_name: str,
    bucket: str,
    report_prefix: str,
    run_id: str,
    name: str,
    since: str | None = None,
) -> None:
    """Puts the log of the pods selector matches, as <log_name>.log, beside the
    reports in bucket, from since on if given, an RFC 3339 time. Best-effort."""
    prefix = f"{report_prefix}/{run_id}/{name}"
    # Every pod's, each line prefixed with its pod, as there can be several.
    cmd = cluster.kubectl("logs", f"--selector={selector}", "--prefix", "--tail=-1", "--max-log-requests=50",
                          *([f"--since-time={since}"] if since else []), namespace=namespace)  # fmt: skip
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode == 0 and not proc.stdout:
        proc.returncode, proc.stderr = 1, "no pods" if not since else "nothing logged"
    if proc.returncode != 0:
        log(f"reports: no log of {log_name} to upload: {proc.stderr.strip()}", "WARNING")
        return
    uri = f"gs://{bucket}/{prefix}/{log_name}.log"
    try:
        storage.Client().bucket(bucket).blob(f"{prefix}/{log_name}.log").upload_from_string(
            proc.stdout, content_type="text/plain"
        )
    except Exception as exc:
        log(f"reports: could not upload {uri}: {exc}", "WARNING")
    else:
        log(f"reports: uploaded {uri}")


def download_reports(bucket: str, report_prefix: str, run_id: str, name: str) -> bool:
    """Copies what the run uploaded into REPORTS_DIR/<run_id>/<name>/, while
    the bucket, if it is the case's own, is still there, and returns whether
    there was anything to copy and all of it was."""
    prefix = f"{report_prefix}/{run_id}/{name}/"
    dest = (REPORTS_DIR / run_id / name).resolve()
    log(f"reports: downloading the reports in gs://{bucket}/{prefix} to {dest}")
    complete = True
    try:
        blobs = list(storage.Client().list_blobs(bucket, prefix=prefix))
        for blob in blobs:
            # A blob name is bucket content, not a path to trust: one with
            # ".." segments (or an absolute remainder) must not write
            # outside this run's folder.
            path = (dest / blob.name.removeprefix(prefix)).resolve()
            try:
                path.relative_to(dest)
            except ValueError:
                log(f"reports: refusing to download {blob.name}, which escapes {dest}", "WARNING")
                complete = False
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            blob.download_to_filename(path)
            log(f"reports: downloaded {path}")
    except Exception as exc:
        log(f"reports: could not download gs://{bucket}/{prefix}: {exc}", "WARNING")
        return False
    if blobs:
        log(f"reports: downloaded {len(blobs)} report files to {dest}")
    else:
        log(f"reports: no reports in gs://{bucket}/{prefix} to download", "WARNING")
    return complete and bool(blobs)


def record_phases(phases: dict, run_id: str, record: str, bucket: str, report_prefix: str) -> None:
    """Merges phases timed after a run's run.json was written (its cleanup,
    the reports' download, its cluster's destroy) into that run.json, in the
    local copy and in bucket while it is still there. Best effort: a copy
    that cannot be read or written is logged and left, never failing a run
    that already happened."""
    if not phases or not run_id or not record:
        return
    local = REPORTS_DIR / run_id / record / "run.json"
    try:
        if local.is_file():
            info = json.loads(local.read_text())
            info["phases"] = merged(info.get("phases"), phases)
            local.write_text(json.dumps(info, indent=2) + "\n")
            log(f"reports: recorded late phases in {local}: {info['phases']}")
    except Exception as exc:
        log(f"reports: no late phases recorded in {local}: {exc}", "WARNING")
    try:
        blob = storage.Client().bucket(bucket).blob(f"{report_prefix}/{run_id}/{record}/run.json")
        if blob.exists():
            info = json.loads(blob.download_as_text())
            info["phases"] = merged(info.get("phases"), phases)
            blob.upload_from_string(json.dumps(info, indent=2) + "\n", content_type="application/json")
            log(f"reports: recorded late phases in gs://{bucket}/{report_prefix}/{run_id}/{record}/run.json")
    except Exception as exc:
        log(f"reports: no late phases recorded in gs://{bucket}/{report_prefix}/{run_id}/{record}/run.json: {exc}",
            "WARNING")  # fmt: skip
