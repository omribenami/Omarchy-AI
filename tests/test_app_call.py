"""A voice call that comes from inside an app (phone/app_call.py)."""

from __future__ import annotations

import json
import threading
import unittest
from typing import Any
from unittest.mock import patch

from omarchy_ai.config import Config
from omarchy_ai.core import origin
from omarchy_ai.execution import tools
from omarchy_ai.execution.actions import ActionResult
from omarchy_ai.phone import app_call, server
from omarchy_ai.phone.gemini import _phone_message
from omarchy_ai.voice.gemini_live import GeminiLiveSession

APP: dict[str, Any] = {
    "name": "the workshop",
    "instructions": "Parts are on the bench.",
    "description": "Act in the workshop.",
    "parameters": {"type": "object", "properties": {"action": {"type": "string"}}},
    "elsewhere": ["forge:viewer"],
}


def app() -> app_call.App:
    parsed = app_call.parse(APP)
    assert parsed is not None
    return parsed


class AppCallTests(unittest.TestCase):
    def link(self, sent: list[dict[str, Any]], connected: bool = True) -> app_call.Link:
        self.turn = "t1"

        def send(event: dict[str, Any]) -> bool:
            sent.append(event)
            return connected

        return app_call.Link(app(), send, lambda: self.turn)

    def test_only_a_whole_app_is_accepted(self) -> None:
        self.assertIsNone(app_call.parse(None))
        for wrong in (
            [],
            {},
            {**APP, "name": ""},
            {**APP, "instructions": "x" * 9000},
            {**APP, "parameters": {"type": "string"}},
            {**APP, "elsewhere": [1]},
        ):
            with self.assertRaises(ValueError):
                app_call.parse(wrong)

    def test_an_action_waits_for_the_apps_own_answer(self) -> None:
        sent: list[dict[str, Any]] = []
        link = self.link(sent)
        results: list[ActionResult] = []
        worker = threading.Thread(
            target=lambda: results.append(link.run({"action": "gallery_open"}))
        )
        worker.start()
        while not sent:
            pass
        link.answered({"id": "another call", "ok": True, "message": "late"})
        reply = json.dumps(
            {
                "type": "omarchy.tool_result",
                "id": sent[0]["id"],
                "ok": True,
                "message": "open",
            }
        )
        parsed = _phone_message(reply)
        assert parsed is not None
        self.assertEqual(parsed[0], "result")
        link.answered(parsed[1])
        worker.join(5)
        self.assertEqual(sent[0]["arguments"], {"action": "gallery_open"})
        self.assertEqual((results[0].ok, results[0].message), (True, "open"))

    def test_no_connection_and_no_answer_are_failures(self) -> None:
        self.assertFalse(self.link([], connected=False).run({}).ok)
        with patch.object(app_call, "SECONDS", 0.01):
            self.assertIn("did not answer", self.link([]).run({}).message)

    def test_a_call_for_another_screen_is_sent_back_once_a_turn(self) -> None:
        """2026-12-26 22:48: "open the gallery" became Google Photos on this computer."""
        adapter = GeminiLiveSession(Config())
        adapter.before_tool = self.link([]).redirect
        with patch(
            "omarchy_ai.voice.gemini_live.run_action",
            return_value=ActionResult(True, "ran"),
        ):
            photos = {"command": "Google Photos"}
            self.assertFalse(adapter._run_tool("execute_command", photos).ok)
            self.assertTrue(adapter._run_tool("execute_command", photos).ok)
            self.turn = "t2"
            self.assertFalse(adapter._run_tool("execute_command", photos).ok)
            self.assertFalse(adapter._run_tool("forge", {"operation": "viewer"}).ok)
            self.assertTrue(adapter._run_tool("forge", {"operation": "library"}).ok)
            self.assertTrue(adapter._run_tool("volume_up", {}).ok)

    def test_the_channel_says_where_the_user_is(self) -> None:
        talking_to, at_computer = origin.CHANNELS[app_call.CHANNEL]
        self.assertIn("app", talking_to)
        self.assertFalse(at_computer)
        self.assertEqual(tools.effect_class(app_call.TOOL), tools.REVERSIBLE)
        self.assertIn(app_call.TOOL, app().note())

    def test_the_offer_carries_the_app_to_the_call(self) -> None:
        with patch(
            "omarchy_ai.phone.gemini.relay_offer", return_value="answer"
        ) as relay:
            server._relay_offer(Config(provider="gemini"), "offer", "c", None, app())
        self.assertEqual(relay.call_args.args[-1].name, "the workshop")
