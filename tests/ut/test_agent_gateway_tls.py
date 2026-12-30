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


# ===================== 降权（84620f2）：运行用户与目录属主 =====================


def test_run_dir_defaults_to_registry_private_path() -> None:
    """RUN_DIR 私化：/var/run/agentos 是共享目录（其他组件 pid + RuntimeDirectory
    停止删除语义冲突），registry 必须默认使用专属路径。"""
    out = subprocess.check_output(
        ["bash", "-c", 'source "$1"; printf "%s" "${A2X_REGISTRY_RUN_DIR}"', "bash", MODULE.as_posix()],
        text=True,
    )
    assert out == "/var/run/agentos-registry"


def test_run_dir_env_override_wins() -> None:
    out = subprocess.check_output(
        ["bash", "-c", 'source "$1"; printf "%s" "${A2X_REGISTRY_RUN_DIR}"', "bash", MODULE.as_posix()],
        text=True,
        env={**os.environ, "A2X_REGISTRY_RUN_DIR": "/custom/registry-run"},
    )
    assert out == "/custom/registry-run"


def _install_function() -> str:
    source = MODULE.read_text(encoding="utf-8")
    start = source.index("agent-gateway_install() {")
    return source[start:source.index("\n}", start) + 2]


def _install_walk(tmp_path: Path, chown_mode: str) -> subprocess.CompletedProcess:
    """完整走一遍 agent-gateway_install（systemd 分支）。

    python/whl/check 脚本均为受控桩；unit 落盘路径与 ExecStartPre 目标重定向到
    临时目录（check 脚本源须与 module.sh 同目录，用临时 SCRIPT_DIR 提供桩）；
    chown 用记录型桩（真实 chown 需要 root 且目标属主在本机不存在）。
    """
    script_dir = tmp_path / "deploy"
    script_dir.mkdir()
    (script_dir / "check-ingress-master.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    agentos_root = tmp_path / "agentos-root"
    agentos_root.mkdir()
    (agentos_root / "a2x_registry-0.0.1-py3-none-any.whl").touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "python3.11"
    shim.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    shim.chmod(0o755)
    check_dst = tmp_path / "usr-local-bin"
    check_dst.mkdir()
    run_dir = tmp_path / "run-registry"
    log_dir = tmp_path / "log-registry"
    unit = tmp_path / "agent-registry.service"
    marker = tmp_path / "chown.calls"
    # 仅重定向硬编码路径字面量，不动逻辑
    install_fn = _install_function().replace("/usr/local/bin", check_dst.as_posix())
    script = f"""set -uo pipefail
AGENTOS_ROOT="{agentos_root.as_posix()}"
A2X_REGISTRY_RUN_DIR="{run_dir.as_posix()}"
A2X_REGISTRY_LOG_DIR="{log_dir.as_posix()}"
PYTHON_VERSION="3.11"
SCRIPT_DIR="{script_dir.as_posix()}"
error() {{ echo "ERROR:$*" >&2; exit 1; }}
warning() {{ echo "WARN:$*" >&2; }}
info() {{ :; }}
success() {{ echo "SUCCESS:$*"; }}
chown() {{ {chown_mode} }}
source "{MODULE.as_posix()}"
AGENTREGISTRY_UNIT="{unit.as_posix()}"
_agentgw_has_systemd() {{ return 0; }}
systemctl() {{ return 0; }}
{install_fn}
agent-gateway_install
"""
    env = {
        **os.environ,
        "PATH": f"{bin_dir.as_posix()}{os.pathsep}{os.environ.get('PATH', '')}",
        "UT_LOG": marker.as_posix(),
    }
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False, env=env)


def test_install_renders_downgraded_registry_unit(tmp_path: Path) -> None:
    """registry unit 以 agentos 用户运行：User/RuntimeDirectory/HOME 三件套齐备，
    run/log 目录与存量日志属主对齐到 agentos。"""
    result = _install_walk(tmp_path, 'echo "chown $*" >> "${UT_LOG}"')
    assert result.returncode == 0, result.stderr
    assert "SUCCESS:agent-registry installed" in result.stdout
    unit = tmp_path / "agent-registry.service"
    text = unit.read_text(encoding="utf-8")
    assert "User=agentos" in text
    assert "RuntimeDirectory=agentos-registry" in text
    assert "Environment=HOME=/home/agentos" in text
    assert f"ExecStartPre={(tmp_path / 'usr-local-bin').as_posix()}/agentos-check-ingress-master" in text
    assert "-m a2x_registry.backend" in text
    assert (tmp_path / "run-registry").is_dir()
    assert (tmp_path / "log-registry").is_dir()
    calls = (tmp_path / "chown.calls").read_text(encoding="utf-8").splitlines()
    run_dir = (tmp_path / "run-registry").as_posix()
    log_dir = (tmp_path / "log-registry").as_posix()
    assert f"chown agentos:agentos {run_dir} {log_dir}" in calls, calls
    # 存量日志（含轮转 .gz）一并回收属主
    assert any("a2x-registry.log" in call for call in calls), calls
    assert not any(call.startswith("chown root:") for call in calls), calls


def test_install_tolerates_chown_failure(tmp_path: Path) -> None:
    """属主对齐失败只 warning：共享目录换属主在只读挂载等场景可失败，不阻断安装。"""
    result = _install_walk(tmp_path, "return 1")
    assert result.returncode == 0, result.stderr
    assert "chown registry run/log dir failed" in result.stderr
    assert "SUCCESS:agent-registry installed" in result.stdout
    assert (tmp_path / "agent-registry.service").is_file()


def test_install_migrates_root_owned_state_to_agentos_home() -> None:
    """/root 凭据与 HOME 依赖目录的迁移块：非 root 测试机无法真实执行，
    按守卫 + 拷贝 + 幂等（已存在则跳过）的文本契约锁定行为。"""
    body = _install_function()
    assert "[ -d /root/.a2x_registry ] && [ ! -e /home/agentos/.a2x_registry ]" in body
    assert "cp -a /root/.a2x_registry /home/agentos/.a2x_registry" in body
    assert "chown -R agentos:agentos /home/agentos/.a2x_registry" in body
    # ExecStartPre 读 ${HOME}/.agentos/deploy/config.yaml，HOME 迁移后必须可达
    assert "[ -d /root/.agentos/deploy ] && [ ! -e /home/agentos/.agentos/deploy ]" in body
    assert "mkdir -p /home/agentos/.agentos" in body
    assert "cp -a /root/.agentos/deploy /home/agentos/.agentos/deploy" in body
    assert "chown -R agentos:agentos /home/agentos/.agentos" in body
