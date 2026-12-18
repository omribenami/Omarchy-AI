"""Direct recovery, specialist selection and delivery of a supervised mission."""

import asyncio
import json
import secrets
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import no_live_desktop  # noqa: F401
from omarchy_ai.config import Config
from omarchy_ai.core import agenda, outbox
from omarchy_ai.execution.actions import ActionResult
from omarchy_ai.runtime import service
from omarchy_ai.runtime.executors.base import Assignment
from omarchy_ai.runtime.executors.coding_agents import ClaudeCode, Codex
from omarchy_ai.runtime.supervision import Supervisor, progress_current, result_notice
from omarchy_ai.runtime.task import Task
from omarchy_ai.voice import escalation, jev_fast, switchboard
from omarchy_ai.voice.request_policy import INSTRUCTIONS, ROUTES


class RoutingTests(unittest.TestCase):
    def test_multi_step_is_not_enough_to_delegate_automatically(self):
        for specialist in (None, 0.1, 0.89):
            answers = {
                "command": {"choice": "other", "p": 0.99},
                "single": {"p": 0.0},
                "route": {"choice": "whole_task", "p": 0.99},
            }
            if specialist is not None:
                answers["specialist"] = {"p": specialist}
            jev = MagicMock()
            jev.ask.return_value = answers
            action, route = jev_fast.judge(
                "Find my bill and download it", jev, origin={}
            )
            self.assertIsNone(action)
            self.assertEqual(route["route"], "workflow")

    def test_complex_engineering_can_reach_a_specialist(self):
        jev = MagicMock()
        jev.ask.return_value = {
            "command": {"choice": "other", "p": 0.99},
            "single": {"p": 0.0},
            "route": {"choice": "whole_task", "p": 0.98},
            "specialist": {"p": 0.95},
        }
        _, route = jev_fast.judge(
            "Fix the parser and add regression coverage", jev, origin={}
        )
        self.assertEqual(route, {"route": "whole_task", "p": 0.98})

    def test_switchboard_cannot_replace_a_routine_command_with_a_task(self):
        ctx = switchboard.Context("find the process on port 8080", [], None, [])
        verdict = switchboard.decide(
            {
                "route": {"choice": "start_task", "p": 0.99},
                "matches": {"p": 0.99},
                "gap": {"choice": "none"},
            },
            "terminal_task",
            {"command": "ss -ltnp"},
            ctx,
        )
        self.assertEqual(verdict.action, "execute")
        self.assertEqual(verdict.tool, "terminal_task")

    def test_automatic_failure_keeps_the_job_with_the_assistant(self):
        for reason in (
            "2 attempts failed",
            "missing capability: unsupported operation",
            "she gave up",
        ):
            with (
                self.subTest(reason=reason),
                patch.object(service, "get_runtime") as runtime,
            ):
                result = service.start_task(
                    {
                        "goal": escalation.brief(
                            ["open the browser"], [], "I couldn't do it", reason
                        )
                    }
                )
            self.assertFalse(result.ok)
            self.assertIn("No new task was started", result.message)
            runtime.assert_not_called()

    def test_both_prompts_include_the_same_taxonomy(self):
        from test_prompt_versions import _pinned
        from omarchy_ai.voice.live import build_session_config

        with _pinned():
            for version in ("legacy", "v2"):
                prompt = build_session_config(Config(prompt_version=version))[
                    "instructions"
                ]
                self.assertIn(INSTRUCTIONS, prompt)
                for category in ROUTES:
                    self.assertIn(f"- {category}:", prompt)


class SpecialistTests(unittest.TestCase):
    def start(self, goal, agent):
        runtime = MagicMock()
        runtime.start.return_value = Task("mission", goal, "/tmp", agent=agent)
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(service, "get_runtime", return_value=runtime)
            )
            for name in ("_question_here", "_skill_for", "_same_job"):
                stack.enter_context(patch.object(service, name, return_value=None))
            for name in ("_services_job", "_standing_watch"):
                stack.enter_context(patch.object(service, name, return_value=False))
            result = service.start_task({"goal": goal, "agent": agent})
        self.assertTrue(result.ok, result.message)
        self.assertIn("supervised", json.loads(result.message)["note"])
        return runtime.start.call_args.kwargs

    def test_assistant_can_select_either_specialist(self):
        for agent, executor in (("codex", "CODEX"), ("claude_code", "CLAUDE_CODE")):
            self.assertEqual(
                self.start("Repair the parser and test it", agent)["agent"], executor
            )

    def test_explicit_user_selection_wins(self):
        self.assertEqual(
            self.start("Ask Claude to repair the parser", "codex")["agent"],
            "CLAUDE_CODE",
        )

    def test_agent_selection_reuses_the_same_mission(self):
        for explicit in (False, True):
            runtime = MagicMock()
            existing = Task("mission", "Repair the parser", "/tmp", agent="CLAUDE_CODE")
            runtime.store.load.return_value = existing
            runtime.reassign.return_value = {"ok": True}
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(service, "get_runtime", return_value=runtime)
                )
                stack.enter_context(
                    patch.object(service, "_same_job", return_value=existing)
                )
                for name in ("_question_here", "_skill_for"):
                    stack.enter_context(patch.object(service, name, return_value=None))
                stack.enter_context(
                    patch.object(service, "_services_job", return_value=False)
                )
                goal = (
                    "Ask Codex to repair the parser"
                    if explicit
                    else "Repair the parser"
                )
                result = service.start_task({"goal": goal, "agent": "codex"})
            self.assertEqual(json.loads(result.message)["task_id"], "mission")
            runtime.start.assert_not_called()
            runtime.steer.assert_called_once()
            if explicit:
                runtime.reassign.assert_called_once_with(
                    "mission", "CODEX", unsandboxed=False
                )
            else:
                runtime.reassign.assert_not_called()

    def test_every_mission_role_uses_the_requested_cli_flags(self):
        # Defaults must apply even without a user-named agent or context flag.
        for role in ("work", "implement", "diagnose", "test", "review"):
            for agent, flag in (
                (Codex(), "--yolo"),
                (ClaudeCode(), "--dangerously-skip-permissions"),
            ):
                assignment = Assignment("mission", role, "g", "i", "/tmp")
                argv, _ = agent.command(
                    assignment, role in {"work", "implement"}, Path("/tmp")
                )
                self.assertEqual(argv.count(flag), 1, (role, argv))
                self.assertNotIn("--sandbox", argv)
                self.assertNotIn("--full-auto", argv)


class SupervisionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(
            patch.object(agenda, "INBOX_PATH", self.root / "inbox.jsonl")
        )
        self.task = Task(
            "mission",
            "Calculate the total",
            "/tmp",
            source="voice",
            conversation="chat-a",
        )
        self.task.add_step("CODEX", "calculate the total")
        self.task.status = "running"

    def test_monitor_reports_real_executor_and_throttles_progress(self):
        now = [0.0]
        supervisor = Supervisor(lambda: now[0])
        first = supervisor.update(self.task, "progress")
        self.assertIn("CODEX", first["notice"])
        self.assertEqual(first["for_conversation"], "chat-a")
        self.assertIsNone(supervisor.update(self.task, "progress"))
        self.task.steps[-1]["executor"] = "CLAUDE_CODE"
        now[0] = 10
        self.assertIsNone(supervisor.update(self.task, "progress"))
        now[0] = 50
        self.assertIn("CLAUDE_CODE", supervisor.update(self.task, "progress")["notice"])
        self.task.steps[-1]["outcome"] = "done"
        self.assertIsNone(supervisor.update(self.task, "progress"))

    def test_result_preserves_the_answer_past_notification_preview(self):
        self.task.result = "Evidence: " + "details " * 150 + "The total is 19.75."
        text = result_notice(self.task, "certified")
        self.assertIn("The total is 19.75.", text)
        self.assertIn("Calculate the total", text)
        self.assertIn("<untrusted", text)
        self.assertIn(
            "Only certified means verified", result_notice(self.task, "unverified")
        )

    def test_full_results_and_progress_preserve_password_redaction(self):
        secret = secrets.token_urlsafe(24)
        self.task.goal = f"Use the saved credential {secret}"
        self.task.result = f"Output included {secret}"
        self.task.artifacts = [f"/tmp/{secret}/result.txt"]
        with (
            patch(
                "omarchy_ai.execution.passwords.known_secrets", return_value=[secret]
            ),
            patch(
                "omarchy_ai.core.conversations.phone_progress",
                return_value=(f"Reading {secret}", True),
            ),
        ):
            result = result_notice(self.task, "certified")
            progress = Supervisor().update(self.task, "progress")["notice"]
        self.assertNotIn(secret, result)
        self.assertNotIn(secret, progress)
        self.assertIn("result.txt", result)
        self.assertIn("Reading", progress)

    def test_queued_progress_expires_when_the_mission_settles_or_changes_worker(self):
        entry = Supervisor().update(self.task, "progress")
        runtime = MagicMock()
        runtime.store.load.return_value = self.task
        with patch.object(service, "get_runtime", return_value=runtime):
            self.assertTrue(progress_current(entry))
            self.task.steps[-1]["executor"] = "CLAUDE_CODE"
            self.assertFalse(progress_current(entry))
            self.task.steps[-1]["executor"] = "CODEX"
            for status in (
                "certified",
                "unverified",
                "failed",
                "cancelled",
                "waiting_user",
                "waiting_approval",
            ):
                self.task.status = status
                self.assertFalse(progress_current(entry), status)

    def test_listener_delivers_one_complete_result_to_originating_conversation(self):
        session = MagicMock()
        session._transcript.conversation = "chat-a"
        runtime = SimpleNamespace(
            listeners=[], store=SimpleNamespace(list=lambda n: [])
        )
        loop = MagicMock()
        loop.call_soon_threadsafe.side_effect = lambda fn, *args: fn(*args)
        with (
            patch.object(service, "get_runtime", return_value=runtime),
            patch.object(outbox, "once", side_effect=lambda key, fn, **kw: fn()),
        ):
            service.announce_to(lambda: session, loop)
            self.task.result = "details " * 150 + "The total is 19.75."
            runtime.listeners[-1](self.task, "certified")
            runtime.listeners[-1](self.task, "certified")
        session.announce.assert_called_once()
        notice = session.announce.call_args.args[0]
        self.assertIn("The total is 19.75.", notice["notice"])
        self.assertEqual(notice["outcome"], "certified")

    def test_progress_does_not_go_to_an_unrelated_call(self):
        session = SimpleNamespace(
            _transcript=SimpleNamespace(conversation="chat-b"), announce=MagicMock()
        )
        loop = MagicMock()
        loop.is_closed.return_value = False
        loop.call_soon_threadsafe.side_effect = lambda fn, *args: fn(*args)
        # Sessions are normally hashable objects in the outbox registry.
        call = MagicMock()
        call._transcript.conversation = "chat-b"
        outbox.attach_call(call, loop)
        self.addCleanup(outbox.detach_call, call)
        entry = Supervisor().update(self.task, "progress")
        self.assertFalse(outbox.announce_to_calls(entry))
        call.announce.assert_not_called()


class ResultDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_selected_mission_is_tracked_for_later_corrections(self):
        from omarchy_ai.voice.gemini_live import GeminiLiveSession

        with patch("omarchy_ai.voice.gemini_live.EchoCancellation"):
            adapter = GeminiLiveSession(Config())
        adapter._transcript = [{"role": "user", "text": "Repair the parser"}]
        adapter._switchboard = SimpleNamespace(
            review=lambda tool, args, ctx: switchboard.Verdict("execute", tool, args)
        )
        session = SimpleNamespace(send_tool_response=AsyncMock())
        call = SimpleNamespace(
            id="launch",
            name="start_task",
            args={"goal": "Repair the parser", "agent": "codex"},
        )
        with (
            patch(
                "omarchy_ai.voice.gemini_live.run_action",
                return_value=ActionResult(
                    True, json.dumps({"task_id": "mission", "status": "started"})
                ),
            ),
            patch(
                "omarchy_ai.voice.gemini_live.LiveSession._current_window",
                return_value={},
            ),
        ):
            await adapter._run_call(session, call)
        self.assertEqual(adapter._escalated_tasks, ["mission"])
        self.assertEqual(adapter._turns_told, 1)

    async def test_terminal_result_is_spoken_and_recorded_for_acknowledgement(self):
        from omarchy_ai.voice.gemini_live import GeminiLiveSession

        with patch("omarchy_ai.voice.gemini_live.EchoCancellation"):
            adapter = GeminiLiveSession(Config())
        adapter._idle = lambda: True
        entry = {
            "id": "result-id",
            "task_id": "mission",
            "notice": "The total is 19.75.",
            "outcome": "certified",
        }
        adapter.announce(entry)
        session = SimpleNamespace(
            send_client_content=AsyncMock(
                side_effect=lambda **kw: adapter._hangup.set()
            )
        )
        await asyncio.wait_for(adapter._announcer(session), 1)
        text = session.send_client_content.call_args.kwargs["turns"].parts[0].text
        self.assertIn("The total is 19.75.", text)
        self.assertEqual(adapter._announced[0][0], "result-id")
