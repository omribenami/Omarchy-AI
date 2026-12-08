"""Passwords: kept out of every file and log, and supplied to SSH by the harness.

Real case 2026-09-27 18:55: the user said "User: <login> Pass: <password>" on
a phone call so she could SSH to one of their servers. The password was
then stored in plain text in conversation_history.jsonl, and she still could
not use it (no sshpass; the saved Sudo Access password only fed `sudo -S`).

- A password the user speaks or types ("pass: X", "password is X") is
  captured from the transcript into GNOME Keyring (`capture_spoken`) and
  replaced by "[password]" wherever it would be written (`redact`): the
  conversation history, task files, the agenda and the daemon's log.
- SSH that needs a password runs as `sshpass <cmd>` or `ssh-copy-id`: the
  harness strips any literal password from the command (`sanitize_command`,
  before it is classified, recorded or shown for approval) and answers the
  password prompt itself through SSH_ASKPASS (`ssh_env`, execution/askpass.py)
  with the spoken password, else the saved Sudo Access password (the user's
  "same password as root"). The password never enters a command line, a
  model tool argument, or a file.

What is masked (`known_secrets`): the saved Sudo Access password, the spoken
password, every MyApi vault value handed to a program on this machine, and
the assistant's own API key files (`key_files`). Where (`redact`, and
`redact_value` for JSON-shaped data): every log sink, the effect journal,
each tool result before a model sees it (execution/runner.py), every Gateway
request (chat, Jev, TTS: voice/omarchy.py), the task model's prompts
(runtime/llm.py), typed chat lines, phone pushes and replies, task files and
saved command output, the agenda and its inbox, and the conversation
history. If one leaked anyway, `rotate_on_leak()` says what to change.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import sys
import threading
import time
from pathlib import Path

from . import sudo_approval

_SPOKEN_ATTRIBUTES = ("application", "omarchy-ai", "purpose", "spoken-password")
_SPOKEN_LABEL = "Omarchy AI password the user gave for a login"
MASK = "[password]"
_MIN_SECRET = 4
_MIN_KEY = 12  # an API key file's value; shorter content is not a key
_CACHE_SECONDS = 60

# "pass: X", "password is X", "pwd=X", "contraseña: X", "пароль: X". Without an
# explicit separator the value must look like a password (digit or symbol),
# so "password manager" or "same password as root" capture nothing. The
# word for "password" (and a short "is") in many languages, so a spoken
# password is kept and masked whatever language the user speaks.
_KEYWORDS = (
    "password",
    "passwd",
    "pass",
    "pwd",
    "passcode",
    "passwort",
    "kennwort",
    "contraseña",
    "contrasena",
    "clave",
    "mot de passe",
    "senha",
    "wachtwoord",
    "hasło",
    "haslo",
    "heslo",
    "jelszó",
    "parola",
    "parolă",
    "lozinka",
    "salasana",
    "lösenord",
    "losenord",
    "adgangskode",
    "passord",
    "şifre",
    "sifre",
    "κωδικός",
    "пароль",
    "парола",
    "סיסמה",
    "סיסמא",
    "كلمة المرور",
    "كلمة السر",
    "رمز عبور",
    "पासवर्ड",
    "密码",
    "密碼",
    "パスワード",
    "비밀번호",
    "mật khẩu",
    "kata sandi",
    "kata laluan",
    "รหัสผ่าน",
)
_IS = (
    "is",
    "es",
    "est",
    "ist",
    "é",
    "è",
    "jest",
    "är",
    "er",
    "on",
    "היא",
    "هي",
    "это",
    "是",
    "は",
)
_KEYWORD = (
    "(?:"
    + "|".join(
        re.escape(k).replace(r"\ ", r"\s+")
        for k in sorted(_KEYWORDS, key=len, reverse=True)
    )
    + ")"
)
_SEP = "(?:" + "|".join(re.escape(w) for w in _IS) + "|:|：|=)"
_SPOKEN = re.compile(
    rf"(?i)(?<![\w-]){_KEYWORD}(?![\w-])(?P<sep>\s*{_SEP}\s*|\s+)[\"'“”]?(?P<value>[^\s\"'“”]{{{_MIN_SECRET},128}})"
)
_NOT_A_PASSWORD = {
    "for",
    "to",
    "as",
    "is",
    "the",
    "a",
    "an",
    "my",
    "your",
    "our",
    "same",
    "saved",
    "correct",
    "wrong",
    "that",
    "this",
    "it",
    "and",
    "or",
    "in",
    "on",
    "of",
    "with",
    "manager",
    "prompt",
    "field",
    "again",
    "please",
    "needed",
    "required",
    "reset",
    "change",
    "protected",
    "less",
}

_lock = threading.Lock()
_cache: tuple[float, list[str]] = (0.0, [])
_loaded = (
    False  # the list was read at least once: later refreshes happen in the background
)
_refreshing = False


def _run(args: list[str], password: str | None = None):
    return sudo_approval._run(args, password=password)


def spoken_password() -> str | None:
    try:
        result = _run(["lookup", *_SPOKEN_ATTRIBUTES])
    except OSError:
        return None
    value = result.stdout.rstrip("\n") if result.returncode == 0 else ""
    return value or None


def store_spoken(password: str) -> bool:
    global _cache
    if not password or len(password) < _MIN_SECRET or password == spoken_password():
        return False
    try:
        result = _run(
            ["store", f"--label={_SPOKEN_LABEL}", *_SPOKEN_ATTRIBUTES],
            password=password,
        )
    except OSError:
        return False
    with _lock:
        # Masked from this moment; the next read refreshes the rest.
        _cache = (0.0, [*_cache[1], password])
    return result.returncode == 0


def ssh_password() -> str | None:
    """For an SSH password prompt: what the user said, else the saved Sudo
    Access password (only while Sudo Access is enabled)."""
    spoken = spoken_password()
    if spoken:
        return spoken
    try:
        from ..config import load_config

        if not load_config().sudo_access_enabled:
            return None
    except Exception:  # noqa: BLE001
        return None
    return sudo_approval.retrieve()


def key_files() -> list[Path]:
    """The assistant's own API key files (the OpenAI, Gemini and Gateway
    keys, any other *key* file in its config dir). Tests replace this
    (tests/no_live_desktop.py), so no test reads the user's real keys."""
    from .. import config

    found = [
        config.OMARCHY_KEY_PATH,
        config.GEMINI_KEY_PATH,
        config.VERCEL_GATEWAY_KEY_PATH,
        config.LEGACY_KEY_PATH,
    ]
    try:
        found += sorted(p for p in config.CONFIG_DIR.glob("*key*") if p.is_file())
    except OSError:
        pass
    return list(dict.fromkeys(found))


def _key_values() -> list[str]:
    values = []
    for path in key_files():
        try:
            if not path.is_file() or path.stat().st_size > 8192:
                continue
            value = path.read_text(errors="replace").strip()
        except OSError:
            continue
        if len(value) >= _MIN_KEY and not any(c.isspace() for c in value):
            values.append(value)
    return values


def _read_secrets() -> None:
    global _cache, _loaded, _refreshing
    try:
        values = []
        from ..composio.client import _read as composio_project

        project_key = composio_project().get("api_key")
        if isinstance(project_key, str) and len(project_key) >= _MIN_SECRET:
            values.append(project_key)
        try:
            values += _key_values()
        except Exception:  # noqa: BLE001
            pass
        for getter in (sudo_approval.retrieve, spoken_password):
            try:
                value = getter()
            except Exception:  # noqa: BLE001
                value = None
            if value and len(value) >= _MIN_SECRET:
                values.append(value)
        try:  # site logins kept for sign_in (execution/site_login.py)
            from .site_login import saved_passwords

            values += [v for v in saved_passwords() if len(v) >= _MIN_SECRET]
        except Exception:  # noqa: BLE001
            pass
        try:  # MyApi vault values a program was given (myapi/vault.py)
            from ..myapi import vault

            values += [v for v in vault.revealed_values() if len(v) >= _MIN_SECRET]
        except Exception:  # noqa: BLE001
            pass
        with _lock:
            _cache, _loaded = (time.monotonic(), values), True
    finally:
        with _lock:
            _refreshing = False


def known_secrets() -> list[str]:
    """The saved passwords, cached briefly (redaction runs on every log line).

    Only the first read waits. After that an expired list is still returned
    at once and re-read in the background: reading it takes 1-3 s (the vault
    values are fetched over the network), and it used to run inside whichever
    log call came first each minute -- on the conversation's event loop, so a
    phone call took 3.6-4.3 s to set up instead of 0.3 s (2026-10-11)."""
    global _refreshing
    with _lock:
        if time.monotonic() - _cache[0] < _CACHE_SECONDS:
            return _cache[1]
        loaded, start = _loaded, not _refreshing
        if start:
            _refreshing = True
    if not loaded:
        if start:
            _read_secrets()
    elif start:
        threading.Thread(
            target=_read_secrets, daemon=True, name="known-secrets"
        ).start()
    with _lock:
        return _cache[1]


def _spoken_values(text: str) -> list[str]:
    values = []
    for match in _SPOKEN.finditer(text or ""):
        # Only ":" or "=" says "the value follows"; after a word ("is", "es",
        # "ist") it must look like a password, as with no separator at all:
        # "la contraseña es segura" / "the password is secure" is no password.
        explicit = any(c in match.group("sep") for c in ":：=")
        value = (
            match.group("value")
            if match.group("sep").strip()
            else match.group("value").rstrip(".,;!?")
        )
        if value.lower() in _NOT_A_PASSWORD or len(value) < _MIN_SECRET:
            continue
        if not explicit and not re.search(r"[\d\W_]", value):
            continue
        values.append(value)
    return values


def redact(text: str, *, speech: bool = False) -> str:
    """Mask saved passwords (also JSON-escaped); with `speech`, also a
    password stated in the text ("pass: X")."""
    if not text:
        return text
    secrets = list(known_secrets())
    if speech:
        secrets += _spoken_values(text)
    for secret in sorted(set(secrets), key=len, reverse=True):
        text = text.replace(secret, MASK)
        escaped = json.dumps(secret, ensure_ascii=False)[1:-1]
        if escaped != secret:
            text = text.replace(escaped, MASK)
    return text


def redact_value(value, *, speech: bool = False):
    """`redact` on every string in JSON-shaped data (dict keys are left as
    they are), for a payload that is sent or stored as structured data."""
    if isinstance(value, str):
        return redact(value, speech=speech)
    if isinstance(value, dict):
        return {k: redact_value(v, speech=speech) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(redact_value(v, speech=speech) for v in value)
    return value


def for_speech(text: str) -> str:
    """What may be said aloud, shown on a screen or put in front of a model
    as the user's words: saved secrets and a stated password ("pass: X")
    masked. Never fails (keyring trouble must not stop a reply)."""
    try:
        return redact(text, speech=True)
    except Exception:  # noqa: BLE001
        return text


# ── If one leaked ──────────────────────────────────────────────────────────

LEAK_SOURCES = ("sudo", "spoken", "vault", "api_key")
_ROTATE = {
    "sudo": "The Sudo Access password: change it with `passwd`, then save the new one in Assistant Settings > "
    "Sudo Access (or turn Sudo Access off).",
    "spoken": "A password you said or typed for a login: change it on that machine or account, then forget the "
    "old one here: `secret-tool clear application omarchy-ai purpose spoken-password`.",
    "vault": "A MyApi vault token: revoke it at its service and store the new value in the MyApi vault "
    "(myapiai.com); then refresh the cached copy: `omarchy-ai-vault get --fresh NAME`.",
    "api_key": "An API key (OpenAI, Gemini, Vercel AI Gateway): revoke it in the provider's dashboard, create a "
    "new one and save it in Assistant Settings, which restarts the assistant with it.",
}


def rotate_on_leak(sources=None) -> str:
    """What to do when a secret may have leaked (for `omarchy-ai doctor`):
    rotate it at its source, then clear the copies the assistant keeps.
    `sources`: some of LEAK_SOURCES (all when None)."""
    chosen = [s for s in (sources or LEAK_SOURCES) if s in _ROTATE] or list(
        LEAK_SOURCES
    )
    lines = [
        "A secret may have leaked. Rotate it first: masking stops new copies, not old ones."
    ]
    lines += [f"- {_ROTATE[s]}" for s in chosen]
    lines.append(
        "- Then delete the old copies: the logs (~/.local/state/omarchy-ai/logs and "
        "`journalctl --user -u omarchy-ai`), and conversation_history.jsonl, conversations/, tasks/, "
        "agenda_inbox.jsonl and effects.jsonl under ~/.local/state/omarchy-ai."
    )
    return "\n".join(lines)


def capture_spoken(text: str) -> bool:
    """Keep a password the user just said, so SSH can use it and redaction
    can mask it everywhere. Called on each transcript fragment of an
    utterance; the last (complete) value wins."""
    values = _spoken_values(text)
    return bool(values) and store_spoken(values[-1])


# ── SSH ────────────────────────────────────────────────────────────────────

_SSHPASS = re.compile(
    r"(?<![\w/.-])sshpass\s+(?P<opt>-p\s*(?:'[^']*'|\"[^\"]*\"|\S+)|-e|-f\s*\S+|-d\s*\d+)\s+"
)
_SSH_WORDS = re.compile(r"(?<![\w/.-])(?:sshpass|ssh-copy-id)(?![\w-])")


def sanitize_command(command: str) -> str:
    """`sshpass -p SECRET cmd` -> `sshpass cmd` (the password is captured into
    the keyring first), so a literal password never reaches a record, an
    approval, a log or a terminal."""

    def strip(match: re.Match) -> str:
        opt = match.group("opt")
        if opt.startswith("-p"):
            try:
                value = shlex.split(opt[2:].strip())[0]
            except (ValueError, IndexError):
                value = opt[2:].strip().strip("'\"")
            # Kept only when the user has not stated one: the model's literal
            # may be misheard or invented, and must never replace what the
            # user said (found testing 2026-09-27: a made-up literal did).
            if value and spoken_password() is None:
                store_spoken(value)
        return "sshpass "

    return _SSHPASS.sub(strip, command or "")


def needs_password(command: str) -> bool:
    return bool(_SSH_WORDS.search(command or ""))


def askpass_helper() -> str:
    """An executable SSH_ASKPASS in the private runtime dir (0700)."""
    from ..config import RUNTIME_DIR

    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    try:
        RUNTIME_DIR.chmod(0o700)
    except OSError:
        pass
    path = Path(RUNTIME_DIR) / "askpass.sh"
    body = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m omarchy_ai.execution.askpass "$@"\n'
    if not path.exists() or path.read_text() != body:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(body)
        tmp.chmod(0o700)
        os.replace(tmp, path)
    return str(path)


def _unwrap(command: str) -> str:
    """`sshpass cmd` runs cmd: sshpass is only the marker for "log in with
    the password" (it is not installed here)."""
    return re.sub(r"(?<![\w/.-])sshpass\s+", "", command)


def ssh_env(command: str, env: dict) -> tuple[str, dict]:
    """The command to run and its environment, with the harness answering
    SSH's password prompt."""
    if not needs_password(command):
        return command, env
    env = dict(env)
    env.update(SSH_ASKPASS=askpass_helper(), SSH_ASKPASS_REQUIRE="force")
    env.setdefault("DISPLAY", ":0")
    return _unwrap(command), env


def ssh_terminal_command(command: str) -> str:
    """The same for a command typed into an assistant terminal (tmux)."""
    command = sanitize_command(command)
    if not needs_password(command):
        return command
    return (
        f"SSH_ASKPASS={shlex.quote(askpass_helper())} SSH_ASKPASS_REQUIRE=force DISPLAY=${{DISPLAY:-:0}} "
        + _unwrap(command)
    )


class RedactingFilter(logging.Filter):
    """Masks saved passwords in every log record (the daemon logs tool calls
    with their arguments). It is on every sink (core/logs.py); a record is
    masked once, by the first sink's filter, and the others see it masked.
    A traceback is masked too."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "omarchy_redacted", False):
            return True
        try:
            message = record.getMessage()
            masked = redact(
                message, speech=True
            )  # a stated "pass: X" too, before it is captured
            if masked != message:
                record.msg, record.args = masked, None
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact(record.exc_text, speech=True)
            record.omarchy_redacted = True
        except Exception:  # noqa: BLE001 -- logging must never fail
            pass
        return True
