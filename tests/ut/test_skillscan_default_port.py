# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""skillscan 默认监听地址/端口：127.0.0.1:8310，且不改变 API_BASE 示例。"""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "deploy/skillscan/module.sh"


def _source_body(body: str, tmp_path: Path) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("SKILLSCAN_")}
    env["HOME"] = str(tmp_path)
    env["SKILLSCAN_HOME"] = str(tmp_path / "skillscan")
    script = f'set -euo pipefail\nsource "{MODULE}"\n{body}'
    result = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, env=env, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_default_listen_host_and_port(tmp_path):
    out = _source_body(
        'printf \'%s|%s\\n\' "$SKILLSCAN_HOST" "$SKILLSCAN_PORT"', tmp_path
    )
    assert out.strip() == "127.0.0.1|8310"


def test_env_template_defaults(tmp_path):
    out = _source_body(
        'mkdir -p "$SKILLSCAN_HOME"\n_skillscan_write_env_template\ncat "$SKILLSCAN_ENV_FILE"',
        tmp_path,
    )
    assert "SKILLSCAN_HOST=127.0.0.1\n" in out
    assert "SKILLSCAN_PORT=8310\n" in out
    assert "默认 127.0.0.1:8310" in out
    # LLM 端点示例不是监听端口，保持 8000/v1 不变。
    assert "# API_BASE=http://127.0.0.1:8000/v1\n" in out


def test_unit_uses_default_host_and_port(tmp_path):
    unit = tmp_path / "agentos-skillscan.service"
    out = _source_body(
        f"function systemctl() {{ :; }}\n"
        f'SKILLSCAN_UNIT="{unit}"\n'
        '_skillscan_write_unit python3 ""\n'
        'cat "$SKILLSCAN_UNIT"',
        tmp_path,
    )
    assert (
        "ExecStart=python3 -m uvicorn security_skill_scan.api:create_app "
        "--factory --host 127.0.0.1 --port 8310 --workers 1"
    ) in out
