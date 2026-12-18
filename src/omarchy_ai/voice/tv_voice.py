"""Voice link with a TV or projector outside a screen cast.

While the desktop is mirrored, the Android receiver app streams the TV's
microphone back through WebRTC (voice/tv_mic.py). Without a cast nothing did,
so a TV that showed a page on its own (Forge in Fully Kiosk on the HY300) could
not hear the user. The receiver app now keeps a small voice service for that
time: it streams the microphone here and plays her replies.

The TV connects to the phone bridge (phone/server.py, the LAN port that is
already open): GET /tv-voice over its TLS, with the header X-Omarchy-TV-Key
(~/.config/omarchy-ai/tv-voice-key, handed to the app by adb with the
certificate's fingerprint, which it pins), from a host in tv_voice_hosts
(default: cast_fallback_address's host). The answer is 101, then both sides
send frames of
    1 byte type | 4 bytes big-endian length | payload
  TV -> here    H  hello, JSON {"device": name}
                M  microphone, s16le mono 48 kHz (what tv_mic.py takes)
  here -> TV    A  her speech, s16le mono 24 kHz, played at once
                F  drop what is queued (she was interrupted)
                U  a page on the TV's own screen, JSON {"url": ...} or {"close": true}
                   (the app's HologramActivity: Forge holograms without Fully Kiosk or a
                   screen mirror, while the microphone and her replies keep running)

The microphone goes into the same socket as the cast's TV microphone, so the
desktop wake word (voice/wake.py) hears "Omarchy" from it and the conversation
takes it as its input (voice/gemini_live.py). A conversation woken from the TV
speaks through the TV while the link is up. One TV at a time: a new connection
replaces the old one.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import queue
import secrets
import socket
import ssl
import struct
import threading
from pathlib import Path

from ..config import CONFIG_DIR
from . import tv_mic

log = logging.getLogger("omarchy_ai.voice.tv_voice")

KEY_PATH = CONFIG_DIR / "tv-voice-key"
MAX_FRAME = 64 << 10
MIC_CHUNK = 8192  # tv_mic.Receiver takes at most 8192 bytes per datagram
HEADER = struct.Struct(">cI")
RATE = 16000  # the tv_mic socket that wake.py and the conversation read
POLL_SECONDS = 0.02  # how long a read waits before queued speech goes out


def frame(kind: bytes, payload: bytes = b"") -> bytes:
    return HEADER.pack(kind, len(payload)) + payload


def key(create: bool = True) -> str:
    """The shared key the TV app sends; made on first use (0600)."""
    try:
        return KEY_PATH.read_text().strip()
    except OSError:
        if not create:
            return ""
    value = secrets.token_urlsafe(24)
    KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w") as out:
        out.write(value)
    return value


def allowed_hosts(config) -> set[str]:
    hosts = set(getattr(config, "tv_voice_hosts", None) or [])
    fallback = getattr(config, "cast_fallback_address", None)
    if not hosts and fallback:
        hosts.add(str(fallback).rsplit(":", 1)[0])
    return hosts


def authorized(config, host: str, offered: str) -> bool:
    expected = key(create=False)
    return (
        bool(expected)
        and host in allowed_hosts(config)
        and hmac.compare_digest(offered or "", expected)
    )


class _Connection:
    def __init__(self, sock: socket.socket, host: str):
        self.sock = sock
        self.host = host
        self.device = host
        self.out: queue.Queue[bytes] = queue.Queue(maxsize=400)
        self.closed = threading.Event()

    def send(self, data: bytes) -> bool:
        if self.closed.is_set():
            return False
        try:
            self.out.put_nowait(data)
            return True
        except queue.Full:
            return False

    def drop_queued(self) -> None:
        try:
            while True:
                self.out.get_nowait()
        except queue.Empty:
            pass

    def close(self) -> None:
        if self.closed.is_set():
            return
        self.closed.set()
        try:
            self.sock.close()
        except OSError:
            pass


class Link:
    def __init__(self):
        self._conn: _Connection | None = None
        self._lock = threading.Lock()
        self._dgram = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self._dgram.setblocking(False)
        self.mic_bytes = 0
        self.page: dict | None = None  # shown again when the TV reconnects

    def connected(self) -> bool:
        conn = self._conn
        return conn is not None and not conn.closed.is_set()

    @property
    def device(self) -> str:
        conn = self._conn
        return conn.device if conn else ""

    def play(self, pcm24k: bytes) -> bool:
        """Her speech to the TV; False when no TV is connected."""
        conn = self._conn
        return conn is not None and conn.send(frame(b"A", pcm24k))

    def show(self, page: dict) -> bool:
        """A page on the TV's own screen ({"url": ...}), or {"close": true}; False when no TV
        is connected (the page is still shown once one connects)."""
        self.page = None if page.get("close") else dict(page)
        conn = self._conn
        return conn is not None and conn.send(frame(b"U", json.dumps(page).encode()))

    def flush(self) -> None:
        conn = self._conn
        if conn is not None:
            conn.drop_queued()  # what has not gone out yet
            conn.send(frame(b"F"))  # and what the TV holds

    def _mic(self, pcm: bytes) -> None:
        self.mic_bytes += len(pcm)
        path = str(tv_mic.path(RATE))
        usable = len(pcm) - len(pcm) % 2
        for i in range(0, usable, MIC_CHUNK):
            try:
                self._dgram.sendto(pcm[i : min(i + MIC_CHUNK, usable)], path)
            except OSError:
                return  # nobody listening right now, or the reader is behind: drop

    def serve(self, sock: socket.socket, host: str) -> None:
        """Run one TV connection on the caller's thread until it ends. One thread both reads and
        writes: a TLS socket must not be read and written from two threads at once."""
        conn = _Connection(sock, host)
        with self._lock:
            old, self._conn = self._conn, conn
        if old is not None:
            old.close()
        log.info("TV voice link: %s connected", host)
        buf = bytearray()
        try:
            while not conn.closed.is_set():
                while True:
                    try:
                        data = conn.out.get_nowait()
                    except queue.Empty:
                        break
                    sock.settimeout(5)
                    sock.sendall(data)
                sock.settimeout(POLL_SECONDS)
                try:
                    chunk = sock.recv(65536)
                except (socket.timeout, ssl.SSLWantReadError):
                    continue
                if not chunk:
                    break
                buf += chunk
                while len(buf) >= HEADER.size:
                    kind, size = HEADER.unpack_from(buf)
                    if size > MAX_FRAME:
                        raise ValueError(f"frame of {size} bytes")
                    if len(buf) < HEADER.size + size:
                        break
                    payload = bytes(buf[HEADER.size : HEADER.size + size])
                    del buf[: HEADER.size + size]
                    if kind == b"M":
                        self._mic(payload)
                    elif kind == b"H":
                        try:
                            conn.device = str(
                                json.loads(payload or b"{}").get("device") or host
                            )[:60]
                        except ValueError:
                            pass
                        log.info("TV voice link: %s is %s", host, conn.device)
                        if self.page:
                            conn.send(frame(b"U", json.dumps(self.page).encode()))
        except (OSError, ValueError) as exc:
            log.info("TV voice link: %s: %s", host, exc)
        finally:
            log.info("TV voice link: %s left", host)
            with self._lock:
                if self._conn is conn:
                    self._conn = None
            conn.close()


link = Link()


def fingerprint(key_path: Path) -> str:
    """SHA-256 of the phone bridge's public key (DER SubjectPublicKeyInfo), which the TV app pins.
    The certificate is reissued at each start; the key stays (phone/server.py)."""
    import hashlib
    from cryptography.hazmat.primitives import serialization

    private = serialization.load_pem_private_key(
        Path(key_path).read_bytes(), password=None
    )
    spki = private.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return hashlib.sha256(spki).hexdigest()


KEEP_ALIVE_SECONDS = 60
PAUSE_PATH = CONFIG_DIR / "tv-voice-paused"  # present: keep_alive leaves the TV alone


def _adb_target(config) -> str | None:
    fallback = getattr(config, "cast_fallback_address", None)
    return str(fallback) if fallback else None


def _route_address(tv_host: str) -> str | None:
    """This computer's address as the TV sees it (the interface that routes to it)."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((tv_host, 9))
        return probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()


def start_on_tv(config) -> bool:
    """Open the TV app's voice link over adb (after a reboot or an update), with its settings.
    The settings go as intent extras to a screen only the adb shell may open."""
    import shutil
    import subprocess
    from ..phone import server as phone_server

    target = _adb_target(config)
    if not target or shutil.which("adb") is None:
        return False
    bridge_host = _route_address(target.rsplit(":", 1)[0])
    if not bridge_host:
        return False
    try:
        pin = fingerprint(phone_server._KEY_PATH)
        subprocess.run(["adb", "connect", target], capture_output=True, timeout=10)
        # The voice service opens the hologram screen from the background (U frames).
        subprocess.run(
            [
                "adb",
                "-s",
                target,
                "shell",
                "appops",
                "set",
                "ai.omarchy.receiver",
                "SYSTEM_ALERT_WINDOW",
                "allow",
            ],
            capture_output=True,
            timeout=10,
        )
        done = subprocess.run(
            [
                "adb",
                "-s",
                target,
                "shell",
                "am",
                "start",
                "-n",
                "ai.omarchy.receiver/.VoiceLinkActivity",
                "--es",
                "host",
                bridge_host,
                "--ei",
                "port",
                str(config.phone_bridge_port),
                "--es",
                "key",
                key(),
                "--es",
                "pin",
                pin,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        log.info("TV voice link: could not start it on %s: %s", target, exc)
        return False
    ok = done.returncode == 0 and "Error" not in (done.stdout + done.stderr)
    log.info(
        "TV voice link: asked %s to connect%s",
        target,
        "" if ok else f" (failed: {done.stderr.strip()[:200]})",
    )
    return ok


async def keep_alive(config) -> None:
    """While its link is down, ask the TV to open it again every minute (adb; a TV that is off
    just does not answer)."""
    import asyncio

    while True:
        await asyncio.sleep(KEEP_ALIVE_SECONDS)
        if not link.connected() and not PAUSE_PATH.exists():
            await asyncio.to_thread(start_on_tv, config)
