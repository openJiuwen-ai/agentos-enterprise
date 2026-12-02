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


def test_cert_consumers_detects_stopped_services():
    script = """
systemctl() { return 1; }
if _security_cert_consumers_running; then echo active; else echo inactive; fi
"""
    result = run_shell(script)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "inactive"
