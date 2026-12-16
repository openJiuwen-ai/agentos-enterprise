"""Tool idle pause settings are translated into ADX create-time options."""
import copy
import importlib.util
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "agentos_configure", Path(__file__).resolve().parents[2] / "deploy/agent-runtime/configure.py"
)
configure = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(configure)
tool_lifecycle = configure.tool_lifecycle

PAUSE_POLICY = {
    "retention": {"kind": "ttl", "ttlSeconds": 86400},
    "timeoutSeconds": 300,
    "storage": "configured",
}


@pytest.fixture
def settings(tmp_path):
    return {
        "profile": "agentos", "python": "/business/bin/python", "ca_file": str(tmp_path / "trust.pem"),
        "business_env_file": str(tmp_path / "operator.env"),
        "tenant": "test", "namespace": "test", "ingress_url": "http://ingress.test:8080",
        "workspace_root": str(tmp_path / "users"), "gateway": {"home": str(tmp_path / "home")},
        "runtime": {"agent_runtime": "supervisor", "tool_runtime": "runsc", "python_mounts": [],
                    "node_ingress_url": "http://node-ingress.test:8080"},
    }


def sandbox(settings, **runtime):
    updated = copy.deepcopy(settings)
    updated["runtime"].update(runtime)
    return configure.gateway_config({"sandbox": {}}, updated)["sandbox"]


def test_idle_pause_becomes_adx_create_options():
    actual = tool_lifecycle({
        "tool_runtime": "runsc",
        "tool_idle_action": "pause",
        "tool_pause_policy": PAUSE_POLICY,
        "tool_failover": True,
    })
    assert actual == {
        "idle_timeout": 3600,
        "idle_action": "pause",
        "pause_policy": PAUSE_POLICY,
        "failover": True,
    }


def test_delete_leaves_the_deployment_idle_timeout():
    assert tool_lifecycle({}) == {}
    assert tool_lifecycle({"tool_idle_action": "delete", "tool_failover": True}) == {}


def test_explicit_idle_timeout_wins_for_pause():
    actual = tool_lifecycle({
        "tool_idle_action": "pause",
        "tool_idle_timeout": 30,
        "tool_pause_policy": PAUSE_POLICY,
    })
    assert actual["idle_timeout"] == 30


def test_disabled_idle_timeout_skips_pause():
    assert tool_lifecycle({
        "tool_idle_action": "pause",
        "tool_idle_timeout": 0,
        "tool_pause_policy": PAUSE_POLICY,
    }) == {}


def test_pause_degrades_to_delete_for_non_runsc():
    assert tool_lifecycle({
        "tool_runtime": "conch",
        "tool_idle_action": "pause",
        "tool_pause_policy": PAUSE_POLICY,
    }) == {}


def test_permanent_retention_and_defaults_are_accepted():
    actual = tool_lifecycle({
        "tool_idle_action": "pause",
        "tool_pause_policy": {"retention": {"kind": "forever"}},
    })
    assert actual["pause_policy"] == {
        "retention": {"kind": "forever"},
        "timeoutSeconds": 300,
        "storage": "configured",
    }


@pytest.mark.parametrize("runtime", [
    {"tool_idle_action": "keep"},
    {"tool_idle_action": "pause"},
    {"tool_idle_action": "pause", "tool_pause_policy": {"retention": {"kind": "never"}}},
    {"tool_idle_action": "pause", "tool_pause_policy": {"retention": {"kind": "ttl"}}},
    {"tool_idle_action": "pause", "tool_pause_policy": {"retention": {"kind": "ttl", "ttlSeconds": 0}}},
    {"tool_idle_action": "pause", "tool_pause_policy": {"retention": {"kind": "forever", "ttlSeconds": 1}}},
    {"tool_idle_action": "pause", "tool_pause_policy": {"retention": {"kind": "forever"}, "storage": "cluster"}},
    {"tool_idle_action": "pause", "tool_pause_policy": {"retention": {"kind": "forever"}, "timeoutSeconds": 3601}},
    {"tool_idle_action": "pause", "tool_pause_policy": {"retention": {"kind": "forever"}, "timeout_seconds": 300}},
    {"tool_idle_action": "pause", "tool_pause_policy": {"retention": {"kind": "forever"}}, "tool_failover": "yes"},
    {"tool_idle_action": "pause", "tool_idle_timeout": "30", "tool_pause_policy": {"retention": {"kind": "forever"}}},
])
def test_invalid_lifecycle_settings_are_rejected(runtime):
    with pytest.raises(ValueError):
        tool_lifecycle(runtime)


def test_gateway_config_keeps_operator_idle_timeout(settings):
    assert sandbox(settings)["idle_timeout"] == 600
    assert sandbox(settings, tool_idle_timeout=30)["idle_timeout"] == 30
    assert sandbox(settings, tool_idle_action="pause", tool_pause_policy=PAUSE_POLICY)["idle_timeout"] == 3600
    assert sandbox(settings, tool_idle_action="pause", tool_pause_policy=PAUSE_POLICY,
                   tool_idle_timeout=30)["idle_timeout"] == 30


def test_gateway_config_replaces_stale_lifecycle(settings):
    previous = {"sandbox": {"idle_timeout": 60, "idle_action": "pause",
                            "pause_policy": {"retention": {"kind": "forever"}}, "failover": True}}
    updated = copy.deepcopy(settings)
    updated["runtime"].update(tool_idle_action="pause", tool_pause_policy=PAUSE_POLICY)
    actual = configure.gateway_config(previous, updated, deployment_owned=True)["sandbox"]
    assert actual["idle_timeout"] == 3600
    assert actual["idle_action"] == "pause"
    assert actual["pause_policy"] == PAUSE_POLICY
    assert actual["failover"] is False


def _env_file(tmp_path, **values):
    path = tmp_path / ".env"
    path.write_text("".join(f'{key}="{value}"\n' for key, value in values.items()))
    return path


def test_dotenv_overrides_compose_lifecycle(tmp_path):
    config = {"sandbox": {"idle_timeout": 3600, "idle_action": "pause",
                          "pause_policy": copy.deepcopy(PAUSE_POLICY), "failover": True}}
    path = _env_file(tmp_path, TOOL_SANDBOX_PAUSE_RETENTION_SECONDS=3600,
                     TOOL_SANDBOX_PAUSE_TIMEOUT_SECONDS=120,
                     TOOL_SANDBOX_PAUSE_STORAGE="local",
                     TOOL_SANDBOX_FAILOVER="false")
    actual = configure.migrate_tool_environment(config, path)["sandbox"]
    assert actual["idle_action"] == "pause"
    assert actual["failover"] is False
    assert actual["pause_policy"] == {
        "retention": {"kind": "ttl", "ttlSeconds": 3600},
        "timeoutSeconds": 120,
        "storage": "local",
    }


def test_shipped_dotenv_matches_tool_lifecycle(settings):
    template = Path(__file__).resolve().parents[2] / "deploy/jiuwenswarm/.env.custom"
    settings["business_env_file"] = str(template)
    settings["runtime"].update(tool_idle_action="pause", tool_failover=True, tool_pause_policy=PAUSE_POLICY)
    expected = tool_lifecycle(settings["runtime"])
    configure.normalize_tool_inputs(settings)
    actual = configure.gateway_config({"sandbox": {}}, settings, deployment_owned=True)["sandbox"]
    assert {key: actual[key] for key in expected} == expected


@pytest.mark.parametrize("runtime,idle_timeout,pauses", [
    ("runsc", 3600, True),
    ("conch", 3600, False),
    ("runsc", 0, False),
])
def test_shipped_dotenv_lifecycle(tmp_path, runtime, idle_timeout, pauses):
    from dotenv import dotenv_values

    template = Path(__file__).resolve().parents[2] / "deploy/jiuwenswarm/.env.custom"
    # Read the shipped threshold unchanged for normal runsc and conch.
    values = dotenv_values(template, interpolate=False)
    if idle_timeout == 0:
        values["TOOL_SANDBOX_IDLE_TIMEOUT"] = "0"
    path = _env_file(tmp_path, **{
        key: value for key, value in values.items()
        if key.startswith(("TOOL_SANDBOX_IDLE_", "TOOL_SANDBOX_PAUSE_"))
        or key == "TOOL_SANDBOX_FAILOVER"
    })
    config = {"sandbox": {"runtime": runtime}}
    actual = configure.migrate_tool_environment(config, path)["sandbox"]
    assert actual["idle_timeout"] == idle_timeout
    if pauses:
        assert actual["idle_action"] == "pause"
        assert actual["pause_policy"] == PAUSE_POLICY
        assert actual["failover"] is True
    else:
        assert not {"idle_action", "pause_policy", "failover"}.intersection(actual)


def test_dotenv_delete_removes_lifecycle(tmp_path):
    config = {"sandbox": {"idle_action": "pause", "failover": True,
                          "pause_policy": copy.deepcopy(PAUSE_POLICY)}}
    path = _env_file(tmp_path, TOOL_SANDBOX_IDLE_ACTION="delete")
    actual = configure.migrate_tool_environment(config, path)["sandbox"]
    assert "idle_action" not in actual
    assert "pause_policy" not in actual
    assert "failover" not in actual


@pytest.mark.parametrize("values", [
    {"TOOL_SANDBOX_IDLE_ACTION": "keep"},
    {"TOOL_SANDBOX_FAILOVER": "yes"},
    {"TOOL_SANDBOX_PAUSE_RETENTION_SECONDS": "0"},
    {"TOOL_SANDBOX_PAUSE_TIMEOUT_SECONDS": "3601"},
    {"TOOL_SANDBOX_PAUSE_STORAGE": "cluster"},
])
def test_dotenv_invalid_lifecycle_is_rejected(tmp_path, values):
    config = {"sandbox": {"idle_action": "pause", "pause_policy": copy.deepcopy(PAUSE_POLICY)}}
    with pytest.raises(ValueError):
        configure.migrate_tool_environment(config, _env_file(tmp_path, **values))


def test_deployment_dotenv_lifecycle_overrides_win(settings, tmp_path):
    """Operator .env.custom values must win over deployment defaults."""
    custom = tmp_path / ".env.custom"
    custom.write_text(
        'TOOL_SANDBOX_PAUSE_RETENTION_SECONDS="3600"\n'
        'TOOL_SANDBOX_PAUSE_TIMEOUT_SECONDS="120"\n'
        'TOOL_SANDBOX_PAUSE_STORAGE="local"\n'
        'TOOL_SANDBOX_FAILOVER="false"\n'
    )
    updated = copy.deepcopy(settings)
    updated["business_env_file"] = str(custom)
    updated["runtime"].update(tool_idle_action="pause", tool_pause_policy=PAUSE_POLICY, tool_failover=True)
    actual = configure.gateway_config({"sandbox": {}}, updated, deployment_owned=True)["sandbox"]
    assert actual["idle_action"] == "pause"
    assert actual["pause_policy"] == {
        "retention": {"kind": "ttl", "ttlSeconds": 3600},
        "timeoutSeconds": 120,
        "storage": "local",
    }
    assert actual["failover"] is False
