# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""W5/W7 deployment rendering: internal TLS material, peers and Execd token."""

import importlib.util
import ipaddress
import json
import os
import shutil
import socket
import ssl
import stat
import subprocess
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[2] / "deploy/agent-runtime/adx_integration.py"
NODE_IP = str(ipaddress.IPv4Address(int.from_bytes(bytes([10, 0, 0, 10]), "big")))
BRIDGE_IP = str(ipaddress.IPv4Address(int.from_bytes(bytes([10, 88, 0, 1]), "big")))


def load_module():
    spec = importlib.util.spec_from_file_location("adx_integration_tls_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AdxTlsDeployTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.openssl = shutil.which("openssl")
        if cls.openssl is None:
            raise unittest.SkipTest("openssl is required")
        cls.module = load_module()
        cls._env_sequence = []
        cls.directory = tempfile.TemporaryDirectory()
        base = Path(cls.directory.name)
        cls.ca = base / "ca.crt"
        cls.cert = base / "internal.crt"
        cls.key = base / "internal.key"
        subprocess.run(
            [
                cls.openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-days", "2", "-subj", "/CN=test-ca", "-keyout", base / "ca.key",
                "-out", cls.ca,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                cls.openssl, "req", "-newkey", "rsa:2048", "-nodes",
                "-subj", "/CN=node-1", "-keyout", cls.key,
                "-out", base / "internal.csr",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        ext = base / "ext.cnf"
        ext.write_text(
            f"subjectAltName=IP:{NODE_IP},IP:127.0.0.1,IP:{BRIDGE_IP}\n"
            "extendedKeyUsage=serverAuth,clientAuth\n",
            encoding="utf-8",
        )
        subprocess.run(
            [
                cls.openssl, "x509", "-req", "-in", base / "internal.csr",
                "-CA", cls.ca, "-CAkey", base / "ca.key", "-CAcreateserial",
                "-days", "2", "-extfile", ext, "-out", cls.cert,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def config(self, strict):
        return {
            "security": {"certificate_path": "/opt/agentos/deploy/external"} if strict else {}
        }

    def material_env(self):
        return {
            "AGENTOS_CERT_CA": str(self.ca),
            "AGENTOS_CERT_INTERNAL_CERT": str(self.cert),
            "AGENTOS_CERT_INTERNAL_KEY": str(self.key),
        }

    def test_non_strict_keeps_network_mode(self):
        values = {"ADX_NODE_ID": "node-1"}
        with tempfile.TemporaryDirectory() as directory:
            manager_ca = self.module.configure_control_plane_tls(
                self.config(False), values, directory, NODE_IP
            )
        self.assertIsNone(manager_ca)
        self.assertEqual(values["ADX_INTERNAL_SECURITY"], "network")
        self.assertEqual(values["ADX_TLS_MODE"], "network")
        self.assertEqual(values["ADX_TLS_PEERS"], "{}")
        self.assertEqual(values["ADX_COORDINATOR_SCHEME"], "http")

    def test_strict_renders_ca_only_tls_material(self):
        values = {"ADX_NODE_ID": "node-1"}
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, self.material_env(), clear=False
        ):
            manager_ca = self.module.configure_control_plane_tls(
                self.config(True), values, directory, NODE_IP
            )
            self.assertEqual(manager_ca, values["ADX_TLS_CA"])
            self.assertEqual(values["ADX_INTERNAL_SECURITY"], "mtls")
            self.assertEqual(values["ADX_TLS_SERVER_NAME"], "auto")
            self.assertEqual(values["ADX_TLS_PEERS"], "{}")
            key = Path(values["ADX_TLS_KEY"])
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
            self.assertTrue(Path(values["ADX_TLS_CERT"]).is_file())
            self.assertTrue(Path(values["ADX_TLS_CA"]).is_file())

    def test_strict_fails_closed_without_material(self):
        values = {"ADX_NODE_ID": "node-1"}
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {}, clear=True
        ), mock.patch.dict(
            os.environ, {"AGENTOS_CERT_RUNTIME_DIR": directory}, clear=False
        ):
            with self.assertRaises(ValueError):
                self.module.configure_control_plane_tls(
                    self.config(True), values, directory, NODE_IP
                )

    def test_strict_fails_closed_with_missing_internal_certificate(self):
        values = {"ADX_NODE_ID": "node-1"}
        environment = dict(self.material_env())
        environment["AGENTOS_CERT_INTERNAL_CERT"] = str(
            Path(self.directory.name) / "missing.crt"
        )
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, environment, clear=False
        ):
            with self.assertRaises(ValueError) as raised:
                self.module.configure_control_plane_tls(
                    self.config(True), values, directory, NODE_IP
                )
        self.assertIn("internal certificate is not readable", str(raised.exception))

    def test_strict_fails_closed_with_invalid_internal_certificate(self):
        values = {"ADX_NODE_ID": "node-1"}
        invalid = Path(self.directory.name) / "invalid.crt"
        invalid.write_text("not a certificate\n", encoding="utf-8")
        environment = dict(self.material_env())
        environment["AGENTOS_CERT_INTERNAL_CERT"] = str(invalid)
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, environment, clear=False
        ):
            with self.assertRaises(ValueError) as raised:
                self.module.configure_control_plane_tls(
                    self.config(True), values, directory, NODE_IP
                )
        self.assertIn("no PEM certificate", str(raised.exception))

    def _env_file(self, mode, peers=None):
        suffix = "mtls" if mode == "mtls" else "network"
        path = Path(self.directory.name) / f"env-{suffix}-{len(self._env_sequence)}.env"
        self._env_sequence.append(suffix)
        lines = [f'ADX_TLS_MODE="{mode}"']
        if peers is not None:
            payload = json.dumps(peers, separators=(",", ":"))
            lines.append("ADX_TLS_PEERS=" + json.dumps(payload))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def _assert_no_tls_env(self, env):
        for key in env:
            self.assertFalse(key.startswith("ADX_DATA_PLANE_INGRESS_NODE_TLS_"), key)
            self.assertFalse(key.startswith("ADX_DATA_PLANE_RELAY_TLS_"), key)
            self.assertNotEqual(key, "ADX_DATA_PLANE_RELAY_MTLS_CLIENT_CA")

    def test_node_default_config_strips_tls_env_in_network_mode(self):
        environment = self._env_file("network")
        output = Path(self.directory.name) / "node-network.yaml"
        self.module.write_default_config(output, "node", environment=environment)
        config = self.module.read_yaml(output)
        adxlet = config["service_overrides"]["adxlet"]
        self.assertEqual(adxlet["config"]["tls"], {"mode": "network", "peers": {}})
        self._assert_no_tls_env(adxlet["env"])

    def test_node_default_config_keeps_tls_peers_in_mtls_mode(self):
        peers = {"node:node-1": "/tmp/node-1.der"}
        environment = self._env_file("mtls", peers)
        output = Path(self.directory.name) / "node-mtls.yaml"
        self.module.write_default_config(output, "node", environment=environment)
        config = self.module.read_yaml(output)
        adxlet = config["service_overrides"]["adxlet"]
        self.assertEqual(adxlet["config"]["tls"]["peers"], peers)
        self.assertIn("certificate", adxlet["config"]["tls"])

    def test_coordinator_default_config_strips_tls_in_network_mode(self):
        environment = self._env_file("network")
        output = Path(self.directory.name) / "coordinator-network.yaml"
        self.module.write_default_config(output, "coordinator", environment=environment)
        config = self.module.read_yaml(output)
        coordinator = next(
            item["config"] for item in config["services"] if item["role"] == "coordinator"
        )
        self.assertEqual(coordinator["tls"], {"mode": "network", "peers": {}})

    def test_prepare_resolves_workspace_tls_before_building_application_settings(self):
        for backend, strict in (("afs", True), ("", True), (None, True), ("afs", False), ("autofs-nfs", True)):
            with self.subTest(backend=backend, strict=strict), tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / "config.yaml"
                config.write_text(json.dumps(dict(self.config(strict), cluster={"master_nodes": [NODE_IP]})))
                env = dict(self.material_env(), AGENTOS_STORAGE_BACKEND=backend or "")
                context = {}

                application_settings = self.module.application_settings

                def resolve(values):
                    context.update(application_settings(values))
                    return context

                with mock.patch.dict(os.environ, env), mock.patch.object(
                    self.module, "application_settings", side_effect=resolve
                ):
                    if backend is None:
                        os.environ.pop("AGENTOS_STORAGE_BACKEND")
                    with self.assertRaisesRegex(ValueError, "client credential is missing"):
                        self.module.prepare_environment(
                            config, Path(directory) / "deployment.env", NODE_IP, "python3", directory,
                            sandbox_bridge=False,
                        )
                expected = {"cafile": str(self.ca), "certfile": str(self.cert), "keyfile": str(self.key)}
                self.assertEqual(context.get("workspace_api_tls"), expected if strict and backend != "autofs-nfs" else None)

    def test_prepare_environment_appends_agentos_root_ca_to_bundle(self):
        # The business CA bundle is the single SSL_CERT_FILE shared by platform
        # processes and ADX sandboxes: strict mode must append the agentos root
        # CA so internal HTTPS endpoints verify. Plain-http deployments keep
        # the system trust store untouched.
        import sys

        sandbox_cidr = str(ipaddress.IPv4Network(BRIDGE_IP + "/16", strict=False))
        for strict in (True, False):
            with self.subTest(strict=strict), tempfile.TemporaryDirectory() as directory:
                directory = Path(directory)
                config = directory / "config.yaml"
                config.write_text(json.dumps(dict(self.config(strict), cluster={"master_nodes": [NODE_IP]})))
                system = directory / "system-ca.pem"
                system.write_text("# public roots\n", encoding="utf-8")
                bundle = directory / "adx-ca-bundle.pem"
                token = directory / "token"
                token.write_text("secret\n", encoding="utf-8")
                rootfs = directory / "rootfs.img"
                rootfs.write_bytes(b"rootfs")
                ingress = f"http://{NODE_IP}:8080"
                settings = {
                    "token_file": str(token),
                    "ca_file": str(bundle),
                    "ingress_url": ingress,
                    "runtime": {"agent_runtime": "runsc", "tool_runtime": "runsc",
                                "runtime_control": {"key_file": str(directory / "rc.key")}},
                    "network": {},
                }
                if strict:
                    env = dict(self.material_env())
                else:
                    env = {name: "" for name in
                           ("AGENTOS_CERT_CA", "AGENTOS_CERT_COMMON_CERT", "AGENTOS_CERT_COMMON_KEY")}
                    env["AGENTOS_CERT_RUNTIME_DIR"] = str(directory / "absent-certs")
                env.update(ADX_CONFIG_DIR=str(directory), ADX_RUNTIME_ROOTFS=str(rootfs),
                           ADX_CA_BUNDLE_FILE=str(bundle))
                fake_images = types.SimpleNamespace(prepare_registry=lambda settings: {"images": {}})
                fake_spec = types.SimpleNamespace(
                    loader=types.SimpleNamespace(exec_module=lambda module: None))
                with mock.patch.dict(os.environ, env, clear=False), \
                     mock.patch.object(self.module, "application_settings", return_value=settings), \
                     mock.patch.object(self.module, "deployment_node_context",
                                       return_value={"bridge_ip": BRIDGE_IP, "sandbox_cidr": sandbox_cidr}), \
                     mock.patch.object(self.module, "node_ingress_bindings",
                                       return_value=([], ingress)), \
                     mock.patch.object(self.module, "prepare_runtime_control_key"), \
                     mock.patch.object(self.module, "configure_redis"), \
                     mock.patch.object(self.module, "system_ca_file", return_value=system), \
                     mock.patch("importlib.util.spec_from_file_location", return_value=fake_spec), \
                     mock.patch("importlib.util.module_from_spec", return_value=fake_images):
                    prepared = self.module.prepare_environment(
                        config, directory / "deployment.env", NODE_IP, sys.executable, directory,
                        sandbox_bridge=False,
                    )
                self.assertIs(prepared, settings)
                text = bundle.read_text(encoding="utf-8")
                self.assertIn("# public roots", text)
                if strict:
                    self.assertEqual(text.count("-----BEGIN CERTIFICATE-----"), 1)
                    self.assertIn(self.ca.read_text(encoding="utf-8").strip(), text)
                else:
                    self.assertNotIn("-----BEGIN CERTIFICATE", text)

    def test_workspace_affinity_and_inventory_follow_afs_tls(self):
        application = self.module.application_module()
        for backend, mode, scheme in (
            ("afs", "mtls", "https"),
            ("afs", "network", "http"),
            ("autofs-nfs", "mtls", "http"),
        ):
            values = {
                "ADX_CONFIG_DIR": self.directory.name,
                "ADX_TLS_MODE": mode,
                "AGENTOS_STORAGE_BACKEND": backend,
                "ADX_TLS_CA": str(self.ca),
                "ADX_TLS_CERT": str(self.cert),
                "ADX_TLS_KEY": str(self.key),
            }
            environment = Path(self.directory.name) / "deployment.env"
            self.module.write_environment(environment, values)
            settings = application.load_settings(bindings=environment)
            output = Path(self.directory.name) / "ingress.yaml"
            self.module.write_ingress_config(output, environment)
            default = Path(self.directory.name) / "default-ingress.yaml"
            self.module.write_default_config(default, "ingress", environment)
            for path in (output, default):
                api = self.module.read_yaml(path)["service_overrides"]["apiserver"]["config"]
                self.assertEqual(api["workspace_affinity"]["endpoints"], [f"{scheme}://127.0.0.1:18889"])
            settings["workspace_root"] = self.directory.name
            with mock.patch("http.client.HTTPConnection") as plain, mock.patch("http.client.HTTPSConnection") as secure:
                expected, other = (secure, plain) if scheme == "https" else (plain, secure)
                response = expected.return_value.getresponse.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = b'[{"owner":"alice"}]'
                paths = application.migration_module().configuration_paths(settings)
                expected.return_value.request.assert_called_once_with("GET", "/v1/workspaces")
                other.assert_not_called()
                self.assertIn(Path(self.directory.name) / "alice/.jiuwenswarm/config/config.yaml", paths)

    def test_legacy_bindings_without_storage_backend_keep_http_workspace_api(self):
        application = self.module.application_module()
        environment = Path(self.directory.name) / "legacy.env"
        self.module.write_environment(environment, {
            "ADX_TLS_MODE": "mtls", "ADX_TLS_CA": str(self.ca),
            "ADX_TLS_CERT": str(self.cert), "ADX_TLS_KEY": str(self.key),
        })
        for backend in (None, "afs"):
            with self.subTest(backend=backend), mock.patch.dict(os.environ):
                if backend is None:
                    os.environ.pop("AGENTOS_STORAGE_BACKEND", None)
                else:
                    os.environ["AGENTOS_STORAGE_BACKEND"] = backend
                settings = application.load_settings(bindings=environment)
                self.assertNotIn("workspace_api_tls", settings)

    def test_inventory_authentication_errors_abort_but_service_startup_can_wait(self):
        migration = self.module.application_module().migration_module()
        settings = {
            "profile": "agentos", "workspace_root": str(Path(self.directory.name) / "empty"),
            "workspace_api_tls": {"cafile": str(self.ca), "certfile": str(self.cert), "keyfile": str(self.key)},
        }
        with mock.patch("http.client.HTTPSConnection") as secure, mock.patch("http.client.HTTPConnection") as plain:
            connection = secure.return_value
            for status in (401, 403):
                connection.getresponse.return_value.__enter__.return_value.status = status
                with self.assertRaisesRegex(RuntimeError, str(status)):
                    migration.configuration_paths(settings)
            connection.request.side_effect = ssl.SSLCertVerificationError("untrusted issuer")
            with self.assertRaises(ssl.SSLError):
                migration.configuration_paths(settings)
            connection.request.side_effect = ConnectionRefusedError()
            self.assertEqual(migration.configuration_paths(settings), [])
            plain.assert_not_called()

    def test_ingress_config_strips_tls_env_in_network_mode(self):
        environment = self._env_file("network")
        output = Path(self.directory.name) / "ingress-network.yaml"
        with mock.patch.object(self.module, "load_settings", return_value={"runtime": {}}):
            self.module.write_ingress_config(output, environment)
        config = self.module.read_yaml(output)
        apiserver = config["service_overrides"]["apiserver"]["config"]
        self.assertNotIn("tls", apiserver)
        self.assertNotIn("internal_security", apiserver)
        self.assertEqual(
            config["service_overrides"]["ingress"]["config"]["tls"],
            {"mode": "network"},
        )
        env = config["service_overrides"]["ingress"]["env"]
        # 设计不做 ACL；对外 8443 需允许跨机 SDK/adxadmin，不能收窄全局白名单。
        self.assertEqual(env["ADX_DATA_PLANE_INGRESS_ALLOWED_CLIENT_CIDRS"], "0.0.0.0/0")
        self.assertNotIn("ADX_DATA_PLANE_INGRESS_TLS_CERT", env)
        self.assertNotIn("ADX_DATA_PLANE_INGRESS_TLS_KEY", env)
        self._assert_no_tls_env(env)

    def test_runsc_node_config_strips_tls_env_in_network_mode(self):
        environment = Path(self.directory.name) / "env-runsc-network.env"
        environment.write_text(
            'ADX_TLS_MODE="network"\nADX_PACKAGE_DIR="/tmp/package"\nADX_NODE_ID="node-1"\n',
            encoding="utf-8",
        )
        output = Path(self.directory.name) / "runsc-node-network.yaml"
        context = {
            "bridge_ip": BRIDGE_IP,
            "runtime_control_port": 19503,
            "runtime_control_url": f"http://{BRIDGE_IP}:19503",
        }
        with mock.patch.object(
            self.module, "load_settings", return_value={"runtime": {}, "network": {}}
        ), mock.patch.object(
            self.module, "deployment_node_context", return_value=context
        ):
            self.module.write_runsc_node_config(
                output, Path("/run/sandboxd/sandboxd.sock"), environment
            )
        config = self.module.read_yaml(output)
        adxlet = config["service_overrides"]["adxlet"]
        self.assertEqual(adxlet["config"]["tls"], {"mode": "network"})
        self._assert_no_tls_env(adxlet["env"])

    def _serve_once(self, certificate, key):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(certificate), str(key))
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)

        def run():
            try:
                connection, _ = listener.accept()
                with context.wrap_socket(connection, server_side=True) as secured:
                    secured.recv(1)
            except OSError:
                pass
            finally:
                listener.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return listener.getsockname()[1], thread

    def test_ingress_certificate_loaded_accepts_served_certificate(self):
        combined = Path(self.directory.name) / "ingress-public.pem"
        combined.write_bytes(self.cert.read_bytes() + self.ca.read_bytes())
        port, thread = self._serve_once(self.cert, self.key)
        environment = {
            "ADX_INGRESS_LISTENERS": json.dumps(
                [{"listen": f"127.0.0.1:{port}", "tls": True}]
            ),
            "ADX_DATA_PLANE_INGRESS_TLS_CERT": str(combined),
        }
        with mock.patch.dict(os.environ, environment, clear=False):
            self.assertTrue(
                self.module.ingress_certificate_loaded(
                    Path(self.directory.name), "127.0.0.1", port=port, timeout=2
                )
            )
        thread.join(timeout=2)

    def test_ingress_certificate_loaded_rejects_foreign_certificate(self):
        combined = Path(self.directory.name) / "ingress-public.pem"
        combined.write_bytes(self.cert.read_bytes() + self.ca.read_bytes())
        port, thread = self._serve_once(self.ca, Path(self.directory.name) / "ca.key")
        environment = {
            "ADX_INGRESS_LISTENERS": json.dumps(
                [{"listen": f"127.0.0.1:{port}", "tls": True}]
            ),
            "ADX_DATA_PLANE_INGRESS_TLS_CERT": str(combined),
        }
        with mock.patch.dict(os.environ, environment, clear=False):
            self.assertFalse(
                self.module.ingress_certificate_loaded(
                    Path(self.directory.name), "127.0.0.1", port=port, timeout=2
                )
            )
        thread.join(timeout=2)

if __name__ == "__main__":
    unittest.main()
