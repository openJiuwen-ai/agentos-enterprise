"""Exercise document validation and indexing through its public CLI."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "manage_docs.py"


class DocumentLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.docs = self.root / "docs"
        self.docs.mkdir(parents=True)

    def document(self, path="specs/S01-lifecycle.md", **overrides):
        fields = dict(id="S01", type="spec", title="Lifecycle", status="current",
                      created="2026-12-09", updated="2026-12-09", designs=[])
        fields.update(overrides)
        text = "---\n" + "\n".join(f"{k}: {json.dumps(v, ensure_ascii=False)}"
                                       for k, v in fields.items()) + "\n---\n\n# Lifecycle\n"
        target = self.docs / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def run_tool(self, *args):
        return subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), *args],
                              text=True, encoding="utf-8", capture_output=True)

    def test_sync_builds_relative_index_and_check_does_not_write(self):
        self.document()
        result = self.run_tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        index = self.docs / "INDEX.md"
        self.assertIn("[Lifecycle](specs/S01-lifecycle.md)", index.read_text(encoding="utf-8"))
        index.write_text("stale\n")
        result = self.run_tool("--check")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(index.read_text(encoding="utf-8"), "stale\n")

    def test_metadata_error_preserves_existing_index(self):
        self.document()
        self.assertEqual(self.run_tool().returncode, 0)
        before = (self.docs / "INDEX.md").read_bytes()
        self.document(updated="2026-02-30")
        result = self.run_tool()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("updated", result.stderr)
        self.assertEqual((self.docs / "INDEX.md").read_bytes(), before)

    def test_duplicate_identity_is_rejected(self):
        self.document()
        self.document("specs/S01-other.md")
        result = self.run_tool()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("duplicate", result.stderr)

    def test_unknown_design_relationship_is_rejected(self):
        self.document(designs=["D01"])
        result = self.run_tool()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("D01", result.stderr)

    def test_design_move_keeps_identity_and_updates_index(self):
        draft = self.document("design/proposals/D01-order.md", id="D01", type="design", status="proposal")
        self.document(designs=["D01"])
        self.assertEqual(self.run_tool().returncode, 0)
        body = draft.read_text(encoding="utf-8").replace('"proposal"', '"active"')
        target = self.docs / "design/active/D01-order.md"
        target.parent.mkdir(parents=True)
        target.write_text(body)
        draft.unlink()
        self.assertEqual(self.run_tool().returncode, 0)
        index = (self.docs / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("design/active/D01-order.md", index)
        self.assertNotIn("design/proposals/D01-order.md", index)

    def test_status_must_match_design_directory(self):
        self.document("design/active/D01-order.md", id="D01", type="design", status="proposal")
        result = self.run_tool()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("status", result.stderr)

    def test_missing_metadata_is_rejected(self):
        self.document().write_text("# Missing metadata\n")
        self.assertNotEqual(self.run_tool().returncode, 0)

    def test_document_symlink_outside_root_is_rejected(self):
        external = self.root / "outside.md"
        external.write_text("private\n")
        link = self.docs / "specs/S02-outside.md"
        link.parent.mkdir()
        try:
            link.symlink_to(external)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.assertNotEqual(self.run_tool().returncode, 0)
        self.assertEqual(external.read_text(encoding="utf-8"), "private\n")

    def test_unsafe_markdown_title_is_rejected(self):
        self.document(title="Broken | [link](outside)")
        self.assertNotEqual(self.run_tool().returncode, 0)

    def test_title_ending_in_backslash_is_rejected(self):
        self.document(title="Broken\\")
        self.assertNotEqual(self.run_tool().returncode, 0)

    def test_nested_symlink_directory_is_rejected(self):
        self.document()
        external = self.root / "external"
        external.mkdir()
        link = self.docs / "features" / "linked"
        link.parent.mkdir()
        try:
            link.symlink_to(external, target_is_directory=True)
        except OSError:
            self.skipTest("directory symlinks unavailable")
        result = self.run_tool()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symlink", result.stderr)

    def test_existing_temporary_hardlink_is_not_overwritten(self):
        self.document()
        outside = self.root / "unrelated.txt"
        outside.write_text("keep this data\n")
        (self.docs / ".INDEX.md.tmp").hardlink_to(outside)
        result = self.run_tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep this data\n")

    def test_design_cannot_refer_to_itself(self):
        self.document("design/proposals/D01-order.md", id="D01", type="design",
                      status="proposal", designs=["D01"])
        result = self.run_tool()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("self", result.stderr)

    def test_user_documents_are_preserved_and_excluded_from_engineering_index(self):
        self.document()
        user_doc = self.docs / "zh" / "tutorial" / "quick-start.md"
        user_doc.parent.mkdir(parents=True)
        user_doc.write_text("# User guide without engineering metadata\n", encoding="utf-8")
        result = self.run_tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(user_doc.read_text(encoding="utf-8"), "# User guide without engineering metadata\n")
        index = (self.docs / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("[Lifecycle](specs/S01-lifecycle.md)", index)
        self.assertNotIn("quick-start", index)
        self.assertFalse((self.root / ".agents" / "agent-docs").exists())


if __name__ == "__main__":
    unittest.main()
