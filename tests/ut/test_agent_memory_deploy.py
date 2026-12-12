# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit and lifecycle tests for AgentOS optional agent-memory deployment integration."""

from __future__ import annotations

import builtins
import importlib.util
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _load_module(name: str, relpath: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relpath)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


agentos_memory = _load_module("agentos_memory_ut", "deploy/scripts/agentos_memory.py")
deploy_config = _load_module("agentos_config_ut", "deploy/scripts/config.py")
runtime_configure = _load_module("agentos_configure_ut", "deploy/agent-runtime/configure.py")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cluster_yaml(memory_block: str = "") -> str:
    return textwrap.dedent(
        """\
        cluster:
          etcd_nodes:
            - "127.0.0.1"
          master_nodes:
            - "127.0.0.1"
          cluster_nodes:
            - "127.0.0.1"
          ingress_virtual_ip: "127.0.0.1"
        security:
          certificate_path: ""
        """
    ) + memory_block


# ---------------------------------------------------------------------------
# 1. URL validation & sandbox origin extraction (agentos_memory.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        ("   ", ""),
        ("http://127.0.0.1:8137", "http://127.0.0.1:8137"),
        ("http://127.0.0.1:8137/", "http://127.0.0.1:8137"),
        ("http://localhost:8137/memory/", "http://localhost:8137/memory"),
        ("http://[::1]:8137/", "http://[::1]:8137"),
        ("https://memory.example.org:8443/", "https://memory.example.org:8443"),
        ("https://192.0.2.40:8443/v1-prefix/", "https://192.0.2.40:8443/v1-prefix"),
    ],
)
def test_normalize_remote_url_valid(raw: str, expected: str):
    assert agentos_memory.normalize_remote_url(raw) == expected


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://192.0.2.40:8137",
        "http://memory.example.org:8137",
        "http://0.0.0.0:8137",
        "http://127.0.0.2:8137",
        "https://placeholder@memory.example.org:8443",
        "https://memory.example.org:8443?foo=bar",
        "https://memory.example.org:8443/?",
        "https://memory.example.org:8443#frag",
        "https://memory.example.org:8443/#",
        "https://memory.example.org:/",
        "https://memory.example.org:0",
        "https://memory.example.org:70000",
        "https://memory.example.org/a\\b",
        "https://memory.example.org/a b",
        "https://memory.example.org/\x7fpath",
        "ftp://memory.example.org:21",
        "memory.example.org:8443",
    ],
)
def test_normalize_remote_url_rejects_unsafe_inputs(bad_url: str):
    with pytest.raises(ValueError):
        agentos_memory.normalize_remote_url(bad_url)


def test_extract_allowed_origin():
    assert agentos_memory.extract_allowed_origin("") == ""
    assert agentos_memory.extract_allowed_origin("http://127.0.0.1:8137") == ""
    assert agentos_memory.extract_allowed_origin("http://localhost:8137") == ""
    assert agentos_memory.extract_allowed_origin("https://localhost.:8443") == ""
    assert agentos_memory.extract_allowed_origin("https://[::1]:8443") == ""
    assert (
        agentos_memory.extract_allowed_origin("https://memory.example.org:8443/prefix/")
        == "https://memory.example.org:8443"
    )
    assert (
        agentos_memory.extract_allowed_origin("https://192.0.2.5/memory")
        == "https://192.0.2.5"
    )
    with pytest.raises(ValueError, match="IPv6"):
        agentos_memory.extract_allowed_origin("https://[2001:db8::1]:8443")


# ---------------------------------------------------------------------------
# 2. Swarm YAML comment-preserving template update & user sync
# ---------------------------------------------------------------------------


def test_apply_template_updates_preserves_comments_and_is_idempotent(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        textwrap.dedent(
            """\
            gateway:
              session_map_scope: per_chat_bot_user
            memory:  # 记忆设置
              plugin:
                remote_url: # keep comment even when empty
                timeout_seconds: 15
            """
        ),
        encoding="utf-8",
    )
    cfg.chmod(0o600)

    assert agentos_memory.apply_template(cfg, remote_url="https://memory.example.org:8443/") is True
    rendered = cfg.read_text(encoding="utf-8")
    parsed = yaml.safe_load(rendered)
    assert parsed["memory"]["plugin"]["remote_url"] == "https://memory.example.org:8443"
    assert parsed["memory"]["plugin"]["timeout_seconds"] == 15
    assert "# keep comment even when empty" in rendered
    assert "session_map_scope: per_chat_bot_user" in rendered
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600

    # Idempotent repeat does not rewrite.
    assert agentos_memory.apply_template(cfg, remote_url="https://memory.example.org:8443") is False

    # Clearing resets existing value back to empty string while keeping comment.
    assert agentos_memory.apply_template(cfg, remote_url="") is True
    cleared = cfg.read_text(encoding="utf-8")
    assert yaml.safe_load(cleared)["memory"]["plugin"]["remote_url"] == ""
    assert "# keep comment even when empty" in cleared
    assert agentos_memory.apply_template(cfg, remote_url="") is False


@pytest.mark.parametrize(
    ("initial_yaml", "extra_check"),
    [
        ("gateway:\n  port: 19001\n", lambda d: d["gateway"]["port"] == 19001),
        ("{}\n", lambda d: isinstance(d, dict)),
        ("null\n", lambda d: isinstance(d, dict)),
        ("memory: {}\n", lambda d: True),
        ("memory: {}  # inline comment\n", lambda d: True),
        ("memory: null  # inline comment\n", lambda d: True),
        ("memory: ~  # tilde comment\n", lambda d: True),
        ("memory: {enabled: true}  # flow mem\n", lambda d: d["memory"]["enabled"] is True),
        ("memory:\n  enabled: true\n", lambda d: d["memory"]["enabled"] is True),
        ("memory:\n    enabled: true\n", lambda d: d["memory"]["enabled"] is True),
        ("memory:\n  plugin: {}\n", lambda d: True),
        ("memory:\n  plugin: {}  # inline plugin comment\n", lambda d: True),
        ("memory:\n  plugin: null  # inline null\n", lambda d: True),
        (
            "memory:\n  plugin: {enabled: true}  # flow plugin\n",
            lambda d: d["memory"]["plugin"]["enabled"] is True,
        ),
        (
            "memory:\n  plugin:\n    enabled: true\n",
            lambda d: d["memory"]["plugin"]["enabled"] is True,
        ),
    ],
)
def test_apply_template_handles_all_yaml_shapes_with_yaml_parse_verification(
    tmp_path: Path, initial_yaml: str, extra_check
):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(initial_yaml, encoding="utf-8")

    # Empty remote_url is a no-op when no remote_url entry exists yet.
    assert agentos_memory.apply_template(cfg, remote_url="") is False
    assert cfg.read_text(encoding="utf-8") == initial_yaml

    # Populating remote_url must parse cleanly via yaml.safe_load to the exact URL.
    assert agentos_memory.apply_template(cfg, remote_url="https://192.0.2.9:8443") is True
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["memory"]["plugin"]["remote_url"] == "https://192.0.2.9:8443"
    assert extra_check(loaded)
    # Second apply is idempotent.
    assert agentos_memory.apply_template(cfg, remote_url="https://192.0.2.9:8443") is False


def test_apply_template_dedups_and_replaces_multiline_and_rejects_symlink(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        textwrap.dedent(
            """\
            memory:
              plugin:
                remote_url:
                  - "https://stale.example:8443"
                enabled: true
                remote_url: "https://shadow.example:8443"
            """
        ),
        encoding="utf-8",
    )
    assert agentos_memory.apply_template(cfg, remote_url="https://192.0.2.9:8443") is True
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["memory"]["plugin"]["remote_url"] == "https://192.0.2.9:8443"
    assert loaded["memory"]["plugin"]["enabled"] is True
    assert cfg.read_text(encoding="utf-8").count("remote_url:") == 1

    # Symlink target must be rejected fail-closed.
    link = tmp_path / "link.yaml"
    link.symlink_to(cfg)
    with pytest.raises(ValueError, match="symlink"):
        agentos_memory.apply_template(link, remote_url="https://192.0.2.9:8443")


def test_apply_template_preserves_trailing_comments_and_blank_lines_on_noop_and_update(tmp_path: Path):
    """Single-line remote_url followed by blank/comment lines must be strict no-op when unchanged."""
    doc_empty = textwrap.dedent(
        """\
        memory:
          plugin:
            remote_url: ""

            # timeout setting
            timeout_seconds: 15

        # gateway section
        gateway:
          host: 0.0.0.0
        """
    )
    cfg = tmp_path / "noop.yaml"
    cfg.write_text(doc_empty, encoding="utf-8")
    assert agentos_memory.apply_template(cfg, remote_url="") is False
    assert cfg.read_text(encoding="utf-8") == doc_empty

    # Updating to a URL keeps trailing blank lines and comments intact; repeat is strict no-op.
    assert agentos_memory.apply_template(cfg, remote_url="https://memory.example.org:8443") is True
    updated = cfg.read_text(encoding="utf-8")
    assert "# timeout setting" in updated
    assert "# gateway section" in updated
    assert yaml.safe_load(updated)["memory"]["plugin"]["remote_url"] == "https://memory.example.org:8443"
    assert agentos_memory.apply_template(cfg, remote_url="https://memory.example.org:8443") is False

    # Flow/empty mapping followed by section comment must also preserve that section comment.
    flow_doc = textwrap.dedent(
        """\
        memory: {}

        # keep section comment
        gateway:
          port: 19001
        """
    )
    flow_cfg = tmp_path / "flow.yaml"
    flow_cfg.write_text(flow_doc, encoding="utf-8")
    assert agentos_memory.apply_template(flow_cfg, remote_url="https://memory.example.org:8443") is True
    flow_rendered = flow_cfg.read_text(encoding="utf-8")
    assert "# keep section comment" in flow_rendered
    assert yaml.safe_load(flow_rendered)["memory"]["plugin"]["remote_url"] == "https://memory.example.org:8443"

    # Multi-line remote_url followed by sibling comment keeps sibling comment after collapse.
    multi_doc = textwrap.dedent(
        """\
        memory:
          plugin:
            remote_url:
              - "https://stale.example:8443"

            # keep sibling comment
            enabled: true
        """
    )
    multi_cfg = tmp_path / "multi.yaml"
    multi_cfg.write_text(multi_doc, encoding="utf-8")
    assert agentos_memory.apply_template(multi_cfg, remote_url="https://memory.example.org:8443") is True
    multi_rendered = multi_cfg.read_text(encoding="utf-8")
    assert "# keep sibling comment" in multi_rendered
    assert yaml.safe_load(multi_rendered)["memory"]["plugin"]["remote_url"] == "https://memory.example.org:8443"
    assert yaml.safe_load(multi_rendered)["memory"]["plugin"]["enabled"] is True


def test_sync_users_updates_all_and_continues_on_failure(tmp_path: Path):
    alice = tmp_path / "alice/.jiuwenswarm/config/config.yaml"
    bob = tmp_path / "bob/.jiuwenswarm/config/config.yaml"
    broken = tmp_path / "carol/.jiuwenswarm/config/config.yaml"
    for p in (alice, bob):
        p.parent.mkdir(parents=True)
        p.write_text("gateway:\n  host: 0.0.0.0\n", encoding="utf-8")
    broken.mkdir(parents=True)  # directory at file path triggers OSError

    updated, unchanged, failed = agentos_memory.sync_users(
        tmp_path, remote_url="https://192.0.2.9:8443"
    )
    assert (updated, unchanged, failed) == (2, 0, 1)
    assert yaml.safe_load(alice.read_text(encoding="utf-8"))["memory"]["plugin"]["remote_url"] == "https://192.0.2.9:8443"
    assert yaml.safe_load(bob.read_text(encoding="utf-8"))["memory"]["plugin"]["remote_url"] == "https://192.0.2.9:8443"

    updated2, unchanged2, failed2 = agentos_memory.sync_users(
        tmp_path, remote_url="https://192.0.2.9:8443"
    )
    assert (updated2, unchanged2, failed2) == (0, 2, 1)


# ---------------------------------------------------------------------------
# 3. deploy/scripts/config.py parser parity (PyYAML & _parse_yaml_v2) + CLI
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_fallback", [False, True])
def test_load_agent_memory_config_parity(tmp_path: Path, monkeypatch, use_fallback: bool):
    if use_fallback:
        real_import = builtins.__import__

        def _block_yaml(name, *args, **kwargs):
            if name == "yaml":
                raise ImportError("simulated missing PyYAML")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", _block_yaml)

    cfg = tmp_path / "config.yaml"
    for empty_case in (
        "",
        'agent_memory:\n  remote_url: ""\n',
        'agent_memory:\n  remote_url: ""#tight-comment\n',
        "agent_memory:\n  remote_url:\n",
        "agent_memory:\n  remote_url: null\n",
        "agent_memory:\n  remote_url: ~\n",
        "agent_memory: null\n",
        "agent_memory: ~\n",
        "agent_memory: {}\n",
    ):
        cfg.write_text(_cluster_yaml(empty_case), encoding="utf-8")
        assert deploy_config.load_agent_memory_config(cfg) == {"remote_url": ""}, empty_case

    for valid_case in (
        'agent_memory:\n  remote_url: "https://192.0.2.8:8443/"  # shared\n',
        'agent_memory: {remote_url: "https://192.0.2.8:8443/"}\n',
    ):
        cfg.write_text(_cluster_yaml(valid_case), encoding="utf-8")
        assert deploy_config.load_agent_memory_config(cfg) == {"remote_url": "https://192.0.2.8:8443"}

    # Fragment inside quotes or unquoted must be rejected identically on both parsers.
    for bad_case in (
        'agent_memory:\n  remote_url: "http://192.0.2.8:8137"\n',
        'agent_memory:\n  remote_url: "https://192.0.2.8:8443#frag"\n',
        "agent_memory:\n  remote_url: https://192.0.2.8:8443#frag\n",
    ):
        cfg.write_text(_cluster_yaml(bad_case), encoding="utf-8")
        with pytest.raises(ValueError):
            deploy_config.load_agent_memory_config(cfg)

    # Pure-comment file must fail identically on both parsers.
    cfg.write_text("# comment only\n", encoding="utf-8")
    with pytest.raises(ValueError, match="top level must be a mapping"):
        deploy_config.load_agent_memory_config(cfg)


def test_config_cli_agent_memory_url(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        _cluster_yaml('agent_memory:\n  remote_url: "https://shared.example.org:8443/"\n'),
        encoding="utf-8",
    )
    ok = subprocess.run(
        [sys.executable, str(ROOT / "deploy/scripts/config.py"), "--config", str(cfg), "agent-memory-url"],
        capture_output=True,
        text=True,
    )
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.strip() == "https://shared.example.org:8443"

    cfg.write_text(
        _cluster_yaml('agent_memory:\n  remote_url: "http://192.0.2.8:8137"\n'),
        encoding="utf-8",
    )
    bad = subprocess.run(
        [sys.executable, str(ROOT / "deploy/scripts/config.py"), "--config", str(cfg), "agent-memory-url"],
        capture_output=True,
        text=True,
    )
    assert bad.returncode != 0


# ---------------------------------------------------------------------------
# 4. deploy/agent-runtime/configure.py integration (Swarm sync + egress origin)
# ---------------------------------------------------------------------------


def test_configure_apply_deployment_memory_and_allowed_origin(tmp_path: Path):
    cluster_cfg = tmp_path / "deploy-config.yaml"
    cluster_cfg.write_text(
        _cluster_yaml('agent_memory:\n  remote_url: "https://memory.example.org:8443/api/"\n'),
        encoding="utf-8",
    )
    gateway_cfg = tmp_path / "gateway-config.yaml"
    gateway_cfg.write_text("gateway:\n  session_map_scope: per_chat_bot_user\n", encoding="utf-8")
    users_root = tmp_path / "users"
    user_cfg = users_root / "u1/.jiuwenswarm/config/config.yaml"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text('memory:\n  plugin:\n    remote_url: ""\n', encoding="utf-8")

    runtime_configure.apply_deployment_memory(gateway_cfg, cluster_cfg, users_root=users_root)
    assert yaml.safe_load(gateway_cfg.read_text(encoding="utf-8"))["memory"]["plugin"]["remote_url"] == "https://memory.example.org:8443/api"
    assert yaml.safe_load(user_cfg.read_text(encoding="utf-8"))["memory"]["plugin"]["remote_url"] == "https://memory.example.org:8443/api"

    # Non-loopback origin added even when allowed_internal_origins starts as None.
    settings = {
        "profile": "agentos",
        "cluster_config": str(cluster_cfg),
        "network": {"allowed_internal_origins": None},
    }
    runtime_configure._apply_memory_allowed_origin(settings)
    assert settings["network"]["allowed_internal_origins"] == ["https://memory.example.org:8443"]

    # Equivalent origin (trailing slash / uppercase / default 443 port) does not duplicate.
    settings_dup = {
        "profile": "agentos",
        "cluster_config": str(cluster_cfg),
        "network": {"allowed_internal_origins": ["https://MEMORY.EXAMPLE.ORG:8443/"]},
    }
    runtime_configure._apply_memory_allowed_origin(settings_dup)
    assert settings_dup["network"]["allowed_internal_origins"] == ["https://MEMORY.EXAMPLE.ORG:8443/"]

    cluster_cfg.write_text(
        _cluster_yaml('agent_memory:\n  remote_url: "https://memory.example.org/v1"\n'),
        encoding="utf-8",
    )
    settings_443 = {
        "profile": "agentos",
        "cluster_config": str(cluster_cfg),
        "network": {"allowed_internal_origins": ["https://memory.example.org:443"]},
    }
    runtime_configure._apply_memory_allowed_origin(settings_443)
    assert settings_443["network"]["allowed_internal_origins"] == ["https://memory.example.org:443"]

    # Non-sequence allowed_internal_origins must raise instead of splitting characters.
    settings_bad_type = {
        "profile": "agentos",
        "cluster_config": str(cluster_cfg),
        "network": {"allowed_internal_origins": "https://other.example.org:8443"},
    }
    with pytest.raises(ValueError, match="allowed_internal_origins must be a list"):
        runtime_configure._apply_memory_allowed_origin(settings_bad_type)

    # Loopback HTTP memory endpoint does not alter allowed_internal_origins.
    cluster_cfg.write_text(
        _cluster_yaml('agent_memory:\n  remote_url: "http://127.0.0.1:8137"\n'),
        encoding="utf-8",
    )
    settings_loopback = {
        "profile": "agentos",
        "cluster_config": str(cluster_cfg),
        "network": {"allowed_internal_origins": []},
    }
    runtime_configure._apply_memory_allowed_origin(settings_loopback)
    assert settings_loopback["network"]["allowed_internal_origins"] == []

    # Invalid agent_memory.remote_url propagates fail-closed through retain_network_environment.
    cluster_cfg.write_text(
        _cluster_yaml('agent_memory:\n  remote_url: "http://192.0.2.8:8137"\n'),
        encoding="utf-8",
    )
    bad_settings = {
        "profile": "agentos",
        "cluster_config": str(cluster_cfg),
        "gateway": {"home": str(tmp_path / "gw-home")},
        "network": {},
    }
    with pytest.raises(ValueError, match="https://"):
        runtime_configure.retain_network_environment(bad_settings)


def test_configure_pipeline_propagates_memory_to_gateway_user_template_and_users(tmp_path: Path, monkeypatch):
    """End-to-end configure() check: cluster config -> gateway config -> user template -> existing users."""
    cluster_cfg = tmp_path / "cluster-config.yaml"
    cluster_cfg.write_text(
        _cluster_yaml('agent_memory:\n  remote_url: "https://memory.example.org:8443"\n'),
        encoding="utf-8",
    )
    gw_home = tmp_path / "gw-home"
    workspace_root = tmp_path / "workspaces"
    workspace_root.mkdir()
    users_root = tmp_path / "users"
    existing_user_cfg = users_root / "alice/.jiuwenswarm/config/config.yaml"
    existing_user_cfg.parent.mkdir(parents=True)
    existing_user_cfg.write_text("gateway:\n  host: 0.0.0.0\n", encoding="utf-8")

    token_file = tmp_path / "token"
    token_file.write_text("test-token", encoding="utf-8")
    ca_file = tmp_path / "ca.crt"
    ca_file.write_text("test-ca", encoding="utf-8")
    custom_env = tmp_path / ".env.custom"
    custom_env.write_text('MODEL_NAME="demo-model"\n', encoding="utf-8")

    settings = {
        "profile": "agentos",
        "python": sys.executable,
        "cluster_config": str(cluster_cfg),
        "business_env_file": str(custom_env),
        "workspace_root": str(workspace_root),
        "token_file": str(token_file),
        "ca_file": str(ca_file),
        "node_ingress_url": "http://node:8080",
        "gateway": {"home": str(gw_home)},
        "runtime": {},
        "network": {},
    }

    gw_config = runtime_configure.data_directory(settings) / "config/config.yaml"
    gw_env = gw_config.with_name(".env")

    def fake_init_workspace(*_args, **_kwargs):
        gw_config.parent.mkdir(parents=True, exist_ok=True)
        runtime_configure.write_yaml(gw_config, {"gateway": {}, "sandbox": {}})
        gw_env.write_text('MODEL_NAME="placeholder"\n', encoding="utf-8")

    def fake_write_user_template(value, _settings):
        path = gw_config.with_name("agentos-user-template.yaml")
        runtime_configure.write_yaml(path, value)
        return path

    monkeypatch.setenv("WORKSPACE_STORAGE_ROOT", str(users_root))
    monkeypatch.setattr(runtime_configure.subprocess, "run", fake_init_workspace)
    monkeypatch.setattr(
        runtime_configure,
        "as_full_template",
        lambda _s: {"gateway": {"adx": {}}, "sandbox": {}},
    )
    monkeypatch.setattr(runtime_configure, "gateway_config", lambda val, *a, **kw: val)
    monkeypatch.setattr(runtime_configure, "normalize_tool_inputs", lambda s: s)
    monkeypatch.setattr(runtime_configure, "check_business", lambda _s: None)
    monkeypatch.setattr(runtime_configure, "validate_user_configs", lambda *a, **kw: [])
    monkeypatch.setattr(runtime_configure, "apply_deployment_tracing", lambda *a, **kw: None)
    monkeypatch.setattr(runtime_configure, "write_user_template", fake_write_user_template)
    monkeypatch.setitem(
        sys.modules,
        "agent_gateway.extensions.adx.config",
        SimpleNamespace(MIGRATION_ERROR_FILE="adx-error.json"),
    )

    runtime_configure.configure(settings)

    gw_doc = yaml.safe_load(gw_config.read_text(encoding="utf-8"))
    tmpl_doc = yaml.safe_load(gw_config.with_name("agentos-user-template.yaml").read_text(encoding="utf-8"))
    user_doc = yaml.safe_load(existing_user_cfg.read_text(encoding="utf-8"))
    assert gw_doc["memory"]["plugin"]["remote_url"] == "https://memory.example.org:8443"
    assert tmpl_doc["memory"]["plugin"]["remote_url"] == "https://memory.example.org:8443"
    assert user_doc["memory"]["plugin"]["remote_url"] == "https://memory.example.org:8443"


# ---------------------------------------------------------------------------
# 5. deploy/agent-memory/module.sh lifecycle & security guards
# ---------------------------------------------------------------------------


def _run_module_bash(body: str, env_overrides: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    harness = textwrap.dedent(
        f"""\
        set -euo pipefail
        SCRIPT_DIR="{ROOT / 'deploy'}"
        info() {{ echo "INFO:$*"; }}
        success() {{ echo "SUCCESS:$*"; }}
        warning() {{ echo "WARN:$*"; }}
        error() {{ echo "ERROR:$*" >&2; exit 1; }}
        source "{ROOT / 'deploy/agent-memory/module.sh'}"
        """
    ) + body
    return subprocess.run(["bash", "-c", harness], env=env, capture_output=True, text=True)


def _create_fake_python(
    bin_dir: Path,
    *,
    installed_version: str | None = "0.2.0",
    has_argon2: bool = True,
    pip_fail: bool = False,
) -> Path:
    py = bin_dir / "fake-python"
    version_line = f'print("{installed_version}")' if installed_version else "raise SystemExit(1)"
    argon2_exit = "0" if has_argon2 else "1"
    pip_exit = "1" if pip_fail else "0"
    py.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import http.server
            import json
            import os
            import signal
            import sys

            args = sys.argv[1:]
            if len(args) >= 2 and args[0] == "-c" and "importlib.metadata" in args[1]:
                {version_line}
                raise SystemExit(0)
            if len(args) >= 2 and args[0] == "-c" and "import argon2" in args[1]:
                raise SystemExit({argon2_exit})
            if len(args) >= 2 and args[0] == "-m" and args[1] == "pip":
                with open(os.environ["FAKE_PIP_LOG"], "a", encoding="utf-8") as fh:
                    fh.write(" ".join(args) + "\\n")
                raise SystemExit({pip_exit})
            if len(args) >= 2 and args[0] == "-m" and args[1] == "jiuwen_memory_entry.http_server":
                host = args[args.index("--host") + 1]
                port = int(args[args.index("--port") + 1])
                env_capture = os.environ.get("FAKE_CAPTURED_ENV_FILE")
                if env_capture:
                    with open(env_capture, "w", encoding="utf-8") as fh:
                        json.dump(
                            {{"AGENT_MEMORY_ROOT_API_KEY": os.environ.get("AGENT_MEMORY_ROOT_API_KEY", "")}},
                            fh,
                        )

                class _Handler(http.server.BaseHTTPRequestHandler):
                    def do_GET(self):
                        if self.path == "/healthz":
                            self.send_response(200)
                            self.end_headers()
                            self.wfile.write(b'{{"ok":true}}')
                        else:
                            self.send_response(404)
                            self.end_headers()
                    def log_message(self, format, *a):
                        return

                httpd = http.server.HTTPServer((host, port), _Handler)
                signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
                httpd.serve_forever()
            raise SystemExit(2)
            """
        ),
        encoding="utf-8",
    )
    py.chmod(0o755)
    return py


def test_module_preflight_security_guards(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("memory_api: {}\n", encoding="utf-8")
    env_file = tmp_path / "env"
    base_env = {
        "AGENT_MEMORY_USE_SYSTEMD": "0",
        "AGENT_MEMORY_CONFIG_FILE": str(cfg),
        "AGENT_MEMORY_ENV_FILE": str(env_file),
        "AGENT_MEMORY_BIND": "127.0.0.1",
        "AGENT_MEMORY_PORT": "8137",
        "AGENT_MEMORY_AUTH_MODE": "required",
    }

    assert _run_module_bash("agent-memory_restart_preflight", base_env).returncode == 0
    assert _run_module_bash(
        "agent-memory_restart_preflight", {**base_env, "AGENT_MEMORY_AUTH_MODE": "dev"}
    ).returncode == 0

    # Reject dev mode on non-loopback bind (including 0.0.0.0 and 127.0.0.2).
    for bad_bind in ("0.0.0.0", "192.0.2.1", "127.0.0.2"):
        res = _run_module_bash(
            "agent-memory_restart_preflight",
            {**base_env, "AGENT_MEMORY_BIND": bad_bind, "AGENT_MEMORY_AUTH_MODE": "dev"},
        )
        assert res.returncode != 0
        assert "forbidden on non-loopback" in res.stderr

    # Reject required mode on non-loopback plain HTTP by default AND always in strict mode.
    res_plain = _run_module_bash(
        "agent-memory_restart_preflight",
        {**base_env, "AGENT_MEMORY_BIND": "0.0.0.0", "AGENT_MEMORY_AUTH_MODE": "required"},
    )
    assert res_plain.returncode != 0
    assert "AGENT_MEMORY_ALLOW_PLAIN_HTTP_BIND" in res_plain.stderr

    res_plain_opt_in = _run_module_bash(
        "agent-memory_restart_preflight",
        {
            **base_env,
            "AGENT_MEMORY_BIND": "192.0.2.5",
            "AGENT_MEMORY_AUTH_MODE": "required",
            "AGENT_MEMORY_ALLOW_PLAIN_HTTP_BIND": "1",
        },
    )
    assert res_plain_opt_in.returncode == 0

    res_plain_strict = _run_module_bash(
        "agent-memory_restart_preflight",
        {
            **base_env,
            "AGENT_MEMORY_BIND": "192.0.2.5",
            "AGENT_MEMORY_AUTH_MODE": "required",
            "AGENT_MEMORY_ALLOW_PLAIN_HTTP_BIND": "1",
            "AGENTOS_CERT_CA": "/run/agentos/certs/ca.crt",
        },
    )
    assert res_plain_strict.returncode != 0
    assert "forbidden in strict mode" in res_plain_strict.stderr

    # Reject dev mode under strict certificate mode.
    res_strict = _run_module_bash(
        "agent-memory_restart_preflight",
        {**base_env, "AGENT_MEMORY_AUTH_MODE": "dev", "AGENTOS_CERT_CA": "/run/agentos/certs/ca.crt"},
    )
    assert res_strict.returncode != 0
    assert "strict mode" in res_strict.stderr

    # Reject world-readable AGENT_MEMORY_ENV_FILE; accept 0600.
    env_file.write_text('AGENT_MEMORY_ROOT_API_KEY="k1"\n', encoding="utf-8")
    env_file.chmod(0o644)
    res_env_perm = _run_module_bash("agent-memory_restart_preflight", base_env)
    assert res_env_perm.returncode != 0
    assert "0600" in res_env_perm.stderr
    env_file.chmod(0o600)
    assert _run_module_bash("agent-memory_restart_preflight", base_env).returncode == 0

    # Reject invalid port and missing config.
    for bad_port in ("0", "65536", "abc"):
        res_port = _run_module_bash(
            "agent-memory_restart_preflight", {**base_env, "AGENT_MEMORY_PORT": bad_port}
        )
        assert res_port.returncode != 0
    res_missing = _run_module_bash(
        "agent-memory_restart_preflight", {**base_env, "AGENT_MEMORY_CONFIG_FILE": str(tmp_path / "nope.yaml")}
    )
    assert res_missing.returncode != 0


def test_module_install_nohup_lifecycle_env_file_ingress_and_safe_pid_guard(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pip_log = tmp_path / "pip.log"
    captured_env = tmp_path / "captured-env.json"
    fake_py = _create_fake_python(bin_dir, installed_version="0.2.0", has_argon2=True)

    agentos_root = tmp_path / "pkg"
    agentos_root.mkdir()
    wheel = agentos_root / "JiuwenMemory-0.2.0-py3-none-any.whl"
    wheel.write_bytes(b"placeholder")

    port = _free_port()
    env_file = tmp_path / "etc/agent-memory/env"
    env = {
        "AGENTOS_ROOT": str(agentos_root),
        "ADX_BUSINESS_PYTHON": str(fake_py),
        "FAKE_PIP_LOG": str(pip_log),
        "FAKE_CAPTURED_ENV_FILE": str(captured_env),
        "AGENT_MEMORY_USE_SYSTEMD": "0",
        "AGENT_MEMORY_BIND": "127.0.0.1",
        "AGENT_MEMORY_PORT": str(port),
        "AGENT_MEMORY_AUTH_MODE": "required",
        "AGENT_MEMORY_CONFIG_DIR": str(tmp_path / "etc/agent-memory"),
        "AGENT_MEMORY_CONFIG_FILE": str(tmp_path / "etc/agent-memory/config.yaml"),
        "AGENT_MEMORY_ENV_FILE": str(env_file),
        "AGENT_MEMORY_DATA_DIR": str(tmp_path / "var/lib/agent-memory"),
        "AGENT_MEMORY_RUN_DIR": str(tmp_path / "var/run/agentos"),
        "AGENT_MEMORY_LOG_DIR": str(tmp_path / "var/log/agentos"),
        "AGENT_MEMORY_PID_FILE": str(tmp_path / "var/run/agentos/agent-memory.pid"),
        "AGENT_MEMORY_LOG": str(tmp_path / "var/log/agentos/agent-memory.log"),
        "AGENT_MEMORY_HEALTH_RETRIES": "10",
        "AGENT_MEMORY_STOP_RETRIES": "5",
    }

    # 0. Missing argon2 must fail-closed when default api_key config is installed.
    no_argon2_py = _create_fake_python(bin_dir, installed_version="0.2.0", has_argon2=False)
    no_argon2_py.rename(bin_dir / "fake-python-no-argon2")
    fake_py = _create_fake_python(bin_dir, installed_version="0.2.0", has_argon2=True)
    res_no_argon2 = _run_module_bash(
        "agent-memory_install",
        {**env, "ADX_BUSINESS_PYTHON": str(bin_dir / "fake-python-no-argon2")},
    )
    assert res_no_argon2.returncode != 0
    assert "argon2-cffi" in res_no_argon2.stderr

    # 1. Install copies template with 0600 permissions inside 0700 dirs.
    res = _run_module_bash("agent-memory_install", env)
    assert res.returncode == 0, res.stderr
    cfg_file = Path(env["AGENT_MEMORY_CONFIG_FILE"])
    assert cfg_file.is_file()
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(Path(env["AGENT_MEMORY_CONFIG_DIR"]).stat().st_mode) == 0o700
    assert stat.S_IMODE(Path(env["AGENT_MEMORY_DATA_DIR"]).stat().st_mode) == 0o700
    assert "JiuwenMemory-0.2.0-py3-none-any.whl" in pip_log.read_text(encoding="utf-8")

    # 2. Re-install preserves operator config edits.
    cfg_file.write_text("# operator custom\nmemory_api: {}\n", encoding="utf-8")
    res_reinstall = _run_module_bash("agent-memory_install", env)
    assert res_reinstall.returncode == 0, res_reinstall.stderr
    assert "# operator custom" in cfg_file.read_text(encoding="utf-8")

    # 3. nohup mode honors AGENT_MEMORY_INGRESS_GATED=1 standby (does NOT start process).
    ingress_standby = bin_dir / "check-standby"
    ingress_standby.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    ingress_standby.chmod(0o755)
    res_standby = _run_module_bash(
        "agent-memory_up",
        {**env, "AGENT_MEMORY_INGRESS_GATED": "1", "AGENT_MEMORY_INGRESS_CHECK": str(ingress_standby)},
    )
    assert res_standby.returncode == 0, res_standby.stderr
    assert "will not start" in res_standby.stdout
    assert not Path(env["AGENT_MEMORY_PID_FILE"]).exists()

    # 4. nohup mode loads 0600 AGENT_MEMORY_ENV_FILE into child process without leaking to parent.
    env_file.write_text('# comment\nAGENT_MEMORY_ROOT_API_KEY="<TEST_VALUE>"\n', encoding="utf-8")
    env_file.chmod(0o600)
    try:
        res_up = _run_module_bash("agent-memory_up", env)
        assert res_up.returncode == 0, res_up.stderr + res_up.stdout
        assert Path(env["AGENT_MEMORY_PID_FILE"]).is_file()
        assert '"<TEST_VALUE>"' in captured_env.read_text(encoding="utf-8")

        res_up2 = _run_module_bash("agent-memory_up", env)
        assert res_up2.returncode == 0
        assert "already running" in res_up2.stdout

        res_status = _run_module_bash("agent-memory_status", env)
        assert res_status.returncode == 0, res_status.stderr
        assert f"agent-memory|agent-memory.service|running|http://127.0.0.1:{port}|0.2.0" in res_status.stdout

        res_down = _run_module_bash("agent-memory_down", env)
        assert res_down.returncode == 0, res_down.stderr
        assert not Path(env["AGENT_MEMORY_PID_FILE"]).exists()

        res_stopped = _run_module_bash("agent-memory_status", env)
        assert res_stopped.returncode == 0
        assert "agent-memory|agent-memory.service|stopped|no pidfile|0.2.0" in res_stopped.stdout
    finally:
        _run_module_bash("agent-memory_down", env)

    # 5. Safe PID verification: refuse to kill an unrelated live process.
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        Path(env["AGENT_MEMORY_PID_FILE"]).write_text(f"{sleeper.pid}\n", encoding="utf-8")
        res_guard = _run_module_bash("agent-memory_down", env)
        assert res_guard.returncode == 0
        assert sleeper.poll() is None, "unrelated PID must not be killed"
        assert not Path(env["AGENT_MEMORY_PID_FILE"]).exists()
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)

    # 6. Symlink pidfile rejected on up.
    bogus_target = tmp_path / "bogus-pid"
    bogus_target.write_text("12345\n", encoding="utf-8")
    Path(env["AGENT_MEMORY_PID_FILE"]).symlink_to(bogus_target)
    res_sym = _run_module_bash("agent-memory_up", env)
    assert res_sym.returncode != 0
    assert "symlink" in res_sym.stderr
    Path(env["AGENT_MEMORY_PID_FILE"]).unlink()

    # 7. Uninstall preserves data and config directories.
    data_marker = Path(env["AGENT_MEMORY_DATA_DIR"]) / "memory.sqlite3"
    data_marker.write_text("keep", encoding="utf-8")
    res_uninst = _run_module_bash("agent-memory_uninstall", env)
    assert res_uninst.returncode == 0, res_uninst.stderr
    assert data_marker.read_text(encoding="utf-8") == "keep"
    assert cfg_file.is_file()


def test_module_systemd_unit_generation_and_ingress_standby(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pip_log = tmp_path / "pip.log"
    fake_py = _create_fake_python(bin_dir, installed_version="0.2.0", has_argon2=True)

    systemctl = bin_dir / "systemctl"
    systemctl.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    systemctl.chmod(0o755)

    ingress_check = bin_dir / "agentos-check-ingress-master"
    ingress_check.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    ingress_check.chmod(0o755)

    systemd_dir = tmp_path / "systemd"
    env = {
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "AGENTOS_ROOT": str(tmp_path / "pkg"),
        "ADX_BUSINESS_PYTHON": str(fake_py),
        "FAKE_PIP_LOG": str(pip_log),
        "AGENT_MEMORY_USE_SYSTEMD": "1",
        "AGENT_MEMORY_INGRESS_GATED": "1",
        "AGENT_MEMORY_INGRESS_CHECK": str(ingress_check),
        "AGENT_MEMORY_SYSTEMD_DIR": str(systemd_dir),
        "AGENT_MEMORY_CONFIG_DIR": str(tmp_path / "etc/agent-memory"),
        "AGENT_MEMORY_CONFIG_FILE": str(tmp_path / "etc/agent-memory/config.yaml"),
        "AGENT_MEMORY_ENV_FILE": str(tmp_path / "etc/agent-memory/env"),
        "AGENT_MEMORY_DATA_DIR": str(tmp_path / "var/lib/agent-memory"),
        "AGENT_MEMORY_RUN_DIR": str(tmp_path / "var/run/agentos"),
        "AGENT_MEMORY_LOG_DIR": str(tmp_path / "var/log/agentos"),
    }
    Path(env["AGENTOS_ROOT"]).mkdir()

    res_install = _run_module_bash("agent-memory_install", env)
    assert res_install.returncode == 0, res_install.stderr
    unit_text = (systemd_dir / "agent-memory.service").read_text(encoding="utf-8")
    assert f"ExecStartPre={ingress_check}" in unit_text
    assert f"EnvironmentFile=-{env['AGENT_MEMORY_ENV_FILE']}" in unit_text
    assert "jiuwen_memory_entry.http_server" in unit_text
    assert f"Environment=AGENT_MEMORY_DATA_DIR={env['AGENT_MEMORY_DATA_DIR']}" in unit_text

    res_status = _run_module_bash("agent-memory_status", env)
    assert res_status.returncode == 0
    assert res_status.stdout.strip() == "agent-memory|agent-memory.service|n/a|not ingress master|0.2.0"


# ---------------------------------------------------------------------------
# 6. deploy/agentos.sh default MODULES invariance & read-only deploy_check
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("backend", [None, "afs", "autofs-nfs"])
def test_memory_is_opt_in_for_each_storage_backend(backend: str | None):
    selector = _load_module("storage_backend_ut", "tests/ut/test_agentos_storage_backend.py")
    modules = selector.selected_modules(backend)
    assert "jiuwenswarm" in modules
    assert "agent-memory" not in modules


def test_agentos_check_validates_memory_url(tmp_path: Path):
    cluster_non_loopback = textwrap.dedent(
        """\
        cluster:
          etcd_nodes:
            - "198.51.100.1"
          master_nodes:
            - "198.51.100.1"
          cluster_nodes:
            - "198.51.100.1"
          ingress_virtual_ip: "198.51.100.1"
        security:
          certificate_path: ""
        """
    )

    valid_home = tmp_path / "home_valid"
    valid_cfg = valid_home / ".agentos/deploy/config.yaml"
    valid_cfg.parent.mkdir(parents=True)
    valid_cfg.write_text(
        cluster_non_loopback + 'agent_memory:\n  remote_url: "https://memory.example.org:8443"\n',
        encoding="utf-8",
    )

    bad_home = tmp_path / "home_bad"
    bad_cfg = bad_home / ".agentos/deploy/config.yaml"
    bad_cfg.parent.mkdir(parents=True)
    bad_cfg.write_text(
        cluster_non_loopback + 'agent_memory:\n  remote_url: "http://192.0.2.8:8137"\n',
        encoding="utf-8",
    )

    check_valid = subprocess.run(
        ["bash", str(ROOT / "deploy/agentos.sh"), "check"],
        env={**os.environ, "HOME": str(valid_home)},
        capture_output=True,
        text=True,
    )
    assert check_valid.returncode == 0, check_valid.stderr + check_valid.stdout
    assert "agent_memory.remote_url validated: https://memory.example.org:8443" in check_valid.stdout

    check_bad = subprocess.run(
        ["bash", str(ROOT / "deploy/agentos.sh"), "check"],
        env={**os.environ, "HOME": str(bad_home)},
        capture_output=True,
        text=True,
    )
    assert check_bad.returncode != 0
    assert "Invalid agent_memory.remote_url" in (check_bad.stderr + check_bad.stdout)
