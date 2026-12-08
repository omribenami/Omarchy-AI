"""Current verification state, shared by scheduling, gates and model briefs.

History is an audit trail, not the current verdict. A repaired check replaces
its previous result; unrelated old checks cannot satisfy a new plan.
"""

from __future__ import annotations

from typing import Any

from .task import Task


def current_tests(task: Task) -> list[dict[str, Any]]:
    since = max(
        task.budget.get("changed_at", 0),
        task.budget.get("verification_after", 0),
        task.test_plan.get("proposed_at", 0),
    )
    commands = task.test_plan.get("commands", [])
    latest = {}
    for result in task.tests:
        if result.get("after_change", True) and result["at"] >= since:
            if not commands or result["command"] in commands:
                latest[result["command"]] = result
    return list(latest.values())


def pending_checks(task: Task) -> list[str]:
    """Plan checks not run yet. A check that needed approval was skipped
    (verification never parks a finished task): it is not pending again."""
    checked = {t["command"] for t in current_tests(task)}
    skipped = set(task.test_plan.get("skipped") or [])
    return [
        c
        for c in task.test_plan.get("commands", [])
        if c not in checked and c not in skipped
    ]


# Evidence kinds that are not proof of the result: a test designer's
# exploratory probes (runtime.WorkContextImpl.run_command tags them).
PROBE = "probe"
# Command roles that only verify: never a side effect of the task itself.
VERIFY_ROLES = {"test", PROBE}

ANSWER, ACTION, CODE_CHANGE = "answer", "action", "code_change"


def is_proof(item: dict) -> bool:
    """Harness evidence that can support certification (not an executor's
    claim, not a test designer's probe)."""
    return item.get("source") != "executor" and item.get("kind") != PROBE


def task_kind(task: Task) -> str:
    """What the task delivers: an answer (nothing was meant to change), an
    action (a side-effecting command or tool ran outside a repository, by the
    harness or by an external agent, as its report lists it), or a
    code change (files changed, or Jev expects a source change)."""
    if task.files_modified or (task.needs_code or 0) >= 0.5:
        return CODE_CHANGE
    acted = (
        any(
            c.get("decision") == "allow"
            and (c.get("risk") not in (None, "LOW") or c.get("writes"))
            and c.get("role") not in VERIFY_ROLES
            for c in task.commands
        )
        or any(e.get("kind") in ("launch", "desktop") for e in task.evidence)
        or any(
            s.get("acted")
            for s in task.steps  # an external agent's own changing commands
        )
    )
    return ACTION if acted else ANSWER
