"""The user's words after a hand-over reach the task doing the job, and the
worker reads them before it acts. 2026-11-05 22:27 (phone): "close all the
windows" was escalated to task 20261105-222722-929d06; at 22:27:29 the user
said "don't close the windows, just switch to workspace 3"; the task never
saw it, closed every window a minute later, and then wrote "I closed all
windows before I saw you asked not to"."""

import asyncio
import json
import time
from unittest.mock import patch

import no_live_desktop  # noqa: F401 -- no real desktop or device command
from omarchy_ai.execution.actions import ActionResult
from omarchy_ai.runtime import service
from omarchy_ai.runtime.executors.base import Assignment
from omarchy_ai.runtime.executors.system_agent import SystemAgent
from omarchy_ai.runtime.runtime import WorkContextImpl
from omarchy_ai.runtime.task import Task
from omarchy_ai.voice import escalation
from omarchy_ai.voice.escalation import Escalator

from test_task_runtime import FakeCtx, FakeModel, RuntimeHarness, ScriptedJev

ASKED = "close all the windows"
RETRACTED = "don't close the windows, just switch to workspace 3"
CLOSE = "hyprctl dispatch 'hl.dsp.window.close({ window = \"address:0x5609\" })'"


class EscalatedTaskUpdateTests(RuntimeHarness):
    def setUp(self):
        super().setUp()
        self.rt = self.runtime([], ScriptedJev())
        self.task = Task(
            id="t-close",
            goal=escalation.proactive_goal([ASKED]),
            workspace=str(self.ws),
            status="running",
            source="voice",
        )
        self.store.save(self.task)
        patch.object(service, "get_runtime", return_value=self.rt).start()
        patch("omarchy_ai.voice.escalation.jev_wants_self", return_value=False).start()
        patch("omarchy_ai.voice.escalation.report_failure", return_value=False).start()
        self.addCleanup(patch.stopall)

    def session(self):
        from omarchy_ai.config import Config
        from omarchy_ai.voice.gemini_live import GeminiLiveSession

        with patch("omarchy_ai.voice.gemini_live.EchoCancellation"):
            s = GeminiLiveSession(Config())
        s._transcript = [
            {"role": "user", "text": ASKED},
            {"role": "assistant", "text": "I can't close all of them."},
        ]
        s._escalator = Escalator(
            lambda reply, latest: (False, False)
        )  # no network in tests
        return s

    def escalate(self, s):
        started = ActionResult(
            True, json.dumps({"task_id": "t-close", "status": "started"})
        )
        with (
            patch("omarchy_ai.voice.gemini_live.run_action", return_value=started),
            patch(
                "omarchy_ai.voice.gemini_live.LiveSession._current_window",
                return_value={},
            ),
        ):
            asyncio.run(
                s._escalate(
                    escalation.brief(
                        [ASKED], [], "I can't close all of them.", "she gave up"
                    ),
                    proactive=True,
                )
            )

    @staticmethod
    def user_says(s, text):
        """The user's next turn, then her reply's turn completes."""

        async def scenario():
            s._transcript += [
                {"role": "user", "text": text},
                {"role": "assistant", "text": "OK."},
            ]
            s._last_user_speech = time.monotonic() - 5
            s._tell_escalated_tasks()
            while s._bg_tasks:
                await asyncio.gather(*list(s._bg_tasks))

        asyncio.run(scenario())

    def test_a_later_turn_reaches_the_escalated_task(self):
        s = self.session()
        self.escalate(s)
        self.assertEqual(
            self.store.load("t-close").answers,
            [],
            "the escalated request is in the brief already",
        )
        self.user_says(s, RETRACTED)
        [update] = self.store.load("t-close").answers
        self.assertTrue(update.startswith("User update:"))
        self.assertIn(RETRACTED, update)
        self.user_says(s, RETRACTED.upper())
        self.assertEqual(
            len(self.store.load("t-close").answers), 2, "each turn is sent once"
        )

    def test_asked_to_retry_herself_she_takes_the_job_back(self):
        # 2026-11: her notice said "do not retry it yourself", and asked to retry, she refused.
        s = self.session()
        self.escalate(s)
        self.assertNotIn(
            "Do not retry it yourself", s._announcements.get_nowait()["notice"]
        )
        with patch(
            "omarchy_ai.voice.escalation.jev_wants_self", return_value=True
        ) as wants:
            self.user_says(s, "try it again yourself now")
        wants.assert_called_once_with(["try it again yourself now"])
        self.assertEqual(self.store.load("t-close").status, "cancelled")
        self.assertEqual(
            self.store.load("t-close").answers, [], "not sent to the task it took back"
        )
        notice = s._announcements.get_nowait()["notice"]
        self.assertIn("t-close was stopped", notice)
        self.assertIn("Do the job now with your own tools", notice)
        self.assertEqual(s._escalated_tasks, [])

    def test_the_drivers_next_save_keeps_the_update(self):
        stale = self.store.load("t-close")  # the copy the running worker holds
        self.rt.steer("t-close", RETRACTED)
        self.store.save(stale)
        self.assertIn(RETRACTED, self.store.load("t-close").answers[-1])

    def test_the_worker_does_not_close_the_windows_after_the_user_took_it_back(self):
        s = self.session()
        self.escalate(s)

        class Model(FakeModel):
            def complete(model, system, brief, **kw):
                step = super().complete(system, brief, **kw)
                if (
                    len(model.briefs) == 1
                ):  # the user speaks while it chooses its first action
                    self.user_says(s, RETRACTED)
                return step

        model = Model(
            [
                {"action": "run", "commands": [CLOSE]},
                {"action": "run", "commands": ["hyprctl dispatch workspace 3"]},
                {
                    "action": "finish",
                    "status": "done",
                    "summary": "switched to workspace 3, closed nothing",
                },
            ]
        )
        ctx = FakeCtx()
        ctx.user_updates = WorkContextImpl(
            self.rt, self.store.load("t-close"), 1
        ).user_updates
        assignment = Assignment(
            task_id="t-close",
            role="work",
            goal=self.task.goal,
            instructions=f"Accomplish this: {ASKED}",
            workspace=str(self.ws),
        )
        report = SystemAgent(model=model).run(assignment, ctx)
        self.assertNotIn(CLOSE, ctx.commands)
        self.assertEqual(ctx.commands, ["hyprctl dispatch workspace 3"])
        self.assertEqual(report.status, "done")
        said = model.briefs[1]["user_said_while_you_worked"]
        self.assertIn(RETRACTED, said["said"][0])
        self.assertIn("never do anything it takes back", said["note"])
        self.assertIn("NOT run", " ".join(model.briefs[1]["runtime_warnings"]))

    def test_a_batch_stops_before_the_command_after_new_words(self):
        heard = []
        ctx = FakeCtx()
        ctx.user_updates = lambda: list(heard)
        real_run = ctx.run_command

        def run(command, cwd=None, timeout=120):
            heard.append(
                f"User update: {RETRACTED}"
            )  # said while the first command ran
            return real_run(command, cwd, timeout)

        ctx.run_command = run
        model = FakeModel(
            [
                {"action": "run", "commands": ["hyprctl clients -j", CLOSE]},
                {"action": "finish", "status": "done", "summary": "closed nothing"},
            ]
        )
        assignment = Assignment(
            task_id="t-close",
            role="work",
            goal="g",
            instructions=ASKED,
            workspace=str(self.ws),
        )
        SystemAgent(model=model).run(assignment, ctx)
        self.assertEqual(ctx.commands, ["hyprctl clients -j"])
        [entry] = model.briefs[1]["recent_actions"]
        self.assertEqual(entry["result"][-1]["decision"], "not_run")


if __name__ == "__main__":
    import unittest

    unittest.main()
