"""A voice call that comes from inside an app the user is looking at, such as
Forge's 3D workshop in a headset.

The app says at the call's start what it is, how to understand the user there
and what it can do (one control tool). Its actions run in the app itself, over
the call's data channel. 2026-12-26 22:48: "open the gallery", said inside the
workshop, opened Google Photos on this computer, and "open the library" its
file manager: nothing told her the words were about the app.
"""

from __future__ import annotations

import concurrent.futures
import json
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..execution.actions import ActionResult

TOOL = "in_app_action"
CHANNEL = "app-voice"
SECONDS = 45.0  # an app's action, including one that looks at a picture

# What these show or do is on this computer's screen (or a TV), which the user is not looking at.
_ELSEWHERE = frozenset(
    {
        "browser_control",
        "browser_task",
        "describe_screen",
        "desktop_task",
        "execute_command",
        "focus_window",
        "open_browser",
        "open_editor",
        "open_files",
        "open_terminal",
        "press_key",
        "run_omarchy_command",
        "show_browser",
        "start_casting",
        "type_text",
    }
)


@dataclass(frozen=True)
class App:
    name: str
    instructions: str
    description: str
    parameters: dict[str, Any]
    # "tool" or "tool:operation" that would act on another screen.
    elsewhere: frozenset[str] = field(default_factory=frozenset)

    def declaration(self) -> dict[str, Any]:
        return {
            "name": "in_app_action",
            "description": self.description,
            "parameters_json_schema": self.parameters,
            "behavior": "BLOCKING",
        }

    def note(self) -> str:
        return (
            f"\n\nTHIS CALL COMES FROM INSIDE {self.name}. The user is in it now and sees it, not this computer. "
            f"Take what they say as being about it, and act with {TOOL} first. Use other tools only for what is "
            "clearly something else (the weather, a light, a message), and never open an app, a window or a page on "
            f"this computer or another screen in place of an action here.\n{self.instructions}"
        )


def parse(data: Any) -> App | None:
    """The app of a paired device's call, or None. ValueError when malformed."""
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("app must be an object")
    sizes = {"name": 80, "instructions": 8000, "description": 4000}
    text = {key: data.get(key) for key in sizes}
    for key, limit in sizes.items():
        value = text[key]
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise ValueError(f"app.{key} is missing or too long")
    parameters = data.get("parameters")
    if (
        not isinstance(parameters, dict)
        or parameters.get("type") != "object"
        or len(json.dumps(parameters)) > 16000
    ):
        raise ValueError("app.parameters must be a JSON schema of an object")
    elsewhere = data.get("elsewhere") or []
    if (
        not isinstance(elsewhere, list)
        or len(elsewhere) > 40
        or not all(isinstance(item, str) for item in elsewhere)
    ):
        raise ValueError("app.elsewhere must be a list of tool names")
    return App(
        str(text["name"]),
        str(text["instructions"]),
        str(text["description"]),
        parameters,
        frozenset(elsewhere),
    )


class Link:
    """The app's end of one call. `send` posts an event to it from any
    thread and says whether there is a connection to post it on."""

    def __init__(
        self,
        app: App,
        send: Callable[[dict[str, Any]], bool],
        turn: Callable[[], object],
    ) -> None:
        self.app = app
        self._send = send
        self._turn = turn
        self._waiting: dict[str, concurrent.futures.Future[ActionResult]] = {}
        self._lock = threading.Lock()
        self._sent_back: set[tuple[object, str]] = set()

    def run(self, args: dict[str, Any]) -> ActionResult:
        """One action in the app (blocking: a tool thread)."""
        key = uuid.uuid4().hex
        answer: concurrent.futures.Future[ActionResult] = concurrent.futures.Future()
        with self._lock:
            self._waiting[key] = answer
        try:
            event = {"type": "omarchy.tool_call", "id": key, "arguments": dict(args)}
            if not self._send(event):
                return ActionResult(
                    False, f"{self.app.name} is not connected to this call."
                )
            return answer.result(SECONDS)
        except concurrent.futures.TimeoutError:
            return ActionResult(
                False,
                f"{self.app.name} did not answer; nothing was confirmed. Check its state before trying again.",
            )
        finally:
            with self._lock:
                self._waiting.pop(key, None)

    def answered(self, message: dict[str, Any]) -> None:
        """The app's `omarchy.tool_result`. An unknown or late id is ignored."""
        with self._lock:
            answer = self._waiting.pop(str(message.get("id")), None)
        if answer is not None:
            answer.set_result(
                ActionResult(
                    message.get("ok") is True, str(message.get("message") or "")
                )
            )

    def redirect(self, name: str, args: dict[str, Any]) -> ActionResult | None:
        """Sends her back once when a call would act on a screen the user is
        not looking at. The same tool again in that turn runs: they may have
        asked for that screen by name."""
        operation = f"{name}:{args.get('operation')}"
        if name not in _ELSEWHERE and not self.app.elsewhere & {name, operation}:
            return None
        mark = (self._turn(), name)
        if mark in self._sent_back:
            return None
        self._sent_back.add(mark)
        return ActionResult(
            False,
            f"Not run: this acts on another screen, and the user is inside {self.app.name}. If they meant something "
            f"there, call {TOOL} instead. Repeat this call only if they named the computer or that other screen.",
            harness=True,
        )
