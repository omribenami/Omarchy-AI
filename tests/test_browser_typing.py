"""Retrying a form must replace the previous value and report validation errors."""

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from omarchy_ai.execution import browser_control as bc
from omarchy_ai.execution import browser_jev
from omarchy_ai.execution.actions import ActionResult, desktop
from omarchy_ai.runtime import task as tasks
from omarchy_ai.voice import switchboard
from omarchy_ai.voice.gemini_live import GeminiLiveSession

TAB = {"id": "T", "title": "Sign in", "url": "https://example.com/in", "ws": "ws://t"}
REFUSED = {"said": "Enter a valid email", "holds": "a@example.coma@example.com"}
ELEMENTS = [
    {"id": "e0", "text": "Email or phone", "disabled": False, "field": True},
    {"id": "e1", "text": "Forgot email?", "disabled": False, "field": False},
]


class PageTests(unittest.TestCase):
    def setUp(self):
        self.order, self.focused, self.refused = [], "", None

        def fake_eval(_tab, expression):
            if expression.startswith(bc._COLLECT):
                return ELEMENTS
            if expression.startswith(bc._CENTER):
                return {"x": 1, "y": 1}
            if expression.startswith(bc._SELECT_VALUE):
                self.order.append("select" + expression[len(bc._SELECT_VALUE) :])
            if expression == bc._REFUSED:
                return self.refused
            if expression == bc._FOCUSED_TEXT:
                return self.focused
            if expression.startswith("({title"):
                return {"title": "Sign in", "url": TAB["url"], "ready": "complete"}
            return None

        for name, value in (
            ("tabs", lambda: [dict(TAB)]),
            ("_eval", fake_eval),
            ("_current", lambda pages: pages[0]),
            ("_front", lambda tab: None),
            ("_run", lambda result: result),
            ("_session", lambda ws, calls: self.order.extend(c[0] for c in calls)),
        ):
            patch.object(bc, name, value).start()
        patch.object(browser_jev, "_ensure_dedicated_browser").start()
        patch.object(bc.time, "sleep").start()
        self.addCleanup(patch.stopall)

    def test_typing_takes_the_place_of_what_the_field_holds(self):
        bc.browser_control({"action": "type", "text": "a@example.com"})
        self.assertEqual(self.order, ["select(false)", "Input.insertText"])

    def test_text_that_starts_with_a_space_is_added(self):
        bc.browser_control({"action": "type", "text": " more"})
        self.assertEqual(self.order, ["Input.insertText"])

    def test_a_refused_value_is_reported_in_the_pages_words(self):
        self.focused, self.refused = REFUSED["holds"], REFUSED
        for result in (
            bc.after_enter(TAB, REFUSED["holds"], ""),
            bc.browser_control({"action": "key", "key": "Enter"}),
            bc.browser_control(
                {"action": "type", "text": REFUSED["holds"], "submit": True}
            ),
        ):
            self.assertFalse(result.ok)
            self.assertIn("Enter a valid email", result.message)
            self.assertIn("waiting does not help", result.message)

    def test_a_click_is_offered_the_text_fields_by_name(self):
        asked = []

        class Jev:
            def ask(self, _state, questions, **_kw):
                asked.append(questions["target"]["criteria"])
                return {"target": {"choice": "e0", "p": 0.9}}

        result = bc.browser_control(
            {"action": "click", "target": "the address box"}, jev=Jev()
        )
        self.assertEqual(asked[0]["e0"], "Email or phone (text field)")
        self.assertEqual(asked[0]["e1"], "Forgot email?")
        self.assertIn("clicked into the text field 'Email or phone'", result.message)

    def test_a_click_that_carries_text_types_it(self):
        result = bc.browser_control(
            {"action": "click", "target": "email or", "text": "a@example.com"}
        )
        self.assertIn("typed into", result.message)
        self.assertIn("Input.insertText", self.order)


class KeyboardTests(unittest.TestCase):
    def setUp(self):
        patch.object(desktop, "_keyboard_blocked", return_value=None).start()
        patch.object(desktop.shutil, "which", return_value="/usr/bin/wtype").start()
        self.run_ = patch.object(
            desktop, "_run", return_value=ActionResult(True, "sent")
        ).start()
        self.hers = patch.object(desktop, "_in_her_browser", return_value=True).start()
        self.select = patch.object(bc, "replace_value").start()
        patch.object(bc, "tabs", return_value=[TAB]).start()
        patch.object(bc, "_current", return_value=TAB).start()
        self.addCleanup(patch.stopall)

    def test_in_her_browser_it_replaces_and_elsewhere_it_just_types(self):
        self.assertTrue(desktop.type_text({"text": "a@example.com"}).ok)
        self.select.assert_called_once_with(TAB, "a@example.com", keyboard=True)
        self.hers.return_value = False
        self.assertTrue(desktop.type_text({"text": "ls"}).ok)
        self.select.assert_called_once()

    def test_nothing_is_typed_into_a_page_a_browser_task_is_working_on(self):
        with patch.object(browser_jev, "task_running", return_value=True):
            typed = desktop.type_text({"text": "a@example.com"})
            entered = desktop.press_key({"key": "Return"})
        self.assertFalse(typed.ok or entered.ok)
        self.run_.assert_not_called()


class EnterAfterTypingTests(unittest.TestCase):
    def review(self, matches=0.62, typed_ago=1.0, key="Return"):
        verdict = switchboard.Verdict(
            "reject",
            evidence={
                "route": "execute",
                "matches": matches,
                "replace_with": "browser_task",
            },
        )
        session = SimpleNamespace(
            _switchboard_context=lambda: SimpleNamespace(description=""),
            _switchboard=SimpleNamespace(review=lambda *_: verdict),
            _typed_at=time.monotonic() - typed_ago,
        )
        call = SimpleNamespace(id="c")
        return asyncio.run(
            GeminiLiveSession._review(session, call, "press_key", {"key": key})
        ).action

    def test_only_the_enter_that_ends_her_typing_stays(self):
        self.assertEqual(self.review(), "execute")
        self.assertEqual(self.review(typed_ago=60), "reject")
        self.assertEqual(self.review(matches=0.3), "reject")
        self.assertEqual(self.review(key="Delete"), "reject")


class TaskListTests(unittest.TestCase):
    def test_a_finished_task_is_read_again_only_when_its_file_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            store = tasks.TaskStore(Path(folder))
            done = tasks.Task(
                id="a", goal="g", workspace="/tmp", status=tasks.CERTIFIED
            )
            live = tasks.Task(id="b", goal="g", workspace="/tmp", status=tasks.RUNNING)
            store.save(done)
            store.save(live)
            store.list()
            with patch.object(store, "load", wraps=store.load) as load:
                listed = {t.id: t for t in store.list()}
                self.assertEqual([c.args[0] for c in load.call_args_list], ["b"])
            listed["a"].answers.append("only here")
            self.assertEqual({t.id: t.answers for t in store.list()}["a"], [])
            done.result = "changed"
            store.save(done)
            self.assertEqual({t.id: t.result for t in store.list()}["a"], "changed")


if __name__ == "__main__":
    unittest.main()
