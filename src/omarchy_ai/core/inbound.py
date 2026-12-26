"""Notices from local programs: a print that needs the user, a job that finished.

A program running as the user (a bridge for a home server, a script) hands the assistant one
notice over the daemon's control socket ($XDG_RUNTIME_DIR/omarchy-ai-control.sock, mode 0600),
one line:

    notify {"source": "forge", "title": "Print paused: possible spaghetti",
            "body": "Forge paused 'bracket' at 42%. Resume, cancel or ignore?",
            "key": "attention:a_8f3k2a", "urgent": true,
            "image": "/home/me/.cache/forge-omarchy-bridge/a_8f3k2a.jpg", "chat": "3D printer"}

It reaches the user like any message of hers (core/outbox.py): said in a conversation that is
open, pushed to the phone, shown on the desktop when they are there. With `chat`, the notice and
its picture are also kept in a phone chat of that name (one per source), and the phone's push
opens it; a reply typed or said in that chat goes to her with the chat's lines, so "resume" there
reaches the tool that can act on it. `channels` (voice, push, desktop, chat) limits where it may
go; `wake` lets her start a conversation to say it when none is open (off unless asked for).
`speaker: true` also has her say it out loud on the house speaker (proactive.yaml `speaker`),
unless it is quiet hours there (satellite_quiet_hours / quiet_when): then only the other channels.

What a program sends is outside content: the words are fenced as untrusted where the model reads
them (execution/provenance.py) and the picture is stored as untrusted. `key` delivers a notice at
most once (the outbox ledger, across restarts). Only a regular JPEG, PNG or WebP file of this user
is taken as the picture. The reply only says the notice was accepted: delivery runs off the
daemon's loop.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import threading
import uuid
from pathlib import Path

from ..config import STATE_DIR
from . import statefile

log = logging.getLogger(__name__)

INDEX_PATH = (
    STATE_DIR / "inbound_chats.json"
)  # source -> the chat its notices are kept in
SOURCE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
KEY = re.compile(r"^[A-Za-z0-9_.:@/-]{1,120}$")
TITLE_CHARS, BODY_CHARS, CHAT_CHARS, PUSH_CHARS = 120, 1200, 60, 400
IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
CHANNELS = ("voice", "push", "desktop", "chat")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_lock = threading.Lock()
_inflight: set[str] = (
    set()
)  # keys being delivered now: a notice sent twice at once is kept once


def _text(value, limit: int, *, one_line: bool) -> str:
    text = _CONTROL.sub("", str(value or ""))
    text = " ".join(text.split()) if one_line else text.strip()
    return text[:limit]


def _image(raw) -> Path:
    path = Path(str(raw))
    if not path.is_absolute():
        raise ValueError("image must be an absolute path")
    try:
        info = path.lstat()
    except OSError:
        raise ValueError("image does not exist") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("image must be a regular file (not a link)")
    if info.st_uid != os.getuid():
        raise ValueError("image must belong to this user")
    if not 0 < info.st_size <= IMAGE_BYTES:
        raise ValueError(f"image must be 1 byte to {IMAGE_BYTES // (1024 * 1024)} MB")
    if path.suffix.lower() not in IMAGE_TYPES:
        raise ValueError("image must be a .jpg, .png or .webp file")
    with path.open("rb") as stream:
        head = stream.read(12)
    if not (
        head.startswith(b"\xff\xd8\xff")
        or head.startswith(b"\x89PNG\r\n\x1a\n")
        or (head[:4] == b"RIFF" and head[8:12] == b"WEBP")
    ):
        raise ValueError("image is not a JPEG, PNG or WebP picture")
    return path


def parse(data) -> dict:
    """The notice a program sent, checked; ValueError says what is wrong."""
    if not isinstance(data, dict):
        raise ValueError("notify takes one JSON object")
    source = str(data.get("source") or "")
    if not SOURCE.match(source):
        raise ValueError(
            "source must be 2-32 characters of a-z, 0-9, _ or -, starting with a letter"
        )
    title = _text(data.get("title"), TITLE_CHARS, one_line=True)
    if not title:
        raise ValueError("title is empty")
    key = str(data.get("key") or "")
    if key and not KEY.match(key):
        raise ValueError("key must be 1-120 characters of A-Z, a-z, 0-9, _ . : @ / -")
    urgent, wake, speaker = (
        data.get("urgent", False),
        data.get("wake", False),
        data.get("speaker", False),
    )
    if (
        not isinstance(urgent, bool)
        or not isinstance(wake, bool)
        or not isinstance(speaker, bool)
    ):
        raise ValueError("urgent, wake and speaker must be true or false")
    channels = data.get("channels")
    if channels is not None and (
        not isinstance(channels, list)
        or not channels
        or any(c not in CHANNELS for c in channels)
    ):
        raise ValueError(f"channels must be a non-empty list of: {', '.join(CHANNELS)}")
    return {
        "source": source,
        "title": title,
        "body": _text(data.get("body"), BODY_CHARS, one_line=False),
        "key": key,
        "urgent": urgent,
        "wake": wake,
        "speaker": speaker,
        "channels": channels,
        "chat": _text(data.get("chat"), CHAT_CHARS, one_line=True),
        "image": _image(data["image"]) if data.get("image") else None,
    }


def _dedupe_key(notice: dict) -> str:
    return f"inbound:{notice['source']}:{notice['key']}" if notice["key"] else ""


def command(argument: str) -> dict:
    """The control socket's `notify <json>` (core/daemon.py panel_command)."""
    try:
        notice = parse(json.loads(argument or ""))
    except ValueError as exc:  # json.JSONDecodeError is a ValueError
        return {"ok": False, "error": str(exc)}
    from . import outbox

    key = _dedupe_key(notice)
    if key and outbox.delivered(key):
        return {"ok": True, "duplicate": True}
    threading.Thread(
        target=_deliver_logged,
        args=(notice,),
        name=f"inbound-{notice['source']}",
        daemon=True,
    ).start()
    return {"ok": True, "accepted": True}


def _deliver_logged(notice: dict) -> None:
    try:
        deliver(notice)
    except Exception:  # noqa: BLE001 -- a bad notice must never take a thread of the daemon down with it
        log.exception("inbound: notice from %s not delivered", notice.get("source"))


def chat_for(source: str, name: str) -> str:
    """The chat a source's notices are kept in, made once and named `name`."""
    from . import conversations

    with _lock:
        index = statefile.read_json(INDEX_PATH, {}, expect=dict)
        cid = index.get(source) if isinstance(index, dict) else None
        if isinstance(cid, str) and conversations.exists(cid):
            return cid
        cid = conversations.create("inbound")
        conv = conversations._load(cid)
        if conv is not None:  # a fixed name, as conversations.system() gives its chat
            with conversations._lock:
                conv["title"] = name
                conv["titled_at"] = max(conversations.TITLE_AFTER)
                conversations._save(conv, force=True)
        index = dict(index) if isinstance(index, dict) else {}
        index[source] = cid
        statefile.atomic_write_text(INDEX_PATH, json.dumps(index, indent=1))
        return cid


def deliver(notice: dict) -> tuple[str, ...]:
    """Keep the notice in its chat (when it has one) and send it through the outbox.
    Returns the channels used; empty for a duplicate."""
    from . import outbox

    key = _dedupe_key(notice)
    with _lock:
        if key and (key in _inflight or outbox.delivered(key)):
            return ()
        if key:
            _inflight.add(key)
    try:
        return _deliver(notice, key)
    finally:
        with _lock:
            _inflight.discard(key)


def _deliver(notice: dict, key: str) -> tuple[str, ...]:
    from . import conversations, outbox
    from ..execution import provenance

    wanted = notice["channels"]
    cid = ""
    if notice["chat"] and (wanted is None or "chat" in wanted):
        cid = chat_for(notice["source"], notice["chat"])
        conversations.add_line(
            cid,
            "assistant",
            notice["title"] + (f"\n{notice['body']}" if notice["body"] else ""),
            separate=True,
        )
        image = notice["image"]
        if image is not None:
            try:
                conversations.store_attachment(
                    cid,
                    image.name,
                    IMAGE_TYPES[image.suffix.lower()],
                    image.read_bytes(),
                    role="assistant",
                    untrusted=True,
                )
            except (OSError, ValueError, KeyError):
                log.warning(
                    "inbound: the picture from %s was not kept",
                    notice["source"],
                    exc_info=True,
                )
    origin = f"external:{notice['source']}"
    entry = {
        "id": uuid.uuid4().hex[:10],
        "title": notice["title"],
        "detail": provenance.fence(notice["body"], origin) if notice["body"] else "",
        "outcome": outbox.ALERT,
        "urgent": notice["urgent"],
        "untrusted": origin,
    }
    if (
        notice.get("speaker")
        and _say_on_speaker(entry)
        and wanted
        and "voice" in wanted
    ):
        wanted = [
            c for c in wanted if c != "voice"
        ]  # said aloud already: not again in a conversation
        if not wanted:
            if key:  # the outbox, which remembers the key, never sees this one
                outbox.claim(key, outbox.ALERT)
            log.info(
                "inbound: %s notice %r -> speaker",
                notice["source"],
                notice["title"][:80],
            )
            return (outbox.SPEAKER,)
    names = {
        "voice": outbox.VOICE,
        "push": outbox.PUSH,
        "desktop": outbox.DESKTOP,
        "chat": outbox.CHAT,
    }
    used = outbox.send(
        outbox.Message(
            outbox.ALERT,
            notice["title"],
            notice["body"][:PUSH_CHARS],
            origin_id=f"inbound:{notice['source']}",
            dedupe_key=key,
            channels=tuple(names[c] for c in wanted) if wanted else (),
            priority=outbox.URGENT if notice["urgent"] else outbox.NORMAL,
            entry=entry,
            wake=notice["wake"],
            conversation=cid,
        )
    )
    log.info(
        "inbound: %s notice %r -> %s",
        notice["source"],
        notice["title"][:80],
        ", ".join(used) or "nowhere",
    )
    return used


def _say_on_speaker(entry: dict) -> bool:
    """Say the notice on the house speaker; False in quiet hours or with no speaker running."""
    from ..voice import satellite
    from . import proactive

    host = proactive.house_speaker()
    try:
        spoken = satellite.announce({**entry, "speaker": host} if host else dict(entry))
    except Exception:  # noqa: BLE001 -- the other channels still carry it
        log.warning("inbound: speaker announce failed", exc_info=True)
        return False
    log.info(
        "inbound: %r %s on the speaker",
        entry["title"][:80],
        "said" if spoken else "not said (quiet or off)",
    )
    return spoken


def display_command(argument: str) -> dict:
    """The control socket's `display <json>`: show a web page or numbered pictures on the screen of
    the phone call in progress, in front of the voice view, while the call keeps talking (Flux).

        display {"url": "http://forge.lan:8484/?display=phone&kiosk=1", "title": "Phone stand"}
        display {"title": "Pikachu models", "images": [{"src": "https://...", "caption": "Low-Poly Pikachu"}]}
        display {"close": true}
        display {"where": "tv", "url": "http://forge.lan:8484/?display=projector&kiosk=1"}

    `where: tv` shows the page in the TV app (voice/tv_voice.py), full screen, while the
    TV's microphone keeps talking to her. phone/display.py checks it (http(s) links, this user's picture files). Answers how many phone
    calls got it (0 = no call open)."""
    from ..phone import display

    try:
        request = json.loads(argument or "")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    if isinstance(request, dict) and request.get("where") == "tv":
        return _tv_display(request)
    try:
        events = display.events(request)
    except ValueError as exc:  # json errors and display.DisplayError
        return {"ok": False, "error": str(exc)}
    from ..phone import gemini

    sent = gemini.display(events)
    log.info("inbound: display %s -> %d phone call(s)", events[0]["type"], sent)
    return {"ok": True, "phone_calls": sent}


def _tv_display(request: dict) -> dict:
    """display {"where": "tv", "url"|"close"}: the page on the TV app's own screen."""
    from urllib.parse import urlparse

    from ..voice import tv_voice

    if request.get("close"):
        page: dict = {"close": True}
    else:
        url = str(request.get("url") or "")
        if urlparse(url).scheme not in ("http", "https") or not urlparse(url).netloc:
            return {"ok": False, "error": "url must be an http(s) link"}
        page = {"url": url}
    sent = tv_voice.link.show(page)
    log.info(
        "inbound: display %s -> TV %s",
        "close" if "close" in page else "page",
        tv_voice.link.device or "not connected",
    )
    return {"ok": True, "tv": sent, "device": tv_voice.link.device}
