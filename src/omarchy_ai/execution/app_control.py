"""Controls inside the focused application, through agent-desktop.

agent-desktop (github.com/vercel-labs/agent-desktop) reads an application's
AT-SPI accessibility tree and acts on its elements by ref, headless: no
pointer, no keystrokes. desktop_jev owns the decisions; this module only
reads elements and runs the one operation it was handed.

One control path per thing: Hyprland (actions/windows.py) keeps windows,
workspaces and focus, wtype keeps keys and text, the browser tools keep
Chromium. This module reaches only what those cannot: the buttons, menu
items, switches and expanders inside the focused native window.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

from .actions import ActionResult
from .desktop_env import desktop_env

log = logging.getLogger(__name__)

# Operation -> (agent-desktop command, the action the element must advertise).
# check/uncheck rather than toggle: both are idempotent, so a repeated
# decision cannot flip a switch back.
OPERATIONS = {
    "app_click": ("click", "Click"),
    "app_check": ("check", "Toggle"),
    "app_uncheck": ("uncheck", "Toggle"),
    "app_expand": ("expand", "Expand"),
    "app_collapse": ("collapse", "Collapse"),
}
# A Choice carries at most 255 options; one is "none".
MAX_ELEMENTS = 254
# A sheet, alert or menu owns input while it is up and its window marks the
# rest offscreen: read it instead of the window.
_OVERLAYS = ("alert", "sheet", "menu")
_TIMEOUT = 8
# GTK4 nests controls well past agent-desktop's default depth of 10.
_DEPTH = 40
# Named elements nothing can act on (cells, headers, labels): evidence for
# whether a goal is met, never targets.
_CONTEXT = 80
_TOGGLES = re.compile(r"switch|check|toggle|radio", re.I)


def binary() -> str | None:
    configured = os.environ.get("AGENT_DESKTOP_BIN")
    if configured:
        return configured if os.access(configured, os.X_OK) else None
    found = shutil.which("agent-desktop")
    if found:
        return found
    # scripts/install-agent-desktop.sh's launcher, when the service PATH lacks ~/.local/bin.
    installed = Path.home() / ".local/bin/agent-desktop"
    return str(installed) if os.access(installed, os.X_OK) else None


def call(*argv: str, timeout: float = _TIMEOUT) -> dict | None:
    """One agent-desktop envelope ({ok, data|error}), or None when it did not answer."""
    program = binary()
    if program is None:
        return None
    try:
        done = subprocess.run(
            [program, *argv],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=desktop_env(),
        )
        envelope = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return envelope if isinstance(envelope, dict) and "ok" in envelope else None


def _active_window() -> dict | None:
    try:
        done = subprocess.run(
            ["hyprctl", "activewindow", "-j"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            env=desktop_env(),
        )
        window = json.loads(done.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return (
        window
        if isinstance(window, dict) and isinstance(window.get("pid"), int)
        else None
    )


def _elements(tree: dict) -> tuple[list[dict], list[str]]:
    """Operable elements, and the other named ones as read-only context."""
    found, context = [], []

    def walk(node, path):
        if not isinstance(node, dict):
            return
        label = f"{node.get('role')}" + (
            f' "{node["name"]}"' if node.get("name") else ""
        )
        # Keyboard focus moves on its own; it is no evidence of an operation.
        states = [state for state in node.get("states") or [] if state != "focused"]
        # A switch reports only "checked"; without "unchecked" off reads as unknown.
        if _TOGGLES.search(str(node.get("role"))) and "checked" not in states:
            states.append("unchecked")
        actions = [
            a
            for a in node.get("available_actions") or []
            if a in {need for _, need in OPERATIONS.values()}
        ]
        # GTK switches advertise only Click; agent-desktop's check/uncheck read
        # their state and press them only when needed.
        if (
            _TOGGLES.search(str(node.get("role")))
            and "Click" in actions
            and "Toggle" not in actions
        ):
            actions.append("Toggle")
        if (
            node.get("ref_id")
            and actions
            and not {"disabled", "hidden", "offscreen"} & set(states)
        ):
            element = {
                "ref": node["ref_id"],
                "role": node.get("role"),
                "name": node.get("name") or node.get("description") or "",
                "where": " > ".join(path[-3:]) or "top level",
                "actions": actions,
            }
            if states:
                element["states"] = states
            if node.get("value") not in (None, ""):
                element["holds"] = str(node["value"])[:60]
            found.append(element)
        elif node.get("name") and not {"hidden", "offscreen"} & set(states):
            context.append(label + (f" [{', '.join(states)}]" if states else ""))
        # An unnamed group says where it is only by its widget id (path_bar,
        # action_bar); generated ids (___object_7___) say nothing.
        widget = (node.get("native_id") or {}).get("value")
        if (
            not node.get("name")
            and isinstance(widget, str)
            and re.fullmatch(r"[A-Za-z][\w-]{2,40}", widget)
        ):
            label = f"{node.get('role')} {widget}"
        elif not node.get("name"):
            label = None
        for child in node.get("children") or []:
            walk(child, path + [label] if label else path)

    walk(tree, [])
    return found, context


def observe() -> dict | None:
    """The focused window's actionable elements, or None when it exposes none
    (a terminal, Chromium without its accessibility flag, no agent-desktop)."""
    if binary() is None:
        return None
    window = _active_window()
    if window is None:
        return None
    apps = call("list-apps")
    names = [
        a.get("name")
        for a in ((apps or {}).get("data") or {}).get("apps") or []
        if isinstance(a, dict) and a.get("pid") == window["pid"] and a.get("name")
    ]
    if not apps or not apps.get("ok") or len(names) != 1:
        return None
    app = str(names[0])
    target = ["--app", app]
    surfaces = call("list-surfaces", "--app", app)
    kinds = [
        s.get("type")
        for s in ((surfaces or {}).get("data") or {}).get("surfaces") or []
        if isinstance(s, dict)
    ]
    windows = [
        s
        for s in ((surfaces or {}).get("data") or {}).get("surfaces") or []
        if isinstance(s, dict) and s.get("type") == "window"
    ]
    if len(windows) > 1:
        # Hyprland's focused window, by title; agent-desktop ids are opaque.
        same = [s for s in windows if s.get("title") == window.get("title")]
        if len(same) != 1 or not same[0].get("id"):
            return None
        target += ["--window-id", same[0]["id"]]
    surface = next((kind for kind in _OVERLAYS if kind in kinds), "window")
    snapshot = call(
        "snapshot",
        *target,
        *(["--surface", surface] if surface != "window" else []),
        "-i",
        "--compact",
        "--max-depth",
        str(_DEPTH),
    )
    data = (snapshot or {}).get("data") if (snapshot or {}).get("ok") else None
    if not isinstance(data, dict) or not isinstance(data.get("tree"), dict):
        return None
    elements, context = _elements(data["tree"])
    return {
        "app": app,
        "pid": window["pid"],
        "window": str(window.get("title", ""))[:300],
        "surface": surface,
        "elements": elements[:MAX_ELEMENTS],
        "truncated": len(elements) > MAX_ELEMENTS,
        "also_shown": [text[:120] for text in context[:_CONTEXT]],
        "complete": bool(data.get("complete", True)),
    }


def identity(element: dict) -> dict:
    """What an element is, apart from its snapshot-bound ref and its state."""
    return {
        "role": element.get("role"),
        "name": element.get("name"),
        "where": element.get("where"),
    }


def act(operation: str, args: dict) -> ActionResult:
    command, _ = OPERATIONS[operation]
    ref = args.get("ref")
    if not isinstance(ref, str) or not ref.startswith("@"):
        return ActionResult(False, "agent-desktop needs a qualified element ref")
    envelope = call(command, ref)
    if envelope is None:
        return ActionResult(False, "agent-desktop did not answer")
    if not envelope.get("ok"):
        error = envelope.get("error") or {}
        return ActionResult(
            False,
            f"{error.get('code', 'ERROR')}: {str(error.get('message', ''))[:200]}",
        )
    delivery = ((envelope.get("data") or {}).get("disposition") or {}).get(
        "delivery", ""
    )
    return ActionResult(True, json.dumps({"command": command, "delivery": delivery}))
