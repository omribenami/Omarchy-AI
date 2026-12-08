"""CLI backend for the `omarchy-ai.settings` Quickshell panel
(~/.config/omarchy/plugins/omarchy-ai.settings/Panel.qml).

The panel is plain QML/JS with no direct YAML or systemd access — every
read/write of ~/.config/omarchy-ai/config.yaml and every restart decision
goes through this script via Quickshell's `Process` element (the same
"shell out to a real interpreter for real logic" pattern
$OMARCHY_PATH/shell/plugins/panels/dropbox/status.py already uses inside
the shell itself). Always emits one line of JSON on stdout and exits 0 —
callers check the `error` key rather than the exit code, since a QML
`StdioCollector` only has one clean path for "read what came back".
The reply is capped at HELPER_STDOUT_MAX_BYTES; a larger document is
replaced with an error so the panel's producer ceiling is not the first
place a runaway reply is noticed.

Commands:
  get                        -> current settings snapshot + wake model list
  set <key> <json-value>     -> validate, merge one field, write config.yaml,
                                 print the fresh snapshot (same shape as get)
  restart-status             -> {"busy": bool, "reason": str}
  restart                    -> restart omarchy-ai.service iff not busy
  pair-phone / revoke-phones -> phone bridge QR pairing (see phone/server.py);
                                 `pair-phone --person <key>` attaches the phone
  identity-add <key> [name] / identity-remove <key> / identity-rename <key> <name>
  identity-attach-phone <key> <device> / identity-detach-phone <device>
  identity-owner <key|none>  -> the household (core/identities.py); each prints
                                 the snapshot, whose "identities" block is
                                 identities.status()
  connect-myapi               -> exchange an ASC Quick Connect code (env
                                 var OMARCHY_AI_MYAPI_CODE) for a MyApi
                                 identity (see ../myapi/)
  disconnect-myapi           -> delete the local MyApi identity
  myapi-usage                -> per-service call counts (omarchy-ai.myapi panel)
  configure-sudo             -> save persistent Sudo Access in GNOME Keyring
                                 (password read from stdin)
  forget-sudo                -> delete saved Sudo Access from GNOME Keyring
  set-approval-pin           -> save the phone approval PIN (stdin) as a scrypt hash
                                 (see execution/approval_pin.py)
  forget-approval-pin        -> delete it (phone approvals stop working)
  set-github-issue-token     -> save a personal GitHub token (env
                                 GITHUB_ISSUE_TOKEN) used to file issues on
                                 this project's repo (see core/issues.py)
  forget-github-issue-token  -> delete the saved GitHub issue token
  memory-list                -> standing rules, notes and proposals (core/memory.py):
                                 {"memory": {"active", "notes", "proposed", "cap",
                                 "review", "stale", "embeddings"}}
  memory-add [--kind K] <text> / memory-edit <id> <text> / memory-forget <id> /
  memory-confirm [--keep-both] <id>
                             -> change one record; each prints {"memory": ...}
                                 (K: preference, the default, fact or procedure)
  memory-recall <query>      -> the saved notes that match: {"results": [...]}
  memory-stale [--days N]    -> notes not recalled for N (90) days: {"stale"}
  memory-embeddings on|off   -> optional Gateway embeddings for recall (off)
  select-cast-target <addr>  -> manual click in the omarchy-ai.tv-discovery
                                 overlay; runs the real start_casting
  refresh-cast-targets       -> the overlay's "Refresh" button

Only a small, deliberately curated whitelist of Config fields is settable
here (SETTABLE) — not every dataclass field. Internal plumbing
(api_key_path, context_max_chars, instructions, ...) is left out on
purpose; see docs/ADR-0001-architecture.md's settings-menu entry for the
reasoning.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import time

import yaml

from .. import myapi
from ..core import issues
from ..myapi import usage as myapi_usage
from ..voice import control
from ..config import (
    CONFIG_DIR,
    LEGACY_KEY_PATH,
    OMARCHY_KEY_PATH,
    GEMINI_KEY_PATH,
    VERCEL_GATEWAY_KEY_PATH,
    USER_CONFIG_PATH,
    WAKE_MODELS_DIR,
    Config,
    load_config,
)

# Two log lines daemon.py always emits, in this exact wording, at the two
# ends of a conversation's lifetime (src/omarchy_ai/core/daemon.py) — used
# as a cheap, dependency-free "is a conversation active right now" check
# over `journalctl`, the same restart discipline this project's own agents
# have followed by hand all day (see STATUS.md/CLAUDE.md). No new
# state-tracking file needed: the daemon already logs exactly this.
_START_MARKER = "wake word detected, starting live session"
_END_MARKER = "session ended, back to listening"

SERVICE = "omarchy-ai.service"

# The settings panel collects this process's stdout in the long-lived shell.
# Stay under the same ceiling bounded-stdio.sh enforces with `head -c` for
# helper mode, and fail closed instead of emitting a document the panel must
# refuse. Pairing QR JSON is far smaller than this; the cap is for a runaway
# reply, not a normal snapshot.
HELPER_STDOUT_MAX_BYTES = 262144

WATCHDOG_DISPLAY_MODES = ("feed", "visualizer", "both")
TEXT_CHAT_MODES = ("keybinding", "always")
TEXT_CHAT_KEY = "SUPER + CTRL + `"

# This project's own accent, used everywhere else already (Watch Dogs
# overlay, phone bridge page, status dots) — reused here so the pairing QR
# reads as this project's own rather than a generic black-and-white code
# pasted in from qrencode's default. qrencode wants bare RRGGBB, no '#'.
QR_FOREGROUND = "39ff88"
QR_BACKGROUND = "0d1a12"

# name -> (validate_and_normalize(raw_json_value, current_config) -> value, description)
SETTABLE = (
    "provider",
    "custom_wake_model_paths",
    "wake_threshold",
    "watchdog_enabled",
    "sudo_access_enabled",
    "watchdog_display_mode",
    "tasks_hud_on_call",
    "routines_hud_on_call",
    "text_chat_mode",
    "voice",
    "phone_bridge_enabled",
    "myapi_enabled",
    "omarchy_text_model",
    "omarchy_stt_model",
    "omarchy_model_choice",
    "speaker_id_enabled",
)

# A curated set of realtime voices this project has seen documented/used —
# not exhaustive (OpenAI adds voices over time and the daemon doesn't
# validate this field itself, it just passes it through), just enough to
# give the settings panel a sensible picker. The user's own current value
# is always included even if it isn't in this list.
KNOWN_VOICES = [
    "marin",
    "cedar",
    "alloy",
    "ash",
    "ballad",
    "coral",
    "echo",
    "sage",
    "shimmer",
    "verse",
]


class ValidationError(Exception):
    pass


def _wake_models() -> list[dict]:
    """Every *.onnx under WAKE_MODELS_DIR — same glob config.py's own
    default_factory uses, so this list always matches what the daemon
    would auto-discover. Never hardcode model names (they are
    just whatever happens to be installed today)."""
    if not WAKE_MODELS_DIR.is_dir():
        return []
    return [
        {"name": p.name, "path": str(p)} for p in sorted(WAKE_MODELS_DIR.glob("*.onnx"))
    ]


def _voice_fallback(cfg: Config) -> list[dict]:
    """The Gemini provider's models in the order they are tried, and which
    key each one needs (voice/fallback.py). Presence checks only."""
    from ..voice import fallback

    return [
        {
            "model": model,
            "label": fallback.display_name(model),
            "key": "Gateway key" if fallback.via_gateway(model) else "Gemini key",
            "ready": fallback.key_path(cfg, model).is_file(),
        }
        for model in fallback.configured(cfg)
    ]


def _snapshot() -> dict:
    cfg = load_config()
    defaults = Config()
    fields = {name: getattr(cfg, name) for name in SETTABLE}
    default_fields = {name: getattr(defaults, name) for name in SETTABLE}
    voice_options = list(KNOWN_VOICES)
    if cfg.voice not in voice_options:
        voice_options.append(cfg.voice)
    from ..phone.server import paired_count
    from ..execution import approval_pin, sudo_approval

    return {
        "fields": fields,
        "defaults": default_fields,
        "wake_models": _wake_models(),
        "watchdog_display_modes": list(WATCHDOG_DISPLAY_MODES),
        "text_chat_modes": list(TEXT_CHAT_MODES),
        "text_chat_key": TEXT_CHAT_KEY,
        "voice_options": voice_options,
        "config_path": str(USER_CONFIG_PATH),
        "api_key": _api_key_state(),
        "gemini_api_key": {
            "set": GEMINI_KEY_PATH.exists(),
            "path": str(GEMINI_KEY_PATH),
        },
        "vercel_gateway_api_key": {
            "set": VERCEL_GATEWAY_KEY_PATH.exists(),
            "path": str(VERCEL_GATEWAY_KEY_PATH),
        },
        "voice_fallback": _voice_fallback(cfg),
        "github_issue_token": {
            "set": issues.has_token(),
            "path": str(issues.TOKEN_PATH),
        },
        "phone_bridge_paired_count": paired_count(),
        "identities": _identities(cfg),
        "myapi": _myapi_state(),
        "composio": _composio_status(),
        "assistant": control.request("status"),
        "sudo_approval": sudo_approval.status(),
        "approval_pin": approval_pin.status(),
        "memory": _memory(),
    }


def _composio_status() -> dict:
    from ..composio import status
    from ..composio.auth import status as login_status

    return {**status(), **login_status()}


def cmd_composio(args: argparse.Namespace) -> dict:
    from ..composio import Client, ComposioError, disconnect
    from ..composio.connections import setup_link

    try:
        if args.command == "connect-composio":
            from ..composio.auth import begin

            return begin()
        if args.command == "disconnect-composio":
            disconnect()
            return _snapshot()
        if args.command == "composio-setup-link":
            return setup_link()
        # Search plus authorization must fit the settings helper's 20s deadline.
        api = Client(timeout=8)
        if args.command == "composio-services":
            return {
                "services": api.toolkits(
                    getattr(args, "query", ""), connected=not getattr(args, "query", "")
                )
            }
        service = args.service.strip()
        choices = api.toolkits(service)
        exact = [
            t
            for t in choices
            if t.get("slug") == service
            or str(t.get("name", "")).casefold() == service.casefold()
        ]
        if len(exact) != 1:
            return {
                "error": "Choose a specific service from the search results.",
                "services": choices,
            }
        service_info = exact[0]
        if service_info.get("connected") or service_info.get("is_no_auth"):
            return {"connected": True, "toolkit": service_info["slug"]}
        return api.authorize(service_info["slug"])
    except ComposioError as exc:
        return {"error": str(exc)}


def _memory() -> dict:
    from ..core import memory

    try:
        records = memory.load_records()
    except Exception as exc:  # noqa: BLE001 -- one broken file must not blank the whole panel
        return {"error": f"could not read memory: {exc}", "active": [], "proposed": []}
    active = [r for r in records if r.get("confirmed") and not memory.is_note(r)]
    return {
        "active": active,
        # facts and procedures: found with recall, never in the prompt
        "notes": [r for r in records if r.get("confirmed") and memory.is_note(r)],
        "proposed": [r for r in records if not r.get("confirmed")],
        "cap": memory.MAX_ACTIVE,
        # Nothing is dropped past the cap: these are offered for review.
        "review": memory.review(records) if len(active) >= memory.MAX_ACTIVE else [],
        "stale": memory.stale(records),
        "embeddings": memory.embeddings_enabled(),
    }


_MEMORY_ERRORS = {
    "missing": "no memory record with that id",
    "empty": "the text is empty",
    "duplicate": "another standing rule already says that",
    "full": "memory is full: forget a rule first",
}


def cmd_memory(args: argparse.Namespace) -> dict:
    from ..core import memory

    if args.command == "memory-list":
        return {"memory": _memory()}
    if args.command == "memory-recall":
        from ..core import memory_index

        return {"ok": True, "results": memory_index.search(args.query)}
    if args.command == "memory-stale":
        return {"ok": True, "stale": memory.stale(days=args.days)}
    if args.command == "memory-embeddings":
        memory.set_embeddings(args.state == "on")
        return {"ok": True, "memory": _memory()}
    if args.command == "memory-forget":
        if not memory.forget(args.id):
            return {"error": _MEMORY_ERRORS["missing"], "memory": _memory()}
        return {"ok": True, "memory": _memory()}
    if args.command == "memory-add":
        outcome = memory.add_preference(
            args.text, kind=getattr(args, "kind", "preference")
        )
    elif args.command == "memory-edit":
        outcome = memory.edit(args.id, args.text)
    else:  # memory-confirm: the user's own approval of a proposal
        outcome = memory.confirm(
            args.id, keep_both=bool(getattr(args, "keep_both", False))
        )
    status = outcome["status"]
    if status in _MEMORY_ERRORS and not (
        status == "duplicate" and args.command != "memory-edit"
    ):
        return {"error": _MEMORY_ERRORS[status], "memory": _memory()}
    return {"ok": True, "status": status, "memory": _memory()}


def _identities(cfg: Config) -> dict:
    from ..core import identities

    try:
        return identities.status(cfg)
    except Exception as exc:  # noqa: BLE001 -- one broken file must not blank the whole panel
        return {"error": f"could not read identities: {exc}", "people": []}


def cmd_identity(args: argparse.Namespace) -> dict:
    from ..core import identities

    try:
        if args.command == "identity-add":
            identities.add(args.key, args.name)
        elif args.command == "identity-remove":
            identities.remove(args.key)
        elif args.command == "identity-rename":
            identities.rename(args.key, args.name)
        elif args.command == "identity-attach-phone":
            identities.attach_phone(args.key, args.device)
        elif args.command == "identity-detach-phone":
            identities.detach_phone(args.device)
        elif args.command == "identity-owner":
            identities.set_owner(None if args.key.lower() in ("", "none") else args.key)
    except ValueError as exc:
        return {"error": str(exc)}
    return _snapshot()


def _validate(key: str, raw_value: str, cfg: Config) -> object:
    try:
        value = json.loads(raw_value)
    except json.JSONDecodeError:
        # Plain unquoted strings (e.g. `voice marin` rather than `voice
        # '"marin"'`) are common from a shell/Process caller — accept them
        # as a literal string rather than forcing every caller to
        # double-quote scalars.
        value = raw_value

    if key == "custom_wake_model_paths":
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValidationError("custom_wake_model_paths must be a list of strings")
        known = {m["path"] for m in _wake_models()}
        unknown = [v for v in value if v not in known]
        if unknown:
            raise ValidationError(f"not a discovered wake model: {unknown!r}")
        if len(value) == 0:
            # wake.py's _resolve_model_paths falls back to the bundled
            # pretrained-model lookup when this list is empty, and
            # "omachy" isn't a bundled openWakeWord model — an empty list
            # here would crash the daemon on its next restart
            # (ValueError: wake word 'omachy' not found among bundled
            # models). At least one active model is a hard requirement,
            # not a preference.
            raise ValidationError("at least one wake model must stay active")
        return sorted(set(value))

    if key == "provider":
        if value not in ("openai", "gemini", "omarchy"):
            raise ValidationError("provider must be openai, gemini, or omarchy")
        return value

    if key in {"omarchy_text_model", "omarchy_stt_model"}:
        if (
            not isinstance(value, str)
            or "/" not in value
            or any(c.isspace() for c in value)
        ):
            raise ValidationError(f"{key} must be a Gateway model id")
        return value
    if key == "omarchy_model_choice":
        if value not in {"gemini", "openai", "jev"}:
            raise ValidationError("omarchy_model_choice must be gemini, openai, or jev")
        return value

    if key == "wake_threshold":
        try:
            f = float(value)
        except (TypeError, ValueError):
            raise ValidationError("wake_threshold must be a number") from None
        if not (0.0 < f < 1.0):
            raise ValidationError("wake_threshold must be between 0 and 1")
        return f

    if key in {
        "watchdog_enabled",
        "tasks_hud_on_call",
        "routines_hud_on_call",
        "speaker_id_enabled",
    }:
        if not isinstance(value, bool):
            raise ValidationError(f"{key} must be a boolean")
        return value

    if key == "sudo_access_enabled":
        if not isinstance(value, bool):
            raise ValidationError("sudo_access_enabled must be a boolean")
        return value

    if key == "text_chat_mode":
        if value not in TEXT_CHAT_MODES:
            raise ValidationError(f"text_chat_mode must be one of {TEXT_CHAT_MODES}")
        return value

    if key == "watchdog_display_mode":
        if value not in WATCHDOG_DISPLAY_MODES:
            raise ValidationError(
                f"watchdog_display_mode must be one of {WATCHDOG_DISPLAY_MODES}"
            )
        return value

    if key == "voice":
        if not isinstance(value, str) or not value.strip():
            raise ValidationError("voice must be a non-empty string")
        return value.strip()

    if key == "phone_bridge_enabled":
        if not isinstance(value, bool):
            raise ValidationError("phone_bridge_enabled must be a boolean")
        return value

    if key == "myapi_enabled":
        if not isinstance(value, bool):
            raise ValidationError("myapi_enabled must be a boolean")
        return value

    raise ValidationError(f"unknown or non-settable key: {key!r}")


def _api_key_state() -> dict:
    """Whether a key exists and where — deliberately never the value.

    The settings UI only ever needs "is one set?" to render its field; the
    secret itself must not round-trip back out to the QML/JS layer, get
    into a Process's stdout, or land in a log. Same principle as a password
    field that shows dots for a stored password it can't actually read.
    """
    if OMARCHY_KEY_PATH.exists():
        return {"set": True, "source": "omarchy-ai", "path": str(OMARCHY_KEY_PATH)}
    if LEGACY_KEY_PATH.exists():
        return {"set": True, "source": "omavoice", "path": str(LEGACY_KEY_PATH)}
    return {"set": False, "source": None, "path": str(OMARCHY_KEY_PATH)}


def _myapi_state() -> dict:
    """Connection status for the panel to bind to — cheap/local only, same
    "presence check, never a network call" discipline as _api_key_state()
    (this runs from the settings CLI's hot path, not somewhere a
    myapiai.com round-trip is welcome)."""
    client = myapi.MyApiClient()
    return {
        "connected": client.connected,
        "scope": client.scope,
        "account": client.account,
    }


def cmd_connect_myapi(_args: argparse.Namespace) -> dict:
    """Exchange a one-time ASC Quick Connect code (minted on the user's
    MyApi dashboard, myapiai.com) for a local Ed25519 identity.

    The code is read from the OMARCHY_AI_MYAPI_CODE environment variable,
    never argv — same reasoning as cmd_set_api_key, even though a Quick
    Connect code is short-lived and single-use rather than a durable
    secret, the private key minted alongside it is not.
    """
    raw = os.environ.get("OMARCHY_AI_MYAPI_CODE")
    if raw is None:
        raw = "" if sys.stdin.isatty() else sys.stdin.read()
    code = (raw or "").strip()
    if not code:
        return {"error": "no connection code provided"}

    try:
        myapi.MyApiClient().enroll(code)
    except myapi.MyApiError as e:
        return {"error": str(e)}

    return _snapshot()


def cmd_disconnect_myapi(_args: argparse.Namespace) -> dict:
    myapi.disconnect()
    return _snapshot()


def cmd_myapi_usage(_args: argparse.Namespace) -> dict:
    """Per-service call counts for the omarchy-ai.myapi bar panel's usage
    view — separate from `get`'s snapshot since this is a different
    refresh cadence (polled on a timer by that panel, not on every field
    change) and not something the main settings panel needs at all."""
    return {"services": myapi_usage.aggregate()}


def cmd_configure_sudo(_args: argparse.Namespace) -> dict:
    """Accept a password through an anonymous stdin pipe, never env/argv/stdout."""
    from ..execution import sudo_approval

    password = "" if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
    if not password:
        return {"error": "enter your password first"}
    try:
        sudo_approval.store(password)
    except (OSError, ValueError) as error:
        return {"error": str(error)}
    return _snapshot()


def cmd_forget_sudo(_args: argparse.Namespace) -> dict:
    from ..execution import sudo_approval

    try:
        sudo_approval.clear()
    except OSError as error:
        return {"error": str(error)}
    return _snapshot()


def cmd_set_approval_pin(_args: argparse.Namespace) -> dict:
    """Like configure-sudo: the PIN arrives via stdin, never env/argv/stdout."""
    from ..execution import approval_pin

    try:
        pin = "" if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
        approval_pin.store(pin)
    except (OSError, ValueError) as error:
        return {"error": str(error)}
    return _snapshot()


def cmd_forget_approval_pin(_args: argparse.Namespace) -> dict:
    from ..execution import approval_pin

    try:
        approval_pin.clear()
    except OSError as error:
        return {"error": str(error)}
    return _snapshot()


def cmd_select_cast_target(args: argparse.Namespace) -> dict:
    """Manual click on a device row in the omarchy-ai.tv-discovery overlay
    — calls the exact same execution.actions.start_casting the voice path
    calls, so a click and a spoken answer are provably the same action,
    not two implementations that could drift apart. Runs in this
    short-lived CLI process, not the daemon — fine, since start_casting
    only touches module-level state in execution/actions.py and the
    shared display/registry.py, neither of which is daemon-process-bound."""
    from ..execution.actions import start_casting

    address = (args.address or "").strip()
    if not address:
        return {"error": "no address given"}
    result = start_casting({"target": address})
    return {"ok": result.ok, "message": result.message}


def cmd_refresh_cast_targets(_args: argparse.Namespace) -> dict:
    """The overlay's "Refresh" button — one real discovery pass through
    the shared registry, pushed back to the overlay immediately rather
    than waiting for its own background poll tick."""
    from ..display import registry, tv_overlay

    devices = registry.refresh()
    tv_overlay.push_update()
    return {"devices": devices}


def cmd_set_api_key(_args: argparse.Namespace) -> dict:
    """Store an OpenAI API key at OMARCHY_KEY_PATH, 0600.

    The key is read from stdin, never the environment, argv, or stdout.
    Process metadata is exposed in /proc while an anonymous pipe is not;
    that is why this is not another `set <key> <value>` call.
    """
    raw = "" if sys.stdin.isatty() else sys.stdin.readline()
    key = (raw or "").strip()

    if not key:
        return {"error": "no API key provided"}
    if len(key) < 20 or any(c.isspace() for c in key):
        return {"error": "that doesn't look like an API key"}
    # Deliberately loose: OpenAI has shipped sk-, sk-proj-, and others over
    # time, and a too-strict check would reject a valid future format. This
    # only catches obvious paste mistakes. No live API call to verify it —
    # out of scope, and needlessly exercises a secret to answer a question
    # the next real session answers anyway.
    if not key.startswith("sk-"):
        return {"error": "an OpenAI API key normally starts with 'sk-'"}

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # Create with 0600 from the start rather than writing then chmod-ing —
    # no window where the key sits on disk world-readable.
    fd = os.open(OMARCHY_KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(key + "\n")
    except Exception:
        os.close(fd)
        raise
    os.chmod(OMARCHY_KEY_PATH, 0o600)

    return _snapshot()


def cmd_set_gemini_api_key(_args: argparse.Namespace) -> dict:
    raw = "" if sys.stdin.isatty() else sys.stdin.readline()
    key = (raw or "").strip()
    if not key or any(c.isspace() for c in key):
        return {"error": "no valid Gemini API key provided"}
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(GEMINI_KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key + "\n")
    os.chmod(GEMINI_KEY_PATH, 0o600)
    return _snapshot()


def cmd_set_vercel_gateway_api_key(_args: argparse.Namespace) -> dict:
    raw = "" if sys.stdin.isatty() else sys.stdin.readline()
    key = (raw or "").strip()
    if len(key) < 12 or any(c.isspace() for c in key):
        return {"error": "no valid Vercel AI Gateway key provided"}
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(VERCEL_GATEWAY_KEY_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key + "\n")
    os.chmod(VERCEL_GATEWAY_KEY_PATH, 0o600)
    return _snapshot()


def cmd_enroll_speakers(_args: argparse.Namespace) -> dict:
    """Build the voices the assistant recognizes from the recordings in
    ~/.config/omarchy-ai/speakers/<name>/*.wav (voice/speaker_id.py)."""
    from ..voice import speaker_id

    try:
        result = speaker_id.enroll()
    except Exception as exc:  # noqa: BLE001 -- the model download or a recording can fail
        return {"error": f"could not enroll: {exc}"}
    if not result["speakers"]:
        return {
            "error": f"no recordings found: put WAV files in {speaker_id.SPEAKERS_DIR}/<name>/",
            **result,
        }
    return {"ok": True, **result}


def cmd_set_github_issue_token(_args: argparse.Namespace) -> dict:
    """Store a personal GitHub token (core/issues.py's TOKEN_PATH), used to
    file issues on this project's own repo when a self-update fails or the
    user asks to report a problem. Meant to be a fine-grained PAT scoped
    to Issues: write on just this repo -- opt-in per machine, never
    bundled with any install; see core/issues.py's module docstring."""
    raw = os.environ.get("GITHUB_ISSUE_TOKEN")
    if raw is None:
        raw = "" if sys.stdin.isatty() else sys.stdin.read()
    token = (raw or "").strip()
    if len(token) < 12 or any(c.isspace() for c in token):
        return {"error": "no valid GitHub token provided"}
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(issues.TOKEN_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    os.chmod(issues.TOKEN_PATH, 0o600)
    return _snapshot()


def cmd_forget_github_issue_token(_args: argparse.Namespace) -> dict:
    issues.TOKEN_PATH.unlink(missing_ok=True)
    return _snapshot()


def cmd_get(_args: argparse.Namespace) -> dict:
    return _snapshot()


def cmd_set(args: argparse.Namespace) -> dict:
    if args.key not in SETTABLE:
        return {"error": f"unknown or non-settable key: {args.key!r}"}
    cfg = load_config()
    try:
        value = _validate(args.key, args.value, cfg)
    except ValidationError as e:
        return {"error": str(e)}

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    data: dict = {}
    if USER_CONFIG_PATH.exists():
        with open(USER_CONFIG_PATH) as f:
            data = yaml.safe_load(f) or {}

    default_value = getattr(Config(), args.key)
    if value == default_value:
        # Keep the file minimal — only list what differs from the
        # dataclass defaults, matching config.py's own module docstring
        # ("Defaults live here; config.yaml overrides them").
        data.pop(args.key, None)
    else:
        data[args.key] = value

    with open(USER_CONFIG_PATH, "w") as f:
        f.write(
            "# Overrides for src/omarchy_ai/config.py's defaults — only list "
            "what you want to change, it's merged over the defaults.\n"
            "# Written by the Omarchy AI settings panel "
            "(omarchy-ai.settings) — hand edits are fine too, they're\n"
            "# read the same way.\n"
        )
        if data:
            yaml.safe_dump(data, f, default_flow_style=False, sort_keys=True)

    if args.key == "text_chat_mode":  # applies at once, no restart
        _chat_hud("setPinned", "true" if value == "always" else "false")
    return _snapshot()


def _conversation_busy() -> tuple[bool, str]:
    is_active = subprocess.run(
        ["systemctl", "--user", "is-active", SERVICE],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    if is_active != "active":
        return (
            False,
            f"service is not running ({is_active or 'unknown'}), safe to (re)start",
        )

    # Ask the running daemon first.  The old journal-only check could keep a
    # stale "session started" marker after a crash and refuse every later
    # Apply even though the replacement daemon was already listening.
    status = control.request("status")
    state = status.get("state")
    if state == "listening":
        return False, "assistant is listening and safe to restart"
    if state in {"starting", "active"}:
        return True, "finish the current conversation, then apply changes"

    proc = subprocess.run(
        ["journalctl", "--user", "-u", SERVICE, "-n", "300", "--no-pager", "-o", "cat"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        # Can't confirm either way — err toward caution, same as this
        # project's own hand-run restart discipline elsewhere in STATUS.md.
        return True, "could not read journalctl, assuming a conversation may be active"

    busy = False
    for line in proc.stdout.splitlines():
        if _START_MARKER in line:
            busy = True
        elif _END_MARKER in line:
            busy = False
    if busy:
        return True, "a conversation appears to be in progress"
    return False, "no conversation currently in progress"


def cmd_restart_status(_args: argparse.Namespace) -> dict:
    busy, reason = _conversation_busy()
    return {"busy": busy, "reason": reason}


def cmd_restart(_args: argparse.Namespace) -> dict:
    # Real regression (STATUS.md, 2026-09-22): this busy check was here
    # originally (c42af67) and was accidentally dropped by a later,
    # unrelated cleanup (a3cd8c7) -- the "Apply saved changes" button's own
    # QML comment still documents this as current behavior ("The restart
    # helper still reports a busy conversation rather than silently doing
    # nothing"), but the code stopped doing it. Without this, clicking
    # Apply mid-conversation force-restarts the daemon out from under an
    # active session (voice connection, a running desktop_task/browser_task
    # subprocess) instead of refusing -- which can both surface as garbled
    # errors that look like a crash and, if the old process is slow to
    # stop, make systemd's restart legitimately fail/timeout.
    busy, reason = _conversation_busy()
    if busy:
        return {"restarted": False, "reason": reason}
    proc = subprocess.run(
        # Type=notify startup loads wake/voice models and can take longer than
        # the panel's bounded helper deadline.  Queue the systemd job and
        # return immediately; blocking here made a successful restart look
        # like a failure while systemd continued it in the background.
        ["systemctl", "--user", "--no-block", "restart", SERVICE],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return {
            "restarted": False,
            "reason": (
                proc.stderr or proc.stdout or "systemctl restart failed"
            ).strip(),
        }
    return {"restarted": True, "reason": "restart requested"}


def _redact_pairing_secret(text: str, *secrets: str) -> str:
    """Drop a redeemable pairing secret from a message that may be shown."""
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "[redacted]")
    return redacted


def cmd_pair_phone(_args: argparse.Namespace) -> dict:
    """Mints a single-use, 5-minute pairing token and turns its URL into
    a QR PNG the panel can display directly. The daemon (a separate,
    long-running process) reads the token file this writes when a phone
    hits `GET /pair?token=...` — see phone/server.py's module docstring
    for why this is a shared file rather than a call between the two
    processes.

    The URL is written to qrencode's stdin. `/proc/<pid>/cmdline` is
    world-readable, so another local user could redeem a token that
    appeared as an argument during its five-minute life. qrencode reads
    stdin when no STRING is given; `-r -` would open a file named "-",
    not the pipe. No trailing newline: every stdin byte is encoded, and
    the URL the phone must open has none.
    """
    cfg = load_config()
    if not cfg.phone_bridge_enabled:
        return {"error": "phone bridge is turned off — enable it above first"}
    if shutil.which("qrencode") is None:
        return {"error": "qrencode is not installed (pacman -S qrencode)"}

    from ..phone.server import mint_pairing_token

    person = getattr(_args, "person", None)
    if person:
        from ..core import identities

        if person not in {p["key"] for p in identities.people()}:
            return {"error": f"no person '{person}'"}
    info = mint_pairing_token(cfg, person=person or None)
    proc = subprocess.run(
        [
            "qrencode",
            "-t",
            "PNG",
            "-s",
            "8",
            # Recolored to this project's own accent instead of qrencode's
            # plain black-on-white default — confirmed live with
            # `magick -unique-colors` that this actually produces a real
            # 2-color (accent/dark) PNG, not just plausible-looking flags.
            # High-contrast pair (bright green on near-black), so this
            # doesn't trade away real-world scannability for the look.
            f"--foreground={QR_FOREGROUND}",
            f"--background={QR_BACKGROUND}",
            "-o",
            "-",
        ],
        input=info["url"].encode(),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        detail = (proc.stderr or b"qrencode failed").decode(errors="replace").strip()
        detail = _redact_pairing_secret(detail, info["url"], info["token"])
        return {"error": detail or "qrencode failed"}

    return {
        "url": info["url"],
        "expires_at": info["expires_at"],
        "qr_png_base64": base64.b64encode(proc.stdout).decode(),
    }


def _chat_hud(method: str, *args: str) -> None:
    subprocess.run(
        ["omarchy-shell", "-q", "assistantChat", method, *args],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


def cmd_chat_toggle(_args: argparse.Namespace) -> dict:
    """SUPER+CTRL+` (install-keybinding.sh): show/focus or hide the chat HUD."""
    _chat_hud("toggle")
    return {"ok": True}


def cmd_chat_send(_args: argparse.Namespace) -> dict:
    # The text comes in an environment variable, like the MyApi code: a
    # message starting with "-" must never be parsed as an option.
    text = os.environ.get("OMARCHY_AI_CHAT_TEXT", "")
    result = control.request("chat-send " + json.dumps({"text": text}))
    if result.get("state") == "offline":
        return {
            "ok": False,
            "error": "The assistant is not running. Start it from the settings panel.",
        }
    return result


def cmd_approval_respond(args: argparse.Namespace) -> dict:
    """The envelope HUD's Approve/Deny buttons: the daemon resumes its task."""
    result = control.request(f"approval {args.decision} {args.task_id}")
    if result.get("state") == "offline":
        return {"ok": False, "error": "The assistant is not running."}
    return result


def cmd_approvals(_args: argparse.Namespace) -> dict:
    """The envelope's rows when the shell (re)loads it."""
    from ..display import assistant_huds

    return {"ok": True, "items": assistant_huds.approval_items()}


def cmd_chat_close(_args: argparse.Namespace) -> dict:
    return control.request("chat-close")


def cmd_chat_clear(_args: argparse.Namespace) -> dict:
    return control.request("chat-clear")


def cmd_chat_state(_args: argparse.Namespace) -> dict:
    return control.request("chat-state")


def cmd_revoke_phones(_args: argparse.Namespace) -> dict:
    from ..phone.server import revoke_all_sessions

    revoke_all_sessions()
    return _snapshot()


def cmd_activate(_args):
    result = control.request("activate")
    if result.get("state") != "offline":
        return result
    started = subprocess.run(
        ["systemctl", "--user", "start", SERVICE],
        capture_output=True,
        text=True,
        check=False,
    )
    if started.returncode != 0:
        return {
            "state": "offline",
            "error": (
                started.stderr or started.stdout or "Could not start assistant."
            ).strip(),
        }
    # The socket path can briefly exist from the old process while systemd is
    # starting the new daemon, so retry the request itself—not just stat().
    for _ in range(30):
        time.sleep(0.1)
        result = control.request("activate")
        if result.get("state") != "offline":
            return result
    return result


def cmd_myapi_dashboard(args):
    from ..myapi.dashboard import fetch

    try:
        return fetch(args.period)
    except (myapi.MyApiError, OSError, ValueError) as error:
        return {"error": str(error)}


def cmd_test_quota_alert(args: argparse.Namespace) -> dict:
    """Show and say the out-of-credit alert for one provider, for real
    (screen, notification and voice), without anything having run out."""
    from ..core import alert_clips, quota

    quota._alert(args.provider)
    return {"ok": True, "provider": args.provider, "language": alert_clips.language()}


def _response_bytes(result: dict) -> bytes:
    """JSON reply, or a small error if the reply would exceed the panel cap."""
    encoded = json.dumps(result).encode()
    if len(encoded) <= HELPER_STDOUT_MAX_BYTES:
        return encoded
    return json.dumps(
        {
            "error": f"Settings helper output exceeded {HELPER_STDOUT_MAX_BYTES} bytes",
        }
    ).encode()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="omarchy-ai-settings")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("get")
    p_set = sub.add_parser("set")
    p_set.add_argument("key")
    p_set.add_argument("value")
    sub.add_parser("set-api-key")
    sub.add_parser("set-gemini-api-key")
    sub.add_parser("set-vercel-gateway-api-key")
    sub.add_parser("set-github-issue-token")
    sub.add_parser("enroll-speakers")
    sub.add_parser("forget-github-issue-token")
    sub.add_parser("restart-status")
    sub.add_parser("restart")
    sub.add_parser("pair-phone").add_argument("--person")
    p_identity = sub.add_parser("identity-add")
    p_identity.add_argument("key")
    p_identity.add_argument("name", nargs="?")
    sub.add_parser("identity-remove").add_argument("key")
    p_identity = sub.add_parser("identity-rename")
    p_identity.add_argument("key")
    p_identity.add_argument("name")
    p_identity = sub.add_parser("identity-attach-phone")
    p_identity.add_argument("key")
    p_identity.add_argument("device")
    sub.add_parser("identity-detach-phone").add_argument("device")
    sub.add_parser("identity-owner").add_argument("key")
    sub.add_parser("revoke-phones")
    sub.add_parser("connect-composio")
    sub.add_parser("disconnect-composio")
    sub.add_parser("composio-setup-link")
    sub.add_parser("composio-services").add_argument("query", nargs="?", default="")
    sub.add_parser("connect-composio-service").add_argument("service")
    sub.add_parser("connect-myapi")
    sub.add_parser("disconnect-myapi")
    sub.add_parser("myapi-usage")
    sub.add_parser("configure-sudo")
    sub.add_parser("forget-sudo")
    sub.add_parser("set-approval-pin")
    sub.add_parser("forget-approval-pin")
    p_dashboard = sub.add_parser("myapi-dashboard")
    p_dashboard.add_argument(
        "period", choices=("24h", "7d", "30d"), default="7d", nargs="?"
    )
    sub.add_parser("activate")
    for name in ("chat-toggle", "chat-send", "chat-close", "chat-clear", "chat-state"):
        sub.add_parser(name)
    p_approval = sub.add_parser("approval-respond")
    p_approval.add_argument("decision", choices=["approve", "deny"])
    p_approval.add_argument("task_id")
    sub.add_parser("approvals")
    p_quota = sub.add_parser("test-quota-alert")
    p_quota.add_argument("provider", choices=["openai", "gemini", "vercel"])
    p_select_cast = sub.add_parser("select-cast-target")
    p_select_cast.add_argument("address")
    sub.add_parser("refresh-cast-targets")
    sub.add_parser("memory-list")
    p_memory_add = sub.add_parser("memory-add")
    p_memory_add.add_argument(
        "--kind", choices=("preference", "fact", "procedure"), default="preference"
    )
    p_memory_add.add_argument("text")
    p_memory = sub.add_parser("memory-edit")
    p_memory.add_argument("id")
    p_memory.add_argument("text")
    sub.add_parser("memory-forget").add_argument("id")
    p_memory_confirm = sub.add_parser("memory-confirm")
    p_memory_confirm.add_argument("--keep-both", action="store_true")
    p_memory_confirm.add_argument("id")
    sub.add_parser("memory-recall").add_argument("query")
    sub.add_parser("memory-stale").add_argument("--days", type=int, default=90)
    sub.add_parser("memory-embeddings").add_argument("state", choices=("on", "off"))

    args = parser.parse_args(argv)
    handler = {
        "get": cmd_get,
        "set": cmd_set,
        "set-api-key": cmd_set_api_key,
        "set-gemini-api-key": cmd_set_gemini_api_key,
        "set-vercel-gateway-api-key": cmd_set_vercel_gateway_api_key,
        "set-github-issue-token": cmd_set_github_issue_token,
        "enroll-speakers": cmd_enroll_speakers,
        "forget-github-issue-token": cmd_forget_github_issue_token,
        "restart-status": cmd_restart_status,
        "pair-phone": cmd_pair_phone,
        "revoke-phones": cmd_revoke_phones,
        **{
            name: cmd_identity
            for name in (
                "identity-add",
                "identity-remove",
                "identity-rename",
                "identity-attach-phone",
                "identity-detach-phone",
                "identity-owner",
            )
        },
        **{
            name: cmd_composio
            for name in (
                "connect-composio",
                "disconnect-composio",
                "composio-setup-link",
                "composio-services",
                "connect-composio-service",
            )
        },
        "connect-myapi": cmd_connect_myapi,
        "disconnect-myapi": cmd_disconnect_myapi,
        "myapi-usage": cmd_myapi_usage,
        "configure-sudo": cmd_configure_sudo,
        "forget-sudo": cmd_forget_sudo,
        "set-approval-pin": cmd_set_approval_pin,
        "forget-approval-pin": cmd_forget_approval_pin,
        "myapi-dashboard": cmd_myapi_dashboard,
        "activate": cmd_activate,
        "chat-toggle": cmd_chat_toggle,
        "chat-send": cmd_chat_send,
        "chat-close": cmd_chat_close,
        "chat-clear": cmd_chat_clear,
        "chat-state": cmd_chat_state,
        "approval-respond": cmd_approval_respond,
        "approvals": cmd_approvals,
        "select-cast-target": cmd_select_cast_target,
        "refresh-cast-targets": cmd_refresh_cast_targets,
        "restart": cmd_restart,
        "test-quota-alert": cmd_test_quota_alert,
        **{
            name: cmd_memory
            for name in (
                "memory-list",
                "memory-add",
                "memory-edit",
                "memory-forget",
                "memory-confirm",
                "memory-recall",
                "memory-stale",
                "memory-embeddings",
            )
        },
    }[args.command]
    result = handler(args)
    sys.stdout.buffer.write(_response_bytes(result))
    sys.stdout.buffer.write(b"\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
