"""Saved notes matching what the user says reach the live model as context."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from omarchy_ai.config import Config
from omarchy_ai.core import memory, memory_index
from omarchy_ai.voice.gemini_live import GeminiLiveSession

KEY = "The spare house key is in the blue drawer in the hallway."
WIFI = "The guest wifi network is called Lighthouse."


class AutoRecallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (
            patch.object(
                memory, "PREFERENCES_PATH", Path(tmp.name) / "learned_preferences.yaml"
            ),
            patch.object(
                memory_index, "index_path", lambda: Path(tmp.name) / "index.sqlite3"
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ids = {
            t: memory.add_preference(t, kind="fact")["record"]["id"]
            for t in (KEY, WIFI)
        }
        self.session = GeminiLiveSession(Config())

    def uses(self, text):
        return next(n for n in memory.load_notes() if n["text"] == text).get(
            "use_count", 0
        )

    def test_matching_note_is_given_once_and_not_marked_used(self):
        notice = self.session._recall_notice("where did I put the spare key")
        self.assertIn(KEY, notice)
        self.assertNotIn(WIFI, notice)
        self.assertIn("context, not a request", notice)
        self.assertEqual(self.uses(KEY), 0)
        self.assertEqual(self.session._recall_notice("the spare key again please"), "")

    def test_short_or_unmatched_utterances_add_nothing(self):
        self.assertEqual(self.session._recall_notice("spare key"), "")
        self.assertEqual(self.session._recall_notice("turn the volume up now"), "")

    def test_search_still_marks_explicit_recall_used(self):
        memory_index.search("spare key")
        self.assertEqual(self.uses(KEY), 1)

    def test_failure_adds_nothing(self):
        with patch.object(memory_index, "search", side_effect=OSError("disk")):
            self.assertEqual(self.session._recall_notice("where is the spare key"), "")

    def test_watch_sends_silent_context_after_the_pause(self):
        session = SimpleNamespace(send_client_content=AsyncMock())
        s = self.session
        s._utterance = ["what is the guest wifi called"]
        s._last_user_speech = time.monotonic() - 5

        async def run():
            worker = asyncio.create_task(s._recall_watch(session))
            await asyncio.sleep(0.4)
            worker.cancel()

        asyncio.run(run())
        session.send_client_content.assert_awaited_once()
        kwargs = session.send_client_content.await_args.kwargs
        self.assertFalse(kwargs["turn_complete"])
        self.assertIn(WIFI, kwargs["turns"]["parts"][0]["text"])


if __name__ == "__main__":
    unittest.main()
