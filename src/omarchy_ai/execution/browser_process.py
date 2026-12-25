"""browser_task's loop in a program of its own.

    python -m omarchy_ai.execution.browser_process FD

Reading a page and choosing the next step is Python work many times a
second. Running it in the daemon can hold the GIL long enough to
delay voice playback. The daemon keeps
what the rest of it shares: one task at a time (browser_jev._task_lock), the
ledger of what she opened (execution/tidy.py), the stop, and alerts. The
helper asks for those over a socket, one JSON message per line:

    daemon -> helper  run, cancel, forget (a closed tab), reply
    helper -> daemon  call (with a reply), background, result

It ends with the daemon and is started again when needed.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .actions.base import ActionResult

log = logging.getLogger("omarchy_ai.execution.browser_process")

STOP_SECONDS = 20.0  # a stopped task gets this long to end by itself
LIMIT_SECONDS = 240.0  # past every budget of its own: it hangs


class Unavailable(Exception):
    """The helper could not take the task; nothing ran."""


class _Link:
    """JSON lines both ways."""

    def __init__(self, link: socket.socket):
        self.socket = link
        self._file = link.makefile("rb")
        self._lock = threading.Lock()

    def send(self, message: dict) -> None:
        data = json.dumps(message, ensure_ascii=False).encode() + b"\n"
        with self._lock:
            self.socket.sendall(data)

    def receive(self) -> dict | None:
        """The next message; None when the other side is gone."""
        try:
            line = self._file.readline()
            return json.loads(line) if line else None
        except (OSError, ValueError):
            return None

    def close(self) -> None:
        try:
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.socket.close()


# ------------------------------------------------------------- in the daemon


class Host:
    def __init__(self, command: list[str] | None = None) -> None:
        self.command = command or [sys.executable, "-m", __name__]
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._link: _Link | None = None
        self._inbox: queue.Queue = queue.Queue()

    def start(self) -> _Link:
        from ..core import logs

        with self._lock:
            if self._link is not None and self._proc and self._proc.poll() is None:
                return self._link
            if self._link is not None:
                self._link.close()
            ours, theirs = socket.socketpair()
            level = logging.getLevelName(logging.getLogger().getEffectiveLevel())
            try:
                with theirs:
                    self._proc = subprocess.Popen(
                        [*self.command, str(theirs.fileno())],
                        pass_fds=[theirs.fileno()],
                        stdin=subprocess.DEVNULL,
                        env={
                            **os.environ,
                            "OMARCHY_WORKER_LOG_LEVEL": str(level),
                            **logs.worker_env(),
                        },
                    )
            except OSError as error:
                ours.close()
                raise Unavailable(str(error)) from error
            link = self._link = _Link(ours)
            # A new inbox: nothing from the one before it can answer this one.
            inbox = self._inbox = queue.Queue()

            def read() -> None:
                while (message := link.receive()) is not None:
                    inbox.put(message)
                inbox.put(None)

            threading.Thread(target=read, name="browser-helper", daemon=True).start()
            log.info("browser helper started: pid %d", self._proc.pid)
            return link

    def tell(self, message: dict) -> None:
        """Something the helper should know, if there is one."""
        link = self._link
        if link is not None:
            try:
                link.send(message)
            except OSError:
                pass

    def run(self, args: dict, stopped, on_background) -> ActionResult:
        """One task, start to end. The caller holds the task lock."""
        from ..core import conversations, logs
        from . import tidy

        link = self.start()
        inbox = self._inbox
        try:
            link.send(
                {
                    "type": "run",
                    "args": args,
                    "ledger": tidy.ledger is not None,
                    "conversation": conversations.CURRENT.get(),
                    "log": logs.current(),
                }
            )
        except OSError as error:
            raise Unavailable(str(error)) from error
        began, stopped_at = time.monotonic(), None
        while True:
            try:
                message = inbox.get(timeout=0.25)
            except queue.Empty:
                now = time.monotonic()
                if stopped_at is None and stopped():
                    stopped_at = now
                    self.tell({"type": "cancel"})
                if (
                    stopped_at is not None and now - stopped_at > STOP_SECONDS
                ) or now - began > LIMIT_SECONDS:
                    log.warning("browser helper does not answer; ending it")
                    self.stop()
                    return _lost()
                continue
            if message is None:
                log.warning("browser helper ended during a task")
                self.stop()
                return _lost()
            kind = message.get("type")
            if kind == "result":
                return ActionResult(
                    bool(message["ok"]),
                    str(message["message"]),
                    harness=bool(message.get("harness")),
                )
            if kind == "background":
                on_background()
            elif kind == "call":
                self.tell({"type": "reply", "value": _answer(message)})

    def stop(self) -> None:
        with self._lock:
            link, proc = self._link, self._proc
            self._link = self._proc = None
        if link is not None:
            link.close()
        if proc is not None:
            try:
                proc.wait(1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def _lost() -> ActionResult:
    return ActionResult(
        False,
        "Browser task stopped: the browser helper ended. What it had done until then stays on the page; "
        "completion was not verified. Inspect the page before trying again.",
        harness=True,
    )


def _answer(message: dict) -> Any:
    """What the helper asks of the daemon, on the task's own thread."""
    name, args, given = message["name"], message["args"], message["given"]
    if name == "quota":
        from ..core import quota

        return quota.report(*args, **given)
    from . import tidy

    ledger = tidy.ledger
    if ledger is None:
        return None
    if name == "active":
        return ledger.active
    if name == "get":
        item = ledger.tabs.get(*args)
        return None if item is None else {"keep": item.keep, "reason": item.reason}
    if name in ("begin_browser", "finish_browser", "tab", "expect_focus"):
        getattr(ledger, name)(*args, **given)
    return None


# ------------------------------------------------------------- in the helper


class _Ledger:
    """tidy.ledger as browser_jev uses it, kept by the daemon."""

    def __init__(self, call) -> None:
        self._call = call
        self.tabs = SimpleNamespace(get=self._get)

    def _get(self, target):
        item = self._call("get", target)
        return SimpleNamespace(**item) if item else None

    @property
    def active(self) -> str:
        return self._call("active")

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args, **given: self._call(name, *args, **given)


def serve(link: _Link, run=None) -> None:
    from ..config import load_config
    from ..core import conversations, logs, quota
    from . import browser_jev, tidy

    tasks: queue.Queue = queue.Queue()
    replies: queue.Queue = queue.Queue()

    def call(name: str, *args, **given):
        link.send({"type": "call", "name": name, "args": args, "given": given})
        return replies.get()

    def read() -> None:
        while (message := link.receive()) is not None:
            kind = message.get("type")
            if kind == "run":
                # Taken here, in order with a cancel that follows at once.
                tasks.put((message, browser_jev._cancel_generation))
            elif kind == "cancel":
                browser_jev._cancel_generation += 1
            elif kind == "forget":
                browser_jev.forget_tab(message["target"])
            elif kind == "reply":
                replies.put(message.get("value"))
        os._exit(0)  # the daemon is gone

    setattr(quota, "report", lambda *args, **given: call("quota", *args, **given))
    setattr(browser_jev, "on_background", lambda: link.send({"type": "background"}))
    ledger = _Ledger(call)
    run = run or browser_jev.run_browser_task
    threading.Thread(target=read, daemon=True).start()
    while True:
        message, generation = tasks.get()
        ids = {k: str(v) for k, v in (message.get("log") or {}).items() if v}
        setattr(tidy, "ledger", ledger if message.get("ledger") else None)
        conversations.CURRENT.set(message.get("conversation"))
        with logs.bind_only(ids):
            try:
                result = run(message["args"], load_config(), generation)
            except Exception as error:  # noqa: BLE001 -- as actions.browser words it
                log.exception("browser task failed before execution")
                result = ActionResult(
                    False,
                    f"browser task unavailable; no browser action executed: {error}",
                    harness=True,
                )
        link.send(
            {
                "type": "result",
                "ok": result.ok,
                "message": result.message,
                "harness": result.harness,
            }
        )


def main(fd: int) -> None:
    from ..core import logs

    jsonl = os.environ.get(logs.JSONL_ENV)
    logs.setup(
        os.environ.get("OMARCHY_WORKER_LOG_LEVEL", "INFO"),
        fmt="%(asctime)s %(name)s[browser %(process)d] %(levelname)s %(message)s",
        jsonl_path=Path(jsonl) if jsonl else None,
        rotate=False,
    )
    # Ready before the first task: these take over a second.
    import jev_ultrafast  # noqa: F401

    from ..voice import omarchy  # noqa: F401

    serve(_Link(socket.socket(fileno=fd)))


if __name__ == "__main__":
    main(int(sys.argv[1]))
