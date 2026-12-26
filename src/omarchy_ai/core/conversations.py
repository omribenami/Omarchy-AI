"""Every talk with Omarchy, kept so the phone can list it, reopen it and go on.

The user, 2026-09-30: "keep talks in a sub menu of the text screen, like the
AI chats of ChatGPT/Claude/Grok ... approvals pop inside the relevant chat ...
the voice talks should also appear there ... the chat name set by the AI."

A conversation is one file under STATE_DIR/conversations: its lines (what the
user said or typed, what she answered) and cards for the tasks started in it
(an approval, a question, a result). Calls write into it as they happen: the
session's transcript list is a Transcript, whose appends land here. A call
that continues a conversation gives the model its rolling summary and its
last lines first (core/summarize.py session_context()); the summary is
refreshed on a worker thread as the talk grows.
The title comes from the Gateway model once there is something to name, and
again as the talk grows.

A task knows its conversation (Task.conversation, from CURRENT while a call's
tool runs), so its approvals, questions and results come back to the chat it
started in, and so do the phone notifications about it (for_notification).
"""
from __future__ import annotations

from collections import OrderedDict
import contextvars
import json
import logging
import os
import re
from pathlib import Path
import secrets
import shutil
import threading
import time

from ..config import STATE_DIR
from . import statefile

log = logging.getLogger(__name__)

DIR = STATE_DIR / "conversations"
ATTACHMENTS_DIR = STATE_DIR / "conversation_attachments"
MAX_LINES = 2000
MAX_LIST = 100
CONTEXT_CHARS = 8000
DESKTOP_GAP = 15 * 60      # a desktop voice session this soon after the last one continues it
TITLE_AFTER = (2, 12, 40)  # (re)name at these line counts
_SAVE_EVERY = 1.0
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_ATTACHMENTS_PER_TURN = 6
MAX_NAME_BYTES = 230

# The conversation of the call whose tool is running (asyncio.to_thread copies it).
CURRENT: contextvars.ContextVar[str] = contextvars.ContextVar("omarchy_conversation", default="")

_lock = threading.RLock()
_cache: dict[str, dict] = {}
_dirty: dict[str, float] = {}
_notified: OrderedDict[str, str] = OrderedDict()  # notification title -> conversation id


def _path(cid: str) -> Path:
    return DIR / f"{cid}.json"


def _dir_locked():
    """One cross-process lock for every conversation file (core/statefile.py):
    a lock file per talk would outlive the talk it guards."""
    return statefile.locked(DIR)


def _valid(cid) -> bool:
    return isinstance(cid, str) and 8 <= len(cid) <= 40 and cid.replace("-", "").isalnum()


def _load(cid: str) -> dict | None:
    if not _valid(cid):
        return None
    with _lock:
        if cid in _cache:
            return _cache[cid]
        # A file that does not parse is kept aside as <id>.json.corrupt-<ts>.
        data = statefile.read_json(_path(cid), {}, expect=dict, lock=DIR)
        if not data:
            return None
        _cache[cid] = data
        return data


def _save(conv: dict, force: bool = False) -> None:
    with _lock:
        now = time.time()
        if not force and now - _dirty.get(conv["id"], 0) < _SAVE_EVERY:
            conv["_unsaved"] = True  # written by the next save or flush()
            return
        conv.pop("_unsaved", None)
        _dirty[conv["id"]] = now
        with _dir_locked():
            statefile.atomic_write_text(_path(conv["id"]), json.dumps(conv, ensure_ascii=False))


def flush(cid: str | None = None) -> None:
    with _lock:
        for conv in list(_cache.values()):
            if (cid is None or conv["id"] == cid) and conv.get("_unsaved"):
                _save(conv, force=True)


def create(source: str, device: str | None = None) -> str:
    cid = time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
    now = time.time()
    conv = {"id": cid, "title": "", "source": source, "created": now, "updated": now, "lines": [], "titled_at": 0}
    if device:
        conv["device"] = device  # which speaker: what is asked there is said there (core/agenda.py)
    with _lock:
        _cache[cid] = conv
        _save(conv, force=True)
    return cid


def fork(cid, source: str = "phone-text") -> str | None:
    """A new chat that goes on from an old one (the user, 2026-12-17: return
    to an old discussion in a fresh chat). It starts with no lines; `from`
    names the old one, whose context a session opening it gets first
    (core/summarize.py session_context(), context()). None if `cid` is unknown."""
    with _lock:
        old = _load(cid)
        if old is None:
            return None
        title = str(old.get("title") or "").strip()
    new = create(source)
    with _lock:
        conv = _load(new)
        conv["from"] = cid
        if title:
            conv["title"] = f"{title} (cont.)"
        _save(conv, force=True)
    return new


def origin(cid) -> str:
    """The chat a forked chat goes on from (fork()); "" for any other."""
    conv = _load(cid) if cid else None
    found = str((conv or {}).get("from") or "")
    return found if found != cid and exists(found) else ""


def exists(cid) -> bool:
    return _load(cid) is not None


def continue_or_create(cid, source: str) -> str:
    """The call's conversation: the one the phone named, or a new one."""
    if exists(cid):
        _held_on(cid, source)
        return cid
    return create(source)


def _held_on(cid: str, source: str) -> None:
    """A conversation went on from another place (one begun at a speaker,
    picked up on the phone): source() says where it is held now, so what a
    task asks or says goes there, not to the speaker it began at (live
    2026-11-04: a Concur question woke the bedroom speaker at night)."""
    with _lock:
        conv = _load(cid)
        if conv is None or (conv.get("held_on") or conv["source"]) == source:
            return
        if source == conv["source"]:
            conv.pop("held_on", None)
        else:
            conv["held_on"] = source
        _save(conv, force=True)


def desktop(source: str = "desktop-voice", device: str | None = None) -> str:
    """Desktop voice sessions come one wake word at a time: one soon after the
    last goes on in its conversation instead of starting a new chat. The same
    for a voice satellite (source "satellite"), per speaker (`device`)."""
    latest = next((c for c in _summaries(empty=True) if c["source"] == source
                   and (device is None or c.get("device") == device)), None)
    if latest and time.time() - latest["updated"] < DESKTOP_GAP:
        _held_on(latest["id"], source)
        return latest["id"]
    return create(source, device)


_SENTENCE_END = re.compile(r"[.!?…:]$")
_WORD_START = re.compile(r"[^\W\d_]")


def add_line(cid: str, role: str, text: str, attachments: list[dict] | None = None, *,
             separate: bool = False) -> None:
    """A piece of what was said. Pieces of one side's turn join one line
    (`separate`: this one is a line of its own, as a file link is)."""
    text = str(text or "")
    attachments = [dict(item) for item in (attachments or []) if isinstance(item, dict)]
    if not text and not attachments:
        return
    role = "user" if role == "user" else "assistant"
    with _lock:
        conv = _load(cid)
        if conv is None:
            return
        lines = conv["lines"]
        now = time.time()
        if lines and lines[-1].get("role") == role and not attachments and not separate:
            # A new sentence of hers starts after the last one ended: "על זה!"
            # then "המחשב נעול." read "על זה!המחשב נעול." (2026-10-29).
            gap = " " if _SENTENCE_END.search(lines[-1]["text"]) and _WORD_START.match(text) else ""
            lines[-1]["text"] += gap + text
        else:
            line = {"role": role, "text": text, "at": now}
            if attachments:
                line["attachments"] = attachments[:MAX_ATTACHMENTS_PER_TURN]
            lines.append(line)
            del lines[:-MAX_LINES]
        # Passwords never land here, as in the session history: the whole
        # line, since a spoken one comes split across fragments.
        lines[-1]["text"] = _redact(lines[-1]["text"], role == "user")
        conv["updated"] = now
        _save(conv)
    if role == "assistant":
        _maybe_title(cid)
    _maybe_summarize(cid)


def _maybe_summarize(cid: str) -> None:
    """A long talk refreshes its rolling summary on a worker thread
    (core/summarize.py); this only checks whether one is due."""
    try:
        from . import summarize
        summarize.maybe_refresh(cid)
    except Exception:  # noqa: BLE001 -- a summary is never worth a lost line
        log.debug("conversation summary not scheduled", exc_info=True)


def _redact(text: str, speech: bool) -> str:
    try:
        from ..execution.passwords import redact
        return redact(text, speech=speech)
    except Exception:  # noqa: BLE001 -- keyring trouble must not lose the line
        return text


def add_card(cid: str, card: dict) -> None:
    with _lock:
        conv = _load(cid)
        if conv is None:
            return
        conv["lines"].append({"role": "card", "at": time.time(), **card})
        del conv["lines"][:-MAX_LINES]
        conv["updated"] = time.time()
        _save(conv, force=True)


# A note is a small aside in a talk (a skill was saved or updated), shown
# smaller and greyed out, never as something said. Views that keep their own
# log (the desktop text chat has no conversation of its own) listen here.
NOTE_LISTENERS: list = []


def add_note(cid: str, text: str) -> None:
    """`cid` may be "" for a talk with no saved conversation (desktop text chat)."""
    text = " ".join(str(text or "").split())[:300]
    if not text:
        return
    if cid:
        add_card(cid, {"kind": "note", "text": text})
    for listener in list(NOTE_LISTENERS):
        try:
            listener(cid, text)
        except Exception:  # noqa: BLE001 -- a view that is gone must not lose the note for the others
            log.debug("note listener failed", exc_info=True)


def _safe_name(name: str) -> str:
    name = Path(str(name or "file").replace("\0", "")).name.strip()[:180]
    # The disk's limit is 255 bytes with the id before the name, and a letter
    # outside ASCII takes two or more: cut the stem, keep the file type.
    kind = Path(name).suffix
    kind = kind if len(kind.encode()) <= 20 else ""
    stem = name.removesuffix(kind).encode()[:MAX_NAME_BYTES - len(kind.encode())].decode(errors="ignore")
    return stem + kind or "file"


def store_attachment(cid: str, name: str, mime: str, body: bytes, *, role: str | None = None,
                     text: str = "", untrusted: bool = False) -> dict:
    """Keep one chat attachment under its conversation and return public metadata."""
    if not exists(cid):
        raise KeyError("no such conversation")
    if not body:
        raise ValueError("file is empty")
    if len(body) > MAX_ATTACHMENT_BYTES:
        raise ValueError("file is larger than 20 MB")
    clean = _safe_name(name)
    aid = secrets.token_hex(12)
    folder = ATTACHMENTS_DIR / cid
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / f"{aid}-{clean}"
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(body)
    mime = str(mime or "application/octet-stream")[:120]
    if not re.fullmatch(r"[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+", mime):
        mime = "application/octet-stream"
    meta = {"id": aid, "name": clean, "mime": mime,
            "size": len(body), "url": f"/api/conversations/{cid}/attachments/{aid}", "path": str(target)}
    if untrusted:
        meta["untrusted"] = True  # made from outside content (a page, a mail, command output)
    with _lock:
        conv = _load(cid)
        if conv is None:
            target.unlink(missing_ok=True)
            raise KeyError("no such conversation")
        conv.setdefault("attachments", []).append(meta)
        _save(conv, force=True)
    if role:
        add_line(cid, role, text, [meta])
    return meta


def share_file(cid: str, path: str, label: str = "") -> dict:
    """Copy a file explicitly selected by the assistant into a phone chat."""
    from ..config import load_config
    from ..execution.files import resolve_path
    source = resolve_path(path, load_config(), must_exist=True)
    if not source.is_file():
        raise ValueError("file does not exist")
    if source.stat().st_size > MAX_ATTACHMENT_BYTES:
        raise ValueError("file is larger than 20 MB")
    import mimetypes
    meta = store_attachment(cid, source.name, mimetypes.guess_type(source.name)[0] or "application/octet-stream",
                            source.read_bytes(), role="assistant", text=label.strip() or source.name)
    return meta


def deliver_file(cid: str, meta: dict, label: str = "") -> dict:
    """A file the assistant made (core/outputs.py describe()) into a chat:
    copied in as an attachment when `meta["inline"]`, else a line naming
    its desktop path (an unknown type or one over 20 MB is never inlined)."""
    if not exists(cid):
        raise KeyError("no such conversation")
    untrusted = bool(meta.get("untrusted"))
    # No caption: the attachment alone, not a reply whose whole text is the
    # file's name ("shabbat_end_hebrew.txt", 2026-11-13).
    text = label.strip()
    if meta.get("inline"):
        source = Path(str(meta["path"]))
        return store_attachment(cid, source.name, str(meta.get("mime") or ""), source.read_bytes(),
                                role="assistant", text=text, untrusted=untrusted)
    from .outputs import human_size
    note = (f"{text}\n" if text else "") + (f"File on the desktop: {meta.get('path')} ({meta.get('mime')}, "
                                            f"{human_size(int(meta.get('size') or 0))})")
    if untrusted:
        note += " [untrusted content]"
    add_line(cid, "assistant", note, separate=True)
    return {"name": meta.get("name"), "path": meta.get("path"), "link": True}


def attachment(cid: str, aid: str) -> tuple[Path, dict] | None:
    conv = _load(cid)
    if conv is None or not isinstance(aid, str):
        return None
    known = list(conv.get("attachments", []))
    known.extend(meta for line in conv.get("lines", []) for meta in line.get("attachments", []))
    for meta in known:
        if meta.get("id") == aid:
            path = ATTACHMENTS_DIR / cid / f"{aid}-{_safe_name(meta.get('name', 'file'))}"
            return (path, dict(meta)) if path.is_file() else None
    return None


def delete(cid) -> bool:
    with _lock:
        if _load(cid) is None:
            return False
        _cache.pop(cid, None)
        try:
            with _dir_locked():
                _path(cid).unlink()
        except OSError:
            return False
        shutil.rmtree(ATTACHMENTS_DIR / cid, ignore_errors=True)
        return True


def render_line(line: dict) -> str:
    """One line of a conversation as the model reads it ("User: ...", "[Task t1 approval] ...")."""
    attached = ", ".join(
        f"{item.get('name')} ({item.get('mime')}; desktop path {item.get('path')}"
        f"{'; untrusted content' if item.get('untrusted') else ''})"
        for item in line.get("attachments", []) if isinstance(item, dict)
    )
    if line.get("role") == "card" and line.get("kind") == "note":
        return f"[Note] {line.get('text', '')}"
    if line.get("role") == "card":
        return f"[Task {line.get('task_id')} {line.get('kind')}] {line.get('text') or line.get('question', '')}"
    text = str(line.get("text", "")).strip()
    if attached:
        text = f"{text} [Attachments: {attached}]".lstrip()
    return f"{'User' if line.get('role') == 'user' else 'Omarchy'}: {text}"


def context(cid: str) -> str:
    """The conversation so far, verbatim (its last CONTEXT_CHARS). A call
    that continues a conversation gets core/summarize.py session_context()
    instead: the rolling summary and the last turns."""
    return _context(cid, 0)


def _context(cid: str, depth: int) -> str:
    conv = _load(cid)
    if not conv:
        return ""
    text = "\n".join(render_line(line) for line in conv["lines"])
    earlier = origin(cid) if depth < 3 and len(text) < CONTEXT_CHARS else ""
    if earlier and (before := _context(earlier, depth + 1)):
        # A forked chat (fork()): the chat it goes on from first, then its own lines.
        title = " ".join(str((_load(earlier) or {}).get("title") or "untitled").split())[:60]
        text = (f'[Earlier chat "{title}" that this chat continues]\n{before}'
                + (f"\n[This chat]\n{text}" if text else ""))
    return text[-CONTEXT_CHARS:]


def user_lines_before(cid, before: float, limit: int = 4, window: float = 1800.0) -> list[str]:
    """The user's last lines in this conversation from before `before` (and
    within `window` seconds of it), oldest first."""
    if not _valid(cid):
        return []
    with _lock:
        conv = _load(cid)
    lines = [str(line.get("text") or "") for line in (conv or {}).get("lines", [])
             if line.get("role") == "user" and before - window <= float(line.get("at") or 0) < before]
    return [" ".join(text.split()) for text in lines if text.strip()][-limit:]


def assistant_line_before(cid, before: float, window: float = 1800.0) -> str:
    """What she said last in this conversation before `before` (within
    `window` seconds of it), or ""."""
    if not _valid(cid):
        return ""
    with _lock:
        conv = _load(cid)
    lines = [str(line.get("text") or "") for line in (conv or {}).get("lines", [])
             if line.get("role") == "assistant" and before - window <= float(line.get("at") or 0) < before]
    return " ".join(lines[-1].split()) if lines else ""


class Transcript(list):
    """A session's transcript that also writes into its conversation."""

    def __init__(self, cid: str, items=()):
        super().__init__(items)
        self.conversation = cid

    def append(self, item) -> None:
        super().append(item)
        if isinstance(item, dict):
            add_line(self.conversation, item.get("role", ""), item.get("text", ""), item.get("attachments"))

    def close(self) -> None:
        flush(self.conversation)


# -- tasks -----------------------------------------------------------------

_CARD_EVENTS = {"waiting_approval": "approval", "waiting_user": "question",
                "certified": "result", "unverified": "result", "failed": "result",
                "cancelled": "result", "interrupted": "result", "progress": "progress"}


def task_progress(task) -> str:
    """One compact, shared status sentence for chat cards and the task HUD."""
    phase = str(getattr(task, "phase", ""))
    if phase.startswith("status:"):
        return phase.removeprefix("status:").strip()
    step = (getattr(task, "steps", None) or [])[-1] if getattr(task, "steps", None) else None
    if step and step.get("outcome") == "running":
        return f"Still working: {step.get('executor', 'Omarchy')} is {step.get('role', 'working')} (step {step.get('n')})."
    if step and step.get("claim"):
        claim = " ".join(str(step["claim"]).split())
        return f"Progress: {claim[:360]}"
    return f"Still working: {phase.replace('_', ' ')}."


def _open_question(question: str) -> bool:
    """The question cannot be answered with a yes or a no (Jev decides), so a
    view offers a reply and no Yes/No buttons. 2026-10-12: "can you tell me
    more precisely what you want done?" was answered three times with a tap
    on Yes. False when Jev is unavailable: the buttons stay."""
    if not question.strip():
        return False
    try:
        from .jev import Jev, boolean
        p = Jev().ask({"question": question[-600:]}, {"yes_no": boolean(
            "Can this question be fully answered with just yes or no? Judge the meaning, in any language.")},
            timeout=3, retries=0, fail_fast=True)["yes_no"]["p"]
    except Exception:  # noqa: BLE001 -- the card is there either way
        return False
    return p < 0.5


# The runtime's own stages: which model decides, which worker runs, the
# worker's inner loop. 2026-10-26 the phone's chat filled with "Codex",
# "Sending to Jev: planning", "Jev decision: WORKFLOW AGENT", "Workflow
# Agent", "Still working: starting." -- none of it the user's business.
_PLUMBING = re.compile(
    r"^(sending to jev\b|jev\b|still working\b|running\s|choosing next action|planning the task|"
    r"choosing (a|the) worker|handing it to\b|progress:)"
    r"|^(codex|claude code|executor|direct tool|[a-z ]+ (agent|worker))( is working)?\.?$",
    re.IGNORECASE)
# Real stages shown in a row before the chat waits for the next question,
# answer or result; later ones update the last card on read (_with_status).
MAX_PROGRESS_CARDS = 3


def _working(task) -> str:
    from ..runtime import questions
    from ..runtime.task import request_text
    return "עובדת על זה…" if questions.hebrew(request_text(str(getattr(task, "goal", "") or ""))) else "Working on it…"


def phone_progress(task) -> tuple[str, bool]:
    """(text, milestone) of a progress event as the chat shows it: a real
    stage in plain words, or a short "working on it" for the runtime's own
    plumbing (milestone False)."""
    from ..runtime import questions
    phase = str(getattr(task, "phase", "") or "")
    label = " ".join(phase.removeprefix("status:").split()) if phase.startswith("status:") else ""
    if label and not _PLUMBING.search(label) and "://" not in label:
        return questions.brief(questions.clean(label), 160), True
    return _working(task), False


def _last_task_cards(cid: str, task_id: str) -> list[dict]:
    """This task's cards in the conversation since its last question, answer
    prompt or result (the current stretch of work), oldest first."""
    with _lock:
        conv = _load(cid)
        lines = list((conv or {}).get("lines", []))
    out: list[dict] = []
    for line in reversed(lines):
        if line.get("role") != "card" or line.get("task_id") != task_id:
            continue
        out.insert(0, line)
        if line.get("kind") != "progress":
            break
    return out


def task_event(task, event: str) -> None:
    """A task started in a conversation reports back into it as a card.

    What the card says is for a person (runtime/questions.py's clean, ask_text
    and result_text): the question alone, a result in a sentence or two, and
    progress only as one "working on it" per stretch of work plus real
    stages. A card identical to the task's previous one is not added again."""
    from ..runtime import questions
    cid = getattr(task, "conversation", "")
    kind = _CARD_EVENTS.get(event)
    if not cid or not kind:
        return
    card = {"kind": kind, "task_id": task.id, "event": event}
    if kind == "approval":
        request = task.pending_approval or {}
        sudo = request.get("sudo_action")
        text = (f"Sudo needed for: {request.get('task_summary', '')}\nAction: {sudo}" if sudo else
                f"Needs your approval: {request.get('subject', '')}")
        card.update(text=text, subject=str(request.get("subject", "")),
                    risk=request.get("risk", ""), reasons=list(request.get("reasons", []))[:5],
                    fingerprint=request.get("fingerprint", ""), task_summary=request.get("task_summary", ""),
                    sudo_action=sudo or "")
    elif kind == "question":
        # "Did it work?" (runtime/runtime.py) is a yes or a no whatever follows it.
        confirm = (getattr(task, "certification", None) or {}).get("status") == "awaiting_confirmation"
        # Flux shows `question` and, under it, `text` when that is not empty:
        # the question once.
        asked = questions.ask_text(str(task.question or ""))
        if not asked:
            # A worker report that was only its SUMMARY/FILES CHANGED tail has
            # nothing left to ask once cleaned: no card that asks nothing.
            log.warning("task %s: question card with no words in it not added: %r", task.id,
                        str(task.question or "")[:200])
            return
        card.update(text="", question=asked,
                    open=not confirm and _open_question(str(task.question or "")))
    elif kind == "progress":
        text, milestone = phone_progress(task)
        card["text"] = text
    else:
        if event == "interrupted" and not task.result:
            card["text"] = "Task paused: Omarchy AI restarted before this step finished. You can resume it."
        else:
            card["text"] = questions.result_text(str(task.result or "")) or str(event)
    stretch = _last_task_cards(cid, task.id)
    previous = stretch[-1] if stretch else None
    if previous and previous.get("kind") == kind and previous.get("text") == card.get("text") \
            and previous.get("question", "") == card.get("question", ""):
        return  # the same card again ("Cancelled by the user." twice)
    if kind == "progress":
        shown = [c for c in stretch if c.get("kind") == "progress"]
        if not milestone and shown:
            return  # one "working on it" per stretch of work
        if len(shown) >= MAX_PROGRESS_CARDS:
            return
    add_card(cid, card)


TOOL_INSTALL = "tool-install:"


def system() -> str:
    """The conversation for requests no talk started (a tool install run by hand)."""
    latest = next((c for c in _summaries(empty=True) if c["source"] == "system"), None)
    if latest:
        return latest["id"]
    cid = create("system")
    with _lock:
        _cache[cid]["title"] = "System requests"
        _save(_cache[cid], force=True)
    return cid


_carded: set[str] = set()


def sync_installs() -> None:
    """Each tool install waiting for the user becomes an approval card in the
    System requests chat, once, with one phone notification that opens it.
    2026-09-30: the only way to approve one was the desktop notification, and
    the phone's notice promised a fingerprint prompt that never came."""
    from ..execution import user_tools
    for request in user_tools.pending_install_requests():
        if request["id"] in _carded:
            continue
        _carded.add(request["id"])
        cid = system()
        add_card(cid, {"kind": "approval", "task_id": TOOL_INSTALL + request["id"], "event": "waiting_approval",
                       "text": f"Install the assistant tool {request['name']}?",
                       "subject": f"install tool {request['name']}", "risk": "ELEVATED",
                       "reasons": [request["summary"][:300]], "fingerprint": request["id"]})
        try:
            from ..execution import flux_approve
            from . import outbox
            how = ("Open the chat and tap Approve for your fingerprint prompt, or use the desktop notification."
                   if flux_approve.available() else "Approve it on the desktop notification.")
            # The phone's notice opens the card's chat (the desktop has its own install prompt).
            outbox.send(outbox.Message(outbox.APPROVAL, f"Install assistant tool: {request['name']}?", how,
                                       origin_id=f"install:{request['id']}", channels=(outbox.PUSH, outbox.CHAT),
                                       push_kind="approval", conversation=cid))
        except Exception:  # noqa: BLE001 -- the card is there either way
            log.debug("tool install notice not sent", exc_info=True)


ACTION = "action:"


def _card_status(card: dict, tasks) -> str:
    if card.get("kind") in ("confirm", "uncertain"):
        # confirm: waits for Send or Cancel until it expires; uncertain (it may
        # have been sent, core/pending_actions.py): for check, resend or drop.
        from . import pending_actions
        action = pending_actions.get((card.get("action") or {}).get("id"))
        if not action or action.get("status") != ("waiting" if card["kind"] == "confirm" else "uncertain"):
            return "done"
        return "done" if pending_actions.expired(action) else "waiting"
    if str(card.get("task_id", "")).startswith(ACTION):
        return "done"
    if str(card.get("task_id", "")).startswith(TOOL_INSTALL):
        from ..execution import user_tools
        waiting = {r["id"] for r in user_tools.pending_install_requests()}
        return "waiting" if card.get("fingerprint") in waiting else "done"
    task = tasks(card.get("task_id"))
    if task is None or card.get("kind") == "result":
        return "done"
    if card["kind"] == "approval":
        waiting = task.status == "waiting_approval" and (task.pending_approval or {}).get(
            "fingerprint") == card.get("fingerprint")
    else:
        from ..runtime import questions
        asked = str(getattr(task, "question", "") or "")
        # Cards since 2026-10-26 hold the question as the phone shows it.
        waiting = task.status == "waiting_user" and card.get("question") in (asked, questions.ask_text(asked))
    return "waiting" if waiting else "done"


def _with_status(conv: dict, tasks) -> list[dict]:
    from ..runtime.task import TERMINAL

    lines = [dict(line) for line in conv["lines"]]
    latest = {}
    for i, line in enumerate(lines):
        if line.get("role") == "card" and line.get("kind") != "note":
            latest[line.get("task_id")] = i
    for i, line in enumerate(lines):
        if line.get("kind") == "note":
            line["status"] = "done"
        elif line.get("role") == "card":
            line["status"] = _card_status(line, tasks) if latest.get(line.get("task_id")) == i else "done"
            if line.get("kind") in ("confirm", "uncertain"):
                from . import pending_actions
                action = pending_actions.get((line.get("action") or {}).get("id")) or {}
                line["outcome"] = action.get("outcome", "")
                if action and line["kind"] == "confirm":
                    line["expires_at"] = pending_actions.expires_at(action)
    # Events are hints, not the source of truth: another runtime process or
    # a restart can leave the conversation cache without the final event.
    # Project persisted task state on every read, without rewriting history.
    for task_id, index in latest.items():
        if not task_id or task_id.startswith((ACTION, TOOL_INSTALL)):
            continue
        task = tasks(task_id)
        if task is None or getattr(task, "conversation", "") != conv["id"]:
            continue
        last = lines[index]
        if task.status in TERMINAL:
            if last.get("kind") != "result" or last.get("event") != task.status:
                from ..runtime import questions
                lines.append({"role": "card", "kind": "result", "task_id": task_id,
                              "event": task.status, "status": "done",
                              "text": questions.result_text(task.result or "") or task.status,
                              "at": getattr(task, "updated_at", conv["updated"])})
        elif last.get("kind") == "progress":
            if task.status == "waiting_user":
                from ..runtime import questions
                last.update(kind="question", event=task.status, status="waiting", text="",
                            question=questions.ask_text(task.question or "") or "Waiting for your answer")
            elif task.status in ("running", "pending"):
                text, milestone = phone_progress(task)
                if milestone:  # the runtime's own stages leave the card as it was
                    last["text"] = text
    return lines


def _task_lookup():
    from ..runtime.service import get_runtime
    store = get_runtime().store
    seen: dict = {}

    def get(task_id):
        if task_id not in seen:
            seen[task_id] = store.load(task_id) if task_id else None
        return seen[task_id]
    return get


# -- reading ----------------------------------------------------------------

def _summaries(empty: bool = False) -> list[dict]:
    """Newest first. A talk where nothing was said is left out, and removed
    once a day old (a wake word with no words, a call that never connected)."""
    flush()
    out = []
    if DIR.is_dir():
        for path in DIR.glob("*.json"):
            conv = _load(path.stem)
            if not conv:
                continue
            if conv["lines"] or empty:
                out.append(conv)
            elif time.time() - conv["updated"] > 86400:
                delete(conv["id"])
    out.sort(key=lambda c: c["updated"], reverse=True)
    return out[:MAX_LIST]


def summaries(tasks=None) -> dict:
    sync_installs()
    tasks = tasks or _task_lookup()
    rows, total = [], 0
    for conv in _summaries():
        lines = _with_status(conv, tasks)
        waiting = sum(1 for line in lines if line.get("status") == "waiting")
        total += waiting
        # A question card keeps its words in `question` (its `text` is empty).
        last = next((line for line in reversed(lines) if line.get("text") or line.get("question")), {})
        rows.append({"id": conv["id"], "title": conv.get("title", ""), "source": conv["source"],
                     "created": conv["created"], "updated": conv["updated"],
                     "preview": " ".join(str(last.get("text") or last.get("question") or "").split())[:140],
                     "waiting": waiting})
    return {"conversations": rows, "waiting": total}


def device(cid) -> str:
    """The speaker a conversation happens on (its host); "" if not a speaker's."""
    conv = _load(cid) if cid else None
    return str((conv or {}).get("device") or "")


def source(cid) -> str:
    """Where a conversation happens now ("satellite", "desktop-voice", ...):
    where it began, unless another place picked it up since; "" if unknown."""
    with _lock:
        conv = _load(cid)
        return str(conv.get("held_on") or conv.get("source") or "") if conv else ""


def get(cid, tasks=None) -> dict | None:
    sync_installs()
    flush(cid if isinstance(cid, str) else None)
    conv = _load(cid)
    if conv is None:
        return None
    return {"id": conv["id"], "title": conv.get("title", ""), "source": conv["source"],
            "created": conv["created"], "updated": conv["updated"],
            **({"from": conv["from"]} if conv.get("from") else {}),
            "lines": _with_status(conv, tasks or _task_lookup())}


# -- notifications ------------------------------------------------------------

def notified(title: str, cid: str) -> None:
    if not cid or not title:
        return
    with _lock:
        _notified[title] = cid
        _notified.move_to_end(title)
        while len(_notified) > 200:
            _notified.popitem(last=False)


def for_notification(title: str) -> str | None:
    with _lock:
        return _notified.get(title)


# -- titles -------------------------------------------------------------------

_TITLE_SYSTEM = (
    "Name this conversation between a user and their desktop assistant, the way chat apps title chats: "
    "3 to 6 words, the specific subject (names, things), no quotes, no trailing period, in the language the "
    "user mostly speaks. Answer as JSON: {\"title\": \"...\"}.")


def _maybe_title(cid: str) -> None:
    conv = _load(cid)
    if not conv:
        return
    count = sum(1 for line in conv["lines"] if line.get("role") in ("user", "assistant"))
    due = next((n for n in TITLE_AFTER if count >= n > conv.get("titled_at", 0)), None)
    if due is None:
        return
    conv["titled_at"] = max(n for n in TITLE_AFTER if count >= n)
    threading.Thread(target=_title, args=(cid,), daemon=True, name="conversation-title").start()


def _title(cid: str) -> None:
    conv = _load(cid)
    if not conv:
        return
    try:
        from ..config import load_config
        from ..voice.omarchy import GatewayClient
        answer = GatewayClient(load_config()).complete_json(_TITLE_SYSTEM, {"conversation": context(cid)[-4000:]},
                                                           timeout=15)
        title = " ".join(str(answer.get("title") or "").split()).strip(" .\"'")[:60]
    except Exception as exc:  # noqa: BLE001 -- a chat without a title still works
        log.info("conversation title unavailable: %s", str(exc)[:160])
        return
    if title:
        with _lock:
            if _load(cid) is not conv:
                return  # deleted while the title was made: saving would bring it back
            conv["title"] = title
            _save(conv, force=True)
