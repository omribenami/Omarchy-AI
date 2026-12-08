"""Jev DIRECT: which directive comes next after each step.

Split out of runtime/runtime.py, which re-exports every name here; TaskRuntime
inherits DirectingMixin."""

from __future__ import annotations

from typing import TYPE_CHECKING, AbstractSet

if TYPE_CHECKING:
    from .host import RuntimeHost

import time

from . import questions
from .control import PROVIDER_RETRY_MINUTES, latest_work_step, provider_failure
from .executors.base import DONE, NEEDS_CODE_CHANGE, REVIEW, TEST
from .task import CANCELLED, FAILED, INTERRUPTED, WAITING_USER, Task, UNVERIFIED
from .certify import CERTIFY_P, MAX_PLAN_ATTEMPTS, VALIDATED_P, missing_words
from .recovery import _timeout_step
from .verification import is_proof, pending_checks, task_kind

# Finished work steps that may add no new harness evidence (since the last
# evidence or a refused certification, whichever is later) before the answer
# is delivered unverified (_repeating_after_rejection).
MAX_STEPS_WITHOUT_EVIDENCE = 2
MAX_CONSECUTIVE_RETRIES = 2
# A worker question the user already answered goes back to the worker this
# many times, with the answers; after that the user is asked after all.
MAX_REPEATED_QUESTIONS = 2
ALREADY_ANSWERED_P = 0.6


class DirectingMixin:
    """TaskRuntime's Jev DIRECT step."""

    # ------------------------------------------------------------- direct
    def _allowed_directives(self: RuntimeHost, task: Task) -> list[str]:
        last = task.steps[-1] if task.steps else None
        allowed = ["CONTINUE", "SPAWN_SUBAGENT", "ASK_USER", "FAIL"]
        if len(self._candidates(exclude={"TEST_AGENT", "REVIEW_AGENT"}, task=task)) > 1:
            allowed.append("CHANGE_EXECUTOR")
        if (
            last
            and last["outcome"] in ("failed", "blocked")
            and self._consecutive(task) <= MAX_CONSECUTIVE_RETRIES
        ):
            allowed.append("RETRY")
        changed = bool(task.files_modified)
        if changed and self._reviewers(task) and not self._reviewed_since_change(task):
            allowed.append("REQUEST_REVIEW")
        validated = (task.test_plan.get("validated") or 0) >= VALIDATED_P
        if validated and pending_checks(task):
            allowed.append("RUN_TESTS")
        rejected_at = task.budget.get("cert_rejected_at", 0)
        if (
            (
                # Before any refusal: no validated plan yet. After one: only
                # when what Jev found missing is a test (2026-11: an answer
                # refused for anything went back to the test designer).
                (not validated and not rejected_at)
                or (
                    rejected_at
                    and task.certification.get("gap") == "tests"
                    and rejected_at > task.test_plan.get("proposed_at", 0)
                )
            )
            and task.test_plan.get("attempts", 0) < MAX_PLAN_ATTEMPTS
            and self._tester(task)
        ):
            allowed.append("REQUEST_MORE_TESTS")
        if changed and task.checkpoints:
            allowed.append("ROLLBACK")
        ok, reason = self._certification_gate(task)
        if (
            ok
            and rejected_at
            and not any(e["at"] > rejected_at for e in task.evidence if is_proof(e))
        ):
            # Live run 2026-09-23: after a rejection Jev picked CERTIFY again three
            # times on unchanged evidence. Asking again needs new evidence first.
            ok, reason = (
                False,
                "certification was refused and no new evidence has been gathered since",
            )
        if ok:
            allowed.append("CERTIFY")
            task.certification.pop("gate", None)
        else:
            task.certification["gate"] = reason
        return allowed

    def _repeating_after_rejection(self: RuntimeHost, task: Task) -> bool:
        """Jev refused to certify, and the work since then is done but has
        added nothing a second certification could use.

        Real task 2026-10-05 23:03 (a read-only question about a server):
        the answer was there after one step, Jev scored it 0.73 with nothing
        missing, and CERTIFY then waits for new harness evidence. A coding
        agent that only reads never produces any, so CONTINUE was the one
        directive left and the worker gave the same answer nine more times,
        to the step budget, whose closing message does not carry the answer.
        The same on 2026-10-02 (15 steps) and 2026-10-05 08:13 (8 steps).

        Not only after a refusal: task 20261029-212114-e1f8c4 never reached
        Jev at all (the gate found no harness evidence) and Codex gave one
        answer ten times, to the step budget. So it counts from the later of
        the last harness evidence and the last refusal: work steps that
        started after it and finished without adding any."""
        marks = [e["at"] for e in task.evidence if is_proof(e)]
        since_at = max([task.budget.get("cert_rejected_at", 0), *marks])
        since = [
            s
            for s in task.steps
            if s.get("outcome") == "done"
            and s.get("role") not in (TEST, REVIEW)
            and (s.get("started_at") or 0) >= since_at
            # A report that asks the user something is not the answer again.
            and not questions.is_question(str(s.get("claim") or ""))
        ]
        return len(since) >= MAX_STEPS_WITHOUT_EVIDENCE

    def _deliver_unverified(self: RuntimeHost, task: Task, why: str) -> bool:
        """End the task UNVERIFIED with the work's own answer in the result:
        whatever stopped certification, the user gets what was found."""
        work = latest_work_step(task)
        self._finish(
            task,
            UNVERIFIED,
            (work["claim"][:1200] + "\n\n" if work else "") + f"Not verified: {why}.",
        )
        return False

    def _not_certified_why(self: RuntimeHost, task: Task) -> str:
        p = task.certification.get("p")
        if not isinstance(p, (int, float)):
            return (
                task.certification.get("gate")
                or "the evidence did not allow certification"
            )
        return (
            f"Jev's confidence in this result was {p:.2f} (it certifies at {CERTIFY_P}); missing: "
            + missing_words(task.certification.get("gap"), task_kind(task))
        )

    def _route_gap(self: RuntimeHost, task: Task, allowed: list[str]) -> bool | None:
        """After a refused certification, the next step follows what Jev
        found missing, once per refusal (None: nothing to route).

        tests -> more tests; review -> a review, only when files changed
        (otherwise there is nothing to review: as none); runtime_behavior or
        unfixed_failure -> one targeted work step; none, or a gap whose route
        is used up -> the answer is delivered unverified."""
        rejected_at = task.budget.get("cert_rejected_at", 0)
        if (
            not rejected_at
            or task.certification.get("status") != "rejected"
            or task.budget.get("gap_routed_at") == rejected_at
        ):
            return None
        task.budget["gap_routed_at"] = rejected_at
        gap = task.certification.get("gap") or "none"
        if gap == "review" and not task.files_modified:
            gap = "none"
        task.add_decision("gap_route", gap, None, {"task_kind": task_kind(task)})
        if gap == "tests" and "REQUEST_MORE_TESTS" in allowed:
            task.test_plan["attempts"] = task.test_plan.get("attempts", 0) + 1
            task.next_dispatch = self._assignment(
                task, self._tester(task) or "TEST_AGENT", "REQUEST_MORE_TESTS"
            )
            return True
        if gap == "review" and "REQUEST_REVIEW" in allowed:
            task.next_dispatch = self._assignment(
                task, self._reviewers(task)[0], "REQUEST_REVIEW"
            )
            return True
        worked = task.budget.setdefault("gap_work", {})
        work = latest_work_step(task)
        executors = self._candidates(exclude={"TEST_AGENT", "REVIEW_AGENT"}, task=task)
        name = task.agent or (
            (work or {}).get("executor")
            if (work or {}).get("executor") in executors
            else next(iter(executors), None)
        )
        if (
            gap in ("runtime_behavior", "unfixed_failure")
            and not worked.get(gap)
            and name
        ):
            worked[gap] = worked.get(gap, 0) + 1
            dispatch = self._assignment(task, name, "CONTINUE", last=work)
            dispatch["instructions"] = (
                "Jev did not certify the result: "
                + missing_words(gap, task_kind(task))
                + ". Do only that one thing: "
                + (
                    "resolve the failure and show it is resolved"
                    if gap == "unfixed_failure"
                    else "observe the real result with read-only checks whose output shows it"
                )
                + ", and list those read-only commands in your report. Do not redo the rest of the job.\n\n"
                + dispatch["instructions"]
            )
            task.next_dispatch = dispatch
            return True
        return self._deliver_unverified(task, self._not_certified_why(task))

    def _park_unavailable(self: RuntimeHost, task: Task, last: dict | None) -> bool:
        """The worker's provider is down (an outage, credits, quota): not the
        task's failure. It is parked as interrupted, to be retried, never
        failed (resume or the next restart continues it)."""
        retry_at = time.time() + PROVIDER_RETRY_MINUTES * 60
        task.budget["retry_at"] = retry_at
        executor = (last or {}).get("executor") or "SYSTEM_AGENT"
        task.next_dispatch = self._assignment(
            task, task.agent or executor, "RETRY", last=last
        )
        task.status, task.phase = INTERRUPTED, "interrupted"
        task.add_note(
            f"Paused: {executor}'s model provider was unavailable ("
            + str((last or {}).get("claim") or "")[:200]
            + f"); retry after {time.strftime('%H:%M', time.localtime(retry_at))}."
        )
        self.store.save(task)
        self._emit(task, "interrupted")
        return False

    def _direct(self: RuntimeHost, task: Task) -> bool:
        task.phase = "direct"
        allowed = self._allowed_directives(task)
        last = task.steps[-1] if task.steps else None
        if last and last.get("report_status") == NEEDS_CODE_CHANGE:
            coder = self._coder_after(task, last)
            if coder:
                task.next_dispatch = self._assignment(task, coder, "CHANGE_EXECUTOR")
                return True
        # A completion report is a handoff to verification, not a fresh work
        # assignment. Scheduling these obligations is deterministic; Jev still
        # judges the checks and decides whether the evidence proves the goal.
        if (
            last
            and last.get("outcome") == DONE
            and last.get("report_status") in (None, DONE)
        ):
            routed = self._route_gap(task, allowed)
            if routed is not None:
                return routed
            if "RUN_TESTS" in allowed:
                return self._run_tests(task)
            if "CERTIFY" in allowed:
                return self._certify(task)
            tests = self._tests_since_change(task)
            failed = any(t["exit_code"] != 0 for t in tests)
            if not failed and "REQUEST_MORE_TESTS" in allowed:
                task.test_plan["attempts"] = task.test_plan.get("attempts", 0) + 1
                task.next_dispatch = self._assignment(
                    task, self._tester(task) or "TEST_AGENT", "REQUEST_MORE_TESTS"
                )
                return True
            if not failed and "REQUEST_REVIEW" in allowed:
                task.next_dispatch = self._assignment(
                    task, self._reviewers(task)[0], "REQUEST_REVIEW"
                )
                return True
        if self._repeating_after_rejection(task):
            return self._deliver_unverified(
                task,
                self._not_certified_why(task)
                + ", and repeating the work added no new evidence",
            )
        # Repeated completed assignments with sufficient harness evidence
        # should be judged, not sent through another identical work loop.
        # Certification remains Jev's decision and retains all evidence gates.
        if (
            "CERTIFY" in allowed
            and len(task.steps) >= 2
            and all(s.get("outcome") == "done" for s in task.steps[-2:])
            and task.steps[-2].get("executor") == (last or {}).get("executor")
        ):
            return self._certify(task)
        # A worker saying it ran out of its own assignment time is operational
        # feedback, not information the user can supply. Keeping ASK_USER in
        # the choice set caused an endless timeout -> Continue -> timeout loop.
        if _timeout_step(last):
            allowed = [directive for directive in allowed if directive != "ASK_USER"]
        # The test and review subagents are reached only through REQUEST_MORE_TESTS
        # and REQUEST_REVIEW (live run 2026-09-23: CONTINUE -> TEST_AGENT looped
        # nine times past the test-plan attempt limit).
        if not self._workers_ready(task):
            return False
        executors = self._candidates(exclude={"TEST_AGENT", "REVIEW_AGENT"}, task=task)
        if task.agent:
            executors = {k: v for k, v in executors.items() if k == task.agent}
            allowed = [d for d in allowed if d != "CHANGE_EXECUTOR"]
        if provider_failure(last):
            # _workers_ready may already have moved a pinned task from Codex
            # to Claude. Do not ask Jev whether to turn the old quota error
            # into a user question before the replacement gets to work.
            unavailable = set()
            for step in reversed(task.steps):
                if not provider_failure(step):
                    break
                unavailable.add(step.get("executor"))
            replacement = next(
                (name for name in executors if name not in unavailable), None
            )
            if replacement is None:
                return self._park_unavailable(task, last)
            task.add_decision(
                "provider_recovery",
                "CHANGE_EXECUTOR",
                None,
                {"executor": replacement, "previous": (last or {}).get("executor")},
            )
            dispatch = self._assignment(task, replacement, "CHANGE_EXECUTOR", last=last)
            dispatch["instructions"] = (
                "The previous worker's provider became unavailable. First inspect the current state: "
                "the requested action may already have succeeded before the provider failed. "
                "Verify and report completed work; do not repeat a login, write or other action that "
                "already happened. Continue only the remaining work, using the user's latest updates.\n\n"
                + dispatch["instructions"]
            )
            task.next_dispatch = dispatch
            self.store.save(task)
            return True
        directive, pick = self.control.direct(task, allowed, executors)
        task.add_decision(
            "direct",
            directive.value,
            directive.p,
            {
                "executor": pick.value,
                "executor_p": pick.p,
                "allowed": allowed,
                "fallback": directive.fallback,
            },
        )
        self.store.save(task)
        d = directive.value
        last = task.steps[-1] if task.steps else None
        if d == "INTERRUPT":
            return self._park_unavailable(task, last)
        if d == "FAIL":
            # Say why it failed; a worker's claim is only its claim. 2026-09-27
            # 20:43 the user heard "failed. I could not complete this.
            # Implemented and verified the connection" -- Codex's own words.
            done = [
                s
                for s in task.steps
                if s["outcome"] not in ("waiting_approval", "paused", "declined")
            ]
            ok, gap = self._certification_gate(task)
            why = (
                gap if not ok else "Jev judged that the acceptance criteria are not met"
            )
            unmet = "; ".join(task.plan[:3])
            message = (
                f"I could not complete this: {why}. It had to achieve: {unmet[:400]}."
            )
            if done and done[-1].get("claim"):
                message += (
                    f" The last worker ({done[-1]['executor']}) reported this, NOT verified: "
                    f"{done[-1]['claim'][:400]}"
                )
            self._finish(task, FAILED, message)
            return False
        if d == "ASK_USER":
            if _timeout_step(last):
                # Be defensive if a decision backend returns a value outside
                # its offered directives. The global task budget still gives
                # the honest final stop condition if no worker can progress.
                task.add_note(
                    "Ignored non-actionable executor timeout as a user question."
                )
                name = (
                    pick.value
                    if pick.value in executors
                    else (last or {}).get("executor", "SYSTEM_AGENT")
                )
                task.next_dispatch = self._assignment(task, name, "CONTINUE")
                return True
            question = (last or {}).get("claim") or task.goal
            if (
                last
                and last.get("report_status") == DONE
                and not questions.is_question(question)
            ):
                return self._settle_report(task, last, allowed)
            worker = task.agent or (
                pick.value
                if pick.value in executors
                else (last or {}).get("executor") or "SYSTEM_AGENT"
            )
            return self._worker_question(
                task, f"{questions.ASK_PREFIX} {question[:600]}", worker
            )
        if d == "CERTIFY":
            return self._certify(task)
        if d == "RUN_TESTS":
            return self._run_tests(task)
        if d == "ROLLBACK":
            return self._rollback(task)
        if d == "REQUEST_MORE_TESTS":
            task.test_plan["attempts"] = task.test_plan.get("attempts", 0) + 1
            task.next_dispatch = self._assignment(
                task, self._tester(task) or "TEST_AGENT", d
            )
            return True
        if d == "REQUEST_REVIEW":
            reviewers = self._reviewers(task)
            name = pick.value if pick.value in reviewers else reviewers[0]
            task.next_dispatch = self._assignment(task, name, d)
            return True
        prev = (last or {}).get("executor")
        name = pick.value if pick.value in executors else (prev or "SYSTEM_AGENT")
        if d == "RETRY":
            name = prev if prev in executors else name
        elif d == "CHANGE_EXECUTOR" and name == prev:
            ranked = sorted((pick.probabilities or {}).items(), key=lambda kv: -kv[1])
            name = next(
                (
                    n
                    for n, _ in ranked
                    if n != prev
                    and n in executors
                    and n not in ("TEST_AGENT", "REVIEW_AGENT")
                ),
                next((n for n in executors if n != prev), name),
            )
        elif (
            d == "SPAWN_SUBAGENT"
            and getattr(
                self.executors.get(name, self.executors.get("SYSTEM_AGENT")),
                "kind",
                None,
            )
            != "internal"
        ):
            name = "SYSTEM_AGENT" if "SYSTEM_AGENT" in executors else name
        if task.agent:
            name = task.agent
        task.next_dispatch = self._assignment(task, name, d)
        return True

    def _worker_question(
        self: RuntimeHost, task: Task, question: str, executor: str
    ) -> bool:
        """Put a worker's question to the user, unless the user already
        answered it. False when the task now waits for the user.

        Real task 2026-10-26 15:08: asked by voice at the desktop to mirror
        "the screen" to the living-room TV, Codex asked "which screen should
        I mirror -- the phone, the computer or another device?" four times.
        The answers were "living room", "there is only one TV, called living
        room TV", and "mirror the COMPUTER!!!". A question the answers
        already settle goes back to the worker with them, to act on.

        A question that asks again what the user was asked and has not
        answered yet is not put to them again: the task goes back to waiting
        on the one they already have (said, pushed, on the tablet). Only an
        answer, a cancel or a new question moves it on."""
        pending = self._still_unanswered(task, question)
        if pending is not None:
            asked = questions.brief(questions.clean(question), 300)
            task.add_decision(
                "ask",
                "STILL_UNANSWERED",
                None,
                {"question": asked, "waiting_on": pending[:300]},
            )
            task.add_note(
                f"Not asked again (the user has not answered it yet): {asked}"
            )
            task.question = task.question or pending
            task.status = WAITING_USER
            task.phase = "waiting_user"
            self.store.save(task)
            self._refresh_task_hud()
            return False
        earlier = self._already_answered(task, question)
        repeats = int(task.budget.get("repeat_questions", 0))
        if earlier is None or repeats >= MAX_REPEATED_QUESTIONS:
            self._ask_user(task, question)
            return False
        task.budget["repeat_questions"] = repeats + 1
        asked = questions.brief(questions.clean(question), 300)
        task.add_decision(
            "ask",
            "ALREADY_ANSWERED",
            None,
            {"question": asked, "answered": earlier[:300]},
        )
        task.add_note(f"Not asked again (the user already answered it): {asked}")
        dispatch = self._assignment(task, executor, "CONTINUE")
        dispatch["instructions"] = (
            f'You asked the user: "{asked}". They already answered that (their answers are above). Do not ask '
            "it again: act on their answers, or on the most reasonable reading of the request, and finish the "
            "job.\n\n" + dispatch["instructions"]
        )
        dispatch.setdefault("context", {})["question_already_answered"] = asked
        task.next_dispatch = dispatch
        self.store.save(task)
        return True

    def _still_unanswered(self: RuntimeHost, task: Task, question: str) -> str | None:
        """The question last put to the user, not answered since, when
        `question` asks the same thing (Jev judges the meaning; without Jev,
        the same words), else None."""
        asked = (task.budget.get("asked") or [])[-1:]
        if (
            not asked
            or not asked[0].get("q")
            or len(task.answers) > int(asked[0].get("answers", 0))
        ):
            return None
        last = asked[0]["q"]
        judge = getattr(self.control, "already_answered", None)
        p = judge(task, questions.clean(question), [last]) if judge else None
        if p is not None:
            return last if p >= ALREADY_ANSWERED_P else None
        return last if questions.similar(last, question) else None

    def _already_answered(self: RuntimeHost, task: Task, question: str) -> str | None:
        """The earlier question, answered since, that `question` asks again
        (Jev judges the meaning; without Jev, the same words), else None."""
        answered = [
            a.get("q", "")
            for a in task.budget.get("asked", [])
            if len(task.answers) > int(a.get("answers", 0)) and a.get("q")
        ]
        if not answered:
            return None
        judge = getattr(self.control, "already_answered", None)
        p = judge(task, questions.clean(question), answered) if judge else None
        if p is not None:
            return answered[-1] if p >= ALREADY_ANSWERED_P else None
        return next(
            (q for q in reversed(answered) if questions.similar(q, question)), None
        )

    def _settle_report(
        self: RuntimeHost, task: Task, last: dict, allowed: list[str]
    ) -> bool:
        """Jev chose ASK_USER, but the worker's finished report asks nothing.

        Real task 2026-10-17 20:38: "the dining-room light is on" became the
        task's question ("I need your input to continue: ...") and waited a
        day; a worker's "cancelled at your request" became the next one. A
        report the user cannot answer ends the task: a cancellation as
        cancelled, a result through certification, or unverified when the
        evidence gate does not allow certification."""
        claim = str(last.get("claim") or "")
        if questions.cancel_acknowledged(claim):
            task.add_decision("settle", "CANCELLED", None, {"instead_of": "ASK_USER"})
            self._finish(task, CANCELLED, "Cancelled by the user.")
            return False
        task.add_decision("settle", "RESULT", None, {"instead_of": "ASK_USER"})
        if "CERTIFY" in allowed:
            if not self._certify(task):
                return False  # certified, or asking "did it work?" (a real question)
            # Refused: another worker round would repeat the work (the light
            # was turned on three more times), so it ends here, unverified.
            gap = "Jev did not certify it"
        else:
            gap = (
                task.certification.get("gate")
                or "the evidence did not allow certification"
            )
        # The work's own account, not a test designer's (the last step may be one).
        claim = next(
            (
                s["claim"]
                for s in reversed(task.steps)
                if s.get("outcome") == "done"
                and s.get("claim")
                and s.get("role") not in (TEST, REVIEW)
            ),
            claim,
        )
        self._finish(task, UNVERIFIED, f"{claim[:1500]}\n\nNot verified: {gap}.")
        return False

    def _consecutive(self: RuntimeHost, task: Task) -> int:
        """How many times in a row the last executor has run."""
        count, last = 0, task.steps[-1]["executor"] if task.steps else None
        for step in reversed(task.steps):
            if step["executor"] != last:
                break
            count += 1
        return count
