"""The wake-word models in a program of their own.

    python -m omarchy_ai.voice.wake_process FD

Scoring every microphone all day takes most of a core. In the daemon it
shared Python's one lock with her voice, and a call broke up whenever the
browser worked as well. RemoteModel has openwakeword's Model
interface, so the detectors (voice/wake.py, voice/satellite.py) only choose
which of the two they load. One helper serves them all, a thread per model;
it ends with the daemon, and is started again if it dies.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque

import numpy as np

log = logging.getLogger("omarchy_ai.voice.wake_process")

LOAD_SECONDS = 60.0  # each model is ~1 s of set-up, more on a busy start
REPLY_SECONDS = 5.0
RETRY_SECONDS = 5.0  # between two attempts to bring a dead helper back
NICE = 5  # behind her voice, before what the daemon starts (priority.CHILD_NICE)
_MAX = 1 << 16
# Of the last ten seconds openwakeword keeps, a frame needs 1760 samples.
RAW_SAMPLES = 4000

enabled = False  # the daemon only: tests and the CLI load models themselves


class _Helper:
    """The one helper process, reached over a control socket."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._control: socket.socket | None = None

    def _start(self) -> socket.socket:
        from . import priority

        if self._control is not None:
            self._control.close()
        if self._proc is not None:
            self._proc.kill()
            self._proc.wait()
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with theirs:
            self._proc = subprocess.Popen(
                [sys.executable, "-m", __name__, str(theirs.fileno())],
                pass_fds=[theirs.fileno()],
                stdin=subprocess.DEVNULL,
            )
        priority.own_nice(self._proc.pid)
        self._control = ours
        log.info("wake word helper started: pid %d", self._proc.pid)
        return ours

    def connect(self) -> socket.socket:
        """A connection for one model."""
        ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        with theirs, self._lock:
            control = self._control
            if control is None or self._proc is None or self._proc.poll() is not None:
                control = self._start()
            try:
                socket.send_fds(control, [b"model"], [theirs.fileno()])
            except OSError:  # it has just died
                socket.send_fds(self._start(), [b"model"], [theirs.fileno()])
        return ours

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    def stop(self) -> None:
        with self._lock:
            if self._control is not None:
                self._control.close()  # the helper ends when this closes
                self._control = None
            if self._proc is not None:
                try:
                    self._proc.wait(5)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait()
                self._proc = None


helper = _Helper()


class RemoteModel:
    """openwakeword.model.Model, scored in the helper."""

    def __init__(self, wakeword_model_paths: list[str]):
        self._paths = [str(path) for path in wakeword_model_paths]
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._retry_at = 0.0
        self.models: dict = {}
        with self._lock:
            self._open()

    def _open(self) -> None:
        link = helper.connect()
        try:
            link.settimeout(LOAD_SECONDS)
            link.send(json.dumps(self._paths).encode())
            answer = json.loads(link.recv(_MAX) or b"{}")
            if "models" not in answer:
                raise RuntimeError(
                    f"wake word model not loaded: {answer.get('error') or 'the helper ended'}"
                )
            link.settimeout(REPLY_SECONDS)
        except BaseException:
            link.close()
            raise
        self.models = dict.fromkeys(answer["models"])
        self._socket = link

    def _ask(self, message: bytes) -> dict | None:
        """The helper's answer; None while it is down (then nothing is heard)."""
        with self._lock:
            if self._socket is None:
                if time.monotonic() < self._retry_at:
                    return None
                self._retry_at = time.monotonic() + RETRY_SECONDS
                try:
                    self._open()
                except (OSError, ValueError, RuntimeError) as error:
                    log.warning("wake word helper is not back yet: %s", error)
                    return None
                log.info("wake word helper is back")
            assert self._socket is not None
            try:
                self._socket.send(message)
                answer = self._socket.recv(_MAX)
                if not answer:
                    raise ConnectionError("it ended")
                return json.loads(answer)
            except (OSError, ValueError) as error:
                # A late answer would be read as the next one's: a new link.
                log.warning("wake word helper lost: %s", error or type(error).__name__)
                self._socket.close()
                self._socket = None
                return None

    def predict(self, samples) -> dict:
        answer = self._ask(b"P" + np.asarray(samples, dtype="<i2").tobytes())
        return answer if answer is not None else dict.fromkeys(self.models, 0.0)

    def reset(self) -> None:
        self._ask(b"R")


def model_class():
    """What a detector loads its models with."""
    if enabled:
        return RemoteModel
    from openwakeword.model import Model

    return Model


# ------------------------------------------------------------- in the helper


def _load(paths: list[str]):
    """openwakeword's Model without its waste: for each frame it copied ten
    seconds of samples into a list to use the last hundredth. That was 40% of the
    work, and held Python's lock against the other models: a speaker's five
    took all of a frame's 80 ms and fell behind."""
    from openwakeword.model import Model

    model = Model(wakeword_model_paths=paths)
    features = model.preprocessor
    features.raw_data_buffer = deque(features.raw_data_buffer, maxlen=RAW_SAMPLES)
    return model


def _serve(link: socket.socket) -> None:
    with link:
        try:
            model = _load(json.loads(link.recv(_MAX)))
        except Exception as error:  # noqa: BLE001 -- the daemon reports it
            link.send(json.dumps({"error": str(error)[:500]}).encode())
            return
        link.send(json.dumps({"models": list(model.models)}).encode())
        while message := link.recv(_MAX):
            if message[:1] == b"R":
                model.reset()
                answer = {}
            else:
                scores = model.predict(np.frombuffer(message[1:], dtype="<i2"))
                answer = {name: float(score) for name, score in scores.items()}
            link.send(json.dumps(answer).encode())


def _connection(link: socket.socket) -> None:
    try:
        _serve(link)
    except OSError:
        pass  # the daemon closed it
    except Exception as error:  # noqa: BLE001 -- closing the link makes it load again
        print(f"wake word helper: {error!r}", file=sys.stderr, flush=True)


def main(fd: int) -> None:
    # A stop of the service signals every process in it at once. Ending on it
    # lost each model's link while the daemon was still closing: it logged
    # them all and started a new helper for its last second (2026-12-25). This process ends when the daemon's end of the
    # socket closes, however the daemon ends.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    from . import wake  # noqa: F401 -- keeps openwakeword's trainer unloaded

    os.nice(NICE)
    sys.setswitchinterval(0.0002)  # a model waits this long for another's Python
    control = socket.socket(fileno=fd)
    while True:
        message, fds, _, _ = socket.recv_fds(control, 16, 1)
        if not message:
            return  # the daemon is gone
        for received in fds:
            threading.Thread(
                target=_connection, args=(socket.socket(fileno=received),), daemon=True
            ).start()


if __name__ == "__main__":
    main(int(sys.argv[1]))
