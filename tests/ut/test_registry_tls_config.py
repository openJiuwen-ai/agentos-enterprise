"""Registry TLS switches must render and probe the same endpoint scheme."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("registry_tls_configure", ROOT / "deploy/agent-runtime/configure.py")
deploy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy)

INGRESS_SPEC = importlib.util.spec_from_file_location(
    "registry_tls_ingress", ROOT / "deploy/agent-runtime/adx_integration.py"
)
ingress = importlib.util.module_from_spec(INGRESS_SPEC)
INGRESS_SPEC.loader.exec_module(ingress)


@pytest.mark.parametrize(("variables", "scheme"), [
    ({"A2X_REGISTRY_TLS_ENABLED": "1"}, "https"),
    ({"A2X_REGISTRY_TLS_ENABLED": "0"}, "http"),
    ({}, "http"),
])
def test_registry_endpoint_scheme_follows_tls_switch(variables, scheme):
    settings = {"profile": "agentos", "gateway": {}, "runtime": {}}
    variables = {"ADX_INGRESS_VIP": "registry.example", **variables}
    settings = deploy.deployment_context(settings, variables)
    assert settings["gateway"]["agentos"]["registry"]["endpoint"] == (
        f"{scheme}://registry.example:4003"
    )


REGISTRY_HOST = "registry.example"
REGISTRY_PORT = 4003
REGISTRY_URL = f"https://{REGISTRY_HOST}:{REGISTRY_PORT}"


def _registry_config(endpoint):
    return {"gateway": {"agentos": {"registry": {"endpoint": endpoint}}}}


def _registry_variables(**overrides):
    return {
        "ADX_INGRESS_VIP": REGISTRY_HOST,
        "A2X_REGISTRY_PORT": str(REGISTRY_PORT),
        **overrides,
    }


@pytest.mark.parametrize(("variables", "endpoint", "expected"), [
    ({"A2X_REGISTRY_TLS_ENABLED": "1"}, f"http://{REGISTRY_HOST}:{REGISTRY_PORT}",
     REGISTRY_URL),
    ({"A2X_REGISTRY_TLS_ENABLED": "0"}, REGISTRY_URL,
     f"http://{REGISTRY_HOST}:{REGISTRY_PORT}"),
    ({"A2X_REGISTRY_TLS_ENABLED": "1"}, REGISTRY_URL, REGISTRY_URL),
    ({"A2X_REGISTRY_TLS_ENABLED": "0"}, f"http://{REGISTRY_HOST}:{REGISTRY_PORT}",
     f"http://{REGISTRY_HOST}:{REGISTRY_PORT}"),
])
def test_render_aligns_managed_registry_endpoint(variables, endpoint, expected):
    config = _registry_config(endpoint)
    deploy._ensure_registry_tls_endpoint(config, _registry_variables(**variables))
    assert config["gateway"]["agentos"]["registry"]["endpoint"] == expected


def test_registry_tls_switch_rejects_values_other_than_zero_or_one():
    settings = {"profile": "agentos", "gateway": {}, "runtime": {}}
    variables = {"ADX_INGRESS_VIP": REGISTRY_HOST, "A2X_REGISTRY_TLS_ENABLED": "auto"}
    with pytest.raises(ValueError, match="must be 0 or 1"):
        deploy.deployment_context(settings, variables)


@pytest.mark.parametrize(("enabled", "endpoint"), [
    ("1", "https://external.example:4003"),
    ("0", "http://external.example:4003"),
])
def test_render_leaves_matching_external_registry_endpoint_unchanged(enabled, endpoint):
    config = _registry_config(endpoint)
    deploy._ensure_registry_tls_endpoint(
        config, _registry_variables(A2X_REGISTRY_TLS_ENABLED=enabled),
    )
    assert config["gateway"]["agentos"]["registry"]["endpoint"] == endpoint


def test_render_rejects_external_plaintext_registry_when_tls_is_enabled():
    config = _registry_config("http://external.example:4003")
    with pytest.raises(ValueError, match="external http:// endpoint"):
        deploy._ensure_registry_tls_endpoint(
            config, _registry_variables(A2X_REGISTRY_TLS_ENABLED="1"),
        )


def test_render_rejects_external_https_registry_when_tls_is_disabled():
    config = _registry_config("https://external.example:4003")
    with pytest.raises(ValueError, match="external https:// endpoint"):
        deploy._ensure_registry_tls_endpoint(
            config, _registry_variables(A2X_REGISTRY_TLS_ENABLED="0"),
        )


def test_effective_registry_endpoint_reads_rendered_gateway_config(tmp_path):
    settings = {"gateway": {"home": str(tmp_path)}}
    config = tmp_path / ".jiuwenswarm" / "config" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "gateway:\n  agentos:\n    registry:\n      endpoint: https://registry.example:4003\n",
        encoding="utf-8",
    )
    assert deploy.effective_registry_endpoint(settings) == "https://registry.example:4003"


class _Response:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_gateway_ready_uses_common_identity_for_https_registry(monkeypatch):
    captured = {}

    class Context:
        def load_cert_chain(self, cert, key):
            captured["cert"], captured["key"] = cert, key

    class Opener:
        def open(self, request, timeout):
            captured["url"] = request
            return _Response()

    class Module:
        @staticmethod
        def effective_registry_endpoint(settings):
            return "https://registry.example:4003"

    def build_opener(*handlers):
        captured["handlers"] = handlers
        return Opener()

    def create_context(cafile=None):
        captured["ca"] = cafile
        return Context()

    monkeypatch.setattr(
        ingress, "_prepared_common_material",
        lambda: ("/certs/ca.crt", "/certs/common.crt", "/certs/common.key"),
    )
    monkeypatch.setattr(ingress, "application_module", lambda: Module())
    monkeypatch.setattr(ingress.ssl, "create_default_context", create_context)
    monkeypatch.setattr(ingress.urllib.request, "build_opener", build_opener)
    ingress.gateway_ready({"gateway": {"agentos": {"registry": {"endpoint": "https://registry.example:4003"}}}})
    assert captured["ca"] == "/certs/ca.crt"
    assert (captured["cert"], captured["key"]) == ("/certs/common.crt", "/certs/common.key")
    assert any(isinstance(handler, ingress.urllib.request.HTTPSHandler) for handler in captured["handlers"])
    assert captured["url"].startswith("https://registry.example:4003/api/images")


def test_gateway_ready_refuses_https_registry_without_client_identity(monkeypatch):
    class Module:
        @staticmethod
        def effective_registry_endpoint(settings):
            return "https://registry.example:4003"

    monkeypatch.setattr(ingress, "application_module", lambda: Module())
    monkeypatch.setattr(ingress, "_prepared_common_material", lambda: ("", "", ""))
    with pytest.raises(ValueError, match="mTLS-only"):
        ingress.gateway_ready({"gateway": {"agentos": {"registry": {"endpoint": "https://registry.example:4003"}}}})
