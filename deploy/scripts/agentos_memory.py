# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Apply AgentOS shared Agent Memory endpoint settings to Swarm configs."""

from __future__ import annotations

import argparse
from ipaddress import ip_address
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import urlsplit

_LOOPBACK_HTTP_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_URL_KEY_RE = re.compile(r"^([ \t]*)remote_url:[ \t]*(.*)$")
_EMPTY_SCALAR_RE = re.compile(r"^(?:\{\}|null|~)?$")


def normalize_remote_url(value: str) -> str:
    """Validate and normalize ``agent_memory.remote_url`` for enterprise Swarm.

    Mirrors JiuwenSwarm's enterprise memory HTTP contract:
      - non-empty string with no whitespace/control characters (ord <= 32 or DEL)
        or ``\\``;
      - HTTP(S) URL with explicit host, no embedded credentials (``@``),
        no query/fragment (including bare trailing ``?`` or ``#``), no empty
        port colon (``host:``), and non-zero port;
      - ``https://`` is required for all non-loopback hosts; ``http://`` is
        permitted only for loopback (``127.0.0.1``, ``localhost``, ``::1``).
    """
    if not isinstance(value, str):
        raise ValueError("agent_memory.remote_url must be a string")
    endpoint = value.strip()
    if not endpoint:
        return ""
    if any(ord(ch) <= 32 or ord(ch) == 127 or ch == "\\" for ch in endpoint):
        raise ValueError(
            "agent_memory.remote_url contains illegal whitespace, control, or backslash characters"
        )
    if "?" in endpoint or "#" in endpoint:
        raise ValueError(
            "agent_memory.remote_url must not contain query (?) or fragment (#) components"
        )
    try:
        parsed = urlsplit(endpoint)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValueError(f"agent_memory.remote_url is not a valid URL: {endpoint!r}") from None
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("agent_memory.remote_url must use http:// (loopback only) or https://")
    if (
        not host
        or port == 0
        or "@" in parsed.netloc
        or parsed.netloc.endswith(":")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "agent_memory.remote_url must be a clean origin/path URL without credentials, query, or fragment"
        )
    if not _is_loopback_http_host(host) and parsed.scheme != "https":
        raise ValueError(
            "agent_memory.remote_url requires https:// for non-loopback hosts "
            f"(got {endpoint!r})"
        )
    return endpoint.rstrip("/")


def _is_loopback_http_host(host: str) -> bool:
    return host.lower() in _LOOPBACK_HTTP_HOSTS


def _is_loopback_host(host: str) -> bool:
    cleaned = host.rstrip(".").lower()
    if cleaned == "localhost":
        return True
    try:
        return ip_address(cleaned).is_loopback
    except ValueError:
        return False


def extract_allowed_origin(remote_url: str) -> str:
    """Return the sandbox egress origin for a non-loopback memory endpoint.

    Returns ``""`` for empty or loopback endpoints (loopback is not an
    external/cluster sandbox egress target in AgentOS network policy).
    """
    normalized = normalize_remote_url(remote_url)
    if not normalized:
        return ""
    parsed = urlsplit(normalized)
    host = (parsed.hostname or "").rstrip(".")
    if _is_loopback_host(host):
        return ""
    if ":" in host:
        # AgentOS sandbox network policy only accepts IPv4 and DNS names.
        raise ValueError(
            "agent_memory.remote_url with a non-loopback IPv6 literal is not supported "
            "by AgentOS sandbox egress policy; use an IPv4 address or DNS hostname"
        )
    if parsed.port is not None:
        return f"{parsed.scheme}://{host}:{parsed.port}"
    return f"{parsed.scheme}://{host}"


def _format_yaml_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _split_inline_comment(rest: str) -> tuple[str, str]:
    """Split a YAML value portion into ``(value_part, comment_part)`` quote-safely."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(rest):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or rest[idx - 1] in (" ", "\t"):
                return rest[:idx].strip(), rest[idx:]
    return rest.strip(), ""


def _parse_flow_mapping(val: str) -> dict | None:
    """Parse a YAML inline flow mapping (e.g. ``{enabled: true}``) into a dict."""
    if not (val.startswith("{") and val.endswith("}")):
        return None
    try:
        import yaml

        loaded = yaml.safe_load(val)
    except ImportError:
        loaded = _parse_simple_flow_mapping(val)
    except Exception as exc:
        raise ValueError(f"Invalid YAML flow mapping: {val!r}") from exc
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected YAML mapping, got {type(loaded).__name__}")
    return loaded


def _parse_simple_flow_mapping(val: str) -> dict:
    inner = val[1:-1].strip()
    if not inner:
        return {}
    result: dict[str, object] = {}
    parts: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    start = 0
    for idx, ch in enumerate(inner):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append(inner[start:idx].strip())
                start = idx + 1
    tail = inner[start:].strip()
    if tail:
        parts.append(tail)
    for item in parts:
        if ":" not in item:
            raise ValueError(f"Invalid flow mapping entry: {item!r}")
        k, _, raw_v = item.partition(":")
        k = k.strip().strip("\"'")
        v_str = raw_v.strip()
        if v_str.startswith("{") and v_str.endswith("}"):
            result[k] = _parse_simple_flow_mapping(v_str)
        elif v_str in ("", "null", "~"):
            result[k] = None
        elif v_str.lower() == "true":
            result[k] = True
        elif v_str.lower() == "false":
            result[k] = False
        elif len(v_str) >= 2 and (
            (v_str[0] == '"' and v_str[-1] == '"') or (v_str[0] == "'" and v_str[-1] == "'")
        ):
            result[k] = v_str[1:-1]
        else:
            result[k] = v_str
    return result


def _render_yaml_block(mapping: dict, indent: int, step: int = 2) -> list[str]:
    """Render a mapping as indented YAML block lines."""
    try:
        import yaml

        dumped = yaml.safe_dump(mapping, sort_keys=False, allow_unicode=True, default_flow_style=False)
        prefix = " " * indent
        return [f"{prefix}{ln}" for ln in dumped.splitlines(keepends=True)]
    except ImportError:
        lines: list[str] = []
        prefix = " " * indent
        for key, val in mapping.items():
            if isinstance(val, dict):
                if not val:
                    lines.append(f"{prefix}{key}: {{}}\n")
                else:
                    lines.append(f"{prefix}{key}:\n")
                    lines.extend(_render_yaml_block(val, indent + step, step))
            elif val is None:
                lines.append(f"{prefix}{key}: null\n")
            elif isinstance(val, bool):
                lines.append(f"{prefix}{key}: {'true' if val else 'false'}\n")
            elif isinstance(val, (int, float)):
                lines.append(f"{prefix}{key}: {val}\n")
            else:
                lines.append(f"{prefix}{key}: {_format_yaml_string(str(val))}\n")
        return lines


def _block_bounds(lines: list[str], start: int, header_indent: int) -> int:
    end = len(lines)
    for index in range(start + 1, len(lines)):
        stripped = lines[index].strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(lines[index]) - len(lines[index].lstrip(" "))
        if indent <= header_indent:
            return index
    return end


def _trim_trailing_trivia(lines: list[str], start: int, end: int) -> int:
    """Exclude trailing blank and comment lines that belong after the block."""
    while end > start + 1:
        stripped = lines[end - 1].strip()
        if not stripped or stripped.startswith("#"):
            end -= 1
        else:
            break
    return end


def _detect_child_indent(lines: list[str], start: int, end: int, parent_indent: int, default_step: int = 2) -> int:
    for index in range(start + 1, end):
        stripped = lines[index].strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(lines[index]) - len(lines[index].lstrip(" "))
        if indent > parent_indent:
            return indent
    return parent_indent + default_step


def _find_mapping_key(lines: list[str], start: int, end: int, indent: int, key: str) -> int:
    prefix = " " * indent
    pattern = re.compile(rf"^{re.escape(prefix)}{re.escape(key)}:(?:[ \t]+.*|[ \t]*)$")
    for index in range(start, end):
        if pattern.match(lines[index].rstrip("\r\n")):
            return index
    return -1


def _extract_scalar_value(raw_rest: str) -> str:
    value, _ = _split_inline_comment(raw_rest)
    if len(value) >= 2 and (
        (value[0] == '"' and value[-1] == '"') or (value[0] == "'" and value[-1] == "'")
    ):
        return value[1:-1]
    if value in ("null", "~"):
        return ""
    return value


def _replace_remote_url_line(line: str, indent: int, value: str) -> str:
    raw = line.rstrip("\r\n")
    match = _URL_KEY_RE.match(raw)
    comment_suffix = ""
    if match:
        rest = match.group(2)
        val_part, comment = _split_inline_comment(rest)
        if _extract_scalar_value(val_part) == value:
            return line
        if comment:
            comment_suffix = f"  {comment}"
    return f'{" " * indent}remote_url: {_format_yaml_string(value)}{comment_suffix}\n'


def _write_atomic(path: Path, content: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to modify symlink: {path}")
    owner = path.stat() if path.exists() else None
    fd, temporary = tempfile.mkstemp(prefix=".agentos-memory-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if owner is not None:
                try:
                    os.fchown(stream.fileno(), owner.st_uid, owner.st_gid)
                except PermissionError:
                    pass
                os.fchmod(stream.fileno(), owner.st_mode & 0o777)
            stream.write(content)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _format_header_line(indent: int, key: str, comment: str) -> str:
    suffix = f"  {comment}" if comment else ""
    return f"{' ' * indent}{key}:{suffix}\n"


def _strip_empty_root_scalar(lines: list[str]) -> list[str]:
    """If the entire document is just ``{}`` / ``null`` / ``~``, drop that scalar line."""
    content_indices = [
        idx
        for idx, line in enumerate(lines)
        if line.strip() and not line.strip().startswith("#")
    ]
    if len(content_indices) == 1:
        val, _ = _split_inline_comment(lines[content_indices[0]].strip())
        if _EMPTY_SCALAR_RE.match(val) and val:
            return [line for idx, line in enumerate(lines) if idx != content_indices[0]]
    return lines


def apply_template(path: Path, *, remote_url: str) -> bool:
    """Update ``memory.plugin.remote_url`` in a Swarm YAML file in place.

    When ``remote_url`` is empty and the file does not already contain a
    ``memory.plugin.remote_url`` entry, leaves the file untouched (returns
    ``False``). When ``remote_url`` is cleared from a previously populated
    value, resets ``memory.plugin.remote_url`` back to ``""`` cleanly.
    """
    if path.is_symlink():
        raise ValueError(f"Refusing to modify symlink: {path}")
    normalized = normalize_remote_url(remote_url)
    original = path.read_text(encoding="utf-8")
    lines = original.splitlines(keepends=True)

    mem_idx = _find_mapping_key(lines, 0, len(lines), 0, "memory")
    if mem_idx < 0:
        if not normalized:
            return False
        lines = _strip_empty_root_scalar(lines)
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.extend([
            "memory:\n",
            "  plugin:\n",
            f"    remote_url: {_format_yaml_string(normalized)}\n",
        ])
    else:
        mem_raw = lines[mem_idx].rstrip("\r\n")
        _, _, mem_rest = mem_raw.partition(":")
        mem_val, mem_comment = _split_inline_comment(mem_rest)
        mem_end = _block_bounds(lines, mem_idx, 0)

        if mem_val and _EMPTY_SCALAR_RE.match(mem_val):
            # Inline empty/null mapping (`memory: {}`, `memory: null`, `memory: ~`, with optional comment).
            if not normalized:
                return False
            mem_body_end = _trim_trailing_trivia(lines, mem_idx, mem_end)
            lines[mem_idx] = _format_header_line(0, "memory", mem_comment)
            lines[mem_idx + 1:mem_body_end] = [
                "  plugin:\n",
                f"    remote_url: {_format_yaml_string(normalized)}\n",
            ]
        elif mem_val.startswith("{"):
            # Inline flow mapping (`memory: {enabled: true, ...}`).
            flow = _parse_flow_mapping(mem_val)
            assert flow is not None
            plugin_val = flow.get("plugin")
            if plugin_val is None:
                if not normalized:
                    return False
                flow["plugin"] = {"remote_url": normalized}
            elif isinstance(plugin_val, dict):
                if not normalized and "remote_url" not in plugin_val:
                    return False
                if plugin_val.get("remote_url") == normalized:
                    return False
                plugin_val["remote_url"] = normalized
            else:
                raise ValueError("Existing memory.plugin must be a YAML mapping")
            mem_body_end = _trim_trailing_trivia(lines, mem_idx, mem_end)
            lines[mem_idx] = _format_header_line(0, "memory", mem_comment)
            lines[mem_idx + 1:mem_body_end] = _render_yaml_block(flow, 2)
        elif mem_val:
            raise ValueError("Existing top-level 'memory' must be a YAML mapping")
        else:
            plugin_indent = _detect_child_indent(lines, mem_idx, mem_end, 0, default_step=2)
            step = max(2, plugin_indent)
            plugin_idx = _find_mapping_key(lines, mem_idx + 1, mem_end, plugin_indent, "plugin")
            if plugin_idx < 0:
                if not normalized:
                    return False
                lines[mem_idx + 1:mem_idx + 1] = [
                    f"{' ' * plugin_indent}plugin:\n",
                    f"{' ' * (plugin_indent + step)}remote_url: {_format_yaml_string(normalized)}\n",
                ]
            else:
                plugin_raw = lines[plugin_idx].rstrip("\r\n")
                _, _, plugin_rest = plugin_raw.partition(":")
                plugin_val, plugin_comment = _split_inline_comment(plugin_rest)
                plugin_end = _block_bounds(lines, plugin_idx, plugin_indent)

                if plugin_val and _EMPTY_SCALAR_RE.match(plugin_val):
                    if not normalized:
                        return False
                    plugin_body_end = _trim_trailing_trivia(lines, plugin_idx, plugin_end)
                    lines[plugin_idx] = _format_header_line(plugin_indent, "plugin", plugin_comment)
                    lines[plugin_idx + 1:plugin_body_end] = [
                        f"{' ' * (plugin_indent + step)}remote_url: {_format_yaml_string(normalized)}\n"
                    ]
                elif plugin_val.startswith("{"):
                    flow = _parse_flow_mapping(plugin_val)
                    assert flow is not None
                    if not normalized and "remote_url" not in flow:
                        return False
                    if flow.get("remote_url") == normalized:
                        return False
                    flow["remote_url"] = normalized
                    plugin_body_end = _trim_trailing_trivia(lines, plugin_idx, plugin_end)
                    lines[plugin_idx] = _format_header_line(plugin_indent, "plugin", plugin_comment)
                    lines[plugin_idx + 1:plugin_body_end] = _render_yaml_block(flow, plugin_indent + step, step)
                elif plugin_val:
                    raise ValueError("Existing memory.plugin must be a YAML mapping")
                else:
                    url_indent = _detect_child_indent(lines, plugin_idx, plugin_end, plugin_indent, default_step=step)
                    url_prefix = " " * url_indent
                    url_pattern = re.compile(rf"^{re.escape(url_prefix)}remote_url:(?:[ \t]+.*|[ \t]*)$")
                    url_spans: list[tuple[int, int]] = []
                    idx = plugin_idx + 1
                    while idx < plugin_end:
                        if url_pattern.match(lines[idx].rstrip("\r\n")):
                            raw_end = _block_bounds(lines, idx, url_indent)
                            url_spans.append((idx, _trim_trailing_trivia(lines, idx, raw_end)))
                            idx = raw_end
                        else:
                            idx += 1
                    if url_spans:
                        # Update the first occurrence (collapsing any multi-line scalar/list
                        # residue) and remove any duplicate remote_url entries in the same mapping.
                        for dup_start, dup_end in reversed(url_spans[1:]):
                            del lines[dup_start:dup_end]
                        first_start, first_end = url_spans[0]
                        if first_end > first_start + 1:
                            # Multi-line value replaced by clean single-line scalar.
                            _, _, rest = lines[first_start].rstrip("\r\n").partition(":")
                            _, comment = _split_inline_comment(rest)
                            suffix = f"  {comment}" if comment else ""
                            lines[first_start:first_end] = [
                                f"{url_prefix}remote_url: {_format_yaml_string(normalized)}{suffix}\n"
                            ]
                        else:
                            lines[first_start] = _replace_remote_url_line(
                                lines[first_start], url_indent, normalized
                            )
                    else:
                        if not normalized:
                            return False
                        lines[plugin_idx + 1:plugin_idx + 1] = [
                            f"{url_prefix}remote_url: {_format_yaml_string(normalized)}\n"
                        ]

    rendered = "".join(lines)
    if rendered == original:
        return False
    _write_atomic(path, rendered)
    return True


def sync_users(root: Path, *, remote_url: str) -> tuple[int, int, int]:
    """Apply ``memory.plugin.remote_url`` across existing user workspaces."""
    if not root.is_dir():
        raise ValueError(f"User root directory not found: {root}")
    normalized = normalize_remote_url(remote_url)
    updated = unchanged = failed = 0
    for path in sorted(root.glob("*/.jiuwenswarm/config/config.yaml")):
        try:
            if apply_template(path, remote_url=normalized):
                updated += 1
            else:
                unchanged += 1
        except (OSError, ValueError) as exc:
            failed += 1
            print(f"Failed to sync memory config {path}: {exc}", file=sys.stderr)
    print(f"User memory sync: updated={updated}, unchanged={unchanged}, failed={failed}")
    return updated, unchanged, failed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--template", type=Path)
    target.add_argument("--users-root", type=Path)
    parser.add_argument("--remote-url", default="")
    args = parser.parse_args()
    if args.users_root is not None:
        _, _, failed = sync_users(args.users_root, remote_url=args.remote_url)
        sys.exit(1 if failed else 0)
    apply_template(args.template, remote_url=args.remote_url)


if __name__ == "__main__":
    main()
