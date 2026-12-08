"""Finished work reaches a verdict: external agents' evidence, the certify
brief, gap routing, provider outages and approvals during verification.

All state is scratch (RuntimeHarness): no real tasks, skills or devices."""

import json
import time
import unittest
from unittest.mock import patch

import no_live_desktop  # noqa: F401 -- no live desktop session in these tests
from test_task_runtime import (
    RuntimeHarness,
    ScriptExecutor,
    ScriptedJev,
    setUpModule,  # noqa: F401
    tearDownModule,  # noqa: F401
)
from omarchy_ai.runtime.control import (
    MAX_BRIEF_CHARS,
    brief,
    provider_failure,
)
from omarchy_ai.runtime.executors.base import DONE, NEEDS_APPROVAL, Report
from omarchy_ai.runtime.task import Task
from omarchy_ai.runtime.verification import task_kind

ANSWER = "The shortcuts are active: Super+comma dismisses the latest notification."


class RecordingJev(ScriptedJev):
    """ScriptedJev that keeps every certify question it was asked."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.certify_questions = []

    def __call__(self, state, questions, timeout=8):
        if "certified" in questions:
            self.certify_questions.append((json.loads(state), questions))
        return super().__call__(state, questions, timeout)


class ExternalAgentEvidenceTests(RuntimeHarness):
    def test_a_non_code_answer_by_an_external_agent_certifies(self):
        # 2026-11: CODEX's answers never certified: the harness saw none of
        # its commands. The read-only ones it lists are run again as evidence.
        (self.ws / "notes.txt").write_text("shortcut list\n")
        agent = ScriptExecutor(
            "CODEX",
            lambda a, ctx: Report(
                DONE,
                claim=ANSWER,
                meta={"commands": ["cat notes.txt", "wc -l notes.txt"]},
            ),
            kind="external",
        )
        jev = RecordingJev(route="CODEX", needs_code=0.1)
        runtime = self.runtime([agent], jev)
        task = self.store.load(
            runtime.start(
                "which shortcut dismisses notifications", str(self.ws), background=False
            ).id
        )
        self.assertEqual(task.status, "certified", task.result)
        self.assertEqual(len(agent.calls), 1)
        rerun = [
            c["command"]
            for c in task.commands
            if c.get("role") == "test" and c["step"] == 1
        ]
        self.assertEqual(rerun, ["cat notes.txt", "wc -l notes.txt"])
        self.assertTrue(
            any(
                e["source"] == "harness" and e["ok"] and e["step"] == 1
                for e in task.evidence
            )
        )
        state, questions = jev.certify_questions[-1]
        self.assertIn("ANSWER", questions["certified"]["instructions"])
        self.assertNotIn("review", questions["gap"]["criteria"])
        self.assertNotIn("tests", questions["gap"]["criteria"])
        self.assertIn("Super+comma", state["deliverable"]["claim_UNTRUSTED"])

    def test_an_external_agent_that_changed_something_delivered_an_action(self):
        # Its changing commands are never run again, but they make the task an
        # ACTION: the certify question and gaps are an action's, not an answer's.
        (self.ws / "notes.txt").write_text("shortcut list\n")
        agent = ScriptExecutor(
            "CODEX",
            lambda a, ctx: Report(
                DONE,
                claim="Dismissed the notification.",
                meta={
                    "commands": [
                        "cat notes.txt",
                        "echo changed > notes.txt",  # writes: not run again
                        "omarchy-shell notifications dismissOne",  # acts: not run again
                    ]
                },
            ),
            kind="external",
        )
        jev = RecordingJev(route="CODEX", needs_code=0.1)
        task = self.store.load(
            self.runtime([agent], jev)
            .start("dismiss the notification", str(self.ws), background=False)
            .id
        )
        rerun = [
            c["command"]
            for c in task.commands
            if c.get("role") == "test" and c["step"] == 1
        ]
        self.assertEqual(rerun, ["cat notes.txt"])
        self.assertEqual((self.ws / "notes.txt").read_text(), "shortcut list\n")
        self.assertEqual(task_kind(task), "action")
        _, questions = jev.certify_questions[-1]
        self.assertIn("ACTION", questions["certified"]["instructions"])

    def test_the_same_answer_is_not_repeated_to_the_budget_when_the_gate_blocks(self):
        # Task 20261029-212114-e1f8c4: no harness evidence, so Jev was never
        # asked; Codex gave one answer ten times until the step budget.
        agent = ScriptExecutor(
            "CODEX",
            lambda a, ctx: Report(
                DONE,
                claim=ANSWER,
                meta={"commands": ["omarchy-shell notifications dismissOne"]},
            ),
            kind="external",
        )
        runtime = self.runtime(
            [agent], ScriptedJev(route="CODEX", directives=["CONTINUE"] * 20)
        )
        task = self.store.load(runtime.start("x", str(self.ws), background=False).id)
        self.assertEqual(task.status, "unverified")
        work = [c for c in agent.calls if c.role != "test"]
        self.assertEqual(len(work), 2)  # the answer once more, then delivered
        self.assertTrue(task.result.startswith(ANSWER), task.result)
        self.assertIn("repeating the work added no new evidence", task.result)


class BriefTests(unittest.TestCase):
    def test_the_brief_keeps_the_deliverable(self):
        task = Task(id="t", goal="what is on the server", workspace="/tmp")
        step = task.add_step("CODEX", "answer it")
        long_answer = "The server runs four services. " * 40 + "THE END OF THE ANSWER."
        task.finish_step(step, "done", long_answer)
        task.add_evidence(
            "command", "`ss -ltnp` -> exit 0: the listing", ok=True, step=1
        )
        for _ in range(12):  # one check run again and again
            task.add_evidence(
                "test", "`systemctl is-active x` -> exit 0 (passed; no output)", ok=True
            )
        for i in range(40):
            task.add_evidence(
                "command", f"`check {i}` -> exit 0: " + "y" * 600, ok=True
            )
        probe = task.add_evidence("probe", "`try a thing` -> exit 1: no", ok=False)
        state = json.loads(brief(task, evidence_items=20))
        claim = state["deliverable"]["claim_UNTRUSTED"]
        self.assertIn("THE END OF THE ANSWER.", claim[-200:] + claim)
        self.assertGreaterEqual(len(claim), 1000)
        self.assertIn(
            "ss -ltnp", json.dumps(state["deliverable"]["evidence_observed_by_harness"])
        )
        ids = [e["id"] for e in state["evidence_observed_by_harness"]]
        self.assertNotIn(probe["id"], ids)
        repeated = [
            e for e in state["evidence_observed_by_harness"] if "is-active" in e["text"]
        ]
        self.assertLessEqual(len(repeated), 1)
        self.assertLessEqual(len(json.dumps(state)), MAX_BRIEF_CHARS)

    def test_the_brief_is_bounded_with_long_claims(self):
        task = Task(id="t2", goal="g" * 5000, workspace="/tmp")
        for i in range(150):
            step = task.add_step("SYSTEM_AGENT", "a" * 3000)
            task.finish_step(step, "done", "c" * 3000)
            task.add_evidence("command", "x" * 3000, ok=True, step=step["n"])
        self.assertLessEqual(len(brief(task, evidence_items=20)), MAX_BRIEF_CHARS)
        json.loads(brief(task, evidence_items=20))

    def test_probes_are_not_proof(self):
        runtime_task = Task(id="t3", goal="g", workspace="/tmp")
        runtime_task.finish_step(runtime_task.add_step("CODEX", "w"), "done", "answer")
        runtime_task.add_evidence("probe", "`ls` -> exit 0: x", ok=True)
        from omarchy_ai.runtime.runtime import TaskRuntime

        gate = TaskRuntime._certification_gate(SimpleRuntime(), runtime_task)
        self.assertFalse(gate[0])
        self.assertIn("no independent evidence", gate[1])


class SimpleRuntime:
    """Just enough of a runtime for the code-owned gate."""

    @staticmethod
    def _tests_since_change(task):
        from omarchy_ai.runtime.verification import current_tests

        return current_tests(task)


class GapRoutingTests(RuntimeHarness):
    def answering(self):
        return ScriptExecutor(
            "SYSTEM_AGENT",
            lambda a, ctx: (
                ctx.run_command("true", a.workspace),
                Report(DONE, claim=ANSWER),
            )[1],
        )

    def test_review_for_an_answer_settles_it_without_a_review_or_more_tests(self):
        agent = self.answering()
        tester = ScriptExecutor(
            "TEST_AGENT",
            lambda a, ctx: Report(DONE, test_commands=["true"]),
            roles=("test",),
        )
        reviewer = ScriptExecutor(
            "REVIEW_AGENT",
            lambda a, ctx: Report(DONE, verdict="pass"),
            roles=("review",),
        )
        jev = ScriptedJev(certified=0.6, gap="review", directives=["CONTINUE"] * 10)
        task = self.store.load(
            self.runtime([agent, tester, reviewer], jev)
            .start("x", str(self.ws), background=False)
            .id
        )
        self.assertEqual(task.status, "unverified")
        self.assertEqual(
            (len(agent.calls), len(tester.calls), len(reviewer.calls)), (1, 0, 0)
        )
        self.assertTrue(task.result.startswith(ANSWER), task.result)
        self.assertNotIn("the change", task.result)

    def test_a_tests_gap_goes_to_the_test_designer(self):
        tester = ScriptExecutor(
            "TEST_AGENT",
            lambda a, ctx: Report(DONE, claim="plan", test_commands=["true"]),
            roles=("test",),
        )
        jev = ScriptedJev(certified=0.6, gap="tests", directives=["CONTINUE"] * 10)

        # An action (a side-effecting command ran): "tests" is a gap it can have.
        def act(a, ctx):
            ctx.run_command("touch made.txt", a.workspace)
            return Report(DONE, claim="Made the file.")

        actor = ScriptExecutor("SYSTEM_AGENT", act)
        task = self.store.load(
            self.runtime([actor, tester], jev)
            .start("x", str(self.ws), background=False)
            .id
        )
        self.assertEqual(task_kind(task), "action")
        self.assertGreaterEqual(len(tester.calls), 1)
        self.assertTrue(
            any(
                d["kind"] == "gap_route" and d["value"] == "tests"
                for d in task.decisions
            )
        )

    def test_a_runtime_behavior_gap_gets_one_targeted_work_step(self):
        agent = self.answering()
        jev = ScriptedJev(
            certified=0.6, gap="runtime_behavior", directives=["CONTINUE"] * 10
        )
        task = self.store.load(
            self.runtime([agent], jev).start("x", str(self.ws), background=False).id
        )
        self.assertEqual(len(agent.calls), 2)
        self.assertIn("Do only that one thing", agent.calls[1].instructions)
        self.assertEqual(task.status, "unverified")
        self.assertTrue(task.result.startswith(ANSWER))

    def test_out_of_budget_after_a_refusal_does_not_say_complete(self):
        runtime = self.runtime([], ScriptedJev())
        task = Task(id="t-b", goal="g", workspace=str(self.ws))
        task.finish_step(task.add_step("CODEX", "w"), "done", ANSWER)
        task.add_evidence("command", "`ls` -> exit 0: x", ok=True, step=1)
        task.certification = {"status": "rejected", "p": 0.5, "gap": "runtime_behavior"}
        self.store.save(task)
        runtime._out_of_budget(task, "step budget")
        done = self.store.load("t-b")
        self.assertNotIn("look complete", done.result)
        self.assertIn("0.50", done.result)
        self.assertIn(ANSWER, done.result)


class ProviderFailureTests(RuntimeHarness):
    def test_a_provider_failure_is_not_escalated(self):
        runtime = self.runtime([], ScriptedJev())
        task = Task(id="t-p", goal="g", workspace=str(self.ws))
        step = task.add_step("SYSTEM_AGENT", "w")
        task.finish_step(
            step, "failed", "worker model failed: HTTP 402 Payment Required"
        )
        self.assertTrue(provider_failure(step))
        with patch(
            "omarchy_ai.runtime.models.ladder", return_value=["cheap", "strong"]
        ):
            runtime._escalate(task, step)
            self.assertEqual(task.model_tier, 0)
            other = task.add_step("SYSTEM_AGENT", "w")
            task.finish_step(other, "failed", "the file was not found")
            self.assertFalse(provider_failure(other))
            runtime._escalate(task, other)
            self.assertEqual(task.model_tier, 1)

    def test_without_jev_a_provider_outage_parks_the_task_instead_of_failing_it(self):
        class JevDown(ScriptedJev):
            def __call__(self, state, questions, timeout=8):
                if "directive" in questions:
                    raise RuntimeError("Gateway is unavailable")
                return super().__call__(state, questions, timeout)

        agent = ScriptExecutor(
            "SYSTEM_AGENT",
            lambda a, ctx: Report(
                "failed", claim="worker model failed: HTTP 402 out of credits"
            ),
        )
        task = self.store.load(
            self.runtime([agent], JevDown())
            .start("x", str(self.ws), background=False)
            .id
        )
        self.assertEqual(task.status, "interrupted")
        self.assertGreater(task.budget["retry_at"], time.time())
        self.assertEqual(task.next_dispatch["directive"], "RETRY")
        self.assertEqual(len(agent.calls), 1)
        self.assertEqual(task.model_tier, 0)

    def test_a_parked_task_is_retried_when_its_time_comes_then_gives_up(self):
        runtime = self.runtime([], ScriptedJev())
        task = Task(id="t-park", goal="g", workspace=str(self.ws), status="interrupted")
        task.budget["retry_at"] = time.time() + 900
        self.store.save(task)
        launched = []
        with patch.object(
            runtime, "_launch", lambda t, background: launched.append(t.id)
        ):
            self.assertEqual(runtime.resume_due(), [])  # not due yet
            for _ in range(runtime.MAX_PROVIDER_RETRIES):
                parked = self.store.load("t-park")
                parked.budget["retry_at"] = time.time() - 1
                self.store.save(parked)
                self.assertEqual(runtime.resume_due(), ["t-park"])
            parked = self.store.load("t-park")
            parked.budget["retry_at"] = time.time() - 1
            self.store.save(parked)
            self.assertEqual(runtime.resume_due(), [])  # retries used up
        self.assertEqual(len(launched), runtime.MAX_PROVIDER_RETRIES)
        self.assertNotIn("retry_at", self.store.load("t-park").budget)

    def test_a_backend_marked_unavailable_counts(self):
        step = {
            "outcome": "failed",
            "claim": "CODEX failed (exit 1)",
            "meta": {"failure_kind": "backend_unavailable"},
        }
        self.assertTrue(provider_failure(step))
        self.assertFalse(provider_failure({**step, "outcome": "done"}))


class ApprovalDuringVerificationTests(RuntimeHarness):
    def test_a_test_designer_probe_that_needs_approval_does_not_park(self):
        def design(a, ctx):
            result = ctx.run_command("sudo true", a.workspace, 10)
            self.assertEqual(result["decision"], "skipped")
            ctx.run_command("ls", a.workspace, 10)
            return Report(DONE, claim="plan", test_commands=["true"])

        agent = ScriptExecutor(
            "SYSTEM_AGENT",
            lambda a, ctx: Report(DONE, claim=ANSWER),  # no harness evidence yet
        )
        tester = ScriptExecutor("TEST_AGENT", design, roles=("test",))
        task = self.store.load(
            self.runtime([agent, tester], ScriptedJev())
            .start("x", str(self.ws), background=False)
            .id
        )
        self.assertIsNone(task.pending_approval)
        self.assertEqual(task.status, "certified", task.result)
        self.assertTrue(any(e["kind"] == "probe" for e in task.evidence))
        self.assertTrue(
            any(
                c.get("role") == "probe" and c["decision"] == "skipped"
                for c in task.commands
            )
        )

    def test_a_test_step_asking_for_approval_does_not_park(self):
        agent = ScriptExecutor(
            "SYSTEM_AGENT", lambda a, ctx: Report(DONE, claim=ANSWER)
        )
        tester = ScriptExecutor(
            "TEST_AGENT",
            lambda a, ctx: Report(
                NEEDS_APPROVAL,
                claim="needs approval to run: vault lookup",
                approval={
                    "fingerprint": "f-vault",
                    "subject": "vault lookup",
                    "kind": "command",
                },
            ),
            roles=("test",),
        )
        task = self.store.load(
            self.runtime([agent, tester], ScriptedJev(directives=["CONTINUE"] * 10))
            .start("x", str(self.ws), background=False)
            .id
        )
        self.assertNotEqual(task.status, "waiting_approval")
        self.assertIsNone(task.pending_approval)
        self.assertTrue(any(e["kind"] == "unverifiable" for e in task.evidence))
        self.assertTrue(task.result.startswith(ANSWER), task.result)

    def test_an_expired_approval_keeps_the_findings_and_tells_the_user(self):
        runtime = self.runtime([], ScriptedJev())
        events = []
        runtime.listeners.append(lambda task, event: events.append((task.id, event)))
        task = Task(
            id="t-exp",
            goal="is the oven off",
            workspace=str(self.ws),
            status="waiting_approval",
        )
        task.finish_step(task.add_step("SYSTEM_AGENT", "w"), "done", "The oven is off.")
        asked = time.time() - 5 * 3600
        task.pending_approval = {
            "fingerprint": "f-check",
            "kind": "command",
            "subject": "a check of the oven",
            "risk": "NORMAL",
            "asked_at": asked,
        }
        self.store.save(task)
        self.assertEqual(runtime.tidy_approvals(), ["t-exp: expired"])
        done = self.store.load("t-exp")
        self.assertEqual(done.status, "unverified")
        self.assertTrue(done.result.startswith("The oven is off."), done.result)
        self.assertIn("expired", done.result)
        self.assertIn("f-check", done.declined)
        self.assertIsNone(done.pending_approval)
        self.assertIn(("t-exp", "unverified"), events)


if __name__ == "__main__":
    unittest.main()
