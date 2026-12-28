# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""agentos.sh 命令位置解析：只有第一个命令位识别命令。"""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / "deploy/agentos.sh").read_text(encoding="utf-8")


def function(name: str) -> str:
    start = SOURCE.index(name + "() {")
    return SOURCE[start:SOURCE.index("\n}", start) + 2]


def run_parser(tokens: list[str]) -> tuple[str, list[str]]:
    script = (
        "set -euo pipefail\n"
        "CMD=''\n"
        "EXTRA_ARGS=()\n"
        + function("_take_command")
        + "\n"
        + "".join(f"_take_command {token}\n" for token in tokens)
        + 'printf "%s|%s\\n" "${CMD}" "${EXTRA_ARGS[*]:-}"\n'
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    command, _, extras = result.stdout.strip().partition("|")
    return command, extras.split() if extras else []


def test_first_command_wins():
    assert run_parser(["check"]) == ("check", [])
    assert run_parser(["preflight"]) == ("check", [])


def test_create_user_username_is_not_reinterpreted_as_command():
    assert run_parser(["create-user", "check"]) == ("create-user", ["check"])
    assert run_parser(["create-user", "preflight", "--force"]) == (
        "create-user",
        ["preflight", "--force"],
    )


def test_second_lifecycle_word_is_an_extra_argument():
    assert run_parser(["up", "down"]) == ("up", ["down"])


def run_shell(body: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + function("_security_cert_consumers_running") + "\n" + body],
        capture_output=True,
        text=True,
        check=False,
    )


def assert_consumer_active(unit: str) -> None:
    script = f"""
systemctl() {{ case "$3" in {unit}) return 0 ;; *) return 1 ;; esac; }}
if _security_cert_consumers_running; then echo active; else echo inactive; fi
"""
    result = run_shell(script)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "active"


def test_cert_consumers_detects_etcd():
    assert_consumer_active("agentos-etcd")


def test_cert_consumers_detects_redis():
    assert_consumer_active("agentos-redis")


def test_cert_consumers_detects_adx():
    assert_consumer_active("agentos-adx")


def test_cert_consumers_detects_afs():
    assert_consumer_active("agentos-afs-node")


def test_afs_defines_restart_preflight_hook():
    module_source = (
        ROOT / "deploy/afs/module.sh"
    ).read_text(encoding="utf-8")
    assert "afs_restart_preflight()" in module_source
    assert "_afs_run restart --preflight" in module_source


def test_install_defers_afs_certificate_preparation_to_afs_hook():
    body = function("deploy_install")
    assert "_prepare_security_certs" not in body
    assert "run_hooks install" in body


def test_empty_certificate_path_clears_stale_afs_cert_material():
    script = (
        "set -euo pipefail\n"
        "_security_config_path() { echo config.yaml; }\n"
        "_security_certificate_path() { :; }\n"
        "_agentos_export_registry_tls_switch() { :; }\n"
        "_remove_security_prepare_unit() { :; }\n"
        "info() { :; }\n"
        "export AGENTOS_CERT_CA=/stale/ca.crt\n"
        "export AGENTOS_CERT_INTERNAL_CERT=/stale/server.crt\n"
        "export AGENTOS_CERT_INTERNAL_KEY=/stale/server.key\n"
        + function("_prepare_security_certs")
        + "\n_prepare_security_certs\n"
        'printf "%s|%s|%s\\n" "${AGENTOS_CERT_CA:-}" '
        '"${AGENTOS_CERT_INTERNAL_CERT:-}" "${AGENTOS_CERT_INTERNAL_KEY:-}"\n'
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "||"


def test_gateway_requires_fresh_public_material_in_certificate_mode():
    script = """
set -euo pipefail
MODULES=(jiuwenswarm)
BIND_IP=""
_security_config_path() { echo config.yaml; }
_security_certificate_path() { echo /certs; }
_agentos_export_registry_tls_switch() { :; }
_install_security_prepare_unit() { :; }
_get_local_ips() { :; }
_security_cert_helper() { :; }
_security_export_material() { :; }
_security_warn_etcd_tls_gaps() { :; }
info() { :; }
error() { echo "$*" >&2; return 1; }
export AGENTOS_CERT_PUBLIC_CERT=/stale/server.crt AGENTOS_CERT_PUBLIC_KEY=/stale/server.key
"""
    script += function("modules_include") + "\n" + function("_prepare_security_certs") + "\n_prepare_security_certs\n"
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "Gateway Web TLS requires" in result.stderr

    prepared = script.replace("_security_export_material() { :; }", """
_security_export_material() {
    export AGENTOS_CERT_PUBLIC_CERT=/fresh/server.crt AGENTOS_CERT_PUBLIC_KEY=/fresh/server.key
}
""")
    subprocess.run(["bash", "-c", prepared], check=True)


def test_cert_consumers_detects_stopped_services():
    script = """
systemctl() { return 1; }
if _security_cert_consumers_running; then echo active; else echo inactive; fi
"""
    result = run_shell(script)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "inactive"
