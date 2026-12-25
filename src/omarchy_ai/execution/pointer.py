"""A virtual mouse on the live Wayland session (zwlr_virtual_pointer_v1).

Points are logical layout coordinates, as in `hyprctl clients`. The device
is created on the output it points at, so its extents are that output's own.
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from pywayland.client import Display
from pywayland.protocol.wayland import WlOutput, WlPointer, WlSeat

from .desktop_env import desktop_env
from .protocols.wlr_virtual_pointer_unstable_v1 import ZwlrVirtualPointerManagerV1

BUTTONS = {"left": 0x110, "right": 0x111, "middle": 0x112}
_PRESS_SECONDS = 0.03
_SETTLE_SECONDS = 0.02  # the application sees the pointer arrive before the press
_SCROLL_STEP = 15.0
_lock = threading.Lock()


class PointerError(RuntimeError):
    """The virtual pointer could not be used; nothing was pressed."""


def _socket() -> str:
    env = desktop_env()
    name = env.get("WAYLAND_DISPLAY")
    if not name:
        raise PointerError("No Wayland session")
    return name if name.startswith("/") else os.path.join(env["XDG_RUNTIME_DIR"], name)


@contextmanager
def _device(output_name: str) -> Iterator[tuple[Any, Any]]:
    display: Any = Display(_socket())
    try:
        display.connect()
    except Exception as error:
        raise PointerError(f"Wayland connection failed: {error}") from error
    try:
        found: dict[str, Any] = {}
        outputs: dict[str, Any] = {}

        def on_global(registry, name, interface, version):
            if interface == ZwlrVirtualPointerManagerV1.name:
                found["manager"] = registry.bind(
                    name, ZwlrVirtualPointerManagerV1, min(version, 2)
                )
            elif interface == WlSeat.name and "seat" not in found:
                found["seat"] = registry.bind(name, WlSeat, 1)
            elif interface == WlOutput.name and version >= 4:
                proxy = registry.bind(name, WlOutput, 4)
                proxy.dispatcher["name"] = lambda _, value, p=proxy: outputs.update(
                    {value: p}
                )

        registry = display.get_registry()
        registry.dispatcher["global"] = on_global
        display.roundtrip()  # the globals
        display.roundtrip()  # the outputs' names
        if "manager" not in found or "seat" not in found:
            raise PointerError("The compositor offers no virtual pointer")
        if output_name not in outputs:
            raise PointerError(f"No output named {output_name}")
        device = found["manager"].create_virtual_pointer_with_output(
            found["seat"], outputs[output_name]
        )
        try:
            yield display, device
        finally:
            device.destroy()
            display.roundtrip()
    finally:
        display.disconnect()


def _now() -> int:
    return int(time.monotonic() * 1000) & 0xFFFFFFFF


def _move(display, device, monitor: dict, x: float, y: float) -> None:
    left, top, width, height = monitor["rect"]
    if not (left <= x < left + width and top <= y < top + height):
        raise PointerError("The point is outside the screen")
    # Tenths of a pixel: the protocol takes whole numbers out of an extent.
    device.motion_absolute(
        _now(),
        round((x - left) * 10),
        round((y - top) * 10),
        round(width * 10),
        round(height * 10),
    )
    device.frame()
    display.roundtrip()
    time.sleep(_SETTLE_SECONDS)


def click(
    monitor: dict, x: float, y: float, button: str = "left", count: int = 1
) -> None:
    code = BUTTONS[button]
    with _lock, _device(monitor["name"]) as (display, device):
        _move(display, device, monitor, x, y)
        for _ in range(count):
            device.button(_now(), code, WlPointer.button_state.pressed)
            device.frame()
            display.roundtrip()
            try:
                time.sleep(_PRESS_SECONDS)
            finally:
                device.button(_now(), code, WlPointer.button_state.released)
                device.frame()
                display.roundtrip()


def scroll(monitor: dict, x: float, y: float, notches: int) -> None:
    """Positive notches scroll down."""
    step = _SCROLL_STEP if notches > 0 else -_SCROLL_STEP
    with _lock, _device(monitor["name"]) as (display, device):
        _move(display, device, monitor, x, y)
        for _ in range(abs(notches)):
            device.axis_source(WlPointer.axis_source.wheel)
            device.axis_discrete(
                _now(),
                WlPointer.axis.vertical_scroll,
                step,
                1 if notches > 0 else -1,
            )
            device.frame()
            display.roundtrip()
            time.sleep(0.01)
