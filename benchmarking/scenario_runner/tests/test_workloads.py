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
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

from scenario_runner import workloads
from scenario_runner.control_planes import agent_sandbox, substrate, worker_pool
from scenario_runner.workloads import openclaw


def template(*urls: str, memory_bytes: str = "268435456") -> dict:
    return {
        "containers": [{"env": [{"name": f"E{i}", "value": url} for i, url in enumerate(urls)]}],
        "resources": {"limits": {"cpuMillicores": "1000", "memoryBytes": memory_bytes}},
    }


class EgressHosts(unittest.TestCase):
    def test_cleartext_and_tls_hosts_are_told_apart(self):
        hosts = workloads.egress_hosts(
            template("http://otel.ns.svc:4317", "https://api.example.com/v1", "http://mock-llm.ns.svc/v1", "not a url")
        )
        self.assertEqual(hosts, (["mock-llm.ns.svc", "otel.ns.svc"], ["api.example.com"]))

    def test_no_urls_no_hosts(self):
        self.assertEqual(workloads.egress_hosts({}), ([], []))


class Memory(unittest.TestCase):
    def test_quantities(self):
        self.assertEqual(workloads.memory_mib("2Gi"), 2048)
        self.assertEqual(workloads.memory_mib("256Mi"), 256)
        self.assertIsNone(workloads.memory_mib("2 GB"))

    def test_minimums_by_class(self):
        self.assertEqual(workloads.min_actor_memory_mib("openclaw", "microvm"), 2048)
        self.assertEqual(workloads.min_actor_memory_mib("openclaw", "gvisor"), 1024)
        self.assertIsNone(workloads.min_actor_memory_mib("glutton", "microvm"))

    def test_as_actor_templates_take_them(self):
        self.assertEqual(workloads.memory_bytes("256Mi"), 268435456)
        self.assertEqual(workloads.memory_bytes("2Gi"), 2147483648)
        self.assertEqual(workloads.cpu_millicores("1"), 1000)
        self.assertEqual(workloads.cpu_millicores("1500m"), 1500)
        self.assertEqual(workloads.cpu_millicores("0.25"), 250)

    def test_a_deployed_template_has_to_match_the_case(self):
        workloads.check_deployed(template(), "glutton", "256Mi")
        with self.assertRaisesRegex(workloads.WorkloadError, "actor-memory is 512Mi"):
            workloads.check_deployed(template(), "glutton", "512Mi")


class OpenclawTimeout(unittest.TestCase):
    def test_the_actor_ends_a_turn_before_the_worker_does(self):
        for workload_timeout, secs in [("120s", 100), ("240s", 220), ("4m", 220), ("1m30s", 70), ("1.5m", 70)]:
            with self.subTest(workload_timeout=workload_timeout):
                self.assertEqual(openclaw.exec_timeout_secs(workload_timeout), secs)

    def test_no_workload_timeout_keeps_the_actor_s_default(self):
        for workload_timeout in (None, "", "0"):
            self.assertEqual(openclaw.exec_timeout_secs(workload_timeout), openclaw.DEFAULT_EXEC_TIMEOUT_SECS)

    def test_bad_or_too_short_timeouts_are_refused(self):
        for workload_timeout in ("120", "2 m", "abc", "20s", "10s"):
            with self.subTest(workload_timeout=workload_timeout), self.assertRaises(ValueError):
                openclaw.exec_timeout_secs(workload_timeout)

    def test_both_templates_take_it(self):
        cluster = mock.Mock(project_id="p")
        with mock.patch.object(workloads, "pinned_image", return_value="i"):
            rendered = yaml.safe_load(workloads.render_template(cluster, "openclaw", "2Gi", "o", "r", "240s"))
        env = {e["name"]: e["value"] for e in rendered["containers"][0]["env"]}
        self.assertEqual(env["OPENCLAW_TIMEOUT_SECS"], "220")
        manifest = agent_sandbox.render(
            "openclaw-template.yaml.tmpl", NAME="openclaw", NAMESPACE="n", IMAGE="i", RUNTIME_CLASS="gvisor",
            EXEC_TIMEOUT_SECS=openclaw.exec_timeout_secs("240s"),
        )  # fmt: skip
        self.assertIn('value: "220"', manifest)

    def test_claude_code_takes_it_and_calls_mock_llm(self):
        cluster = mock.Mock(project_id="p")
        with mock.patch.object(workloads, "pinned_image", return_value="i"):
            rendered = yaml.safe_load(workloads.render_template(cluster, "claude-code", "1Gi", "o", "r", "240s"))
        env = {e["name"]: e["value"] for e in rendered["containers"][0]["env"]}
        self.assertEqual(env["CLAUDE_CODE_TIMEOUT_SECS"], "220")
        self.assertEqual(workloads.egress_hosts(rendered), (["mock-llm.benchmark-workloads.svc.cluster.local"], []))
        self.assertIn("claude-code", workloads.MOCK_LLM_TEMPLATES)


class MockLLM(unittest.TestCase):
    def deployed_env(self, *args) -> dict:
        """The env of the mock-llm Deployment deploy_mock_llm applies."""
        with (
            mock.patch.object(openclaw.images, "pin", return_value="i"),
            mock.patch.object(openclaw, "stream") as stream,
        ):
            openclaw.deploy_mock_llm(mock.Mock(), "r", 60, *args)
        deployment = next(yaml.safe_load_all(stream.call_args_list[0].kwargs["input"]))
        return {e["name"]: e["value"] for e in deployment["spec"]["template"]["spec"]["containers"][0]["env"]}

    def test_scripted_by_default(self):
        self.assertEqual(self.deployed_env()["MOCK_LLM_MODE"], "script")

    def test_replays_a_recording_baked_into_its_image(self):
        env = self.deployed_env("fix", "recorded")
        self.assertEqual(env, {"MOCK_LLM_MODE": "replay", "CASSETTE": "/recordings/fix/cassette.jsonl", "REPLAY_TIMING": "recorded"})


class WorkerPool(unittest.TestCase):
    def deployed(self, *args) -> dict:
        """The WorkerPool deploy applies, its images left unresolved."""
        with (
            mock.patch.object(worker_pool, "delete"),
            mock.patch.object(worker_pool, "wait_ready"),
            mock.patch.object(worker_pool.substrate, "resolve", side_effect=lambda cluster, manifest: manifest),
            mock.patch.object(worker_pool, "output", return_value="") as applied,
        ):
            worker_pool.deploy(mock.Mock(), *args)
        return list(yaml.safe_load_all(applied.call_args.kwargs["input"]))[1]

    def test_each_worker_gets_the_limits(self):
        pool = self.deployed(2, "gvisor", {"memory": "1536Mi", "cpu": "4"})
        self.assertEqual(pool["spec"]["replicas"], 2)
        self.assertEqual(pool["spec"]["template"]["resources"], {"limits": {"memory": "1536Mi", "cpu": "4"}})

    def test_no_limits_no_resources(self):
        self.assertEqual(self.deployed(10, "gvisor")["spec"]["template"]["resources"], {})

    def test_the_pool_names_its_class_s_sandbox_config(self):
        for sandbox_class, config in worker_pool.SANDBOX_CONFIGS.items():
            pool = self.deployed(1, sandbox_class)
            self.assertEqual(pool["spec"]["sandboxClasses"], [{"name": sandbox_class, "configRef": {"name": config}}])


def golden_template(tag: str | None = "t1") -> dict:
    golden = {"goldenTag": {"name": tag, "atespace": "benchmark-workloads"}} if tag else {}
    return {"status": {"goldenSnapshotStatus": golden}}


class GoldenSnapshots(unittest.TestCase):
    def test_golden_tag(self):
        self.assertEqual(workloads.golden_tag(golden_template()), "t1")
        self.assertIsNone(workloads.golden_tag(golden_template(None)))
        self.assertIsNone(workloads.golden_tag({}))

    def test_all_snapshots_polled_together(self):
        polls = {"a": 0, "b": 0}

        def fake_run(cmd, **kwargs):
            name = cmd[cmd.index("actor-template") + 1]
            polls[name] += 1
            ready = polls[name] >= (3 if name == "a" else 1)
            return SimpleNamespace(returncode=0, stdout=json.dumps(golden_template("t" if ready else None)), stderr="")

        cluster = mock.Mock(bucket="b", kubeconfig="k")
        with mock.patch.object(workloads.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(workloads, "POLL_SECS", 0):
            workloads.wait_golden_snapshots(lambda *a: ["ate", *a], cluster, ["a", "b"], 30)
        # b was ready on its first poll, while a took three: both were being
        # polled from the start, not b only after a finished.
        self.assertEqual(polls, {"a": 3, "b": 1})

    def test_failure_of_one_aborts_the_wait(self):
        bad = {"status": {"goldenSnapshotStatus": {"errorMessage": "boom"}}}

        def fake_run(cmd, **kwargs):
            return SimpleNamespace(returncode=0, stdout=json.dumps(bad), stderr="")

        with mock.patch.object(workloads.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(workloads, "POLL_SECS", 0):
            with self.assertRaisesRegex(workloads.WorkloadError, "failed: boom"):
                workloads.wait_golden_snapshots(lambda *a: ["ate", *a], mock.Mock(bucket="b", kubeconfig="k"), ["a"], 30)


class DeploymentKey(unittest.TestCase):
    def test_key_covers_manifest_class_and_recording(self):
        base = workloads.deployment_key({"glutton": "m1"}, "gvisor", None, "instant")
        self.assertEqual(base, workloads.deployment_key({"glutton": "m1"}, "gvisor", None, "instant"))
        self.assertNotEqual(base, workloads.deployment_key({"glutton": "m2"}, "gvisor", None, "instant"))
        self.assertNotEqual(base, workloads.deployment_key({"glutton": "m1"}, "microvm", None, "instant"))
        self.assertNotEqual(base, workloads.deployment_key({"glutton": "m1"}, "gvisor", "rec", "instant"))


class DeployReuse(unittest.TestCase):
    def fake_cluster(self, cached: dict) -> mock.Mock:
        cluster = mock.Mock(bucket="b", project_id="p")
        cluster.deployed_workloads = cached
        return cluster

    def test_unchanged_templates_are_reused(self):
        key = workloads.deployment_key({"glutton": "resolved"}, "gvisor", None, "")
        cluster = self.fake_cluster({"key": key, "names": ("glutton",)})
        with (
            mock.patch.object(workloads, "stream") as stream,
            mock.patch.object(workloads.openclaw, "deploy_mock_llm") as mock_llm,
            mock.patch.object(workloads, "check_worker_pool"),
            mock.patch.object(workloads, "otlp_endpoint", return_value="otlp"),
            mock.patch.object(workloads, "render_template", return_value="raw"),
            mock.patch.object(workloads.substrate, "resolve", return_value="resolved"),
            mock.patch.object(workloads.substrate, "revision", return_value="x"),
            mock.patch.object(workloads, "kubectl_ate", self._ate()),
            mock.patch.object(workloads, "_get_template", return_value=(golden_template(), "")),
        ):
            workloads.deploy(cluster, ["glutton"], "gvisor", "repo")
        stream.assert_not_called()
        mock_llm.assert_not_called()

    def _ate(self):
        @contextmanager
        def fake_ate(cluster):
            yield lambda *a: ["ate", *a]
        return fake_ate

    def test_stale_key_deploys_and_caches(self):
        cluster = self.fake_cluster({"key": "stale", "names": ("glutton",)})
        with (
            mock.patch.object(workloads, "stream") as stream,
            mock.patch.object(workloads, "check_worker_pool"),
            mock.patch.object(workloads, "otlp_endpoint", return_value="otlp"),
            mock.patch.object(workloads, "render_template", return_value="raw"),
            mock.patch.object(workloads.substrate, "resolve", return_value="resolved"),
            mock.patch.object(workloads.substrate, "revision", return_value="x"),
            mock.patch.object(workloads, "kubectl_ate", self._ate()),
            mock.patch.object(workloads, "ensure_atespace"),
            mock.patch.object(workloads, "delete_template"),
            mock.patch.object(workloads, "wait_golden_snapshots"),
        ):
            workloads.deploy(cluster, ["glutton"], "gvisor", "repo")
        stream.assert_called_once()
        self.assertEqual(stream.call_args.kwargs["input"], "resolved")
        self.assertEqual(cluster.deployed_workloads["key"],
                         workloads.deployment_key({"glutton": "resolved"}, "gvisor", None, ""))

    def test_missing_golden_tag_redeploys_despite_matching_key(self):
        key = workloads.deployment_key({"glutton": "resolved"}, "gvisor", None, "")
        cluster = self.fake_cluster({"key": key, "names": ("glutton",)})
        with (
            mock.patch.object(workloads, "stream") as stream,
            mock.patch.object(workloads, "check_worker_pool"),
            mock.patch.object(workloads, "otlp_endpoint", return_value="otlp"),
            mock.patch.object(workloads, "render_template", return_value="raw"),
            mock.patch.object(workloads.substrate, "resolve", return_value="resolved"),
            mock.patch.object(workloads.substrate, "revision", return_value="x"),
            mock.patch.object(workloads, "kubectl_ate", self._ate()),
            mock.patch.object(workloads, "_get_template", return_value=(golden_template(None), "")),
            mock.patch.object(workloads, "ensure_atespace"),
            mock.patch.object(workloads, "delete_template"),
            mock.patch.object(workloads, "wait_golden_snapshots"),
        ):
            workloads.deploy(cluster, ["glutton"], "gvisor", "repo")
        stream.assert_called_once()


class MirrorAssets(unittest.TestCase):
    def test_copies_run_together_and_patch_covers_them_all(self):
        config = {"spec": {"versions": [{"assets": {"amd64": {
            "runsc": {"url": "gs://src/runsc"},
            "init": {"url": "gs://src/init"},
            "keep": {"url": "gs://dst/keep"},
        }}}]}}
        cluster = mock.Mock(bucket="dst")
        cluster.kubectl.side_effect = lambda *args, **kwargs: ["kubectl", *args]
        with (
            mock.patch.object(substrate, "output", return_value=json.dumps(config)),
            mock.patch.object(substrate, "stream") as stream,
        ):
            substrate.mirror_gvisor_assets(cluster)
        copies = [call for call in stream.call_args_list if "cp" in call.args[0]]
        self.assertEqual(len(copies), 2)
        patch_arg = next(arg for arg in stream.call_args_list[-1].args[0] if arg.startswith("--patch="))
        patch = json.loads(patch_arg.removeprefix("--patch="))
        self.assertEqual([op["path"] for op in patch], [
            "/spec/versions/0/assets/amd64/runsc/url",
            "/spec/versions/0/assets/amd64/init/url",
        ])
        self.assertTrue(patch[0]["value"].startswith("gs://dst/sandbox-assets/src/"))

class CraneAuth(unittest.TestCase):
    def test_tokens_go_to_crane_on_stdin_not_argv(self):
        from scenario_runner.cli import mirror_swebench as mirror

        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        token_proc = SimpleNamespace(returncode=0, stdout="gcloud-token\n", stderr="")
        with mock.patch.object(mirror.subprocess, "run", side_effect=[token_proc, ok]) as run:
            mirror.authenticate_ar("crane", "us-central1-docker.pkg.dev/p/repo")
        login = run.call_args_list[1]
        self.assertIn("--password-stdin", login.args[0])
        self.assertNotIn("-p", login.args[0])
        self.assertNotIn("gcloud-token", " ".join(login.args[0]))
        self.assertEqual(login.kwargs["input"], "gcloud-token")

        with mock.patch.object(mirror.subprocess, "run", return_value=ok) as run:
            mirror.authenticate_dockerhub("crane", "user", "docker-secret")
        login = run.call_args
        self.assertIn("--password-stdin", login.args[0])
        self.assertNotIn("docker-secret", " ".join(login.args[0]))
        self.assertEqual(login.kwargs["input"], "docker-secret")


class GatewayKeyFile(unittest.TestCase):
    def test_key_file_is_private_and_unpredictable(self):
        import base64
        import importlib.util
        import os
        import stat
        import unittest as _unittest

        path = Path(__file__).resolve().parents[2] / "workloads" / "images" / "openclaw" / "gateway.py"
        spec = importlib.util.spec_from_file_location("gateway_under_test", path)
        gateway = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gateway)
        key_path = gateway.write_key_file(base64.b64encode(b'{"k": 1}').decode())
        try:
            self.assertEqual(Path(key_path).read_bytes(), b'{"k": 1}')
            self.assertNotEqual(key_path, "/tmp/gcp_key.json")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(os.stat(key_path).st_mode), 0o600)
        finally:
            Path(key_path).unlink(missing_ok=True)
