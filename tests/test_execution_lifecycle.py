"""Behavior across worker/provider boundaries, using only isolated scratch state."""

import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_task_runtime import (
    RuntimeHarness,
    ScriptExecutor,
    ScriptedJev,
    FakeCtx,
    FakeModel,
    setUpModule,
    tearDownModule,
)
from omarchy_ai.runtime import llm
from omarchy_ai.runtime.control import brief
from omarchy_ai.runtime.executors.base import Assignment, DONE, Report
from omarchy_ai.runtime.executors.coding_agents import ClaudeCode
from omarchy_ai.runtime.executors.reporting import parse_report
from omarchy_ai.runtime.executors.system_agent import SystemAgent
from omarchy_ai.runtime.runtime import WorkContextImpl
from omarchy_ai.runtime.task import Task
from omarchy_ai.runtime.verification import current_tests


class LifecycleTests(RuntimeHarness):
    def test_completed_work_runs_proposed_checks_and_certifies_without_repeating(self):
        for goal in (
            "Create the requested file",
            "Diagnose the service",
            "Change a device setting",
        ):
            with self.subTest(goal=goal):

                def work(a, ctx):
                    (self.ws / "result.txt").write_text("correct\n")
                    return Report(
                        DONE,
                        claim="Finished",
                        test_commands=["grep -qx correct result.txt"],
                    )

                agent = ScriptExecutor("CODEX", work, kind="external")
                runtime = self.runtime(
                    [agent], ScriptedJev(route="CODEX", directives=["CONTINUE"] * 20)
                )
                task = self.store.load(
                    runtime.start(goal, str(self.ws), max_steps=1, background=False).id
                )
                self.assertEqual(task.status, "certified", task.result)
                self.assertEqual(len(agent.calls), 1)
                self.assertEqual([t["exit_code"] for t in task.tests], [0])

    def test_false_completion_gets_failing_check_back_then_repairs(self):
        def work(a, ctx):
            if len(agent.calls) == 1:
                (self.ws / "result.txt").write_text("wrong\n")
            else:
                checks = a.context["verification"]["current_checks"]
                self.assertEqual(checks[0]["exit_code"], 1)
                (self.ws / "result.txt").write_text("correct\n")
            return Report(
                DONE, claim="Finished", test_commands=["grep -qx correct result.txt"]
            )

        agent = ScriptExecutor("CODEX", work, kind="external")
        runtime = self.runtime(
            [agent],
            ScriptedJev(route="CODEX", directives=["CONTINUE"], executor="CODEX"),
        )
        task = self.store.load(
            runtime.start("Make the correct result", str(self.ws), background=False).id
        )
        self.assertEqual(task.status, "certified", task.result)
        self.assertEqual(len(agent.calls), 2)
        self.assertEqual([t["exit_code"] for t in task.tests], [1, 0])
        self.assertEqual([t["exit_code"] for t in current_tests(task)], [0])
        self.assertEqual(
            json.loads(brief(task))["tests_after_last_change"][0]["exit_code"], 0
        )

    def test_claim_without_evidence_gets_verifier_not_another_work_assignment(self):
        def worker(a, ctx):
            if a.role == "test":
                return Report(DONE, test_commands=["test -f result.txt"])
            (self.ws / "result.txt").write_text("ready")
            return Report(DONE, claim="Created result")

        agent = ScriptExecutor("CODEX", worker, kind="external")
        runtime = self.runtime(
            [agent], ScriptedJev(route="CODEX", directives=["CONTINUE"] * 20)
        )
        task = self.store.load(
            runtime.start("Create result", str(self.ws), background=False).id
        )
        self.assertEqual(task.status, "certified", task.result)
        self.assertEqual([a.role for a in agent.calls], ["work", "test"])

    def test_a_check_that_needs_approval_is_skipped_not_parked(self):
        # 2026-11 (tasks a38af8, 00c424, 4d784a): the answer was in hand and
        # the task waited on a check's approval until it was cancelled.
        agent = ScriptExecutor(
            "CODEX",
            lambda a, c: Report(
                DONE, claim="finished", test_commands=["first", "second"]
            ),
        )
        runtime = self.runtime([agent], ScriptedJev(route="CODEX"))
        ran = []

        def command(ctx, cmd, *a, **kw):
            ran.append(cmd)
            if cmd == "second":
                return {
                    "decision": "ask",
                    "request": {
                        "kind": "command",
                        "subject": cmd,
                        "fingerprint": "verify:second",
                        "risk": "ELEVATED",
                    },
                }
            ctx.task.add_evidence("test", f"{cmd} passed", ok=True)
            return {"decision": "allow", "exit_code": 0, "output": "assertion passed"}

        with patch.object(WorkContextImpl, "run_command", command):
            task_id = runtime.start(
                "Finish and check", str(self.ws), background=False
            ).id
        task = self.store.load(task_id)
        self.assertIsNone(task.pending_approval)
        self.assertEqual(task.status, "certified", task.result)
        self.assertEqual(ran, ["first", "second"])
        self.assertEqual(task.test_plan["skipped"], ["second"])
        self.assertTrue(
            any(
                e["kind"] == "unverifiable" and "second" in e["text"]
                for e in task.evidence
            )
        )
        self.assertEqual(len(agent.calls), 1)
        self.assertEqual(task.steps[0]["outcome"], "done")

    def test_one_passing_check_does_not_hide_an_unrun_or_failed_check(self):
        runtime = self.runtime([], ScriptedJev())
        task = Task("t", "goal", str(self.ws))
        task.finish_step(task.add_step("CODEX", "work"), "done")
        task.add_evidence("command", "some success", ok=True)
        task.test_plan = {"commands": ["first", "second"], "validated": 0.9}
        task.tests = [
            {
                "command": "first",
                "exit_code": 0,
                "at": time.time(),
                "after_change": True,
            }
        ]
        self.assertFalse(runtime._certification_gate(task)[0])
        task.tests.append(
            {
                "command": "second",
                "exit_code": 1,
                "at": time.time(),
                "after_change": True,
            }
        )
        self.assertFalse(runtime._certification_gate(task)[0])

    def test_subscription_brain_keeps_system_worker_available_without_api_spending(
        self,
    ):
        self.config = {}
        model = llm.WorkerModel()
        model._order = ["claude", "api"]
        system = SystemAgent(model)
        coder = ScriptExecutor("CODEX", lambda a, c: Report(DONE))
        runtime = self.runtime([system, coder], ScriptedJev())
        task = Task("t", "inspect service", str(self.ws))
        with patch.object(llm, "_cli_ready", return_value=True):
            self.assertIn("SYSTEM_AGENT", runtime._candidates(task=task))
            self.assertFalse(runtime._api_allowed(task))


class ReportTests(unittest.TestCase):
    def test_process_exit_success_without_report_is_not_done(self):
        for text in ("Done", "Waiting for tests", "Which account should I use?"):
            self.assertEqual(parse_report(text, {}).status, "blocked")

    def test_explicit_question_and_partial_progress_survive_handoff(self):
        report = parse_report(
            "OMARCHY_REPORT: "
            + json.dumps(
                {
                    "status": "needs_user",
                    "summary": "Prepared the draft",
                    "question": "Which account should own it?",
                    "findings": ["draft_id=42"],
                    "test_commands": [],
                }
            ),
            {},
        )
        self.assertEqual(report.status, "needs_user")
        self.assertEqual(report.question, "Which account should own it?")
        self.assertEqual(report.findings, ["draft_id=42"])

    def test_malformed_reports_never_claim_completion(self):
        for data in (
            {"status": "done"},
            {"status": "needs_user", "summary": "waiting"},
            {"status": "done", "summary": "ok", "test_commands": "true"},
        ):
            self.assertEqual(
                parse_report("OMARCHY_REPORT: " + json.dumps(data), {}).status,
                "blocked",
            )

    def test_api_restriction_applies_at_call_time_including_fallback(self):
        model = llm.WorkerModel()
        model._order = ["claude", "api"]
        token = llm.ALLOW_API.set(False)
        try:
            with (
                patch.object(llm, "_cli_ready", return_value=True),
                patch.object(
                    llm, "_cli_complete", side_effect=llm.WorkerModelError("offline")
                ),
                patch.object(model, "_api_complete") as api,
            ):
                with self.assertRaises(llm.WorkerModelError):
                    model.complete("system", "user")
                api.assert_not_called()
        finally:
            llm.ALLOW_API.reset(token)
            llm._cooldown.clear()

    def test_installed_tool_runs_through_context_and_approval_stops_loop(self):
        schema = {
            "name": "home_control",
            "description": "Control a device",
            "parameters": {
                "type": "object",
                "properties": {"entity": {"type": "string"}},
                "required": ["entity"],
            },
        }
        model = FakeModel(
            [
                {"action": "tools", "query": "home control"},
                {
                    "action": "assistant_tool",
                    "name": "home_control",
                    "args": {"entity": "lamp"},
                },
                {"action": "run", "commands": ["must-not-run"]},
            ]
        )
        ctx = FakeCtx()
        ctx.action = Mock(
            return_value={"decision": "ask", "request": {"subject": "specific change"}}
        )
        with patch("omarchy_ai.execution.user_tools.schemas", return_value=[schema]):
            report = SystemAgent(model).run(
                Assignment("t", "work", "control device", "do it", "/tmp"), ctx
            )
        self.assertEqual(report.status, "needs_approval")
        ctx.action.assert_called_once_with("home_control", {"entity": "lamp"})
        self.assertEqual(ctx.commands, [])
        self.assertIn(schema, model.briefs[1]["recent_actions"][0]["result"]["tools"])

    def test_auth_failure_makes_backend_unavailable_for_next_assignment(self):
        from omarchy_ai.runtime.executors import coding_agents

        agent = ClaudeCode()
        ctx = SimpleNamespace(
            check_external=lambda *a: {"decision": "allow"},
            run_external=lambda *a: {
                "exit_code": 1,
                "output": "Failed to refresh OAuth token",
            },
        )
        with (
            patch.object(agent, "detect", return_value={"path": "claude"}),
            patch.dict(coding_agents._UNAVAILABLE, {}, clear=True),
        ):
            report = agent.run(Assignment("t", "work", "g", "i", "/tmp"), ctx)
            self.assertEqual(report.meta["failure_kind"], "backend_unavailable")
            self.assertFalse(agent.available()[0])

    def test_approved_tool_replays_exact_arguments_before_model_continues(self):
        schema = {
            "name": "home_control",
            "parameters": {
                "type": "object",
                "properties": {"entity": {"type": "string"}},
                "required": ["entity"],
            },
        }
        args = {"entity": "large exact argument " * 80}
        assignment = Assignment(
            "t",
            "work",
            "goal",
            "continue",
            "/tmp",
            context={
                "user_approved_kind": "action",
                "user_approved_action": {"name": "home_control", "args": args},
            },
        )
        model = FakeModel(
            [{"action": "finish", "status": "done", "summary": "finished"}]
        )
        ctx = FakeCtx()
        ctx.action = Mock(return_value={"decision": "allow", "ok": True})
        ctx.checkpoint = Mock()
        with patch("omarchy_ai.execution.user_tools.schemas", return_value=[schema]):
            report = SystemAgent(model).run(assignment, ctx)
        self.assertEqual(report.status, "done")
        ctx.action.assert_called_once_with("home_control", args)
        self.assertIsNone(ctx.checkpoint.call_args.args[1])
        self.assertEqual(model.briefs[0]["recent_actions"][0]["result"]["ok"], True)

    def test_long_assertion_reaches_validator_and_harness_intact(self):
        from omarchy_ai.runtime.control import ControlPlane

        command = (
            "python - <<'PY'\n"
            + "# explanatory comment\n" * 50
            + "assert result == expected\nPY"
        )
        report = SystemAgent._finish({"status": "done", "test_commands": [command]}, [])
        self.assertEqual(report.test_commands, [command])
        control = ControlPlane()
        task = Task("t", "goal", "/tmp")
        with patch.object(control, "_ask", return_value={"detects": {"p": 0.9}}) as ask:
            self.assertEqual(control.validate(task, report.test_commands), 0.9)
        submitted = json.loads(ask.call_args.args[1])["proposed_verification_commands"]
        self.assertEqual(submitted, [command])


class ApprovalContinuationTests(RuntimeHarness):
    def test_old_approval_is_consumed_before_work_and_not_replayed_after_a_later_denial(
        self,
    ):
        from omarchy_ai.runtime.executors.base import NEEDS_APPROVAL

        def work(a, ctx):
            call = len(agent.calls)
            if call == 2:
                self.assertEqual(a.context["user_approved"], "first operation")
                saved = self.store.load(a.task_id)
                self.assertNotIn("user_approved", saved.next_dispatch["context"])
            if call == 3:
                self.assertNotIn("user_approved", a.context)
                self.assertIn("second operation", a.context["user_declined"])
                ctx.run_command("true", a.workspace)
                return Report(DONE, claim="finished without the declined action")
            subject = "first operation" if call == 1 else "second operation"
            return Report(
                NEEDS_APPROVAL,
                approval={
                    "kind": "command",
                    "fingerprint": subject,
                    "subject": subject,
                    "risk": "ELEVATED",
                },
            )

        agent = ScriptExecutor("SYSTEM_AGENT", work)
        runtime = self.runtime([agent], ScriptedJev())
        task_id = runtime.start("finish the job", str(self.ws), background=False).id
        runtime.respond(task_id, approve=True, background=False)
        runtime.respond(task_id, approve=False, background=False)
        self.assertEqual(self.store.load(task_id).status, "certified")
        self.assertEqual(len(agent.calls), 3)
