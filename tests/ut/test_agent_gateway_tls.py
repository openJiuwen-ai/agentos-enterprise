"""A2X Registry certificate mapping is fail-closed and honours explicit paths."""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "deploy" / "agent-gateway" / "module.sh"


def test_registry_bind_prefers_ingress_vip_over_node_ip(tmp_path: Path) -> None:
    network = ipaddress.IPv4Network((0xC0000200, 24))  # RFC 5737 TEST-NET-1
    node, vip = str(network[1]), str(network[2])
    config = tmp_path / ".agentos/deploy/config.yaml"
    config.parent.mkdir(parents=True)

    def bind() -> str:
        return subprocess.check_output(
            ["bash", "-c", 'source "$1"; _agentregistry_bind', "bash", MODULE.as_posix()],
            env={**os.environ, "HOME": tmp_path.as_posix(), "BIND_IP": node, "PYTHON_VERSION": "3"},
            text=True,
        ).strip()

    assert bind() == node
    config.write_text(f"cluster:\n  ingress_virtual_ip: {ipaddress.IPv4Address(0)}\n")
    assert bind() == node
    config.write_text(f"cluster:\n  ingress_virtual_ip: {vip}\n")
    assert bind() == vip


def _run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    script = r'''
set -euo pipefail
SCRIPT_DIR="${TEST_DEPLOY_DIR}"
HOME="${TEST_HOME}"
error() { echo "ERR:$*" >&2; return 1; }
warning() { echo "WARN:$*" >&2; }
source "${TEST_MODULE}"
if _agentregistry_apply_material; then
    printf 'CERT=%s\nKEY=%s\nCA=%s\n' "${A2X_REGISTRY_TLS_CERTFILE:-}" \
        "${A2X_REGISTRY_TLS_KEYFILE:-}" "${A2X_REGISTRY_TLS_CA_CERTS:-}"
    printf 'ETCD_CA=%s\nETCD_CERT=%s\nETCD_KEY=%s\n' "${A2X_REGISTRY_ETCD_TLS_CA:-}" \
        "${A2X_REGISTRY_ETCD_TLS_CERT:-}" "${A2X_REGISTRY_ETCD_TLS_KEY:-}"
else
    echo FAILED
fi
'''
    base = os.environ.copy()
    base.update({
        "TEST_MODULE": MODULE.as_posix(),
        "TEST_DEPLOY_DIR": (ROOT / "deploy").as_posix(),
        "TEST_HOME": env.pop("HOME_DIR", "/tmp"),
    })
    base.update(env)
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=base)


def test_common_profile_maps_registry_and_etcd_client_tls() -> None:
    result = _run({
        "A2X_REGISTRY_TLS_ENABLED": "1",
        "AGENTOS_CERT_COMMON_CERT": "/run/agentos/certs/common/server.crt",
        "AGENTOS_CERT_COMMON_KEY": "/run/agentos/certs/common/server.key",
        "AGENTOS_CERT_CA": "/run/agentos/certs/ca.crt",
    })
    assert result.returncode == 0, result.stderr
    assert "CERT=/run/agentos/certs/common/server.crt" in result.stdout
    assert "KEY=/run/agentos/certs/common/server.key" in result.stdout
    assert "CA=/run/agentos/certs/ca.crt" in result.stdout
    assert "ETCD_CA=/run/agentos/certs/ca.crt" in result.stdout
    assert "ETCD_CERT=/run/agentos/certs/common/server.crt" in result.stdout


def test_explicit_registry_paths_do_not_require_common_material() -> None:
    result = _run({
        "A2X_REGISTRY_TLS_ENABLED": "1",
        "A2X_REGISTRY_TLS_CERTFILE": "/custom/server.crt",
        "A2X_REGISTRY_TLS_KEYFILE": "/custom/server.key",
        "A2X_REGISTRY_TLS_CA_CERTS": "/custom/ca.crt",
    })
    assert result.returncode == 0, result.stderr
    assert "CERT=/custom/server.crt" in result.stdout
    assert "CA=/custom/ca.crt" in result.stdout
    assert "ETCD_CA=\n" in result.stdout


def test_partial_registry_tls_without_common_material_fails_closed() -> None:
    result = _run({"A2X_REGISTRY_TLS_ENABLED": "1"})
    assert result.returncode == 0, result.stderr
    assert "FAILED" in result.stdout
    assert "Registry TLS requires" in result.stderr


def test_disabled_registry_tls_leaves_material_unset() -> None:
    result = _run({
        "A2X_REGISTRY_TLS_ENABLED": "0",
        "AGENTOS_CERT_COMMON_CERT": "/run/agentos/certs/common/server.crt",
        "AGENTOS_CERT_COMMON_KEY": "/run/agentos/certs/common/server.key",
        "AGENTOS_CERT_CA": "/run/agentos/certs/ca.crt",
    })
    assert result.returncode == 0, result.stderr
    assert "CERT=\n" in result.stdout
    assert "ETCD_CA=\n" in result.stdout
