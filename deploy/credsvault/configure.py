#!/usr/bin/env python3
"""CredVault deployment helpers.

Only small, deterministic transformations live here; module.sh owns the
lifecycle and file permissions.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlsplit


def sandbox_network(config: Path, default: str | None) -> tuple[str, str]:
    raw = default
    if config.is_file():
        with config.open("rb") as f:
            data = tomllib.load(f)
        try:
            raw = data["plugin"]["network"]["ip_range"]
        except (KeyError, TypeError) as exc:
            if raw is None:
                raise ValueError(f"{config}: missing plugin.network.ip_range") from exc
    elif raw is None:
        raise ValueError(f"sandboxd config not found: {config}")
    interface = ipaddress.IPv4Interface(raw)
    return str(interface.ip), str(interface.network)


def _canonical_cidr(value: object) -> str | None:
    text = str(value).strip()
    if not text:
        return None
    try:
        if "/" in text:
            return str(ipaddress.IPv4Network(text))
        return f"{ipaddress.IPv4Address(text)}/32"
    except ValueError as exc:
        raise ValueError(f"invalid IPv4 address or CIDR: {text}") from exc


def _effective_blocked_cidrs(config: Path, node_ip: str) -> list[str]:
    """Mirror the addresses ADX adds to ``network.blocked_cidrs``.

    The base non-public ranges are already in the packaged cvproxyd template.
    This function only returns the deployment-specific additions so the
    template stays readable and remains a valid standalone example.
    """
    deploy_root = Path(__file__).resolve().parents[1]
    if str(deploy_root) not in sys.path:
        sys.path.insert(0, str(deploy_root))
    from scripts.config import load_full_config

    data = load_full_config(config)
    cluster = data.get("cluster")
    if not isinstance(cluster, dict):
        raise ValueError(f"{config}: missing cluster section")

    raw_master_nodes = cluster.get("master_nodes") or []
    if not isinstance(raw_master_nodes, list):
        raise ValueError(f"{config}: cluster.master_nodes must be a list")
    master_nodes = list(raw_master_nodes)
    nodes = cluster.get("cluster_nodes")
    if not nodes:
        nodes = list(master_nodes)
        if node_ip:
            nodes.append(node_ip)
    elif not isinstance(nodes, list):
        raise ValueError(f"{config}: cluster.cluster_nodes must be a list")
    vip = cluster.get("ingress_virtual_ip") or (master_nodes[0] if master_nodes else "")
    network = data.get("network") or {}
    extra = network.get("blocked_cidrs") or []
    if not isinstance(extra, list):
        raise ValueError(f"{config}: network.blocked_cidrs must be a list")

    values = [*nodes, vip, *extra]
    result = {cidr for value in values if (cidr := _canonical_cidr(value))}
    return sorted(result)


def merge_capture_skip(path: Path, config: Path, node_ip: str) -> None:
    """Append deployment-specific blocked CIDRs to ``dnat`` capture rules."""
    additions = _effective_blocked_cidrs(config, node_ip)
    if not additions:
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    capture = data.get("capture")
    if not isinstance(capture, dict):
        raise ValueError(f"{path}: missing capture section")
    rules = capture.get("rules")
    if not isinstance(rules, list):
        raise ValueError(f"{path}: capture.rules must be a list")

    for rule in rules:
        if not isinstance(rule, dict) or rule.get("mode") != "dnat":
            continue
        current = rule.get("skip_dest_cidrs") or []
        if not isinstance(current, list):
            raise ValueError(f"{path}: skip_dest_cidrs must be a list")
        rule["skip_dest_cidrs"] = sorted({*current, *additions})

    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _is_http_ipv4_port(value: str, port: int) -> bool:
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "http" or parsed.port != port:
            return False
        ipaddress.IPv4Address(parsed.hostname or "")
    except ValueError:
        return False
    return True


def ensure_tool_origin(
    path: Path,
    origin: str,
    remove: list[str] | None = None,
    remove_http_port: int | None = None,
) -> None:
    """Add origin to TOOL_SANDBOX_ALLOWED_ORIGINS, preserving unrelated entries."""
    key = "TOOL_SANDBOX_ALLOWED_ORIGINS"
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    pattern = re.compile(r"^(\s*)" + key + r"\s*=\s*(.*)$")
    found = False
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if match is None:
            continue
        if found:
            raise ValueError(f"{path}: duplicate {key}")
        found = True
        raw = match.group(2).strip()
        if len(raw) >= 2 and raw[0] in "'\"" and raw[-1] == raw[0]:
            raw = raw[1:-1]
        try:
            origins = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}: invalid JSON in {key}: {exc}") from exc
        if not isinstance(origins, list) or any(not isinstance(v, str) for v in origins):
            raise ValueError(f"{path}: {key} must be a JSON list of URL strings")
        for stale in remove or ():
            origins = [value for value in origins if value != stale]
        if remove_http_port is not None:
            origins = [value for value in origins if not _is_http_ipv4_port(value, remove_http_port)]
        if origin not in origins:
            origins.append(origin)
        encoded = json.dumps(origins, separators=(",", ":"))
        lines[index] = f"{match.group(1)}{key}='{encoded}'"
    if not found:
        lines.append(f"{key}='{json.dumps([origin], separators=(',', ':'))}'")

    updated = "\n".join(lines) + "\n"
    if updated == text:
        return
    temporary = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    temporary.write_text(updated, encoding="utf-8")
    temporary.chmod(path.stat().st_mode & 0o777)
    os.replace(temporary, path)


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    network = sub.add_parser("sandbox-network", help="print bridge IP and sandbox CIDR")
    network.add_argument("--config", type=Path, default=Path("/etc/agentos/sandboxd/sandboxd.toml"))
    network.add_argument("--default")

    merge = sub.add_parser(
        "merge-capture-skip",
        help="append deployment blocked CIDRs to dnat capture rules",
    )
    merge.add_argument("--file", type=Path, required=True)
    merge.add_argument("--config", type=Path, required=True)
    merge.add_argument("--node-ip", default=os.environ.get("BIND_IP", ""))

    origin = sub.add_parser(
        "ensure-tool-origin",
        help="add an origin to TOOL_SANDBOX_ALLOWED_ORIGINS",
    )
    origin.add_argument("--file", type=Path, required=True)
    origin.add_argument("--origin", required=True)
    origin.add_argument("--remove-origin", action="append", default=[])
    origin.add_argument("--remove-http-port", type=int)

    args = parser.parse_args()
    if args.command == "sandbox-network":
        try:
            bridge_ip, cidr = sandbox_network(args.config, args.default)
        except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
            print(f"credsvault configure: {exc}", file=sys.stderr)
            return 1
        print(f"{bridge_ip} {cidr}")
        return 0
    if args.command == "merge-capture-skip":
        try:
            merge_capture_skip(args.file, args.config, args.node_ip)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"credsvault configure: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "ensure-tool-origin":
        try:
            ensure_tool_origin(args.file, args.origin, args.remove_origin, args.remove_http_port)
        except (OSError, ValueError) as exc:
            print(f"credsvault configure: {exc}", file=sys.stderr)
            return 1
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
