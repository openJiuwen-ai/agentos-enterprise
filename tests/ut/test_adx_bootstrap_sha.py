"""Install must refresh the checksum of the just-installed ADX rootfs."""

import hashlib
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = ROOT / "deploy/agent-runtime/adx_integration.py"
SCRIPT_PATH = ROOT / "deploy/agent-runtime/agent_runtime_deploy.sh"


def load_module():
    spec = importlib.util.spec_from_file_location("adx_integration_bootstrap_test", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_refresh_bootstrap_sha_updates_digest_and_preserves_environment():
    module = load_module()
    with tempfile.TemporaryDirectory() as directory:
        directory = Path(directory)
        rootfs = directory / "release/runtime/adx-runtime-rootfs.img"
        rootfs.parent.mkdir(parents=True)
        rootfs.write_bytes(b"installed-rootfs")
        environment = directory / "deployment.env"
        original = {
            "ADX_RUNTIME_ROOTFS": str(rootfs),
            "ADX_BOOTSTRAP_SHA256": "0" * 64,
            "ADX_TLS_MODE": "mtls",
            "ADX_UNRELATED": "keep me",
        }
        module.write_environment(environment, original)

        assert module.refresh_bootstrap_sha(environment, directory / "release") is True
        updated = module.read_environment(environment)
        assert updated["ADX_BOOTSTRAP_SHA256"] == hashlib.sha256(rootfs.read_bytes()).hexdigest()
        for key in ("ADX_RUNTIME_ROOTFS", "ADX_TLS_MODE", "ADX_UNRELATED"):
            assert updated[key] == original[key]

        content = environment.read_bytes()
        assert module.refresh_bootstrap_sha(environment, directory / "release") is False
        assert environment.read_bytes() == content


def test_refresh_bootstrap_sha_falls_back_to_release_rootfs():
    module = load_module()
    with tempfile.TemporaryDirectory() as directory:
        directory = Path(directory)
        rootfs = directory / "release/runtime/adx-runtime-rootfs.img"
        rootfs.parent.mkdir(parents=True)
        rootfs.write_bytes(b"fallback-rootfs")
        environment = directory / "deployment.env"
        module.write_environment(environment, {
            "ADX_BOOTSTRAP_SHA256": "0" * 64,
            "ADX_UNRELATED": "keep me",
        })

        assert module.refresh_bootstrap_sha(environment, directory / "release") is True
        assert module.read_environment(environment)["ADX_BOOTSTRAP_SHA256"] == hashlib.sha256(
            rootfs.read_bytes()
        ).hexdigest()


def test_refresh_bootstrap_sha_does_not_create_environment_on_fresh_install():
    module = load_module()
    with tempfile.TemporaryDirectory() as directory:
        environment = Path(directory) / "deployment.env"
        assert module.refresh_bootstrap_sha(environment, Path(directory) / "release") is False
        assert not environment.exists()


def test_refresh_bootstrap_sha_cli_path():
    with tempfile.TemporaryDirectory() as directory:
        directory = Path(directory)
        rootfs = directory / "release/runtime/adx-runtime-rootfs.img"
        rootfs.parent.mkdir(parents=True)
        rootfs.write_bytes(b"cli-rootfs")
        environment = directory / "deployment.env"
        module = load_module()
        module.write_environment(environment, {"ADX_BOOTSTRAP_SHA256": "0" * 64})

        result = subprocess.run(
            [sys.executable, str(MODULE_PATH), "refresh-bootstrap-sha",
             "--environment-file", str(environment), "--release", str(directory / "release")],
            text=True, capture_output=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert module.read_environment(environment)["ADX_BOOTSTRAP_SHA256"] == hashlib.sha256(
            rootfs.read_bytes()
        ).hexdigest()


def test_install_runs_bootstrap_checksum_refresh(tmp_path):
    interpreter = tmp_path / "python"
    interpreter.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$TRACE"\n')
    interpreter.chmod(0o755)
    trace = tmp_path / "calls"
    config_dir = tmp_path / "config"
    config_dir.mkdir()

    text = SCRIPT_PATH.read_text(encoding="utf-8").rsplit('main "$@"', 1)[0]
    text += r'''
SCRIPT_DIR="$REAL_SCRIPT_DIR"
_adx_install_release() { printf 'install-release\n' >> "$TRACE"; }
_adxctl_bin() { printf '/bin/adxctl\n'; }
_adx_has_systemd() { return 1; }
_adx_use_bundled_sandboxd() { return 1; }
deploy_adx_install
'''
    result = subprocess.run(
        ["bash", "-c", text],
        text=True, capture_output=True, cwd=tmp_path,
        env=dict(
            os.environ,
            TRACE=str(trace),
            REAL_SCRIPT_DIR=str(SCRIPT_PATH.parent),
            ADX_BUSINESS_PYTHON=str(interpreter),
            ADX_PACKAGE_DIR=str(tmp_path / "release"),
            ADX_CONFIG_DIR=str(config_dir),
        ),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = trace.read_text().splitlines()
    assert calls[0] == "install-release"
    refresh = [call for call in calls if "adx_integration.py refresh-bootstrap-sha " in call]
    assert len(refresh) == 1
    assert f"--environment-file {config_dir / 'deployment.env'}" in refresh[0]
    assert f"--release {tmp_path / 'release'}" in refresh[0]
