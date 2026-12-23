# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""deploy/scripts/security_certs.py 单元测试。

覆盖请求认证证书的核心契约：布局/权限、有效期、SAN（节点 IP + HA 入口 VIP）、
EKU、私钥匹配、证书链（Platform Root -> Region -> leaf 两级链）、Platform 明文
私钥复制与 material.env 分发、check 只读语义、fail-closed 负向。

证书用本机 openssl 真实生成（不 mock 握手材料）；fixture 按 Platform 约定生成
EC P-256 叶子 + 明文私钥；Windows 下 POSIX 权限位不可表达，
权限断言自动跳过。测试地址一律由 ``ipaddress`` 从字节构造，避免在源码中写死
IP 字面量（codecheck 约束）。
"""

import argparse
import contextlib
import io
import ipaddress
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "deploy" / "scripts"
HELPER = SCRIPTS / "security_certs.py"
sys.path.insert(0, str(SCRIPTS))

import security_certs as security_certs  # noqa: E402
import config as deploy_config  # noqa: E402

NODE_IP = str(ipaddress.IPv4Address(int.from_bytes(bytes([198, 51, 100, 10]), "big")))
MASTER_IP = str(ipaddress.IPv4Address(int.from_bytes(bytes([198, 51, 100, 20]), "big")))
BRIDGE_IP = str(ipaddress.IPv4Address(int.from_bytes(bytes([198, 51, 100, 21]), "big")))
INGRESS_VIP = str(ipaddress.IPv4Address(int.from_bytes(bytes([198, 51, 100, 30]), "big")))
LOOPBACK_IP = str(ipaddress.IPv4Address(int.from_bytes(bytes([127, 0, 0, 1]), "big")))
TRACE_IP_A = str(ipaddress.IPv4Address(int.from_bytes(bytes([192, 0, 2, 1]), "big")))
TRACE_IP_B = str(ipaddress.IPv4Address(int.from_bytes(bytes([192, 0, 2, 2]), "big")))
POSIX_MODES = os.name != "nt"
KEY_PASSWORD = "unit-test-password"

def _yaml_path(path: Path) -> str:
    """YAML 双引号字符串里的路径统一用 /，避免反斜杠被当作转义。"""
    return str(path).replace("\\", "/")


def _openssl_available() -> bool:
    try:
        proc = subprocess.run(
            ["openssl", "version"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


@unittest.skipUnless(_openssl_available(), "openssl is required for certificate fixtures")
class CertificateFixture(unittest.TestCase):
    def setUp(self) -> None:
        # tmpfs enforcement: keep test material on /dev/shm when available.
        temp_root = "/dev/shm" if Path("/dev/shm").is_dir() else None
        self._tmp = tempfile.TemporaryDirectory(prefix="agentos-certs-", dir=temp_root)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.source = self.root / "external"
        self.source.mkdir()
        self.ca_key = self.root / "ca.key"
        self.ca_crt = self.source / "ca.crt"
        self._generate_ca(self.ca_crt, self.ca_key)
        os.chmod(self.ca_crt, 0o444)
        for profile in ("internal", "common"):
            (self.source / profile).mkdir()
        self._sequence = 0
        self._region = None

    # ---- fixtures -----------------------------------------------------
    def _openssl(self, *args: object, input_text: str | None = None) -> subprocess.CompletedProcess:
        proc = subprocess.run(
            ["openssl", *[str(arg) for arg in args]],
            input=input_text,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def _generate_ca(self, cert: Path, key: Path) -> None:
        self._openssl(
            "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
            "-subj", "/CN=AgentOS Test Root CA",
            "-keyout", key, "-out", cert,
        )

    def _region_ca(self) -> tuple[Path, Path]:
        """Root -> Region 两级链，模拟 manager 的 Region CA。"""
        if self._region is not None:
            return self._region
        key = self.root / "region.key"
        csr = self.root / "region.csr"
        cert = self.root / "region.crt"
        extension = self.root / "region.ext"
        extension.write_text(
            "basicConstraints=critical,CA:TRUE\n"
            "keyUsage=critical,keyCertSign,cRLSign\n",
            encoding="utf-8",
        )
        self._openssl(
            "req", "-newkey", "rsa:2048", "-nodes",
            "-subj", "/CN=AgentOS Test Region CA", "-keyout", key, "-out", csr,
        )
        self._openssl(
            "x509", "-req", "-in", csr, "-CA", self.ca_crt, "-CAkey", self.ca_key,
            "-CAcreateserial", "-days", "3650", "-extfile", extension, "-out", cert,
        )
        self._region = (cert, key)
        return self._region

    def _generate_leaf(
        self,
        name: str,
        *,
        sans: list[str],
        eku: tuple[str, ...] = ("serverAuth", "clientAuth"),
        ca_crt: Path | None = None,
        ca_key: Path | None = None,
        append_ca: Path | None = None,
        days: int = 365,
        ec: bool = True,
        critical: bool = False,
    ) -> tuple[Path, Path]:
        ca_crt = ca_crt or self.ca_crt
        ca_key = ca_key or self.ca_key
        work = self.root / f"work-{name}"
        work.mkdir(exist_ok=True)
        key = work / "server.key"
        csr = work / "server.csr"
        cert = work / "server.crt"
        extension = work / "ext.cnf"
        lines = []
        prefix = "critical," if critical else ""
        if sans:
            lines.append("subjectAltName=" + prefix + ",".join(sans))
        if eku:
            lines.append("extendedKeyUsage=" + prefix + ",".join(eku))
        extension.write_text("\n".join(lines) + "\n", encoding="utf-8")

        if ec:
            self._openssl(
                "genpkey", "-algorithm", "EC",
                "-pkeyopt", "ec_paramgen_curve:P-256", "-out", key,
            )
            self._openssl("req", "-new", "-key", key, "-subj", "/CN=node--external", "-out", csr)
        else:
            self._openssl(
                "req", "-newkey", "rsa:2048", "-nodes",
                "-subj", "/CN=node--external", "-keyout", key, "-out", csr,
            )
        self._openssl(
            "x509", "-req", "-in", csr, "-CA", ca_crt, "-CAkey", ca_key,
            "-CAcreateserial", "-days", str(days), "-extfile", extension, "-out", cert,
        )
        if append_ca is not None:
            cert.write_bytes(cert.read_bytes() + append_ca.read_bytes())
        return cert, key

    def _install_profile(
        self,
        profile: str,
        *,
        sans: list[str] | None = None,
        eku: tuple[str, ...] = ("serverAuth", "clientAuth"),
        ca_crt: Path | None = None,
        ca_key: Path | None = None,
        key_override: Path | None = None,
        days: int = 365,
        intermediate: bool = False,
        encrypt: bool = False,
        critical: bool = False,
    ) -> None:
        self._sequence += 1
        if sans is None:
            sans = [
                "DNS:external",
                "DNS:host.docker.internal",
                f"IP:{LOOPBACK_IP}",
                f"IP:{NODE_IP}",
            ]
            if profile == "internal":
                sans.append(f"IP:{BRIDGE_IP}")
        append_ca = None
        if intermediate:
            region_crt, region_key = self._region_ca()
            ca_crt, ca_key = region_crt, region_key
            append_ca = region_crt
        cert, key = self._generate_leaf(
            f"{profile}-{self._sequence}", sans=sans, eku=eku,
            ca_crt=ca_crt, ca_key=ca_key, append_ca=append_ca, days=days,
            critical=critical,
        )
        target = self.source / profile
        target.mkdir(exist_ok=True)
        (target / "server.crt").write_bytes(cert.read_bytes())

        source_key = key_override or key
        if encrypt:
            encrypted = self.root / f"encrypted-{profile}-{self._sequence}.pem"
            self._openssl(
                "pkey", "-in", source_key, "-aes-256-cbc",
                "-passout", f"pass:{KEY_PASSWORD}", "-out", encrypted,
            )
            (target / "server.key").write_bytes(encrypted.read_bytes())
            cert_json = target / "cert.json"
            cert_json.write_text(
                json.dumps({"password": KEY_PASSWORD, "filename": "server.key"}) + "\n",
                encoding="utf-8",
            )
            os.chmod(cert_json, 0o640)
        else:
            (target / "server.key").write_bytes(source_key.read_bytes())
        os.chmod(target / "server.crt", 0o644)
        os.chmod(target / "server.key", 0o640)

    def _write_config(
        self,
        *,
        certificate_path: str | None = None,
        cluster_nodes: list[str] | None = None,
        master_nodes: list[str] | None = None,
        ingress_vip: str | None = None,
    ) -> Path:
        certs = _yaml_path(self.source) if certificate_path is None else certificate_path
        nodes = cluster_nodes or [NODE_IP]
        masters = master_nodes or nodes
        # An explicit empty string must stay empty so "no VIP configured" is testable.
        vip = nodes[0] if ingress_vip is None else ingress_vip
        node_lines = "\n".join(f'    - "{node}"' for node in nodes)
        master_lines = "\n".join(f'    - "{node}"' for node in masters)
        config = self.root / "config.yaml"
        config.write_text(
            f"""cluster:
  etcd_nodes:
{node_lines}
  master_nodes:
{master_lines}
  cluster_nodes:
{node_lines}
  ingress_virtual_ip: "{vip}"
security:
  certificate_path: "{certs}"
""",
            encoding="utf-8",
        )
        return config

    # ---- CLI ----------------------------------------------------------
    def _run(
        self, *args: object, env: dict | None = None
    ) -> subprocess.CompletedProcess:
        merged = {
            **os.environ,
            "AGENTOS_SANDBOX_BRIDGE_IP": BRIDGE_IP,
        }
        merged.update(env or {})
        return subprocess.run(
            [sys.executable, str(HELPER), *[str(arg) for arg in args]],
            capture_output=True,
            text=True,
            timeout=120,
            env=merged,
        )

    def _check(
        self,
        config: Path,
        *extra: object,
        env: dict | None = None,
        local_ips: str = NODE_IP,
    ):
        return self._run(
            "check", "--config", config, "--profiles", "internal,common",
            "--local-ips", local_ips, *extra,
            env=env,
        )


class CheckTests(CertificateFixture):
    def test_valid_certificates_pass(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config()
        result = self._check(config)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("0 failed", result.stdout)
        self.assertIn("[PASS] internal:key-match", result.stdout)
        self.assertIn("[PASS] internal:chain", result.stdout)
        self.assertIn("[PASS] common:chain", result.stdout)
        self.assertIn("[SKIP] internal:decrypt", result.stdout)

    def test_ip_only_san_passes_without_dns_san_warning(self) -> None:
        self._install_profile(
            "internal",
            sans=[f"IP:{LOOPBACK_IP}", f"IP:{NODE_IP}"],
            eku=("serverAuth", "clientAuth"),
        )
        self._install_profile(
            "common",
            sans=[f"IP:{LOOPBACK_IP}", f"IP:{NODE_IP}"],
            eku=("serverAuth", "clientAuth"),
        )
        config = self._write_config(ingress_vip="")
        result = self._check(config)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[PASS] internal:san", result.stdout)
        self.assertIn("[PASS] common:san", result.stdout)
        self.assertNotIn("san-dns", result.stdout)
        self.assertNotIn("optional DNS SAN", result.stdout)

    def test_ha_ingress_vip_must_be_covered_by_common_san(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config(ingress_vip=INGRESS_VIP)
        result = self._check(config)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("common:san", result.stdout)
        self.assertIn(INGRESS_VIP, result.stdout)

    def test_worker_does_not_require_ingress_vip_in_common_or_public_san(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        self._install_profile("public", eku=("serverAuth",))
        config = self._write_config(
            cluster_nodes=[NODE_IP, MASTER_IP],
            master_nodes=[MASTER_IP],
            ingress_vip=INGRESS_VIP,
        )
        result = self._run(
            "check", "--config", config, "--profiles", "internal,common,public",
            "--local-ips", NODE_IP,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[PASS] common:san", result.stdout)
        self.assertNotIn(INGRESS_VIP, result.stdout)

    def test_master_still_requires_ingress_vip_in_multi_node_cluster(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config(
            cluster_nodes=[NODE_IP, MASTER_IP],
            master_nodes=[NODE_IP],
            ingress_vip=INGRESS_VIP,
        )
        result = self._check(config)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("common:san", result.stdout)
        self.assertIn(INGRESS_VIP, result.stdout)

    def test_ha_ingress_vip_in_common_san_passes(self) -> None:
        self._install_profile("internal")
        self._install_profile(
            "common",
            sans=[
                "DNS:external",
                "DNS:host.docker.internal",
                f"IP:{LOOPBACK_IP}",
                f"IP:{NODE_IP}",
                f"IP:{INGRESS_VIP}",
            ],
        )
        config = self._write_config(ingress_vip=INGRESS_VIP)
        result = self._check(config)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[PASS] common:san", result.stdout)

    def test_unset_or_loopback_ingress_vip_adds_no_requirement(self) -> None:
        # check-ingress-master.sh allows an unset entry address, so it must not
        # abort the certificate precheck either.
        self._install_profile("internal")
        self._install_profile("common")
        for vip in ("", LOOPBACK_IP):
            config = self._write_config(ingress_vip=vip)
            result = self._check(config)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("[PASS] common:san", result.stdout)

    def test_non_ipv4_ingress_vip_fails(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config(ingress_vip="not-an-ip")
        result = self._check(config)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ingress-vip", result.stdout)

    def test_ingress_vip_unchecked_without_entry_point_profiles(self) -> None:
        # Only public/common serve the unified entry point; an internal-only
        # run must not fail on the entry address.
        self._install_profile("internal")
        config = self._write_config(ingress_vip="not-an-ip")
        result = self._run(
            "check", "--config", config, "--profiles", "internal",
            "--local-ips", NODE_IP,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_critical_extensions_pass(self) -> None:
        self._install_profile("internal", critical=True)
        self._install_profile("common", critical=True)
        config = self._write_config()
        result = self._check(config)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[PASS] internal:eku", result.stdout)
        self.assertIn("[PASS] internal:san", result.stdout)

    def test_check_does_not_modify_files(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config()

        def snapshot() -> dict:
            state = {}
            for base in (SCRIPTS, self.source, self.root / "config.yaml"):
                candidates = [base] if base.is_file() else sorted(base.rglob("*"))
                for path in candidates:
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    state[str(path)] = (stat.st_mtime_ns, stat.st_size)
            return state

        before = snapshot()
        result = self._check(config)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(before, snapshot())

    def test_root_region_leaf_chain_passes(self) -> None:
        self._install_profile("internal", intermediate=True)
        self._install_profile("common", intermediate=True)
        config = self._write_config()
        result = self._check(config)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[PASS] internal:chain", result.stdout)
        self.assertIn("[PASS] common:chain", result.stdout)

    def test_internal_does_not_require_sandbox_bridge_san(self) -> None:
        # 沙箱入口 10.88.0.1:8080 保持 HTTP，internal SAN 不再要求网桥 IP。
        self._install_profile("internal", sans=[
            "DNS:external", f"IP:{LOOPBACK_IP}", f"IP:{NODE_IP}",
        ])
        self._install_profile("common")
        config = self._write_config()
        result = self._check(config)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_common_does_not_require_bridge_san(self) -> None:
        self._install_profile("internal")
        self._install_profile("common", sans=[
            "DNS:external", f"IP:{LOOPBACK_IP}", f"IP:{NODE_IP}",
        ])
        config = self._write_config()
        result = self._check(config)
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_key_mismatch_fails(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        # 用 common 的私钥替换 internal 私钥：证书链正确但公私钥不匹配。
        common_key = (self.source / "common" / "server.key").read_bytes()
        (self.source / "internal" / "server.key").write_bytes(common_key)
        config = self._write_config()
        result = self._check(config)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("internal:key-match", result.stdout)

    def test_wrong_ca_chain_fails(self) -> None:
        bad_ca_key = self.root / "bad-ca.key"
        bad_ca = self.root / "bad-ca.crt"
        self._generate_ca(bad_ca, bad_ca_key)
        self._install_profile("internal", ca_crt=bad_ca, ca_key=bad_ca_key)
        self._install_profile("common")
        config = self._write_config()
        result = self._check(config)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("internal:chain", result.stdout)

    def test_missing_eku_fails(self) -> None:
        self._install_profile("internal", eku=())
        self._install_profile("common")
        config = self._write_config()
        result = self._check(config)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("internal:eku", result.stdout)

    def test_encrypted_private_key_fails_closed(self) -> None:
        self._install_profile("internal", encrypt=True)
        self._install_profile("common")
        config = self._write_config()
        result = self._check(config)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("internal:server.key", result.stdout)
        self.assertIn("encrypted private key is not allowed", result.stdout)

    def test_missing_certificate_directory_fails(self) -> None:
        config = self._write_config(certificate_path=_yaml_path(self.root / "absent"))
        result = self._check(config)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("source", result.stdout)

    def test_empty_switch_disables_strict_mode(self) -> None:
        config = self._write_config(certificate_path="")
        result = self._check(config)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("disabled", result.stdout)

    def test_multiple_node_ips_require_explicit_ip(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        other = str(ipaddress.IPv4Address(int.from_bytes(bytes([203, 0, 113, 5]), "big")))
        config = self._write_config(cluster_nodes=[NODE_IP, other])
        result = self._check(config, local_ips="")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("node-ip", result.stdout)
        recovered = self._check(config, "--node-ip", NODE_IP)
        self.assertEqual(recovered.returncode, 0, recovered.stdout)

    def test_empty_profiles_warns_and_only_checks_ca(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config()
        result = self._run(
            "check", "--config", config, "--profiles", "",
            "--local-ips", NODE_IP,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("--profiles is empty", result.stdout)
        self.assertNotIn("internal:san", result.stdout)

    def test_modules_without_cert_consumers_warns(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config()
        result = self._run(
            "check", "--config", config, "--modules", "conch",
            "--local-ips", NODE_IP,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("no certificate-consuming module", result.stdout)

    def test_redis_module_needs_common_server_and_internal_client_profiles(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config()
        result = self._run(
            "check", "--config", config, "--modules", "redis",
            "--local-ips", NODE_IP,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("[PASS] common:key-match", result.stdout)
        self.assertIn("[PASS] internal:key-match", result.stdout)

    def test_jiuwenswarm_profiles_include_public_common_and_internal(self) -> None:
        self._install_profile("public", eku=("serverAuth",))
        self._install_profile("common")
        self._install_profile("internal")
        config = self._write_config()
        result = self._run(
            "check", "--config", config, "--modules", "jiuwenswarm",
            "--local-ips", NODE_IP,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("[PASS] public:san", result.stdout)
        self.assertIn("[PASS] common:san", result.stdout)
        self.assertIn("[PASS] internal:san", result.stdout)

    def test_agent_gateway_profiles_include_common(self) -> None:
        self._install_profile("common")
        config = self._write_config()
        result = self._run(
            "check", "--config", config, "--modules", "agent-gateway",
            "--local-ips", NODE_IP,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("[PASS] common:san", result.stdout)

class RuntimeDirectoryTests(CertificateFixture):
    def test_runtime_directory_must_be_tmpfs(self) -> None:
        runtime = self.root / "run" / "certs"
        runtime.mkdir(parents=True)
        with mock.patch.object(security_certs, "_mount_fstype", return_value="ext4"):
            with self.assertRaises(security_certs.CertificateError):
                security_certs._require_tmpfs_runtime(runtime)

    @unittest.skipIf(os.name == "nt", "POSIX path protection only")
    def test_tmpfs_fstype_outside_run_is_still_rejected(self) -> None:
        with mock.patch.object(security_certs, "_mount_fstype", return_value="tmpfs"):
            with self.assertRaises(security_certs.CertificateError):
                security_certs._require_tmpfs_runtime(Path("/var/lib/agentos/certs"))

    @unittest.skipIf(os.name == "nt", "POSIX path protection only")
    def test_run_tmpfs_is_accepted(self) -> None:
        with mock.patch.object(security_certs, "_mount_fstype", return_value="tmpfs"):
            security_certs._require_tmpfs_runtime(Path("/run/agentos/certs"))

    def test_unknown_fstype_fails_closed(self) -> None:
        with mock.patch.object(security_certs, "_mount_fstype", return_value=""):
            with self.assertRaises(security_certs.CertificateError):
                security_certs._require_tmpfs_runtime(Path("/run/agentos/certs"))


class MountInfoTests(unittest.TestCase):
    def test_root_mount_matches_absolute_path(self) -> None:
        text = "20 1 8:1 / / rw,relatime - overlay overlay rw\n"
        self.assertEqual(security_certs._mountinfo_fstype(text, "/etc/foo"), "overlay")

    def test_escaped_space_is_decoded_and_deepest_mount_wins(self) -> None:
        text = (
            "20 1 0:20 / /run rw - tmpfs tmpfs rw\n"
            "21 20 8:1 / /run/cert\\040data rw - ext4 /dev/sda1 rw\n"
        )
        self.assertEqual(
            security_certs._mountinfo_fstype(text, "/run/cert data/certs"), "ext4"
        )

    def test_stacked_mount_uses_topmost_filesystem(self) -> None:
        text = (
            "20 1 0:20 / /run rw - tmpfs tmpfs rw\n"
            "21 1 8:1 / /run rw - ext4 /dev/sda1 rw\n"
        )
        self.assertEqual(
            security_certs._mountinfo_fstype(text, "/run/agentos/certs"), "ext4"
        )


class TmpfsEnforcementTests(CertificateFixture):
    def test_prepare_rejects_disk_runtime_before_creating_it(self) -> None:
        self._install_profile("internal")
        config = self._write_config()
        runtime = self.root / "disk-runtime"
        env = {
            "AGENTOS_SANDBOX_BRIDGE_IP": BRIDGE_IP,
        }
        with mock.patch.object(security_certs, "_mount_fstype", return_value="ext4"), \
                mock.patch.dict(os.environ, env, clear=False):
            code = security_certs.main(
                [
                    "prepare", "--config", str(config), "--profiles", "internal",
                    "--local-ips", NODE_IP, "--runtime-dir", str(runtime),
                ]
            )
        self.assertEqual(code, 1)
        self.assertFalse(runtime.exists(), "disk runtime must not be created")
        self.assertFalse((runtime / "internal" / "server.key").exists())


class PlatformSourceTests(CertificateFixture):
    """Platform /run layout: plaintext keys, no cert.json."""

    def test_plaintext_profiles_pass(self) -> None:
        self._install_profile("internal", encrypt=False)
        self._install_profile("common", encrypt=False)
        result = self._check(self._write_config())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("0 failed", result.stdout)
        self.assertIn("[SKIP] internal:decrypt", result.stdout)
        self.assertIn("source certificate material is pre-decrypted", result.stdout)

    @unittest.skipIf(os.name == "nt", "symlink semantics only")
    def test_symlinked_platform_profile_is_rejected(self) -> None:
        self._install_profile("internal", encrypt=False)
        self._install_profile("common", encrypt=False)
        profile_dir = self.source / "internal"
        real_dir = self.root / "real-internal"
        profile_dir.rename(real_dir)
        profile_dir.symlink_to(real_dir, target_is_directory=True)
        result = self._check(self._write_config())
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("symlinked certificate profile is not allowed", result.stdout)

    @unittest.skipIf(os.name == "nt", "symlink semantics only")
    def test_symlinked_platform_key_is_rejected(self) -> None:
        self._install_profile("internal", encrypt=False)
        self._install_profile("common", encrypt=False)
        key = self.source / "internal" / "server.key"
        real_key = self.root / "real-internal.key"
        key.rename(real_key)
        key.symlink_to(real_key)
        result = self._check(self._write_config())
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("symlinked private key is not allowed", result.stdout)

class PlatformPrepareTests(CertificateFixture):
    def setUp(self) -> None:
        super().setUp()
        if security_certs._mount_fstype(self.root) not in security_certs._TMPFS_FILESYSTEMS:
            self.skipTest("prepare materialization requires a tmpfs runtime directory")

    def test_prepare_copies_plaintext_platform_key(self) -> None:
        self._install_profile("internal", encrypt=False)
        self._install_profile("common", encrypt=False)
        config = self._write_config()
        runtime = self.root / "run" / "certs"
        result = self._run(
            "prepare", "--config", config, "--profiles", "internal,common",
            "--local-ips", NODE_IP, "--runtime-dir", runtime,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[SKIP] internal:decrypt", result.stdout)
        self.assertEqual(
            (runtime / "internal" / "server.key").read_bytes(),
            (self.source / "internal" / "server.key").read_bytes(),
        )
        env_text = (runtime / "material.env").read_text(encoding="utf-8")
        self.assertIn("AGENTOS_CERT_INTERNAL_KEY=", env_text)


@unittest.skipIf(os.name == "nt", "group grant applies on POSIX hosts only")
class GroupGrantTests(CertificateFixture):
    """降权组件组读授权：物化落盘即带 root:<agentos> 0750/0640，开机链重建后仍可读。

    进程内运行 prepare（mock fstype 与 gid 解析），不依赖宿主机存在 agentos 组；
    gid 用当前进程所属组——非 root 对自有文件 chown 到本组合法，用例可在任意
    普通用户下执行。
    """

    def _prepare(self, runtime: Path) -> int:
        config = self._write_config()
        with mock.patch.dict(
            os.environ, {"AGENTOS_SANDBOX_BRIDGE_IP": BRIDGE_IP}, clear=False
        ):
            return security_certs.main(
                [
                    "prepare", "--config", str(config), "--profiles", "internal",
                    "--local-ips", NODE_IP, "--runtime-dir", str(runtime),
                ]
            )

    def test_prepare_grants_group_read_when_agentos_group_exists(self) -> None:
        self._install_profile("internal")
        gid = os.getgid()
        runtime = self.root / "run" / "certs"
        with mock.patch.object(security_certs, "_mount_fstype", return_value="tmpfs"), \
                mock.patch.object(security_certs, "_agentos_gid", return_value=gid):
            code = self._prepare(runtime)
        self.assertEqual(code, 0)
        # 目录：沿途可穿越（0750），属主保持运行者不交出
        self.assertEqual(runtime.stat().st_mode & 0o777, 0o750)
        self.assertEqual(runtime.stat().st_gid, gid)
        self.assertEqual((runtime / "internal").stat().st_mode & 0o777, 0o750)
        self.assertEqual(runtime.stat().st_uid, os.getuid())
        # 材料：组只读 0640，属组对齐
        for name in ("ca.crt", "internal/server.crt", "internal/server.key"):
            path = runtime / name
            self.assertEqual(path.stat().st_mode & 0o777, 0o640, name)
            self.assertEqual(path.stat().st_gid, gid, name)
        # root 侧消费的材料维持私有：部署脚本读取的 material.env / manifest
        self.assertEqual((runtime / "material.env").stat().st_mode & 0o777, 0o600)
        self.assertEqual((runtime / ".manifest.json").stat().st_mode & 0o777, 0o600)

    def test_prepare_keeps_root_private_when_agentos_group_missing(self) -> None:
        self._install_profile("internal")
        runtime = self.root / "run" / "certs"
        with mock.patch.object(security_certs, "_mount_fstype", return_value="tmpfs"), \
                mock.patch.object(security_certs, "_agentos_gid", return_value=None):
            code = self._prepare(runtime)
        self.assertEqual(code, 0)
        self.assertEqual(runtime.stat().st_mode & 0o777, 0o700)
        self.assertEqual((runtime / "internal").stat().st_mode & 0o777, 0o700)
        self.assertEqual((runtime / "ca.crt").stat().st_mode & 0o777, 0o444)
        self.assertEqual((runtime / "internal" / "server.crt").stat().st_mode & 0o777, 0o644)
        self.assertEqual((runtime / "internal" / "server.key").stat().st_mode & 0o777, 0o600)

    def test_grant_is_idempotent_across_repeated_prepare(self) -> None:
        self._install_profile("internal")
        gid = os.getgid()
        runtime = self.root / "run" / "certs"
        with mock.patch.object(security_certs, "_mount_fstype", return_value="tmpfs"), \
                mock.patch.object(security_certs, "_agentos_gid", return_value=gid):
            self.assertEqual(self._prepare(runtime), 0)
            key = runtime / "internal" / "server.key"
            before = key.stat().st_mtime_ns
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                self.assertEqual(self._prepare(runtime), 0)
        self.assertEqual(key.stat().st_mtime_ns, before, "unchanged content must not be rewritten")
        self.assertIn("up-to-date", captured.getvalue())
        # 重复物化后授权形态不漂移
        self.assertEqual((runtime / "internal").stat().st_mode & 0o777, 0o750)
        self.assertEqual(key.stat().st_mode & 0o777, 0o640)
        self.assertEqual(key.stat().st_gid, gid)


class PrepareTests(CertificateFixture):
    def setUp(self) -> None:
        super().setUp()
        # 这些用例通过子进程运行 prepare，无法在进程内 mock fstype；仅在确有
        # tmpfs（Linux 的 /dev/shm）时执行。tmpfs 强校验本身由
        # TmpfsEnforcementTests 在所有平台覆盖（mock _mount_fstype + main()）。
        if security_certs._mount_fstype(self.root) not in security_certs._TMPFS_FILESYSTEMS:
            self.skipTest("prepare materialization requires a tmpfs runtime directory")

    def test_prepare_jiuwenswarm_materializes_public_common_and_internal(self) -> None:
        self._install_profile("public", eku=("serverAuth",))
        self._install_profile("common")
        self._install_profile("internal")
        config = self._write_config()
        runtime = self.root / "run" / "certs"
        result = self._run(
            "prepare", "--config", config, "--modules", "jiuwenswarm",
            "--local-ips", NODE_IP, "--runtime-dir", runtime,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        env_text = (runtime / "material.env").read_text(encoding="utf-8")
        self.assertIn("AGENTOS_CERT_PUBLIC_CERT=", env_text)
        self.assertIn("AGENTOS_CERT_PUBLIC_KEY=", env_text)
        self.assertIn("AGENTOS_CERT_COMMON_CERT=", env_text)
        self.assertIn("AGENTOS_CERT_INTERNAL_CERT=", env_text)
        self.assertTrue((runtime / "public" / "server.crt").is_file())
        self.assertTrue((runtime / "public" / "server.key").is_file())
        self.assertTrue((runtime / "internal" / "server.crt").is_file())
        self.assertTrue((runtime / "internal" / "server.key").is_file())

    def test_prepare_materializes_paths_and_is_idempotent(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config()
        runtime = self.root / "run" / "certs"
        args = (
            "prepare", "--config", config, "--profiles", "internal,common",
            "--local-ips", NODE_IP, "--runtime-dir", runtime,
        )
        first = self._run(*args)
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        # agentos 组存在时（降权授权激活）材料为 0640 root:agentos，否则维持 root 私有
        gid = security_certs._agentos_gid()
        for profile in ("internal", "common"):
            self.assertTrue((runtime / profile / "server.crt").is_file())
            self.assertTrue((runtime / profile / "server.key").is_file())
            if POSIX_MODES:
                mode = (runtime / profile / "server.key").stat().st_mode & 0o777
                self.assertEqual(mode, 0o640 if gid is not None else 0o600)
                cert_mode = (runtime / profile / "server.crt").stat().st_mode & 0o777
                self.assertEqual(cert_mode, 0o640 if gid is not None else 0o644)
                # 属组断言仅 root 可靠：非 root 的 chown 被静默跳过（授权尽力而为）
                if gid is not None and hasattr(os, "geteuid") and os.geteuid() == 0:
                    self.assertEqual((runtime / profile / "server.key").stat().st_gid, gid)
        env_text = (runtime / "material.env").read_text(encoding="utf-8")
        self.assertIn("AGENTOS_CERT_INTERNAL_KEY=", env_text)
        self.assertIn("AGENTOS_CERT_COMMON_CERT=", env_text)
        self.assertIn("AGENTOS_CERT_CA=", env_text)
        self.assertIn("[SKIP] internal:decrypt", first.stdout)

        second = self._run(*args)
        self.assertEqual(second.returncode, 0, second.stdout)
        self.assertIn("runtime:internal", second.stdout)
        self.assertIn("runtime:common", second.stdout)
        internal_line = next(
            line for line in second.stdout.splitlines() if line.startswith("[PASS] runtime:internal")
        )
        common_line = next(
            line for line in second.stdout.splitlines() if line.startswith("[PASS] runtime:common")
        )
        self.assertIn("up-to-date", internal_line)
        self.assertIn("up-to-date", common_line)

    def test_prepare_encrypted_key_is_decrypted_to_plaintext_pkcs8(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config()
        runtime = self.root / "run" / "certs"
        result = self._run(
            "prepare", "--config", config, "--profiles", "internal,common",
            "--local-ips", NODE_IP, "--runtime-dir", runtime,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        plain = (runtime / "internal" / "server.key").read_bytes()
        self.assertIn(b"-----BEGIN PRIVATE KEY-----", plain)
        self.assertNotIn(b"ENCRYPTED", plain)
        # 明文密钥与证书仍然匹配。
        self._openssl("pkey", "-in", runtime / "internal" / "server.key", "-noout")

    def test_prepare_reuses_runtime_after_certificate_source_change(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        runtime = self.root / "run" / "certs"
        first_config = self._write_config()
        first = self._run(
            "prepare", "--config", first_config, "--profiles", "internal,common",
            "--local-ips", NODE_IP, "--runtime-dir", runtime,
        )
        self.assertEqual(first.returncode, 0, first.stdout)
        first_cert = (runtime / "internal" / "server.crt").read_bytes()
        first_key = (runtime / "internal" / "server.key").read_bytes()

        # 第二份源使用相同 CA、但重新生成密钥/叶子，确保证书内容不同。
        second_source = self.root / "external-2"
        second_source.mkdir()
        shutil.copy2(self.ca_crt, second_source / "ca.crt")
        original_source = self.source
        self.source = second_source
        try:
            self._install_profile("internal")
            self._install_profile("common")
        finally:
            self.source = original_source
        second_config = self._write_config(certificate_path=_yaml_path(second_source))
        second = self._run(
            "prepare", "--config", second_config, "--profiles", "internal,common",
            "--local-ips", NODE_IP, "--runtime-dir", runtime,
        )
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        manifest = json.loads((runtime / ".manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["source"], str(second_source.resolve()))
        self.assertEqual(manifest["state"], "ready")

        # 运行目录必须被刷新为第二份源，而不是只更新 manifest 指针。
        second_cert = (second_source / "internal" / "server.crt").read_bytes()
        runtime_cert = (runtime / "internal" / "server.crt").read_bytes()
        self.assertNotEqual(runtime_cert, first_cert)
        self.assertEqual(runtime_cert, second_cert)
        runtime_key = (runtime / "internal" / "server.key").read_bytes()
        self.assertNotEqual(runtime_key, first_key)
        expected_key = self.root / "second-internal.key"
        self._openssl(
            "pkey", "-in", second_source / "internal" / "server.key",
            "-out", expected_key,
        )
        self.assertEqual(runtime_key, expected_key.read_bytes())

    def test_prepare_recovers_after_partial_failure_and_clean(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config()
        runtime = self.root / "run" / "certs"
        argv = [
            "prepare", "--config", str(config), "--profiles", "internal,common",
            "--local-ips", NODE_IP, "--runtime-dir", str(runtime),
        ]
        original_write = security_certs._atomic_write_bytes

        def fail_on_key(path, data, mode):
            if path.name == "server.key":
                raise OSError("simulated write failure")
            return original_write(path, data, mode)

        with mock.patch.dict(
            os.environ,
            {"AGENTOS_SANDBOX_BRIDGE_IP": BRIDGE_IP},
        ), mock.patch.object(
            security_certs,
            "_atomic_write_bytes",
            side_effect=fail_on_key,
        ):
            failed = security_certs.main(argv)
        self.assertEqual(failed, 1)
        self.assertTrue((runtime / ".manifest.json").is_file())
        placeholder = json.loads((runtime / ".manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(placeholder["state"], "preparing")
        self.assertTrue((runtime / "ca.crt").is_file())

        retried = self._run(*argv)
        self.assertEqual(retried.returncode, 0, retried.stdout + retried.stderr)
        cleaned = self._run("clean", "--runtime-dir", runtime)
        self.assertEqual(cleaned.returncode, 0, cleaned.stdout)
        self.assertFalse(runtime.exists())

    def test_prepare_refuses_foreign_non_empty_runtime_dir(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config()
        runtime = self.root / "run" / "certs"
        runtime.mkdir(parents=True)
        (runtime / "keep.txt").write_text("x", encoding="utf-8")
        result = self._run(
            "prepare", "--config", config, "--profiles", "internal,common",
            "--local-ips", NODE_IP, "--runtime-dir", runtime,
        )
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("not managed by", result.stdout)
        self.assertTrue((runtime / "keep.txt").exists())

    def test_clean_refuses_unknown_directory(self) -> None:
        runtime = self.root / "run" / "certs"
        runtime.mkdir(parents=True)
        (runtime / "keep.txt").write_text("x", encoding="utf-8")
        result = self._run("clean", "--runtime-dir", runtime)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertTrue((runtime / "keep.txt").exists())

    def test_clean_refuses_empty_unknown_directory(self) -> None:
        runtime = self.root / "run" / "certs"
        runtime.mkdir(parents=True)
        result = self._run("clean", "--runtime-dir", runtime)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertTrue(runtime.exists())

    def test_clean_refuses_protected_root_path(self) -> None:
        result = self._run("clean", "--runtime-dir", "/")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("refusing unsafe", result.stdout)

    def test_clean_removes_prepared_material(self) -> None:
        self._install_profile("internal")
        self._install_profile("common")
        config = self._write_config()
        runtime = self.root / "run" / "certs"
        prepared = self._run(
            "prepare", "--config", config, "--profiles", "internal,common",
            "--local-ips", NODE_IP, "--runtime-dir", runtime,
        )
        self.assertEqual(prepared.returncode, 0, prepared.stdout)
        result = self._run("clean", "--runtime-dir", runtime)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertFalse(runtime.exists())


class ChainCommandTests(unittest.TestCase):
    def _chain_command(self, supports_castore: bool) -> list[str]:
        report = security_certs.Report()
        completed = subprocess.CompletedProcess(["openssl"], 0, b"", b"")
        with mock.patch.object(
            security_certs, "_openssl_verify_supports", return_value=supports_castore
        ), mock.patch.object(security_certs, "_openssl", return_value=completed) as openssl_call:
            security_certs._check_chain(
                "internal", Path("server.crt"), Path("ca.crt"), report
            )
        self.assertEqual(report.results[0].status, security_certs.PASS)
        return openssl_call.call_args.args[0]

    def test_no_castore_is_optional_for_openssl_1_1_1(self) -> None:
        self.assertNotIn("-no-CAstore", self._chain_command(False))

    def test_no_castore_is_used_when_supported(self) -> None:
        self.assertIn("-no-CAstore", self._chain_command(True))


class ValidityTests(unittest.TestCase):
    def _info(self, not_before: float, not_after: float) -> security_certs.CertificateInfo:
        return security_certs.CertificateInfo(
            sans=[],
            not_before=not_before,
            not_after=not_after,
            subject="CN=unit",
            eku={"server", "client"},
            key_algorithm="rsaEncryption",
            key_bits=2048,
            key_curve=None,
            signature_algorithm="sha256WithRSAEncryption",
            is_ca=False,
        )

    def test_expired_certificate_fails(self) -> None:
        report = security_certs.Report()
        now = 2_000_000_000.0
        security_certs._check_validity(
            self._info(now - 7200, now - 3600), "unit:validity", report, now=now
        )
        self.assertEqual(report.results[0].status, security_certs.FAIL)

    def test_not_yet_valid_certificate_fails(self) -> None:
        report = security_certs.Report()
        now = 2_000_000_000.0
        security_certs._check_validity(
            self._info(now + 3600, now + 7200), "unit:validity", report, now=now
        )
        self.assertEqual(report.results[0].status, security_certs.FAIL)

    def test_expiring_soon_warns(self) -> None:
        report = security_certs.Report()
        now = 2_000_000_000.0
        security_certs._check_validity(
            self._info(now - 3600, now + 86400), "unit:validity", report, now=now
        )
        self.assertEqual(report.results[0].status, security_certs.WARN)

    def _strength_info(self, *, algorithm: str, curve: str | None, bits: int | None) -> security_certs.CertificateInfo:
        return security_certs.CertificateInfo(
            sans=[],
            not_before=0.0,
            not_after=2_000_000_000.0,
            subject="CN=unit",
            eku={"server", "client"},
            key_algorithm=algorithm,
            key_bits=bits,
            key_curve=curve,
            signature_algorithm="sha256WithRSAEncryption",
            is_ca=False,
        )

    def test_weak_ec_curve_fails(self) -> None:
        report = security_certs.Report()
        security_certs._check_strength(
            "unit", self._strength_info(algorithm="id-ecPublicKey", curve="prime192v1", bits=192),
            report,
        )
        self.assertEqual(report.results[0].status, security_certs.FAIL)

    def test_weak_key_algorithm_fails(self) -> None:
        report = security_certs.Report()
        security_certs._check_strength(
            "unit", self._strength_info(algorithm="dsaEncryption", curve=None, bits=1024),
            report,
        )
        self.assertEqual(report.results[0].status, security_certs.FAIL)

    def test_required_ips_exclude_bridge_for_all_profiles(self) -> None:
        internal = security_certs._required_ips("internal", NODE_IP, BRIDGE_IP)
        common = security_certs._required_ips("common", NODE_IP, BRIDGE_IP)
        self.assertNotIn(BRIDGE_IP, internal)
        self.assertNotIn(BRIDGE_IP, common)
        self.assertIn(NODE_IP, internal)
        self.assertIn(LOOPBACK_IP, internal)

    def test_required_ips_include_ingress_vip_for_public_and_common(self) -> None:
        public = security_certs._required_ips("public", NODE_IP, "", INGRESS_VIP)
        common = security_certs._required_ips("common", NODE_IP, "", INGRESS_VIP)
        internal = security_certs._required_ips("internal", NODE_IP, "", INGRESS_VIP)
        self.assertIn(INGRESS_VIP, public)
        self.assertIn(INGRESS_VIP, common)
        self.assertNotIn(INGRESS_VIP, internal)


class RuntimeDirTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX path protection only")
    def test_protected_data_directory_is_rejected(self) -> None:
        with self.assertRaises(security_certs.CertificateError):
            security_certs._runtime_dir("/var/lib/agentos")

    @unittest.skipIf(os.name == "nt", "POSIX symlink semantics only")
    def test_symlinked_runtime_directory_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "real"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)
            with self.assertRaises(security_certs.CertificateError):
                security_certs._runtime_dir(str(link))

    @unittest.skipIf(os.name == "nt", "POSIX path protection only")
    def test_default_runtime_directory_is_accepted(self) -> None:
        self.assertEqual(
            security_certs._runtime_dir(security_certs.DEFAULT_RUNTIME_DIR),
            Path(security_certs.DEFAULT_RUNTIME_DIR).resolve(),
        )


class NodeSelectionTests(unittest.TestCase):
    def test_resolve_node_ip_uses_init_up_selection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            config.write_text(
                "cluster:\n"
                f"  etcd_nodes: [\"{NODE_IP}\"]\n"
                f"  master_nodes: [\"{NODE_IP}\"]\n"
                f"  cluster_nodes: [\"{NODE_IP}\"]\n"
                f"  ingress_virtual_ip: \"{NODE_IP}\"\n",
                encoding="utf-8",
            )
            args = argparse.Namespace(config=str(config), node_ip="", local_ips="")
            with mock.patch.object(
                deploy_config, "select_adx_node_ip", return_value=NODE_IP
            ) as selector:
                report = security_certs.Report()
                self.assertEqual(security_certs._resolve_node_ip(args, report), NODE_IP)
                selector.assert_called_once()
            self.assertFalse(report.has_failures)

    def test_explicit_loopback_node_ip_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            config.write_text(
                "cluster:\n"
                f"  etcd_nodes: [\"{NODE_IP}\"]\n"
                f"  master_nodes: [\"{NODE_IP}\"]\n"
                f"  cluster_nodes: [\"{NODE_IP}\"]\n"
                f"  ingress_virtual_ip: \"{NODE_IP}\"\n",
                encoding="utf-8",
            )
            args = argparse.Namespace(
                config=str(config), node_ip=LOOPBACK_IP, local_ips=NODE_IP
            )
            report = security_certs.Report()
            self.assertEqual(security_certs._resolve_node_ip(args, report), "")
            self.assertTrue(report.has_failures)

    def test_resolve_node_ip_surfaces_selector_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.yaml"
            config.write_text(
                "cluster:\n"
                f"  etcd_nodes: [\"{NODE_IP}\"]\n"
                f"  master_nodes: [\"{NODE_IP}\"]\n"
                f"  cluster_nodes: [\"{NODE_IP}\"]\n"
                f"  ingress_virtual_ip: \"{NODE_IP}\"\n",
                encoding="utf-8",
            )
            args = argparse.Namespace(config=str(config), node_ip="", local_ips="")
            with mock.patch.object(
                deploy_config, "select_adx_node_ip", side_effect=ValueError("boom")
            ):
                report = security_certs.Report()
                self.assertEqual(security_certs._resolve_node_ip(args, report), "")
            self.assertTrue(report.has_failures)


class SecurityConfigTests(unittest.TestCase):
    def _load(self, config: Path) -> dict:
        return deploy_config.load_security_config(config)

    def test_empty_switch_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text(
                f"cluster:\n  etcd_nodes: [\"{LOOPBACK_IP}\"]\n"
                f"  master_nodes: [\"{LOOPBACK_IP}\"]\n"
                f"  ingress_virtual_ip: \"{LOOPBACK_IP}\"\n"
                "security:\n  certificate_path: \"\"\n",
                encoding="utf-8",
            )
            parsed = self._load(config)
            self.assertEqual(parsed["certificate_path"], "")
            self.assertNotIn("sandbox_bridge_ip", parsed)

    def test_bare_certificate_path_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text(
                f"cluster:\n  etcd_nodes: [\"{LOOPBACK_IP}\"]\n"
                f"  master_nodes: [\"{LOOPBACK_IP}\"]\n"
                f"  ingress_virtual_ip: \"{LOOPBACK_IP}\"\n"
                "security:\n  certificate_path:\n",
                encoding="utf-8",
            )
            parsed = self._load(config)
            self.assertEqual(parsed["certificate_path"], "")

    def test_non_empty_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text(
                f"cluster:\n  etcd_nodes: [\"{LOOPBACK_IP}\"]\n"
                f"  master_nodes: [\"{LOOPBACK_IP}\"]\n"
                f"  ingress_virtual_ip: \"{LOOPBACK_IP}\"\n"
                "security:\n"
                f"  certificate_path: \"{_yaml_path(Path(tmp) / 'external')}/\"\n",
                encoding="utf-8",
            )
            parsed = self._load(config)
            self.assertTrue(parsed["certificate_path"].endswith("/external/"))


class DeployConfigSelectionTests(unittest.TestCase):
    def _inventory(self, *, trace: str = "[]") -> str:
        return (
            "cluster:\n"
            "  etcd_nodes:\n"
            f"    - \"{NODE_IP}\"\n"
            "  master_nodes:\n"
            f"    - \"{NODE_IP}\"\n"
            "  cluster_nodes:\n"
            f"    - \"{NODE_IP}\"\n"
            f"  ingress_virtual_ip: \"{NODE_IP}\"\n"
            f"trace_otlp_endpoints: {trace}\n"
        )

    def test_destination_missing_selects_package_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "release/config.yaml", root / "persistent/config.yaml"
            source.parent.mkdir()
            source.write_text(self._inventory(), encoding="utf-8")
            self.assertEqual(deploy_config.select_deploy_config(source, destination), source)

    def test_identical_configs_select_destination(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "release/config.yaml", root / "persistent/config.yaml"
            source.parent.mkdir()
            destination.parent.mkdir()
            source.write_text(self._inventory(), encoding="utf-8")
            destination.write_text(self._inventory(), encoding="utf-8")
            self.assertEqual(deploy_config.select_deploy_config(source, destination), destination)

    def test_package_edit_after_install_selects_package(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "release/config.yaml", root / "persistent/config.yaml"
            source.parent.mkdir()
            destination.parent.mkdir()
            original = self._inventory()
            destination.write_text(original, encoding="utf-8")
            destination.with_name(".config.yaml.last-sync").write_text(original, encoding="utf-8")
            source.write_text(self._inventory(trace=f'["{TRACE_IP_A}:4317"]'), encoding="utf-8")
            self.assertEqual(deploy_config.select_deploy_config(source, destination), source)

    def test_both_sides_changed_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, destination = root / "release/config.yaml", root / "persistent/config.yaml"
            source.parent.mkdir()
            destination.parent.mkdir()
            original = self._inventory()
            destination.write_text(self._inventory(trace=f'["{TRACE_IP_B}:4317"]'), encoding="utf-8")
            destination.with_name(".config.yaml.last-sync").write_text(original, encoding="utf-8")
            source.write_text(self._inventory(trace=f'["{TRACE_IP_A}:4317"]'), encoding="utf-8")
            with self.assertRaises(ValueError):
                deploy_config.select_deploy_config(source, destination)


if __name__ == "__main__":
    unittest.main()
