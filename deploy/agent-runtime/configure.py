#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare ADX application configuration and migrate retained workspaces."""
import argparse
import copy
import json
import logging
import math
import importlib.util
import hashlib
import os
from pathlib import Path
import pwd
import re
import runpy
import shlex
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

def _default_business_env_file():
    """Return the package-relative default for deployment business overrides."""
    return Path(__file__).resolve().parents[1] / "jiuwenswarm/.env.custom"


def _business_env_file(settings):
    """Resolve the single default location for deployment business overrides."""
    return Path(settings.get("business_env_file") or _default_business_env_file())


def conch_module_enabled():
    """Internal deployment signal derived from MODULES; not a user switch."""
    if "AGENTOS_CONCH_MODULE" not in os.environ:
        return True
    return os.environ["AGENTOS_CONCH_MODULE"].strip().lower() in ("1", "true", "yes", "on")


def migration_module():
    spec = importlib.util.spec_from_file_location("agentos_deploy_migration", Path(__file__).with_name("migration.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_yaml(path, data):
    import yaml
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    owner = path.stat() if path.exists() else None
    fd, temporary = tempfile.mkstemp(prefix=".adx-config-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            if owner is not None:
                os.fchown(stream.fileno(), owner.st_uid, owner.st_gid)
            yaml.safe_dump(data, stream, allow_unicode=True, sort_keys=False)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_yaml(path):
    import yaml
    with Path(path).open() as stream:
        data = yaml.safe_load(stream)
    if not isinstance(data, dict):
        raise ValueError("configuration must be a YAML mapping")
    return data



def expand_defaults(value, variables):
    from string import Template
    if isinstance(value, dict):
        return {key: expand_defaults(item, variables) for key, item in value.items()}
    if isinstance(value, list):
        return [expand_defaults(item, variables) for item in value]
    return Template(value).substitute(variables) if isinstance(value, str) else value



def read_environment(path):
    values = {}
    for line in Path(path).read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        key, value = line.split("=", 1)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ValueError("invalid deployment environment name")
        decoded = json.loads(value)
        if not isinstance(decoded, str) or any(c in decoded for c in "\r\n\x00"):
            raise ValueError("invalid deployment environment value")
        values[key] = decoded
    return values



# AgentOS replaces these legacy deployment inputs. Other launch paths may
# still consume them, so this cleanup must remain scoped to the managed profile.
_AGENTOS_ENV_CLEANUP = (
    "YR_PYTHON_VERSION", "YR_FUNC_CODE_DIR", "FUNC_SVC_NAME", "FUNCTION_ID", "SANDBOX_TYPE",
    "MGR_CPU", "MGR_MEMORY", "MGR_MIN_INSTANCE", "MGR_MAX_INSTANCE", "MGR_CONCURRENT_NUM",
    "GATEWAY_CONCURRENCY", "GATEWAY_INVOKE_TIMEOUT",
    "ADX_GATEWAY_TOKEN", "JIUWENSWARM_ADX_API_TOKEN",
    "AGENT_GATEWAY_WEB_PLAINTEXT_HOST",  # Remove retired overrides on upgrade.
    "AGENTOS_WORKSPACE_AFFINITY", "AGENTOS_NODE_IP", "AGENTOS_WORKSPACE_API_PORT",
    "AGENTOS_WORKSPACE_API_TLS", "AGENTOS_WORKSPACE_API_TLS_CA",
    "AGENTOS_WORKSPACE_API_TLS_CERT", "AGENTOS_WORKSPACE_API_TLS_KEY",
)
_TOOL_ENV_SETTINGS = (
    ("TOOL_SANDBOX_CPU", "cpu", "cpu_limit"),
    ("TOOL_SANDBOX_MEMORY", "memory", "mem_limit"),
    ("TOOL_SANDBOX_IDLE_TIMEOUT", "idle_timeout", None),
)

_TOOL_IDLE_ACTIONS = ("delete", "pause")
_PAUSE_POLICY_FIELDS = frozenset({"retention", "timeoutSeconds", "storage"})
_PAUSE_STORAGE = ("configured", "local", "shared")


def tool_lifecycle(runtime):
    """Translate deployment idle-pause settings into tool sandbox keys.

    ADX accepts the idle action, pause policy and failover only at environment
    creation, so they must ship with the generated sandbox configuration. The
    shape is validated here because the agent-core provider rejects unknown
    fields instead of silently ignoring them.
    """
    action = runtime.get("tool_idle_action", "delete")
    if action not in _TOOL_IDLE_ACTIONS:
        raise ValueError("runtime.tool_idle_action must be delete or pause")
    failover = runtime.get("tool_failover", False)
    if not isinstance(failover, bool):
        raise ValueError("runtime.tool_failover must be a boolean")
    if action == "pause" and runtime.get("tool_runtime", "runsc") != "runsc":
        # Non-runsc backends cannot checkpoint, and the shipped default is
        # pause. Degrade instead of failing the deployment and every user
        # workspace; an explicit pause would only fail later at create time.
        logging.warning(
            "runtime.tool_idle_action=pause requires runtime.tool_runtime=runsc; "
            "using delete for %s", runtime.get("tool_runtime"),
        )
        action = "delete"
    if action != "pause":
        # Idle timeout keeps the deployment default (or TOOL_SANDBOX_IDLE_TIMEOUT).
        # Failover is dropped: it restores from a checkpoint, which only an idle
        # pause produces.
        return {}
    policy = runtime.get("tool_pause_policy")
    if not isinstance(policy, dict):
        raise ValueError("runtime.tool_pause_policy is required when tool_idle_action is pause")
    unknown = sorted(set(policy) - _PAUSE_POLICY_FIELDS)
    if unknown:
        raise ValueError("runtime.tool_pause_policy has unsupported fields: " + ", ".join(unknown))
    retention = policy.get("retention")
    if not isinstance(retention, dict):
        raise ValueError("runtime.tool_pause_policy.retention is required")
    kind = retention.get("kind")
    if kind == "forever" and set(retention) == {"kind"}:
        pass
    elif kind == "ttl" and set(retention) == {"kind", "ttlSeconds"}:
        ttl = retention["ttlSeconds"]
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl <= 0:
            raise ValueError("runtime.tool_pause_policy.retention.ttlSeconds must be a positive integer")
    else:
        raise ValueError("runtime.tool_pause_policy.retention requires kind forever or ttl with ttlSeconds")
    storage = policy.get("storage", "configured")
    if storage not in _PAUSE_STORAGE:
        raise ValueError("runtime.tool_pause_policy.storage must be configured, local or shared")
    timeout = policy.get("timeoutSeconds", 300)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 3600:
        raise ValueError("runtime.tool_pause_policy.timeoutSeconds must be between 1 and 3600")
    idle_timeout = runtime.get("tool_idle_timeout")
    if idle_timeout is None:
        # A short pause window races normal Agent reasoning time; one idle hour
        # keeps checkpoint churn bounded while still freeing idle runtimes.
        idle_timeout = 3600
    elif isinstance(idle_timeout, bool) or not isinstance(idle_timeout, int) or idle_timeout < 0:
        raise ValueError("runtime.tool_idle_timeout must be a non-negative integer when tool_idle_action is pause")
    elif idle_timeout == 0:
        # Zero disables idle reclamation, so there is nothing to pause.
        logging.warning("runtime.tool_idle_timeout=0 disables idle reclaim; idle pause is not applied")
        return {}
    return {
        "idle_timeout": idle_timeout,
        "idle_action": "pause",
        "pause_policy": {
            "retention": copy.deepcopy(retention),
            "timeoutSeconds": timeout,
            "storage": storage,
        },
        "failover": failover,
    }


def network_defaults():
    """Deployment policy defaults; node addresses are derived separately."""
    return {
        "agent_profile": "N2", "tool_profile": "N2",
        "ingress_policy_peer": "agentos-ingress.node.invalid",
        "ingress_port": 8080, "runtime_control_port": 19503,
        "allowed_internal_origins": [], "tool_origins": [],
    }


def _registry_tls_enabled(variables):
    """Whether the registry endpoint should use https:// (agentos.sh derives the switch)."""
    mode = str(variables.get("A2X_REGISTRY_TLS_ENABLED", "")).strip().lower()
    if mode in {"1", "true", "yes", "on"}:
        return True
    if mode in {"", "0", "false", "no", "off"}:
        return False
    raise ValueError("A2X_REGISTRY_TLS_ENABLED must be 0 or 1")


def _ensure_registry_tls_endpoint(config, variables):
    """Align the managed endpoint and reject an external endpoint/switch mismatch."""
    registry = (((config.get("gateway") or {}).get("agentos") or {}).get("registry"))
    if not isinstance(registry, dict):
        return config
    endpoint = str(registry.get("endpoint") or "").strip()
    if not endpoint:
        return config
    parsed = urllib.parse.urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"}:
        return config
    enabled = _registry_tls_enabled(variables)
    vip = str(variables.get("ADX_INGRESS_VIP", "127.0.0.1")).strip().lower()
    port = _positive_env_int(
        {"A2X_REGISTRY_PORT": variables.get("A2X_REGISTRY_PORT") or "4003"},
        "A2X_REGISTRY_PORT", maximum=65535,
    )
    # The managed endpoint is rendered from VIP/port; its scheme follows the
    # switch. An explicit external endpoint is not rewritten, but a scheme that
    # contradicts the switch is rejected before Gateway startup.
    managed = (parsed.hostname or "").lower() == vip and parsed.port == port
    if managed:
        scheme = "https" if enabled else "http"
        if parsed.scheme != scheme:
            registry["endpoint"] = urllib.parse.urlunsplit(parsed._replace(scheme=scheme))
        return config
    if enabled and parsed.scheme == "http":
        raise ValueError(
            f"gateway.agentos.registry.endpoint {endpoint!r} is an external http:// endpoint "
            "but A2X_REGISTRY_TLS_ENABLED is enabled; use an https:// endpoint"
        )
    if not enabled and parsed.scheme == "https":
        raise ValueError(
            f"gateway.agentos.registry.endpoint {endpoint!r} is an external https:// endpoint "
            "but A2X_REGISTRY_TLS_ENABLED is disabled; enable it with common certificate "
            "material or use an http:// endpoint"
        )
    return config


def _runtime_user_home():
    """agentos 运行用户的家目录（降权：gateway unit 以该用户运行）。"""
    try:
        return pwd.getpwnam("agentos").pw_dir
    except KeyError:
        return "/home/agentos"


def deployment_context(document, variables):
    """Combine installation facts with the existing deployment defaults."""
    from dotenv import dotenv_values

    settings = copy.deepcopy(document)
    deploy = Path(__file__).resolve().parents[1]
    config_dir = Path(variables.get("ADX_CONFIG_DIR", "/opt/adx/config"))
    workspace_file = deploy / "workspace-storage/workspace_storage.conf"
    workspace = dotenv_values(workspace_file, interpolate=False) if workspace_file.is_file() else {}
    agentos = settings.get("profile", "agentos" if "ADX_CONFIG_DIR" in variables else "standalone") == "agentos"
    for key, value in {
        "profile": "agentos" if agentos else "standalone",
        "unauthenticated_tenant": "agentos",
        "business_env_file": variables.get("ADX_BUSINESS_ENV_FILE", str(_default_business_env_file())),
        "python": variables.get("ADX_BUSINESS_PYTHON", "python" + variables.get("PYTHON_VERSION", "3.11")),
        "tenant": "agentos", "namespace": variables.get("ADX_NAMESPACE", "adx"),
        "token_file": str(config_dir / "secrets/agentos-client-placeholder"),
        "ca_file": variables.get("ADX_CA_BUNDLE_FILE", "/etc/agentos/adx-ca-bundle.pem"),
        "ingress_url": "http://127.0.0.1:8080",
        "workspace_root": variables.get("WORKSPACE_ACCESS_ROOT") or workspace.get("WORKSPACE_ACCESS_ROOT") or "/home/agentos/users",
        "shared_workspace_sqlite": agentos,
    }.items():
        settings.setdefault(key, value)
    if variables.get("AGENTOS_STORAGE_BACKEND") == "afs":
        afs_file = deploy / "afs/afs.conf"
        afs = dotenv_values(afs_file, interpolate=False) if afs_file.is_file() else {}
        settings["workspace_api_listen"] = variables.get("AFS_WORKSPACE_API_LISTEN") or afs.get("AFS_WORKSPACE_API_LISTEN")
        settings["workspace_api_enabled"] = (
            (variables.get("AFS_ENABLED") or afs.get("AFS_ENABLED")) != "no"
            and (variables.get("AFS_WORKSPACE_API_ENABLED") or afs.get("AFS_WORKSPACE_API_ENABLED") or "yes") == "yes"
        )
    else:
        settings["workspace_api_listen"] = variables.get("WORKSPACE_API_LISTEN") or workspace.get("WORKSPACE_API_LISTEN")
        settings["workspace_api_enabled"] = (
            variables.get("WORKSPACE_STORAGE_ENABLED") or workspace.get("WORKSPACE_STORAGE_ENABLED")
        ) != "no"
    if variables.get("AGENTOS_STORAGE_BACKEND") == "afs" and variables.get("ADX_TLS_MODE") == "mtls":
        settings["workspace_api_tls"] = {
            "cafile": variables["ADX_TLS_CA"],
            "certfile": variables["ADX_TLS_CERT"],
            "keyfile": variables["ADX_TLS_KEY"],
        }
    options = settings.setdefault("gateway", {})
    agentos = settings["profile"] == "agentos"
    for key, value in {
        # 降权：agentos profile 下 gateway 以 agentos 用户运行，home 跟随运行用户
        # 家目录（与 deployment.env 的 ADX_GATEWAY_HOME 同源）；standalone 保持
        # 调用者 HOME 语义不变。
        "home": variables.get("ADX_GATEWAY_HOME", _runtime_user_home() if agentos else str(Path.home())),
        "host": "0.0.0.0" if agentos else "127.0.0.1", "port": 19001,
        "web_host": "0.0.0.0" if agentos else "127.0.0.1", "web_port": 19000, "static_port": 5173,
    }.items():
        options.setdefault(key, value)
    if agentos:
        # Use the same prepared public certificate as agentos_handler.sh.
        # The node address is deliberately independent of the advertised VIP.
        options["web_tls"] = bool(variables.get("AGENTOS_CERT_PUBLIC_CERT"))
        options["node_ip"] = variables.get("ADX_NODE_IP", "")
        options["node_role"] = variables.get("SWARM_NODE_ROLE") or "master"
        if options["node_role"] not in ("master", "worker"):
            raise ValueError("SWARM_NODE_ROLE must be master or worker")
        if options["node_role"] == "worker" and not options["node_ip"].strip():
            raise ValueError("worker Gateway requires ADX_NODE_IP")
        persistent_config = Path.home() / ".agentos/deploy/config.yaml"
        settings.setdefault("cluster_config", variables.get("ADX_CLUSTER_CONFIG") or str(
            persistent_config if persistent_config.is_file() else deploy / "config.yaml"))
        vip = variables.get("ADX_INGRESS_VIP", "127.0.0.1")
        options.setdefault("advertise_host", vip)
        application = options.setdefault("agentos", {})
        application.setdefault("auth_enabled", True)
        port = _positive_env_int(
            {"A2X_REGISTRY_PORT": variables.get("A2X_REGISTRY_PORT") or "4003"},
            "A2X_REGISTRY_PORT", maximum=65535,
        )
        registry_scheme = "https" if _registry_tls_enabled(variables) else "http"
        application.setdefault("registry", {}).setdefault(
            "endpoint", f"{registry_scheme}://{vip}:{port}",
        )
        application["registry"].setdefault("node", variables.get("ADX_NODE_IP", vip))
    runtime = settings.setdefault("runtime", {})
    for key, value in {
        "user": (variables.get("WORKSPACE_USER") or workspace.get("WORKSPACE_USER") or "agentos") if agentos else pwd.getpwuid(os.getuid()).pw_name,
        "python_mounts": variables.get("ADX_PYTHON_MOUNTS", "[]"),
        "node_ingress_url": variables.get("ADX_NODE_INGRESS_URL", ""),
        "agent_runtime": "supervisor", "tool_runtime": "runsc",
        "tool_runtimes": (["runsc", "conch"] if conch_module_enabled() else ["runsc"]) if agentos else [],
        "conch_image": "agentos-tools:v1",
        "local_image_bindings_file": variables.get("ADX_LOCAL_IMAGE_BINDINGS_FILE", str(config_dir / "local-images.json")),
    }.items():
        runtime.setdefault(key, value)
    if agentos:
        runtime.setdefault("tool_image", "swr.cn-southwest-2.myhuaweicloud.com/yuanrong-dev/tool-sandbox:latest")
        runtime.setdefault("workspace_mount_options", ["rw", "disable_file_handle_sharing"])
        # Tool environments pause after one idle hour and keep the checkpoint for
        # 24 hours; operators can override these through the business dotenv.
        runtime.setdefault("tool_idle_action", "pause")
        runtime.setdefault("tool_pause_policy", {
            "retention": {"kind": "ttl", "ttlSeconds": 86400},
            "timeoutSeconds": 300,
            "storage": "configured",
        })
        runtime.setdefault("tool_failover", True)
        network = settings.setdefault("network", {})
        for key, value in network_defaults().items():
            network.setdefault(key, value)
    runtime.setdefault("runtime_control", {}).setdefault("key_file", str(config_dir / "secrets/runtime-control-key"))
    return settings


def _business_values(path):
    """Normalize aliases per source, before custom values overlay installed ones."""
    from dotenv import dotenv_values
    values = dotenv_values(path, interpolate=False) if Path(path).is_file() else {}
    for alias, name in (("FRONTEND_HOST", "WEB_STATIC_HOST"), ("FRONTEND_PORT", "WEB_STATIC_PORT"),
                        ("YR_PYTHON_VERSION", "PYTHON_VERSION")):
        if values.get(alias) and not values.get(name):
            values[name] = values[alias]
    return values


def business_environment(settings):
    """Retain the original nonempty .env.custom overrides over installed .env."""
    custom = _business_env_file(settings)
    values = _business_values(custom)
    options = settings.setdefault("gateway", {})
    if values.get("JIUWENSWARM_INSTANCE_NAME") and "SWARM_INSTANCE_NAME" not in os.environ:
        options["instance_name"] = values["JIUWENSWARM_INSTANCE_NAME"]
    installed = data_directory(settings) / "config/.env"
    retained = _business_values(installed)
    retained.update({key: value for key, value in values.items() if value})
    return retained


def _installed_gateway_template(python):
    """Locate the AgentOS template in the installed agent-gateway package."""
    script = (
        'import agent_gateway, pathlib, sys; '
        'p = pathlib.Path(agent_gateway.__file__).resolve().parent / "resources" / "config.agentos.yaml"; '
        'print(p) if p.is_file() else sys.exit(1)'
    )
    try:
        result = subprocess.run([python, "-c", script], capture_output=True, text=True, check=False)
    except OSError as error:
        logging.warning("Cannot inspect the agent-gateway package template: %s; using the Server template", error)
        return None
    lines = result.stdout.strip().splitlines()
    path = Path(lines[-1]) if lines else None
    if result.returncode == 0 and path is not None and path.is_file():
        return path
    logging.warning("agent-gateway package or resources/config.agentos.yaml is unavailable; "
                    "using the Server deployment template")
    return None


def _uses_etcd_backend(cron):
    """Match the case-insensitive backend normalization used by Gateway."""
    return str(cron.get("store_backend") or "").strip().lower() == "etcd"


def _endpoint_scheme(endpoint):
    """Return the normalized URL scheme, or empty for an invalid endpoint."""
    try:
        return urllib.parse.urlsplit(str(endpoint).strip()).scheme.lower()
    except ValueError:
        return ""


def _server_template_path(deploy):
    """Locate the Server package's full appliance template (AgentServer + Gateway)."""
    template = deploy / "jiuwenswarm/conf/gateway-config.template.yaml"
    if not template.is_file():
        # Source checkout layout; packaged installs use deploy/jiuwenswarm/conf.
        template = deploy.parent / "jiuwenswarm/deploy/adx/conf/gateway-config.template.yaml"
    return template


def _gateway_cluster_config(settings):
    path = Path(settings.get("cluster_config") or Path(__file__).resolve().parents[1] / "config.yaml")
    return read_yaml(path) if path.is_file() else {}


def _render_deployment_template(template, settings):
    """Render ``<<VAR>>`` placeholders of *template* into a configuration document."""
    options = settings.get("gateway", {})
    values = business_environment(settings)
    runtime = settings["runtime"]
    application = options.get("agentos", {})
    registry = application.get("registry", {})
    vip = options.get("advertise_host", "127.0.0.1")
    cluster_config = _gateway_cluster_config(settings)
    cluster = cluster_config.get("cluster") or {}
    etcd_port = os.environ.get("ETCD_CLIENT_PORT", "32379")
    # Strict mode serves etcd over TLS with client-cert-auth, and agentos_handler.sh
    # maps AGENT_GATEWAY_ETCD_TLS_* only for https:// endpoints.
    security = cluster_config.get("security")
    if security is None:
        security = {}
    if not isinstance(security, dict):
        raise ValueError("cluster config 'security' must be a mapping")
    strict = bool(str(security.get("certificate_path") or "").strip())
    etcd_scheme = "https" if strict else "http"
    default_etcd_endpoints = ",".join(
        f"{etcd_scheme}://{node}:{etcd_port}" for node in (cluster.get("etcd_nodes") or []))
    legacy_etcd_endpoints = ",".join(
        f"http://{node}:{etcd_port}" for node in (cluster.get("etcd_nodes") or []))
    # installed .env may contain a snapshot of the old rendered default. It is not an
    # explicit operator override, so let the current security policy correct it.
    custom_env = _business_env_file(settings)
    installed_env = data_directory(settings) / "config/.env"
    custom_etcd = _business_values(custom_env).get("ETCD_ENDPOINTS")
    installed_etcd = _business_values(installed_env).get("ETCD_ENDPOINTS")
    etcd_endpoint_source = ""
    if str(custom_etcd or "").strip():
        etcd_endpoint_source = str(custom_env)
    elif str(installed_etcd or "").strip():
        etcd_endpoint_source = str(installed_env)
    if not str(custom_etcd or "").strip() and values.get("ETCD_ENDPOINTS") == legacy_etcd_endpoints:
        values["ETCD_ENDPOINTS"] = default_etcd_endpoints
    defaults = {
        "GATEWAY_SESSION_MAP_SCOPE": options.get("session_map_scope", "per_chat_bot_user"),
        "CRON_STORE_BACKEND": "etcd",
        "ETCD_ENDPOINTS": default_etcd_endpoints,
        "AGENTOS_CODE_GRAPH_PROFILE": "off", "SSH_PORT": 2223,
        "TOOL_SANDBOX_TYPE": "adx-environment", "TOOL_SANDBOX_ENABLE": True,
        "TOOL_SANDBOX_EXECUTOR": runtime.get("tool_runtime", "runsc"),
        "TOOL_SANDBOX_IMAGE": runtime.get("tool_image", ""),
        "TOOL_SANDBOX_CPU": runtime.get("tool_cpu", 2000),
        "TOOL_SANDBOX_MEMORY": runtime.get("tool_memory", 4096),
        "TOOL_SANDBOX_USER": "", "TOOL_SANDBOX_GROUP": "",
        "CONCH_TEMPLATE_NAME": "", "CONCH_SDK_CONFIG": "",
        # Derive this only here so the final settings overlay cannot undo strict mode.
        "AGENTOS_AUTH_SERVICE_URL": application.get(
            "auth_service_url", f"https://{vip}:8088" if strict else f"http://{vip}:8090"),
        "AGENTOS_AUTH_TIMEOUT": application.get("timeout", 10),
    }
    defaults.update({key: value for key, value in values.items() if value})
    defaults.update({
        "INGRESS_VIP": vip, "MASTER_NODE_IP": registry.get("node", vip),
        "REGISTRY_PORT": urllib.parse.urlsplit(registry.get("endpoint", "http://localhost:4003")).port or 4003,
        "ADX_INGRESS_URL": settings["ingress_url"], "ADX_TENANT": settings["tenant"],
        "ADX_AGENTSERVER_IMAGE": runtime.get("agent_image", "agentos-supervisor:v1"),
        "ADX_AGENTSERVER_RUNTIME": runtime.get("agent_runtime", "supervisor"),
    })

    def lookup(key):
        if key not in defaults:
            raise ValueError(f"Missing Gateway template variable: {key}")
        return defaults[key]

    numeric = {"SSH_PORT": int, "TOOL_SANDBOX_CPU": int, "TOOL_SANDBOX_MEMORY": int,
               "AGENTOS_AUTH_TIMEOUT": float}

    def replace(value):
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace(item) for item in value]
        if not isinstance(value, str):
            return value
        whole = re.fullmatch(r"<<([A-Z][A-Z0-9_]*)>>", value)
        if whole:
            key = whole.group(1)
            item = lookup(key)
            if key in numeric:
                try:
                    return numeric[key](item)
                except (ValueError, TypeError):
                    raise ValueError(f"Invalid numeric Gateway template variable: {key}") from None
            if key == "TOOL_SANDBOX_ENABLE":
                boolean = str(item).lower()
                if boolean not in ("true", "false", "yes", "no", "on", "off"):
                    raise ValueError("TOOL_SANDBOX_ENABLE must be a boolean")
                return boolean in ("true", "yes", "on")
            return str(item)
        return re.sub(r"<<([A-Z][A-Z0-9_]*)>>", lambda match: str(lookup(match.group(1))), value)

    # Replace parsed scalar values, so quotes, newlines and YAML-like strings
    # from dotenv cannot change the document structure or its field types.
    document = read_yaml(template)
    if options.get("node_role") == "worker":
        channels = document.get("channels") or {}
        for name, field in (("ssh", "listen_host"), ("web_proxy", "listen_host"), ("web_proxy", "advertise_host")):
            channel = channels.get(name)
            if isinstance(channel, dict) and channel.get(field) == "<<INGRESS_VIP>>":
                channel[field] = options["node_ip"]
    rendered = validate_gateway_cron(replace(document))
    cron = (rendered.get("gateway") or {}).get("cron") or {}
    if strict and _uses_etcd_backend(cron):
        # An explicit plaintext endpoint conflicts with strict mode. Reject it rather
        # than silently rewriting an operator-provided address.
        endpoints = cron.get("etcd_endpoints") or []
        if isinstance(endpoints, str):
            endpoints = endpoints.split(",")
        if any(_endpoint_scheme(endpoint) != "https" for endpoint in endpoints):
            source = etcd_endpoint_source or "the rendered Gateway template"
            raise ValueError(
                "security.certificate_path requires https:// ETCD_ENDPOINTS; "
                f"{source} provides {cron.get('etcd_endpoints')!r}, while the current "
                f"deployment renders {default_etcd_endpoints!r}; update or remove that "
                "value, or set an explicit https:// override"
            )
    return rendered


def gateway_template(settings):
    """Render the managed Gateway YAML from the AgentOS deployment template.

    Prefer the template shipped with agent-gateway so Gateway-owned keys have
    one source of truth; the Server package template remains a fallback. The
    wheel's personal-workspace config.yaml is never used. Existing user
    workspaces are migrated separately and keep their business settings.
    """
    options = settings.get("gateway", {})
    deploy = Path(__file__).resolve().parents[1]
    if options.get("base_config"):
        # Explicit base_config is already YAML, including any literal <<text>>.
        return validate_gateway_cron(read_yaml(options["base_config"]))
    template = _installed_gateway_template(settings["python"])
    if template is None:
        template = _server_template_path(deploy)
    if not template.is_file():
        raise ValueError(f"Gateway deployment template is missing: {template}; "
                         "install agent-gateway with its AgentOS template, use the Server deployment package, "
                         "or initialize the Swarm submodule")
    return _render_deployment_template(template, settings)


def _overlay_gateway_template(document, overlay):
    """Apply Gateway-owned keys to the Server's full appliance document.

    Recurse into mappings so Gateway can extend a shared section without
    replacing its AgentServer-owned siblings. Scalar and list values from the
    Gateway template replace their full-template counterparts.
    """
    for key, value in overlay.items():
        current = document.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            _overlay_gateway_template(current, value)
        else:
            document[key] = value
    return document


def as_full_template(settings):
    """Render the shared appliance document from both component templates.

    The Server full template supplies AgentServer sections. The installed
    agent-gateway template is overlaid afterward so Gateway owns its settings
    without losing AgentServer sections or duplicating them in both templates.
    """
    options = settings.get("gateway", {})
    if options.get("base_config"):
        # Explicit base_config is already YAML, including any literal <<text>>.
        return validate_gateway_cron(read_yaml(options["base_config"]))
    template = _server_template_path(Path(__file__).resolve().parents[1])
    if not template.is_file():
        raise ValueError(f"AgentServer deployment template is missing: {template}; "
                         "use the Server deployment package, or initialize the Swarm submodule")
    document = _render_deployment_template(template, settings)
    installed = _installed_gateway_template(settings["python"])
    if installed is not None:
        # If a legacy package falls back to the full Server template for
        # gateway_template(), reapplying that same document is unnecessary.
        if installed != template:
            _overlay_gateway_template(document, _render_deployment_template(installed, settings))
    return document


def validate_gateway_cron(config):
    cron = (config.get("gateway") or {}).get("cron") or {}
    if _uses_etcd_backend(cron):
        endpoints = cron.get("etcd_endpoints") or []
        if isinstance(endpoints, str):
            endpoints = endpoints.split(",")
        if not any(str(endpoint).strip() for endpoint in endpoints):
            raise ValueError("gateway.cron.store_backend=etcd requires etcd_endpoints; "
                             "set ETCD_ENDPOINTS or configure cluster.etcd_nodes")
    return config


def _positive_env_int(values, name, *, maximum=None):
    try:
        value = int(values[name])
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None
    if value <= 0 or (maximum is not None and value > maximum):
        limit = f" from 1 to {maximum}" if maximum is not None else " greater than zero"
        raise ValueError(f"{name} must be an integer{limit}")
    return value


def normalize_tool_inputs(settings):
    """Resolve deployment dotenv inputs once for image preparation and config generation."""
    if settings.get("profile", "standalone") != "agentos":
        return settings
    values = business_environment(settings)
    runtime = settings.setdefault("runtime", {})
    for name, key in (("AGENTOS_BUILTIN_AGENT_CPU", "cpu"), ("AGENTOS_BUILTIN_AGENT_MEMORY", "memory")):
        if values.get(name):
            runtime[key] = _positive_env_int(values, name)
    config = data_directory(settings) / "config/config.yaml"
    sandbox = (read_yaml(config).get("sandbox") or {}) if config.is_file() else {}
    migration = migration_module()
    selector = migration.tool_image_source(sandbox, values)
    default = runtime.get("tool_runtime", "runsc")
    selected = migration.tool_source_runtime(selector, default)
    fallback = selected == "conch" and not conch_module_enabled()
    if fallback:
        logging.warning("Conch is absent from AGENTOS_MODULES; using runsc for the default tool sandbox")
        if default == "conch":
            runtime.pop("tool_image", None)
        selector.pop("image", None)
    runtime["tool_runtime"] = "runsc" if fallback else selected
    runtime["_tool_inputs_normalized"] = True
    runtime["_conch_tool_fallback"] = fallback
    for key in ("image", "cpu", "memory", "idle_timeout", "user", "group", "enabled"):
        if key in selector:
            runtime["tool_" + key] = selector[key]
    return settings


def retain_gateway_environment(settings):
    """Keep application listener inputs independent of the ADX replacement."""
    if settings.get("profile", "standalone") != "agentos":
        return
    values = business_environment(settings)
    options = settings["gateway"]
    for name, key in (("GATEWAY_HOST", "host"), ("GATEWAY_PORT", "port"),
                      ("WEB_HOST", "web_host"), ("WEB_PORT", "web_port"),
                      ("WEB_STATIC_HOST", "static_host"), ("WEB_STATIC_PORT", "static_port")):
        value = values.get(name)
        if value:
            options[key] = int(value) if key.endswith("port") else value
    if values.get("GATEWAY_SESSION_MAP_SCOPE"):
        options["session_map_scope"] = values["GATEWAY_SESSION_MAP_SCOPE"]
    application = options.get("agentos")
    if isinstance(application, dict) and values.get("AGENTOS_AUTH_SERVICE_URL"):
        application["auth_service_url"] = values["AGENTOS_AUTH_SERVICE_URL"]
    if isinstance(application, dict) and values.get("AGENTOS_AUTH_TIMEOUT"):
        try:
            timeout = float(values["AGENTOS_AUTH_TIMEOUT"])
        except ValueError:
            raise ValueError("AGENTOS_AUTH_TIMEOUT must be a positive number") from None
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("AGENTOS_AUTH_TIMEOUT must be a positive number")
        application["timeout"] = timeout


def retain_network_environment(settings):
    """Read independent role profiles and extra origins from deployment dotenv."""
    if settings.get("profile", "standalone") != "agentos":
        return
    values = business_environment(settings)
    network = settings.setdefault("network", {})
    for name, key in (("AGENTOS_AGENT_NETWORK_PROFILE", "agent_profile"),
                      ("TOOL_SANDBOX_NETWORK_PROFILE", "tool_profile")):
        value = values.get(name)
        if value:
            if value not in ("N0", "N1", "N2"):
                raise ValueError(name + " must be N0, N1 or N2")
            network[key] = value
    for name, key in (("AGENTOS_ALLOWED_INTERNAL_ORIGINS", "allowed_internal_origins"),
                      ("TOOL_SANDBOX_ALLOWED_ORIGINS", "tool_origins")):
        value = values.get(name)
        if value:
            try:
                origins = json.loads(value)
            except ValueError:
                raise ValueError(name + " must be a JSON list of URL strings") from None
            if not isinstance(origins, list) or any(not isinstance(origin, str) for origin in origins):
                raise ValueError(name + " must be a JSON list of URL strings")
            network[key] = origins
    _apply_memory_allowed_origin(settings)


def _origin_key(value):
    try:
        parsed = urllib.parse.urlsplit(str(value).strip())
        host = (parsed.hostname or "").lower()
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError:
        return None
    if not parsed.scheme or not host:
        return None
    return (parsed.scheme.lower(), host, port)


def _load_memory_integration(cluster_config):
    """Return ``(remote_url, memory_helper_dict)`` or ``("", None)`` when disabled/absent."""
    if not cluster_config.is_file():
        return "", None
    helpers = Path(__file__).resolve().parents[1] / "scripts"
    config_script = helpers / "config.py"
    memory_script = helpers / "agentos_memory.py"
    if not config_script.is_file() or not memory_script.is_file():
        document = read_yaml(cluster_config)
        section = document.get("agent_memory") if isinstance(document, dict) else None
        if not section:
            return "", None
        if not isinstance(section, dict):
            raise ValueError("Invalid config: 'agent_memory' must be a mapping")
        raw_url = section.get("remote_url", "")
        if raw_url is None or (isinstance(raw_url, str) and not raw_url.strip()):
            return "", None
        raise FileNotFoundError(
            f"agent_memory.remote_url is configured but helper scripts are missing under {helpers}"
        )
    parser = runpy.run_path(str(config_script))
    remote_url = parser["load_agent_memory_config"](cluster_config)["remote_url"]
    memory_helper = runpy.run_path(str(memory_script))
    return remote_url, memory_helper


def _apply_memory_allowed_origin(settings):
    """Add non-loopback agent_memory.remote_url origin to AgentServer allowed_internal_origins."""
    cluster_config = Path(
        settings.get("cluster_config") or Path(__file__).resolve().parents[1] / "config.yaml"
    )
    remote_url, memory_helper = _load_memory_integration(cluster_config)
    if not remote_url or memory_helper is None:
        return
    origin = memory_helper["extract_allowed_origin"](remote_url)
    if not origin:
        return
    network = settings.setdefault("network", {})
    raw_origins = network.get("allowed_internal_origins")
    if raw_origins is None:
        origins = []
    elif isinstance(raw_origins, (list, tuple, set)):
        origins = list(raw_origins)
    else:
        raise ValueError("network.allowed_internal_origins must be a list of URL strings")
    target_key = _origin_key(origin)
    existing_keys = {_origin_key(item) for item in origins}
    if target_key not in existing_keys:
        origins.append(origin)
        network["allowed_internal_origins"] = origins


def migrate_python_environment(path):
    """Convert the retired Python variable at upgrade time, not in launchers."""
    from dotenv import dotenv_values, set_key, unset_key
    path = Path(path)
    if not path.is_file():
        return
    values = dotenv_values(path, interpolate=False)
    if "YR_PYTHON_VERSION" in values:
        owner = path.stat()
        if not values.get("PYTHON_VERSION") and values["YR_PYTHON_VERSION"]:
            set_key(str(path), "PYTHON_VERSION", values["YR_PYTHON_VERSION"])
        unset_key(str(path), "YR_PYTHON_VERSION")
        os.chown(path, owner.st_uid, owner.st_gid)
        path.chmod(owner.st_mode & 0o777)


def _tool_lifecycle_env_overrides(values, sandbox):
    """Apply operator lifecycle overrides from the business dotenv to the YAML."""
    names = (
        "TOOL_SANDBOX_IDLE_ACTION",
        "TOOL_SANDBOX_FAILOVER",
        "TOOL_SANDBOX_PAUSE_RETENTION_SECONDS",
        "TOOL_SANDBOX_PAUSE_TIMEOUT_SECONDS",
        "TOOL_SANDBOX_PAUSE_STORAGE",
    )
    raw = {name: (values.get(name) or "").strip() for name in names}
    if not any(raw.values()):
        return sandbox
    action = raw["TOOL_SANDBOX_IDLE_ACTION"] or sandbox.get("idle_action", "delete")
    if action not in _TOOL_IDLE_ACTIONS:
        raise ValueError("TOOL_SANDBOX_IDLE_ACTION must be delete or pause")
    failover_raw = raw["TOOL_SANDBOX_FAILOVER"].lower()
    if failover_raw and failover_raw not in ("true", "false"):
        raise ValueError("TOOL_SANDBOX_FAILOVER must be true or false")
    failover = failover_raw == "true" if failover_raw else bool(sandbox.get("failover", False))
    if action == "pause" and sandbox.get("runtime", "runsc") != "runsc":
        logging.warning("TOOL_SANDBOX_IDLE_ACTION=pause requires runsc; using delete for %s", sandbox["runtime"])
        action = "delete"
    if action == "pause" and sandbox.get("idle_timeout") == 0:
        logging.warning("TOOL_SANDBOX_IDLE_TIMEOUT=0 disables idle reclaim; idle pause is not applied")
        action = "delete"
    if action != "pause":
        # Idle deletion leaves neither a checkpoint nor a failover restore source.
        for key in ("idle_action", "pause_policy", "failover"):
            sandbox.pop(key, None)
        return sandbox
    policy = copy.deepcopy(sandbox.get("pause_policy") or {})
    retention = raw["TOOL_SANDBOX_PAUSE_RETENTION_SECONDS"]
    if retention:
        try:
            ttl = int(retention)
        except ValueError:
            raise ValueError("TOOL_SANDBOX_PAUSE_RETENTION_SECONDS must be an integer") from None
        if ttl <= 0:
            raise ValueError("TOOL_SANDBOX_PAUSE_RETENTION_SECONDS must be positive")
        policy["retention"] = {"kind": "ttl", "ttlSeconds": ttl}
    timeout = raw["TOOL_SANDBOX_PAUSE_TIMEOUT_SECONDS"]
    if timeout:
        try:
            value = int(timeout)
        except ValueError:
            raise ValueError("TOOL_SANDBOX_PAUSE_TIMEOUT_SECONDS must be an integer") from None
        if not 1 <= value <= 3600:
            raise ValueError("TOOL_SANDBOX_PAUSE_TIMEOUT_SECONDS must be between 1 and 3600")
        policy["timeoutSeconds"] = value
    storage = raw["TOOL_SANDBOX_PAUSE_STORAGE"]
    if storage:
        if storage not in _PAUSE_STORAGE:
            raise ValueError("TOOL_SANDBOX_PAUSE_STORAGE must be configured, local or shared")
        policy["storage"] = storage
    if not isinstance(policy.get("retention"), dict):
        raise ValueError("TOOL_SANDBOX_PAUSE_RETENTION_SECONDS is required when idle action is pause")
    sandbox["idle_action"] = "pause"
    sandbox["pause_policy"] = policy
    sandbox["failover"] = failover
    return sandbox


def migrate_tool_environment(config, path):
    """Apply supported dotenv resource inputs to the prepared YAML."""
    from dotenv import dotenv_values

    if not Path(path).is_file():
        return config
    values = dotenv_values(path, interpolate=False)
    sandbox = config["sandbox"]
    # gateway_config resolved the image using the original backend already.
    # Reapplying it here would turn a Conch reference back into a Docker image.
    for name, key, limit in _TOOL_ENV_SETTINGS:
        raw = values.get(name)
        if raw is None or not raw.strip():
            continue
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"{name} must be an integer before migration") from None
        if value < 0 or (key != "idle_timeout" and value == 0):
            raise ValueError(f"{name} is outside the supported ADX range")
        sandbox[key] = value
        if limit and sandbox.get(limit):
            sandbox[limit] = max(sandbox[limit], value)
    _tool_lifecycle_env_overrides(values, sandbox)
    return config


def local_image_bindings(runtime):
    path = runtime.get("local_image_bindings_file")
    bindings = json.loads(Path(path).read_text()) if path else runtime.get("local_image_bindings")
    bindings = json.loads(bindings) if isinstance(bindings, str) else bindings
    if bindings is None:
        return None
    if not isinstance(bindings, dict) or not isinstance(bindings.get("images", {}), dict):
        raise ValueError("Local image bindings must contain an images mapping")
    bindings = copy.deepcopy(bindings)
    for reference, value in bindings.get("images", {}).items():
        if isinstance(value, str):
            value = bindings.get("templates", {}).get(value)
        if (not isinstance(value, dict) or not isinstance(value.get("path"), str)
                or not value["path"].startswith("/")):
            raise ValueError(f"Image {reference} must have a prepared Local rootfs")
        if value.get("env") is not None and (not isinstance(value["env"], dict)
                or any(not isinstance(k, str) or not isinstance(v, str) for k, v in value["env"].items())):
            raise ValueError(f"Image {reference} environment must contain string values")
        bindings["images"][reference] = value
    bindings.pop("templates", None)
    return bindings


def gateway_config(config, settings, environment=None, *, deployment_owned=False, migration_defaults=None,
                   source_sandbox=None):
    config = copy.deepcopy(config)
    migration = migration_module()
    values = {}
    if environment and Path(environment).is_file():
        from dotenv import dotenv_values
        values = dotenv_values(environment, interpolate=False)
    if deployment_owned and settings.get("profile", "standalone") == "agentos":
        values = business_environment(settings)
        if settings.get("gateway", {}).get("web_tls"):
            proxy = (config.get("channels") or {}).get("web_proxy")
            if isinstance(proxy, dict) and proxy.get("enabled"):
                proxy["listen_host"] = "127.0.0.1"
    config["sandbox"] = migration.tool_image_source(config.get("sandbox") or {}, values)
    runtime = settings["runtime"]
    conch_enabled = conch_module_enabled()
    conch_source = (
        migration.tool_source_runtime(config["sandbox"], runtime.get("tool_runtime", "runsc")) == "conch"
        or (values.get("TOOL_SANDBOX_EXECUTOR") or "").strip().lower() == "conch"
    )
    network = settings.get("network", {})
    from agent_gateway.extensions.adx.network import network_profile
    from agent_gateway.extensions.adx.config import DEFAULT_RESTART_POLICY, normalize_restart_policy
    agent_profile = network_profile(network.get("agent_profile", "N2"))
    tool_profile = network_profile(network.get("tool_profile", "N2"))
    tool_runtimes = runtime.get("tool_runtimes", [runtime.get("tool_runtime", "runsc")])
    if not isinstance(tool_runtimes, list) or any(value not in ("runsc", "conch") for value in tool_runtimes):
        raise ValueError("runtime.tool_runtimes must list runsc/conch backends")
    tool_runtimes = [*tool_runtimes, runtime.get("tool_runtime", "runsc")]
    if not conch_enabled:
        fallback = runtime.get("_conch_tool_fallback", False)
        if runtime.get("tool_runtime", "runsc") == "conch":
            logging.warning("Conch is absent from AGENTOS_MODULES; using runsc for the default tool sandbox")
            runtime = {**runtime, "tool_runtime": "runsc"}
            runtime.pop("tool_image", None)
            tool_runtimes.append("runsc")
            fallback = True
        tool_runtimes = [value for value in tool_runtimes if value != "conch"]
        if conch_source or deployment_owned and fallback:
            if source_sandbox is not None:
                retained = migration.tool_image_source(source_sandbox, values)
                for key in ('cpu', 'cpu_limit', 'memory', 'mem_limit'):
                    if key in retained:
                        config['sandbox'][key] = retained[key]
            config["sandbox"] = migration.default_runsc_source(config["sandbox"], runtime.get("tool_image"))
            if migration_defaults is not None:
                migration_defaults['_conch_to_runsc'] = True
            logging.warning("Migrating historical Conch tools to runsc with the deployment default image")
    gateway = config.setdefault("gateway", {})
    gateway["agent_client"] = {"type": "agentos_router", "agent_namespace": settings["namespace"]}
    adx_options = gateway.get("adx") or {}
    previous_launch = adx_options.get("builtin_launch") or {}
    gateway["adx"] = {key: copy.deepcopy(adx_options[key]) for key in
                      ("connect_timeout_seconds", "ssh_user", "ssh_known_hosts", "restart_policy")
                      if key in adx_options}
    gateway["adx"].setdefault("connect_timeout_seconds", 180)
    gateway["adx"]["restart_policy"] = normalize_restart_policy(runtime.get(
        "agent_restart_policy", gateway["adx"].get("restart_policy", DEFAULT_RESTART_POLICY)))
    ingress_url = str(settings["ingress_url"])
    parsed_ingress = urllib.parse.urlsplit(ingress_url)
    allow_loopback_http = parsed_ingress.scheme == "http" and parsed_ingress.hostname in {
        "127.0.0.1", "::1", "localhost",
    }
    gateway["adx"].update({
        "ingress_url": ingress_url, "tenant": settings["tenant"],
        "token_env": "ADX_TOKEN",
        "runtime_class": runtime.get("agent_runtime", "supervisor"), "builtin_process_from_image": True,
        "workspace_target": "/home/agentos", "allow_loopback_http": allow_loopback_http,
    })
    if runtime.get("agent_image"):
        gateway["adx"]["builtin_image"] = runtime["agent_image"]
    elif runtime.get("agent_runtime", "supervisor") == "supervisor":
        gateway["adx"]["builtin_image"] = "agentos-supervisor:v1"
    if runtime.get("agent_runtime") == "runsc":
        mounts = runtime.get("python_mounts", [])
        if isinstance(mounts, str):
            mounts = json.loads(mounts)
        mounts = [*mounts, {"type": "bind", "host_path": settings["ca_file"], "target": settings["ca_file"], "options": ["ro"]}]
        gateway["adx"]["builtin_process_from_image"] = False
        gateway["adx"]["builtin_launch"] = {
            "process": {"commands": [[settings["python"], "-m", "jiuwenswarm.server.app_agentserver", "--port", "18092"]], "cwd": "/home/agentos"},
            "mounts": [*mounts, {"type": "bind", "host_path": "/etc/agentos/sandboxd/node-context.json",
                "target": "/run/agentos/node.json", "options": ["ro"]}],
            "env": {"HOME": "/home/agentos", "JIUWENSWARM_HOME": "/home/agentos", "AGENT_SERVER_HOST": "0.0.0.0",
                "PATH": str(Path(settings["python"]).parent) + ":/usr/local/bin:/usr/bin:/bin",
                "PYTHONDONTWRITEBYTECODE": "1", "SSL_CERT_FILE": settings["ca_file"], "JIUWENSWARM_ADX_NODE_CONTEXT_FILE": "/run/agentos/node.json"},
            "network": {"ingress_url": runtime["node_ingress_url"],
                "profile": agent_profile,
                "blocked_cidrs": network.get("blocked_cidrs", []),
                "ingress_policy_peer": settings.get("network", {}).get("ingress_policy_peer"),
                "allowed_internal_origins": settings.get("network", {}).get("allowed_internal_origins", [])}}
        if "workspace_mount_options" in runtime:
            gateway["adx"]["builtin_launch"]["workspace_mount_options"] = copy.deepcopy(runtime["workspace_mount_options"])
    gateway.setdefault("agentos", {})["workspace_root"] = settings["workspace_root"]
    account = pwd.getpwnam(runtime["user"]) if runtime.get("user") else pwd.getpwuid(os.getuid())
    migrate_adx_sandbox = migration.migrate_adx_sandbox
    if deployment_owned:
        # Older generated Gateway files also injected AgentServer's Python into
        # tools. Remove those exact defaults while retaining explicit mounts.
        previous_python_mounts = runtime.get("python_mounts", [])
        if isinstance(previous_python_mounts, str):
            previous_python_mounts = json.loads(previous_python_mounts)
        previous_ca = previous_launch.get("env", {}).get("SSL_CERT_FILE")
        previous_python_mounts = [*previous_python_mounts, *(
            mount for mount in previous_launch.get("mounts", [])
            if mount.get("target") not in (settings["ca_file"], previous_ca, "/run/agentos/node.json"))]
        sandbox = config["sandbox"]
        if isinstance(sandbox.get("mounts"), list):
            sandbox["mounts"] = [mount for mount in sandbox["mounts"] if mount not in previous_python_mounts]
        tool_environment = sandbox.get("env")
        previous_paths = {str(Path(settings["python"]).parent) + ":/usr/local/bin:/usr/bin:/bin",
                          previous_launch.get("env", {}).get("PATH")}
        if isinstance(tool_environment, dict) and "PATH" in tool_environment and tool_environment["PATH"] in previous_paths:
            tool_environment.pop("PATH")
    if deployment_owned and runtime.get("tool_runtime", "runsc") == "runsc":
        # The Gateway file is generated output. User workspace policies are
        # merged separately and must retain their explicit restrictions.
        config["sandbox"].pop("network", None)
    if deployment_owned:
        # Lifecycle policy is regenerated from deployment settings on every run;
        # stale values from a previous configuration must not win the merge.
        for key in ("idle_timeout", "idle_action", "pause_policy", "failover"):
            config["sandbox"].pop(key, None)
    defaults = {
        "enabled": runtime.get("tool_enabled", True), "type": "adx-environment",
        "runtime": runtime.get("tool_runtime", "runsc"),
        "cpu": runtime.get("tool_cpu", 2000), "memory": runtime.get("tool_memory", 4096),
        "cpu_limit": runtime.get("tool_cpu", 2000), "mem_limit": runtime.get("tool_memory", 4096),
        "idle_timeout": runtime.get("tool_idle_timeout", 600),
        "user": runtime.get("tool_user", str(account.pw_uid)), "group": runtime.get("tool_group", str(account.pw_gid)),
        "restart_policy": copy.deepcopy(runtime.get("tool_restart_policy", DEFAULT_RESTART_POLICY)),
        "connection": {"verify_tls": True},
    }
    defaults.update(tool_lifecycle(runtime))
    if runtime.get("tool_image"):
        defaults["image"] = runtime["tool_image"]
    runsc_defaults = None
    if "runsc" in tool_runtimes:
        mounts = [{"type": "bind", "host_path": settings["ca_file"], "target": settings["ca_file"], "options": ["ro"]}]
        from agent_gateway.extensions.adx.network import tool_policy
        runsc_defaults = {"runtime": "runsc", "mounts": mounts,
            "env": {"SSL_CERT_FILE": settings["ca_file"]},
            "runtime_identity": {"user": str(account.pw_uid), "group": str(account.pw_gid), "name": account.pw_name},
            "network": (copy.deepcopy(runtime["tool_network"]) if runtime.get("tool_network") is not None
                        else tool_policy(network.get("tool_origins", []), profile=tool_profile,
                                         blocked_cidrs=network.get("blocked_cidrs", [])))}
        if defaults["runtime"] == "runsc":
            defaults.update(copy.deepcopy(runsc_defaults))
    if "conch" in tool_runtimes:
        defaults["conch_image"] = runtime.get("conch_image") or (
            runtime.get("tool_image") if runtime.get("tool_runtime") == "conch" else None
        ) or "agentos-tools:v1"
    if runsc_defaults is not None:
        defaults["runtime_defaults"] = {"runsc": runsc_defaults}
        if "conch" in tool_runtimes:
            defaults["runtime_defaults"]["conch"] = {"runtime": "conch", "image": defaults["conch_image"]}
    if runtime.get("tool_network") is not None:
        defaults["network"] = copy.deepcopy(runtime["tool_network"])
    if settings.get("profile", "standalone") != "agentos":
        defaults["url"] = "${JIUWENSWARM_ADX_NODE_INGRESS_URL}"
    bindings = local_image_bindings(runtime)
    if bindings is not None:
        if runsc_defaults is not None:
            defaults["local_images"] = copy.deepcopy(bindings.get("images", {}))
            defaults["runtime_defaults"]["runsc"]["local_images"] = copy.deepcopy(bindings.get("images", {}))
            defaults["legacy_conch_default_images"] = copy.deepcopy(bindings.get("legacy_conch_default_images", []))
        if runtime.get("agent_runtime") == "runsc" and runtime.get("agent_image"):
            prepared = bindings.get("images", {}).get(runtime["agent_image"])
            if (not isinstance(prepared, dict) or not isinstance(prepared.get("path"), str)
                    or not prepared["path"].startswith("/")):
                raise ValueError("The builtin Agent image must have a prepared Local rootfs")
            launch = gateway["adx"]["builtin_launch"]
            launch["rootfs"] = {"type": "local", "path": prepared["path"]}
            launch["image_env"] = copy.deepcopy(prepared.get("env") or {})
            gateway["adx"].pop("builtin_image", None)
    if migration_defaults is not None:
        migration_defaults.update(copy.deepcopy(defaults))
    config["sandbox"] = migrate_adx_sandbox(config.get("sandbox"), defaults)
    if deployment_owned and settings.get("profile", "standalone") == "agentos":
        # Operator overrides live in .env.custom so they survive package upgrades;
        # they win over the deployment defaults written above.
        _tool_lifecycle_env_overrides(values, config["sandbox"])
    if "local_images" in defaults and runtime.get("tool_image"):
        config["sandbox"]["deployment_image"] = runtime["tool_image"]
    else:
        config["sandbox"].pop("deployment_image", None)
    ssh = gateway.get("agentos", {}).get("ssh")
    if isinstance(ssh, dict):
        ssh.pop("user_template", None)
    for section, key in (("checkpoint", "sqlite_journal_mode"), ("workspace_sqlite", "journal_mode")):
        if isinstance(config.get(section), dict):
            config[section].pop(key, None)
            if not config[section]:
                config.pop(section)
    if settings.get("shared_workspace_sqlite", False):
        for team in config.get("modes", {}).get("team", {}).values():
            if isinstance(team, dict):
                storage = team.setdefault("storage", {"type": "sqlite"})
                if storage.get("type", "sqlite") == "sqlite":
                    storage.setdefault("params", {}).update(db_enable_wal=False, mmap_size_mb=0)
    return config



def check_components():
    from adx_environment import Environment  # noqa: F401
    # 0.1.22 线起 ADX provider 重构为 providers/adx.py；导入失败即视为 core 不匹配
    from openjiuwen.extensions.sys_operation.sandbox.providers import adx  # noqa: F401
    from agent_gateway.extensions.adx.config import AdxRouterConfig
    if not {"builtin_process_from_image", "builtin_launch"}.issubset(AdxRouterConfig.__dataclass_fields__):
        raise ValueError("Swarm needs managed AgentServer launch support")



def write_private(path, text, *, mode=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    owner = path.stat() if path.exists() else None
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".agentos-")
    try:
        with os.fdopen(fd, "w") as stream:
            if owner:
                os.fchown(stream.fileno(), owner.st_uid, owner.st_gid)
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
            stream.write(text)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def backup_workspace_file(path):
    """Retain the first pre-migration bytes under the original owner's access."""
    path = Path(path)
    if not path.is_file():
        return
    backup = path.with_name(path.name + '.pre-adx-migration')
    try:
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    owner = path.stat()
    with os.fdopen(fd, 'wb') as stream:
        os.fchown(stream.fileno(), owner.st_uid, owner.st_gid)
        stream.write(path.read_bytes())


def write_workspace_sandbox(path, sandbox, *, defaults=None, expected_digest=None):
    """Upgrade only the sandbox section, keeping comments, ownership and mode."""
    from io import StringIO
    from ruamel.yaml import YAML
    import portalocker
    path = Path(path)
    parser = YAML()
    parser.preserve_quotes = True
    with portalocker.Lock(str(path.with_name(path.stem + '.lock')), timeout=10):
        owner = path.stat()
        os.chown(path.with_name(path.stem + '.lock'), owner.st_uid, owner.st_gid)
        if expected_digest and hashlib.sha256(path.read_bytes()).hexdigest() != expected_digest:
            raise ValueError('Workspace configuration changed during deployment; retry configuration')
        document = parser.load(path.read_text())
        prepared = migration_module().workspace_sandbox(sandbox)
        if document.get('sandbox') != prepared:
            backup_workspace_file(path)
            document['sandbox'] = prepared
            output = StringIO()
            parser.dump(document, output)
            write_private(path, output.getvalue(), mode=owner.st_mode & 0o777)
        if defaults is not None:
            metadata = path.with_name('adx-sandbox-defaults.json')
            record = {'version': 1, 'defaults': defaults}
            if not metadata.is_file() or json.loads(metadata.read_text()) != record:
                write_private(metadata, json.dumps(record, sort_keys=True) + '\n', mode=0o600)
                os.chown(metadata, owner.st_uid, owner.st_gid)


def write_user_template(config, settings):
    """Publish a canonical seed used only when a new workspace is initialized."""
    prepared = copy.deepcopy(config)
    prepared.pop('gateway', None)
    sandbox = prepared['sandbox']
    if sandbox.get('runtime') == 'runsc':
        sandbox = migration_module().clear_workspace_image(sandbox)
        image = config['sandbox'].get('deployment_image')
        if image:
            sandbox['image'] = image
            sandbox = migration_module().select_local_rootfs(sandbox, config['sandbox'])
    prepared['sandbox'] = migration_module().workspace_sandbox(sandbox)
    path = data_directory(settings) / 'config/agentos-user-template.yaml'
    if not path.is_file() or read_yaml(path) != prepared:
        write_yaml(path, prepared)
    account = pwd.getpwnam(settings['runtime']['user']) if settings['runtime'].get('user') else pwd.getpwuid(os.getuid())
    os.chown(path, account.pw_uid, account.pw_gid)
    path.chmod(0o600)
    return path


def write_user_env_template(template, env_file, settings):
    # AFS can read the published seed while deployment is refreshing it.
    with tempfile.TemporaryDirectory(dir=template.parent) as temporary:
        seed = Path(temporary) / ".env"
        write_private(seed, env_file.read_text(), mode=0o600)
        update_environment(seed, settings, migrated_conch=settings["runtime"].get("_conch_tool_fallback", False))
        owner = template.stat()
        os.chown(seed, owner.st_uid, owner.st_gid)
        os.replace(seed, template.with_suffix(".env"))


def ready(settings, timeout=60):
    """Check authenticated ADX API access, not a legacy frontend TCP socket."""
    url = settings["ingress_url"].rstrip("/")
    from urllib.parse import urlsplit
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("ADX ingress must be an HTTP(S) origin")
    token = Path(settings["token_file"]).read_text().strip()
    handlers = [urllib.request.ProxyHandler({}), NoRedirect()]
    if parsed.scheme == "https":
        context = ssl.create_default_context(cafile=settings["ca_file"])
        handlers.append(urllib.request.HTTPSHandler(context=context))
    opener = urllib.request.build_opener(*handlers)
    request = urllib.request.Request(url + "/api/instances?pageSize=1", headers={"Authorization": "Bearer " + token})
    deadline = time.monotonic() + timeout
    last = "unavailable"
    while True:
        service = "ADX"
        try:
            with opener.open(request, timeout=5) as response:
                payload = json.load(response)
                if response.status == 200 and isinstance(payload, dict) and isinstance(payload.get("items"), list):
                    return
                last = "invalid inventory response"
        except urllib.error.HTTPError as exc:
            last = "HTTP " + str(exc.code)
            if exc.code in (401, 403):
                raise RuntimeError(service + " readiness authentication failed: " + last) from None
        except (OSError, ValueError) as exc:
            last = type(exc).__name__
        if time.monotonic() >= deadline:
            raise RuntimeError(service + " API not ready: " + last)
        time.sleep(1)


def validate_user_configs(settings, *, failures=None):
    """Validate managed overlays without changing user files or service state."""
    import yaml
    failures = failures if failures is not None else {}
    workspace = Path(settings["workspace_root"])
    if not workspace.is_dir():
        raise ValueError("workspace_root is unavailable; prepare the shared workspace directory first")
    user_updates = []
    paths = migration_module().configuration_paths(settings)
    template_dir = os.environ.get("AGENTOS_SWARM_TEMPLATE_DIR")
    if template_dir:
        template = Path(template_dir) / "config/config.yaml"
        if template.resolve() != (data_directory(settings) / "config/config.yaml").resolve() and template not in paths:
            paths.append(template)
    for user_config in paths:
        user = user_config.parents[2]
        if migration_module().configuration_file_available(user_config):
            try:
                source = user_config.read_bytes()
                original = yaml.safe_load(source)
                document = migration_module().workspace_overrides(user_config, original)
                defaults = {}
                env_file = user_config.with_name(".env")
                updated = gateway_config(document, settings, env_file, migration_defaults=defaults,
                                         source_sandbox=original.get('sandbox') or {})
                updated = migrate_tool_environment(updated, env_file)
                updated['_adx_conch_to_runsc'] = defaults.pop('_conch_to_runsc', False)
                seed = {'type': 'adx-environment', 'runtime': updated['sandbox']['runtime']}
                updated['_adx_deployment_defaults'] = migration_module().workspace_sandbox(
                    migration_module().migrate_adx_sandbox(seed, defaults))
                updated['_adx_source_digest'] = hashlib.sha256(source).hexdigest()
                if settings["runtime"].get("agent_runtime") == "runsc":
                    from agent_gateway.extensions.adx.network import agent_policy, workspace_model_origins
                    agent_policy({"ingress_url": settings["runtime"]["node_ingress_url"],
                        "ingress_policy_peer": settings.get("network", {}).get("ingress_policy_peer")},
                        workspace_model_origins(str(user)), settings.get("network", {}).get("allowed_internal_origins", []),
                        profile=settings.get("network", {}).get("agent_profile", "N2"),
                        blocked_cidrs=settings.get("network", {}).get("blocked_cidrs", []))
            except (ValueError, TypeError, OSError, yaml.YAMLError) as exc:
                # YAML parser diagnostics contain source snippets, potentially
                # including credentials. Publish only the parse location.
                if isinstance(exc, yaml.YAMLError):
                    mark = getattr(exc, 'problem_mark', None)
                    reason = 'invalid YAML' + (f' at line {mark.line + 1}' if mark else '')
                elif isinstance(exc, OSError):
                    reason = 'cannot read workspace configuration'
                else:
                    reason = str(exc)
                failures[user_config] = reason
                logging.warning('Workspace startup blocked: %s: %s', user_config, reason)
                continue
            user_updates.append((user_config, updated))
    return user_updates


def preflight(settings):
    """Validate node inputs; incompatible users are reported independently."""
    retain_gateway_environment(settings)
    normalize_tool_inputs(settings)
    check_business(settings)
    validate_user_configs(settings)
    config = data_directory(settings) / "config/config.yaml"
    if settings.get("profile", "standalone") == "agentos":
        gateway_config(as_full_template(settings), settings, deployment_owned=True)
    elif config.is_file():
        env_file = config.with_name(".env")
        migrate_tool_environment(gateway_config(read_yaml(config), settings, env_file, deployment_owned=True), env_file)


def apply_deployment_tracing(config, deployment_config, *, users_root=None):
    """Apply deployment tracing settings to Gateway and existing users."""
    if not deployment_config.is_file():
        return
    helpers = Path(__file__).resolve().parents[1] / "scripts"
    try:
        parser = runpy.run_path(str(helpers / "config.py"))
        endpoints = parser["load_trace_endpoints"](deployment_config)
        trace = runpy.run_path(str(helpers / "agentos_trace.py"))
        trace["apply_template"](config, endpoint=endpoints[0] if endpoints else "")
    except (ValueError, TypeError) as exc:
        logging.warning("Gateway tracing configuration unchanged: %s", exc)
        return
    if users_root is not None and users_root.is_dir():
        _, _, failed = trace["sync_users"](users_root, endpoint=endpoints[0] if endpoints else "")
        if failed:
            logging.warning("Tracing sync failed for %d existing user configuration(s); "
                            "continuing startup. See the reported paths above.", failed)


def apply_deployment_memory(config, deployment_config, *, users_root=None):
    """Apply deployment Agent Memory endpoint to Gateway template and existing users."""
    remote_url, memory = _load_memory_integration(deployment_config)
    if memory is None:
        return
    memory["apply_template"](config, remote_url=remote_url)
    if users_root is not None and users_root.is_dir():
        _, _, failed = memory["sync_users"](users_root, remote_url=remote_url)
        if failed:
            logging.warning(
                "Agent Memory config sync failed for %d existing user configuration(s); "
                "continuing startup. See the reported paths above.",
                failed,
            )


def configure(settings):
    retain_gateway_environment(settings)
    normalize_tool_inputs(settings)
    check_business(settings)
    workspace = Path(settings["workspace_root"])
    if not workspace.is_dir():
        raise ValueError("workspace_root is unavailable; prepare the shared workspace directory first")
    options = settings.get("gateway", {})
    home = effective_home(settings)
    data = data_directory(settings)
    config = data / "config/config.yaml"
    environment = dict(os.environ, JIUWENSWARM_HOME=str(home))
    if options.get("instance_name"):
        environment["JIUWENSWARM_DATA_DIR"] = str(data)
    failures = {}
    fresh = not config.exists()
    if fresh:
        subprocess.run([settings["python"], "-m", "jiuwenswarm.init_workspace"],
                       env=environment, stdin=subprocess.DEVNULL, check=True)
        if options.get("base_config"):
            write_yaml(config, read_yaml(options["base_config"]))
    env_file = data / "config/.env"
    custom = _business_env_file(settings)
    initialize_env = fresh or not env_file.exists()
    agentos_profile = settings.get("profile", "standalone") == "agentos"
    if agentos_profile and initialize_env:
        # init_workspace seeds the wheel's personal defaults. Replace that seed
        # before rendering so sample values cannot become deployment inputs.
        write_private(env_file, custom.read_text() if custom.exists() else "")
    # AgentServer and Gateway share the appliance file. Render it from the full
    # Server template; the Gateway-only template is not a replacement source.
    source = as_full_template(settings) if agentos_profile else read_yaml(config)
    value = gateway_config(source, settings, env_file if env_file.exists() else custom,
                           deployment_owned=True)
    agentos = value["gateway"].setdefault("agentos", {})
    if settings.get("profile", "standalone") == "standalone":
        agentos.update(auth_enabled=False, auth_service_url="", registry={"endpoint": ""})
    for key, setting in options.get("agentos", {}).items():
        agentos[key] = setting
    registry_variables = dict(os.environ)
    registry_variables.update(business_environment(settings))
    _ensure_registry_tls_endpoint(value, registry_variables)
    if options.get("session_map_scope"):
        value["gateway"]["session_map_scope"] = options["session_map_scope"]
    elif fresh:
        value["gateway"]["session_map_scope"] = "per_chat_bot_user"
    value["gateway"]["adx"].pop("workspace_config_template", None)
    write_yaml(config, value)
    if settings.get("profile", "standalone") == "agentos":
        cluster_config = Path(settings.get("cluster_config") or Path(__file__).resolve().parents[1] / "config.yaml")
        users_root = Path(os.environ.get("WORKSPACE_STORAGE_ROOT", "/home/agentos/.users"))
        apply_deployment_tracing(config, cluster_config, users_root=users_root)
        apply_deployment_memory(config, cluster_config, users_root=users_root)
        value = read_yaml(config)
    user_updates = validate_user_configs(settings, failures=failures)
    template = write_user_template(value, settings)
    settings.setdefault("gateway", {})["agentos"] = value["gateway"]["agentos"]
    if not agentos_profile and initialize_env:
        write_private(env_file, custom.read_text() if custom.exists() else "")
    migrate_python_environment(custom)
    update_environment(env_file, settings, service=True)
    write_user_env_template(template, env_file, settings)
    # Existing users retain model/IAM/session configuration and all data files.
    from agent_gateway.extensions.adx.config import MIGRATION_ERROR_FILE
    import portalocker
    for user_config, updated in user_updates:
        try:
            backup_workspace_file(user_config.with_name('.env'))
            write_workspace_sandbox(user_config, updated['sandbox'], defaults=updated.get('_adx_deployment_defaults'),
                                    expected_digest=updated.get('_adx_source_digest'))
            if not user_config.with_name('.env').exists():
                # Use the same initializer as create-user and Workspace API.
                # A CA-only placeholder would prevent later template copying.
                initialize = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'jiuwenswarm/workspace_init.py'))['initialize_workspace']
                owner = user_config.stat()
                template_dir = os.environ.get('AGENTOS_SWARM_TEMPLATE_DIR') or data_directory(settings)
                initialize(user_config.parents[2], template_dir, owner.st_uid, owner.st_gid)
            update_environment(user_config.with_name('.env'), settings, user_config.stat(),
                               migrated_conch=updated.get('_adx_conch_to_runsc', False))
            user_config.with_name(MIGRATION_ERROR_FILE).unlink(missing_ok=True)
        except (ValueError, OSError, portalocker.exceptions.LockException) as exc:
            failures[user_config] = str(exc) if isinstance(exc, ValueError) else 'cannot update workspace configuration'
    for user_config, reason in failures.items():
        marker = user_config.with_name(MIGRATION_ERROR_FILE)
        write_private(marker, json.dumps({'reason': reason}) + '\n', mode=0o600)
        owner = user_config.stat()
        os.chown(marker, owner.st_uid, owner.st_gid)
        logging.warning('Workspace startup blocked: %s: %s', user_config, reason)
    return env_file


def update_environment(path, settings, owner=None, *, service=False, migrated_conch=False):
    from dotenv import dotenv_values, set_key, unset_key
    if not path.exists():
        write_private(path, "")
        if owner:
            os.chown(path, owner.st_uid, owner.st_gid)
    owner = path.stat()
    migrate_python_environment(path)
    existing = dotenv_values(path, interpolate=False)
    token = Path(settings["token_file"]).read_text().strip()
    values = {}
    if migrated_conch:
        for name in ('TOOL_SANDBOX_TYPE', 'TOOL_SANDBOX_EXECUTOR', 'TOOL_SANDBOX_IMAGE'):
            if name in existing:
                unset_key(str(path), name)
    if service and settings.get("profile", "standalone") == "agentos":
        retired = {*_AGENTOS_ENV_CLEANUP, "JIUWENSWARM_ADX_NODE_INGRESS_URL", "ADX_TOKEN"}
        values.update({key: value for key, value in business_environment(settings).items()
                       if value and key not in retired})
    values["SSL_CERT_FILE"] = settings["ca_file"]
    if service or settings.get("profile", "standalone") != "agentos":
        values["ADX_TOKEN"] = token
    else:
        for name in ("ADX_TOKEN", "ADX_GATEWAY_TOKEN"):
            if name in dotenv_values(path, interpolate=False):
                unset_key(str(path), name)
    node_ingress_key = "JIUWENSWARM_ADX_NODE_INGRESS_URL"
    if (settings.get("profile", "standalone") != "agentos"
            and (service or settings.get("persist_user_node_ingress_url", True))):
        values[node_ingress_key] = settings["node_ingress_url"]
    elif node_ingress_key in dotenv_values(path, interpolate=False):
        unset_key(str(path), node_ingress_key)
    if settings.get("profile", "standalone") != "agentos":
        if "ADX_GATEWAY_TOKEN" in dotenv_values(path, interpolate=False):
            values["ADX_GATEWAY_TOKEN"] = token
    if service:
        options = settings.get("gateway", {})
        values.update({
            "GATEWAY_HOST": options.get("host", "127.0.0.1"),
            "GATEWAY_PORT": options.get("port", 19001),
            "WEB_HOST": options.get("web_host", "127.0.0.1"),
            "WEB_PORT": options.get("web_port", 19000),
            "FRONTEND_HOST": options.get("static_host", options.get("host", "127.0.0.1")),
            "FRONTEND_PORT": options.get("static_port", 5173),
            "AGENTOS_BUILTIN_AGENT_CPU": str(settings["runtime"].get("cpu", 2000)),
            "AGENTOS_BUILTIN_AGENT_MEMORY": str(settings["runtime"].get("memory", 4096)),
        })
    for key, setting in values.items():
        set_key(str(path), key, str(setting))
    existing = dotenv_values(path, interpolate=False)
    if settings.get("profile", "standalone") == "agentos":
        for key in _AGENTOS_ENV_CLEANUP:
            if key in existing:
                unset_key(str(path), key)
    os.chown(path, owner.st_uid, owner.st_gid)
    path.chmod(0o600)


def effective_registry_endpoint(settings):
    """Return the endpoint the Gateway actually loads from its rendered config."""
    config = data_directory(settings) / "config/config.yaml"
    if config.is_file():
        try:
            endpoint = ((((read_yaml(config).get("gateway") or {}).get("agentos") or {})
                         .get("registry") or {}).get("endpoint"))
        except (OSError, ValueError):
            endpoint = ""
        if isinstance(endpoint, str) and endpoint.strip():
            return endpoint.strip()
    options = settings.get("gateway") or {}
    endpoint = ((options.get("agentos") or {}).get("registry") or {}).get("endpoint")
    return str(endpoint or "").strip()


def effective_auth_service_url(settings):
    """Return the auth endpoint the Gateway actually loads from its rendered config."""
    config = data_directory(settings) / "config/config.yaml"
    if config.is_file():
        try:
            url = ((((read_yaml(config).get("gateway") or {}).get("agentos") or {})
                    .get("auth_service_url")))
        except (OSError, ValueError):
            url = ""
        if isinstance(url, str) and url.strip():
            return url.strip()
    options = settings.get("gateway") or {}
    url = ((options.get("agentos") or {}).get("auth_service_url"))
    return str(url or "").strip()


def _multi_gateway_node(settings):
    """Clusters with workers run a local Gateway on every workspace node."""
    if settings.get("profile") != "agentos":
        return None
    cluster = _gateway_cluster_config(settings).get("cluster") or {}
    masters = set(cluster.get("master_nodes") or [])
    nodes = set(cluster.get("cluster_nodes") or [])
    node_ip = settings["gateway"].get("node_ip", "")
    if len(masters) == 1 and masters <= {"127.0.0.1", "0.0.0.0", "localhost"} and len(nodes) <= 1:
        return None
    if masters and node_ip and node_ip not in (nodes or masters):
        raise ValueError("multi-Gateway requires a complete cluster.cluster_nodes on every node")
    if not nodes - masters:
        return None
    if not masters or not masters.issubset(nodes) or node_ip not in nodes:
        raise ValueError("multi-Gateway requires all masters and ADX_NODE_IP in cluster.cluster_nodes")
    return node_ip


def _require_gateway_cron_affinity(settings, cron):
    """Check the installed wheel, not just the source pin or shared version number."""
    if not _uses_etcd_backend(cron):
        raise ValueError("multi-Gateway requires gateway.cron.store_backend=etcd")
    edition = os.environ.get("JIUWENSWARM_EDITION") or business_environment(settings).get("JIUWENSWARM_EDITION")
    if str(edition).strip().lower() == "enterprise":
        raise ValueError("multi-Gateway cron affinity does not support JIUWENSWARM_EDITION=enterprise")
    template = _installed_gateway_template(settings["python"])
    if template is None:
        raise ValueError("multi-Gateway requires an installed AgentOS Gateway template")
    extension = template.parents[1] / "extensions/agentos"
    if not (extension / "workspace_affinity.py").is_file() or (extension / "workspace_handshake.py").exists():
        raise ValueError("multi-Gateway requires agent-gateway with cron affinity but no workspace handshake (#603)")


def _gateway_cron_environment(settings, cron):
    """Filter shared cron jobs only when every workspace node runs a Gateway."""
    node_ip = _multi_gateway_node(settings)
    if node_ip is None:
        return {}
    _require_gateway_cron_affinity(settings, cron)
    if not settings.get("workspace_api_enabled", True):
        raise ValueError("multi-Gateway requires the local Workspace API to be enabled")
    listen = settings.get("workspace_api_listen") or "127.0.0.1:18889"
    match = re.fullmatch(r"(?:127\.0\.0\.1|0\.0\.0\.0|localhost):([0-9]{1,5})", listen, re.IGNORECASE)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise ValueError("multi-Gateway requires the Workspace API to listen on 127.0.0.1 with a valid port")
    tls = settings.get("workspace_api_tls")
    values = {
        "AGENTOS_WORKSPACE_AFFINITY": "true", "AGENTOS_NODE_IP": node_ip,
        "AGENTOS_WORKSPACE_API_PORT": int(match[1]), "AGENTOS_WORKSPACE_API_TLS": "true" if tls is not None else "false",
    }
    if tls is not None:
        for name in ("CA", "CERT", "KEY"):
            path = tls.get(name.lower() + "file")
            if not path:
                raise ValueError(f"multi-Gateway requires Workspace API TLS {name}")
            values["AGENTOS_WORKSPACE_API_TLS_" + name] = path
    return values


def shell_gateway_variables(settings):
    retain_gateway_environment(settings)
    options = settings["gateway"]
    # Only override the service bind address. Keep WEB_HOST in the shared .env for rollback.
    web_tls = settings.get("profile") == "agentos" and options.get("web_tls")
    web_host = "127.0.0.1" if web_tls else options.get("web_host", "127.0.0.1")
    # Keep the handler's ETCD_ENDPOINTS on the same rendered value as the YAML;
    # agentos_handler.sh reads this variable to decide whether to inject etcd TLS.
    gateway = gateway_template(settings).get("gateway") or {}
    cron = gateway.get("cron") or {}
    etcd_endpoints = cron.get("etcd_endpoints") or ""
    if isinstance(etcd_endpoints, list):
        etcd_endpoints = ",".join(str(item).strip() for item in etcd_endpoints if str(item).strip())
    values = {"HOME": str(effective_home(settings)), "RUNTIME_PROFILE": settings.get("profile", "standalone"), "JIUWENSWARM_INSTANCE_NAME": options.get("instance_name", ""), "GATEWAY_HOST": options["host"], "GATEWAY_PORT": options["port"],
              "WEB_HOST": web_host, "WEB_PORT": options["web_port"],
              **_gateway_cron_environment(settings, cron),
              "WEB_STATIC_HOST": options.get("static_host", options["host"]), "WEB_STATIC_PORT": options["static_port"],
              "ETCD_ENDPOINTS": str(etcd_endpoints),
              # agentos_handler.sh decides auth TLS from this key, so it must be
              # overwritten with the endpoint the Gateway actually loads; an
              # .env.custom or check_handler default that differs from the
              # rendered config would otherwise clear TLS for an https endpoint.
              "AGENTOS_AUTH_SERVICE_URL": (effective_auth_service_url(settings) or
                                           (gateway.get("agentos") or {}).get("auth_service_url", "")),
              "APP_ENV_FILE": str(data_directory(settings) / "config/.env")}
    for key, value in values.items():
        print("DEPLOY_VARS[" + shlex.quote(key) + "]=" + shlex.quote(str(value)))



def effective_home(settings):
    options = settings["gateway"]
    home = Path(options["home"]).resolve()
    name = options.get("instance_name")
    return home / ".jiuwenswarm-instances" / name if name else home


def data_directory(settings):
    return effective_home(settings) / ".jiuwenswarm"


def load_identity(path=None, bindings=None):
    """Resolve service identity without loading startup policy or credentials."""
    from string import Template

    document = read_yaml(path) if path is not None else {}
    gateway = document.get("gateway") or {}
    variables = dict(os.environ)
    if bindings and Path(bindings).is_file():
        variables.update(read_environment(bindings))
    identity = {
        "home": os.environ.get("SWARM_HOME", gateway.get("home", variables.get("ADX_GATEWAY_HOME", str(Path.home())))),
        "instance_name": os.environ.get("SWARM_INSTANCE_NAME", gateway.get("instance_name", "")),
        "static_port": gateway.get("static_port", 5173),
    }
    variables.setdefault("HOME", str(Path.home()))
    try:
        identity = expand_defaults(identity, variables)
    except KeyError as exc:
        raise ValueError("Cannot resolve service identity variable: " + str(exc)) from None
    home = identity["home"]
    if not isinstance(home, str) or not Path(home).is_absolute():
        raise ValueError("service identity home must be an absolute path")
    settings = {"profile": "agentos", "gateway": identity}
    custom = document.get("business_env_file") or variables.get("ADX_BUSINESS_ENV_FILE")
    if custom:
        settings["business_env_file"] = Template(custom).safe_substitute(variables)
    retain_gateway_environment(settings)
    name = identity["instance_name"]
    if not isinstance(name, str) or (name and not re.fullmatch(r"[a-zA-Z0-9_-]+", name)):
        raise ValueError("invalid instance_name")
    port = int(identity["static_port"])
    if not 0 < port < 65536:
        raise ValueError("invalid static_port")
    identity["static_port"] = port
    return settings


def load_settings(path=None, bindings=None):
    variables = dict(os.environ)
    if bindings:
        # Pre-mTLS Workspace deployments have no backend in the file. Ignore the new install's backend.
        variables.pop("AGENTOS_STORAGE_BACKEND", None)
        variables.update(read_environment(bindings))
        variables.setdefault("ADX_CONFIG_DIR", str(Path(bindings).parent))
    settings = resolve_settings(read_yaml(path) if path is not None else {}, variables)
    options = settings.setdefault("gateway", {})
    name = options.get("instance_name", "")
    if name and not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        raise ValueError("invalid instance_name")
    if settings.get("profile", "standalone") not in ("standalone", "agentos"):
        raise ValueError("profile must be standalone or agentos")
    if settings.get("profile", "standalone") == "standalone":
        if options["host"] not in ("127.0.0.1", "::1", "localhost") or options["web_host"] not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("standalone deployment requires loopback listeners")
    return settings


def resolve_settings(document, variables):
    """Resolve one input set for image preparation, migration and service startup."""
    settings = expand_defaults(deployment_context(document, variables), variables)
    retain_gateway_environment(settings)
    retain_network_environment(settings)
    return normalize_tool_inputs(settings)


def check_business(settings):
    for key in ("token_file", "ca_file"):
        if not Path(settings[key]).is_file():
            raise ValueError(key + " is missing")
    check_components()
    bindings = local_image_bindings(settings.get("runtime", {})) or {}
    selected = {settings.get("runtime", {}).get(key) for key in ("agent_runtime", "tool_runtime")}
    if "runsc" in selected and bindings.get("images"):
        import adx_environment
        if "local-rootfs" not in getattr(adx_environment, "SDK_CAPABILITIES", ()):
            raise ValueError("Offline images require adx-environment with LocalRootfs support")


def shell_identity(settings):
    options = settings["gateway"]
    for key, value in {"HOME": str(effective_home(settings)), "JIUWENSWARM_INSTANCE_NAME": options.get("instance_name", ""),
                       "WEB_STATIC_PORT": options.get("static_port", 5173)}.items():
        print("DEPLOY_VARS[" + shlex.quote(key) + "]=" + shlex.quote(str(value)))


def main():
    parser = argparse.ArgumentParser(description="Prepare AgentOS application configuration")
    parser.add_argument("action", choices=("configure", "migrate", "preflight", "variables", "identity", "ready", "components"))
    parser.add_argument("--bindings", type=Path)
    parser.add_argument("--workspace-application-config", type=Path)
    args = parser.parse_args()
    if args.action == "components":
        check_components()
        return
    if args.action == "identity":
        shell_identity(load_identity(bindings=args.bindings))
        return
    settings = load_settings(bindings=args.bindings)
    if args.action in ("configure", "migrate"):
        configure(settings)
        if args.workspace_application_config:
            write_private(args.workspace_application_config, json.dumps({
                "initializer": "/opt/agentos/workspace-storage/application_workspace.py",
                "template_dir": os.environ.get("AGENTOS_SWARM_TEMPLATE_DIR") or str(data_directory(settings)),
            }) + "\n", mode=0o600)
    elif args.action == "preflight":
        preflight(settings)
    elif args.action == "variables":
        shell_gateway_variables(settings)
    else:
        ready(settings)


if __name__ == "__main__":
    main()
