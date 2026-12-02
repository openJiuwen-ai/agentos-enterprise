# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AgentOS uses deployment defaults rather than the personal wheel template."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("gateway_template_configure", ROOT / "deploy/agent-runtime/configure.py")
deploy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy)


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    package = tmp_path / "server/deploy"
    template = package / "jiuwenswarm/conf/gateway-config.template.yaml"
    template.parent.mkdir(parents=True)
    template.write_text("""channels:
  web_proxy:
    enabled: true
    auth_enabled: true
    listen_host: <<INGRESS_VIP>>
    advertise_host: <<INGRESS_VIP>>
  ssh:
    listen_port: <<SSH_PORT>>
gateway:
  agent_client: {type: agentos_router}
  cron:
    store_backend: <<CRON_STORE_BACKEND>>
    etcd_endpoints: <<ETCD_ENDPOINTS>>
  agentos:
    auth_service_url: <<AGENTOS_AUTH_SERVICE_URL>>
    registry:
      endpoint: http://<<INGRESS_VIP>>:<<REGISTRY_PORT>>
      node: <<MASTER_NODE_IP>>
models:
  api_key: ${API_KEY}
sandbox:
  enabled: <<TOOL_SANDBOX_ENABLE>>
""")
    (package / "config.yaml").write_text("cluster:\n  etcd_nodes: [192.168.77.10, 192.168.77.11]\n")
    monkeypatch.setattr(deploy, "__file__", str(package / "agent-runtime/configure.py"))
    monkeypatch.setattr(deploy, "business_environment", lambda _: {})
    settings = deploy.deployment_context({}, {
        "ADX_CONFIG_DIR": str(tmp_path / "adx"), "ADX_INGRESS_VIP": "192.168.77.10",
        "ADX_NODE_IP": "192.168.77.11", "A2X_REGISTRY_PORT": "4503",
        "ADX_GATEWAY_HOME": str(tmp_path / "gateway-home"),
    })
    return settings, template


def test_new_gateway_retains_agentos_web_proxy_defaults(deployment):
    settings, _ = deployment
    actual = deploy.gateway_template(settings)
    assert actual["channels"]["web_proxy"] == {
        "enabled": True, "auth_enabled": True,
        "listen_host": "192.168.77.10", "advertise_host": "192.168.77.10",
    }
    assert actual["channels"]["ssh"]["listen_port"] == 2223
    assert actual["gateway"]["agentos"]["registry"] == {
        "endpoint": "http://192.168.77.10:4503", "node": "192.168.77.11",
    }
    assert actual["gateway"]["cron"] == {
        "store_backend": "etcd", "etcd_endpoints": "http://192.168.77.10:32379,http://192.168.77.11:32379",
    }
    assert actual["models"]["api_key"] == "${API_KEY}"
    assert actual["sandbox"]["enabled"] is True


def test_gateway_regeneration_uses_new_template_not_installed_yaml(deployment):
    settings, template = deployment
    installed = deploy.data_directory(settings) / "config/config.yaml"
    installed.parent.mkdir(parents=True)
    installed.write_text("channels: {web_proxy: {enabled: false}}\nstale_setting: true\n")
    template.write_text(template.read_text() + "new_setting: from-template\n")
    actual = deploy.gateway_template(settings)
    assert actual["channels"]["web_proxy"]["enabled"] is True
    assert actual["new_setting"] == "from-template"
    assert "stale_setting" not in actual
    assert "enabled: false" in installed.read_text()


def test_template_honors_deployment_inputs(deployment, monkeypatch):
    settings, _ = deployment
    monkeypatch.setattr(deploy, "business_environment", lambda _: {
        "CRON_STORE_BACKEND": "file", "ETCD_ENDPOINTS": "http://custom:12379",
        "SSH_PORT": "2233", "AGENTOS_AUTH_SERVICE_URL": "http://iam:8090",
        "TOOL_SANDBOX_ENABLE": "false", "INGRESS_VIP": "stale-node",
    })
    actual = deploy.gateway_template(settings)
    assert actual["gateway"]["cron"] == {"store_backend": "file", "etcd_endpoints": "http://custom:12379"}
    assert actual["channels"]["ssh"]["listen_port"] == 2233
    assert actual["gateway"]["agentos"]["auth_service_url"] == "http://iam:8090"
    assert actual["channels"]["web_proxy"]["listen_host"] == "192.168.77.10"
    assert actual["sandbox"]["enabled"] is False


def test_missing_deployment_template_is_not_replaced_by_wheel_defaults(deployment):
    settings, template = deployment
    template.unlink()
    with pytest.raises(FileNotFoundError):
        deploy.gateway_template(settings)


def test_explicit_base_template_is_supported(deployment, tmp_path):
    settings, _ = deployment
    custom = tmp_path / "custom.yaml"
    custom.write_text("channels: {web_proxy: {enabled: false}}\n")
    settings["gateway"]["base_config"] = str(custom)
    assert deploy.gateway_template(settings)["channels"]["web_proxy"]["enabled"] is False
