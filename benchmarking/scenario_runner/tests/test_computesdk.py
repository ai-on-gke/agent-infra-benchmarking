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

import csv
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from string import Template
from unittest import mock

import yaml

from scenario_runner.benchmarks import ate_env, computesdk

RUN_COMPUTESDK_PATH = (
    Path(__file__).resolve().parents[2] / "computesdk-bench" / "image" / "run_computesdk.py"
)


def load_run_computesdk():
    spec = importlib.util.spec_from_file_location("run_computesdk", RUN_COMPUTESDK_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class CheckCase(unittest.TestCase):
    def valid_case(self, **overrides) -> dict:
        return {
            "type": "computesdk",
            "computesdk": {
                "benchmark": "burst-tti",
                "provider": "substrate",
                "iterations": 5,
                "concurrency": 3,
                "install": {"substrate": {"sandbox-class": "gvisor"}},
                **overrides,
            },
        }

    def test_valid_case_with_defaults(self):
        case = computesdk.check_case("test-case", self.valid_case())
        options = case["computesdk"]
        self.assertEqual(options["benchmark"], "burst-tti")
        self.assertEqual(options["provider"], "substrate")
        self.assertEqual(options["iterations"], 5)
        self.assertEqual(options["concurrency"], 3)
        self.assertEqual(options["actor-memory"], "2Gi")
        self.assertEqual(options["actor-cpu"], "2")

    def test_burst_tti_underscore_normalized(self):
        case = computesdk.check_case("test-case", self.valid_case(benchmark="burst_tti"))
        self.assertEqual(case["computesdk"]["benchmark"], "burst-tti")

    def test_dax_default_memory_is_16gi(self):
        case = computesdk.check_case("test-dax", self.valid_case(benchmark="dax", iterations=1, concurrency=1))
        self.assertEqual(case["computesdk"]["actor-memory"], "16Gi")

    def test_scale_defaults(self):
        raw = {
            "type": "computesdk",
            "computesdk": {
                "benchmark": "scale",
                "provider": "substrate",
                "install": {"substrate": {"sandbox-class": "gvisor"}},
            },
        }
        case = computesdk.check_case("scale-default", raw)
        options = case["computesdk"]
        self.assertEqual(options["benchmark"], "scale")
        self.assertEqual(options["concurrency"], 10)
        self.assertEqual(options["iterations"], 10)
        self.assertEqual(options["pause-ms"], 0)
        self.assertEqual(options["actor-memory"], "256Mi")
        self.assertEqual(options["actor-cpu"], "100m")

    def test_scale_custom_concurrency_and_pause(self):
        raw = {
            "type": "computesdk",
            "computesdk": {
                "benchmark": "scale",
                "provider": "substrate",
                "concurrency": 100,
                "pause-ms": 10000,
                "install": {"substrate": {"sandbox-class": "gvisor"}},
            },
        }
        case = computesdk.check_case("scale-100", raw)
        options = case["computesdk"]
        self.assertEqual(options["concurrency"], 100)
        self.assertEqual(options["iterations"], 100)
        self.assertEqual(options["pause-ms"], 10000)

    def test_scale_rejects_mismatched_iterations(self):
        raw = {
            "type": "computesdk",
            "computesdk": {
                "benchmark": "scale",
                "provider": "substrate",
                "iterations": 20,
                "concurrency": 10,
                "install": {"substrate": {"sandbox-class": "gvisor"}},
            },
        }
        with self.assertRaisesRegex(ValueError, "must equal `concurrency`"):
            computesdk.check_case("scale-bad", raw)

    def test_scale_rejects_non_substrate_provider(self):
        for provider in ("e2b", "daytona", "modal"):
            raw = {
                "type": "computesdk",
                "computesdk": {
                    "benchmark": "scale",
                    "provider": provider,
                    "concurrency": 100,
                },
            }
            with self.assertRaisesRegex(ValueError, "for `scale` must be substrate"):
                computesdk.check_case(f"scale-{provider}-100", raw)

    def test_scale_rejects_negative_pause(self):
        raw = {
            "type": "computesdk",
            "computesdk": {
                "benchmark": "scale",
                "provider": "substrate",
                "concurrency": 10,
                "pause-ms": -1,
                "install": {"substrate": {"sandbox-class": "gvisor"}},
            },
        }
        with self.assertRaisesRegex(ValueError, "pause-ms.*whole number >= 0"):
            computesdk.check_case("scale-bad-pause", raw)

    def test_pause_ms_rejected_for_non_scale(self):
        with self.assertRaisesRegex(ValueError, "pause-ms.*only valid for the `scale`"):
            computesdk.check_case("test-case", self.valid_case(**{"pause-ms": 1000}))

    def test_unknown_benchmark_rejected(self):
        with self.assertRaisesRegex(ValueError, "must be one of burst-tti"):
            computesdk.check_case("test-case", self.valid_case(benchmark="unknown"))

    def test_unknown_provider_rejected(self):
        with self.assertRaisesRegex(ValueError, "must be one of substrate"):
            computesdk.check_case("test-case", self.valid_case(provider="unknown"))

    def test_substrate_requires_substrate_install(self):
        with self.assertRaisesRegex(ValueError, "substrate provider needs"):
            computesdk.check_case("test-case", {"type": "computesdk", "computesdk": {"benchmark": "burst-tti", "provider": "substrate"}})

    def test_invalid_iterations_rejected(self):
        with self.assertRaisesRegex(ValueError, "iterations.*whole number"):
            computesdk.check_case("test-case", self.valid_case(iterations=0))

    def test_invalid_concurrency_rejected(self):
        with self.assertRaisesRegex(ValueError, "concurrency.*whole number"):
            computesdk.check_case("test-case", self.valid_case(concurrency=-1))

    def test_report_folder(self):
        case = self.valid_case()
        folder = computesdk.report_folder("test-case", "test-case", case)
        self.assertEqual(folder, "test-case/substrate-burst-tti")

    def test_report_folder_scale(self):
        case = self.valid_case(benchmark="scale", iterations=100, concurrency=100)
        folder = computesdk.report_folder("scale-100", "scale-100", case)
        self.assertEqual(folder, "scale-100/substrate-scale")

    def test_manifest_template_renders_with_lifecycle_pause(self):
        values = {
            "RUNNER_IMAGE": "example/runner:latest",
            "BENCHMARK_RUNNER_KSA": "runner-ksa",
            "BENCHMARK_NAME": "scale",
            "BENCHMARK_PROVIDER": "substrate",
            "BENCHMARK_ITERATIONS": "100",
            "BENCHMARK_CONCURRENCY": "100",
            "LIFECYCLE_PAUSE_MS": "10000",
            "SUBSTRATE_ATESPACE": "ate-env",
            "SUBSTRATE_TEMPLATE": "computesdk-template",
            "SUBSTRATE_ENV_API_ADDR": "ate-env-api.ate-env.svc.cluster.local:7777",
            "BENCHMARK_RUN_ID": "20261214t000000z-abc123",
            "BENCHMARK_RECORD_NAME": "scale-100",
            "BENCHMARK_CASE": "scale-100",
            "BENCHMARK_REPEAT": "1",
            "BENCHMARK_RUN_INFO": "e30=",
            "BENCHMARK_REPORT_BUCKET": "my-bucket",
            "BENCHMARK_REPORT_PREFIX": "reports",
            "BENCHMARK_REPORT_FOLDER": "scale-100/substrate-scale",
        }
        rendered = Template(computesdk.MANIFEST.read_text()).substitute(values)
        rendered = computesdk.with_scale_resources(rendered)
        docs = list(yaml.safe_load_all(rendered))
        job = next(d for d in docs if d["kind"] == "Job")
        container = job["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e.get("value") for e in container["env"]}
        self.assertEqual(env["BENCHMARK_NAME"], "scale")
        self.assertEqual(env["BENCHMARK_CONCURRENCY"], "100")
        self.assertEqual(env["LIFECYCLE_PAUSE_MS"], "10000")
        self.assertEqual(container["resources"]["limits"], {"cpu": "8", "memory": "16Gi"})


class RunComputesdk(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_run_computesdk()

    def test_scale_plan_uses_coordinator_and_strips_platform_vars(self):
        base_env = {
            "BENCHMARK_RUN_ID": "run-123",
            "BENCHMARKS_PLATFORM_API_KEY": "secret-key",
            "COMPUTESDK_API_KEY": "secret-sdk-key",
            "LIFECYCLE_PAUSE_MS": "5000",
            "SUBSTRATE_TEMPLATE": "computesdk-template",
        }
        cmd, env, svg_cmd, result_src, svg_src, extra_info = self.mod.build_benchmark_plan(
            "scale", "substrate", "100", "100", base_env, app_dir=Path("/app")
        )
        self.assertEqual(cmd, ["pnpm", "exec", "tsx", "benchmarks/scale/coordinator.ts"])
        self.assertIsNone(svg_cmd)
        self.assertIsNone(svg_src)
        self.assertEqual(result_src, Path("/app/results/scale/latest.json"))
        self.assertEqual(env["RUN_ID"], "run-123")
        self.assertEqual(env["PROVIDER"], "substrate")
        self.assertEqual(env["CONCURRENCY_TARGET"], "100")
        self.assertEqual(env["LIFECYCLE_PAUSE_MS"], "5000")
        self.assertEqual(env["NODE_OPTIONS"], "--no-warnings --max-old-space-size=12288")
        self.assertEqual(env["SUBSTRATE_SKIP_EGRESS_POLICY"], "1")
        self.assertEqual(env["SUBSTRATE_READY_TIMEOUT_MS"], "110000")
        self.assertEqual(env["SUBSTRATE_TEMPLATE"], "computesdk-template")
        for forbidden in ("BENCHMARK_RUN_ID", "BENCHMARKS_PLATFORM_API_KEY", "COMPUTESDK_API_KEY"):
            self.assertNotIn(forbidden, env)
        self.assertEqual(extra_info["pause_ms"], "5000")

    def test_generate_stats_csv_for_scale(self):
        sample = {
            "provider": "substrate",
            "run_id": "run-123",
            "sandboxes_attempted": 100,
            "sandboxes_succeeded": 98,
            "partials": 1,
            "readiness_failures": 0,
            "failures": 1,
            "p50_latency_ms": 420,
            "p99_latency_ms": 1150,
            "latency_distribution": {"p50_ms": 420, "p95_ms": 900, "p99_ms": 1150},
            "first_command_distribution": {"p50_ms": 35},
            "tti_distribution": {"p50_ms": 455, "p95_ms": 940, "p99_ms": 1200},
            "concurrency_summary": {"peak_concurrent": 99, "total_run_ms": 15200},
        }
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "results.json"
            out = Path(tmp) / "computesdk_stats.csv"
            src.write_text(json.dumps(sample))
            self.mod.generate_stats_csv("scale", src, out)
            with out.open() as f:
                rows = list(csv.DictReader(f))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["provider"], "substrate")
        self.assertEqual(row["sandboxes_attempted"], "100")
        self.assertEqual(row["sandboxes_succeeded"], "98")
        self.assertEqual(row["partials"], "1")
        self.assertEqual(row["failures"], "1")
        self.assertEqual(row["success_rate"], "0.98")
        self.assertEqual(row["peak_concurrent"], "99")
        self.assertEqual(row["total_run_ms"], "15200")
        self.assertEqual(row["alloc_p50_ms"], "420")
        self.assertEqual(row["alloc_p95_ms"], "900")
        self.assertEqual(row["alloc_p99_ms"], "1150")
        self.assertEqual(row["first_command_p50_ms"], "35")
        self.assertEqual(row["tti_p50_ms"], "455")
        self.assertEqual(row["tti_p95_ms"], "940")
        self.assertEqual(row["tti_p99_ms"], "1200")

    def test_shipped_scale_variants_load(self):
        from scenario_runner.scenarios.file import SCENARIOS_FILE, load_scenarios

        scenarios = load_scenarios(SCENARIOS_FILE)
        for concurrency, expected_warmups, expected_nodes, expected_machine in (
            (10, 1, 10, "c3-standard-22"),
            (100, 1, 10, "c3-standard-22"),
            (1000, 0, 10, "c3-standard-22"),
            (10000, 0, 13, "c3-standard-88"),
            (100000, 0, 120, "c3-standard-88"),
        ):
            name = f"scale-{concurrency}"
            self.assertIn(name, scenarios.cases)
            checked = computesdk.check_case(name, scenarios.cases[name])
            self.assertEqual(checked["repeats"]["warmups"], expected_warmups)
            opts = checked["computesdk"]
            self.assertEqual(opts["benchmark"], "scale")
            self.assertEqual(opts["provider"], "substrate")
            self.assertEqual(opts["concurrency"], concurrency)
            self.assertEqual(opts["iterations"], concurrency)
            self.assertEqual(opts["pause-ms"], 0)
            self.assertEqual(opts["actor-cpu"], "100m")
            self.assertEqual(opts["actor-memory"], "256Mi")
            cluster_cfg = computesdk.cluster_config(name, checked)
            self.assertEqual(cluster_cfg.sandboxed_nodes, expected_nodes)
            self.assertEqual(cluster_cfg.sandboxed_machine_type, expected_machine)


class RenderApiAndAccessPolicy(unittest.TestCase):
    def test_render_api_for_sandboxenv_rl_keeps_serviceaccount_and_passes_insecure_no_auth(self):
        emitted = yaml.safe_dump_all([
            {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "ate-env"}},
            {"apiVersion": "ate.dev/v1", "kind": "WorkerPool", "metadata": {"name": "pool"}},
            {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": "ate-env-api"}},
            {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "ate-env-api"}},
            {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "ate-env-api"}},
        ])
        captured: list[list[str]] = []

        def fake_cli(*args: str) -> list[str]:
            cmd = ["ate-env", *args]
            captured.append(cmd)
            return cmd

        with mock.patch.object(ate_env, "active_env_dir", return_value=ate_env.SANDBOXENV_RL_DIR), \
             mock.patch.object(computesdk, "output", return_value=emitted):
            rendered = computesdk.render_api(fake_cli, "example/api@sha256:abc")

        self.assertIn("--insecure-no-auth", captured[0])
        kinds = [doc["kind"] for doc in yaml.safe_load_all(rendered)]
        self.assertEqual(kinds, ["ServiceAccount", "Deployment", "Service"])

    def test_grant_api_updates_existing_policy_with_missing_principals(self):
        import subprocess

        existing = yaml.safe_dump({
            "metadata": {"name": "default"},
            "bindings": [{"role": "editor", "members": ["user:system:serviceaccount:ate-env:default"]}],
        })
        calls: list[tuple[list[str], str | None]] = []

        def fake_run(cmd, input=None, **kwargs):
            calls.append((cmd, input))
            if cmd[1] == "create":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="already exists")
            if cmd[1] == "get":
                return subprocess.CompletedProcess(cmd, 0, stdout=existing, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch.object(ate_env, "active_env_dir", return_value=ate_env.SANDBOXENV_RL_DIR), \
             mock.patch.object(ate_env.workloads, "ensure_atespace"), \
             mock.patch.object(ate_env.subprocess, "run", side_effect=fake_run):
            ate_env.grant_api(lambda *a: ["kubectl-ate", *a], "ate-env", also=("user:system:serviceaccount:benchmarking:runner",))

        self.assertEqual([c[0][1] for c in calls], ["create", "get", "update"])
        updated = yaml.safe_load(calls[2][1])
        members = updated["bindings"][0]["members"]
        self.assertIn("user:system:serviceaccount:ate-env:default", members)
        self.assertIn("user:system:serviceaccount:ate-env:ate-env-api", members)
        self.assertIn("user:system:serviceaccount:benchmarking:runner", members)
