# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted ADX clients must never share a key registered with the Coordinator."""
import importlib.util
import ipaddress
from pathlib import Path
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[2]
RUNTIME = ROOT / "deploy/agent-runtime"
TEST_NETWORK = ipaddress.IPv4Network((0xC0000200, 24))
MASTER_ADDR = str(TEST_NETWORK[10])
WORKER_ADDR = str(TEST_NETWORK[11])


def load(name):
    spec = importlib.util.spec_from_file_location(name, RUNTIME / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("tls_mode", ["network", "mtls"])
def test_render_and_select_client_credential(tmp_path, tls_mode):
    integration = load("adx_integration")
    cluster = {"cluster": {"master_nodes": [MASTER_ADDR]}}
    values = integration.deployment_variables(cluster, WORKER_ADDR, sys.executable, tmp_path)
    values["ADX_TLS_MODE"] = tls_mode
    values["ADX_TLS_PEERS"] = '{"node:worker": "/tmp/worker.der"}'
    env = tmp_path / "deployment.env"
    integration.write_environment(env, values)
    settings = integration.load_settings(env)
    ingress, coordinator = tmp_path / "ingress.yaml", tmp_path / "coordinator.yaml"
    integration.write_ingress_config(ingress, env)
    integration.write_coordinator_config(coordinator, env)
    api = yaml.safe_load(ingress.read_text())
    control = yaml.safe_load(coordinator.read_text())["services"][0]["config"]
    if tls_mode == "mtls":
        assert control["tls"]["peers"] == {"node:worker": "/tmp/worker.der"}
    else:
        assert control["tls"] == {"mode": "network"}
    assert api["unauthenticated_tenant"] == control["unauthenticated_tenant"] == "agentos"
    assert control["bootstrap_credentials"] == []
    assert Path(settings["token_file"]).name == "agentos-client-placeholder"


@pytest.mark.parametrize("external_redis", [False, True])
def test_placeholder_retires_business_keys_and_preserves_runtime_key(tmp_path, monkeypatch, external_redis):
    creds = load("adx_credentials")
    for name in ("agentos-tenant-key", "admin-key", "runtime-control-key", "redis-password"):
        (tmp_path / name).write_text(name)
    redis_password = tmp_path / "managed-redis-password"
    redis_password.write_text("retired-redis-fixture")
    if external_redis:
        monkeypatch.setenv("ADX_REDIS_URL", "redis://external.example:6379")
    else:
        monkeypatch.delenv("ADX_REDIS_URL", raising=False)
    placeholder = tmp_path / "agentos-client-placeholder"
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected remote credential fetch"))
    for _ in range(2):
        creds.provision(tmp_path, redis_password)
    assert placeholder.read_text().strip() == "agentos-noauth-placeholder-00001"
    assert placeholder.stat().st_mode & 0o777 == 0o600
    assert not (tmp_path / "agentos-tenant-key").exists()
    assert not (tmp_path / "admin-key").exists()
    assert (tmp_path / "runtime-control-key").read_text() == "runtime-control-key"
    assert redis_password.exists() == external_redis
    assert (tmp_path / "redis-password").exists() == external_redis


@pytest.mark.parametrize(("configured", "expected_port"), [("", 6379), ("6381", 6381)])
def test_managed_redis_without_node_list_or_password(tmp_path, monkeypatch, configured, expected_port):
    integration = load("adx_integration")
    monkeypatch.delenv("ADX_REDIS_URL", raising=False)
    monkeypatch.setenv("ADX_REDIS_PORT", configured)
    cluster = {"cluster": {"master_nodes": [MASTER_ADDR]}}
    values = {}
    integration.configure_redis(values, cluster, tmp_path, WORKER_ADDR, None)
    assert values == {"ADX_DEPLOY_REDIS_URL": f"redis://{MASTER_ADDR}:{expected_port}/"}


def test_redis_tls_keeps_ca_and_external_credentials(tmp_path, monkeypatch):
    integration = load("adx_integration")
    ca = tmp_path / "fixture-ca"
    ca.write_text("fixture CA")
    for name in ("AGENTOS_CERT_CA", "AGENTOS_CERT_COMMON_CERT", "AGENTOS_CERT_COMMON_KEY", "ADX_REDIS_TLS_CA"):
        monkeypatch.setenv(name, str(ca))
    monkeypatch.delenv("ADX_REDIS_URL", raising=False)
    monkeypatch.delenv("ADX_REDIS_PORT", raising=False)
    config = {"cluster": {"master_nodes": [MASTER_ADDR]}, "security": {"certificate_path": "/certs"}}
    values = {}
    integration.configure_redis(values, config, tmp_path, MASTER_ADDR, None)
    assert values["ADX_DEPLOY_REDIS_URL"] == f"rediss://{ipaddress.IPv4Address(0x7F000001)}:6379/"
    assert Path(values["ADX_REDIS_TLS_CA"]).read_bytes() == ca.read_bytes()
    external = "rediss://client:fixture@redis.example:6380/1"
    monkeypatch.setenv("ADX_REDIS_URL", external)
    monkeypatch.setenv("ADX_REDIS_TLS_CERT", "/run/agentos/certs/internal/server.crt")
    monkeypatch.setenv("ADX_REDIS_TLS_KEY", "/run/agentos/certs/internal/server.key")
    integration.configure_redis(values, config, tmp_path, WORKER_ADDR, None)
    assert values["ADX_DEPLOY_REDIS_URL"] == external
    assert values["ADX_REDIS_TLS_CERT"] == "/run/agentos/certs/internal/server.crt"
    assert values["ADX_REDIS_TLS_KEY"] == "/run/agentos/certs/internal/server.key"
    for name in ("ADX_REDIS_TLS_CA", "ADX_REDIS_TLS_CERT", "ADX_REDIS_TLS_KEY"):
        with monkeypatch.context() as missing:
            missing.delenv(name)
            with pytest.raises(ValueError, match=f"requires {name}"):
                integration.configure_redis({}, config, tmp_path, WORKER_ADDR, None)
    monkeypatch.setenv("ADX_REDIS_URL", "redis://redis.example:6379")
    with pytest.raises(ValueError, match="must use rediss"):
        integration.configure_redis(values, config, tmp_path, WORKER_ADDR, None)


@pytest.mark.parametrize("legacy_first", [False, True])
def test_per_execution_credentials_retire_only_managed_key(tmp_path, legacy_first):
    integration = load("adx_integration")
    key = tmp_path / "secrets/runtime-control-key"
    unrelated = tmp_path / "custom"
    unrelated.write_text("preserve")
    release = tmp_path / "release"
    release.mkdir()
    manifest = release / "manifest.json"
    manifest.write_text("{}")
    if legacy_first:
        integration.prepare_runtime_control_key(release, tmp_path, key)
        assert key.is_file() and key.stat().st_mode & 0o777 == 0o600
    manifest.write_text('{"runtime_control": "execution_token"}')
    for _ in range(2):
        integration.prepare_runtime_control_key(release, tmp_path, unrelated)
        assert not key.exists()
        assert unrelated.read_text() == "preserve"
    manifest.write_text("{}")
    integration.prepare_runtime_control_key(release, tmp_path, key)
    assert key.is_file()
