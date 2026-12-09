#!/usr/bin/env python3
"""Validate managed Markdown metadata and maintain a deterministic relative index.

Frontmatter is deliberately restricted to key: JSON-value lines, a YAML subset.
No third-party dependencies, Git mutations, or document rewrites are performed.
"""
import argparse
from datetime import date
import json
from pathlib import Path
import re
import sys
import tempfile


KINDS = {"design": ("design", "D"), "spec": ("specs", "S"),
         "feature": ("features", "F")}
STATES = {"design": {"proposal", "active", "archived"},
          "spec": {"current", "deprecated"}, "feature": {"implemented", "partial"}}
FIELDS = {"id", "type", "title", "status", "created", "updated", "designs"}


def read_document(path, docs):
    if path.is_symlink() or not path.resolve().is_relative_to(docs.resolve()):
        raise ValueError("document symlink or path outside document root")
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError("missing frontmatter")
    meta = {}
    for line in lines[1:lines.index("---", 1)]:
        if not line.strip():
            continue
        key, separator, raw = line.partition(":")
        if not separator or key not in FIELDS or key in meta:
            raise ValueError(f"unknown or duplicate metadata field: {key}")
        try:
            meta[key] = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{key}: use a JSON string or string list") from exc
    if missing := FIELDS - meta.keys():
        raise ValueError("missing fields: " + ", ".join(sorted(missing)))
    for key in FIELDS - {"designs"}:
        if not isinstance(meta[key], str) or not meta[key].strip():
            raise ValueError(f"{key}: expected nonempty string")
    kind = meta["type"]
    if kind not in KINDS:
        raise ValueError("type: expected design, spec or feature")
    folder, prefix = KINDS[kind]
    identity = meta["id"]
    if not re.fullmatch(prefix + r"[0-9]{2,}", identity):
        raise ValueError("id: expected type prefix and at least two digits")
    relative = path.relative_to(docs)
    if relative.parts[0] != folder or not re.fullmatch(identity + r"-[a-z0-9]+(?:-[a-z0-9]+)*\.md", path.name):
        raise ValueError("document directory or filename does not match type/id")
    if meta["status"] not in STATES[kind]:
        raise ValueError("status: invalid value for document type")
    if kind == "design":
        stage = {"proposal": "proposals", "active": "active", "archived": "archive"}[meta["status"]]
        if len(relative.parts) != 3 or relative.parts[1] != stage:
            raise ValueError("status does not match design directory")
    elif len(relative.parts) != 2:
        raise ValueError("specs and features use flat directories")
    for key in ("created", "updated"):
        try:
            if date.fromisoformat(meta[key]).isoformat() != meta[key]:
                raise ValueError()
        except ValueError as exc:
            raise ValueError(f"{key}: expected YYYY-MM-DD calendar date") from exc
    if meta["updated"] < meta["created"]:
        raise ValueError("updated precedes created")
    if any(ch in meta["title"] for ch in "\n\r|[]<>`\\"):
        raise ValueError("title contains unsafe Markdown table/link characters")
    relations = meta["designs"]
    if not isinstance(relations, list) or any(not isinstance(v, str) or not re.fullmatch(r"D[0-9]{2,}", v) for v in relations):
        raise ValueError("designs: expected list of design ids")
    if len(set(relations)) != len(relations):
        raise ValueError("designs: duplicate relationship")
    if identity in relations:
        raise ValueError("designs: self relationship is not allowed")
    return meta


def synchronize(root, check=False):
    docs = root / "docs"
    if not docs.is_dir() or docs.is_symlink():
        raise ValueError("missing or symlinked docs")
    if not docs.resolve().is_relative_to(root.resolve()):
        raise ValueError("document root escapes repository")
    entries, identities = [], set()
    for folder, _prefix in KINDS.values():
        base = docs / folder
        if base.is_symlink():
            raise ValueError(f"symlink directory: {folder}")
        for path in sorted(base.rglob("*")):
            if path.is_symlink():
                raise ValueError(f"symlink path: {path.relative_to(docs)}")
            if not path.is_file() or path.suffix != ".md":
                continue
            if path.name == "README.md":
                continue
            try:
                meta = read_document(path, docs)
            except (ValueError, OSError) as exc:
                raise ValueError(f"{path.relative_to(docs)}: {exc}") from exc
            if meta["id"] in identities:
                raise ValueError(f"duplicate identity: {meta['id']}")
            identities.add(meta["id"])
            entries.append((path, meta))
    design_ids = {meta["id"] for _, meta in entries if meta["type"] == "design"}
    for path, meta in entries:
        if unknown := set(meta["designs"]) - design_ids:
            raise ValueError(f"{path.name}: unknown designs: {', '.join(sorted(unknown))}")
    lines = ["# 工程文档索引", "", "<!-- Generated by .agents/scripts/manage_docs.py; do not edit. -->", "",
             "| ID | 类型 | 文档 | 状态 | 更新日期 | 关联设计 |", "|---|---|---|---|---|---|"]
    for path, meta in sorted(entries, key=lambda row: row[1]["id"]):
        rel = path.relative_to(docs).as_posix()
        designs = ", ".join(meta["designs"]) or "—"
        lines.append(f"| {meta['id']} | {meta['type']} | [{meta['title']}]({rel}) | {meta['status']} | {meta['updated']} | {designs} |")
    content = "\n".join(lines) + "\n"
    index = docs / "INDEX.md"
    if index.is_symlink():
        raise ValueError("symlink index is not allowed")
    if check:
        if not index.exists() or index.read_text(encoding="utf-8") != content:
            raise ValueError("INDEX.md is stale; run without --check")
    else:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                             prefix=".INDEX-", suffix=".tmp", dir=docs,
                                             delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(content)
            temporary.replace(index)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return len(entries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--check", action="store_true", help="Validate metadata and index without writing")
    args = parser.parse_args()
    try:
        count = synchronize(args.root, args.check)
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Validated {count} documents; index {'checked' if args.check else 'updated'}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
