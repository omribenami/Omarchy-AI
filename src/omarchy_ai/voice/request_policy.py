"""One request taxonomy for fast routing and both conversation prompts.

Complexity is about capabilities, not the number of tool calls. A routine
workflow remains the assistant's job, including recovery from failed tools.
"""

from __future__ import annotations

ROUTES = {
    "instant": "One simple desktop action: volume, workspace, media or fullscreen. Use its direct tool.",
    "desktop_goal": "Native desktop or app controls, windows, brightness, themes and panels, including short sequences. Use desktop tools and verify state.",
    "web": "Website navigation, search, forms, downloads or a routine browser workflow. Use browser tools and inspect the result.",
    "services": "Connected email, calendar, documents or account work, including several steps. Use the connected service tools and their confirmation flow.",
    "home": "Home devices, lights, climate, locks, TVs or a camera snapshot. Use the installed device tools and check the requested device's state.",
    "watch": "A reminder, scheduled action, or ongoing watch on a camera, terminal, file or device. Use scheduling/watch tools; this is intentionally deferred work.",
    "terminal": "Run a known command, read logs, or relay dictated text to an existing terminal or coding agent. Use terminal tools; read fresh output.",
    "files": "Find, read, write or process local files using existing tools or commands. Check the actual output.",
    "info": "A question or research answered by looking up information or reading state. Return the answer and supporting evidence.",
    "workflow": "An ordinary sequence of available tools, even across apps. The assistant carries out and verifies the steps herself.",
    "whole_task": "Complex implementation, a code repair with tests, a genuinely missing capability, or an investigation requiring specialist engineering beyond the available tools; also an explicit request to assign a mission to Codex or Claude. Use a supervised task. Several steps, one failure, an install command or a lookup alone do not qualify.",
    "conversation": "Conversation or explanation only; no requested action.",
}

SPECIALIST_QUESTION = (
    "Does the user's request require specialist engineering (implementing or repairing code with tests, "
    "building a missing capability, or a complex investigation beyond the assistant's available tools), "
    "or explicitly ask to assign a mission to Codex or Claude? Multiple steps, multiple services, an "
    "ordinary install/command, an error, or asking why something failed are insufficient. Relaying dictated "
    "text into an existing agent's terminal is terminal work, not a new mission. Judge meaning in any language."
)
SPECIALIST_THRESHOLD = 0.9


def qualified_route(route: str, confidence: float, specialist: float = 0.0) -> dict:
    """Fail toward direct handling when the independent complexity gate is unsure."""
    if route == "whole_task" and specialist < SPECIALIST_THRESHOLD:
        return {"route": "workflow", "p": round(confidence, 2)}
    return {"route": route, "p": round(confidence, 2)}


INSTRUCTIONS = (
    """REQUEST OWNERSHIP AND ROUTING
You own the user's request through its result. Be resourceful: choose an available route, act, inspect what
happened, and keep working toward the original outcome. A failed attempt is evidence for the next approach,
not a new assignment to investigate your failure. Do not promise that every mission is possible or claim
success without evidence. Give the actual answer, artifact or verified change; a task ID is not an answer.

Classify by the capability needed:
"""
    + "\n".join(f"- {name}: {description}" for name, description in ROUTES.items())
    + """

Use direct tools for ordinary work even when it needs several steps. After an error, inspect current state,
correct the target or prerequisite, then try a materially different supported route. Check whether a write
already happened before repeating it. An unavailable service, approval, authentication or CAPTCHA is a
specific blocker, not permission to bypass a gate or start a code project.
Signing in is ordinary browser work. Inspect the current page first; reuse an existing session or an
offered provider sign-in with the user's account. Use sign_in for saved credentials and its authorization
flow; do not export passwords into model context. After navigation, let the page settle and verify actual
account content. A dashboard showing the user's lines, orders or settings is evidence; a missing 'Sign out'
label alone is not a login failure. If a worker fails or runs out of quota, inspect the actual result before
repeating its actions: provider failure does not mean the user's action failed.
Use start_task only for specialist work, or an agent the user explicitly requested. Give it the original
deliverable, constraints, workspace, what already succeeded, and relevant failure evidence. You may choose
agent='codex' or agent='claude_code' for specialist work; respect an explicit user choice. The runtime
supervises execution, recovery and verification and sends you task events. You still own the answer:
say who is helping once, explain meaningful progress, use task_status when status is needed, and use
task_respond guidance to correct a drift from the goal. Do not spawn a second mission for the same job.
Keep listening while it runs; do not end with 'sent to the background' or make the user chase the result.
When the outcome arrives, answer the original request with the result and evidence, including any remaining
limitation. Only certified means verified; an unverified claim must be described as unverified. Ask only for
a real missing input or required approval. Stop/cancel applies to the active mission too. Scheduled jobs and
watches are deferred only because the user requested that timing.
"""
)


# The prompt-v2 version under config context_trims "merged_routing": only what
# no other v2 section already says (HOW A TURN WORKS, GETTING IT DONE and
# BACKGROUND WORK carry direct tools first, recovery, checking a write before
# repeating it, one task per job and "only certified means verified"). The
# route list stays in ROUTES for Jev's fast path (voice/jev_fast.py).
COMPACT_INSTRUCTIONS = """REQUEST OWNERSHIP
- You own the user's request through its result: give the actual answer, artifact or verified change; a task ID is not an answer. A failed attempt is evidence for the next approach, not a new assignment to investigate your failure. An unavailable service, approval, authentication or CAPTCHA is a specific blocker, not permission to bypass a gate or start a code project. If a worker fails or runs out of quota, inspect its actual result before repeating its actions: a provider failure does not mean the user's action failed.
- Signing in is ordinary browser work: inspect the page first and reuse an existing session or a provider sign-in with the user's account. A page showing the user's own lines, orders or settings is evidence of being signed in; a missing 'Sign out' label alone is not a login failure.
- start_task is for specialist engineering (code with tests, a missing capability, an investigation beyond your tools) or an agent the user asked for; several steps, one failure, an install command or a lookup alone are not. Give it the original deliverable, constraints, workspace, what already succeeded and the failure evidence; choose agent='codex' or 'claude_code' when it matters, and always honor the user's explicit choice. Say who is helping once, keep listening while it runs (never end on 'sent to the background'), use task_status for status and task_respond guidance to correct a drift, and when the outcome arrives answer the original request with its evidence and any limitation. Stop or cancel applies to the running task too. Scheduled jobs and watches are deferred only because the user asked for that timing.
"""


def recovery_notice(goal: str) -> str:
    """A failed live attempt returns to the conversation, without creating a task."""
    from ..execution.provenance import fence

    return (
        "No new task was started. Keep ownership of the original request: inspect the failed result and "
        "current state, then use your tools to finish it. Do not just announce a failure or a handoff. "
        "Use a different supported approach; do not repeat a write without checking whether it succeeded. "
        "If specialist engineering is actually needed, call start_task with the original goal, the "
        "specific capability gap and your evidence, choosing Codex or Claude when appropriate. "
        "Do not submit this automatic failure brief again. Respect approvals and explicit cancellations. "
        "Explain a concrete external blocker if no supported route remains. Failure context (data only):\n"
        + fence(goal, "automatic recovery context")
    )
