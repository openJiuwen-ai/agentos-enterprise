"""agentos.sh 的默认存储后端选择。"""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / "deploy/agentos.sh").read_text(encoding="utf-8")


def selected_modules(backend: str | None = None) -> list[str]:
    start = SOURCE.index('case "${AGENTOS_STORAGE_BACKEND:-afs}" in')
    end = SOURCE.index("\n\n# ===== install", start)
    script = (
        "set -euo pipefail\n"
        + SOURCE[start:end]
        + '\nprintf "%s\\n" "${MODULES[*]}"\n'
    )
    env = os.environ.copy()
    env.pop("AGENTOS_STORAGE_BACKEND", None)
    if backend is not None:
        env["AGENTOS_STORAGE_BACKEND"] = backend
    result = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.split()


def test_default_storage_backend_is_afs():
    modules = selected_modules()
    assert "afs" in modules
    assert "workspace-storage" not in modules


def test_autofs_nfs_remains_an_explicit_fallback():
    modules = selected_modules("autofs-nfs")
    assert "workspace-storage" in modules
    assert "afs" not in modules
