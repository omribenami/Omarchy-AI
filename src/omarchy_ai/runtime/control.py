"""Jev as the control plane: ROUTE, DIRECT, VALIDATE, CERTIFY.

Jev answers typed questions (choice/boolean) about a compact state; it
never writes text, code or commands. Each decision here is one Jev call
over a bounded brief built from the task record -- never a raw transcript.

Code owns what Jev should not judge (TypeSafe's guidance for Jev, same as
core/agenda.py): which directives are even possible right now, budget and
retry limits, and the evidence gates that must pass before Jev is asked to
certify at all. Executor claims are labeled untrusted in every brief.

MiniMax Code's goal verifier (agent-modules/goal/src/verification) shaped
the certify step: a bounded evidence brief (objective, claim, changes,
recent tail) with hard size limits, an independent verifier that only
sees evidence, and a host that -- not the worker -- settles completion.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re

from ..core.jev import Jev, JevError, boolean, choice
from ..execution import provenance
from .task import Task
from .verification import ACTION, ANSWER, CODE_CHANGE, current_tests, is_proof

log = logging.getLogger(__name__)

MAX_BRIEF_CHARS = 14_000  # MiniMax MAX_VERIFICATION_BRIEF_CHARS

DIRECTIVES = {
    "CONTINUE": "The last step made real progress and more work remains; give the next part to an executor.",
    "RETRY": "The last step failed for a reason a second attempt by the same executor, with a different approach, is likely to fix.",
    "CHANGE_EXECUTOR": "The last executor is the wrong kind of worker for what remains (for example a code defect was found and a coding agent should fix it, or a coding task needs system diagnosis).",
    "SPAWN_SUBAGENT": "A focused side investigation or verification by an internal Omarchy subagent is needed before going on.",
    "REQUEST_REVIEW": "Code or configuration was changed and an independent reviewer who did not write it should check it.",
    "RUN_TESTS": "A validated verification plan exists and has not yet been run against the current state.",
    "REQUEST_MORE_TESTS": "There is no validated way to verify the result yet (no test plan, or the plan would not prove the requested behavior).",
    "ROLLBACK": "Changes made during this task made things worse or cannot be completed safely; undo them.",
    "ASK_USER": "Only the user can unblock this: a missing decision, preference, credential or physical action.",
    "FAIL": "The goal cannot be achieved with the available executors and permissions, or repeated attempts made no progress.",
    "CERTIFY": "Independent evidence already shows the whole goal is done; request certification.",
}


GAPS = {
    "none": "Nothing is missing: the independent evidence covers every acceptance criterion.",
    "tests": "The result has not been verified by passing tests or checks run after the last change.",
    "runtime_behavior": "The real behavior (service running, device working, app state) was not observed after the change.",
    "review": "Changed code has not been independently reviewed, or the review found problems.",
    "unfixed_failure": "A failure, error or failing check is still unresolved.",
    "user_confirmation": "Only the user can confirm the outcome (subjective or physical result).",
}
# The gaps that can be out of every worker's reach (a flight, a tap, a look).
LIVE_GAPS = {"runtime_behavior", "user_confirmation"}

# What each kind of task can be missing (verification.task_kind). Until
# 2026-11 every refusal was asked as if code had changed: an answer to a
# question was refused for "tests" or "review" and sent to the test designer.
KIND_GAPS = {
    ANSWER: {
        "none": "Nothing is missing: the evidence observed by the harness supports the answer.",
        "runtime_behavior": "The facts the answer states were not observed by the harness (no command, query "
        "or check it ran shows them).",
        "unfixed_failure": "A failure or error the answer depends on is still unresolved.",
        # Side effects a worker had no harness tool for are not seen here.
        "user_confirmation": "Only the user can confirm the outcome (subjective or physical result).",
    },
    ACTION: {
        "none": "Nothing is missing: the independent evidence shows the action had its effect.",
        "tests": "No check of the resulting state was run after the action.",
        "runtime_behavior": "The resulting state (device, service, app) was not observed after the action.",
        "unfixed_failure": "A failure, error or failing check is still unresolved.",
        "user_confirmation": "Only the user can confirm the outcome (subjective or physical result).",
    },
    CODE_CHANGE: GAPS,
}
KIND_WORDS = {
    ANSWER: "This task is an ANSWER to a question: nothing was meant to change, and no code or file change "
    "is expected.",
    ACTION: "This task is an ACTION on the system, a service or a device: nothing in a source repository was "
    "meant to change.",
    CODE_CHANGE: "This task is a CODE CHANGE in a repository.",
}

# A worker step that failed because its model provider or backend was not
# there (an outage, credits or quota): neither the task's nor the model's fault.
_PROVIDER_FAILURE = re.compile(
    r"(?i)worker model failed|worker backend .{0,40}failed|\bHTTP 402\b|payment required|"
    r"insufficient (?:credit|fund|balance|quota)|out of credits|credits? (?:exhausted|ran out)|"
    r"quota (?:exceeded|exhausted)|hit (?:its|your) usage limit|gateway (?:is )?unavailable|"
    r"backend unavailable"
)
PROVIDER_RETRY_MINUTES = 15


def provider_failure(step: dict | None) -> bool:
    """The step failed because its provider was unavailable (not the work)."""
    if not step or step.get("outcome") not in ("failed", "blocked"):
        return False
    if (step.get("meta") or {}).get("failure_kind") == "backend_unavailable":
        return True
    return bool(_PROVIDER_FAILURE.search(str(step.get("claim") or "")[:2000]))


@dataclass
class Choice:
    value: str
    p: float | None
    probabilities: dict | None = None
    fallback: bool = False


def _clip(text, n: int) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= n else text[: n - 1] + "…"


def _middle(text, n: int) -> str:
    """Head and tail of long evidence: a listing's first lines matter as much as its last."""
    text = "" if text is None else str(text)
    return (
        text if len(text) <= n else text[: n * 3 // 5] + " … " + text[-(n * 2 // 5) :]
    )


def _claim(step: dict, n: int = 350) -> str:
    """An executor's own account, in the same fence as every untrusted tool
    result (execution/provenance.py)."""
    claim = _clip(step.get("claim"), n)
    return (
        provenance.fence(claim, f"external:{step.get('executor') or 'executor'}")
        if claim
        else ""
    )


DELIVERABLE_CLAIM_CHARS = 1500
DELIVERABLE_EVIDENCE = 6
_COMMAND_TEXT = re.compile(r"^`(.+?)` -> ")


def latest_work_step(task: Task) -> dict | None:
    """The last finished step of the work itself (not a test design or review)."""
    return next(
        (
            s
            for s in reversed(task.steps)
            if s.get("outcome") == "done"
            and s.get("claim")
            and s.get("role") not in ("test", "review")
        ),
        None,
    )


def _evidence_item(e: dict, n: int = 700) -> dict:
    item = {
        "id": e["id"],
        "kind": e["kind"],
        "source": e["source"],
        "ok": e["ok"],
        "step": e["step"],
        "text": _middle(e["text"], n),
    }
    if e.get("runs", 1) > 1:
        item["runs"] = e["runs"]
    return item


def _merged(evidence: list[dict]) -> list[dict]:
    """Repeat runs of the same check as one item: the latest result, with how
    many times it ran (2026-10-29: one answer and its checks repeated ten
    times pushed everything else out of the brief)."""
    latest: dict = {}
    for e in evidence:
        found = _COMMAND_TEXT.match(str(e.get("text") or ""))
        key = (e["kind"], found.group(1)) if found else ("id", e["id"])
        runs = latest.pop(key, {}).get("runs", 0) + 1
        latest[key] = {**e, "runs": runs}  # re-inserted: ordered by latest run
    return list(latest.values())


def brief(task: Task, *, evidence_items: int = 14, steps: int = 8) -> str:
    """Compact, bounded, JSON state for Jev. Untrusted text is marked.

    The deliverable (the latest work step's own account and the evidence
    observed during it) is always there, whatever else is cut: 2026-11 the
    certify brief kept only the last checks and 350 characters of the
    answer, so Jev judged a result it could not see."""
    work = latest_work_step(task)
    proof = _merged([e for e in task.evidence if is_proof(e)])
    own = {e["id"] for e in proof if work and e.get("step") == work["n"]}
    deliverable = (
        {
            "step": work["n"],
            "executor": work["executor"],
            "claim_UNTRUSTED": _claim(work, DELIVERABLE_CLAIM_CHARS),
            "evidence_observed_by_harness": [
                _evidence_item(e, 500) for e in proof if e["id"] in own
            ][-DELIVERABLE_EVIDENCE:],
        }
        if work
        else None
    )
    harness = [e for e in proof if e["id"] not in own][-evidence_items:]
    state: dict = {
        "goal": _clip(task.goal, 1500),
        "objective": _clip(task.objective, 800),
        "acceptance_criteria": [_clip(c, 300) for c in task.plan[:8]],
        "workspace": task.workspace,
        "steps": [
            {
                "n": s["n"],
                "executor": s["executor"],
                "role": s["role"],
                "outcome": s["outcome"],
                "claim_UNTRUSTED": _claim(s),
            }
            for s in task.steps[-steps:]
        ],
        "deliverable": deliverable,
        "evidence_observed_by_harness": [_evidence_item(e) for e in harness],
        "files_modified": task.files_modified[-15:],
        "test_plan": {
            "commands": [
                _middle(c, 700) for c in task.test_plan.get("commands", [])[:8]
            ],
            "validated": task.test_plan.get("validated"),
        },
        "tests_after_last_change": [
            {"command": _clip(t["command"], 160), "exit_code": t["exit_code"]}
            for t in current_tests(task)
        ][-6:],
        "verification_gap": task.certification.get("gap"),
        "verification_gate": task.certification.get("gate"),
        "reviews": [
            {
                "by": r["by"],
                "verdict": r["verdict"],
                "issues": [_clip(i, 200) for i in r.get("issues", [])[:4]],
            }
            for r in task.reviews[-3:]
        ],
        "notes": [_clip(n, 300) for n in task.notes[-6:]],
        "user_answers": [_clip(a, 300) for a in task.answers[-3:]],
        "errors": [_clip(e, 200) for e in task.errors[-3:]],
        "steps_used": len(task.steps),
        "max_steps": task.budget.get("max_steps"),
    }
    text = json.dumps(state, ensure_ascii=False)
    # Shrink oldest-first until it fits (MiniMax fitBrief).
    while len(text) > MAX_BRIEF_CHARS and (
        state["evidence_observed_by_harness"] or state["steps"]
    ):
        if len(state["evidence_observed_by_harness"]) >= len(state["steps"]):
            state["evidence_observed_by_harness"].pop(0)
        else:
            state["steps"].pop(0)
        text = json.dumps(state, ensure_ascii=False)
    return text[:MAX_BRIEF_CHARS]


DECLINED_P = 0.8
CONFIRMED_P = 0.7


class ControlPlane:
    def __init__(self, jev: Jev | None = None):
        self.jev = jev or Jev()

    def _ask(self, task: Task, state: str, questions: dict) -> dict | None:
        try:
            return self.jev.ask(state, questions, timeout=15, retries=2)
        except (JevError, Exception) as exc:  # noqa: BLE001 -- Jev trouble must never crash a task
            log.warning("Jev unavailable for task %s: %s", task.id, exc)
            task.add_error(f"Jev unavailable: {exc}")
            return None

    # -- ROUTE -----------------------------------------------------------
    def route(
        self, task: Task, candidates: dict[str, str], ask: bool = True
    ) -> tuple[Choice, float | None]:
        """(executor or ASK_USER, P(needs code change)). `ask` False: the
        user was already asked once and answered, so a worker takes it."""
        criteria = dict(candidates)
        if ask:
            criteria["ASK_USER"] = (
                "The request is too ambiguous to act on safely without asking the user first."
            )
        questions = {
            "executor": choice(
                "Which worker should take the FIRST step of this task? Judge by what the task actually requires "
                "(desktop control, system tools and diagnosis, code changes in a repository, review), the risk, and "
                "cost: prefer the simplest worker that can do the whole first step. A request to fix a bug in a "
                "program's source code needs a coding agent; a problem whose cause is unknown usually needs "
                "system diagnosis first.",
                criteria,
            ),
            "needs_code_change": boolean(
                "Will completing this goal require modifying source code files in a software repository?"
            ),
        }
        if "WORKFLOW_AGENT" in candidates:
            questions["workflow"] = boolean(
                "Does this goal require a persistent coordinator to carry out several dependent stages across the "
                "user's connected services and/or a website (for example retrieve inputs from email or an account, "
                "then complete a browser workflow)? This is not source-code work and not one self-contained browser action."
            )
        answers = self._ask(task, brief(task), questions)
        if not answers:
            fallback = (
                "SYSTEM_AGENT"
                if "SYSTEM_AGENT" in candidates
                else next(iter(candidates), "ASK_USER")
            )
            return Choice(fallback, None, fallback=True), None
        workflow = answers.get("workflow", {})
        if workflow.get("p", 0) >= 0.8:
            return Choice(
                "WORKFLOW_AGENT", workflow["p"], {"workflow": workflow["p"]}
            ), answers["needs_code_change"]["p"]
        pick = answers["executor"]
        return Choice(pick["choice"], pick["p"], pick["probabilities"]), answers[
            "needs_code_change"
        ]["p"]

    def declined(self, task: Task) -> bool:
        """The user's answer to the opening question says not to do the task
        after all. False when Jev is unavailable: the answer goes to a worker."""
        state = json.dumps(
            {
                "request": _clip(task.title, 600),
                "user_answer": _clip(task.answers[-1], 600),
            },
            ensure_ascii=False,
        )
        answers = self._ask(
            task,
            state,
            {
                "declined": boolean(
                    "Asked what exactly they want done, does the user's answer tell the assistant not to do the task after "
                    "all: no, stop, cancel, never mind, not approved? Judge the meaning, in any language. An answer that "
                    "says what they want, or tells it to go ahead, is not."
                )
            },
        )
        return bool(answers and answers["declined"]["p"] >= DECLINED_P)

    def already_answered(
        self, task: Task, question: str, asked: list[str]
    ) -> float | None:
        """P(a worker's new question asks for what the user was already asked
        and answered) -- runtime/directing.py _worker_question. None when Jev
        is unavailable."""
        state = json.dumps(
            {
                "request": _clip(task.title, 600),
                "questions_already_asked": [_clip(q, 300) for q in asked[-4:]],
                "user_answers_oldest_first": [_clip(a, 300) for a in task.answers[-6:]],
                "new_question": _clip(question, 600),
            },
            ensure_ascii=False,
        )
        answers = self._ask(
            task,
            state,
            {
                "already_answered": boolean(
                    "Does the new question ask the user for something they were already asked, or that their answers "
                    "already tell, directly or by obvious implication? Judge the meaning, in any language."
                )
            },
        )
        return answers["already_answered"]["p"] if answers else None

    # -- DIRECT ----------------------------------------------------------
    def direct(
        self, task: Task, allowed: list[str], executors: dict[str, str]
    ) -> tuple[Choice, Choice]:
        criteria = {k: DIRECTIVES[k] for k in allowed}
        questions = {
            "directive": choice(
                "Given the task state, what should happen next? Base it on evidence observed by the harness; "
                "claims marked UNTRUSTED are what an executor says about its own work and are not proof. "
                "Do not repeat something that already failed the same way.",
                criteria,
            ),
        }
        if executors:
            questions["executor"] = choice(
                "If the next step needs a worker, which one fits the remaining work best? Prefer a different worker "
                "when the current one is the wrong kind. A model timeout is not a source-code defect: "
                "choose according to the remaining task's capabilities, not merely the last failure. "
                "Browser/account workflows still need browser/account tools; coding workers are for actual "
                "implementation or code diagnosis.",
                dict(executors),
            )
        answers = self._ask(task, brief(task), questions)
        if not answers:
            return self._fallback_direct(task, allowed), Choice(
                next(iter(executors), ""), None, fallback=True
            )
        d = answers["directive"]
        e = answers.get("executor") or {"choice": "", "p": None, "probabilities": None}
        return Choice(d["choice"], d["p"], d["probabilities"]), Choice(
            e["choice"], e["p"], e["probabilities"]
        )

    @staticmethod
    def _fallback_direct(task: Task, allowed: list[str]) -> Choice:
        """Without Jev: never certify, never escalate; stop honestly. A step
        lost to a provider outage is not a failed task: another worker takes
        it, or the task is parked (INTERRUPT) to be retried later."""
        last = task.steps[-1] if task.steps else None
        if provider_failure(last):
            before = task.steps[-2] if len(task.steps) > 1 else None
            if "CHANGE_EXECUTOR" in allowed and not provider_failure(before):
                return Choice("CHANGE_EXECUTOR", None, fallback=True)
            return Choice("INTERRUPT", None, fallback=True)
        if (
            last
            and last["outcome"] in ("failed", "blocked")
            and task.attempts(last["executor"]) < 2
            and "RETRY" in allowed
        ):
            return Choice("RETRY", None, fallback=True)
        return Choice("FAIL", None, fallback=True)

    # -- VALIDATE --------------------------------------------------------
    def validate(self, task: Task, commands: list[str]) -> float | None:
        """P(the checks would catch it if the goal were NOT achieved).

        Probed on the live Jev (2026-09-23, docs/ADR-0002): a compound question
        ("the claim is true AND every criterion AND real behavior") scored a
        sound plan 0.26; "meaningful, not trivial" passed `ss -ltnp` (0.94).
        This single counterfactual question separated good plans (0.95, 0.80)
        from compile/cat/import-only/listing plans (0.32-0.39). Exit-code
        masking (`; echo $?`) fools it (0.93), so code rejects that first
        (runtime.masked_exit_code)."""
        state = json.dumps(
            {
                "goal": _clip(task.goal, 1500),
                "proposed_verification_commands": commands[:8],
            },
            ensure_ascii=False,
        )
        if len(state) > MAX_BRIEF_CHARS:
            task.add_note(
                "Verification plan is too large to validate intact; propose shorter focused checks."
            )
            return 0.0
        answers = self._ask(
            task,
            state,
            {
                "detects": boolean(
                    "Would at least one of these commands fail (exit non-zero) if the requested behavior were still "
                    "broken or not done?"
                )
            },
        )
        return answers["detects"]["p"] if answers else None

    # -- CERTIFY ---------------------------------------------------------
    def certify(
        self, task: Task, kind: str = CODE_CHANGE
    ) -> tuple[float | None, Choice | None, float | None, float | None]:
        """(P(certified), the gap, P(the real behavior was only ever simulated),
        P(only the user can tell whether it worked)). `kind` is what the task
        delivers (verification.task_kind): the question says it, and only the
        gaps that kind can have are offered."""
        gaps = KIND_GAPS.get(kind, GAPS)
        answers = self._ask(
            task,
            brief(task, evidence_items=20),
            {
                "certified": boolean(
                    KIND_WORDS.get(kind, "")
                    + " The deliverable section holds the latest work step's own account and what the harness "
                    "observed during it. "
                    "Is EVERY acceptance criterion of the goal met right now? Use the UNTRUSTED executor claims only to "
                    "learn WHAT is being claimed (the answer given, the change made); decide whether it is TRUE from the "
                    "evidence observed by the harness (commands the harness ran, tests, diffs, independent reviews). "
                    "Judge the current result: an earlier failed attempt is resolved when later independent checks "
                    "demonstrate the requested outcome. Tests are not mandatory for a read-only answer already "
                    "supported by observed output; a code change still needs verification of its behavior. "
                    "A claim contradicted or not supported by that evidence means no."
                ),
                "gap": choice(
                    KIND_WORDS.get(kind, "")
                    + " What is the most important thing still missing before this goal can be certified?",
                    gaps,
                ),
                # 2026-10-07 21:00 and 21:11: a drone script, refused three times
                # each for runtime_behavior that needs a flight. Probed on the live
                # Jev over nine refused tasks: this wording scored the two drone
                # tasks 0.92 and 0.85, a phone app 0.71 and the rest 0.07-0.44;
                # "could a worker still obtain the evidence" scored all 0.57-0.78.
                "simulated": boolean(
                    "Is the only evidence of the real behavior so far a simulation, mock, dry run or stubbed test, "
                    "with the real device or live service never exercised?"
                ),
                # 2026-10-12: a spoken countdown in another room that ended by
                # locking two computers was refused twice at 0.73 and 0.74, the gap
                # named "review" one time and "user_confirmation" the other. Probed
                # on the live Jev over fifteen finished tasks: this wording scored
                # those two 0.82 and 0.90, questions and investigations 0.10-0.57
                # and code changes 0.25-0.45.
                "user_only": boolean(
                    "Does part of this goal's outcome happen in the physical world or in the user's own perception (a "
                    "sound heard in a room, a device or another machine actually changing state, how something looks or "
                    "feels to them), so that only the user can tell whether it really worked?"
                ),
            },
        )
        if not answers:
            return None, None, None, None
        g = answers["gap"]
        return (
            answers["certified"]["p"],
            Choice(g["choice"], g["p"], g["probabilities"]),
            answers["simulated"]["p"],
            answers["user_only"]["p"],
        )

    def confirmation(self, task: Task) -> str:
        """What the user answered when asked whether it worked: "worked",
        "did_not_work" or "unclear" (also when Jev is unavailable)."""
        state = json.dumps(
            {
                "request": _clip(task.title, 400),
                "question_asked": "Did it work?",
                "user_answer": _clip(task.answers[-1], 600),
            },
            ensure_ascii=False,
        )
        answers = self._ask(
            task,
            state,
            {
                "outcome": choice(
                    "The user was asked whether the finished job worked. What does their answer say? Judge the meaning, in "
                    "any language.",
                    {
                        "worked": "It worked: yes, approved, it did, thanks, all good.",
                        "did_not_work": "It did not work, or only part of it did.",
                        "unclear": "The answer does not say either way, or is about something else.",
                    },
                )
            },
        )
        if not answers or answers["outcome"]["p"] < CONFIRMED_P:
            return "unclear"
        return answers["outcome"]["choice"]
