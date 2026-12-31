# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Apply AgentOS tracing settings to templates and existing user configs."""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path

_ENDPOINT_PATTERN = re.compile(r"[A-Za-z0-9._:~-]+")
_TELEMETRY_KEYS = ("enabled", "exporter", "endpoint", "protocol")
_OBSERVABILITY_BLOCKS = ("team_observability:", "agent_observability:")
_OBSERVABILITY_KEYS = ("enabled", "exporter", "endpoint")
_RUNTIME_OBSERVABILITY = "runtime_observability:"


class MissingTraceBlockError(ValueError):
    """A historical config does not define a required tracing block."""


def normalize_endpoint(value: str) -> str:
    """Return the Python OTLP/gRPC endpoint with an http scheme.

    ``trace_otlp_endpoints`` is intentionally a ``host:port`` list because the
    AgentRuntime Go/C++ exporters do not accept a URL scheme. Python exporters
    use the http scheme for an insecure gRPC endpoint.
    """
    endpoint = str(value or "").strip()
    if endpoint.startswith("https://"):
        raise ValueError("https endpoints are not supported")
    if endpoint.startswith("http://"):
        endpoint = endpoint[len("http://") :]
    if not endpoint or not _ENDPOINT_PATTERN.fullmatch(endpoint):
        raise ValueError("endpoint must be host:port")
    return f"http://{endpoint}"


def _block_bounds(lines: list[str], header: str) -> tuple[int, int]:
    """Return the [start, end) line range of a top-level block."""
    start = -1
    for index, line in enumerate(lines):
        if line.rstrip() == header:
            start = index
            break
    if start < 0:
        raise MissingTraceBlockError(f"{header} block not found")

    end = len(lines)
    for index in range(start + 1, len(lines)):
        stripped = lines[index].strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(lines[index]) - len(lines[index].lstrip())
        if indent <= len(header) - len(header.lstrip()):
            end = index
            break
    return start, end


def _render_key(key: str, value: str) -> str:
    return f"  {key}:{f' {value}' if value else ''}\n"


def _replace_key(line: str, key: str, value: str) -> str:
    comment = ""
    if "#" in line:
        raw_comment = line.split("#", 1)[1].strip()
        if raw_comment:
            comment = f"  # {raw_comment}"
    return f"{_render_key(key, value).rstrip()}{comment}\n"


def _rewrite_block(lines: list[str], header: str, keys: tuple[str, ...], values: dict[str, str]) -> None:
    """Rewrite the two-space keys of one top-level block."""
    start, end = _block_bounds(lines, header)
    prefix = " " * (len(header) - len(header.lstrip()))
    found: set[str] = set()
    for index in range(start + 1, end):
        for key in keys:
            if re.match(rf"^{prefix}  {re.escape(key)}:", lines[index]):
                lines[index] = prefix + _replace_key(lines[index], key, values[key])
                found.add(key)
                break

    missing = [key for key in keys if key not in found]
    if missing:
        insert_at = start + 1
        inserts = [prefix + _render_key(key, values[key]) for key in missing]
        lines[insert_at:insert_at] = inserts


def _has_block(lines: list[str], header: str) -> bool:
    return any(line.rstrip() == header for line in lines)


def _ensure_block(lines: list[str], header: str) -> None:
    """Append a top-level block behind ``telemetry`` when the config predates it.

    AgentOS skips the startup template migration, so configs generated before
    a block existed never gain it; the block itself is created here so the
    regular key rewrite applies to new and existing configurations alike.
    """
    if _has_block(lines, header):
        return
    _, end = _block_bounds(lines, "telemetry:")
    lines[end:end] = [f"{header}\n"]


@contextmanager
def _config_lock(path: Path):
    lock_path = path.with_name(path.stem + ".lock")
    try:
        import portalocker
    except ImportError:
        try:
            import fcntl
        except ImportError:
            yield
            return
        with lock_path.open("a+") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        return
    try:
        with portalocker.Lock(str(lock_path), timeout=10):
            if hasattr(os, "chown") and hasattr(os, "geteuid") and os.geteuid() == 0:
                owner = path.stat()
                os.chown(lock_path, owner.st_uid, owner.st_gid)
            yield
    except portalocker.exceptions.LockException as exc:
        raise OSError(f"cannot lock tracing configuration: {path}") from exc


def _replace_atomic(path: Path, rendered: str) -> None:
    owner = path.stat()
    fd, temporary = tempfile.mkstemp(prefix=".agentos-trace-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if hasattr(os, "fchown"):
                os.fchown(stream.fileno(), owner.st_uid, owner.st_gid)
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), owner.st_mode & 0o777)
            stream.write(rendered.encode("utf-8"))
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def apply_template(path: Path, *, endpoint: str) -> bool:
    """Rewrite existing tracing switches and OTLP gRPC settings in the template."""
    with _config_lock(path):
        original = path.read_text(encoding="utf-8")
        lines = original.splitlines(keepends=True)
        normalized = normalize_endpoint(endpoint) if endpoint else ""
        enabled = "true" if normalized else "false"
        _rewrite_block(lines, "telemetry:", _TELEMETRY_KEYS, {
            "enabled": enabled,
            "exporter": "otlp",
            "endpoint": normalized,
            "protocol": "grpc",
        })

        obs_values = {"enabled": enabled, "exporter": "otlp_grpc", "endpoint": normalized}
        if any(line.rstrip() == "observability:" for line in lines):
            _rewrite_block(lines, "observability:", ("exporter", "endpoint"), obs_values)
            start, end = _block_bounds(lines, "observability:")
            block = lines[start:end]
            for header in ("  team:", "  agent:"):
                _rewrite_block(block, header, ("enabled",), obs_values)
            lines[start:end] = block
        else:
            for header in _OBSERVABILITY_BLOCKS:
                _rewrite_block(lines, header, _OBSERVABILITY_KEYS, obs_values)

        _ensure_block(lines, _RUNTIME_OBSERVABILITY)
        _rewrite_block(lines, _RUNTIME_OBSERVABILITY, _OBSERVABILITY_KEYS, obs_values)

        rendered = "".join(lines)
        if rendered == original:
            return False
        _replace_atomic(path, rendered)
        return True


def sync_paths(paths: Iterable[Path], *, endpoint: str) -> tuple[int, int, int]:
    if endpoint:
        normalize_endpoint(endpoint)
    updated = unchanged = failed = skipped = 0
    for path in sorted({Path(path) for path in paths}):
        try:
            if apply_template(path, endpoint=endpoint):
                updated += 1
            else:
                unchanged += 1
        except MissingTraceBlockError as exc:
            skipped += 1
            print(f"WARNING: Skipping tracing sync for {path}: {exc}; configuration unchanged", file=sys.stderr)
        except (OSError, ValueError) as exc:
            failed += 1
            print(f"Failed to sync {path}: {exc}", file=sys.stderr)
    print(f"User trace sync: updated={updated}, unchanged={unchanged}, skipped={skipped}, failed={failed}")
    return updated, unchanged, failed


def sync_users(root: Path, *, endpoint: str) -> tuple[int, int, int]:
    if not root.is_dir():
        raise ValueError(f"User root directory not found: {root}")
    return sync_paths(sorted(root.glob("*/.jiuwenswarm/config/config.yaml")), endpoint=endpoint)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--template", type=Path)
    target.add_argument("--users-root", type=Path)
    parser.add_argument("--endpoint", default="")
    args = parser.parse_args()
    if args.users_root is not None:
        _, _, failed = sync_users(args.users_root, endpoint=args.endpoint)
        sys.exit(1 if failed else 0)
    apply_template(args.template, endpoint=args.endpoint)


if __name__ == "__main__":
    main()
