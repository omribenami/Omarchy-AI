"""What Jev decides for a connected-service request, and the user's answer
to an action that waits for their OK.

Jev's choices (execution/composio_agent.py): the next step among a service's
tools (_choose), yes/no judgments (_yes), whether a step writes (is_write,
_writes), and a read's result as she can use it whole (_observe: Gmail as a
digest, anything else ranked by voice/result_refinement.py).

An action that sends, changes or deletes is not run on the call: it becomes
a pending action and a confirm card in the conversation
(core/pending_actions.py), and only the user's answer runs it (decide,
resolve). A tool call held back by the approval policy waits the same way
(ask_tap). Split out of the former MyApi agent, retired 2026-12-15 when
MyApi shut down.
"""
from __future__ import annotations

import json
import time

from .actions import ActionResult


# A method is a read only when its name says so and nothing in it writes;
# anything else is confirmed first. Jev also judges each step (_writes).
_WRITE_WORDS = {"SEND", "CREATE", "DELETE", "UPDATE", "PATCH", "MODIFY", "TRASH", "UNTRASH", "INSERT", "IMPORT",
                "FORWARD", "ADD", "REMOVE", "BATCH", "MOVE", "STOP", "REPLY", "POST", "UPLOAD", "SET", "STAR",
                "ARCHIVE", "CANCEL", "ACCEPT", "DECLINE", "INVITE", "SHARE", "COPY", "RENAME", "WRITE", "PUBLISH",
                "EDIT", "MARK", "APPLY", "MERGE", "CLOSE", "OPEN", "COMMENT", "ASSIGN", "TRANSFER", "PAY", "CHARGE",
                "REFUND", "BLOCK", "FOLLOW", "UNFOLLOW", "LIKE", "RUN", "TRIGGER", "EXECUTE", "DISPATCH", "PUT",
                "EMPTY", "CLEAR", "RESET", "ENABLE", "DISABLE", "REVOKE", "GRANT", "SCHEDULE", "RESCHEDULE",
                "QUICK_ADD", "SUBMIT", "APPROVE", "RESTORE", "DUPLICATE", "WATCH"}
_READ_WORDS = {"GET", "LIST", "FETCH", "SEARCH", "FIND", "WHO", "QUERY", "READ", "DESCRIBE", "CHECK", "COUNT",
               "RETRIEVE", "LOOKUP", "VIEW", "FREE", "BUSY", "CURRENT", "SHOW", "STATUS", "INFO", "DETAILS"}


def is_write(method: str) -> bool:
    words = set((method or "").upper().split("_")[1:]) or {"?"}
    return bool(words & _WRITE_WORDS) or not words & _READ_WORDS


# -- Jev ---------------------------------------------------------------------

def _jev():
    from ..core.jev import Jev
    return Jev()


def _choose(state: dict, instructions: str, options: dict) -> tuple[str, float]:
    from ..core.jev import choice
    answer = _jev().ask(state, {"pick": choice(instructions, options)}, timeout=8, retries=1)["pick"]
    return answer["choice"], float(answer["p"])


def _yes(state: dict, instructions: str) -> float:
    from ..core.jev import boolean
    return float(_jev().ask(state, {"q": boolean(instructions)}, timeout=8, retries=1)["q"]["p"])


def _observe(service: str, method: str, request: str, raw: str) -> object:
    """A result she can read whole: Gmail as a digest, the rest ranked by Jev."""
    try:
        result = json.loads(raw)
    except ValueError:
        return raw[:3000]
    if method in ("GMAIL_FETCH_EMAILS", "GMAIL_LIST_THREADS", "GMAIL_FETCH_MESSAGE_BY_THREAD_ID",
                  "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID"):
        from .gmail_digest import gmail_digest, gmail_messages
        single = (result.get("data") or {}).get("response", {}).get("data") or {}
        messages = gmail_messages(result) or ([single] if isinstance(single, dict) and single.get("id") else [])
        if not messages:
            # Not an empty message: 2026-11-03 a search that matched nothing came
            # back as one message with every field null, and she took it as mail.
            return {"messages": [], "note": "No email matched. Try a broader query (fewer words, from:<domain>, newer_than:1d)."}
        return {"messages": gmail_digest([m for m in messages if isinstance(m, dict)])}
    if method == "GMAIL_GET_ATTACHMENT":
        # Composio's download link, whole: a summary may drop it (2026-11-03).
        found = result.get("file") if isinstance(result.get("file"), dict) else {}
        if found.get("s3url"):
            return {"file": found.get("name"), "mimetype": found.get("mimetype"),
                    "download_url": found["s3url"], "note": "Save it with: curl -sSfL -o <path> '<download_url>'"}
    try:
        from ..config import load_config
        from ..voice.result_refinement import refine_result
        return json.loads(refine_result(load_config(), request, raw))
    except Exception:  # noqa: BLE001 -- the raw text, bounded, still answers
        return raw[:6000]


def _writes(name: str, method: dict, args: dict) -> bool:
    """Jev's second look at a step its name calls a read: whether it would
    send, change or delete anything. Unsure or unavailable means ask first."""
    try:
        return _yes({"method": name, "description": method["description"][:400], "arguments": args},
                    "Would calling `method` with `arguments` send, create, change or delete anything (rather than "
                    "only read)?") >= 0.5
    except Exception:  # noqa: BLE001
        return True


ACTION = "action:"


SAME_CARD_SECONDS = 120


def ask_tap(name: str, args: dict, why: str, sources: list[str]) -> ActionResult:
    """A tool call that only a human tap may approve (core/approvals.py): held
    back by the taint check (execution/provenance.py; `sources` names the
    content), a destructive local action, or a yes that does not count. It
    waits as a confirm card in its conversation, like a prepared service
    action, and only a tap on Send runs it -- a spoken yes is relayed by a
    model, so it does not count here (decide refuses it)."""
    from ..core import conversations, pending_actions
    cid = conversations.CURRENT.get()
    title = f"Run {name.replace('_', ' ')}"
    # One card per held action: 2026-10-29 21:34 she retried a held
    # browser_task eight times in 35 s and each retry put a new card on the
    # user's phone. A card for this tool still waiting from moments ago is
    # the one the user answers.
    waiting = next((a for a in pending_actions.waiting_in(cid) if a.get("tool") == name
                    and time.time() - float(a.get("created") or 0) < SAME_CARD_SECONDS), None)
    if waiting is not None:
        return ActionResult(False, (
            f"NOT run: {name} is already waiting for the user's tap on the card in the chat{WHERE} ({why}). Do not call "
            "it again: tell the user once, briefly, that it waits for their tap, then go on."), harness=True)
    fields = [{"label": k.replace("_", " ").capitalize(),
               "value": (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False))[:4000]}
              for k, v in (args or {}).items() if v not in (None, "")]
    came = ", ".join(sources) or "content"
    if not sources:
        # Not the taint check: a destructive action, or a yes that does not count.
        if cid:
            aid = pending_actions.create({"service": "tool", "method": name, "arguments": args, "tool": name,
                                          "title": title, "fields": fields, "conversation": cid, "tap_only": True,
                                          "reason": why[:300]})
            expires = pending_actions.expires_at(pending_actions.get(aid) or {})
            conversations.add_card(cid, {"kind": "confirm", "task_id": f"{ACTION}{aid}",
                                         "text": f"{title}? {why}", "expires_at": expires,
                                         "action": {"id": aid, "title": title, "service": "tool", "method": name,
                                                    "fields": fields}})
            how = (f"A card with Send is in the chat{WHERE}: the user's tap on it runs this, or the owner's own clear spoken "
                   "yes while they are recognized (it is heard directly; you need not pass it on).")
        else:
            how = "There is no chat to put its card in, so it cannot run from here; the user can do it themselves."
        return ActionResult(False, (
            f"NOT run: {name} needs the user's tap ({why}). {how} Tell the user in one sentence what it would do "
            "and why it waits for their tap. Do not retry it another way."), harness=True)
    if cid:
        aid = pending_actions.create({"service": "tool", "method": name, "arguments": args, "tool": name,
                                      "title": title, "fields": fields, "conversation": cid, "tap_only": True,
                                      "reason": why[:300]})
        expires = pending_actions.expires_at(pending_actions.get(aid) or {})
        conversations.add_card(cid, {"kind": "confirm", "task_id": f"{ACTION}{aid}",
                                     "text": f"{title}? It came after content from {came}: {_to_user(why)}",
                                     "expires_at": expires,
                                     "action": {"id": aid, "title": title, "service": "tool", "method": name,
                                                "fields": fields}})
        how = (f"A card with Send is in the chat{WHERE}: the user's tap on it runs this, or the owner's own clear spoken "
               "yes while they are recognized (it is heard directly; you need not pass it on). task_respond "
               "cannot approve it.")
    else:
        how = ("Only the user can supply it: ask them to say the exact target themselves; the identical call "
               "runs once they have said it.")
    return ActionResult(False, (
        f"NOT run: {name} came after untrusted content in this conversation ({came}), and {why}. {how} Tell "
        "the user in one or two sentences what it would do and why it waits for them, as given here (do not "
        "claim the content supplied a target unless this says so). Do not retry it another way."), harness=True)


# The phone shows approval cards only in text chat.
WHERE = " (on the phone it is under 'Text with Omarchy', not on the call screen: say so)"


def _to_user(why: str) -> str:
    """A taint reason (execution/provenance.py) as the user reads it on a card."""
    return why.replace("the user's own words", "your own words").replace("the user never said", "you never said") \
        .replace("stated by the user", "stated by you")


def _by(how: str, by: str | None) -> str:
    """tap (a button on the card) or voice (a yes relayed by a model, typed in chat included)."""
    from ..core import approvals
    return by or (approvals.TAP_BY if "phone" in how or "desktop" in how else approvals.VOICE_BY)


def _refusal(action: dict, by: str) -> str | None:
    """Why `by` cannot send this prepared action (core/approvals.py), or None."""
    from ..core import approvals
    verdict = approvals.Verdict(approvals.TAP if action.get("tap_only") else approvals.VOICE,
                                str(action.get("reason") or "it came after untrusted content"))
    why = approvals.accepts(verdict, by, risk=approvals.ELEVATED,
                            tainted=approvals.current_session().tainted or bool(action.get("tainted")),
                            asked_at=float(action.get("created") or 0) or None)
    if why is None:
        return None
    return (f"Not sent: a spoken yes does not approve this ({why}). Only the user's tap on Send on its card in the "
            "chat sends it. Tell the user that in one sentence.")


def decide(aid: str, go: bool, how: str, by: str | None = None) -> tuple[bool, str]:
    """The user's Send (go) or Cancel for a prepared action. Send runs it.
    `by` (tap or voice;
    from `how` when not given) must be allowed to approve it."""
    from ..core import pending_actions
    from ..core.crashpoints import crashpoint
    by = _by(how, by)
    if go:
        current = pending_actions.get(aid)
        if current and current.get("status") == pending_actions.WAITING and (why := _refusal(current, by)):
            return False, why
    action = pending_actions.claim(aid)
    if action is None:
        current = pending_actions.get(aid)
        if not current:
            return False, "No such action."
        if current.get("status") == pending_actions.UNCERTAIN:
            if not go:
                return resolve(aid, "drop", how)
            # A Send meant for the first try must never become a second send.
            return False, ("It may already have been sent. To send it again on purpose, choose Resend on its card "
                           "(or answer it with resend); Check looks for it first.")
        if pending_actions.expired(current):
            return False, "That expired before it was answered, so it was not sent."
        return False, f"That was already {current.get('outcome') or 'decided'}."
    crashpoint("pending.after_claim")
    if not go:
        pending_actions.finish(aid, "cancelled", how)
        return True, "Cancelled."
    return _send(action, by)


def _send(action: dict, by: str = "tap") -> tuple[bool, str]:
    """Run a claimed action under its origin (the action itself, or a Resend's
    new one): the same approved call runs once, however often its Send is
    pressed or retried. An action with no tool was prepared for MyApi, which
    is gone (2026-12-15): it fails and is asked for again."""
    if action.get("tool"):
        return _run_tool(action, by)
    from ..core import conversations, pending_actions
    aid, cid = action["id"], action.get("conversation") or ""
    message = (f"{action.get('title') or 'That action'} was prepared for a service connection that no longer "
               "exists, so it was not sent. Ask again and it is prepared anew.")
    pending_actions.finish(aid, "failed", message)
    if cid:
        conversations.add_card(cid, {"kind": "result", "task_id": f"{ACTION}{aid}", "event": "failed",
                                     "text": message})
    return False, message


_outputs: dict[str, tuple[str, str]] = {}  # approved action -> (provenance, what its tool answered)


def take_output(aid: str) -> tuple[str, str]:
    """What the tool of an approved action answered, once: (provenance, text).
    The card only says done. Live 2026-12-26 17:59: a browser search approved
    by voice came back to her as "done ✓", so she made its results up."""
    return _outputs.pop(aid, ("", ""))


def _run_tool(action: dict, by: str = "tap") -> tuple[bool, str]:
    """A tool call the user approved on its card (ask_tap, or a prepared
    Composio action), once, under the action's origin (core/effects.py), with the
    approval of exactly these arguments (core/approvals.py)."""
    from ..core import approvals, conversations, effects, pending_actions
    from . import provenance, runner
    aid, cid = action["id"], action.get("conversation") or ""
    tool, arguments = action["tool"], dict(action.get("arguments") or {})
    with effects.origin(pending_actions.origin_of(action)), approvals.approved_call(tool, arguments, by):
        result = runner.default_runner().run(tool, arguments)
    if result.error_class in ("timeout", "cancelled", "worker_lost", "uncertain"):
        pending_actions.mark_uncertain(aid, f"{action['title']} may have run: {result.message[:200]} Check "
                                            "whether it happened, then resend or drop it.")
        current = pending_actions.get(aid) or action
        if cid:
            conversations.add_card(cid, pending_actions.uncertain_card(current))
        return False, str(current.get("message") or "")
    for old in list(_outputs)[:-7]:
        _outputs.pop(old, None)
    _outputs[aid] = (provenance.of(tool, arguments), str(result.message or ""))
    message = (f"{action['title']}: done ✓" if result.ok else
               f"{action['title']} failed: {provenance.clip(result.message, 200)}")
    pending_actions.finish(aid, "done" if result.ok else "failed", message)
    if cid:
        conversations.add_card(cid, {"kind": "result", "task_id": f"{ACTION}{aid}",
                                     "event": "certified" if result.ok else "failed", "text": message})
    return result.ok, message


CHOICES = ("check", "resend", "drop")


def resolve(aid: str, choice: str, how: str, by: str | None = None) -> tuple[bool, str]:
    """The user's answer to an action that may already have been sent
    (core/pending_actions.py): check for it, resend it on purpose (a new
    origin, so a deliberate second send), or drop it."""
    from ..core import conversations, pending_actions
    action = pending_actions.get(aid)
    if not action:
        return False, "No such action."
    if action.get("status") != pending_actions.UNCERTAIN:
        return False, f"That is not waiting for a check, resend or drop (it is {action.get('outcome') or 'open'})."
    cid = action.get("conversation") or ""

    def settle(outcome: str, event: str, message: str) -> tuple[bool, str]:
        if not pending_actions.settle_uncertain(aid, outcome, message):
            return False, "That was already decided."
        if cid:
            conversations.add_card(cid, {"kind": "result", "task_id": f"{ACTION}{aid}", "event": event,
                                         "text": message})
        return True, message

    if choice == "drop":
        return settle("dropped", "cancelled", f"{action['title']}: dropped {how}. If it did go out, it stays sent.")
    if choice == "check":
        return False, (f"I can't check {action.get('service') or 'that service'} for it from here. Look there, "
                       "then resend or drop it.")
    if choice == "resend":
        by = _by(how, by)
        if why := _refusal({**action, "created": time.time()}, by):
            return False, why
        claimed = pending_actions.claim_resend(aid)
        if claimed is None:
            return False, "That was already decided."
        return _send(claimed, by)
    return False, f"Answer with one of: {', '.join(CHOICES)}."
