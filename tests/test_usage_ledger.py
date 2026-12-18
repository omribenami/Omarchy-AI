"""Provider-reported token usage is kept, one line per response (core/usage.py)."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import no_live_desktop  # noqa: F401

from omarchy_ai.core import jev, usage


class UsageLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "usage.jsonl"
        p = patch.object(usage, "path", lambda: self.file)
        p.start()
        self.addCleanup(p.stop)

    def lines(self):
        return [json.loads(x) for x in self.file.read_text().splitlines()]

    def test_gemini_usage_metadata_with_modalities(self):
        audio = SimpleNamespace(modality=SimpleNamespace(name="AUDIO"), token_count=900)
        text = SimpleNamespace(modality=SimpleNamespace(name="TEXT"), token_count=12000)
        meta = SimpleNamespace(
            prompt_token_count=12900,
            response_token_count=300,
            total_token_count=13200,
            cached_content_token_count=None,
            tool_use_prompt_token_count=None,
            thoughts_token_count=None,
            prompt_tokens_details=[audio, text],
            response_tokens_details=[
                SimpleNamespace(modality=SimpleNamespace(name="AUDIO"), token_count=300)
            ],
        )
        usage.gemini("s1", "gemini-live", meta)
        [line] = self.lines()
        self.assertEqual(
            (line["input"], line["output"], line["session"]), (12900, 300, "s1")
        )
        self.assertEqual(line["input_by_modality"], {"audio": 900, "text": 12000})
        self.assertNotIn("cached", line)

    def test_jev_ask_records_its_usage_and_cost(self):
        response = {
            "model": "typesafe-ai/jev",
            "answers": {"q": {"type": "boolean", "probability": 0.9}},
            "usage": {"inputTokens": 280, "outputTokens": 20},
            "providerMetadata": {"gateway": {"cost": "0.0000117"}},
        }
        jev.Jev(lambda state, questions, timeout=8: response).ask(
            {"x": 1}, {"q": jev.boolean("?")}
        )
        [line] = self.lines()
        self.assertEqual(
            (line["model"], line["input"], line["output"]), ("typesafe-ai/jev", 280, 20)
        )
        self.assertEqual(
            usage.summarize(self.lines())["typesafe-ai/jev/evaluation"]["cost"],
            0.0000117,
        )

    def test_an_unwritable_ledger_never_raises(self):
        with patch.object(usage, "path", lambda: Path("/proc/forbidden/usage.jsonl")):
            usage.record("m", "k", 1, 1)


if __name__ == "__main__":
    unittest.main()
