"""Tools the assistant wrote for herself, installed only with the user's approval.

When an escalated task (voice/escalation.py) solves a problem the live model
had no tool for, its worker can package the solution as a tool so next time
it is one call. The user asked for this with one condition: nothing is added
without their approval.

A tool is a folder:

    tool.json   {"name": "file_github_issue", "description": "...",
                 "parameters": {JSON schema object}}
    run         executable; JSON arguments on stdin; exit 0 = success;
                stdout is the result the assistant reads (<= 4000 chars)
    test        executable; exit 0 = the tool works (run by the harness at
                propose and again at install)

Lifecycle (cli/tools.py): `propose <dir>` validates and tests it and copies
it to tools/_proposed/<name>; `install <name>` always asks the user
(runtime/permissions.py: always_ask, whatever task_auto_approve says), then
tests again, moves it to tools/<name> and pins a SHA-256 of every file in
tools/approvals.json. A tool whose files no longer match its pin is neither
offered nor run until it is approved again. Writing into tools/ directly is
HIGH risk in the Task Runtime.

Installed tools join the catalog (execution/catalog.py), which is read on
every use_tool call: a tool approved mid-conversation works in that same
conversation, and the task that asked for approval resumes and uses it.

Caveat: the approval is a same-user boundary. It reliably gates the normal
flow and mistakes; a worker deliberately writing the ledger itself is not
something a same-user check can stop.

Every `run` and `test` runs in a bubblewrap sandbox (runtime/sandbox.py
for_tool): the system and home read-only, the tool's folder, the token vault
(`omarchy-ai-vault get NAME`: the way a tool gets a secret), writes only to
/tmp and ~/.cache, the network, and no ~/.ssh, ~/.gnupg, browser profiles or
the assistant's key files. tool.json can widen that, and the widening is
pinned and approved with the rest of the file:

    "sandbox": {"needs": ["assistant_keys"]}  the assistant's model API keys
                                              (a tool that calls omarchy_ai's
                                              own vision or model code)
    "sandbox": {"needs": ["desktop"]}         Wayland, Hyprland, PipeWire and
                                              the session D-Bus
    "sandbox": {"network": false}             no network
    "sandbox": false                          no sandbox at all (opt-out)
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

from ..config import CONFIG_DIR, STATE_DIR
from ..core.statefile import atomic_write_text

log = logging.getLogger(__name__)

TOOLS_DIR = CONFIG_DIR / "tools"
PROPOSED_DIR = TOOLS_DIR / "_proposed"
LEDGER = TOOLS_DIR / "approvals.json"
NAME = re.compile(r"^[a-z][a-z0-9_]{2,40}$")
RUN_TIMEOUT = 120
TEST_TIMEOUT = 180
OUTPUT_CHARS = 4000
# A tool's "context" call (tool.json): what the assistant should know at the
# start of every conversation, such as the devices a smart-home tool can
# reach. Its output is kept this long, then fetched again in the background.
CONTEXT_REFRESH_SECONDS = 600
CONTEXT_MAX_CHARS = 3400
# Whose request a tool runs for (their key in core/identities.py), "" when not
# recognized: a tool may keep an action to some people.
SPEAKER_ENV = "OMARCHY_AI_SPEAKER"
# What a tool.json "sandbox" field may add to the default tool sandbox.
SANDBOX_NEEDS = frozenset({"assistant_keys", "desktop"})


def _builtin_names() -> set[str]:
    from .actions import ACTIONS
    return set(ACTIONS) | {"use_tool", "end_conversation"}


def _hashes(folder: Path) -> dict[str, str]:
    return {str(p.relative_to(folder)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file() and "__pycache__" not in p.parts}


def _ledger() -> dict:
    try:
        return json.loads(LEDGER.read_text())
    except (OSError, ValueError):
        return {}


def _save_ledger(ledger: dict) -> None:
    # Whole or not at all: a half-written ledger reads as no tool approved,
    # and the next install would have saved it that way.
    atomic_write_text(LEDGER, json.dumps(ledger, indent=1))


def validate(folder: Path) -> tuple[dict | None, list[str]]:
    """(spec, problems) for a tool folder."""
    folder = Path(folder).expanduser()
    try:
        spec = json.loads((folder / "tool.json").read_text())
    except (OSError, ValueError) as exc:
        return None, [f"tool.json missing or not JSON: {exc}"]
    problems = []
    name = spec.get("name", "")
    if not isinstance(name, str) or not NAME.match(name):
        problems.append("name must be 3-41 chars of a-z, 0-9, _ starting with a letter")
    elif name in _builtin_names():
        problems.append(f"name {name!r} is already a built-in tool")
    description = spec.get("description")
    if not isinstance(description, str) or not 20 <= len(description) <= 1000:
        problems.append("description must say what the tool does and when to use it (20-1000 chars)")
    params = spec.get("parameters", {"type": "object", "properties": {}})
    if not isinstance(params, dict) or params.get("type") != "object" or not isinstance(params.get("properties", {}), dict):
        problems.append('parameters must be a JSON schema object: {"type": "object", "properties": {...}}')
    reads = spec.get("read_operations", [])
    if not isinstance(reads, list) or not all(isinstance(r, str) for r in reads):
        problems.append('read_operations must be a list of `operation` values that only look things up')
    context = spec.get("context")
    if context is not None:
        call = context.get("args") if isinstance(context, dict) else None
        if not isinstance(call, dict) or str(call.get("operation") or "") not in (reads if isinstance(reads, list) else []):
            problems.append('context must be {"args": {...}} whose "operation" is one of read_operations')
    box = spec.get("sandbox", True)
    if not (isinstance(box, bool) or (isinstance(box, dict) and set(box) <= {"needs", "network"}
                                      and set(box.get("needs") or []) <= SANDBOX_NEEDS)):
        problems.append('sandbox must be false, or {"needs": [' + ", ".join(sorted(SANDBOX_NEEDS))
                        + '], "network": true|false}')
    for part in ("run", "test"):
        path = folder / part
        if not path.is_file() or not path.stat().st_mode & 0o111:
            problems.append(f"{part} must be an executable file")
    spec["parameters"] = params if isinstance(params, dict) else {}
    return spec, problems


def _spec(folder: Path) -> dict:
    try:
        spec = json.loads((folder / "tool.json").read_text())
    except (OSError, ValueError):
        return {}
    return spec if isinstance(spec, dict) else {}


def _sandboxed(folder: Path, program: str, *, input_text: str | None, timeout: float) -> subprocess.CompletedProcess:
    """Run the tool's `run` or `test` under its sandbox (runtime/sandbox.py
    for_tool; tool.json "sandbox" widens or turns it off)."""
    from . import tidy
    from ..runtime import sandbox
    from ..runtime.permissions import scrubbed_env
    from ..core import identities, logs
    env = {**scrubbed_env(), **logs.env(),  # the call's IDs (core/logs.py), inside the sandbox too
           SPEAKER_ENV: identities.current().person or ""}
    policy = sandbox.for_tool(folder, _spec(folder))
    with (sandbox.wrapped([str(folder / program)], policy, env=env, cwd=folder) as argv,
          tidy.track_tool(folder.name, program, input_text, env)):
        return subprocess.run(argv, cwd=folder, input=input_text, capture_output=True, text=True, timeout=timeout,
                              env=env)


def _test(folder: Path) -> tuple[bool, str]:
    try:
        done = _sandboxed(folder, "test", input_text=None, timeout=TEST_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"test could not run: {exc}"
    output = (done.stdout + done.stderr).strip()[-1500:]
    return done.returncode == 0, output


def propose(source: str | Path) -> tuple[bool, str]:
    """Validate and test a tool folder, then stage it for the user's approval."""
    source = Path(source).expanduser().resolve()
    spec, problems = validate(source)
    if problems:
        return False, "Not proposed: " + "; ".join(problems)
    passed, output = _test(source)
    if not passed:
        return False, f"Not proposed: its test failed:\n{output}"
    target = PROPOSED_DIR / spec["name"]
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
    log.info("Tool proposed: %s from %s", spec["name"], source)
    return True, (f"Proposed {spec['name']} (test passed). Install it with `install {spec['name']}`: that asks the "
                  "user for approval, and once approved it is usable at once.")


def approval_summary(name: str) -> str:
    """What the user is asked to approve (shown in the approval request)."""
    folder = PROPOSED_DIR / name
    spec, problems = validate(folder)
    if spec is None:
        return f"installs the assistant tool {name!r} (no proposal found)"
    try:
        run = (folder / "run").read_text()[:600]
    except (OSError, UnicodeDecodeError):
        run = "(binary)"
    return (f"installs a tool the assistant wrote, {name!r}: {spec.get('description', '')[:300]} -- review "
            f"{folder}; run begins: {run[:300]!r}")


APPROVED_ENV = "OMARCHY_AI_TOOL_INSTALL_APPROVED"
APPROVAL_SECONDS = 600


def user_approves_install(name: str) -> tuple[bool, str]:
    """Ask the user, every time, before a tool is installed.

    2026-09-28: `omarchy-ai-tool install` said "ALWAYS asks the user first" but
    only the Task Runtime asked (permissions.py marks the command always_ask);
    run directly, it asked nothing, and Claude Code installed a user tool
    without the user's approval. Now the command asks: a y/N prompt in a
    terminal, otherwise a desktop Approve/Deny notification (no answer = no).
    The only pass: the runtime, after the user approved that exact install
    command, sets APPROVED_ENV to the tool's name. Same-user boundary, as
    the module docstring says: it stops mistakes and agents, not the user.
    """
    import os
    import sys
    if os.environ.get(APPROVED_ENV) == name:
        return True, "approved in the Task Runtime"
    summary = approval_summary(name)
    if sys.stdin.isatty():
        answer = input(f"{summary}\nInstall the assistant tool {name!r}? [y/N] ").strip().lower()
        return answer in ("y", "yes"), "answered in the terminal"
    # 2026-09-30: the user looked for this on the phone and it was not there --
    # only the desktop notification could answer it. It is listed with the
    # phone's approvals now (a fingerprint approves, Deny declines), and
    # whichever answers first decides.
    # The daemon turns the request into a card in the phone's chats and says
    # so on the phone (core/conversations.sync_installs): this process may
    # be a CLI whose memory the daemon never sees.
    request = _open_install_request(name, summary)
    desktop: dict = {}

    def ask_desktop():
        try:
            proc = subprocess.run(["notify-send", "-a", "Omarchy AI", "-u", "critical", "-A", "approve=Install",
                                   "-A", "deny=Don't install", f"Install assistant tool: {name}?", summary[:600]],
                                  capture_output=True, text=True, timeout=APPROVAL_SECONDS)
            # 2026-10-09: with the desktop session down nothing owned the
            # notification service; notify-send failed at once, that counted as
            # "dismissed", and the install was refused before the phone could answer.
            desktop["choice"] = (proc.stdout.strip() or "dismissed") if proc.returncode == 0 else None
            if proc.returncode:
                log.warning("Install approval: no desktop notification (%s); waiting for the phone",
                            proc.stderr.strip()[:160])
        except subprocess.TimeoutExpired:
            desktop["choice"] = "timeout"
        except FileNotFoundError:
            desktop["choice"] = None  # no desktop notifications here: the phone is the only way to answer
    import threading
    threading.Thread(target=ask_desktop, daemon=True).start()
    deadline = time.monotonic() + APPROVAL_SECONDS
    try:
        while time.monotonic() < deadline:
            decided = _install_requests().get(request, {}).get("decision")
            if decided is not None:
                return bool(decided["approve"]), decided["how"]
            choice = desktop.get("choice")
            if choice in ("approve", "deny"):
                return choice == "approve", "approved on the desktop" if choice == "approve" else "declined on the desktop"
            if choice == "dismissed":
                return False, "the notification was dismissed"
            if choice == "timeout":
                break
            time.sleep(0.2)
        where = "on the phone (the desktop could not show the request)" if desktop.get("choice", 0) is None else ""
        return False, " ".join(f"no answer {where} within {APPROVAL_SECONDS // 60} minutes".split())
    finally:
        _close_install_request(request)


INSTALL_REQUESTS = STATE_DIR / "tool_install_requests.json"


def _install_requests() -> dict:
    try:
        data = json.loads(INSTALL_REQUESTS.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_install_requests(data: dict) -> None:
    INSTALL_REQUESTS.parent.mkdir(parents=True, exist_ok=True)
    tmp = INSTALL_REQUESTS.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(INSTALL_REQUESTS)


def _open_install_request(name: str, summary: str) -> str:
    request = secrets.token_hex(8)
    data = _install_requests()
    data[request] = {"name": name, "summary": summary[:1500], "asked_at": time.time(), "decision": None}
    _write_install_requests(data)
    return request


def _close_install_request(request: str) -> None:
    data = _install_requests()
    if data.pop(request, None) is not None:
        _write_install_requests(data)


def pending_install_requests() -> list[dict]:
    """Tool installs waiting for the user, for the phone's approvals list."""
    now = time.time()
    return [{"id": rid, **r} for rid, r in _install_requests().items()
            if r.get("decision") is None
            and now - float(r.get("asked_at") or 0) < (REVIEW_SECONDS if r.get("daemon") else APPROVAL_SECONDS)]


# A request the daemon holds (reconcile) waits this long for the user; a
# CLI `install` waits APPROVAL_SECONDS in its own process.
REVIEW_SECONDS = 7 * 86400
DECLINED = STATE_DIR / "tool_install_declined.json"


def _digest(folder: Path) -> str:
    return hashlib.sha256(json.dumps(_hashes(folder), sort_keys=True).encode()).hexdigest()


def _declined() -> dict:
    try:
        data = json.loads(DECLINED.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _decline(name: str, digest: str, why: str) -> None:
    data = _declined()
    data[name] = {"digest": digest, "why": why, "at": time.time()}
    DECLINED.parent.mkdir(parents=True, exist_ok=True)
    DECLINED.write_text(json.dumps(data, indent=1))


def reconcile(now: float | None = None) -> list[str]:
    """Keep every tool that is not usable as approved in front of the user
    until they decide. Called on the daemon heartbeat.

    2026-11-24: the music tool was edited in place after its approval, so it
    silently dropped out of her tools (only a log warning), and a Home
    Assistant update proposed on 11-20 waited four days: a request existed
    only while a CLI `install` waited ten minutes. Now an approved tool whose
    files changed is staged as a proposal, every proposal without a waiting
    request gets one the daemon holds (an approval card, REVIEW_SECONDS), and
    the daemon installs it when the user approves. A decline, or a version
    whose test fails, is remembered for that exact version and not asked
    again; any further change asks again. Nothing is installed without the
    user's yes."""
    now = time.time() if now is None else now
    done: list[str] = []
    data = _install_requests()
    changed = False
    for rid, request in list(data.items()):
        if not request.get("daemon"):
            continue
        name, decision = request.get("name", ""), request.get("decision")
        folder = PROPOSED_DIR / name
        current = _digest(folder) if folder.is_dir() else None
        if decision is None:
            if now - float(request.get("asked_at") or 0) >= REVIEW_SECONDS or current != request.get("digest"):
                data.pop(rid)  # unanswered for a week, or the proposal changed: asked again below
                changed = True
            continue
        data.pop(rid)
        changed = True
        if decision.get("approve") and current == request.get("digest"):
            ok, message = install(name)
            if not ok and current:
                _decline(name, current, message)
            done.append(message)
        elif current:
            _decline(name, current, decision.get("how") or "declined")
            done.append(f"Not installed: {name} ({decision.get('how') or 'declined'}).")
    if changed:
        _write_install_requests(data)
    declined = _declined()
    for name, record in sorted(_ledger().items()):
        folder = TOOLS_DIR / name
        if not NAME.match(name) or not folder.is_dir() or (PROPOSED_DIR / name).exists():
            continue
        if _hashes(folder) == record.get("sha256"):
            continue
        digest = _digest(folder)
        if declined.get(name, {}).get("digest") == digest:
            continue
        ok, message = propose(folder)
        if not ok:
            _decline(name, digest, message)
        log.info("Tool %s changed since it was approved: %s", name, message.splitlines()[0])
    waiting = {r.get("name") for r in pending_install_requests()}
    declined = _declined()
    for folder in sorted(PROPOSED_DIR.iterdir()) if PROPOSED_DIR.is_dir() else []:
        name = folder.name
        if not folder.is_dir() or name in waiting:
            continue
        spec, problems = validate(folder)
        if spec is None or problems:
            continue
        digest = _digest(folder)
        if declined.get(name, {}).get("digest") == digest:
            continue
        summary = approval_summary(name)
        if name in _ledger():
            summary = "updates the approved tool (its files changed since approval): " + summary
        data = _install_requests()
        data[secrets.token_hex(8)] = {
            "name": name, "summary": summary[:1500], "asked_at": now, "decision": None,
            "daemon": True, "digest": digest}
        _write_install_requests(data)
        done.append(f"Asked the user to approve {name}.")
    return done


def decide_install(request: str, approve: bool, how: str) -> bool:
    """The phone's answer to a waiting install (a fingerprint, or Deny)."""
    data = _install_requests()
    if request not in data or data[request].get("decision") is not None:
        return False
    data[request]["decision"] = {"approve": bool(approve), "how": how}
    _write_install_requests(data)
    return True


def install(name: str) -> tuple[bool, str]:
    """Only after the user approved: callers go through user_approves_install."""
    folder = PROPOSED_DIR / name
    spec, problems = validate(folder)
    if spec is None or problems:
        return False, f"Not installed: {'; '.join(problems) or 'no proposal named ' + name}"
    passed, output = _test(folder)
    if not passed:
        return False, f"Not installed: its test failed now:\n{output}"
    target = TOOLS_DIR / name
    if target.exists():
        shutil.rmtree(target)
    shutil.move(str(folder), str(target))
    ledger = _ledger()
    ledger[name] = {"approved_at": time.strftime("%Y-%m-%d %H:%M"), "sha256": _hashes(target)}
    _save_ledger(ledger)
    log.info("Tool installed: %s", name)
    return True, (f"Installed {name}. The voice assistant can use it now (use_tool), and this task can run it with "
                  f"`run {name} '<json args>'`.")


def remove(name: str) -> tuple[bool, str]:
    ledger = _ledger()
    target = TOOLS_DIR / name
    if name not in ledger and not target.exists():
        return False, f"no installed tool named {name}"
    ledger.pop(name, None)
    _save_ledger(ledger)
    if target.exists():
        shutil.rmtree(target)
    return True, f"Removed {name}."


def _approved(name: str) -> Path | None:
    record = _ledger().get(name)
    folder = TOOLS_DIR / name
    if not record or not folder.is_dir() or not NAME.match(name):
        return None
    if _hashes(folder) != record.get("sha256"):
        log.warning("Tool %s changed since it was approved; not offered until approved again", name)
        return None
    return folder


def installed() -> list[dict]:
    tools = []
    for name, record in sorted(_ledger().items()):
        folder = _approved(name)
        if folder is None:
            continue
        spec, problems = validate(folder)
        if spec and not problems:
            tools.append({**spec, "approved_at": record.get("approved_at")})
    return tools


def schemas() -> list[dict]:
    """Catalog entries (same shape as execution/tools.py)."""
    return [{"type": "function", "name": t["name"], "parameters": t["parameters"],
             "description": f"{t['description']} [a tool the assistant wrote; approved {t['approved_at']}]"}
            for t in installed()]


_context: dict[str, tuple[float, str]] = {}   # tool -> (fetched at, monotonic; its output)
_context_busy: set[str] = set()
_context_lock = threading.Lock()


def _fetch_context(name: str, args: dict) -> None:
    try:
        result = run(name, args)
        if result.ok:
            text = result.message
            if name == "forge" and not (args.get("operation") == "status" and args.get("brief")):
                from .forge_references import guidance
                text = guidance(text)
            with _context_lock:
                _context[name] = (time.monotonic(), text[:CONTEXT_MAX_CHARS])
        else:
            log.info("Tool %s context not refreshed: %s", name, result.message[:200])
    finally:
        with _context_lock:
            _context_busy.discard(name)


def context_texts(wait: float = 3.0) -> dict[str, str]:
    """{tool: its context output} for every approved tool that declares a
    read-only "context" call, for the start of a conversation. A kept output
    is used at once (fetched again in the background when older than
    CONTEXT_REFRESH_SECONDS); with none yet, the call gets `wait` seconds.
    2026-10-28: a hand-written list of the house's devices in the user's
    preferences went stale as devices changed; this one follows them."""
    found: dict[str, str] = {}
    for tool in installed():
        name = tool["name"]
        folder = _approved(name)
        context = _spec(folder).get("context") if folder is not None else None
        call = context.get("args") if isinstance(context, dict) else None
        if not isinstance(call, dict) or str(call.get("operation") or "") not in read_operations(name):
            continue
        with _context_lock:
            kept = _context.get(name)
            stale = kept is None or time.monotonic() - kept[0] > CONTEXT_REFRESH_SECONDS
            worker = None
            if stale and name not in _context_busy:
                _context_busy.add(name)
                worker = threading.Thread(target=_fetch_context, args=(name, dict(call)),
                                          name=f"tool-context-{name}", daemon=True)
        if worker is not None:
            worker.start()
            if kept is None:
                worker.join(wait)
        with _context_lock:
            kept = _context.get(name)
        if kept and kept[1].strip():
            found[name] = kept[1]
    return found


def kept_context(name: str) -> str:
    """The tool's live context output as last fetched (context_texts), or "".
    Never runs the tool: a failed call or an argument fill must not wait."""
    with _context_lock:
        kept = _context.get(name)
    return kept[1] if kept and kept[1].strip() else ""


# Journal 2026-10-01..11-24: 32 smart-home calls failed with the tool's own
# language parser ("not aware of any area called ...", "couldn't understand
# that"); 30 of them were a free-text use_tool request filled as that parser's
# question. Then she asked again in other words, or listed, instead of
# calling the device by its exact id, which the tool's context names.
_CONTEXT_ON_FAILURE = (
    "\nWhat {name} can act on now (its live context; use these exact ids in a direct call "
    "instead of asking it again in other words):\n{context}")


def read_operations(name: str) -> frozenset[str]:
    """`operation` values of an approved tool that change nothing (its
    tool.json "read_operations"): the switchboard lets those through as reads."""
    # Only this tool is hashed and checked: with every installed tool read for
    # each one, a conversation's start and each tool call went over them all.
    folder = _approved(name)
    spec, problems = validate(folder) if folder is not None else (None, [])
    return frozenset(spec.get("read_operations") or []) if spec and not problems else frozenset()


def exists(name: str) -> bool:
    return _approved(name) is not None


def _not_a_choice(folder: Path, args: dict) -> str:
    """An argument outside its schema's enum, named with the values that are
    allowed. Live 2026-10-17: the model sent operation 'look' for a camera
    and got only "unknown operation", so it never found 'describe_camera'."""
    try:
        spec = json.loads((folder / "tool.json").read_text())
    except (OSError, ValueError):
        return ""
    parameters = spec.get("parameters") or {}
    required = set(parameters.get("required") or [])
    for key, prop in (parameters.get("properties") or {}).items():
        allowed = prop.get("enum") if isinstance(prop, dict) else None
        if allowed and key in (args or {}) and args[key] not in allowed:
            # Live 2026-11-12: music got media_type 'music', was refused, and the
            # same request worked a call later as 'auto'. An optional choice with
            # an 'auto' value means "work it out": use that instead of refusing.
            if key not in required and "auto" in allowed:
                log.info("Tool argument %s=%r is not a choice; using 'auto'", key, args[key])
                args[key] = "auto"
                continue
            return f"{key} {args[key]!r} is not one of: {', '.join(map(str, allowed))}. Call again with one of these."
    return ""


def run(name: str, args: dict):
    from .actions import ActionResult
    folder = _approved(name)
    if folder is None:
        return ActionResult(False, f"{name} is not an approved tool (or changed since it was approved)")
    from .catalog import conform, usage
    spec = _spec(folder)
    schema = spec.get("parameters") if isinstance(spec.get("parameters"), dict) else {}
    if name == "forge":
        from .forge_references import normalize
        args = normalize(args or {})
    args, moved = conform(schema, dict(args or {}))
    if moved:
        log.info("Tool %s arguments fitted to its schema: %s", name, ", ".join(moved))
    slice_note = ""
    if name == "forge":
        from .forge_references import conflict, prepare_slice
        if problem := conflict(args):
            return ActionResult(False, problem)

        def read_forge(query: dict, timeout: float = 30) -> dict:
            # Parse the full response before the voice output limit cuts off large part lists.
            result = _sandboxed(folder, "run", input_text=json.dumps(query), timeout=timeout)
            if result.returncode:
                raise ValueError(result.stdout[:200])
            return json.loads(result.stdout)

        from .forge_find import find, newer_source, numbered, refused, together
        try:
            if args.get("operation") == "search" and args.get("query"):
                return ActionResult(True, _listed(find(args, read_forge)))
            # Several search results side by side are options, not a fit check.
            args = newer_source(numbered(args), lambda query: read_forge(query, 100))
            options = together(args, lambda query: read_forge(query, 100))
        except (KeyError, ValueError, TypeError, AttributeError, OSError, subprocess.TimeoutExpired) as exc:
            return ActionResult(False, refused(args, str(exc)) or f"forge {args.get('operation')} failed: {exc}")
        from .forge_missions import handoff
        if options is not None:
            args = options
        elif (handed := handoff(args)) is not None:
            return handed

        try:
            args, slice_note = prepare_slice(args, read_forge)
        except (KeyError, ValueError, TypeError, AttributeError, OSError, subprocess.TimeoutExpired) as exc:
            return ActionResult(False, f"Slice preparation failed before slicing: {exc}")

    if problem := _not_a_choice(folder, args):
        return ActionResult(False, f"{name}: {problem}")
    props = schema.get("properties") or {}
    absent = [k for k in schema.get("required") or [] if k in props and args.get(k) in (None, "")]
    if absent:
        tool = {"name": name, "parameters": schema}
        return ActionResult(False, f"{name} not run: missing {', '.join(absent)}. {usage(tool, absent, args)}")
    try:
        done = _sandboxed(folder, "run", input_text=json.dumps(args or {}), timeout=RUN_TIMEOUT)
    except subprocess.TimeoutExpired:
        return ActionResult(False, f"{name} timed out after {RUN_TIMEOUT}s")
    except OSError as exc:
        return ActionResult(False, f"{name} could not start: {exc}")
    output = (done.stdout.strip() or done.stderr.strip())[:OUTPUT_CHARS]
    if done.returncode:
        if name == "forge" and (problem := refused(args, output)):
            return ActionResult(False, problem)
        message = (f"{name} failed (exit {done.returncode}): {output or 'no output'}"
                   + _argument_hint(name, schema, args, output))
        # A failed action (not a lookup): what the tool can act on, by exact id.
        if str(args.get("operation") or "") not in read_operations(name) and (context := kept_context(name)):
            message += _CONTEXT_ON_FAILURE.format(name=name, context=context)
        return ActionResult(False, message)
    if name == "forge" and args.get("operation") in ("slice", "projection"):
        from .forge_references import projection_result
        if slice_note:
            try:
                payload = json.loads(output)
                if isinstance(payload, dict):
                    payload["support_decision"] = slice_note
                    output = json.dumps(payload, ensure_ascii=False)
            except ValueError:
                pass  # projection_result reports malformed tool output
        ok, message = projection_result(args, output)
        return ActionResult(ok, message)
    if name == "forge" and args.get("operation") == "playground":
        from .forge_references import compare_pose
        output = compare_pose(output)
    elif name == "forge" and args.get("operation") == "status" and args.get("brief"):
        from .forge_references import guidance
        output = guidance(output)[:OUTPUT_CHARS]
    return ActionResult(True, output or "done")


def _listed(answer: dict) -> str:
    """A search's answer within OUTPUT_CHARS: fewer results, never one cut in
    the middle or the "next" that says how to go on cut off."""
    results = answer.get("results") or []
    while len(text := json.dumps(answer, ensure_ascii=False)) > OUTPUT_CHARS and len(results) > 1:
        results.pop()
    return text


def _argument_hint(name: str, schema: dict, args: dict, output: str) -> str:
    """When a failed tool's message names one of its own parameters that the
    call left out ("ask needs the request in 'text'"), say exactly how to
    pass it. Live 2026-10-26: that message came back three times in a row
    and the model never found the key."""
    from .catalog import usage
    props = schema.get("properties") or {}
    named = [k for k in props if args.get(k) in (None, "")
             and re.search(rf"['\"`]{re.escape(k)}['\"`]|\b{re.escape(k)}\b(?= (is |are )?(missing|required|needed))",
                           output or "")]
    if not named:
        return ""
    return " -- " + usage({"name": name, "parameters": schema}, named, args)
