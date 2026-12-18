"""Large live tool results: head + tail + a saved file read_file can open."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import no_live_desktop  # noqa: F401

from omarchy_ai.execution import output_store, provenance
from omarchy_ai.voice.gemini_live import MAX_TOOL_RESPONSE_CHARS, _bounded_tool_message


class OutputStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "tool_outputs"
        p = patch.object(output_store, "directory", lambda: self.dir)
        p.start()
        self.addCleanup(p.stop)

    def test_short_results_are_unchanged(self):
        self.assertEqual(_bounded_tool_message("ok", store_over=6000, tool="t"), "ok")
        self.assertFalse(self.dir.exists())

    def test_a_long_result_keeps_both_ends_and_points_to_the_whole(self):
        text = "HEAD " + "x" * 20000 + " TAIL"
        out = _bounded_tool_message(text, store_over=6000, tool="inspect_browser")
        self.assertLessEqual(len(out), 6000)
        self.assertTrue(out.startswith("HEAD"))
        self.assertTrue(out.endswith("TAIL"))
        [saved] = list(self.dir.iterdir())
        self.assertEqual(saved.read_text(), text)
        self.assertIn(saved.name, out)
        self.assertEqual(os.stat(saved).st_mode & 0o777, 0o600)

    def test_an_untrusted_result_stays_fenced(self):
        fenced = provenance.fence("mail body " * 3000, "web:mail.example")
        out = _bounded_tool_message(fenced, store_over=6000, tool="composio")
        self.assertTrue(provenance.fenced(out))
        self.assertIn("read_file path=", provenance.unfence(out))

    def test_json_is_stored_indented_for_start_line(self):
        data = json.dumps({"items": [{"n": i, "text": "y" * 50} for i in range(300)]})
        _bounded_tool_message(data, store_over=6000, tool="t")
        [saved] = list(self.dir.iterdir())
        self.assertGreater(saved.read_text().count("\n"), 300)

    def test_off_by_default_keeps_the_old_cut(self):
        text = "z" * (MAX_TOOL_RESPONSE_CHARS + 10)
        out = _bounded_tool_message(text)
        self.assertIn("tool result truncated", out)
        self.assertFalse(self.dir.exists())

    def test_old_files_are_pruned(self):
        with patch.object(output_store, "KEEP_FILES", 2):
            for i in range(4):
                output_store.save(f"r{i}", "t")
        self.assertEqual(len(list(self.dir.iterdir())), 2)


if __name__ == "__main__":
    unittest.main()
