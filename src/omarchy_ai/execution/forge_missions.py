"""Route Forge designs, revisions and assembly checks through configured Codex missions.

Local briefs describe the printer and tools. Without a brief Forge handles the call directly.
"""

from __future__ import annotations

import json
import logging
import time

from ..config import CONFIG_DIR

log = logging.getLogger(__name__)

DESIGN_BRIEF = CONFIG_DIR / "forge-design-brief.md"
FIT_BRIEF = CONFIG_DIR / "forge-fit-brief.md"
DESIGN_OPS = frozenset({"design", "generate", "edit_design"})
MAX_GOAL = 4000


def mission(args: dict) -> str:
    """Classify design and fit calls that need a mission."""
    op = str(args.get("operation") or "")
    if args.get("operation") == "edit_design" and not all(
        str(args.get(key) or "").strip() for key in ("model_id", "instruction")
    ):
        return ""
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

        lines = conversations.user_lines_before(
            conversations.CURRENT.get(), time.time() + 1, limit=16, window=12 * 3600
        )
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
    asked = str(
        (
            args.get("instruction")
            if args.get("operation") == "edit_design"
            else args.get("description")
            or args.get("prompt")
            or args.get("instruction")
        )
        or ""
    ).strip()
    call = {k: v for k, v in args.items() if v not in (None, "", [], {})}
    values = _Blank(
        name=str(args.get("name") or "").strip() or "(choose one)",
        call=json.dumps(call, ensure_ascii=False),
    )
    revision = ""
    if args.get("operation") == "edit_design":
        revision = (
            f"REVISION of Forge model {args.get('model_id')}. Inspect the original, "
            "preserve unchanged interfaces and save a separate version.\n"
        )
    summary = f"(The assistant's summary: {asked})" if asked else ""

    def render(history: str) -> str:
        values["request"] = "\n".join(filter(None, (history, summary))) or "(not given)"
        return revision + template.format_map(values).strip()

    # Reserve the complete tool request and verification instructions before adding history.
    history = said.strip()
    while len(text := render(history)) > MAX_GOAL:
        if not history:
            raise ValueError(
                "Forge brief and request exceed 4000 characters. Shorten the request or brief."
            )
        lines = history.splitlines()
        if len(lines) > 2:
            del lines[1]  # retain the original spec and latest corrections
            history = "\n".join(lines)
        else:
            history = history[len(text) - MAX_GOAL :]
    return text


class _Blank(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def handoff(args: dict):
    """An ActionResult when this forge call became a coding-agent mission, else None."""
    kind = mission(args)
    if not kind:
        return None
    try:
        text = goal(kind, args, _said())
    except ValueError as exc:
        from .actions import ActionResult

        return ActionResult(False, str(exc))
    if not text:
        return None
    from ..runtime.service import start_task

    result = start_task({"goal": text, "agent": "codex"}, forge_mission=True)
    log.info(
        "forge %s handed to %s: %s",
        args.get("operation"),
        "codex",
        "started" if result.ok else result.message[:200],
    )
    if not result.ok:
        return result
    try:
        data = json.loads(result.message)
    except ValueError:
        return result
    if (
        not isinstance(data, dict)
        or not data.get("task_id")
        or data.get("answered")
        or data.get("existing")
    ):
        return result
    data["handoff"] = (
        f"Not done by you: this {'design' if kind == 'design' else 'fit check'} went to Codex as task "
        f"{data.get('task_id')}, which "
        + (
            "designs the model, checks it and adds it to the Forge library."
            if kind == "design"
            else "composes the parts in the playground, measures the fit and shows it."
        )
        + " Tell the user in one sentence; the result comes back when the task ends."
    )
    result.message = json.dumps(data, ensure_ascii=False)
    return result
