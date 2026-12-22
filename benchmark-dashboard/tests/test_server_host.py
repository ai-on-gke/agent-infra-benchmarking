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

"""The dashboard's bind guard: it runs with the operator's ADC and has no
authentication, so a non-loopback --host needs an explicit --allow-remote."""

import sys
import unittest
from unittest import mock

from benchmark_dashboard import server


class IsLoopback(unittest.TestCase):
    def test_loopback_hosts(self):
        for host in ("127.0.0.1", "127.0.0.2", "::1", "localhost"):
            self.assertTrue(server.is_loopback(host), host)

    def test_remote_hosts(self):
        for host in ("0.0.0.0", "192.168.1.10", "example.com", ""):
            self.assertFalse(server.is_loopback(host), host)


class MainGuard(unittest.TestCase):
    def run_main(self, *argv):
        with (
            mock.patch.object(sys, "argv", ["benchmark-dashboard", *argv, "--no-browser", "--no-local", "--no-bq"]),
            mock.patch.object(server.uvicorn, "run") as run,
        ):
            server.main()
        return run

    def test_loopback_default_binds(self):
        run = self.run_main()
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["host"], "127.0.0.1")

    def test_remote_host_refused_without_allow_flag(self):
        with (
            mock.patch.object(sys, "argv", ["benchmark-dashboard", "--host", "0.0.0.0", "--no-browser",
                                            "--no-local", "--no-bq"]),
            mock.patch.object(server.uvicorn, "run") as run,
            self.assertRaises(SystemExit) as caught,
        ):
            server.main()
        self.assertEqual(caught.exception.code, 2)
        run.assert_not_called()

    def test_remote_host_allowed_with_flag(self):
        run = self.run_main("--host", "0.0.0.0", "--allow-remote")
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["host"], "0.0.0.0")


if __name__ == "__main__":
    unittest.main()
