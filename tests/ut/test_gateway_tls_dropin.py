"""The generated Gateway drop-in prepares certificates without owning their lifecycle."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import ipaddress
import os
from pathlib import Path
import socket
import subprocess
import sys
import unittest

import pytest
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
HANDLER = ROOT / "deploy" / "jiuwenswarm" / "agentos_handler.sh"
DEPLOY_ROOT = ROOT / "deploy"
SCRIPT_DIR = DEPLOY_ROOT / "jiuwenswarm"
TEST_IP = str(ipaddress.IPv4Address(int.from_bytes(bytes([172, 31, 0, 208]), "big")))
WILDCARD_HOST = str(ipaddress.IPv4Address(0))
TEST_NETWORK = ipaddress.IPv4Network((0xC0000200, 24))  # RFC 5737 TEST-NET-1
UPDATED_NODE_IP = str(TEST_NETWORK[7])
OVERRIDE_IP = str(TEST_NETWORK[8])
INGRESS_VIP = str(TEST_NETWORK[99])
MULTICAST_IP = str(ipaddress.IPv4Address(socket.INADDR_ALLHOSTS_GROUP & 0xFFFFFFFF))

CONFIGURE_SPEC = importlib.util.spec_from_file_location(
    "gateway_tls_configure", ROOT / "deploy" / "agent-runtime" / "configure.py"
)


def _load_configure():
    """configure.py imports pwd at module scope, so it only loads on POSIX."""
    try:
        module = importlib.util.module_from_spec(CONFIGURE_SPEC)
        CONFIGURE_SPEC.loader.exec_module(module)
    except ImportError as exc:
        raise unittest.SkipTest(f"configure.py is POSIX-only: {exc}") from exc
    return module


def _run_export(
    tmp_path: Path, *, web_auth: str = "", registry_tls: str = "",
    etcd_endpoints: str = "", auth_service_url: str = "",
    auth_ca: str | None = None, auth_env_url: str | None = None,
    internal_cert: str | None = None, internal_key: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "TEST_HANDLER": HANDLER.as_posix(),
            "TEST_SCRIPT_DIR": SCRIPT_DIR.as_posix(),
            "AGENTOS_CERT_PUBLIC_CERT": "/run/agentos/certs/public/server.crt",
            "AGENTOS_CERT_PUBLIC_KEY": "/run/agentos/certs/public/server.key",
            "AGENTOS_CERT_COMMON_CERT": "/run/agentos/certs/common/server.crt",
            "AGENTOS_CERT_COMMON_KEY": "/run/agentos/certs/common/server.key",
            "AGENTOS_CERT_INTERNAL_CERT": (
                "/run/agentos/certs/internal/server.crt"
                if internal_cert is None else internal_cert
            ),
            "AGENTOS_CERT_INTERNAL_KEY": (
                "/run/agentos/certs/internal/server.key"
                if internal_key is None else internal_key
            ),
            "AGENTOS_CERT_CA": (
                "/run/agentos/certs/ca.crt" if auth_ca is None else auth_ca
            ),
            "AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH": web_auth,
            "A2X_REGISTRY_TLS_ENABLED": registry_tls,
            "ETCD_ENDPOINTS": etcd_endpoints or f"http://{TEST_IP}:32379",
            "TEST_AUTH_DEPLOY_VARS_URL": auth_service_url or f"http://{TEST_IP}:8090",
        }
    )
    # agentos.sh never exports the auth URL, so the handler normally sees only
    # DEPLOY_VARS; auth_env_url reproduces a stale exported value.
    env.pop("AGENTOS_AUTH_SERVICE_URL", None)
    if auth_env_url is not None:
        env["AGENTOS_AUTH_SERVICE_URL"] = auth_env_url
    script = r'''
set -euo pipefail
declare -A DEPLOY_VARS=(
    [ETCD_ENDPOINTS]="${ETCD_ENDPOINTS}"
    [AGENTOS_AUTH_SERVICE_URL]="${TEST_AUTH_DEPLOY_VARS_URL}"
)
SCRIPT_DIR="${TEST_SCRIPT_DIR}"
AGENTOS_CERT_PUBLIC_CERT="${AGENTOS_CERT_PUBLIC_CERT:-}"
AGENTOS_CERT_PUBLIC_KEY="${AGENTOS_CERT_PUBLIC_KEY:-}"
AGENTOS_CERT_COMMON_CERT="${AGENTOS_CERT_COMMON_CERT:-}"
AGENTOS_CERT_COMMON_KEY="${AGENTOS_CERT_COMMON_KEY:-}"
AGENTOS_CERT_INTERNAL_CERT="${AGENTOS_CERT_INTERNAL_CERT:-}"
AGENTOS_CERT_INTERNAL_KEY="${AGENTOS_CERT_INTERNAL_KEY:-}"
AGENTOS_CERT_CA="${AGENTOS_CERT_CA:-}"
AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH="${AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH:-}"
A2X_REGISTRY_TLS_ENABLED="${A2X_REGISTRY_TLS_ENABLED:-}"
ETCD_ENDPOINTS="${ETCD_ENDPOINTS:-}"
AGENTOS_AUTH_SERVICE_URL="${AGENTOS_AUTH_SERVICE_URL:-}"
error() { echo "ERR:$*" >&2; return 1; }
source "${TEST_HANDLER}"
swarm_export_gateway_tls_environment
printf 'WEB_CA=%s\n' "${AGENT_GATEWAY_WEB_TLS_CA_FILE:-}"
printf 'WEB_AUTH=%s\n' "${AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH:-}"
printf 'REGISTRY_CA=%s\n' "${AGENT_GATEWAY_REGISTRY_TLS_CA_FILE:-}"
printf 'REGISTRY_CERT=%s\n' "${AGENT_GATEWAY_REGISTRY_TLS_CERT_FILE:-}"
printf 'REGISTRY_KEY=%s\n' "${AGENT_GATEWAY_REGISTRY_TLS_KEY_FILE:-}"
printf 'ETCD_CA=%s\n' "${AGENT_GATEWAY_ETCD_TLS_CA_FILE:-}"
printf 'ETCD_CERT=%s\n' "${AGENT_GATEWAY_ETCD_TLS_CERT_FILE:-}"
printf 'ETCD_KEY=%s\n' "${AGENT_GATEWAY_ETCD_TLS_KEY_FILE:-}"
printf 'AUTH_CA=%s\n' "${AGENT_GATEWAY_AUTH_SERVICE_TLS_CA_FILE:-}"
printf 'AUTH_CERT=%s\n' "${AGENT_GATEWAY_AUTH_SERVICE_TLS_CERT_FILE:-}"
printf 'AUTH_KEY=%s\n' "${AGENT_GATEWAY_AUTH_SERVICE_TLS_KEY_FILE:-}"
'''
    script = script.replace("__TEST_IP__", TEST_IP).replace("__WILDCARD_HOST__", WILDCARD_HOST)
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)


def test_gateway_web_defaults_to_optional_mtls(tmp_path: Path) -> None:
    result = _run_export(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "WEB_CA=/run/agentos/certs/ca.crt" in result.stdout
    assert "WEB_AUTH=optional" in result.stdout
    assert "REGISTRY_CA=\n" in result.stdout


def test_gateway_mtls_can_be_required_or_disabled(tmp_path: Path) -> None:
    required = _run_export(tmp_path, web_auth="required")
    assert required.returncode == 0, required.stderr
    assert "WEB_AUTH=required" in required.stdout

    disabled = _run_export(tmp_path, web_auth="off")
    assert disabled.returncode == 0, disabled.stderr
    assert "WEB_CA=\n" in disabled.stdout
    assert "WEB_AUTH=\n" in disabled.stdout


def test_gateway_mtls_rejects_unknown_mode(tmp_path: Path) -> None:
    result = _run_export(tmp_path, web_auth="sometimes")
    assert result.returncode != 0
    assert "AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH must be optional, required or off" in result.stderr


def test_registry_mtls_maps_internal_identity(tmp_path: Path) -> None:
    result = _run_export(tmp_path, registry_tls="1")
    assert result.returncode == 0, result.stderr
    assert "REGISTRY_CA=/run/agentos/certs/ca.crt" in result.stdout
    assert "REGISTRY_CERT=/run/agentos/certs/internal/server.crt" in result.stdout
    assert "REGISTRY_KEY=/run/agentos/certs/internal/server.key" in result.stdout


def test_registry_tls_requires_internal_identity(tmp_path: Path) -> None:
    # The Gateway -> Registry client moved from common to internal, so a
    # missing internal profile must stop the deployment instead of falling back.
    result = _run_export(
        tmp_path, registry_tls="1", internal_cert="", internal_key="",
    )
    assert result.returncode != 0
    assert "Registry TLS requires AGENTOS_CERT_INTERNAL_CERT/KEY" in result.stderr
    assert "REGISTRY_CERT=" not in result.stdout


def test_auth_service_tls_follows_url_scheme(tmp_path: Path) -> None:
    plaintext = _run_export(tmp_path)
    assert plaintext.returncode == 0, plaintext.stderr
    assert "AUTH_CA=\n" in plaintext.stdout
    assert "AUTH_CERT=\n" in plaintext.stdout
    assert "AUTH_KEY=\n" in plaintext.stdout

    secure = _run_export(tmp_path, auth_service_url=f"HTTPS://{TEST_IP}:8089")
    assert secure.returncode == 0, secure.stderr
    assert "AUTH_CA=/run/agentos/certs/ca.crt" in secure.stdout
    assert "AUTH_CERT=/run/agentos/certs/internal/server.crt" in secure.stdout
    assert "AUTH_KEY=/run/agentos/certs/internal/server.key" in secure.stdout


def test_auth_service_https_requires_ca(tmp_path: Path) -> None:
    result = _run_export(
        tmp_path,
        web_auth="off",
        auth_service_url=f"https://{TEST_IP}:8089",
        auth_ca="",
    )
    assert result.returncode != 0
    assert "auth service HTTPS requires AGENTOS_CERT_CA" in result.stderr


def test_auth_service_tls_rejects_half_configured_identity(tmp_path: Path) -> None:
    result = _run_export(
        tmp_path,
        auth_service_url=f"https://{TEST_IP}:8089",
        internal_key="",
    )
    assert result.returncode != 0
    assert "auth service TLS requires AGENTOS_CERT_INTERNAL_KEY" in result.stderr


def test_auth_service_tls_prefers_deploy_vars_over_stale_env(tmp_path: Path) -> None:
    # configure.py variables overwrites DEPLOY_VARS with the endpoint Gateway
    # loads, so a stale exported value must not clear TLS for an https endpoint.
    secure = _run_export(
        tmp_path,
        auth_service_url=f"https://{TEST_IP}:8089",
        auth_env_url=f"http://{TEST_IP}:8090",
    )
    assert secure.returncode == 0, secure.stderr
    assert "AUTH_CA=/run/agentos/certs/ca.crt" in secure.stdout
    assert "AUTH_CERT=/run/agentos/certs/internal/server.crt" in secure.stdout

    plaintext = _run_export(
        tmp_path,
        auth_service_url=f"http://{TEST_IP}:8090",
        auth_env_url=f"https://{TEST_IP}:8089",
    )
    assert plaintext.returncode == 0, plaintext.stderr
    assert "AUTH_CA=\n" in plaintext.stdout
    assert "AUTH_CERT=\n" in plaintext.stdout
    assert "AUTH_KEY=\n" in plaintext.stdout


def test_auth_service_http_url_with_https_substring_stays_plaintext(tmp_path: Path) -> None:
    result = _run_export(
        tmp_path,
        auth_service_url=f"http://{TEST_IP}:8090/auth?next=https://{TEST_IP}:8089",
    )
    assert result.returncode == 0, result.stderr
    assert "AUTH_CA=\n" in result.stdout
    assert "AUTH_CERT=\n" in result.stdout


def test_auth_service_url_comes_from_rendered_config(tmp_path: Path) -> None:
    deploy_configure = _load_configure()
    home = tmp_path / "home"
    config = home / ".jiuwenswarm" / "config" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f"gateway:\n  agentos:\n    auth_service_url: https://{TEST_IP}:8089\n",
        encoding="utf-8",
    )
    settings = {
        "profile": "agentos",
        "gateway": {
            "home": str(home),
            "agentos": {"auth_service_url": f"http://{TEST_IP}:8090"},
        },
    }
    # The rendered config wins: it is what Gateway actually loads.
    assert deploy_configure.effective_auth_service_url(settings) == f"https://{TEST_IP}:8089"

    settings["gateway"]["home"] = str(tmp_path / "absent")
    assert deploy_configure.effective_auth_service_url(settings) == f"http://{TEST_IP}:8090"


def test_shell_gateway_variables_emits_auth_service_url(tmp_path: Path) -> None:
    deploy_configure = _load_configure()
    settings = {
        "profile": "agentos",
        "gateway": {
            "home": str(tmp_path), "host": WILDCARD_HOST, "port": 19001,
            "web_host": WILDCARD_HOST, "web_port": 19000, "static_port": 5173,
            "agentos": {"auth_service_url": f"https://{TEST_IP}:8089"},
        },
    }
    original = (deploy_configure.retain_gateway_environment, deploy_configure.gateway_template)
    deploy_configure.retain_gateway_environment = lambda _settings: None
    deploy_configure.gateway_template = lambda _settings: {"gateway": {"cron": {}}}
    try:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            deploy_configure.shell_gateway_variables(settings)
    finally:
        deploy_configure.retain_gateway_environment, deploy_configure.gateway_template = original
    assert f"DEPLOY_VARS[AGENTOS_AUTH_SERVICE_URL]=https://{TEST_IP}:8089" in buffer.getvalue()


@pytest.mark.parametrize("previous_host", [WILDCARD_HOST, TEST_IP])
def test_web_listener_upgrade_and_rollback(tmp_path, monkeypatch, capsys, previous_host):
    deploy = _load_configure()
    monkeypatch.setattr(deploy, "gateway_template", lambda settings: {})
    custom = tmp_path / ".env.custom"
    env = tmp_path / ".jiuwenswarm/config/.env"
    env.parent.mkdir(parents=True)
    env.write_text(f"WEB_HOST={previous_host}\nWEB_PORT=19042\n")
    token = tmp_path / "token"
    token.write_text("test-token")
    key = "AGENT_GATEWAY_WEB_PLAINTEXT_HOST"

    def render(expected_host, expected_plain, override="", *, tls=True, node=TEST_IP):
        custom.write_text(f"{key}={override}\n")
        settings = deploy.deployment_context({"token_file": str(token)}, {
            "ADX_CONFIG_DIR": str(tmp_path), "ADX_GATEWAY_HOME": str(tmp_path),
            "ADX_BUSINESS_ENV_FILE": str(custom), "ADX_NODE_IP": node,
            "ADX_INGRESS_VIP": INGRESS_VIP,
            "AGENTOS_CERT_PUBLIC_CERT": "public.crt" if tls else "",
            "AGENTOS_CERT_PUBLIC_KEY": "public.key" if tls else "",
        })
        deploy.retain_gateway_environment(settings)
        deploy.update_environment(env, settings, service=True)
        deploy.shell_gateway_variables(settings)
        service = dotenv_values(env, interpolate=False)
        shell = capsys.readouterr().out.splitlines()
        assert service["WEB_HOST"] == previous_host
        assert service["WEB_PORT"] == "19042"
        assert key not in service
        for name, value in {"WEB_HOST": expected_host, key: expected_plain, "WEB_PORT": "19042"}.items():
            assert f"DEPLOY_VARS[{name}]={value}" in shell

    render("127.0.0.1", TEST_IP)
    render("127.0.0.1", UPDATED_NODE_IP, node=UPDATED_NODE_IP)
    render("127.0.0.1", OVERRIDE_IP, override=OVERRIDE_IP)
    render("127.0.0.1", "off", "OFF")
    render(previous_host, "off", override=OVERRIDE_IP, tls=False)
    render("127.0.0.1", TEST_IP)


@pytest.mark.parametrize("address", ["", WILDCARD_HOST, "127.0.0.1", MULTICAST_IP, "not-an-ip"])
def test_web_listener_rejects_missing_or_invalid_node(tmp_path, address):
    deploy = _load_configure()
    settings = deploy.deployment_context({}, {
        "ADX_CONFIG_DIR": str(tmp_path), "ADX_INGRESS_VIP": INGRESS_VIP,
        "ADX_BUSINESS_ENV_FILE": str(tmp_path / ".env.custom"), "ADX_NODE_IP": address,
        "AGENTOS_CERT_PUBLIC_CERT": "public.crt", "AGENTOS_CERT_PUBLIC_KEY": "public.key",
    })
    with pytest.raises(ValueError, match="AGENT_GATEWAY_WEB_PLAINTEXT_HOST"):
        deploy._web_listener_environment(settings)


def test_gateway_etcd_tls_scheme_is_case_insensitive(tmp_path: Path) -> None:
    secure = _run_export(tmp_path, etcd_endpoints=f"HTTPS://{TEST_IP}:32379")
    assert secure.returncode == 0, secure.stderr
    assert "ETCD_CA=/run/agentos/certs/ca.crt" in secure.stdout
    assert "ETCD_CERT=/run/agentos/certs/common/server.crt" in secure.stdout
    assert "ETCD_KEY=/run/agentos/certs/common/server.key" in secure.stdout

    plaintext = _run_export(tmp_path, etcd_endpoints=f"HTTP://{TEST_IP}:32379")
    assert plaintext.returncode == 0, plaintext.stderr
    assert "ETCD_CA=\n" in plaintext.stdout
    assert "ETCD_CERT=\n" in plaintext.stdout
    assert "ETCD_KEY=\n" in plaintext.stdout


@pytest.mark.parametrize("role", ["master", "worker"])
def test_prepare_service_environment_writes_tls_dropins(
    tmp_path: Path, role: str,
) -> None:
    home = tmp_path / "home"
    config = home / ".agentos" / "deploy" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "security:\n  certificate_path: /opt/agentos/deploy/external\n",
        encoding="utf-8",
    )
    capture = tmp_path / "capture"
    capture.mkdir()
    exec_log = tmp_path / "exec.log"
    env = os.environ.copy()
    env.update(
        {
            "TEST_HOME": home.as_posix(),
            "TEST_SCRIPT_DIR": SCRIPT_DIR.as_posix(),
            "TEST_DEPLOY_ROOT": DEPLOY_ROOT.as_posix(),
            "TEST_PYTHON": Path(sys.executable).as_posix(),
            "TEST_HANDLER": HANDLER.as_posix(),
            "TEST_CAPTURE": capture.as_posix(),
            "TEST_EXEC_LOG": exec_log.as_posix(),
            "SWARM_NODE_ROLE": role,
            "SWARM_SERVICE_PREFLIGHT": "/usr/local/bin/agentos-check-ingress-master",
            "AGENTOS_CERT_CA": "/run/agentos/certs/ca.crt",
            "AGENTOS_CERT_PUBLIC_CERT": "/run/agentos/certs/public/server.crt",
            "AGENTOS_CERT_PUBLIC_KEY": "/run/agentos/certs/public/server.key",
            "AGENTOS_CERT_COMMON_CERT": "/run/agentos/certs/common/server.crt",
            "AGENTOS_CERT_COMMON_KEY": "/run/agentos/certs/common/server.key",
            "AGENTOS_CERT_INTERNAL_CERT": "/run/agentos/certs/internal/server.crt",
            "AGENTOS_CERT_INTERNAL_KEY": "/run/agentos/certs/internal/server.key",
            "AGENTOS_CERT_RUNTIME_DIR": "/run/agentos/certs",
            "ETCD_ENDPOINTS": f"http://{TEST_IP}:32379",
            "AGENTOS_AUTH_SERVICE_URL": f"https://{TEST_IP}:8089",
            "AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH": "optional",
            "A2X_REGISTRY_TLS_ENABLED": "1",
        }
    )
    script = r'''
set -euo pipefail
# Web is no longer deployed by default; select it explicitly to cover both
# drop-ins.
MODULES=(gateway web)
declare -A DEPLOY_VARS=(
    [HOME]="${TEST_HOME}"
    [GATEWAY_HOST]=__WILDCARD_HOST__
    [GATEWAY_PORT]=19001
    [WEB_HOST]=127.0.0.1
    [AGENT_GATEWAY_WEB_PLAINTEXT_HOST]=__TEST_IP__
    [WEB_PORT]=19000
    [WEB_STATIC_HOST]=__WILDCARD_HOST__
    [WEB_STATIC_PORT]=5173
    [AGENTOS_AUTH_SERVICE_URL]="${AGENTOS_AUTH_SERVICE_URL}"
)
BIND_IP=__TEST_IP__
SWARM_PYTHON="${TEST_PYTHON}"
SCRIPT_DIR="${TEST_SCRIPT_DIR}"
JIUWENSWARM_DATA_DIR="/root/.jiuwenswarm"
JIUWENSWARM_GATEWAY_CONFIG_DIR="/root/.jiuwenswarm/config"
AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH="${AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH:-}"
AGENTOS_CERT_PUBLIC_CERT="${AGENTOS_CERT_PUBLIC_CERT:-}"
AGENTOS_CERT_PUBLIC_KEY="${AGENTOS_CERT_PUBLIC_KEY:-}"
AGENTOS_CERT_COMMON_CERT="${AGENTOS_CERT_COMMON_CERT:-}"
AGENTOS_CERT_COMMON_KEY="${AGENTOS_CERT_COMMON_KEY:-}"
AGENTOS_CERT_INTERNAL_CERT="${AGENTOS_CERT_INTERNAL_CERT:-}"
AGENTOS_CERT_INTERNAL_KEY="${AGENTOS_CERT_INTERNAL_KEY:-}"
AGENTOS_CERT_CA="${AGENTOS_CERT_CA:-}"
A2X_REGISTRY_TLS_ENABLED="${A2X_REGISTRY_TLS_ENABLED:-}"
AGENTOS_CERT_RUNTIME_DIR="${AGENTOS_CERT_RUNTIME_DIR:-}"
ETCD_ENDPOINTS="${ETCD_ENDPOINTS:-}"
AGENTOS_AUTH_SERVICE_URL="${AGENTOS_AUTH_SERVICE_URL:-}"
capture="${TEST_CAPTURE}"
log="${TEST_EXEC_LOG}"
count=0
gateway_has_systemd() { return 0; }
gateway_service_name() { echo jiuwenswarm-gateway; }
web_service_name() { echo jiuwenswarm-web; }
warning() { echo "WARN:$*" >&2; }
error() { echo "ERR:$*" >&2; return 1; }
get_local_ip() { echo __TEST_IP__; }
exec_on_host() {
    printf '%s\n' "$2" >> "${log}"
    case "$2" in
        *"command -v jiuwenswarm-web"*) echo /usr/bin/jiuwenswarm-web ;;
    esac
}
copy_to_host() {
    count=$((count + 1))
    cp "$2" "${capture}/dropin-${count}.conf"
}
source "${TEST_HANDLER}"
swarm_export_environment
swarm_prepare_service_environment
'''
    script = script.replace("__TEST_IP__", TEST_IP).replace("__WILDCARD_HOST__", WILDCARD_HOST)
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr

    gateway = (capture / "dropin-1.conf").read_text(encoding="utf-8")
    web = (capture / "dropin-2.conf").read_text(encoding="utf-8")
    assert ("ExecStartPre=" in gateway.splitlines()) == (role == "worker")
    assert "ExecStartPre=/usr/local/bin/agentos-check-ingress-master" in web.splitlines()
    assert "AGENTOS_WORKSPACE_AFFINITY" not in gateway
    assert 'Environment="WEB_HOST=127.0.0.1"' in gateway
    assert f'Environment="AGENT_GATEWAY_WEB_PLAINTEXT_HOST={TEST_IP}"' in gateway
    assert 'Environment="AGENT_GATEWAY_WEB_TLS_CA_FILE=/run/agentos/certs/ca.crt"' in gateway
    assert 'Environment="AGENT_GATEWAY_WEB_TLS_CLIENT_AUTH=optional"' in gateway
    assert 'Environment="AGENT_GATEWAY_REGISTRY_TLS_CA_FILE=/run/agentos/certs/ca.crt"' in gateway
    assert 'Environment="AGENT_GATEWAY_REGISTRY_TLS_CERT_FILE=/run/agentos/certs/internal/server.crt"' in gateway
    assert 'Environment="AGENT_GATEWAY_REGISTRY_TLS_KEY_FILE=/run/agentos/certs/internal/server.key"' in gateway
    assert 'Environment="AGENT_GATEWAY_AUTH_SERVICE_TLS_CA_FILE=/run/agentos/certs/ca.crt"' in gateway
    assert 'Environment="AGENT_GATEWAY_AUTH_SERVICE_TLS_CERT_FILE=/run/agentos/certs/internal/server.crt"' in gateway
    assert 'Environment="AGENT_GATEWAY_AUTH_SERVICE_TLS_KEY_FILE=/run/agentos/certs/internal/server.key"' in gateway
    assert 'Environment="JIUWENSWARM_GATEWAY_CONFIG_DIR=/root/.jiuwenswarm/config"' in gateway
    assert "SSL_CERT_FILE" not in web
    assert "--proxy-target" not in web


def test_cron_environment_is_gateway_only_and_cleared_on_rollback(tmp_path):
    script = r'''
set -euo pipefail
SCRIPT_DIR=$PWD
SWARM_PYTHON=$1
source "$2"
MODULES=(gateway web)
declare -A DEPLOY_VARS=([HOME]="$PWD" [GATEWAY_HOST]=localhost [GATEWAY_PORT]=19001
    [WEB_HOST]=localhost [WEB_PORT]=19000 [AGENTOS_WORKSPACE_AFFINITY]=true
    [AGENTOS_NODE_IP]="$3" [AGENTOS_WORKSPACE_API_PORT]=18889 [AGENTOS_WORKSPACE_API_TLS]=true
    [AGENTOS_WORKSPACE_API_TLS_CA]=/ca [AGENTOS_WORKSPACE_API_TLS_CERT]=/cert
    [AGENTOS_WORKSPACE_API_TLS_KEY]=/key)
gateway_service_name() { echo gateway; }
web_service_name() { echo web; }
gateway_has_systemd() { return 0; }
exec_on_host() { :; }
copy_to_host() { cp "$2" "$PWD/${phase}-${service}"; }
swarm_export_gateway_tls_environment() { :; }
phase=multi
swarm_export_environment
swarm_prepare_service_environment
bash -c 'test "$AGENTOS_WORKSPACE_AFFINITY" = true && test "$AGENTOS_NODE_IP" = "$1"' _ "$3"
phase=single
unset 'DEPLOY_VARS[AGENTOS_WORKSPACE_AFFINITY]'
swarm_export_environment
swarm_prepare_service_environment
test -z "${AGENTOS_WORKSPACE_API_TLS_KEY:-}${AGENTOS_WORKSPACE_AFFINITY:-}${AGENTOS_NODE_IP:-}"
'''
    result = subprocess.run(["bash", "-c", script, "_", sys.executable, HANDLER, TEST_IP],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    gateway = (tmp_path / "multi-gateway").read_text()
    assert 'Environment="AGENTOS_WORKSPACE_AFFINITY=true"' in gateway
    assert f'Environment="AGENTOS_NODE_IP={TEST_IP}"' in gateway
    assert 'Environment="AGENTOS_WORKSPACE_API_TLS_KEY=/key"' in gateway
    for name in ("multi-web", "single-gateway", "single-web"):
        assert "AGENTOS_WORKSPACE_" not in (tmp_path / name).read_text()


def test_plaintext_deployment_writes_empty_gateway_tls_env(tmp_path: Path) -> None:
    home = tmp_path / "home"
    config = home / ".agentos" / "deploy" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("security:\n  certificate_path: \"\"\n", encoding="utf-8")
    capture = tmp_path / "capture"
    capture.mkdir()
    exec_log = tmp_path / "exec.log"
    env = os.environ.copy()
    for name in (
        "AGENTOS_CERT_CA", "AGENTOS_CERT_PUBLIC_CERT", "AGENTOS_CERT_PUBLIC_KEY",
        "AGENTOS_CERT_COMMON_CERT", "AGENTOS_CERT_COMMON_KEY",
    ):
        env.pop(name, None)
    env.update(
        {
            "TEST_HOME": home.as_posix(),
            "TEST_SCRIPT_DIR": SCRIPT_DIR.as_posix(),
            "TEST_DEPLOY_ROOT": DEPLOY_ROOT.as_posix(),
            "TEST_PYTHON": Path(sys.executable).as_posix(),
            "TEST_HANDLER": HANDLER.as_posix(),
            "TEST_CAPTURE": capture.as_posix(),
            "TEST_EXEC_LOG": exec_log.as_posix(),
            "AGENTOS_CERT_RUNTIME_DIR": "/run/agentos/certs",
            "A2X_REGISTRY_TLS_ENABLED": "0",
        }
    )
    script = r'''
set -euo pipefail
declare -A DEPLOY_VARS=(
    [HOME]="${TEST_HOME}"
    [WEB_HOST]=__TEST_IP__
    [WEB_PORT]=19000
    [WEB_STATIC_HOST]=__WILDCARD_HOST__
    [WEB_STATIC_PORT]=5173
)
BIND_IP=__TEST_IP__
SWARM_PYTHON="${TEST_PYTHON}"
SCRIPT_DIR="${TEST_SCRIPT_DIR}"
JIUWENSWARM_DATA_DIR="/root/.jiuwenswarm"
JIUWENSWARM_GATEWAY_CONFIG_DIR="/root/.jiuwenswarm/config"
AGENTOS_CERT_PUBLIC_CERT="${AGENTOS_CERT_PUBLIC_CERT:-}"
AGENTOS_CERT_PUBLIC_KEY="${AGENTOS_CERT_PUBLIC_KEY:-}"
AGENTOS_CERT_COMMON_CERT="${AGENTOS_CERT_COMMON_CERT:-}"
AGENTOS_CERT_COMMON_KEY="${AGENTOS_CERT_COMMON_KEY:-}"
AGENTOS_CERT_CA="${AGENTOS_CERT_CA:-}"
A2X_REGISTRY_TLS_ENABLED="${A2X_REGISTRY_TLS_ENABLED:-}"
AGENTOS_CERT_RUNTIME_DIR="${AGENTOS_CERT_RUNTIME_DIR:-}"
capture="${TEST_CAPTURE}"
log="${TEST_EXEC_LOG}"
count=0
gateway_has_systemd() { return 0; }
gateway_service_name() { echo jiuwenswarm-gateway; }
web_service_name() { echo jiuwenswarm-web; }
warning() { echo "WARN:$*" >&2; }
error() { echo "ERR:$*" >&2; return 1; }
get_local_ip() { echo __TEST_IP__; }
exec_on_host() {
    printf '%s\n' "$2" >> "${log}"
    case "$2" in
        *"command -v jiuwenswarm-web"*) echo /usr/bin/jiuwenswarm-web ;;
    esac
}
copy_to_host() {
    count=$((count + 1))
    cp "$2" "${capture}/dropin-${count}.conf"
}
source "${TEST_HANDLER}"
swarm_export_gateway_tls_environment
swarm_prepare_service_environment
'''
    script = script.replace("__TEST_IP__", TEST_IP).replace("__WILDCARD_HOST__", WILDCARD_HOST)
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr

    gateway = (capture / "dropin-1.conf").read_text(encoding="utf-8")
    assert 'Environment="AGENT_GATEWAY_WEB_TLS_CERT_FILE="' in gateway
    assert 'Environment="AGENT_GATEWAY_REGISTRY_TLS_CERT_FILE="' in gateway
    assert 'Environment="AGENT_GATEWAY_AUTH_SERVICE_TLS_CA_FILE="' in gateway
    assert 'Environment="AGENT_GATEWAY_AUTH_SERVICE_TLS_CERT_FILE="' in gateway
    assert "ExecStartPre=" not in gateway
