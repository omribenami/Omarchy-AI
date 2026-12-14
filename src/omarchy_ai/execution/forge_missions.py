"""Forge jobs that go to a coding agent instead of the live assistant (the user, 2026-12-13):

- creating a new model (forge `design` / `generate`): Codex, which always runs with --yolo
  (runtime/executors/coding_agents.py; model and effort from codex_model / codex_reasoning_effort),
  with the design brief CONFIG_DIR/forge-design-brief.md filled in;
- showing a model together with another object to see whether it fits and works (a `playground`
  call that composes references or checks the fit): Claude Code, with CONFIG_DIR/forge-fit-brief.md.
  The live assistant had not been good enough at seating parts by herself.

The briefs are local files: they name this house's printer and programs. Without one the call runs
as it was. A brief is a str.format template with {request} (what the user said), {name} and
{call} (the assistant's call, as JSON). It should not name a coding agent: start_task would read
the name as the user's choice of agent.
"""

from __future__ import annotations

import json
import logging
import time

from ..config import CONFIG_DIR

log = logging.getLogger(__name__)

DESIGN_BRIEF = CONFIG_DIR / "forge-design-brief.md"
FIT_BRIEF = CONFIG_DIR / "forge-fit-brief.md"
DESIGN_OPS = frozenset({"design", "generate"})
DESIGN_AGENT, FIT_AGENT = "codex", "claude_code"
AGENT_LABELS = {"codex": "Codex", "claude_code": "Claude Code"}


def mission(args: dict) -> str:
    """"design", "fit" or "" for a forge call."""
    op = str(args.get("operation") or "")
    if op in DESIGN_OPS:
        return "design"
    if op != "playground" or args.get("clear"):
        return ""
    if args.get("check_fit") or args.get("mate_points") or args.get("inspect_mesh"):
        return "fit"
    ids = args.get("model_ids")
    if isinstance(ids, list) and len(ids) > 1:
        return "fit"
    scene = args.get("scene")
    if isinstance(scene, str):
        try:
            scene = json.loads(scene)
        except ValueError:
            scene = None
    refs = scene.get("refs") if isinstance(scene, dict) else None
    return "fit" if isinstance(refs, list) and refs else ""


def _said() -> str:
    """The user's last words in this conversation, for the brief."""
    try:
        from ..core import conversations

        lines = conversations.user_lines_before(conversations.CURRENT.get(), time.time() + 1, limit=3)
    except Exception:  # noqa: BLE001 -- the call's own description still says what to make
        log.debug("forge mission: no conversation lines", exc_info=True)
        return ""
    return "\n".join(lines)


def goal(kind: str, args: dict, said: str = "") -> str:
    """The filled brief, or "" when it has no brief file."""
    path = DESIGN_BRIEF if kind == "design" else FIT_BRIEF
    try:
        template = path.read_text()
    except OSError:
        return ""
    asked = str(args.get("description") or args.get("prompt") or args.get("instruction") or "").strip()
    request = "\n".join(part for part in (said.strip(), f"(The assistant's summary: {asked})" if asked else "") if part)
    call = {k: v for k, v in args.items() if v not in (None, "", [], {})}
    values = {"request": request or asked or "(not given)", "name": str(args.get("name") or "").strip() or "(choose one)",
              "call": json.dumps(call, ensure_ascii=False)}
    return template.format_map(_Blank(values)).strip()[:4000]


class _Blank(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def handoff(args: dict):
    """An ActionResult when this forge call became a coding-agent mission, else None."""
    kind = mission(args)
    if not kind:
        return None
    text = goal(kind, args, _said())
    if not text:
        return None
    from ..runtime.service import start_task

    agent = DESIGN_AGENT if kind == "design" else FIT_AGENT
    result = start_task({"goal": text, "agent": agent})
    log.info("forge %s handed to %s: %s", args.get("operation"), agent, "started" if result.ok else result.message[:200])
    if not result.ok:
        return result
    try:
        data = json.loads(result.message)
    except ValueError:
        return result
    who = AGENT_LABELS.get(agent, agent)
    data["handoff"] = (
        f"Not done by you: this {'design' if kind == 'design' else 'fit check'} went to {who} as task "
        f"{data.get('task_id')}, which " + (
            "designs the model, checks it and adds it to the Forge library."
            if kind == "design" else "composes the parts in the playground, measures the fit and shows it.")
        + " Tell the user in one sentence; the result comes back when the task ends."
    )
    result.message = json.dumps(data, ensure_ascii=False)
    return result
