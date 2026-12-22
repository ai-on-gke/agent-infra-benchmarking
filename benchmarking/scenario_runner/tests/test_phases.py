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

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scenario_runner import phases, reports


class Recorder(unittest.TestCase):
    def fake(self):
        now = [1000.0]
        wall = [1_700_000_000.0]
        recorder = phases.Recorder(monotonic=lambda: now[0], wall=lambda: wall[0])
        return recorder, now, wall

    def test_phase_times_and_accumulates(self):
        recorder, now, _ = self.fake()
        with recorder.phase("cluster_apply"):
            now[0] += 12.5
        with recorder.phase("cluster_apply"):
            now[0] += 2.5
        with recorder.phase("install"):
            now[0] += 5
        snap = recorder.snapshot()
        self.assertEqual(snap["cluster_apply_secs"], 15.0)
        self.assertEqual(snap["install_secs"], 5.0)
        self.assertEqual(snap["total_secs"], 20.0)
        self.assertIn("T", snap["started_at"])

    def test_phase_records_on_error(self):
        recorder, now, _ = self.fake()
        with self.assertRaises(RuntimeError):
            with recorder.phase("deploy"):
                now[0] += 3
                raise RuntimeError("boom")
        self.assertEqual(recorder.snapshot()["deploy_secs"], 3.0)

    def test_snapshot_and_clear_keeps_records(self):
        recorder, now, _ = self.fake()
        recorder.note_record("glutton-warmup-1")
        recorder.record("cluster_apply", 10)
        snap = recorder.snapshot_and_clear()
        self.assertEqual(snap["cluster_apply_secs"], 10)
        self.assertEqual(recorder.snapshot(), {})
        self.assertEqual(recorder.records, ["glutton-warmup-1"])
        recorder.record("cluster_destroy", 4)
        self.assertEqual(recorder.snapshot()["cluster_destroy_secs"], 4)

    def test_duplicate_records_kept_once_in_order(self):
        recorder, _, _ = self.fake()
        recorder.note_record("a")
        recorder.note_record("a")
        recorder.note_record("b")
        self.assertEqual(recorder.records, ["a", "b"])

    def test_merged_recomputes_total(self):
        out = phases.merged({"cluster_apply_secs": 10, "total_secs": 99, "started_at": "x"},
                            {"cluster_destroy_secs": 5})
        self.assertEqual(out["cluster_destroy_secs"], 5)
        self.assertEqual(out["total_secs"], 15)
        self.assertEqual(out["started_at"], "x")


class RecordPhases(unittest.TestCase):
    def test_merges_into_local_run_json(self):
        tmp = Path(tempfile.mkdtemp())
        record_dir = tmp / "run-1" / "glutton"
        record_dir.mkdir(parents=True)
        (record_dir / "run.json").write_text(json.dumps({"phases": {"cluster_apply_secs": 10}}))
        boom = RuntimeError("no bucket")
        with (
            mock.patch.object(reports, "REPORTS_DIR", tmp),
            mock.patch.object(reports.storage, "Client", side_effect=boom),
        ):
            reports.record_phases({"cluster_destroy_secs": 7, "total_secs": 7}, "run-1", "glutton", "b", "reports")
        info = json.loads((record_dir / "run.json").read_text())
        self.assertEqual(info["phases"]["cluster_apply_secs"], 10)
        self.assertEqual(info["phases"]["cluster_destroy_secs"], 7)
        self.assertEqual(info["phases"]["total_secs"], 17)

    def test_no_phases_noop(self):
        reports.record_phases({}, "run-1", "glutton", "b", "reports")  # does not raise


class DownloadReports(unittest.TestCase):
    def fake_blob(self, name):
        blob = mock.Mock(name=name)
        blob.name = name
        blob.downloaded = []
        blob.download_to_filename = lambda path: (blob.downloaded.append(path), Path(path).write_text("x"))
        return blob

    def test_blob_escaping_the_run_folder_is_refused(self):
        tmp = Path(tempfile.mkdtemp())
        prefix = "reports/run-1/glutton/"
        good = self.fake_blob(prefix + "locust_stats.csv")
        evil = self.fake_blob(prefix + "../../evil.txt")
        client = mock.Mock()
        client.list_blobs.return_value = [good, evil]
        with (
            mock.patch.object(reports, "REPORTS_DIR", tmp),
            mock.patch.object(reports.storage, "Client", return_value=client),
        ):
            complete = reports.download_reports("b", "reports", "run-1", "glutton")
        self.assertFalse(complete)
        self.assertEqual(len(good.downloaded), 1)
        self.assertEqual(evil.downloaded, [])
        self.assertTrue((tmp / "run-1" / "glutton" / "locust_stats.csv").is_file())
        self.assertFalse((tmp / "evil.txt").exists())


if __name__ == "__main__":
    unittest.main()
