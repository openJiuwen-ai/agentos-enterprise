# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AgentOS tracing switch application tests."""

from pathlib import Path
import contextlib
import io
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("agentos_trace", ROOT / "deploy/scripts/agentos_trace.py")
agentos_trace = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(agentos_trace)

TEMPLATE = """# template
telemetry:
  enabled: false                    # 总开关
  exporter: otlp
  endpoint: http://localhost:4317   # OTLP endpoint
  protocol: grpc
  traces:
    endpoint:                       # trace override
team_observability:
  enabled: true                    # Team observability 总开关
  exporter: file                    # otlp_grpc / otlp_http / file
  endpoint: http://localhost:4317   # OTLP gRPC endpoint（file 模式不需要）
  service_name: jiuwenswarm
agent_observability:
  enabled: true                    # 单 agent 可观测性总开关
  exporter: file                    # otlp_grpc / otlp_http / file
  endpoint: http://localhost:4317   # OTLP gRPC endpoint（file 模式不需要）
  service_name: jiuwenswarm-agent
runtime_observability:
  enabled: false                    # 仅接受 YAML 布尔 true
  exporter: ""                      # 空 = 继承 telemetry
  endpoint: ""
  service_name: ""
gateway:
  session_map_scope: per_chat_bot_user
"""


class AgentOSTraceTests(unittest.TestCase):
    def _apply(self, endpoint: str) -> str:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gateway.yaml"
            path.write_text(TEMPLATE, encoding="utf-8")
            agentos_trace.apply_template(path, endpoint=endpoint)
            return path.read_text(encoding="utf-8")

    def test_normalize_endpoint_accepts_host_port_only(self):
        self.assertEqual(agentos_trace.normalize_endpoint("collector:4317"), "http://collector:4317")
        self.assertEqual(agentos_trace.normalize_endpoint("http://collector:4317"), "http://collector:4317")
        with self.assertRaises(ValueError):
            agentos_trace.normalize_endpoint("https://collector:4317")
        with self.assertRaises(ValueError):
            agentos_trace.normalize_endpoint("http://collector:4317/v1/traces")

    def test_enabled_endpoint_preserves_nested_and_unrelated_settings(self):
        rendered = self._apply("collector:4317")
        self.assertIn("  enabled: true  # 总开关", rendered)
        self.assertIn("  endpoint: http://collector:4317  # OTLP endpoint", rendered)
        self.assertIn("  protocol: grpc", rendered)
        self.assertIn("    endpoint:                       # trace override", rendered)
        self.assertIn("gateway:\n  session_map_scope: per_chat_bot_user", rendered)

    def test_empty_endpoint_disables_tracing(self):
        rendered = self._apply("")
        self.assertIn("  enabled: false  # 总开关", rendered)
        self.assertIn("  endpoint:  # OTLP endpoint", rendered)
        self.assertNotIn("  endpoint: http://collector", rendered)

    def test_observability_blocks_follow_unified_switch(self):
        rendered = self._apply("collector:4317")
        self.assertIn("  exporter: otlp_grpc  # otlp_grpc / otlp_http / file", rendered)
        self.assertEqual(rendered.count("  endpoint: http://collector:4317  # OTLP gRPC endpoint"), 2)
        self.assertIn("  enabled: true  # Team observability 总开关", rendered)
        self.assertIn("  enabled: true  # 单 agent 可观测性总开关", rendered)
        self.assertIn("  service_name: jiuwenswarm-agent", rendered)

    def test_observability_blocks_disable_without_file_fallback(self):
        rendered = self._apply("collector:4317")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gateway.yaml"
            path.write_text(rendered, encoding="utf-8")
            agentos_trace.apply_template(path, endpoint="")
            reverted = path.read_text(encoding="utf-8")
        self.assertIn("  enabled: false  # Team observability 总开关", reverted)
        self.assertIn("  enabled: false  # 单 agent 可观测性总开关", reverted)
        self.assertEqual(reverted.count("  exporter: otlp_grpc  # otlp_grpc / otlp_http / file"), 2)
        self.assertEqual(reverted.count("  endpoint:  # OTLP gRPC endpoint"), 2)

    def test_runtime_observability_follows_unified_switch(self):
        rendered = self._apply("collector:4317")
        self.assertIn("runtime_observability:\n  enabled: true  # 仅接受 YAML 布尔 true", rendered)
        self.assertIn("  exporter: otlp_grpc  # 空 = 继承 telemetry", rendered)
        self.assertIn("  endpoint: http://collector:4317\n  service_name:", rendered)
        disabled = self._apply("")
        self.assertIn("runtime_observability:\n  enabled: false  # 仅接受 YAML 布尔 true", disabled)
        self.assertIn("  endpoint:\n  service_name:", disabled)

    def test_missing_runtime_observability_block_is_inserted(self):
        template = TEMPLATE.split("runtime_observability:")[0]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gateway.yaml"
            path.write_text(template, encoding="utf-8")
            agentos_trace.apply_template(path, endpoint="collector:4317")
            rendered = path.read_text(encoding="utf-8")
        self.assertIn(
            "runtime_observability:\n  enabled: true\n  exporter: otlp_grpc\n  endpoint: http://collector:4317",
            rendered,
        )
        self.assertLess(rendered.index("runtime_observability:"), rendered.index("team_observability:"))

    def test_missing_runtime_observability_block_is_inserted_when_disabled(self):
        template = TEMPLATE.split("runtime_observability:")[0]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gateway.yaml"
            path.write_text(template, encoding="utf-8")
            agentos_trace.apply_template(path, endpoint="")
            rendered = path.read_text(encoding="utf-8")
        self.assertIn(
            "runtime_observability:\n  enabled: false\n  exporter: otlp_grpc\n  endpoint:",
            rendered,
        )

    def test_sync_existing_users_gains_runtime_switch(self):
        legacy = TEMPLATE.split("runtime_observability:")[0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "alice/.jiuwenswarm/config/config.yaml"
            path.parent.mkdir(parents=True)
            path.write_text(legacy, encoding="utf-8")
            self.assertEqual(agentos_trace.sync_users(root, endpoint="collector:4317"), (1, 0, 0))
            self.assertIn("runtime_observability:\n  enabled: true", path.read_text(encoding="utf-8"))

    def test_incomplete_user_tracing_configs_are_skipped_without_writes(self):
        cases = (
            "models: {}\ngateway:\n  x: 1",
            TEMPLATE.split("agent_observability:")[0],
            "telemetry:\n  enabled: false\nobservability:\n  team:\n    enabled: false\nmodels: {}\n",
        )
        for original in cases:
            for endpoint in ("collector:4317", ""):
                with self.subTest(original=original, endpoint=endpoint), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    path = root / "alice/.jiuwenswarm/config/config.yaml"
                    path.parent.mkdir(parents=True)
                    path.write_text(original, encoding="utf-8")
                    before = path.stat().st_mtime_ns
                    errors = io.StringIO()
                    with contextlib.redirect_stderr(errors):
                        self.assertEqual(agentos_trace.sync_users(root, endpoint=endpoint), (0, 0, 0))
                    self.assertIn("WARNING: Skipping tracing sync", errors.getvalue())
                    self.assertIn(str(path), errors.getvalue())
                    self.assertIn("block not found", errors.getvalue())
                    self.assertEqual(path.read_text(encoding="utf-8"), original)
                    self.assertEqual(path.stat().st_mtime_ns, before)

    def test_sync_existing_users_preserves_incomplete_configs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good = root / "alice/.jiuwenswarm/config/config.yaml"
            bad = root / "bob/.jiuwenswarm/config/config.yaml"
            for path in (good, bad):
                path.parent.mkdir(parents=True)
            good.write_text(TEMPLATE, encoding="utf-8")
            bad.write_text("models: {}\n", encoding="utf-8")
            self.assertEqual(agentos_trace.sync_users(root, endpoint="collector:4317"), (1, 0, 0))
            self.assertIn("session_map_scope: per_chat_bot_user", good.read_text(encoding="utf-8"))
            self.assertEqual(bad.read_text(encoding="utf-8"), "models: {}\n")
            self.assertEqual(agentos_trace.sync_users(root, endpoint="collector:4317"), (0, 1, 0))

    def test_sync_cli_succeeds_when_legacy_user_is_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "alice/.jiuwenswarm/config/config.yaml"
            path.parent.mkdir(parents=True)
            original = "models: {}\n"
            path.write_text(original)
            result = subprocess.run(
                [sys.executable, str(ROOT / "deploy/scripts/agentos_trace.py"),
                 "--users-root", str(root), "--endpoint", "collector:4317"],
                capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("WARNING: Skipping tracing sync", result.stderr)
            self.assertIn("skipped=1, failed=0", result.stdout)
            self.assertEqual(path.read_text(), original)

    def test_unreadable_user_trace_config_does_not_abort_deployment(self):
        spec = importlib.util.spec_from_file_location("trace_runtime", ROOT / "deploy/agent-runtime/configure.py")
        runtime = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runtime)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = root / "gateway.yaml"
            template.write_text(TEMPLATE)
            cluster = root / "cluster.yaml"
            cluster.write_text(json.dumps({"trace_otlp_endpoints": ["collector:4317"]}))
            users = root / "users"
            good = users / "alice/.jiuwenswarm/config/config.yaml"
            bad = users / "bob/.jiuwenswarm/config/config.yaml"
            good.parent.mkdir(parents=True)
            good.write_text(TEMPLATE)
            bad.mkdir(parents=True)
            with self.assertLogs(level="WARNING") as captured:
                runtime.apply_deployment_tracing(template, cluster, users_root=users)
            self.assertIn("Tracing sync failed for 1 existing user", "\n".join(captured.output))
            self.assertIn("http://collector:4317", good.read_text())
            self.assertEqual(agentos_trace.sync_users(users, endpoint="collector:4317"), (0, 1, 1))

    def test_current_observability_structure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("telemetry:\n  enabled: false\nobservability:\n  team:\n    enabled: false\n  agent:\n    enabled: false\n  exporter: file\n  endpoint: old:4317\n  redact_prompts: true\n", encoding="utf-8")
            for endpoint, enabled in (("collector:4317", "true"), ("", "false")):
                agentos_trace.apply_template(path, endpoint=endpoint)
                rendered = path.read_text(encoding="utf-8")
                self.assertEqual(rendered.count(f"    enabled: {enabled}"), 2)
                self.assertIn("  exporter: otlp_grpc", rendered)
                self.assertIn("  redact_prompts: true", rendered)

    def test_prepared_gateway_and_user_seed_keep_the_cluster_trace_switch(self):
        spec = importlib.util.spec_from_file_location("trace_runtime", ROOT / "deploy/agent-runtime/configure.py")
        runtime = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runtime)
        for endpoints, enabled in ((["collector:4317", "backup:4317"], True), ([], False), ("invalid", None)):
            with self.subTest(endpoints=endpoints), tempfile.TemporaryDirectory() as directory:
                template = Path(directory) / "gateway.yaml"
                template.write_text(TEMPLATE)
                cluster = Path(directory) / "cluster.yaml"
                cluster.write_text(json.dumps({"trace_otlp_endpoints": endpoints}))
                users = Path(directory) / "users"
                user = users / "alice/.jiuwenswarm/config/config.yaml"
                user.parent.mkdir(parents=True)
                user.write_text(TEMPLATE)
                runtime.apply_deployment_tracing(template, cluster, users_root=users)
                value = template.read_text()
                self.assertEqual(user.read_text(), value)
                if enabled is None:
                    self.assertEqual(value, TEMPLATE)
                else:
                    self.assertIn("  enabled: " + str(enabled).lower(), value)
                    self.assertIn("  protocol: grpc", value)
                    self.assertIn("gateway:\n  session_map_scope: per_chat_bot_user", value)
                    if enabled:
                        self.assertIn("http://collector:4317", value)
                        self.assertNotIn("backup:4317", value)

    def test_apply_template_waits_for_config_lock(self):
        try:
            import portalocker
        except ImportError:
            self.skipTest("portalocker is required")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(TEMPLATE, encoding="utf-8")
            path.chmod(0o640)
            lock = path.with_name(path.stem + ".lock")
            started = threading.Event()
            finished = threading.Event()

            def sync():
                started.set()
                agentos_trace.apply_template(path, endpoint="collector:4317")
                finished.set()

            with portalocker.Lock(str(lock), timeout=5):
                thread = threading.Thread(target=sync, daemon=True)
                thread.start()
                self.assertTrue(started.wait(1))
                self.assertFalse(finished.wait(0.5))
            thread.join(5)
            self.assertTrue(finished.is_set())
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            self.assertIn("http://collector:4317", path.read_text(encoding="utf-8"))

    @unittest.skipIf(os.name == "nt", "symlink semantics only")
    def test_symlinked_access_user_is_synced_without_local_storage_entry(self):
        spec = importlib.util.spec_from_file_location("trace_runtime", ROOT / "deploy/agent-runtime/configure.py")
        runtime = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runtime)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            access = root / "users"
            access.mkdir()
            home = root / "remote-home/alice"
            config = home / ".jiuwenswarm/config/config.yaml"
            config.parent.mkdir(parents=True)
            config.write_text(TEMPLATE, encoding="utf-8")
            (access / "alice").symlink_to(home, target_is_directory=True)
            storage = root / ".users"
            storage.mkdir()
            template = root / "gateway.yaml"
            template.write_text(TEMPLATE)
            cluster = root / "cluster.yaml"
            cluster.write_text(json.dumps({"trace_otlp_endpoints": ["collector:4317"]}))

            paths = runtime.configured_user_configs(
                {"profile": "agentos", "workspace_root": str(access)}, users_root=storage)
            self.assertEqual(paths, [access / "alice/.jiuwenswarm/config/config.yaml"])
            runtime.apply_deployment_tracing(template, cluster, user_configs=paths)
            self.assertIn("  enabled: true", config.read_text())
            self.assertIn("http://collector:4317", config.read_text())

            cluster.write_text(json.dumps({"trace_otlp_endpoints": []}))
            runtime.apply_deployment_tracing(template, cluster, user_configs=paths)
            rendered = config.read_text()
            self.assertIn("  enabled: false", rendered)
            self.assertNotIn("http://collector:4317", rendered)


if __name__ == "__main__":
    unittest.main()
