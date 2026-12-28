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

    def test_tier1_stealth_defaults(self):
        expected = {
            "burst-survival": (3, 1, "2", "2Gi"),
            "rootfs": (2, 1, "2", "2Gi"),
            "fs-io": (3, 1, "2", "2Gi"),
            "os-capabilities": (3, 1, "2", "2Gi"),
            "cpu-burst": (5, 1, "1", "2Gi"),
            "burst-tti-1k": (1, 1, "100m", "256Mi"),
        }
        for bench, (iters, conc, cpu, mem) in expected.items():
            raw = {
                "type": "computesdk",
                "computesdk": {
                    "benchmark": bench,
                    "provider": "substrate",
                    "install": {"substrate": {"sandbox-class": "gvisor"}},
                },
            }
            case = computesdk.check_case(f"test-{bench}", raw)
            opts = case["computesdk"]
            self.assertEqual(opts["benchmark"], bench)
            self.assertEqual(opts["iterations"], iters)
            self.assertEqual(opts["concurrency"], conc)
            self.assertEqual(opts["actor-cpu"], cpu)
            self.assertEqual(opts["actor-memory"], mem)

    def test_burst_count_and_idle_ms_validation(self):
        valid = computesdk.check_case(
            "burst-custom",
            self.valid_case(benchmark="burst-survival", iterations=2, concurrency=1, **{"burst-count": 8, "idle-ms": 0}),
        )
        self.assertEqual(valid["computesdk"]["burst-count"], 8)
        self.assertEqual(valid["computesdk"]["idle-ms"], 0)

        with self.assertRaisesRegex(ValueError, "burst-count.*only valid"):
            computesdk.check_case("bad-burst-count", self.valid_case(benchmark="rootfs", **{"burst-count": 5}))

        with self.assertRaisesRegex(ValueError, "idle-ms.*only valid"):
            computesdk.check_case("bad-idle-ms", self.valid_case(benchmark="dax", **{"idle-ms": 1000}))

        with self.assertRaisesRegex(ValueError, "burst-count.*whole number >= 1"):
            computesdk.check_case("zero-burst", self.valid_case(benchmark="burst-survival", **{"burst-count": 0}))

        with self.assertRaisesRegex(ValueError, "idle-ms.*whole number >= 0"):
            computesdk.check_case("neg-idle", self.valid_case(benchmark="burst-tti-1k", **{"idle-ms": -5}))

    def test_with_extra_env_appends_burst_vars(self):
        values = {
            "RUNNER_IMAGE": "example/runner:latest",
            "BENCHMARK_RUNNER_KSA": "runner-ksa",
            "BENCHMARK_NAME": "burst-survival",
            "BENCHMARK_PROVIDER": "substrate",
            "BENCHMARK_ITERATIONS": "3",
            "BENCHMARK_CONCURRENCY": "1",
            "LIFECYCLE_PAUSE_MS": "0",
            "SUBSTRATE_ATESPACE": "ate-env",
            "SUBSTRATE_TEMPLATE": "computesdk-template",
            "SUBSTRATE_ENV_API_ADDR": "ate-env-api.ate-env.svc.cluster.local:7777",
            "BENCHMARK_RUN_ID": "20261217t000000z-abc123",
            "BENCHMARK_RECORD_NAME": "burst-survival",
            "BENCHMARK_CASE": "burst-survival",
            "BENCHMARK_REPEAT": "1",
            "BENCHMARK_RUN_INFO": "e30=",
            "BENCHMARK_REPORT_BUCKET": "my-bucket",
            "BENCHMARK_REPORT_PREFIX": "reports",
            "BENCHMARK_REPORT_FOLDER": "burst-survival/substrate-burst-survival",
        }
        rendered = Template(computesdk.MANIFEST.read_text()).substitute(values)
        rendered = computesdk.with_extra_env(rendered, {"BURST_COUNT": "5", "IDLE_MS": "60000"})
        docs = list(yaml.safe_load_all(rendered))
        job = next(d for d in docs if d["kind"] == "Job")
        env = {e["name"]: e.get("value") for e in job["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["BURST_COUNT"], "5")
        self.assertEqual(env["IDLE_MS"], "60000")

    def test_tier2_stealth_defaults_and_pause_wait_validation(self):
        pr = computesdk.check_case(
            "test-pause-resume",
            {
                "type": "computesdk",
                "computesdk": {
                    "benchmark": "pause-resume",
                    "provider": "substrate",
                    "install": {"substrate": {"sandbox-class": "gvisor"}},
                },
            },
        )["computesdk"]
        self.assertEqual((pr["iterations"], pr["concurrency"], pr["actor-cpu"], pr["actor-memory"]), (3, 1, "2", "2Gi"))

        fs_api = computesdk.check_case(
            "test-fs-api",
            {
                "type": "computesdk",
                "computesdk": {
                    "benchmark": "fs-api",
                    "provider": "substrate",
                    "install": {"substrate": {"sandbox-class": "gvisor"}},
                },
            },
        )["computesdk"]
        self.assertEqual((fs_api["iterations"], fs_api["concurrency"], fs_api["actor-cpu"], fs_api["actor-memory"]), (20, 1, "2", "4Gi"))

        with_wait = computesdk.check_case(
            "test-pr-wait",
            self.valid_case(benchmark="pause-resume", iterations=2, concurrency=1, **{"pause-wait-ms": 5000}),
        )
        self.assertEqual(with_wait["computesdk"]["pause-wait-ms"], 5000)

        with self.assertRaisesRegex(ValueError, "pause-wait-ms.*only valid"):
            computesdk.check_case("bad-pr-wait", self.valid_case(benchmark="fs-api", **{"pause-wait-ms": 1000}))

        with self.assertRaisesRegex(ValueError, "pause-wait-ms.*whole number >= 0"):
            computesdk.check_case("neg-pr-wait", self.valid_case(benchmark="pause-resume", **{"pause-wait-ms": -1}))

    def test_tier3_stealth_defaults_and_cpu_size_validation(self):
        for size, (cpu, mem) in (("small", ("1", "2Gi")), ("medium", ("2", "4Gi")), ("large", ("4", "8Gi")), ("xlarge", ("8", "16Gi"))):
            opts = computesdk.check_case(
                f"cpu-{size}",
                {
                    "type": "computesdk",
                    "computesdk": {
                        "benchmark": "cpu",
                        "provider": "substrate",
                        "cpu-size": size,
                        "install": {"substrate": {"sandbox-class": "gvisor"}},
                    },
                },
            )["computesdk"]
            self.assertEqual((opts["iterations"], opts["cpu-size"], opts["actor-cpu"], opts["actor-memory"]), (3, size, cpu, mem))

        cpu_default = computesdk.check_case(
            "cpu-default",
            {
                "type": "computesdk",
                "computesdk": {
                    "benchmark": "cpu",
                    "provider": "substrate",
                    "install": {"substrate": {"sandbox-class": "gvisor"}},
                },
            },
        )["computesdk"]
        self.assertEqual((cpu_default["cpu-size"], cpu_default["actor-cpu"], cpu_default["actor-memory"]), ("xlarge", "8", "16Gi"))

        with self.assertRaisesRegex(ValueError, "cpu-size.*only valid"):
            computesdk.check_case("bad-cpu-size-bench", self.valid_case(benchmark="oci-tti", **{"cpu-size": "small"}))

        with self.assertRaisesRegex(ValueError, "cpu-size.*must be one of"):
            computesdk.check_case("bad-cpu-size-val", self.valid_case(benchmark="cpu", **{"cpu-size": "giant"}))

        ci = computesdk.check_case(
            "ci-default",
            {
                "type": "computesdk",
                "computesdk": {
                    "benchmark": "ci-capabilities",
                    "provider": "substrate",
                    "install": {"substrate": {"sandbox-class": "gvisor"}},
                },
            },
        )["computesdk"]
        self.assertEqual((ci["iterations"], ci["actor-cpu"], ci["actor-memory"]), (1, "8", "16Gi"))

        oci = computesdk.check_case(
            "oci-default",
            {
                "type": "computesdk",
                "computesdk": {
                    "benchmark": "oci-tti",
                    "provider": "substrate",
                    "install": {"substrate": {"sandbox-class": "gvisor"}},
                },
            },
        )["computesdk"]
        self.assertEqual((oci["iterations"], oci["actor-cpu"], oci["actor-memory"]), (5, "2", "2Gi"))
        self.assertEqual(computesdk.rootfs_image_for("oci-tti"), computesdk.UBUNTU_ROOTFS_IMAGE)
        self.assertEqual(computesdk.rootfs_image_for("cpu"), computesdk.ROOTFS_IMAGE)

        criu = computesdk.check_case(
            "criu-default",
            {
                "type": "computesdk",
                "computesdk": {
                    "benchmark": "criu",
                    "provider": "substrate",
                    "install": {"substrate": {"sandbox-class": "microvm"}},
                },
            },
        )["computesdk"]
        self.assertEqual((criu["iterations"], criu["actor-cpu"], criu["actor-memory"]), (1, "2", "4Gi"))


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
        self.assertEqual(cmd, ["pnpm", "exec", "tsx", "substrate/scale.ts"])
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

    def test_tier1_stealth_plans(self):
        cases = (
            ("burst-survival", "substrate/burst-survival.bench.ts", "/app/results/sandbox_burst_survival/latest.json"),
            ("rootfs", "substrate/rootfs.bench.ts", "/app/results/sandbox_rootfs/latest.json"),
            ("fs-io", "substrate/fs-io.bench.ts", "/app/results/sandbox_fs_io/latest.json"),
            ("os-capabilities", "substrate/os-capabilities.bench.ts", "/app/results/os_capabilities/latest.json"),
            ("cpu-burst", "substrate/cpu-burst.bench.ts", "/app/results/sandbox_cpu_burst/latest.json"),
            ("burst-tti-1k", "substrate/burst-tti-1k.bench.ts", "/app/results/sandbox_burst_tti_1k/latest.json"),
        )
        for bench, expected_file, expected_result in cases:
            base_env = {"BURST_COUNT": "10", "IDLE_MS": "5000"} if "burst" in bench else {}
            cmd, env, svg_cmd, result_src, svg_src, extra_info = self.mod.build_benchmark_plan(
                bench, "substrate", "3", "1", base_env, app_dir=Path("/app")
            )
            self.assertEqual(cmd[:5], ["pnpm", "exec", "tsx", "packages/benchsdk-runner/dist/bin.js", "run"])
            self.assertEqual(cmd[5], expected_file)
            self.assertIn("--dry-run", cmd)
            self.assertIsNone(svg_cmd)
            self.assertIsNone(svg_src)
            self.assertEqual(result_src, Path(expected_result))
            self.assertEqual(extra_info["benchmark_name"], bench)
            if bench == "burst-tti-1k":
                self.assertEqual(env["NODE_OPTIONS"], "--no-warnings --max-old-space-size=12288")
                self.assertEqual(env["SUBSTRATE_SKIP_EGRESS_POLICY"], "1")
                self.assertEqual(env["SUBSTRATE_READY_TIMEOUT_MS"], "240000")
            if "burst" in bench:
                self.assertEqual(extra_info["burst_count"], "10")
                self.assertEqual(extra_info["idle_ms"], "5000")

    def test_generate_stats_csv_for_tier1_stealth(self):
        samples = {
            "burst-survival": (
                {
                    "results": [{
                        "provider": "substrate",
                        "compositeScore": 98.5,
                        "successRate": 1.0,
                        "summary": {
                            "alivePct": {"median": 100},
                            "ttiMedianMs": {"median": 450},
                            "ttiMaxMs": {"median": 620},
                            "burstCreateWallClockMs": {"median": 630},
                            "livenessMs": {"median": 120},
                            "destroyMs": {"median": 80},
                        },
                    }]
                },
                [{"provider": "substrate", "composite_score": "98.5", "alive_pct_median": "100", "tti_median_ms": "450"}],
            ),
            "rootfs": (
                {
                    "results": [{
                        "provider": "substrate",
                        "compositeScore": 84.2,
                        "successRate": 1.0,
                        "summary": {
                            "createMs": {"median": 410},
                            "seqWriteMBps": {"median": 320.5},
                            "seqReadMBps": {"median": 910.0},
                            "smallFileOpsPerSec": {"median": 215.4},
                            "destroyMs": {"median": 55},
                        },
                    }]
                },
                [{"provider": "substrate", "seq_write_mbps_median": "320.5", "seq_read_mbps_median": "910.0"}],
            ),
            "fs-io": (
                {
                    "results": [
                        {
                            "provider": "substrate",
                            "mode": "default",
                            "compositeScore": 77.1,
                            "successRate": 1.0,
                            "summary": {
                                "totalMs": {"median": 1200, "p95": 1300, "p99": 1350},
                                "concurrentReadsQps": {"median": 4200},
                            },
                        },
                        {
                            "provider": "substrate",
                            "mode": "fsync",
                            "compositeScore": 61.4,
                            "successRate": 1.0,
                            "summary": {
                                "totalMs": {"median": 3100, "p95": 3300, "p99": 3400},
                                "concurrentReadsQps": {"median": 3900},
                            },
                        },
                    ]
                },
                [
                    {"provider": "substrate", "mode": "default", "total_ms_median": "1200", "concurrent_reads_qps_median": "4200"},
                    {"provider": "substrate", "mode": "fsync", "total_ms_median": "3100", "concurrent_reads_qps_median": "3900"},
                ],
            ),
            "os-capabilities": (
                {
                    "results": [{
                        "provider": "substrate",
                        "compositeScore": 68.5,
                        "successRate": 1.0,
                        "summary": {
                            "capabilityScore": {"median": 68.5},
                            "passCount": {"median": 18},
                            "warnCount": {"median": 3},
                            "failCount": {"median": 7},
                            "preflightMs": {"median": 2400},
                        },
                        "meta": {"dockerdReady": False},
                    }]
                },
                [{"provider": "substrate", "capability_score_median": "68.5", "dockerd_ready": "False", "pass_count_median": "18"}],
            ),
            "cpu-burst": (
                {
                    "results": [{
                        "provider": "substrate",
                        "compositeScore": 60.0,
                        "successRate": 1.0,
                        "summary": {"burstHeadroom": {"median": 1.02, "p95": 1.05}},
                        "meta": {"effectiveCores": 1.02, "burstDetected": False},
                    }]
                },
                [{"provider": "substrate", "burst_headroom_median": "1.02", "effective_cores": "1.02", "burst_detected": "False"}],
            ),
            "burst-tti-1k": (
                {
                    "results": [{
                        "provider": "substrate",
                        "compositeScore": 95.4,
                        "successRate": 1.0,
                        "summary": {
                            "readyPct": {"median": 99.8},
                            "alivePct": {"median": 99.8},
                            "ttiMedianMs": {"median": 1400},
                            "ttiP95Ms": {"median": 3200},
                            "ttiP99Ms": {"median": 4900},
                            "ttiMaxMs": {"median": 6100},
                            "burstCreateWallClockMs": {"median": 6500},
                            "livenessMs": {"median": 950},
                            "destroyMs": {"median": 4200},
                        },
                    }]
                },
                [{"provider": "substrate", "ready_pct_median": "99.8", "alive_pct_median": "99.8", "tti_p99_ms": "4900"}],
            ),
        }

        for bench, (payload, expected_rows) in samples.items():
            with tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / "results.json"
                out = Path(tmp) / "computesdk_stats.csv"
                src.write_text(json.dumps(payload))
                self.mod.generate_stats_csv(bench, src, out)
                with out.open() as f:
                    rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), len(expected_rows), bench)
            for row, expected in zip(rows, expected_rows):
                for key, val in expected.items():
                    self.assertEqual(row[key], val, f"{bench}.{key}")

    def test_shipped_tier1_stealth_scenarios_load(self):
        from scenario_runner.scenarios.file import SCENARIOS_FILE, load_scenarios

        scenarios = load_scenarios(SCENARIOS_FILE)
        expected = {
            "burst-survival": ("burst-survival", 3, 1, "2", "2Gi", 1, 1),
            "rootfs": ("rootfs", 2, 1, "2", "2Gi", 1, 1),
            "fs-io": ("fs-io", 3, 1, "2", "2Gi", 1, 1),
            "os-capabilities": ("os-capabilities", 3, 1, "2", "2Gi", 1, 1),
            "cpu-burst": ("cpu-burst", 5, 1, "1", "2Gi", 1, 1),
            "burst-tti-1k": ("burst-tti-1k", 1, 1, "100m", "256Mi", 10, 0),
        }
        for name, (bench, iters, conc, cpu, mem, nodes, warmups) in expected.items():
            self.assertIn(name, scenarios.cases)
            checked = computesdk.check_case(name, scenarios.cases[name])
            self.assertEqual(checked["repeats"]["warmups"], warmups)
            opts = checked["computesdk"]
            self.assertEqual(opts["benchmark"], bench)
            self.assertEqual(opts["provider"], "substrate")
            self.assertEqual(opts["iterations"], iters)
            self.assertEqual(opts["concurrency"], conc)
            self.assertEqual(opts["actor-cpu"], cpu)
            self.assertEqual(opts["actor-memory"], mem)
            cluster_cfg = computesdk.cluster_config(name, checked)
            self.assertEqual(cluster_cfg.sandboxed_nodes, nodes)
            self.assertEqual(cluster_cfg.sandboxed_machine_type, "c3-standard-22")

    def test_tier2_stealth_plans_csv_and_scenarios(self):
        from scenario_runner.scenarios.file import SCENARIOS_FILE, load_scenarios

        cmd, _env, svg_cmd, result_src, svg_src, extra_info = self.mod.build_benchmark_plan(
            "pause-resume", "substrate", "3", "1", {"BENCH_PAUSE_WAIT_MS": "2000"}, app_dir=Path("/app")
        )
        self.assertEqual(cmd[5], "substrate/pause-resume.bench.ts")
        self.assertIsNone(svg_cmd)
        self.assertIsNone(svg_src)
        self.assertEqual(result_src, Path("/app/results/sandbox_pause_resume/latest.json"))
        self.assertEqual(extra_info["pause_wait_ms"], "2000")

        cmd, _env, svg_cmd, result_src, svg_src, _extra = self.mod.build_benchmark_plan(
            "fs-api", "substrate", "20", "1", {}, app_dir=Path("/app")
        )
        self.assertEqual(cmd[5], "substrate/fs-api.bench.ts")
        self.assertEqual(result_src, Path("/app/results/sandbox_fs_api/latest.json"))

        pr_payload = {
            "results": [{
                "provider": "substrate",
                "compositeScore": 94.2,
                "successRate": 1.0,
                "pauseSupported": True,
                "pauseModel": "native",
                "sameBox": True,
                "summary": {
                    "createMs": {"median": 410},
                    "pauseMs": {"median": 650, "p95": 720},
                    "resumeMs": {"median": 280, "p95": 340},
                    "destroyMs": {"median": 90},
                    "totalMs": {"median": 1520},
                },
            }]
        }
        fs_api_payload = {
            "results": [
                {
                    "provider": "substrate",
                    "fileSize": "40k",
                    "compositeScore": 155.0,
                    "successRate": 1.0,
                    "summary": {
                        "size40kWriteMs": {"median": 12},
                        "size40kReadMs": {"median": 8},
                        "size40kDeleteMs": {"median": 5},
                        "size40kMs": {"median": 25, "p95": 30},
                    },
                    "meta": {"maxFileBytes": 134217728, "breakReason": "ok"},
                },
                {
                    "provider": "substrate",
                    "fileSize": "1m",
                    "compositeScore": 155.0,
                    "successRate": 1.0,
                    "summary": {
                        "size1mWriteMs": {"median": 45},
                        "size1mReadMs": {"median": 32},
                        "size1mDeleteMs": {"median": 6},
                        "size1mMs": {"median": 83, "p95": 95},
                    },
                    "meta": {"maxFileBytes": 134217728, "breakReason": "ok"},
                },
            ]
        }

        with tempfile.TemporaryDirectory() as tmp:
            pr_src = Path(tmp) / "pr.json"
            pr_out = Path(tmp) / "pr.csv"
            pr_src.write_text(json.dumps(pr_payload))
            self.mod.generate_stats_csv("pause-resume", pr_src, pr_out)
            with pr_out.open() as f:
                pr_rows = list(csv.DictReader(f))
            self.assertEqual(len(pr_rows), 1)
            self.assertEqual(pr_rows[0]["pause_supported"], "True")
            self.assertEqual(pr_rows[0]["pause_model"], "native")
            self.assertEqual(pr_rows[0]["same_box"], "True")
            self.assertEqual(pr_rows[0]["pause_ms_median"], "650")
            self.assertEqual(pr_rows[0]["resume_ms_median"], "280")

            fs_src = Path(tmp) / "fs.json"
            fs_out = Path(tmp) / "fs.csv"
            fs_src.write_text(json.dumps(fs_api_payload))
            self.mod.generate_stats_csv("fs-api", fs_src, fs_out)
            with fs_out.open() as f:
                fs_rows = list(csv.DictReader(f))
            self.assertEqual(len(fs_rows), 2)
            self.assertEqual(fs_rows[0]["file_size"], "40k")
            self.assertEqual(fs_rows[0]["rt_ms_median"], "25")
            self.assertEqual(fs_rows[1]["file_size"], "1m")
            self.assertEqual(fs_rows[1]["write_ms_median"], "45")
            self.assertEqual(fs_rows[1]["break_reason"], "ok")

        scenarios = load_scenarios(SCENARIOS_FILE)
        for name, expected_iters, expected_mem in (("pause-resume", 3, "2Gi"), ("fs-api", 20, "4Gi")):
            self.assertIn(name, scenarios.cases)
            checked = computesdk.check_case(name, scenarios.cases[name])
            opts = checked["computesdk"]
            self.assertEqual(opts["benchmark"], name)
            self.assertEqual(opts["iterations"], expected_iters)
            self.assertEqual(opts["actor-memory"], expected_mem)
            cluster_cfg = computesdk.cluster_config(name, checked)
            self.assertEqual(cluster_cfg.sandboxed_nodes, 1)
            self.assertEqual(cluster_cfg.sandboxed_machine_type, "c3-standard-22")

    def test_tier3_stealth_plans_csv_and_scenarios(self):
        from scenario_runner.scenarios.file import SCENARIOS_FILE, load_scenarios

        for bench, expected_file, expected_res in (
            ("cpu", "substrate/cpu.bench.ts", "/app/results/sandbox_cpu/latest.json"),
            ("ci-capabilities", "substrate/ci-capabilities.bench.ts", "/app/results/sandbox_ci_capabilities/latest.json"),
            ("oci-tti", "substrate/oci-tti.bench.ts", "/app/results/oci_tti/latest.json"),
            ("criu", "substrate/criu.bench.ts", "/app/results/sandbox_criu/latest.json"),
        ):
            base_env = {"SUBSTRATE_CPU_SIZE": "large"} if bench == "cpu" else {}
            cmd, _env, svg_cmd, result_src, svg_src, extra_info = self.mod.build_benchmark_plan(
                bench, "substrate", "3", "1", base_env, app_dir=Path("/app")
            )
            self.assertEqual(cmd[5], expected_file)
            self.assertIsNone(svg_cmd)
            self.assertIsNone(svg_src)
            self.assertEqual(result_src, Path(expected_res))
            if bench == "cpu":
                self.assertEqual(extra_info["cpu_size"], "large")

        samples = {
            "cpu": (
                {
                    "size": "xlarge",
                    "results": [{
                        "provider": "substrate",
                        "size": "xlarge",
                        "compositeScore": 88.4,
                        "successRate": 1.0,
                        "summary": {
                            "singleCoreMBps": {"median": 1650},
                            "multiCoreMBps": {"median": 12400},
                            "multiCorePerVcpuMBps": {"median": 1550},
                            "scalingFactor": {"median": 7.5},
                            "vcpus": {"median": 8},
                            "singleMs": {"median": 2600},
                            "multiMs": {"median": 1380},
                        },
                    }]
                },
                {"provider": "substrate", "size": "xlarge", "multi_core_mbps_median": "12400", "scaling_factor_median": "7.5"},
            ),
            "ci-capabilities": (
                {
                    "results": [{
                        "provider": "substrate",
                        "features": {
                            "create": {"passed": True},
                            "exec": {"passed": True},
                            "dockerd": {"passed": True},
                            "deadline": {"passed": False, "error": "deadline not honored"},
                        },
                    }]
                },
                {"provider": "substrate", "checks_passed": "3", "checks_total": "4", "checks_passed_pct": "75", "dockerd_passed": "True", "deadline_passed": "False", "failed_checks": "deadline"},
            ),
            "oci-tti": (
                {
                    "results": [{
                        "provider": "substrate",
                        "mechanism": "template",
                        "compositeScore": 92.1,
                        "successRate": 1.0,
                        "summary": {
                            "ttiMs": {"median": 420, "p95": 510, "p99": 550},
                            "createMs": {"median": 380},
                            "markerMs": {"median": 40},
                            "destroyMs": {"median": 70},
                        },
                    }]
                },
                {"provider": "substrate", "mechanism": "template", "tti_median_ms": "420", "marker_ms_median": "40"},
            ),
            "criu": (
                {
                    "results": [{
                        "provider": "substrate",
                        "features": {
                            "create": {"passed": True},
                            "kernel": {"passed": True},
                            "memory_preserved": {"passed": True},
                            "cross_box_memory": {"passed": False, "error": "restore failed"},
                        },
                    }]
                },
                {"provider": "substrate", "checks_passed": "3", "checks_total": "4", "criu_supported": "False", "failed_checks": "cross_box_memory"},
            ),
        }
        for bench, (payload, expected_fields) in samples.items():
            with tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / f"{bench}.json"
                out = Path(tmp) / f"{bench}.csv"
                src.write_text(json.dumps(payload))
                self.mod.generate_stats_csv(bench, src, out)
                with out.open() as f:
                    rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1, bench)
            for k, v in expected_fields.items():
                self.assertEqual(rows[0][k], v, f"{bench}.{k}")

        scenarios = load_scenarios(SCENARIOS_FILE)
        for size, (cpu, mem) in (("small", ("1", "2Gi")), ("medium", ("2", "4Gi")), ("large", ("4", "8Gi")), ("xlarge", ("8", "16Gi"))):
            name = f"cpu-{size}"
            self.assertIn(name, scenarios.cases)
            checked = computesdk.check_case(name, scenarios.cases[name])
            opts = checked["computesdk"]
            self.assertEqual((opts["benchmark"], opts["cpu-size"], opts["actor-cpu"], opts["actor-memory"]), ("cpu", size, cpu, mem))

        ci_gvisor = computesdk.check_case("ci-capabilities-gvisor", scenarios.cases["ci-capabilities-gvisor"])
        self.assertEqual(ci_gvisor["computesdk"]["install"]["substrate"]["sandbox-class"], "gvisor")
        self.assertEqual(computesdk.cluster_config("ci-capabilities-gvisor", ci_gvisor).sandboxed_machine_type, "c3-standard-22")

        ci_microvm = computesdk.check_case("ci-capabilities-microvm", scenarios.cases["ci-capabilities-microvm"])
        self.assertEqual(ci_microvm["computesdk"]["install"]["substrate"]["sandbox-class"], "microvm")
        ci_microvm_cluster = computesdk.cluster_config("ci-capabilities-microvm", ci_microvm)
        self.assertTrue(ci_microvm_cluster.nested_virtualization)
        self.assertEqual(ci_microvm_cluster.sandboxed_machine_type, "c2-standard-30")

        oci = computesdk.check_case("oci-tti", scenarios.cases["oci-tti"])
        self.assertEqual((oci["computesdk"]["benchmark"], oci["computesdk"]["iterations"]), ("oci-tti", 5))

        criu = computesdk.check_case("criu", scenarios.cases["criu"])
        self.assertEqual(criu["computesdk"]["install"]["substrate"]["sandbox-class"], "microvm")
        self.assertTrue(computesdk.cluster_config("criu", criu).nested_virtualization)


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
