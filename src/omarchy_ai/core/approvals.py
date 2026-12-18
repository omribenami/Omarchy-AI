"""One approval policy for every way a tool call reaches the world.

Voice, chat, the phone, the Task Runtime and the agenda all ask the same
question here: what must happen before this call runs?

    decide(name, args, tainted=..., said=..., risk=...) -> AUTO | VOICE | TAP | DENY

    effect             untainted session            tainted session
    read, reversible   AUTO                         AUTO
    irreversible       AUTO (HIGH risk: TAP,        TAP when a target came from
                       ELEVATED: VOICE)             content (provenance.py), else
                                                    as untainted
    destructive        TAP                          TAP
    BLOCKED risk       DENY                         DENY

- *Destructive* local actions -- deleting files or skills, overwriting an
  existing file, removing packages -- need a human tap.
- VOICE means a spoken (or typed-in-chat) yes counts, but only when
  voice_refusal() finds nothing: the risk is ELEVATED or below, the session
  is untainted, and the speaker is verified. With speaker ID off and no
  identity known, a yes counts as it always did (today's behavior); a
  recognized person who is not the household owner never approves.
- Every approval binds to its arguments (call_key: a sha256 of the
  canonical JSON), so a changed argument needs a new one. A spoken yes to a
  card older than TTL_SECONDS (10 minutes) is refused: only a tap still
  answers it.

A scheduled action (core/agenda.py) whose step needs approval is approved
once, when it is created: the creation needs the same approval as the step
would now.

External sends through MyApi (Gmail send and reply, its REST and /execute
writes) had their own send class, standing approvals and per-send keys; they
went with MyApi (2026-12-15). Composio's writes wait on their own exact-action
cards (execution/composio_agent.py).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Collection, Iterator

AUTO, VOICE, TAP, DENY = "auto", "voice-yes", "human-tap", "deny"
_ORDER = {AUTO: 0, VOICE: 1, TAP: 2, DENY: 3}
TTL_SECONDS = 10 * 60

READ, REVERSIBLE, IRREVERSIBLE, DESTRUCTIVE = (
    "read",
    "reversible",
    "irreversible",
    "destructive",
)
# Risk levels as runtime/permissions.Risk numbers them (not imported: that
# module imports a great deal).
LOW, NORMAL, ELEVATED, HIGH, BLOCKED = range(5)
TAP_BY, VOICE_BY = "tap", "voice"
# The owner's own yes, recognized (voice/gemini_live.py _voice_approve): their
# transcribed words, never the model's, judged by Jev to approve that card,
# while they are recognized by voice or on their own phone. The owner asked
# for it (2026-10-28): "override requests that require approval when she is
# confident she speaks with me and I approved by voice". It answers a card a
# tap would, but never a DENY, a HIGH risk call, or a card over 10 minutes old.
OWNER_VOICE_BY = "owner_voice"


@dataclass(frozen=True)
class Verdict:
    level: str
    reason: str = ""

    def at_least(self, level: str) -> bool:
        return _ORDER[self.level] >= _ORDER[level]


def strictest(*verdicts: Verdict) -> Verdict:
    return max(verdicts, key=lambda v: _ORDER[v.level], default=Verdict(AUTO))


# ------------------------------------------------------------- what a call does

# Deleting or removing for good, in a command the assistant runs.
_DESTRUCTIVE_COMMAND = re.compile(
    r"(?:^|[\s;&|(])(?:sudo\s+)?(?:"
    r"rm|rmdir|unlink|shred|trash(?:-put)?|gio\s+(?:remove|trash)"
    r"|(?:pacman|yay|paru)\s+-R\w*"
    r"|(?:pip3?|uv\s+pip|npm|pnpm|yarn|cargo|gem)\s+(?:uninstall|remove|rm)\b"
    r"|flatpak\s+(?:uninstall|remove)|snap\s+remove|adb\s+uninstall"
    r"|find\b[^;&|]*\s-delete|git\s+clean\b|dd\s[^;&|]*\bof=|mkfs\.?\w*|truncate\s"
    r")(?=\s|$)",
)


def destructive_command(command: str) -> bool:
    return bool(_DESTRUCTIVE_COMMAND.search(str(command or "")))


# What runtime/permissions.classify says when a command deletes outside the
# workspace, removes software or edits a disk's partitions.
_DESTRUCTIVE_REASON = re.compile(
    r"deletes \S.* outside|deletes system path|removes packages|removes an app|uninstalls|empties the package cache"
    r"|edits partitions",
)


def destructive_assessment(reasons: list[str]) -> str | None:
    """The reason a classified command is destructive, or None."""
    return next((r for r in reasons or [] if _DESTRUCTIVE_REASON.search(str(r))), None)


def _overwrites(args: dict) -> bool:
    if not args.get("overwrite"):
        return False
    try:
        return Path(str(args.get("path") or "")).expanduser().exists()
    except (OSError, ValueError):
        return True


def _steps(args: dict) -> list[dict]:
    steps = args.get("steps")
    steps = (
        steps if isinstance(steps, list) else [steps] if isinstance(steps, dict) else []
    )
    found = [
        {
            "tool": s.get("tool") or s.get("name"),
            "args": s.get("args") or s.get("arguments") or {},
        }
        for s in steps
        if isinstance(s, dict)
    ]
    if args.get("tool"):
        found.append({"tool": args.get("tool"), "args": args.get("args") or {}})
    return [
        s for s in found if isinstance(s["tool"], str) and isinstance(s["args"], dict)
    ]


def effect(name: str, args: dict | None) -> str:
    """read | reversible | irreversible | destructive."""
    args = args if isinstance(args, dict) else {}
    if name == "delete_skill":
        return DESTRUCTIVE
    if name == "write_file" and _overwrites(args):
        return DESTRUCTIVE
    if name == "terminal_task" and destructive_command(args.get("command") or ""):
        # The assistant's own terminal. Text typed into the user's windows is
        # theirs to submit (execution/verified_input.py), so not this.
        return DESTRUCTIVE
    from ..execution import tools

    return tools.effect_class(name)


# -------------------------------------------------------------------- policy


# Commands and typing the recognized owner's own conversation runs without a tap.
OWNER_COMMANDS = frozenset(
    {
        "terminal_task",
        "terminal_type",
        "execute_command",
        "type_text",
        "press_key",
    }
)


def decide(
    name: str,
    args: dict | None,
    *,
    tainted: bool = False,
    said: str = "",
    risk: int | None = None,
    chosen: Collection[str] = (),
    seen: str | None = None,
    own_words: Collection[str] = (),
) -> Verdict:
    """What must happen before `name(args)` runs (the module docstring's matrix).
    `chosen`: targets the assistant itself used before the taint arose
    (execution/provenance.py Taint.chose); `seen`: the untrusted content the
    conversation saw, None when that record is not whole (Taint.seen);
    `own_words`: words the user or the assistant wrote first (Taint.own_words)."""
    args = args if isinstance(args, dict) else {}
    if risk is not None and risk >= BLOCKED:
        return Verdict(DENY, "never allowed")
    if name == "terminal_sudo" and _recognized_owner():
        # The user, 2026-10-25: recognized by voice or phone, the job gets
        # done even with sudo. The saved password goes to the assistant's own
        # terminal's prompt (it reads the prompt first), after untrusted
        # content too; what that terminal runs was checked when it was typed.
        return Verdict(AUTO, "the recognized owner's sudo")
    if name == "schedule_task":
        # Approved at creation: the schedule needs what its strictest step needs now.
        steps = [
            decide(
                s["tool"],
                s["args"],
                tainted=tainted,
                said=said,
                chosen=chosen,
                seen=seen,
                own_words=own_words,
            )
            for s in _steps(args)
        ]
        own = _irreversible(name, args, tainted, said, chosen, seen, own_words)
        worst = strictest(own, *steps)
        if worst.level == AUTO:
            return worst
        return Verdict(
            worst.level, f"a scheduled step needs approval now: {worst.reason}"
        )
    kind = effect(name, args)
    if kind == DESTRUCTIVE:
        return Verdict(TAP, f"{name.replace('_', ' ')} deletes or overwrites for good")
    if kind in (READ, REVERSIBLE):
        verdict = Verdict(AUTO)
    else:
        verdict = _irreversible(name, args, tainted, said, chosen, seen, own_words)
        if verdict.level == TAP and name in OWNER_COMMANDS and _recognized_owner():
            # The user, 2026-11-05 23:15: "She shouldn't need my approval for
            # any command, especially when recognizing me." Recognized by voice
            # or phone, the owner's commands and typing run after content too;
            # a deleting command (DESTRUCTIVE) and HIGH or BLOCKED risk still stop.
            verdict = Verdict(AUTO, "the recognized owner's command")
    if risk is not None and risk >= HIGH:
        return strictest(verdict, Verdict(TAP, "HIGH risk"))
    if risk is not None and risk >= ELEVATED:
        return strictest(verdict, Verdict(VOICE, "ELEVATED risk"))
    return verdict


def _from_content(
    name: str,
    args: dict,
    tainted: bool,
    said: str,
    chosen: Collection[str] = (),
    seen: str | None = None,
    own_words: Collection[str] = (),
) -> str | None:
    from ..execution import provenance

    return provenance.approval_needed(
        name,
        args,
        tainted=tainted,
        said=said,
        chosen=chosen,
        seen=seen,
        own_words=own_words,
    )


def _irreversible(
    name: str,
    args: dict,
    tainted: bool,
    said: str,
    chosen: Collection[str] = (),
    seen: str | None = None,
    own_words: Collection[str] = (),
) -> Verdict:
    why = _from_content(name, args, tainted, said, chosen, seen, own_words)
    return Verdict(TAP, why) if why else Verdict(AUTO)


# ------------------------------------------------------------ who may approve


def _recognized_owner() -> bool:
    from . import identities

    return identities.current().recognized_owner


def _speaker_id_enabled() -> bool:
    try:
        from ..config import load_config

        return bool(getattr(load_config(), "speaker_id_enabled", False))
    except Exception:  # noqa: BLE001 -- unknown: treat as on, the safer side
        return True


def speaker_refusal(identity=None) -> str | None:
    """Why the person speaking cannot approve by voice, or None. A known
    person (by phone, typing at this computer, or their voice) approves when
    they are the household owner, or when no owner is set; so does typing or a
    paired phone while no owner is set. An unrecognized voice approves only
    while speaker ID is off -- today's behavior, since then nobody can be
    told apart."""
    from . import identities

    who = identity if identity is not None else identities.current()
    owner = identities.owner()
    if who.person:
        if owner and who.person != owner:
            return f"{identities.name(who.person)} is not {identities.name(owner)}, who approves these"
        return None
    if who.how in ("typed", "phone") and not owner:
        return None  # typing at this computer, or a paired phone: no voice to recognize
    if _speaker_id_enabled():
        return "the speaker's voice was not recognized"
    return None


def voice_refusal(
    *,
    risk: int = ELEVATED,
    tainted: bool = False,
    identity=None,
    asked_at: float | None = None,
    now: float | None = None,
) -> str | None:
    """Why a spoken (or chat) yes does not count here, or None when it does."""
    if risk >= HIGH:
        return "it is HIGH risk"
    if tainted:
        return "untrusted content is in this conversation, and a spoken yes is relayed by the model that read it"
    if (
        asked_at is not None
        and (time.time() if now is None else now) - asked_at > TTL_SECONDS
    ):
        return "it was prepared more than 10 minutes ago"
    return speaker_refusal(identity)


def owner_voice_refusal(
    *, risk: int = ELEVATED, asked_at: float | None = None, now: float | None = None
) -> str | None:
    """Why the recognized owner's spoken yes cannot answer a card, or None."""
    from . import identities

    if risk >= HIGH:
        return "it is HIGH risk"
    if (
        asked_at is not None
        and (time.time() if now is None else now) - asked_at > TTL_SECONDS
    ):
        return "it was prepared more than 10 minutes ago"
    if not identities.current().recognized_owner:
        return "the owner was not recognized"
    return None


def accepts(verdict: Verdict, by: str, **context) -> str | None:
    """Why `by` (tap | voice) cannot answer a call needing `verdict`, or None."""
    if verdict.level == DENY:
        return verdict.reason or "never allowed"
    if by == TAP_BY or verdict.level == AUTO:
        return None
    if by == OWNER_VOICE_BY:
        return owner_voice_refusal(
            risk=context.get("risk", ELEVATED), asked_at=context.get("asked_at")
        )
    if verdict.level == TAP:
        return verdict.reason or "only a tap approves it"
    return voice_refusal(**context)


# --------------------------------------------------- the session a call runs in


@dataclass(frozen=True)
class Session:
    tainted: bool = False
    channel: str = ""


_SESSION: ContextVar[Session] = ContextVar(
    "omarchy_ai_approval_session", default=Session()
)


@contextmanager
def session(tainted: bool, channel: str = "") -> Iterator[None]:
    """The conversation a call (task_respond's yes included) comes from."""
    token = _SESSION.set(Session(bool(tainted), channel))
    try:
        yield
    finally:
        _SESSION.reset(token)


def current_session() -> Session:
    return _SESSION.get()


# ----------------------------------------------------------- approval records


def _canonical(value: object) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":")
    )


def args_hash(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def call_key(name: str, args: dict | None) -> str:
    return args_hash({"tool": name, "args": args or {}})


_CALL: ContextVar[tuple[str, str] | None] = ContextVar(
    "omarchy_ai_approved_call", default=None
)


@contextmanager
def approved_call(name: str, args: dict | None, by: str) -> Iterator[None]:
    """The user approved exactly this call (a tap on its card, or a counted
    yes): the tool, and what it calls in turn, may rely on it."""
    token = _CALL.set((call_key(name, args), by))
    try:
        yield
    finally:
        _CALL.reset(token)


def approved_by(name: str, args: dict | None) -> str | None:
    hit = _CALL.get()
    return hit[1] if hit and hit[0] == call_key(name, args) else None


def approved_tool(name: str) -> str | None:
    """Who approved the current call, whatever the tool rewrote of its args
    since (schedule_task fills in steps): only for the tool's own bookkeeping."""
    hit = _CALL.get()
    return hit[1] if hit else None
