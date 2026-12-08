"""A failed provider is not a question for the user or proof an action failed."""

from unittest.mock import patch

import no_live_desktop
from omarchy_ai.runtime.executors.base import DONE, Report
from omarchy_ai.runtime.task import Task

from test_pinned_agent import Agent
from test_task_runtime import RuntimeHarness, ScriptedJev

setUpModule, tearDownModule = no_live_desktop.without_session_probe()


class ProviderRecoveryTests(RuntimeHarness):
    def failed_task(self, agent="CODEX"):
        task = Task(
            "provider-recovery", "Sign in to the requested account", str(self.ws)
        )
        task.agent = agent
        task.status = "running"
        task.answers.append("Use the existing browser session; do not change the plan.")
        step = task.add_step(agent, "Sign in")
        task.finish_step(step, "failed", "CODEX hit its usage limit after navigation")
        step["report_status"] = "failed"
        self.store.save(task)
        return task

    def test_mid_mission_quota_runs_replacement_before_asking_anything(self):
        done = lambda a, ctx: Report(DONE, claim="Account page inspected")
        runtime = self.runtime(
            [Agent("CODEX", done, ok=False), Agent("CLAUDE_CODE", done)],
            ScriptedJev(directives=["ASK_USER"]),
        )
        task = self.failed_task()
        with patch.object(runtime.control, "direct") as choose:
            self.assertTrue(runtime._direct(task))
        choose.assert_not_called()
        self.assertEqual(task.agent, "CLAUDE_CODE")
        self.assertEqual(task.next_dispatch["executor"], "CLAUDE_CODE")
        self.assertIsNone(task.question)
        self.assertEqual(task.status, "running")
        self.assertIn("inspect the current state", task.next_dispatch["instructions"])
        context = runtime._context_for(task, task.next_dispatch)
        self.assertIn("do not change the plan", context["user_answers"][-1])
        self.assertTrue(runtime._dispatch(task, task.next_dispatch))
        self.assertEqual(task.steps[-1]["executor"], "CLAUDE_CODE")
        self.assertEqual(task.steps[-1]["outcome"], "done")
        self.assertEqual(len(runtime.executors["CLAUDE_CODE"].calls), 1)

    def test_no_replacement_parks_for_retry_instead_of_asking_about_quota(self):
        runtime = self.runtime(
            [Agent("SYSTEM_AGENT", lambda a, ctx: Report(DONE))],
            ScriptedJev(directives=["ASK_USER"]),
        )
        task = self.failed_task("SYSTEM_AGENT")
        task.agent = ""
        with patch.object(runtime.control, "direct") as choose:
            self.assertFalse(runtime._direct(task))
        choose.assert_not_called()
        self.assertEqual(task.status, "interrupted")
        self.assertIsNone(task.question)
        self.assertIn("retry_at", task.budget)

    def test_consecutive_provider_failures_do_not_ping_pong_between_workers(self):
        runtime = self.runtime(
            [
                Agent(name, lambda a, ctx: Report(DONE))
                for name in ("CODEX", "CLAUDE_CODE")
            ],
            ScriptedJev(directives=["ASK_USER"]),
        )
        task = self.failed_task()
        task.agent = ""
        step = task.add_step("CLAUDE_CODE", "Inspect existing result")
        task.finish_step(step, "failed", "worker backend unavailable")
        with patch.object(runtime.control, "direct") as choose:
            self.assertFalse(runtime._direct(task))
        choose.assert_not_called()
        self.assertEqual(task.status, "interrupted")
        self.assertIsNone(task.question)
