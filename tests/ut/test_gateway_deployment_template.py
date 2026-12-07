# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AgentOS uses deployment defaults rather than the personal wheel template."""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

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
  user: <<TOOL_SANDBOX_USER>>
  cpu: <<TOOL_SANDBOX_CPU>>
  conch_sdk_config: "<<CONCH_SDK_CONFIG>>"
""")
    (package / "config.yaml").write_text(
        "cluster:\n  etcd_nodes: [gateway.example.test, worker.example.test]\n"
        "  master_nodes: [gateway.example.test]\n")
    monkeypatch.setattr(deploy, "__file__", str(package / "agent-runtime/configure.py"))
    # Keep the Server-template tests independent from the developer's installed
    # agent-gateway package; package-template selection has dedicated tests.
    monkeypatch.setattr(deploy, "_installed_gateway_template", lambda python: None)
    monkeypatch.setenv("HOME", str(tmp_path / "operator"))
    monkeypatch.setenv("ETCD_CLIENT_PORT", "32379")
    settings = deploy.deployment_context({}, {
        "ADX_CONFIG_DIR": str(tmp_path / "adx"), "ADX_INGRESS_VIP": "gateway.example.test",
        "ADX_NODE_IP": "worker.example.test", "A2X_REGISTRY_PORT": "4503",
        "ADX_GATEWAY_HOME": str(tmp_path / "gateway-home"),
    })
    return settings, template


def test_new_gateway_retains_agentos_web_proxy_defaults(deployment):
    settings, _ = deployment
    actual = deploy.gateway_template(settings)
    assert actual["channels"]["web_proxy"] == {
        "enabled": True, "auth_enabled": True,
        "listen_host": "gateway.example.test", "advertise_host": "gateway.example.test",
    }
    assert actual["channels"]["ssh"]["listen_port"] == 2223
    assert actual["gateway"]["agentos"]["registry"] == {
        "endpoint": "http://gateway.example.test:4503", "node": "worker.example.test",
    }
    assert actual["gateway"]["cron"] == {
        "store_backend": "etcd",
        "etcd_endpoints": "http://gateway.example.test:32379,http://worker.example.test:32379",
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


def test_template_honors_deployment_inputs(deployment):
    settings, _ = deployment
    Path(settings["business_env_file"]).write_text(
        'CRON_STORE_BACKEND=file\nETCD_ENDPOINTS=http://custom:12379\n'
        'SSH_PORT=2233\nAGENTOS_AUTH_SERVICE_URL=http://iam:8090\n'
        'TOOL_SANDBOX_ENABLE=false\nINGRESS_VIP=stale-node\n')
    actual = deploy.gateway_template(settings)
    assert actual["gateway"]["cron"] == {"store_backend": "file", "etcd_endpoints": "http://custom:12379"}
    assert actual["channels"]["ssh"]["listen_port"] == 2233
    assert actual["gateway"]["agentos"]["auth_service_url"] == "http://iam:8090"
    assert actual["channels"]["web_proxy"]["listen_host"] == "gateway.example.test"
    assert actual["sandbox"]["enabled"] is False


def test_installed_agent_gateway_template_is_preferred(deployment, tmp_path, monkeypatch):
    settings, template = deployment
    installed = tmp_path / "agent_gateway/resources/config.agentos.yaml"
    installed.parent.mkdir(parents=True)
    contents = template.read_text().replace(
        "    auth_service_url: <<AGENTOS_AUTH_SERVICE_URL>>",
        "    auth_service_url: <<AGENTOS_AUTH_SERVICE_URL>>\n    max_instances_per_node: 0",
    ).replace("models:\n  api_key: ${API_KEY}\n", "")
    installed.write_text(contents)
    monkeypatch.setattr(deploy, "_installed_gateway_template", lambda python: installed)

    actual = deploy.gateway_template(settings)
    assert actual["gateway"]["agentos"]["max_instances_per_node"] == 0
    assert "models" not in actual


def test_installed_template_probe_requires_the_package_file(tmp_path, monkeypatch):
    package = tmp_path / "agent_gateway"
    package.mkdir()
    (package / "__init__.py").write_text("")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))

    # Importing the package alone must not count as a template hit.
    assert deploy._installed_gateway_template(sys.executable) is None
    template = package / "resources/config.agentos.yaml"
    template.parent.mkdir()
    template.write_text("gateway: {}\n")
    assert deploy._installed_gateway_template(sys.executable) == template


def test_missing_installed_and_deployment_templates_raise(deployment):
    settings, template = deployment
    template.unlink()
    with pytest.raises(ValueError, match="Gateway deployment template is missing"):
        deploy.gateway_template(settings)


def test_source_checkout_uses_the_swarm_submodule_template(deployment):
    settings, template = deployment
    source = template.parents[3] / "jiuwenswarm/deploy/adx/conf/gateway-config.template.yaml"
    source.parent.mkdir(parents=True)
    template.rename(source)
    assert deploy.gateway_template(settings)["channels"]["web_proxy"]["enabled"] is True


def test_explicit_base_config_keeps_literal_markers(deployment, tmp_path):
    settings, _ = deployment
    custom = tmp_path / "custom.yaml"
    custom.write_text('channels: {web_proxy: {enabled: false}}\nprompt: "Keep <<USER_TEXT>> and ${MODEL_NAME}"\n')
    settings["gateway"]["base_config"] = str(custom)
    actual = deploy.gateway_template(settings)
    assert actual["channels"]["web_proxy"]["enabled"] is False
    assert actual["prompt"] == "Keep <<USER_TEXT>> and ${MODEL_NAME}"


@pytest.mark.parametrize("path", ['/srv/conch/"testing".yaml', '/srv/conch/a # b.yaml', 'line one\nline two'])
def test_dotenv_strings_cannot_change_yaml_structure(deployment, path):
    from dotenv import set_key

    settings, _ = deployment
    custom = Path(settings["business_env_file"])
    custom.touch()
    set_key(str(custom), "CONCH_SDK_CONFIG", path)
    set_key(str(custom), "TOOL_SANDBOX_USER", "on")
    set_key(str(custom), "TOOL_SANDBOX_CPU", "2500")
    actual = deploy.gateway_template(settings)
    assert actual["sandbox"]["conch_sdk_config"] == path
    assert actual["sandbox"]["user"] == "on"
    assert actual["sandbox"]["cpu"] == 2500


@pytest.mark.parametrize("contents", [None, "cluster:\n", "cluster: {}\n", "cluster: {etcd_nodes: []}\n",
                                      "cluster: {etcd_nodes: null}\n"])
def test_empty_etcd_addresses_fail_before_gateway_start(deployment, contents):
    settings, _ = deployment
    cluster = Path(settings["cluster_config"])
    if contents is None:
        cluster.unlink()
    else:
        cluster.write_text(contents)
    with pytest.raises(ValueError, match="ETCD_ENDPOINTS.*cluster.etcd_nodes"):
        deploy.gateway_template(settings)
    Path(settings["business_env_file"]).write_text("ETCD_ENDPOINTS=http://external-etcd:32379\n")
    assert deploy.gateway_template(settings)["gateway"]["cron"]["etcd_endpoints"] == "http://external-etcd:32379"
    Path(settings["business_env_file"]).write_text("CRON_STORE_BACKEND=file\n")
    assert deploy.gateway_template(settings)["gateway"]["cron"]["store_backend"] == "file"


def test_selected_inventory_wins_over_package_inventory(deployment, tmp_path):
    settings, _ = deployment
    selected = tmp_path / "selected.yaml"
    selected.write_text("cluster: {etcd_nodes: [selected-etcd.example.test]}\n")
    settings.pop("cluster_config")
    settings = deploy.deployment_context(settings, {"ADX_CLUSTER_CONFIG": str(selected)})
    assert deploy.gateway_template(settings)["gateway"]["cron"]["etcd_endpoints"] == (
        "http://selected-etcd.example.test:32379")


def test_old_bindings_use_the_persisted_inventory(deployment):
    settings, _ = deployment
    persisted = Path.home() / ".agentos/deploy/config.yaml"
    persisted.parent.mkdir(parents=True)
    persisted.write_text("cluster: {etcd_nodes: [persisted-etcd.example.test]}\n")
    settings.pop("cluster_config")
    settings = deploy.deployment_context(settings, {})
    assert deploy.gateway_template(settings)["gateway"]["cron"]["etcd_endpoints"] == (
        "http://persisted-etcd.example.test:32379")


@pytest.mark.parametrize("profile", ["agentos", "standalone"])
@pytest.mark.parametrize("model", ["", "operator-model"])
def test_configure_initializes_real_dotenv_and_user_seed(deployment, monkeypatch, profile, model):
    from dotenv import dotenv_values

    settings, _ = deployment
    settings["profile"] = profile
    settings["node_ingress_url"] = "http://node:8080"
    config = deploy.data_directory(settings) / "config/config.yaml"
    env = config.with_name(".env")
    custom = Path(settings["business_env_file"])
    custom.write_text(f'MODEL_NAME="{model}"\n')
    settings["workspace_root"] = str(config.parent / "workspaces")
    Path(settings["workspace_root"]).mkdir(parents=True)
    token = config.parent / "test-token"
    token.write_text("test-only")
    settings["token_file"] = str(token)

    def init_workspace(*args, **kwargs):
        deploy.write_yaml(config, {"gateway": {}, "sandbox": {}, "channels": {"web_proxy": {"enabled": False}}})
        env.write_text('MODEL_NAME="your-model-name"\n')

    observed = []
    def gateway_config(value, settings, environment=None, **kwargs):
        observed.append(dotenv_values(env, interpolate=False)["MODEL_NAME"])
        value.setdefault("gateway", {})["adx"] = {}
        return value

    def write_seed(value, settings):
        path = config.with_name("agentos-user-template.yaml")
        deploy.write_yaml(path, value)
        return path

    monkeypatch.setattr(deploy.subprocess, "run", init_workspace)
    monkeypatch.setattr(deploy, "normalize_tool_inputs", lambda settings: settings)
    monkeypatch.setattr(deploy, "check_business", lambda settings: None)
    monkeypatch.setattr(deploy, "validate_user_configs", lambda *args, **kwargs: [])
    monkeypatch.setattr(deploy, "gateway_config", gateway_config)
    monkeypatch.setattr(deploy, "write_user_template", write_seed)
    monkeypatch.setattr(deploy, "apply_deployment_tracing", lambda *args, **kwargs: None)
    monkeypatch.setitem(sys.modules, "jiuwenswarm.extensions.agentos.agentos_router.adx.workspace",
                        SimpleNamespace(MIGRATION_ERROR_FILE="adx-test-error.json"))
    deploy.configure(settings)
    assert observed == [model if profile == "agentos" else "your-model-name"]
    assert dotenv_values(env, interpolate=False)["MODEL_NAME"] == model
    assert dotenv_values(config.with_name("agentos-user-template.env"), interpolate=False)["MODEL_NAME"] == model
    assert deploy.read_yaml(config)["channels"]["web_proxy"]["enabled"] is (profile == "agentos")
