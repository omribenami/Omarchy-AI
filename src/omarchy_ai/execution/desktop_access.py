"""Unlock before requested desktop work on an authenticated conversation."""

from typing import Any, Callable

from ..core import identities
from .actions import desktop

# These calls need the interactive desktop. API and smart-home work does not.
DESKTOP_TOOLS = frozenset(
    {
        "desktop_task",
        "type_text",
        "press_key",
        "submit_sudo_password",
        "describe_screen",
        "focus_window",
        "open_terminal",
    }
)


def execute(
    owner: object, run: Callable[[str, dict], Any], name: str, args: dict
) -> Any:
    """Runs inside the input guard and tool deadline, before any desktop input."""
    authorized = (
        bool(getattr(owner, "from_paired_phone", False))
        or identities.current().recognized_owner
    )
    if authorized and name in DESKTOP_TOOLS and desktop._screen_locked() is True:
        result = desktop.unlock_screen_for_paired_phone()
        if not result.ok:
            return result
        # Never send the original input to a remaining or unknown lock screen.
        if desktop._screen_locked() is not False:
            return desktop.ActionResult(
                False,
                "Could not verify the screen is unlocked; desktop work has not run.",
            )
    return run(name, args)
