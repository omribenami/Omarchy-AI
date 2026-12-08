"""The TV voice link (voice/tv_voice.py): who may connect, the microphone reaching the TV-mic
socket, and her speech going back."""
from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

from omarchy_ai.voice import tv_mic, tv_voice


def test_only_the_tv_with_the_key(tmp_path, monkeypatch):
    monkeypatch.setattr(tv_voice, "KEY_PATH", tmp_path / "tv-voice-key")
    cfg = SimpleNamespace(cast_fallback_address="192.168.1.86:5555", tv_voice_hosts=None)
    assert not tv_voice.authorized(cfg, "192.168.1.86", "anything")      # no key made yet
    key = tv_voice.key()
    assert (tmp_path / "tv-voice-key").stat().st_mode & 0o777 == 0o600
    assert tv_voice.authorized(cfg, "192.168.1.86", key)
    assert not tv_voice.authorized(cfg, "192.168.1.99", key)
    assert not tv_voice.authorized(cfg, "192.168.1.86", key + "x")
    cfg.tv_voice_hosts = ["10.0.0.5"]
    assert tv_voice.authorized(cfg, "10.0.0.5", key) and not tv_voice.authorized(cfg, "192.168.1.86", key)


def test_microphone_in_and_speech_out(tmp_path, monkeypatch):
    mic_path = tmp_path / "tv-mic.sock"
    monkeypatch.setattr(tv_mic, "path", lambda rate: mic_path)
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    receiver.bind(str(mic_path))
    receiver.settimeout(2)
    link = tv_voice.Link()
    tv, desk = socket.socketpair()
    server = threading.Thread(target=link.serve, args=(desk, "192.168.1.86"), daemon=True)
    server.start()

    tv.sendall(tv_voice.frame(b"H", b'{"device": "HY300Pro"}'))
    pcm = bytes(range(256)) * 80                                  # 20480 bytes: three datagrams
    tv.sendall(tv_voice.frame(b"M", pcm))
    got = b""
    while len(got) < len(pcm):
        part = receiver.recv(9000)
        assert len(part) <= tv_voice.MIC_CHUNK
        got += part
    assert got == pcm
    deadline = time.monotonic() + 2
    while not link.connected() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert link.connected() and link.device == "HY300Pro"

    assert link.play(b"\x01\x02" * 100)
    link.flush()
    tv.settimeout(2)
    data = b""
    want = len(tv_voice.frame(b"F"))
    while not data.endswith(tv_voice.frame(b"F")):
        data += tv.recv(4096)
    assert data.endswith(tv_voice.frame(b"F")) and len(data) >= want

    tv.close()
    server.join(2)
    assert not link.connected() and not link.play(b"\x00\x00")
    receiver.close()


def test_a_new_tv_replaces_the_old(tmp_path, monkeypatch):
    monkeypatch.setattr(tv_mic, "path", lambda rate: tmp_path / "none.sock")
    link = tv_voice.Link()
    first_tv, first = socket.socketpair()
    second_tv, second = socket.socketpair()
    threading.Thread(target=link.serve, args=(first, "a"), daemon=True).start()
    time.sleep(0.1)
    threading.Thread(target=link.serve, args=(second, "b"), daemon=True).start()
    time.sleep(0.1)
    assert link.connected()
    first_tv.settimeout(1)
    assert first_tv.recv(10) == b""                                # the old one was closed
    first_tv.close()
    second_tv.close()
