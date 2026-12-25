"""Early actions: a clear command runs while the user is still talking.

Gemini Live sends the user's words only after its end-of-speech detection
(probe 2026-12-23: 9.3 s of speech, nothing until 10.2 s), so the fast path
(voice/jev_fast.py) cannot act before the user stops. Here a second, streaming
recognizer on the Vercel AI Gateway hears the same microphone frames. "Switch
to workspace four, then ..." is in its text about 1.7 s in, and Jev judges
each new piece of text.

What may run early is small and code-owned: jev_fast.ACTIONS, focusing an open
window, closing one, unlocking the screen for the paired phone, pressing a
control on the screen that Jev judges easy to undo, and switching what the
user's own extension lists (extensions.early_devices).
Everything else waits for the whole request, as before. Gemini still hears
everything; what ran is remembered so that neither she nor the fast path does
it again.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..core.jev import Jev, JevError, boolean, choice
from . import extensions, jev_fast

log = logging.getLogger("omarchy_ai.voice.early")

SOCKET_URL = "wss://ai-gateway.vercel.sh/v4/ai/transcription-model"
MIC_RATE = 16000
# The chosen command, and that its deciding words have been said.
THRESHOLD = 0.72
# Wrong window moves scored up to 0.79 (the Hebrew clip above _option).
MOVE_THRESHOLD = 0.85
SETTLED = 0.55
MOVED_ON = 0.75
# A window clearly named in a clear order.
NAMED = 0.85
NAMED_SETTLED = 0.8
NAMED_SETTLED_SURE = 0.68  # when the command itself is beyond doubt
NAMED_FOCUS = 0.45
# Live Jev 2026-12-24: orders 0.67-0.94, everything else 0.08 or less, except
# "if I ask, unlock it" at 0.80, which the second question catches.
UNLOCK_THRESHOLD = 0.5
UNLOCK_LATER = 0.4
LOOKUP = 0.8
LOOKUP_UNFINISHED = 0.3
LOOKUPS = 2  # searches started early for one request
SAME_QUESTION = 0.7
# For devices in the home: 'Broadcast turn off the TV' scored up to 0.75 as an order.
DEVICE_SETTLED = 0.77
# Beside a clear device and a clear order; misheard real orders scored 0.63-0.71.
DEVICE_ACTION = 0.6
DEVICE_MOVED_ON = 0.55
UNFINISHED = 0.3  # finished sentences scored up to 0.06, cut-off ones 0.41+
JEV_TIMEOUT = 1.5
# No new words for this long also ends an instruction. Far below the 0.7 s
# pause the fast path waits for after Gemini's own late transcript.
QUIET_SECONDS = 0.45
# No new words for this long: what comes next is a new request.
UTTERANCE_GAP = 2.5
MAX_WINDOWS = 30
MAX_DEVICES = 200
# These name everything they need. The others can still get "... on the TV",
# "... in the kitchen", so they wait until the user has moved on.
EAGER = ("workspace_", "move_window_", "fullscreen")
# Nothing said later changes these: they run once the words are a whole order.
WHOLE = ("focus",)
WHOLE_UNFINISHED = 0.12
_CLOSING_KEYS = {"w", "q", "f4"}


@dataclass
class Transcript:
    """The recognizer's text: confirmed words plus a tail it may still change."""

    committed: str = ""
    tail: str = ""

    def update(self, event: dict) -> bool:
        """Apply one stream part. True when the text changed."""
        before = self.text
        kind = event.get("type")
        if kind == "transcript-delta":
            self.committed += str(event.get("delta") or "")
            self.tail = ""
        elif kind == "transcript-partial":
            self.tail = str(event.get("text") or event.get("delta") or "")
        else:
            return False
        return words(self.text) != words(before)

    @property
    def text(self) -> str:
        return " ".join((self.committed + self.tail).split())


def words(text: str) -> list[str]:
    """Words alone: recognizers revise case and punctuation without the
    user having said anything else."""
    return re.findall(r"\w+", text.casefold())


def still_said(judged: str, now: str) -> bool:
    """Do the words Jev judged still stand? "workspace 1" does not survive
    turning into "workspace 14" while Jev was thinking."""
    said, current = words(judged), words(now)
    return current[: len(said)] == said


_KINDS = (
    (re.compile(r"chrom|firefox|brave|browser|zen", re.I), "web browser"),
    (re.compile(r"foot|alacritty|kitty|ghostty|term|konsole", re.I), "terminal"),
    (re.compile(r"nautilus|thunar|dolphin|files", re.I), "file manager"),
)


def app_name(window_class) -> str:
    """A window class with the word people use for it: "foot" is a terminal."""
    name = str(window_class or "")
    kind = next((kind for pattern, kind in _KINDS if pattern.search(name)), "")
    return f"{name} ({kind})" if kind else name


def _titles(windows: list[dict]) -> list[str]:
    return [
        json.dumps(
            {"app": app_name(w.get("class")), "title": str(w.get("title", ""))[:80]},
            ensure_ascii=False,
        )
        for w in windows[:MAX_WINDOWS]
    ]


def _option(key: str, text: str) -> str:
    """The two workspace commands sound alike, and a later instruction about
    a window made "go to workspace 4" into moving one (Hebrew clip, 2026-12-23)."""
    number = key.rpartition("_")[2]
    if key.startswith("workspace_"):
        return (
            f"Go to, switch to or show workspace (desktop) {number}: the user goes there, and this instruction "
            "names no window."
        )
    if key.startswith("move_window_"):
        return (
            f"Move, send or take a window to workspace (desktop) {number}: the object of this instruction's own "
            "verb is a window or an app, not only a later instruction's."
        )
    return text


_NEXT = "the first instruction in `heard` that is not in `already_done`"
DEVICE_ACTIONS = {
    "on": "Turn it on now.",
    "off": "Turn it off now.",
    "play": "Resume or continue what it was playing, naming nothing new to play.",
    "pause": "Pause or stop what it is playing.",
}


# Clips of a Hebrew "turn off", 2026-12-23: four recognizers wrote "hide" or
# "insert" in nearly every partial, so the command never passed.
_HEARD = (
    "The text is what a speech recognizer heard, and it swaps words that sound alike: a verb that makes no sense "
    "for a device is the switching verb it sounds like. In Hebrew 'תחבי', 'תחביא', 'תחביאי', 'תחבאי' or 'תחבה' "
    "about a light or device is 'תכבי', turn off, and 'העור' is 'האור', the light."
)


def device_questions(devices: list[dict]) -> dict:
    names = {str(i): d["name"] for i, d in enumerate(devices[:MAX_DEVICES])}
    return {
        "device_action": choice(
            f"The user is STILL TALKING. What does {_NEXT} order for a device in the home? Any language. {_HEARD} "
            "The order's own main verb must be the switching. Choose other when switching is only what the order is "
            "about: creating an automation, routine or schedule, a reminder, or something to broadcast, announce, "
            "say, write or tell someone. Choose other for a question, a story, something negated or conditional, "
            "a later or limited time ('in ten minutes', 'at eight', 'when we leave', 'for an hour'), or one that "
            "may be starting (the words so far end with 'in', 'at', 'when', 'if', 'for', 'after', 'until', "
            "'except'). Choose other for a level, color, temperature or volume, or anything about the computer.",
            {"other": "None of these, or not clear yet.", **DEVICE_ACTIONS},
        ),
        "device": choice(
            f"Which device does {_NEXT} name? Match what the user calls it and its room, in any language. {_HEARD}",
            {
                "none": "None of these, not said yet, all of them, several of them, or it fits two equally well.",
                **names,
            },
        ),
    }


UNFINISHED_QUESTION = (
    "Do the words of `heard` stop in the middle of a phrase, so that more must follow? True when the last "
    "word is a preposition, article or conjunction such as 'in', 'at', 'the', 'if', 'when', 'for', "
    "'after' or 'until', in any language. False when the words could be the whole request."
)
UNLOCK_QUESTION = (
    "This computer's screen is locked, and the user is talking to its assistant from their own phone. Is the user, "
    "in `heard`, ordering the assistant to unlock the computer or its screen now? Hebrew 'תפתחי את הנעילה', "
    "'תבטלי את הנעילה', 'תפתחי את המסך' and 'תפתחי את המחשב' are this order. True also when it follows something "
    "else, such as 'no, don't share it, unlock the screen'. False for locking it, a question, a refusal ('don't "
    "unlock'), a condition or later time, and any other lock, such as a door, gate, car or phone."
)


def questions(windows: list[dict], screen: bool) -> dict:
    options = {
        "other": "None of these, not clear yet, or an instruction that is not listed.",
        **{key: _option(key, text) for key, (_, _, text) in jev_fast.ACTIONS.items()},
    }
    if windows:
        options["focus"] = (
            "Go to, switch to, show or bring up an app or window that is open now (one of `open_windows`), named "
            "by its app, kind or title."
        )
        options["close"] = (
            "Close the one window or app the user names that is open now. Not a tab, not several or all of them, "
            "and not something in the home."
        )
    if screen:
        options["click"] = (
            "Click or press a button, link, tab, menu or icon that the user names and that is on the computer's "
            "screen."
        )
    asked = {
        "command": choice(
            "The user is STILL TALKING. `heard` is live speech recognition so far, in any language; it can stop "
            "in the middle of a sentence. Which command is the FIRST instruction in `heard` that is not in "
            "`already_done`? Commands act on this computer: choose other when the instruction is about another "
            "device or room, and when `origin` says the user is not at the computer unless the words are "
            "clearly about its workspaces, windows or screen. Choose other for a question, a story, something "
            "negated or conditional, a request to do it later, or when the words that decide it (which "
            "workspace, which window, which button) have not been said yet. A correction replaces what it corrects: "
            "after 'workspace 4, no, 5' with 4 already done, the next instruction is workspace 5.",
            options,
        ),
        "settled": boolean(
            "Look only at the first instruction in `heard` that is not in `already_done`, and ignore whatever comes "
            "after it, even if that is cut off. Is it a direct order to the assistant to do something now, with its "
            "verb and object both said? Speech recognition swaps words that sound alike, so read an odd verb as the "
            "order it sounds like. A polite request phrased as a question ('can you take me to...?') and a short "
            "order ('mute it') count. False if this instruction itself is cut off, asks for information, sets a "
            "condition or a later time, is a negation or a story, or is text to write or tell someone."
        ),
        "moved_on": boolean(
            "After the first instruction in `heard` that is not in `already_done`, has the user already begun "
            "saying something further, such as 'then', 'and' or another sentence?"
        ),
        "unfinished": boolean(UNFINISHED_QUESTION),
        "lookup": boolean(
            "Does `heard` ask to be told a public fact or current information that a web search answers, such as a "
            "score, news, a price, opening hours or who someone is, and is it clear from these words alone what to "
            "search for? False if it leans on something said earlier ('and who is their coach?'), wants a page, "
            "video or map opened or shown, wants something done, is small talk, or is about the time now, the "
            "weather at home, or the user's own accounts, mail, calendar, devices, files or home."
        ),
    }
    if windows:
        asked["window"] = choice(
            "Which open window does the first instruction in `heard` that is not in `already_done` name?",
            {
                "none": "No window, or it fits several of these equally well.",
                "unnamed": "Only 'it', 'this' or 'the window', without saying which.",
                **{str(i): text for i, text in enumerate(_titles(windows))},
            },
        )
    return asked


@dataclass
class Decision:
    key: str
    tool: str
    args: dict
    heard: str
    evidence: dict
    ready: bool  # False: only once the user pauses or goes on
    label: str = ""
    address: str = ""  # the window to close
    label_of: str = ""  # and its title


def _switched(answers: dict, devices: list[dict]) -> tuple[str, str, dict, str] | None:
    """(key, tool, args, label) when both device answers are clear."""
    action, device = answers.get("device_action"), answers.get("device")
    if not action or not device or "none" == device["choice"]:
        return None
    if action["p"] < DEVICE_ACTION or device["p"] < THRESHOLD:
        return None
    chosen = devices[int(device["choice"])]
    call = chosen["actions"].get(action["choice"])
    if call is None:
        return None
    name = chosen["name"]
    return (
        f"device:{action['choice']}:{name}",
        call[0],
        dict(call[1]),
        f"{name}: {action['choice']}",
    )


def judge(
    heard: str,
    done: list[str],
    windows: list[dict],
    *,
    screen: bool = True,
    desktop: bool = True,
    unlock: bool = False,
    devices: list[dict] | None = None,
    origin: dict | None = None,
    jev: Jev | None = None,
) -> Decision | None:
    if len(words(heard)) < 2:
        return None
    state: dict[str, Any] = {"heard": heard[-400:], "already_done": done}
    if re.search(r"[^\W\d_a-z]", heard.casefold()):
        state["note"] = (
            "The recognizer writes in one alphabet: English words can be spelled by sound in another, such as "
            "'סוויץ' טו' for 'switch to', 'פולסקרין' for 'full screen' or 'קלוז' for 'close'. Read them as English."
        )
    if windows:
        state["open_windows"] = _titles(windows)
    where = {k: v for k, v in (origin or {}).items() if v is not None}
    if where.get("channel"):
        state["origin"] = where
    asked = questions(windows, screen)
    if not desktop:
        del asked["command"]
    if unlock:
        asked["unlock"] = boolean(UNLOCK_QUESTION)
        asked["unlock_later"] = boolean(
            "Does `heard` make unlocking depend on something, such as 'if', 'when', 'after' or 'once', or put it off "
            "to a later time? False for an order to unlock now, even after a refusal of something else."
        )
    if devices:
        asked.update(device_questions(devices))
    try:
        answers = (jev or Jev()).ask(
            state,
            asked,
            timeout=JEV_TIMEOUT,
            retries=0,
            fail_fast=True,
        )
    except JevError as exc:
        log.info("early: Jev unavailable: %s", str(exc)[:120])
        return None
    said = {name: (a.get("choice"), round(a["p"], 2)) for name, a in answers.items()}
    log.info("early: heard %r %s", heard[-160:], said)
    command = answers.get("command") or {"choice": "other", "p": 1.0}
    settled, moved_on = answers["settled"]["p"], answers["moved_on"]["p"]
    evidence = {
        "choice": command["choice"],
        "p": round(command["p"], 2),
        "settled": round(settled, 2),
        "moved_on": round(moved_on, 2),
    }
    switched = _switched(answers, devices or [])
    if switched is not None:
        key, tool, args, label = switched
        evidence["device"] = [
            round(answers[name]["p"], 2) for name in ("device_action", "device")
        ]
        # Both readings clear: not clear at all.
        clash = command["choice"] != "other" and command["p"] >= THRESHOLD
        ready = moved_on >= DEVICE_MOVED_ON
        cut_off = not ready and answers["unfinished"]["p"] >= UNFINISHED
        if clash or cut_off or settled < DEVICE_SETTLED:
            return None
        return Decision(key, tool, args, heard, evidence, ready, label)
    if (
        unlock
        and answers["unlock"]["p"] >= UNLOCK_THRESHOLD
        and answers["unlock_later"]["p"] <= UNLOCK_LATER
    ):
        evidence["unlock"] = round(answers["unlock"]["p"], 2)
        # "...the lock" can go on "of the front door".
        ready = moved_on >= MOVED_ON
        return Decision("unlock", "unlock_screen", {}, heard, evidence, ready)
    key = command["choice"]
    lookup = answers["lookup"]["p"]
    if (
        key == "other"
        and lookup >= LOOKUP
        and answers["unfinished"]["p"] <= LOOKUP_UNFINISHED
    ):
        evidence["lookup"] = round(lookup, 2)
        return Decision("lookup", "web_search", {}, heard, evidence, False)
    bar = MOVE_THRESHOLD if key.startswith("move_window_") else THRESHOLD
    if key in ("focus", "close"):
        # The window is named and it is an order: two more answers that agree.
        # Real scores 2026-12-24: orders to close 0.80+, to show 0.57+; "I'm
        # going to close the browser" 0.62 with settled 0.52.
        named = answers["window"]
        clear = (
            named["choice"].isdigit()
            and named["p"] >= NAMED
            and settled
            >= (NAMED_SETTLED if command["p"] < MOVE_THRESHOLD else NAMED_SETTLED_SURE)
        )
        if key == "close" and not clear:
            return None
        if key == "focus" and clear:
            bar = NAMED_FOCUS
    if key == "other" or command["p"] < bar or settled < SETTLED:
        return None
    address = label_of = ""
    if key in ("focus", "close"):
        named = answers["window"]
        if not named["choice"].isdigit() or named["p"] < THRESHOLD:
            return None
        address = windows[int(named["choice"])]["address"]
        label_of = _titles(windows)[int(named["choice"])]
    if key == "focus":
        tool, args = "focus_window", {"target": address}
    elif key == "close":
        tool, args = "close_window", {}
    elif key == "click":
        tool, args = "screen_click", {"request": heard}
    else:
        tool, fixed, _ = jev_fast.ACTIONS[key]
        args = dict(fixed)
    return Decision(
        key,
        tool,
        args,
        heard,
        evidence,
        key.startswith(EAGER)
        or moved_on >= MOVED_ON
        or (key in WHOLE and answers["unfinished"]["p"] <= WHOLE_UNFINISHED),
        address=address,
        label_of=label_of,
    )


@dataclass
class Act:
    tool: str
    args: dict
    message: str
    heard: str
    at: float
    label: str
    answered: bool = False


@dataclass
class Utterance:
    transcript: Transcript = field(default_factory=Transcript)
    offset: int = 0  # words of the transcript that belong to earlier requests
    changed_at: float = 0.0
    grown_at: float = 0.0  # when words were last new, not just rewritten
    longest: str = ""
    judged: str = ""
    judgements: dict = field(default_factory=dict)  # by words, until one runs
    waiting: Decision | None = None
    acts: list[Act] = field(default_factory=list)
    refused: set = field(default_factory=set)
    lookups: int = 0
    once: set = field(default_factory=set)  # (tool, window) never done twice

    @property
    def heard(self) -> str:
        """The current request's text, punctuation kept."""
        text = self.transcript.text
        if self.offset <= 0:
            return text
        spans = list(re.finditer(r"\w+", text))
        return text[spans[self.offset].start() :] if self.offset < len(spans) else ""

    def start_over(self) -> None:
        """What was heard so far belongs to an earlier request."""
        self.offset = len(words(self.transcript.text))
        self.judged, self.waiting = "", None
        self.acts, self.refused, self.once = [], set(), set()
        self.lookups, self.longest, self.judgements = 0, "", {}

    def grew(self, now: float) -> None:
        """Note when the user last said something new. After they stop, the
        recognizer takes back and repeats the same words for about a second
        (2026-12-24: "of the screen", "", "of the scr", "of the screen")."""
        said = " ".join(words(self.heard))
        if not self.longest.startswith(said):
            self.longest, self.grown_at = said, now


def language_options(model: str, languages: list[str], speaking: str) -> dict:
    """providerOptions that say which languages to expect. Probe 2026-12-24:
    a Hebrew "show me the browser" came out as Greek without a hint. The
    Microsoft model takes one language and writes any other in its letters
    ("סוויץ ת workspace"), so it gets the one the user is `speaking`, and none
    for English; Google's takes them all."""
    if model.startswith("google/") and languages:
        return {"google": {"languageCodes": languages}}
    if model.startswith("microsoft/") and speaking and speaking != "en":
        return {"azure": {"language": speaking}}
    return {}


async def recognize(
    config, model: str, frames: asyncio.Queue, on_event: Callable, options: dict
):
    """Stream microphone frames to one recognizer until its connection ends."""
    import websockets

    key = Path(config.vercel_gateway_api_key_path).read_text().strip()
    url = f"{SOCKET_URL}?ai-model-id={urllib.parse.quote(model, safe='')}"
    async with websockets.connect(
        url,
        subprotocols=[
            websockets.Subprotocol("ai-gateway-transcription.v1"),
            websockets.Subprotocol("ai-gateway-auth." + key),
        ],
        open_timeout=8,
        max_size=None,
    ) as socket:
        await socket.send(
            json.dumps(
                {
                    "type": "transcription-stream.start",
                    "inputAudioFormat": {"type": "audio/pcm", "rate": MIC_RATE},
                    **({"providerOptions": options} if options else {}),
                }
            )
        )

        log.info("early: listening with %s %s", model, options or "")

        async def send() -> None:
            while True:
                await socket.send(await frames.get())

        sender = asyncio.create_task(send())
        try:
            async for raw in socket:
                event = json.loads(raw)
                if event.get("type") == "error":
                    raise ConnectionError(str(event)[:200])
                if event.get("type") == "finish":
                    return
                on_event(event)
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)


def _around() -> tuple[bool, list[dict], list[dict]]:
    """What may be acted on now: (the desktop at all, its windows, devices)."""
    return (*_desktop(), extensions.early_devices())


def _desktop() -> tuple[bool, list[dict]]:
    """(the desktop may be acted on, its open windows)."""
    from ..execution.actions import _run
    from ..execution.actions.desktop import _screen_locked

    if _screen_locked() is not False:
        return False, []
    result = _run(["hyprctl", "clients", "-j"])
    try:
        windows = json.loads(result.message) if result.ok else []
    except ValueError:
        windows = []
    return True, [w for w in windows if w.get("address") and w.get("title")]


def _closes(tool: str, args: dict) -> bool:
    return tool == "close_window" or (
        tool == "press_key"
        and str(args.get("key") or "").lower() in _CLOSING_KEYS
        and bool(args.get("modifiers"))
    )


# Languages with a script of their own; the others are taken as Latin.
_SCRIPT_OF = {
    "he": "Hebrew",
    "ar": "Arabic",
    "hi": "Devanagari",
    "ru": "Cyrillic",
    "uk": "Cyrillic",
    "zh": "CJK",
    "ja": "CJK",
    "ko": "CJK",
}
_FAILURES = 4
_BUFFER_FRAMES = 150


class Ear:
    """The second recognizer and its early actions for one conversation."""

    def __init__(self, session):
        self.session = session
        self.request = Utterance()
        self._frames: asyncio.Queue | None = None
        self._changed = asyncio.Event()
        self._desktop: asyncio.Task | None = None
        self._recognizer: asyncio.Task | None = None
        self._search: tuple | None = None  # (question, started, its Future)
        self._speaking = ""  # the language the recognizer was told to expect

    def _language(self) -> str:
        """The language of the user's latest words as Gemini heard them, else
        the first of their languages; "" when it is not one of theirs."""
        from .gemini_live import transcription_languages
        from .switchboard import _script

        theirs = transcription_languages(self.session.config.user_languages)
        groups, _ = self.session._user_turns()
        for text in reversed(groups[-3:]):
            script = _script(text)
            if script == "Latin":
                latin = [code for code in theirs if code not in _SCRIPT_OF]
                return latin[0] if latin else ""
            code = next((c for c in theirs if _SCRIPT_OF.get(c) == script), "")
            if code:
                return code
        return theirs[0] if theirs else ""

    def _follow_language(self) -> None:
        """Between requests, reconnect when the user has changed language."""
        if (
            self._recognizer is not None
            and time.monotonic() - self.request.changed_at > 1.5
            and self._language() != self._speaking
        ):
            self._recognizer.cancel()

    def hear(self, chunk: bytes) -> None:
        """A microphone frame, as Gemini is sent it (her own echo is silence)."""
        if self._frames is None:
            return
        if self._frames.full():
            self._frames.get_nowait()
        self._frames.put_nowait(chunk)

    async def run(self) -> None:
        """Runs until cancelled. A failure only means the usual path acts."""
        self._frames = asyncio.Queue(_BUFFER_FRAMES)
        try:
            await asyncio.gather(self._listen(), self._decide())
        finally:
            self._frames = None

    async def _listen(self) -> None:
        from .gemini_live import transcription_languages

        config, frames = self.session.config, self._frames
        assert frames is not None
        models = [m for m in (config.early_model, config.early_fallback_model) if m]
        failures = 0
        while models and failures < _FAILURES:
            model = models[failures % len(models)]
            self.request.transcript, self.request.offset = Transcript(), 0
            heard = False

            def on_event(event: dict) -> None:
                nonlocal heard
                heard = True
                self._on_event(event)

            started = time.monotonic()
            self._speaking = self._language()
            options = language_options(
                model, transcription_languages(config.user_languages), self._speaking
            )
            self._recognizer = asyncio.create_task(
                recognize(config, model, frames, on_event, options)
            )
            try:
                await asyncio.wait({self._recognizer})
                if self._recognizer.cancelled():
                    continue  # another language now
                self._recognizer.result()
            except asyncio.CancelledError:
                self._recognizer.cancel()
                raise
            except Exception as error:  # noqa: BLE001 -- the usual path still acts
                log.info(
                    "early: %s ended: %s: %s",
                    model,
                    type(error).__name__,
                    str(error)[:160],
                )
            failures = 0 if heard or time.monotonic() - started > 30 else failures + 1
            await asyncio.sleep(min(4.0, 0.25 * 2**failures))
        log.info("early: no recognizer; actions wait for the end of speech")
        await asyncio.Event().wait()

    def _on_event(self, event: dict) -> None:
        request, now = self.request, time.monotonic()
        before = len(words(request.transcript.text))
        if not request.transcript.update(event):
            return
        # Words after a pause, or after she answered, are a new request.
        if request.changed_at and (
            now - request.changed_at > UTTERANCE_GAP
            or self.session._last_words_at > request.changed_at
        ):
            request.start_over()
            request.offset = min(before, len(words(request.transcript.text)))
            self._desktop = None
        if now < self.session._playback_until + 0.3:
            # Her own voice, or the user over it: Gemini sorts that out.
            request.offset = len(words(request.transcript.text))
        if self._desktop is None:
            self._desktop = asyncio.create_task(asyncio.to_thread(_around))
        request.changed_at = now
        request.grew(now)
        self._changed.set()

    async def _decide(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._changed.wait(), 0.1)
            except asyncio.TimeoutError:
                pass
            self._changed.clear()
            try:
                self._follow_language()
                await self._step()
            except Exception:  # noqa: BLE001 -- the usual path still acts
                log.exception("early: this step failed")

    async def _step(self) -> None:
        request = self.request
        heard = request.heard
        waiting = request.waiting
        if waiting is not None:
            if not still_said(waiting.heard, heard):
                request.waiting = None
            elif time.monotonic() - request.grown_at >= QUIET_SECONDS:
                request.waiting = None
                await self._act(waiting)
                return
        if not heard or words(heard) == words(request.judged) or self._desktop is None:
            return
        usable, windows, devices = await self._desktop
        unlock = not usable and self.session.from_paired_phone
        if not usable and not devices and not unlock:
            return
        request.judged = heard
        acts, key = len(request.acts), tuple(words(heard))
        if key in request.judgements:
            decision = request.judgements[key]
        else:
            decision = await asyncio.to_thread(
                judge,
                heard,
                [act.label for act in request.acts],
                windows,
                screen=usable,
                desktop=usable,
                unlock=unlock,
                devices=devices,
                origin=self.session._origin(),
            )
            if acts == len(request.acts) and decision is not None:
                request.judgements[key] = decision
        if decision is None and still_said(heard, request.heard):
            # More words made it something else: "unlock it" ... "at the door".
            request.waiting = None
        if (
            decision is None
            or decision.key in request.refused
            or acts != len(request.acts)
            or (decision.tool, decision.address) in request.once
            or not still_said(decision.heard, request.heard)
        ):
            return
        if decision.ready:
            request.waiting = None
            await self._act(decision)
        else:
            request.waiting = decision

    async def _act(self, decision: Decision) -> None:
        from ..core import approvals
        from ..execution.actions import ActionResult

        session, request = self.session, self.request
        session._as_speaker()
        if decision.key == "click" and approvals.speaker_refusal() is not None:
            return  # an unknown voice's press goes through the usual checks
        tool, args = decision.tool, decision.args
        if decision.key == "lookup":
            self._look_up(request)
            return
        if any(
            name == tool and given == args and at >= request.changed_at - 1
            for name, given, at in session._gemini_inflight
        ):
            return  # Gemini got there first
        started = time.monotonic()

        def execute(name: str, given: dict) -> ActionResult:
            if name == "unlock_screen":
                return session._run_tool(name, given)
            if name == "close_window" and decision.address:
                from ..execution.actions.windows import close_address

                return close_address(decision.address)
            if name != "screen_click":
                return jev_fast.execute(name, given)
            from ..core.jev import JevError
            from ..execution import pointer, screen_jev

            try:
                return ActionResult(
                    True,
                    screen_jev.press(
                        given["request"],
                        done=[act.label for act in request.acts],
                        allowed=lambda: still_said(decision.heard, request.heard),
                    ),
                )
            except (
                screen_jev.ScreenError,
                pointer.PointerError,
                JevError,
                OSError,
            ) as error:
                return ActionResult(False, str(error)[:200])

        result = await session._tool(tool, args, execute, guarded=False)
        log.info(
            "early: %r -> %s %s ok=%s %r evidence=%s %.0fms",
            decision.heard[-120:],
            tool,
            args,
            result.ok,
            result.message[:160],
            decision.evidence,
            (time.monotonic() - started) * 1000,
        )
        if not result.ok:
            request.refused.add(decision.key)  # the usual path handles it
            return
        if decision.label:
            label = decision.label
        elif decision.key == "click":
            label = f"The control named in these words was pressed: {decision.heard}"
        elif decision.key == "focus":
            label = f"Opened or went to this window: {decision.label_of}"
        elif decision.key == "close":
            label = f"Closed this window: {decision.label_of}"
            self._desktop = asyncio.create_task(asyncio.to_thread(_around))
        elif decision.key == "unlock":
            label = "Unlocked the screen."
            self._desktop = asyncio.create_task(asyncio.to_thread(_around))
        else:
            label = jev_fast.ACTIONS[decision.key][2]
        request.acts.append(
            Act(tool, args, result.message, decision.heard, time.monotonic(), label)
        )
        if decision.key in ("focus", "close", "unlock"):
            request.once.add((tool, decision.address))
        request.judgements.clear()
        request.judged = ""  # the next instruction may already be there
        self._changed.set()
        session._action_log.append(
            {
                "action": tool,
                "args": args,
                "ok": True,
                "message": result.message,
                "call_id": "early",
                "ts": time.time(),
                "window": None,
            }
        )

    def _look_up(self, request: Utterance) -> None:
        """Start the search now; Gemini's own web_search call collects it."""
        from ..execution.web_search import web_search

        query = request.heard[-400:]
        if request.lookups >= LOOKUPS or not self.session.config.web_search_model:
            return
        if self._search and words(self._search[0]) == words(query):
            return
        if any(
            name == "web_search" and at >= request.changed_at - 1
            for name, _, at in self.session._gemini_inflight
        ):
            return
        request.lookups += 1
        found: concurrent.futures.Future = concurrent.futures.Future()

        def search() -> None:
            try:
                found.set_result(web_search({"query": query}))
            except Exception as error:  # noqa: BLE001 -- the usual search still runs
                found.set_exception(error)

        threading.Thread(target=search, name="early-search", daemon=True).start()
        self._search = (query, time.monotonic(), found)
        log.info("early: searching the web for %r", query[-120:])

    def searched(self, args: dict):
        """The result of the search that started while the user was talking,
        when it was for the same question; None to search as usual. Blocks:
        runs in the tool's thread."""
        search, self._search = self._search, None
        query = str((args or {}).get("query") or "")
        if search is None or not query or time.monotonic() - search[1] > 30:
            return None
        try:
            same = Jev().ask(
                {"heard": search[0], "query": query},
                {
                    "same": boolean(
                        "`heard` is live speech recognition of a question; `query` is the web search it was turned "
                        "into. Would the answer to `heard` fully answer `query`: the same people, teams, places, "
                        "things and dates? False if a name was heard as another name, or `query` asks for more."
                    )
                },
                timeout=JEV_TIMEOUT,
                retries=0,
                fail_fast=True,
            )["same"]["p"]
            if same < SAME_QUESTION:
                log.info("early: another search than %r (%.2f)", search[0][-120:], same)
                return None
            result = search[2].result(timeout=20)
        except Exception as error:  # noqa: BLE001 -- the usual search still runs
            log.info("early: search not used: %s", type(error).__name__)
            return None
        log.info(
            "early: the answer to %r was started %.1f s before it was asked for",
            search[0][-120:],
            time.monotonic() - search[1],
        )
        return result if result.ok else None

    # -- what ran, for the paths that hear the same words later ------------

    def did(self, tool: str, args: dict) -> bool:
        """Whether this ran early for the user's latest words."""
        return any(a.tool == tool and a.args == args for a in self.request.acts)

    def ran_since(self, since: float) -> bool:
        return any(act.at >= since for act in self.request.acts)

    def take(self, tool: str, args: dict) -> str | None:
        """What to answer Gemini's call when it already ran. Each act answers
        one call, so "again" is not swallowed."""
        for act in self.request.acts:
            if act.tool == "close_window" and _closes(tool, args):
                # Never a second window for one order: she tries the call, then
                # Ctrl+W, then Alt+F4.
                return "Already done while the user was speaking: that window is closed. Just confirm it."
            if act.tool == tool and act.args == args and not act.answered:
                act.answered = True
                return f"Already done while the user was speaking: {act.message}. Just confirm it."
        return None

    def brief(self, tool: str, args: dict) -> dict:
        """desktop_task's arguments, told what already happened for this request."""
        if tool != "desktop_task" or not self.request.acts:
            return args
        return {**args, "already_done": [act.label for act in self.request.acts]}
