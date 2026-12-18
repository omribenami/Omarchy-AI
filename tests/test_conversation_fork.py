"""A new chat seeded from an old one (core/conversations.py fork(), the
phone's POST /api/conversations/<id>/fork, core/summarize.py session_context())."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import no_live_desktop  # noqa: F401 -- run alone too: no real notification, push or desktop command
from omarchy_ai.core import conversations, summarize
from omarchy_ai.phone import server
from omarchy_ai.voice import fallback


class ForkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for target, value in (
            ("DIR", root / "conversations"),
            ("ATTACHMENTS_DIR", root / "attachments"),
            ("_cache", {}),
            ("_dirty", {}),
        ):
            patcher = patch.object(conversations, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        conversations.DIR.mkdir()
        for target in ("_maybe_title", "_maybe_summarize", "sync_installs"):
            patcher = patch.object(conversations, target)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(
            conversations, "_redact", side_effect=lambda text, speech: text
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tasks = lambda _task_id: None
        self.old = conversations.create("phone-text")
        conversations._load(self.old)["title"] = "Garden irrigation"
        conversations.add_line(
            self.old, "user", "the drip line in the back bed leaks at the elbow."
        )
        conversations.add_line(
            self.old, "assistant", "Replace the elbow with a half-inch barbed one."
        )
        conversations.flush()

    def post(self, path, paired=True):
        handler = server._Handler.__new__(server._Handler)
        handler.path = path
        handler._is_paired = lambda: paired
        sent = []
        handler._send_json = lambda code, payload: sent.append((code, payload))
        handler.do_POST()
        return sent[0]

    def test_endpoint_forks_known_chats_only_when_paired(self):
        self.assertEqual(
            self.post(f"/api/conversations/{self.old}/fork", paired=False)[0], 403
        )
        self.assertEqual(
            self.post("/api/conversations/20990101-000000-abcdef/fork")[0], 404
        )
        code, payload = self.post(f"/api/conversations/{self.old}/fork")
        self.assertEqual(code, 200, payload)
        new = payload["id"]
        self.assertNotEqual(new, self.old)
        got = conversations.get(new, tasks=self.tasks)
        self.assertEqual(got["lines"], [])
        self.assertEqual(got["from"], self.old)
        self.assertEqual(got["title"], "Garden irrigation (cont.)")
        self.assertTrue((conversations.DIR / f"{new}.json").is_file())
        # The old chat is untouched.
        self.assertEqual(len(conversations.get(self.old, tasks=self.tasks)["lines"]), 2)

    def test_new_chat_opens_with_the_old_ones_context(self):
        new = conversations.fork(self.old)
        context = summarize.session_context(new, tasks=self.tasks)
        self.assertIn(
            'Earlier chat "Garden irrigation" that this new chat continues', context
        )
        self.assertIn("leaks at the elbow", context)
        self.assertIn("leaks at the elbow", conversations.context(new))
        # A chat that was never forked reads as before.
        self.assertNotIn(
            "Earlier chat", summarize.session_context(self.old, tasks=self.tasks)
        )

    def test_once_the_new_chat_has_lines_both_are_there_within_limits(self):
        new = conversations.fork(self.old)
        conversations.add_line(new, "user", "what size was that elbow again?")
        conversations.flush()
        context = summarize.session_context(new, tasks=self.tasks)
        self.assertIn("Earlier chat", context)
        self.assertIn("This chat so far:", context)
        self.assertLess(
            context.index("Earlier chat"), context.index("what size was that elbow")
        )
        self.assertIn("elbow", context[: context.index("This chat so far:")])
        verbatim = conversations.context(new)
        self.assertTrue(verbatim.endswith("User: what size was that elbow again?"))
        self.assertIn("leaks at the elbow", verbatim)
        # A long old chat still fits: its part stays in half the summary budget.
        for n in range(200):
            conversations.add_line(
                self.old,
                "user",
                f"please check valve number {n} in zone {n % 7} today.",
            )
            conversations.add_line(self.old, "assistant", f"Valve {n} checked.")
        conversations.flush()
        context = summarize.session_context(new, tasks=self.tasks)
        before = context[: context.index("This chat so far:")]
        self.assertLess(len(before), summarize.SUMMARY_CHARS // 2 + 400)
        self.assertLessEqual(
            len(conversations.context(new)), conversations.CONTEXT_CHARS
        )

    def test_reconnect_keeps_the_earlier_chat(self):
        new = conversations.fork(self.old)
        transcript = []
        for n in range(fallback.CARRY_OVER_TURNS + 3):
            transcript += [
                {"role": "user", "text": f"question {n} about the timer?"},
                {"role": "assistant", "text": f"Answer {n}."},
            ]
            conversations.add_line(new, "user", f"question {n} about the timer?")
            conversations.add_line(new, "assistant", f"Answer {n}.")
        conversations.flush()
        text = fallback.carry_over(transcript, False, True, new)
        self.assertIn('Earlier chat "Garden irrigation"', text)

    def test_a_deleted_source_leaves_a_plain_chat(self):
        new = conversations.fork(self.old)
        self.assertTrue(conversations.delete(self.old))
        self.assertEqual(summarize.session_context(new, tasks=self.tasks), "")
        self.assertEqual(conversations.context(new), "")
        self.assertIsNone(conversations.fork(self.old))


if __name__ == "__main__":
    unittest.main()
