"""Her voice first when the machine is short of CPU.

Builds that share the daemon's cgroup can stall audio processing.

What the daemon starts (builds, workers, tasks) is moved behind it here:
nice 10 against the daemon's own 0. The daemon's threads all stay at 0: a
nicer thread preempted while it holds the GIL would hold up the voice.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("omarchy_ai.voice.priority")

UNIT = "omarchy-ai.service"
CHILD_NICE = 10
CHECK_SECONDS = 2.0
# They carry her voice or the user's; the sound server's own thread is realtime.
AUDIO = (
    "pw-play",
    "pw-record",
    "pw-cat",
    "pw-loopback",
    "parec",
    "pacat",
    "ffmpeg",
    "ffplay",
    "mpv",
)

# Helpers that keep a nice of their own (voice/wake_process.py).
_own_nice: set[int] = set()

_calls = 0
_calls_lock = threading.Lock()


def own_nice(pid: int) -> None:
    _own_nice.add(pid)


def call_started() -> None:
    global _calls
    with _calls_lock:
        _calls += 1


def call_ended() -> None:
    global _calls
    with _calls_lock:
        _calls = max(0, _calls - 1)


def in_call() -> bool:
    """A phone call or a speaker conversation is open."""
    if _calls:
        return True
    satellite = sys.modules.get("omarchy_ai.voice.satellite")
    return satellite is not None and any(
        s._phase == "talk" for s in list(satellite._running.values())
    )


def _own_cgroup() -> Path | None:
    """The daemon's cgroup; None outside its service, where the other
    processes in the group are the user's."""
    try:
        path = Path("/proc/self/cgroup").read_text().strip().rpartition(":")[2]
    except OSError:
        return None
    return (
        Path("/sys/fs/cgroup") / path.lstrip("/") if path.endswith("/" + UNIT) else None
    )


def yield_children(cgroup: Path) -> int:
    """Puts every other program in the cgroup at CHILD_NICE; how many threads changed."""
    changed = 0
    for pid in cgroup.joinpath("cgroup.procs").read_text().split():
        if int(pid) == os.getpid() or int(pid) in _own_nice:
            continue
        try:
            if Path(f"/proc/{pid}/comm").read_text().strip() in AUDIO:
                continue
            for tid in os.listdir(f"/proc/{pid}/task"):  # Linux sets it per thread
                if os.getpriority(os.PRIO_PROCESS, int(tid)) < CHILD_NICE:
                    os.setpriority(os.PRIO_PROCESS, int(tid), CHILD_NICE)
                    changed += 1
        except OSError:  # it ended, or is root's (sudo)
            continue
    return changed


def start() -> None:
    """At daemon start, once everything is loaded."""
    # A waiting thread asks for the GIL after this long (default 5 ms); her
    # audio loop takes it from the others many times a second.
    # With four busy threads a call kept 83% of real time at 1 ms, 100% at 0.2.
    sys.setswitchinterval(0.0002)
    cgroup = _own_cgroup()
    if cgroup is None:
        return

    def watch() -> None:
        while True:
            try:
                yield_children(cgroup)
            except OSError:
                pass
            time.sleep(CHECK_SECONDS)

    threading.Thread(target=watch, daemon=True, name="voice-priority").start()


class Lateness:
    """How late her audio frames left, in the journal while she speaks."""

    LATE = 0.06

    def __init__(self, where: str, every: float = 30.0):
        self.where, self.every = where, every
        self.frames = self.late = 0
        self.worst = 0.0
        self.since = time.monotonic()

    def add(self, seconds: float) -> None:
        self.frames += 1
        self.late += seconds > self.LATE
        self.worst = max(self.worst, seconds)
        if time.monotonic() - self.since >= self.every:
            self.report()

    def report(self) -> None:
        if self.frames:
            log.info(
                "her voice on %s: frames=%d late(>%.0fms)=%d worst=%.0fms",
                self.where,
                self.frames,
                1000 * self.LATE,
                self.late,
                1000 * self.worst,
            )
        self.frames = self.late = 0
        self.worst = 0.0
        self.since = time.monotonic()


class StallWatch:
    """Says in the journal what held up a call's event loop.

    A task on the loop notes the time; a thread looks whether it is late and
    then logs where the loop's thread is and which other threads are at work.
    When the thread itself woke late, something held the GIL in one long call
    (or there was no CPU), and the line says so."""

    BEAT, LATE, PAUSE = 0.03, 0.25, 2.0

    def __init__(self) -> None:
        self.beat = time.monotonic()
        self.thread = threading.get_ident()
        self.done = threading.Event()
        threading.Thread(target=self._watch, daemon=True, name="stall-watch").start()

    async def run(self) -> None:
        import asyncio

        try:
            while True:
                self.beat = time.monotonic()
                await asyncio.sleep(self.BEAT)
        finally:
            self.done.set()

    @staticmethod
    def _runs(tid: int | None) -> bool:
        """On a CPU or waiting for one, not blocked in a read or a lock."""
        try:
            stat = Path(f"/proc/self/task/{tid}/stat").read_text()
        except OSError:
            return False
        return stat.rpartition(")")[2].split()[0] == "R"

    @staticmethod
    def _where(frame) -> str:
        places: list[str] = []
        while frame is not None and len(places) < 4:
            code = frame.f_code
            if (
                "/lib/python3" not in code.co_filename
                or "site-packages" in code.co_filename
            ):
                name = "/".join(Path(code.co_filename).parts[-2:])
                places.append(f"{name}:{frame.f_lineno} {code.co_name}")
            frame = frame.f_back
        return " < ".join(places) or "library code"

    def _watch(self) -> None:
        last, quiet = time.monotonic(), 0.0
        while not self.done.wait(0.05):
            now = time.monotonic()
            own, last = now - last - 0.05, now
            behind = now - self.beat
            if behind < self.LATE or now < quiet:
                continue
            quiet = now + self.PAUSE
            frames = sys._current_frames()
            names = {
                t.ident: t.name
                for t in threading.enumerate()
                if self._runs(t.native_id)
            }
            others = [
                f"{names[ident]}: {self._where(frame)}"
                for ident, frame in frames.items()
                if ident not in (self.thread, threading.get_ident()) and ident in names
            ]
            log.info(
                "call held up %.0fms (watcher itself %.0fms late); call at %s; busy: %s",
                1000 * behind,
                1000 * own,
                self._where(frames.get(self.thread)),
                " | ".join(others)[:1500] or "nothing",
            )
