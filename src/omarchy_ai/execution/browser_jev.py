"""Gateway adapter for browser-use/jev-ultrafast.

The upstream agent is deliberately reused for its observed-DOM executor and
freshness guards. Its two model HTTP helpers are replaced at runtime: Jev
evaluation and optional field text generation both use the configured Vercel
AI Gateway key, while the selected Omarchy text model supplies only text
values. No TYPESAFE_API_KEY or OpenRouter key is read.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from . import tidy
from .actions import ActionResult

log = logging.getLogger("omarchy_ai.execution.browser_jev")
_browser_process = None
_owned_browser = None
_task_lock = threading.Lock()
# A browser task running without being shown (the user was working); the
# daemon's handover loop shows it once the user stops touching the screen.
_background_task = False
_cancel_generation = 0
# The daemon runs tasks in a program of their own (browser_process.Host); None: here.
host = None
on_background = None  # in that program: tells the daemon that a task runs unseen
_MAX_ACTIONS = 50
_MAX_SECONDS = 90
_TARGET_FILE = Path.home() / ".cache" / "omarchy-ai" / "jev-browser-target"
# Completion and step checks ride along in the decision request (no extra
# round trip). Real probe, 2026-09-22: without them upstream accepted DONE at
# p=0.50 on a Google results page after clicking a video card that never
# navigated, and at p=0.65 on the wrong Wikipedia article.
_CHECK_THRESHOLD = 0.85
# Completion: real completions scored >= 0.81, incomplete pages <= 0.25
# across the labelled sets with the final-step wording below.
_GOAL_THRESHOLD = 0.8
_MAX_DONE_REJECTIONS = 2
_MAX_STEPS = 8
# Heavy shop pages (H-E-B) exceed browser-harness's 5s CDP reply limit on
# this CPU: "Runtime.evaluate timed out after 5s waiting for the daemon"
# (2026-09-22 23:32). Raised for the duration of a task only.
_CDP_TIMEOUT = 15.0
# Gateway 503 bursts: four in ~2.3s killed a live task (23:33). Back off
# long enough to ride out a burst, still inside the 90s task budget.
_JEV_BACKOFF = (0.5, 1.0, 2.0, 3.0, 4.0)
# A dead DevTools connection surfaced as "no close frame received or sent"
# and then failed every later task instantly (4 in 7s, 2026-09-21).
_CONNECTION_ERRORS = ("no close frame", "connection closed", "connectionclosed", "broken pipe",
                      "no session with given id", "session with given id not found", "target closed",
                      "waiting for the daemon", "connection refused", "not attached")


def cancel_browser_tasks() -> None:
    """Invalidate delegated work, including threads waiting for a model."""
    global _cancel_generation
    _cancel_generation += 1
    if host is not None:
        host.tell({"type": "cancel"})
    from .desktop_jev import cancel_desktop_tasks
    cancel_desktop_tasks()


# Same control, any counter in its label: at most this many uses per task.
# Real incident (2026-09-22): an H-E-B add button relabelled itself on every
# click ("81 added", "82 added", ...), so the exact-label guard below never
# matched and the agent clicked it 45 times until the 50-action budget.
_MAX_SAME_CONTROL = 6


def _control_key(action, page):
    label = re.sub(r"\d+", "#", str(action.get("label") or "")).strip().casefold()
    return (action.get("kind"), label, urlsplit(str(page.get("url") or "")).path)


def _guard_browser_action(original, generation):
    # The browser object is reused across tasks (_agent_with_reused_tab), so
    # wrap the raw act, not the previous task's guard. 2026-10-19 21:15-21:38:
    # each task stacked one more guard holding its own, by then stale,
    # generation, so after any conversation ended every click and keystroke
    # raised "cancelled because the assistant stopped" -- nine browser tasks
    # in a row failed with 0 actions and were escalated as her failures.
    original = getattr(original, "__dict__", {}).get("_unguarded", original)
    recent = []
    uses: dict = {}

    def guarded(action, page, text=None):
        if generation != _cancel_generation:
            raise RuntimeError("Browser task cancelled because the assistant stopped")
        if action.get("kind") not in ("wait", "scroll"):
            control = _control_key(action, page)
            uses[control] = uses.get(control, 0) + 1
            if uses[control] > _MAX_SAME_CONTROL:
                raise RuntimeError(f"Stopped: used the same control ({action.get('label', 'control')!s:.60}) "
                                   f"{_MAX_SAME_CONTROL} times in one task; check the page (e.g. a cart "
                                   "quantity) before continuing")
        # Reusing a search field is expected for multi-item tasks. Include the
        # generated value so distinct queries do not look like a stuck loop,
        # while still stopping repeated attempts with the same value.
        key = (action.get("kind"), action.get("label"), page.get("url"), text)
        # Fingerprints change when a menu toggles, so fingerprint-only
        # progress detection does not catch repeated Times-button clicks.
        # Scrolling a long page is one move made many times: "scroll to the
        # middle" was stopped after three (2026-10-29 21:29), twice.
        limit = _MAX_SAME_SCROLLS if action.get("kind") == "scroll" else 3
        if action.get("kind") != "wait" and recent[-2 * limit:].count(key) >= limit:
            raise RuntimeError(f"Stopped repeated interaction with {action.get('label', 'control')}")
        recent.append(key)
        return original(action, page, text=text)
    guarded._unguarded = original
    return guarded


_MAX_SAME_SCROLLS = 12

# A control whose use left the page unchanged this many times in a row is
# taken out of Jev's choices until something on the page does change.
_NO_EFFECT_STRIKES = 2


def _base_label(label: str) -> str:
    """The control behind an action: a text box is offered both as `fill X`
    and as `click "Open X"`; both are the same box."""
    label = str(label or "")
    return label[5:] if label.startswith("Open ") else label


class _Moves:
    """What has not worked, so the agent must try something else.

    2026-10-20 00:33-00:35: in ChatGPT's tab the message was already typed;
    the agent clicked the box ("Open Ask ChatGPT") over and over -- three
    browser tasks, every one stopped for repeating itself -- while the Send
    button sat next to it. Upstream only notices three unchanged pages and
    gives up. Here the second use of one control that changes nothing
    removes it from the choices (and says so in the goal), so the next
    decision has to be a different move. Any move that does change the page
    lifts every ban: the box is offered again for the next message."""

    def __init__(self) -> None:
        self.strikes: dict[str, int] = {}
        self.banned: set[str] = set()

    def note(self, item: dict) -> str | None:
        """One executed action; the label newly banned, if any."""
        if item.get("kind") == "wait":
            return None
        if item.get("page_changed"):
            self.strikes.clear()
            self.banned.clear()
            return None
        if item.get("page_changed") is not False:
            return None
        key = _base_label(item.get("action"))
        self.strikes[key] = self.strikes.get(key, 0) + 1
        if self.strikes[key] >= _NO_EFFECT_STRIKES and key not in self.banned:
            self.banned.add(key)
            return key
        return None

    def filter(self, page):
        if self.banned and isinstance(page, dict) and page.get("actions"):
            page["actions"] = [a for a in page["actions"]
                               if a.get("kind") in ("scroll", "wait") or _base_label(a.get("label")) not in self.banned]
        return page


_MAX_UPLOAD_FILES = 10
_MAX_UPLOAD_BYTES = 200 * 1024 * 1024
_UPLOAD_STEP = re.compile(r"\b(upload|attach|choose|select|pick|browse)\b.{0,60}\bfiles?\b|\bfiles?\b.{0,30}\bupload",
                          re.IGNORECASE)


def _upload_paths(args: dict, config) -> tuple[list[str], str | None]:
    """The local files a task may upload: inside the allowed file roots,
    regular files, no dotfile or dot-folder (keys, tokens, app config)."""
    from . import files as local_files
    raw = args.get("files")
    if raw in (None, "", []):
        return [], None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or len(raw) > _MAX_UPLOAD_FILES:
        return [], f"files must be a list of at most {_MAX_UPLOAD_FILES} local file paths"
    paths = []
    for value in raw:
        try:
            path = local_files.resolve_path(value, config, must_exist=True)
        except local_files.FileAccessError as error:
            return [], f"cannot upload {str(value)[:200]!r}: {error}"
        if not path.is_file():
            return [], f"cannot upload {str(path)!r}: it is not a regular file"
        if any(part.startswith(".") for part in path.parts[1:]):
            return [], f"cannot upload {str(path)!r}: hidden files and folders are never uploaded"
        if path.stat().st_size > _MAX_UPLOAD_BYTES:
            return [], f"cannot upload {str(path)!r}: larger than {_MAX_UPLOAD_BYTES // (1024 * 1024)} MB"
        paths.append(str(path))
    return paths, None


# The first visible, enabled, still-empty file field whose `accept` (if it
# names extensions) takes these files. File fields are never among the
# agent's choices (upstream snapshot.js leaves type=file out), and clicking
# one opens the OS picker, which CDP input cannot drive: 2026-11-28 22:27,
# Transmission's "Open torrent" was clicked until the repeat guard stopped
# the task, twice, with the dialog's file field sitting open.
_FILE_FIELD = """(names => {
  const fits = e => {
    const exts = (e.accept || '').split(',').map(t => t.trim().toLowerCase()).filter(t => t.startsWith('.'));
    return !exts.length || names.every(n => exts.some(x => n.toLowerCase().endsWith(x)));
  };
  const usable = e => e.isConnected && !e.disabled && !e.files?.length && fits(e) &&
    !e.closest('[inert]') && (e.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}) ||
      [...(e.labels || [])].some(l => l.checkVisibility()));
  return [...document.querySelectorAll('input[type=file]')].find(usable) || null;
})"""
_FIELD_LABEL = ("function() { return ([...(this.labels || [])].map(l => l.innerText).join(' ') || "
                "this.getAttribute('aria-label') || this.title || this.name || 'file').trim().slice(0, 80); }")


class _Uploads:
    """Attaches the task's files to the page's upload field once it shows."""

    def __init__(self, paths: list[str]):
        self.paths = paths
        self.attached: list[str] = []
        self.field = ""

    @property
    def pending(self) -> bool:
        return bool(self.paths) and not self.attached

    def attach(self, browser) -> bool:
        if not self.pending:
            return False
        names = [Path(p).name for p in self.paths]
        try:
            found = browser.call("Runtime.evaluate", expression=f"{_FILE_FIELD}({json.dumps(names)})",
                                 returnByValue=False).get("result") or {}
            object_id = found.get("objectId")
            if not object_id:
                return False
            multiple = browser.call("Runtime.callFunctionOn", objectId=object_id, returnByValue=True,
                                    functionDeclaration="function() { return this.multiple; }")
            files = self.paths if (multiple.get("result") or {}).get("value") else self.paths[:1]
            browser.call("DOM.setFileInputFiles", files=files, objectId=object_id)
            count = browser.call("Runtime.callFunctionOn", objectId=object_id, returnByValue=True,
                                 functionDeclaration="function() { return this.files.length; }")
            if (count.get("result") or {}).get("value") != len(files):
                log.warning("browser upload: the file field did not take %s", names)
                return False
            label = browser.call("Runtime.callFunctionOn", objectId=object_id, returnByValue=True,
                                 functionDeclaration=_FIELD_LABEL)
            self.field = str((label.get("result") or {}).get("value") or "file")
            browser.call("Runtime.releaseObject", objectId=object_id)
        except Exception:
            log.exception("browser upload: could not attach %s", names)
            return False
        self.attached = files
        log.info("browser upload: attached %s to %r", [Path(p).name for p in files], self.field)
        return True


def _filter_observe(original, moves: _Moves):
    original = getattr(original, "__dict__", {}).get("_unfiltered", original)

    def observe(*args, **kwargs):
        return moves.filter(original(*args, **kwargs))
    observe._unfiltered = original
    return observe


def _untried(state, history) -> str:
    """The page's controls the task never used, for a stuck result: what to try next."""
    used = {_base_label(h.get("action")) for h in history or []}
    labels = []
    for action in ((state or {}).get("page") or {}).get("actions") or []:
        label = _base_label(action.get("label"))
        if action.get("kind") in ("click", "fill") and label and label not in used and label not in labels:
            labels.append(label)
    return (" Controls on the page it did not try: " + ", ".join(repr(l[:40]) for l in labels[:12])
            + ". Do the unfinished step yourself with browser_control (click or type, one step).") if labels else ""


def _dedicated_window(clients):
    """The automation Chromium's window, by the omarchy-ai-browser unit's PID.

    By class alone it could be the user's own browser (Omarchy's default is
    Chromium too), and the class here is "chromium-browser", which the old
    {"chromium", "google-chrome"} check never matched."""
    try:
        shown = subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value",
                                "omarchy-ai-browser.service"], capture_output=True, text=True, timeout=5)
        pid = int((shown.stdout or "0").strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        pid = 0
    mine = [c for c in clients if pid and c.get("pid") == pid and c.get("mapped", True)]
    return min(mine, key=lambda c: c.get("focusHistoryID", 1_000)) if mine else None


def _focus_dedicated_window() -> None:
    """Show the Jev Chromium on the user's CURRENT workspace.

    Real bug (2026-09-22): the window stays wherever it was first opened
    (workspace 1 here), and with Hyprland's misc:focus_on_activate=true the
    CDP Target.activateTarget of every browser_task pulled the user over to
    it. Moving the window here first (silently) keeps the user in place.
    Call this BEFORE activating the target."""
    try:
        from .actions import _desktop_env, _hyprctl_dispatch
        env = _desktop_env()
        clients = json.loads(subprocess.check_output(["hyprctl", "clients", "-j"], env=env, text=True))
        current = json.loads(subprocess.check_output(["hyprctl", "activeworkspace", "-j"], env=env, text=True)).get("id")
        target = _dedicated_window(clients)
        if not target or not target.get("address"):
            return
        address = target["address"]
        if tidy.ledger and _task_lock.locked() and tidy.ledger.active != address:
            tidy.ledger.expect_focus(address)
        if current is not None and (target.get("workspace") or {}).get("id") != current:
            _hyprctl_dispatch(f'hl.dsp.window.move({{ workspace = {int(current)}, window = "address:{address}", follow = false }})',
                              ["movetoworkspacesilent", f"{int(current)},address:{address}"])
            log.info("moved dedicated browser window to the current workspace %s", current)
        _hyprctl_dispatch(f'hl.dsp.focus({{ window = "address:{address}" }})', ["focuswindow", f"address:{address}"])
        log.info("focused dedicated browser window: %s", target.get("title", "Chromium"))
    except Exception:
        log.debug("could not focus dedicated browser window", exc_info=True)


def forget_tab(target: str) -> None:
    """This tab was closed: the next task must not reuse it."""
    global _owned_browser
    if getattr(_owned_browser, "target", None) == target:
        _owned_browser = None
    if host is not None:
        host.tell({"type": "forget", "target": target})


def show_running_task() -> None:
    """Bring the browser AND the task's own tab to the user. Moving only the
    window left Chromium showing whichever tab was in front ("it happened on
    a different tab", 2026-09-23)."""
    _focus_dedicated_window()
    target = getattr(_owned_browser, "target", None)
    if host is not None:  # the helper has the tab; it notes which one
        try:
            target = _TARGET_FILE.read_text().strip()
        except OSError:
            target = None
    if target:
        try:
            from browser_harness.helpers import cdp
            cdp("Target.activateTarget", targetId=target)
        except Exception:
            log.debug("could not activate the task tab", exc_info=True)


# Keep the dedicated browser rendering and navigating while its window is
# hidden, occluded or behind the session lock. Real failure (2026-10-18
# 19:04): with the screen locked, every browser_task stopped at "Page.navigate
# timed out after 15s waiting for the daemon" with the tab on about:blank;
# after unlocking, the same tasks loaded pages. None of these weakens the
# sandbox or web security; they only switch off background throttling.
_RENDER_WHEN_HIDDEN_FLAGS = (
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-background-timer-throttling",
)
_PROC = Path("/proc")
# One launch (or restart) at a time: two callers must not both start a unit.
_launch_lock = threading.Lock()


def _running_browser_lacks_flags() -> bool:
    """True only when the running omarchy-ai-browser unit's Chromium is known
    to have been started without _RENDER_WHEN_HIDDEN_FLAGS (one launched
    before they existed). Unknown (no PID, unreadable /proc): False."""
    try:
        shown = subprocess.run(["systemctl", "--user", "show", "-p", "MainPID", "--value",
                                "omarchy-ai-browser.service"], capture_output=True, text=True, timeout=5)
        pid = int((shown.stdout or "0").strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if pid <= 0:
        return False
    try:
        argv = (_PROC / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    args = {a.decode(errors="replace") for a in argv if a}
    if not any(a.endswith("chromium") for a in args):
        return False
    return not all(flag in args for flag in _RENDER_WHEN_HIDDEN_FLAGS)


def _ensure_dedicated_browser(restart_stale: bool = False) -> None:
    """Start the browser-use-only Chromium profile with a stable CDP port.

    restart_stale (a new browser_task only): a dedicated browser that is
    running without _RENDER_WHEN_HIDDEN_FLAGS is restarted once so it picks
    them up, and only while no browser task holds the task lock. Showing,
    inspecting or resuming never restarts it (the user may be typing in it).
    The profile keeps cookies and sign-ins across the restart."""
    with _launch_lock:
        _ensure_dedicated_browser_locked(restart_stale)


def _ensure_dedicated_browser_locked(restart_stale: bool) -> None:
    global _owned_browser
    endpoint = "http://127.0.0.1:9229"
    # A 0.3s probe misread a busy Chromium (heavy ad page) as dead, then the
    # relaunch collided with the still-running unit and the task failed
    # before any action (2026-09-22). Probe patiently, and while the unit is
    # alive wait for it rather than launching a second one.
    unit_active = subprocess.run(["systemctl", "--user", "is-active", "--quiet", "omarchy-ai-browser.service"],
                                 check=False).returncode == 0
    for _ in range(4 if unit_active else 1):
        try:
            urllib.request.urlopen(endpoint + "/json/version", timeout=2).close()
        except Exception:
            time.sleep(0.5)
            continue
        if not (restart_stale and unit_active and _running_browser_lacks_flags()):
            os.environ["BU_CDP_URL"] = endpoint
            return
        if not _task_lock.acquire(blocking=False):
            # A task is running in it: keep it; a later task restarts it.
            os.environ["BU_CDP_URL"] = endpoint
            return
        try:
            log.warning("dedicated Chromium was started without the render-when-hidden flags; restarting it")
            subprocess.run(["systemctl", "--user", "stop", "omarchy-ai-browser.service"], check=False, timeout=20)
            _owned_browser = None
            _launch_dedicated_browser(endpoint)
        finally:
            _task_lock.release()
        return
    if unit_active:
        log.warning("dedicated Chromium unit is running but CDP is unresponsive; restarting it")
        subprocess.run(["systemctl", "--user", "stop", "omarchy-ai-browser.service"], check=False, timeout=20)
    # The process may have crashed while BU_CDP_URL remained in the daemon
    # environment. Clear stale routing so the next request can relaunch
    # Chromium instead of waiting 30s for a dead endpoint.
    _launch_dedicated_browser(endpoint)


def _launch_dedicated_browser(endpoint: str) -> None:
    os.environ.pop("BU_CDP_URL", None)
    os.environ.pop("BU_CDP_WS", None)
    # Use an explicit argument set for the automation profile.
    binary = "/usr/lib/chromium/chromium"
    if not Path(binary).exists():
        raise RuntimeError("dedicated Chromium binary /usr/lib/chromium/chromium is unavailable")
    profile = Path.home() / ".cache" / "omarchy-ai" / "jev-browser"
    profile.mkdir(parents=True, exist_ok=True)
    # User services may start before the graphical session exports these.
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    if not os.environ.get("WAYLAND_DISPLAY"):
        sockets = sorted(runtime.glob("wayland-*"))
        if sockets:
            os.environ["WAYLAND_DISPLAY"] = sockets[0].name
    os.environ.setdefault("DISPLAY", ":0")
    browser_argv = [
        binary, "--remote-debugging-port=9229", f"--user-data-dir={profile}",
        "--no-first-run", "--no-default-browser-check", "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble", *_RENDER_WHEN_HIDDEN_FLAGS,
        "--ozone-platform=wayland", "about:blank",
    ]
    # Keep Chromium's GPU/renderer children out of omarchy-ai.service.
    # Chromium can move its main PID to a desktop scope while its children
    # remain in the launching service, whose restart then kills them.
    launch = ["systemd-run", "--user", "--collect",
              "--unit=omarchy-ai-browser", "--property=Type=exec"]
    for variable in ("WAYLAND_DISPLAY", "DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if os.environ.get(variable):
            launch.append(f"--setenv={variable}={os.environ[variable]}")
    # A failed previous unit keeps its name reserved; clear it first.
    subprocess.run(["systemctl", "--user", "reset-failed", "omarchy-ai-browser.service"],
                   check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(launch + ["--", *browser_argv], check=True,
                   capture_output=True, text=True, timeout=10)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(endpoint + "/json/version", timeout=0.5).close()
            os.environ["BU_CDP_URL"] = endpoint
            return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("dedicated Chromium did not expose CDP on port 9229")


def _same_site(first: str, second: str) -> bool:
    try:
        return urlsplit(first).scheme in {"http", "https"} and urlsplit(first).netloc == urlsplit(second).netloc
    except (TypeError, ValueError):
        return False


def _adopt_existing_tab():
    """Attach to the one surviving automation page after daemon restarts."""
    try:
        from browser_harness.helpers import cdp
        from jev_ultrafast.browser import Browser
        targets = cdp("Target.getTargets").get("targetInfos", [])
        pages = [t for t in targets if t.get("type") == "page"]
        try:
            remembered = _TARGET_FILE.read_text().strip()
        except OSError:
            remembered = ""
        # The tab used last time wins, even if it sits on about:blank:
        # creating a fresh tab per daemon restart is how tabs piled up.
        target = next((t for t in pages if t.get("targetId") == remembered), None)
        if target is None and tidy.ledger:
            return None  # a random surviving page can belong to the user
        if target is None:
            web = [t for t in pages if str(t.get("url") or "").startswith(("http://", "https://"))]
            if not web:
                return None
            target = web[-1]
        browser = Browser.__new__(Browser)
        browser.target = target["targetId"]
        browser.session = cdp(
            "Target.attachToTarget", targetId=browser.target, flatten=True,
        )["sessionId"]
        _full_window(browser)
        browser.call("Emulation.setFocusEmulationEnabled", enabled=True)
        _remember_target(browser.target)
        log.info("adopted existing dedicated browser target: %s", browser.target)
        return browser
    except Exception:
        log.debug("no existing browser target could be adopted", exc_info=True)
        return None


def _full_window(browser) -> None:
    """Let the page fill its window. jev_ultrafast's Browser() pins every tab
    it opens to 1120x780, which left the right ~18% of the user's 1366-wide
    screen empty on every site (2026-10-29); clearing also frees a tab an
    older build had shrunk."""
    try:
        browser.call("Emulation.clearDeviceMetricsOverride")
    except Exception:  # noqa: BLE001 -- a narrower page still works
        log.debug("could not clear the page size override", exc_info=True)


def _remember_target(target_id) -> None:
    try:
        _TARGET_FILE.parent.mkdir(parents=True, exist_ok=True)
        _TARGET_FILE.write_text(str(target_id or ""))
    except OSError:
        pass


def _connection_error(error) -> bool:
    text = str(error).casefold()
    return any(marker in text for marker in _CONNECTION_ERRORS)


def _reset_connection() -> None:
    """Drop the cached tab session and let the harness self-heal its daemon."""
    global _owned_browser
    _owned_browser = None
    try:
        from browser_harness.admin import ensure_daemon
        ensure_daemon()
    except Exception:
        log.warning("browser harness could not be healed", exc_info=True)


def _owned_browser_alive() -> bool:
    if _owned_browser is None:
        return False
    try:
        _owned_browser.call("Runtime.evaluate", expression="1", returnByValue=True)
        return True
    except Exception:
        return False


# First point (over the element's own boxes and its children's) whose
# hit-test really lands inside the element. Upstream clicks the geometric
# centre, which on Google results is covered by an overlay span: Jev chose
# the right result at p=1.00 four times and nothing navigated (2026-09-22).
_CLICK_POINT = """(n => { const e = window.__jevFast?.nodes.get(n);
  if (!e?.isConnected || e.matches(':disabled') || e.closest('[aria-disabled="true"],[inert]') ||
      !e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})) return null;
  const boxes = [...e.getClientRects(), ...[...e.querySelectorAll('*')].slice(0, 40).flatMap(c => [...c.getClientRects()])];
  for (const r of boxes) { if (!r.width || !r.height) continue;
    for (const [fx, fy] of [[.5,.5],[.2,.5],[.8,.5],[.5,.25],[.5,.75]]) {
      const x = r.x + r.width*fx, y = r.y + r.height*fy;
      if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) continue;
      const hit = document.elementFromPoint(x, y);
      if (hit && e.contains(hit)) return {x, y}; } }
  return null; })"""


def _click_on_element(original):
    """Wrap jev_ultrafast.browser.browser_operation: clicks land on a point
    the element really owns; everything else is upstream's code path."""
    def operation(request):
        from browser_harness.helpers import cdp
        action = request.get("action") or {}
        if request.get("operation") != "act" or action.get("kind") != "click" or type(action.get("node")) is not int:
            return original(request)
        session = request["session"]
        found = cdp("Runtime.evaluate", session_id=session, expression=_CLICK_POINT + f"({action['node']})",
                    returnByValue=True).get("result", {}).get("value")
        if not found:
            return original(request)  # upstream decides: covered/stale
        for event in ("mouseMoved", "mousePressed", "mouseReleased"):
            cdp("Input.dispatchMouseEvent", session_id=session, type=event, x=found["x"], y=found["y"],
                button="none" if event == "mouseMoved" else "left", clickCount=1)
        return {"executed": action["id"]}
    return operation


def _page_targets():
    from browser_harness.helpers import cdp
    return [t for t in cdp("Target.getTargets").get("targetInfos", []) if t.get("type") == "page"]


def _absorb_new_tabs(browser, known: set) -> bool:
    """Keep ONE tab: a click that opened a new tab (target=_blank,
    window.open) is folded back into the owned tab. Without this the agent
    keeps observing the unchanged original page, clicks the same link again
    and trips the repeated-interaction stop."""
    from browser_harness.helpers import cdp
    try:
        fresh = [t for t in _page_targets() if t["targetId"] not in known and t["targetId"] != browser.target
                 and t.get("openerId") == browser.target]
    except Exception:
        return False
    if not fresh:
        return False
    url = ""
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:  # popups start on about:blank
        try:
            current = {t["targetId"]: t for t in _page_targets()}
        except Exception:
            break
        urls = [str(current.get(t["targetId"], {}).get("url") or "") for t in fresh]
        url = next((u for u in reversed(urls) if u.startswith(("http://", "https://"))), "")
        if url:
            break
        time.sleep(0.1)
    for target in fresh:
        try:
            if tidy.ledger:
                # Close at task exit, under the same lock/focus checks as the main page.
                parent = tidy.ledger.tabs.get(browser.target)
                tidy.ledger.tab(target["targetId"], keep=bool(parent and parent.keep), reason="popup")
            elif not tidy.managed:
                cdp("Target.closeTarget", targetId=target["targetId"])
        except Exception:
            pass
        known.add(target["targetId"])
    if url:
        browser.call("Page.navigate", url=url)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if browser.evaluate("document.readyState") == "complete":
                    break
            except Exception:
                pass
            time.sleep(0.05)
        log.info("folded a new tab back into the owned tab: %s", url)
    return bool(url)


def _settle(browser, timeout: float = 6.0):
    """Wait for a loading page to hold still before Jev judges it. Jev chose
    BLOCKED twice at 0 actions on heb.com while the app was still loading."""
    deadline = time.monotonic() + timeout
    page = browser.observe(screenshot=False)
    while time.monotonic() < deadline:
        time.sleep(0.6)
        try:
            again = browser.observe(screenshot=False)
        except Exception:
            continue
        if again.get("fingerprint") == page.get("fingerprint") and again.get("actions"):
            return again
        page = again
    return page


class _Progress:
    """Ordered steps plus the Jev checks carried by every decision request.

    Finishing is not Jev's DONE choice: DONE is withheld from the operation
    question and granted only when the independent goal check passes."""

    def __init__(self, goal: str, steps: list[str] | None):
        self.goal = goal
        self.steps = steps or [goal]
        self.index = 0
        self.checks: dict | None = None
        self.rejections = 0
        self.typed: set[int] = set()  # steps whose quoted text a field on the page already holds
        self.sent: dict[int, int] = {}  # typed steps seen sent
        self.observed: list[str] = []  # what the page itself showed, for the goal check
        self.after_sent = ""  # the page text after the last sent text
        self.after_p: float | None = None
        self.no_effect: list[str] = []  # controls taken out of the choices (_Moves)
        self.uploaded: list[str] = []  # file names the harness attached to the page (_Uploads)
        self.upload_steps: set[int] = set()  # steps that picked those files, done by the attach
        self.upload_wanted: list[str] = []  # file names the task was given to upload

    def render(self) -> str:
        scroll = (" If the element needed next is not among the offered elements, use SCROLL_DOWN "
                  "to reveal more of the page instead of searching again.")
        if len(self.steps) == 1:
            return self.goal + scroll + self._tried()
        lines = [f"Overall goal: {self.goal}", "Steps, strictly in this order:"]
        for i, step in enumerate(self.steps):
            mark = "done" if i < self.index else "CURRENT" if i == self.index else "later"
            lines.append(f"{i + 1}. [{mark}] {step}")
        lines.append(f"Work only on step {self.index + 1} now. Never repeat a done step or start a later one early."
                     + scroll)
        return "\n".join(lines) + self._tried()

    def _tried(self) -> str:
        note = ""
        if self.uploaded:
            note = (f"\nThe file(s) {', '.join(self.uploaded)} are already attached to the page's upload field. "
                    "Never open the file picker or the upload dialog again: submit it with the dialog's "
                    "add, upload, open or confirm button.")
        if not self.no_effect:
            return note
        return note + ("\nAlready tried with no effect on the page, so no longer offered: "
                + ", ".join(repr(label[:60]) for label in self.no_effect[-5:])
                + ". Reach the step another way, e.g. the button that sends or submits it.")

    def questions(self) -> dict:
        # One literal yes/no per step (TypeSafe: "ask each decision one way").
        # A page often proves a later step but not an earlier one (an article
        # page does not show the search that led to it: 0.61 vs 0.88 in a
        # real probe), so progress follows the furthest confirmed step.
        questions = {}
        for i, step in enumerate(self.steps[:-1]):
            questions[f"omarchy_step_{i}"] = {"type": "boolean", "instructions": {
                "step": step,
                # Wording picked on a labelled set of real pages (STATUS.md
                # 2026-09-22): "does the page show `step` completed?" scored
                # correct steps as low as 0.05.
                "question": "Given the page the browser is on now (`page.url`, `page.title`), has `step` "
                            "already been accomplished? A search is accomplished once its results, or a page "
                            "reached from them, are showing. Opening a target is accomplished only when that "
                            "target page itself is open."}}
        # Completion judges only the FINAL step: a destination page cannot
        # prove the earlier steps (those are the tracker's job). Judged on the
        # whole goal, a generic "Package manager" article passed at 0.88.
        observed = {"observed_by_the_harness": self.observed} if self.observed else {}
        if self.after_sent:
            # Narrow on purpose: on the broad goal question a chat reply
            # scored 0.61-0.68 (2026-10-20 replay), never the bar.
            questions["omarchy_after_sent"] = {"type": "boolean", "instructions": {
                "final_step": self.steps[-1], "text_after_the_sent_message": self.after_sent,
                "question": "The message was sent. Does `text_after_the_sent_message` already show what "
                            "`final_step` waits for (for example the other side's reply, or a confirmation)? "
                            "A loading indicator or only interface labels is not."}}
        questions["omarchy_goal_done"] = {"type": "boolean", "instructions": {
            "final_step": self.steps[-1], **observed,
            # Picked on labelled real pages (STATUS.md 2026-09-22): "a search
            # ends on its results page" alone made Jev reject omarchy.us for
            # "search Google ... and navigate to the first result" (0.35);
            # judging only the LAST requested thing fixed it (0.81) while the
            # incomplete pages stayed <= 0.09.
            "question": "Look at the LAST thing `final_step` asks for. If that last thing is a search, its "
                        "results page completes it. If it is opening, visiting or navigating to something, "
                        "only that exact page itself completes it: not a results page, not a broader or "
                        "related page, not a page that only links to it. Is the page now open (`page.url`, "
                        "`page.title`) what completes `final_step`? `recent_actions` shows how the browser "
                        "got here. For clicking a control, sending a sign-in link, saving, or another action, "
                        "judge the resulting visible confirmation or changed state, not whether the original "
                        "button is still present. A confirmation page can prove that action completed even "
                        "though the overall workflow still needs another tool or user input. Do not infer "
                        "success from a click alone; require visible evidence of its effect."}}
        return questions

    def read(self, answers: dict) -> None:
        def p(name):
            value = (answers.pop(name, None) or {}).get("probability")
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1 else None
        steps = [p(f"omarchy_step_{i}") for i in range(len(self.steps) - 1)]
        self.after_p = p("omarchy_after_sent")
        self.checks = {"steps": steps, "goal": p("omarchy_goal_done")}

    def see(self, page: dict | None) -> None:
        """Confirm steps from the page itself. Jev's step check reads the URL
        and title, which in a chat never change: 2026-10-20 00:33 the message
        sat in ChatGPT's box and "type it" never counted as done, and in the
        replay that followed the message was sent and answered while "send
        it" and "wait for the reply" stayed unconfirmed.

        - a step that types a quoted text is done when a field holds it;
        - it was sent when the text has left every field and shows on the
          page, which also completes the step after it;
        - what the page shows after it (a reply, a confirmation, an error)
          goes to the goal check, which judges it."""
        norm = lambda text: " ".join(str(text or "").split()).casefold()  # noqa: E731
        page = page or {}
        values = [norm(a.get("value")) for a in page.get("actions") or [] if a.get("kind") == "fill"]
        shown = norm(page.get("text"))
        for i, step in enumerate(self.steps):
            text = norm(_quoted_value(step))
            if not text:
                continue
            if i < len(self.steps) - 1 and any(text in value for value in values):
                self.typed.add(i)
            elif i in self.typed and text in shown and not any(text in value for value in values):
                if i not in self.sent:
                    self.sent[i] = 0
                    self._observe(f"the text typed for step {i + 1} left the box and now shows on the page: sent")
                # What follows it now (a reply, a confirmation, an error): Jev judges it.
                raw = " ".join(str(page.get("text") or "").split())
                at = raw.casefold().rfind(text)
                self.after_sent = raw[at + len(text):].strip()[:500] if at >= 0 else ""

    def uploaded_files(self, names: list[str], field: str) -> None:
        """The harness attached these files: the steps that pick them are done."""
        self.uploaded = names
        self._observe(f"the harness attached {', '.join(names)} to the page's file field ({field!r})")
        for i, step in enumerate(self.steps[:-1]):
            if any(name.casefold() in step.casefold() for name in names) or _UPLOAD_STEP.search(step):
                self.upload_steps.add(i)

    def _observe(self, line: str) -> None:
        if line not in self.observed:
            self.observed = (self.observed + [line])[-4:]

    def advance(self) -> bool:
        confirmed = [i for i, value in enumerate((self.checks or {}).get("steps") or [])
                     if value is not None and value >= _CHECK_THRESHOLD] + sorted(self.typed)
        confirmed += [i + 1 for i in self.sent if i + 1 < len(self.steps) - 1]
        confirmed += sorted(self.upload_steps)
        if self.goal_verified():
            confirmed.append(len(self.steps) - 1)
        target = min(max(confirmed) + 1, len(self.steps) - 1) if confirmed else self.index
        if target > self.index:  # never move backwards
            self.index = target
            return True
        return False

    def note_page(self, url: str) -> None:
        if self.goal_verified():
            self.verified_url = url

    def verified_here(self, url: str) -> bool:
        verified = getattr(self, "verified_url", None)
        return bool(verified) and _same_page(verified, url)

    def goal_verified(self) -> bool:
        goal = (self.checks or {}).get("goal")
        if self.sent and self.after_p is not None and self.after_p >= _GOAL_THRESHOLD:
            return True
        return goal is not None and goal >= _GOAL_THRESHOLD

    def summary(self) -> str:
        unattached = (f" The file(s) {', '.join(self.upload_wanted)} were never attached: no upload field "
                      "on the page took them." if self.upload_wanted and not self.uploaded else "")
        if len(self.steps) == 1:
            return unattached
        done = len(self.steps) if self.goal_verified() else self.index
        return (f" Steps verified: {done}/{len(self.steps)}"
                + (f"; next unfinished: {self.steps[done]!r}." if done < len(self.steps) else ".") + unattached)


def _same_page(first: str, second: str) -> bool:
    try:
        a, b = urlsplit(first), urlsplit(second)
        return (a.netloc, a.path.rstrip("/"), a.query) == (b.netloc, b.path.rstrip("/"), b.query)
    except (TypeError, ValueError):
        return False


def _front_page(url: str) -> bool:
    try:
        parts = urlsplit(url if "//" in url else "https://" + url)
    except ValueError:
        return False
    return parts.path in ("", "/") and not parts.query and not parts.fragment


def _means_open_page(goal: str, page: dict) -> bool:
    """Jev: is the goal about the page already open, not a new job on its
    site? (A new Wikipedia search must leave the last article, 2026-09-22;
    "read the conversation on the active tab" must not leave it.)"""
    from ..core.jev import Jev, boolean
    try:
        answer = Jev().ask({"goal": goal[:600], "open_page": {"url": page.get("url"), "title": page.get("title")}},
                           {"open": boolean("Is `goal` about the page that is already open (`open_page`): to read, "
                                            "continue, reply in or act on that page or conversation, rather than "
                                            "a new search or job that starts from the site's front page?")},
                           timeout=3, retries=0, fail_fast=True)
    except Exception:  # noqa: BLE001 -- unsure: start from the given address, as before
        return False
    return answer["open"]["p"] >= 0.7


def _agent_with_reused_tab(Agent, url: str, goal: str, resume: bool = False):
    """Create fresh task state while retaining one browser target and cart."""
    global _owned_browser
    if _owned_browser is None or not getattr(_owned_browser, "target", None):
        _owned_browser = _adopt_existing_tab()

    def fresh():
        global _owned_browser
        agent = Agent(url, goal, screenshots=False)
        _owned_browser = agent.browser
        if tidy.ledger:
            tidy.ledger.tab(agent.browser.target)
        _remember_target(agent.browser.target)
        return agent

    browser = _owned_browser
    if browser is None:
        return fresh()
    page = browser.observe(screenshot=False)
    current_url = str(page.get("url") or "")
    # Only an explicit resume keeps same-site progress (a half-filled form,
    # a search in progress). A NEW task on the same site used to inherit the
    # previous task's page and block with 0 actions (Hyprland after an Arch
    # Linux article, 2026-09-22), so it now starts from its own URL.
    keep = _same_site(current_url, url) if resume else _same_page(current_url, url)
    # Just the site's front page, while a page of that site is open: the
    # model names the site, not the page it means. 2026-10-20 00:49 "read
    # the conversation on the active ChatGPT tab" with url chatgpt.com/ left
    # that conversation for an empty new chat.
    keep = keep or (_same_site(current_url, url) and _front_page(url) and _means_open_page(goal, page))
    if tidy.ledger:
        existing = tidy.ledger.tabs.get(browser.target)
        protected = not existing or existing.keep or existing.reason == "user"
        if protected and not keep:
            return fresh()  # never navigate away from a handed-over or pre-existing page
        tidy.ledger.tab(browser.target, keep=protected)
    if not keep:
        browser.call("Page.navigate", url=url)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if browser.evaluate("document.readyState") == "complete":
                break
            time.sleep(0.02)
        page = browser.observe(screenshot=False)

    agent = Agent.__new__(Agent)
    agent.pending_text = None
    agent.browser = browser
    agent.record_dir = None
    agent.screenshots = False
    agent.state = dict(
        browser=browser, goal=goal, page=page, decision=None, history=[],
        status="ready", plan=[goal], plan_index=0, decisions=[], text_calls=[],
        elapsed_ms=0, started_at=None, record=False,
    )
    return agent


_QUOTED = re.compile(r'"([^"]{1,200})"|“([^”]{1,200})”')


def _quoted_value(step: str) -> str | None:
    """The single quoted value in a step (`Search for "eggs"` -> eggs)."""
    values = [a or b for a, b in _QUOTED.findall(step or "")]
    return values[0].strip() if len(values) == 1 and values[0].strip() else None


def _steps_from(args) -> list[str] | None:
    raw = args.get("steps")
    if not isinstance(raw, list):
        return None
    steps = [str(step).strip()[:300] for step in raw if str(step).strip()][:_MAX_STEPS]
    # One step with a quoted value still matters: it carries the exact text.
    return steps if len(steps) > 1 or (steps and _quoted_value(steps[0])) else None


def _run_in_helper(args: dict, generation: int) -> ActionResult | None:
    """The task in its own program; None when that cannot take it."""
    global _background_task
    from .browser_process import Unavailable

    def background() -> None:
        global _background_task
        _background_task = True

    if not _task_lock.acquire(blocking=False):
        return ActionResult(False, _BUSY, harness=True)
    try:
        return host.run(args, lambda: generation != _cancel_generation, background)
    except Unavailable as error:
        log.warning("browser helper unavailable, running the task here: %s", error)
        return None
    finally:
        _background_task = False
        _task_lock.release()


def task_running() -> bool:
    """A browser task is working in the assistant's browser right now."""
    return _task_lock.locked()


_BUSY = "another browser task is already running; wait for its result instead of opening another"


def run_browser_task(args: dict, config, generation: int | None = None) -> ActionResult:
    if generation is None:
        generation = _cancel_generation
    started = time.monotonic()
    url = str(args.get("url") or "").strip()
    goal = str(args.get("goal") or "").strip()
    if not url.startswith(("https://", "http://")) or not goal:
        return ActionResult(False, "browser_task requires an http(s) URL and a complete goal", harness=True)
    uploads, problem = _upload_paths(args, config)
    if problem:
        return ActionResult(False, f"browser_task not run: {problem}", harness=True)
    progress = _Progress(goal, _steps_from(args))
    progress.upload_wanted = [Path(p).name for p in uploads]

    _ensure_dedicated_browser(restart_stale=not args.get("resume"))
    if host is not None:
        result = _run_in_helper(args, generation)
        if result is not None:
            return result
    from jev_ultrafast import Agent
    from jev_ultrafast import agent as agent_module
    from jev_ultrafast import model as policy
    from ..voice.omarchy import GatewayClient

    client = GatewayClient(config)

    def gateway_evaluate(_url, _key, body):
        # The step/goal checks share this request: same page state, no
        # extra round trip (Jev evaluates every question independently).
        questions = {**body["questions"], **progress.questions()}
        operation = dict(questions["operation"])
        operation["criteria"] = {k: v for k, v in operation["criteria"].items() if k != "DONE"}
        questions["operation"] = operation
        request_body = json.dumps({
            "state": body["state"],
            "questions": questions,
            "model": config.omarchy_jev_model,
        }).encode()
        headers = {
            "ai-evaluation-model-specification-version": "4",
            "ai-model-id": config.omarchy_jev_model,
        }
        response = None
        for attempt in range(len(_JEV_BACKOFF) + 1):
            try:
                request_started = time.monotonic()
                response = client._request(
                    "/ai/evaluation-model", request_body, "application/json", headers, timeout=6
                )
                log.info(
                    "Jev browser decision: model=%s latency_ms=%d",
                    config.omarchy_jev_model, (time.monotonic() - request_started) * 1000,
                )
                break
            except Exception as error:
                if attempt == len(_JEV_BACKOFF) or generation != _cancel_generation:
                    raise
                log.warning("Jev browser evaluation failed; retrying: %s", str(error)[:160])
                time.sleep(_JEV_BACKOFF[attempt])
        assert response is not None
        result = json.loads(response)
        result.setdefault("model", config.omarchy_jev_model)
        result.setdefault("usage", {})
        answers = result.get("answers") or {}
        progress.read(answers)
        progress.note_page(str((body["state"].get("page") or {}).get("url") or ""))
        op = answers.get("operation")
        if isinstance(op, dict) and isinstance(op.get("probabilities"), dict):
            # Upstream validates against its full option set, DONE included.
            if progress.goal_verified():
                op["probabilities"] = {k: 0.0 for k in op["probabilities"]} | {"DONE": 1.0}
                op["choice"] = "DONE"
            else:
                op["probabilities"]["DONE"] = 0.0
        # Gateway puts TypeSafe's confidence in providerMetadata, not in the
        # answer objects jev-ultrafast validates. Use the real value when
        # present; otherwise fall back to the selected probability.
        confidence = ((result.get("providerMetadata") or {}).get("typesafe") or {}).get("confidence") or {}
        for name, answer in (result.get("answers") or {}).items():
            if "confidence" not in answer:
                answer["confidence"] = confidence.get(name, (answer.get("probabilities") or {}).get(answer.get("choice"), 0.0))
        return result

    def gateway_text(_context):
        # The live model already decided the exact words: a quoted value in
        # the current step is typed verbatim, no second model guessing. Real
        # failure (2026-09-22): the text helper typed "pack of eggs" from the
        # whole goal sentence, which found nothing useful on heb.com.
        quoted = _quoted_value(progress.steps[progress.index])
        if quoted:
            return quoted, {"model": "live-model step (verbatim)", "latency_ms": 0, "usage": {}}
        value = client.text_value(_context)
        return value, {"model": config.omarchy_text_model, "latency_ms": 0, "usage": {}}

    from jev_ultrafast import browser as browser_module
    import browser_harness.helpers as harness_helpers
    old_cdp = harness_helpers.cdp
    old_browser_cdp = browser_module.cdp

    def patient_cdp(method, session_id=None, _response_timeout=_CDP_TIMEOUT, **params):
        result = old_cdp(method, session_id=session_id, _response_timeout=max(_response_timeout, _CDP_TIMEOUT), **params)
        if method == "Target.createTarget" and tidy.ledger:
            tidy.ledger.tab(result["targetId"])
        return result

    harness_helpers.cdp = browser_module.cdp = patient_cdp
    old_operation = browser_module.browser_operation
    browser_module.browser_operation = _click_on_element(old_operation)
    old_post, old_field = policy.post_json, policy.field_text
    old_choose, old_agent_field = agent_module.choose, agent_module.field_text
    policy.post_json, policy.field_text = gateway_evaluate, gateway_text
    old_typesafe_key = os.environ.get("TYPESAFE_API_KEY")
    old_typesafe_model = os.environ.get("TYPESAFE_MODEL")
    # Upstream choose() reads these names before invoking post_json; the
    # adapter consumes the value locally and never sends it to api.typesafe.ai.
    os.environ["TYPESAFE_API_KEY"] = client.key
    os.environ["TYPESAFE_MODEL"] = config.omarchy_jev_model
    # Agent imported these symbols directly, so patch its local references too.
    agent_module.choose, agent_module.field_text = policy.choose, gateway_text
    old_command_choose = Agent.command.__globals__.get("choose")
    old_command_field = Agent.command.__globals__.get("field_text")
    Agent.command.__globals__["choose"] = policy.choose
    Agent.command.__globals__["field_text"] = gateway_text
    if not _task_lock.acquire(blocking=False):
        harness_helpers.cdp, browser_module.cdp = old_cdp, old_browser_cdp
        browser_module.browser_operation = old_operation
        policy.post_json, policy.field_text = old_post, old_field
        agent_module.choose, agent_module.field_text = old_choose, old_agent_field
        Agent.command.__globals__["choose"] = old_command_choose
        Agent.command.__globals__["field_text"] = old_command_field
        return ActionResult(False, _BUSY, harness=True)
    success = False
    try:
        if tidy.ledger:
            tidy.ledger.begin_browser()
        # A cached tab whose DevTools session died used to fail every
        # following task instantly; heal first, then retry once when a
        # connection error happens before any action ran.
        if not _owned_browser_alive():
            _reset_connection()
        for attempt in range(2):
            outcome, executed, error = _run_agent(Agent, url, args, progress, generation, started, config,
                                                  _Uploads(uploads))
            if error is None:
                success = outcome.ok
                return outcome
            if attempt == 0 and executed == 0 and _connection_error(error) and not _screen_is_locked():
                log.warning("browser connection lost before any action; reconnecting once: %s", error)
                _reset_connection()
                continue
            return _stopped(executed, error)
    finally:
        if tidy.ledger:
            tidy.ledger.finish_browser(args, success)
        harness_helpers.cdp, browser_module.cdp = old_cdp, old_browser_cdp
        browser_module.browser_operation = old_operation
        policy.post_json, policy.field_text = old_post, old_field
        agent_module.choose, agent_module.field_text = old_choose, old_agent_field
        Agent.command.__globals__["choose"] = old_command_choose
        Agent.command.__globals__["field_text"] = old_command_field
        if old_typesafe_key is None:
            os.environ.pop("TYPESAFE_API_KEY", None)
        else:
            os.environ["TYPESAFE_API_KEY"] = old_typesafe_key
        if old_typesafe_model is None:
            os.environ.pop("TYPESAFE_MODEL", None)
        else:
            os.environ["TYPESAFE_MODEL"] = old_typesafe_model
        global _background_task
        _background_task = False
        _task_lock.release()


SCREEN_LOCKED_BROWSER = ("the browser can't load pages while the screen is locked. Tell the user, and ask them to "
                         "unlock it (from their paired phone: say unlock, or press its Unlock button), then try again.")


def _screen_is_locked() -> bool:
    """The Hyprland session lock state; unknown counts as unlocked."""
    try:
        from .actions.desktop import _screen_locked
        return bool(_screen_locked())
    except Exception:
        log.debug("could not read the screen lock state", exc_info=True)
        return False


def _stopped(executed: int, error: BaseException) -> ActionResult:
    """A task that raised. A lost connection or a busy decision service is
    the harness's own report, nothing read from the site, so it is not
    fenced as web content and does not taint the conversation (2026-10-18:
    "Page.navigate timed out" made the retry of the assistant's own URL look
    content-derived). Any other error may quote the page."""
    text = str(error)
    ours = _connection_error(error)
    if ours and _screen_is_locked():
        # Not a generic timeout: the cause, and what fixes it.
        return ActionResult(False, f"Browser task stopped after {executed} actions: {SCREEN_LOCKED_BROWSER}",
                            harness=True)
    if "HTTP 503" in text or "HTTP 529" in text or "HTTP 429" in text:
        # Not the raw 600-char JSON: something she can say.
        text = "the Jev decision service (Vercel Gateway) kept answering 'temporarily unavailable'"
        ours = True
    return ActionResult(False, f"Browser task stopped after {executed} actions: {text[:300]}. "
                               "The task tab has been left open; completion was not verified.", harness=ours)


def _where(state) -> str:
    page = (state or {}).get("page") or {}
    url = str(page.get("url", "unknown"))
    if len(url) > 160:  # tracking parameters: a search page's are 600 characters
        url = url[:160].rpartition("&")[0] or url[:160]
    return f"{url} ({str(page.get('title') or '').strip()[:80]!r})"


_PAGE_TEXT = (
    "(document.querySelector('main, [role=main], article, #rcnt') || document.body)"
    ".innerText.replace(/\\s*\\n\\s*/g, '\\n').slice(0, 2500)"
)


def _page_text(target: str | None) -> str:
    """Include the finished page's visible answer alongside its address."""
    from . import browser_control as control

    try:
        page = next((p for p in control.tabs() if p["id"] == target), None)
        text = str(control._eval(page, _PAGE_TEXT) or "").strip() if page else ""
    except Exception:
        log.debug("could not read the finished page", exc_info=True)
        return ""
    return f"\nThe page says (answer the user from this):\n{text}" if text else ""


def _run_agent(Agent, url, args, progress, generation, started, config, uploads=None):
    """One attempt. Returns (result, executed_actions, error_or_None)."""
    uploads = uploads or _Uploads([])

    def attach_files() -> None:
        if uploads.attach(agent.browser):
            progress.uploaded_files([Path(p).name for p in uploads.attached], uploads.field)
            progress.advance()
            agent.state["goal"] = progress.render()

    agent = None
    try:
        agent = _agent_with_reused_tab(Agent, url, progress.render(), resume=bool(args.get("resume")))
        agent.browser.act = _guard_browser_action(agent.browser.act, generation)
        moves = _Moves()
        agent.browser.observe = _filter_observe(agent.browser.observe, moves)
        noted = 0
        try:
            known = {t["targetId"] for t in _page_targets()}
        except Exception:
            known = set()
        _full_window(agent.browser)
        # Browser() creates its owned tab in the background.  This assistant
        # has a dedicated profile, so make that tab visible and active.  Keep
        # the harness startup target intact: its daemon is attached to that
        # target and closing it would disconnect the CDP socket.
        from . import operator
        if operator.visible(args.get("show", "auto")):
            try:
                from browser_harness.helpers import cdp
                _focus_dedicated_window()  # first: bring it to this workspace
                cdp("Target.activateTarget", targetId=agent.browser.target)
                log.info("dedicated browser target active: %s", agent.browser.target)
            except Exception:
                log.exception("could not activate dedicated browser target")
        else:
            # Co-pilot: the user is working. CDP drives the page without OS
            # focus, so leave the window where it is and never activate it
            # (misc:focus_on_activate would pull the user over to it).
            global _background_task
            _background_task = True
            if on_background is not None:
                on_background()
            log.info("browser task running in the background while the user works")
        agent.state["page"] = _settle(agent.browser)
        attach_files()
        final = None
        recovery_attempts = 0
        for state in agent.run():
            if generation != _cancel_generation:
                return ActionResult(False, "Browser task cancelled because the assistant stopped.", harness=True), 0, None
            final = state
            history = state.get("history") or []
            elapsed = time.monotonic() - started
            if _absorb_new_tabs(agent.browser, known):
                agent.state["page"] = agent.browser.observe(screenshot=False)
                agent.state["decision"] = None
                if agent.state["status"] == "blocked":
                    agent.state["status"] = "ready"
                continue
            if state.get("status") != "done" and progress.verified_here(str((state.get("page") or {}).get("url") or "")):
                # The goal passed its check on this very URL; a self-updating
                # page then failed upstream's unchanged-page recheck and the
                # agent wandered off (omarchy.us -> #home, 2026-09-22).
                final = {**state, "status": "done"}
                break
            fresh_action = len(history) > noted
            noted = len(history)
            if fresh_action and (banned := moves.note(history[-1])):
                progress.no_effect.append(banned)
                moves.filter(agent.state["page"])  # the choices for the very next decision too
                agent.state["goal"] = progress.render()
                log.info("browser: %r changed nothing twice; offering other moves", banned[:60])
            elif fresh_action and history[-1].get("page_changed") and progress.no_effect:
                progress.no_effect.clear()
                agent.state["goal"] = progress.render()
            progress.see(agent.state.get("page"))
            attach_files()
            if progress.advance():
                log.info("browser step verified; now step %d/%d", progress.index + 1, len(progress.steps))
                agent.state["goal"] = progress.render()
            if len(history) >= _MAX_ACTIONS or elapsed >= _MAX_SECONDS:
                log.warning(
                    "Jev browser budget reached: actions=%d elapsed_ms=%d model=%s",
                    len(history), elapsed * 1000, config.omarchy_jev_model,
                )
                return ActionResult(
                    False,
                    f"Browser task stopped at its speed budget after {len(history)} actions "
                    f"and {elapsed:.1f}s at {_where(state)}.{progress.summary()} Completion was not verified.",
                ), len(history), None
            if state.get("status") == "done" and not progress.goal_verified():
                # Jev's own DONE is not evidence. The independent goal check
                # from the same request must agree, or the agent continues.
                progress.rejections += 1
                if progress.rejections > _MAX_DONE_REJECTIONS:
                    break
                log.warning("browser DONE rejected (goal check p=%s) at %s",
                            (progress.checks or {}).get("goal"), _where(state))
                agent.state["history"].append({
                    "step": len(history) + 1, "action": "DONE rejected: the page does not yet show the goal complete",
                    "kind": "wait", "text": None, "page_changed": None,
                })
                agent.state["status"] = "ready"
                agent.state["decision"] = None
                continue
            if state.get("status") in {"done", "blocked"}:
                if state.get("status") == "blocked":
                    decisions = state.get("decisions") or []
                    last_choice = decisions[-1].get("choice") if decisions else None
                    repeated = history[-3:]
                    # Jev's executor can mark a page blocked after three
                    # unchanged fingerprints, or make a premature BLOCKED
                    # choice while a dynamic search page still has actions.
                    # Permit a few fresh decisions while there are actions;
                    # the cap prevents an infinite loop on a truly stuck page.
                    heuristic_block = (
                        len(repeated) == 3
                        and all(not item.get("page_changed") and item.get("kind") != "wait" for item in repeated)
                    )
                    page_actions = (state.get("page") or {}).get("actions") or []
                    premature_block = last_choice == "BLOCKED" and bool(page_actions)
                    recovery_limit = 4
                    if (heuristic_block or premature_block) and recovery_attempts < recovery_limit:
                        recovery_attempts += 1
                        log.warning(
                            "browser block after %d actions; choice=%s heuristic=%s recovering, url=%s, actions=%s",
                            len(history), last_choice, heuristic_block,
                            (state.get("page") or {}).get("url"),
                            [item.get("action") for item in repeated],
                        )
                        # run() yields a snapshot, not the mutable agent state.
                        # Allow asynchronous results to settle and observe again
                        # before resuming the generator's terminal-state check.
                        agent.state["page"] = _settle(agent.browser, timeout=4.0)
                        agent.state["decision"] = None
                        agent.state["status"] = "ready"
                        continue
                break
        if not final:
            return ActionResult(False, "browser agent produced no result", harness=True), 0, None
        status = final.get("status")
        history = [h for h in (final.get("history") or []) if not str(h.get("action", "")).startswith("DONE rejected")]
        if status == "done" and (progress.goal_verified() or getattr(progress, "verified_url", None)):
            log.info(
                "Jev browser completed: actions=%d elapsed_ms=%d goal_p=%s model=%s implementation=jev-ultrafast",
                len(history), (time.monotonic() - started) * 1000, (progress.checks or {}).get("goal"), config.omarchy_jev_model,
            )
            return ActionResult(True, f"Browser task completed and verified by an independent Jev check "
                                      f"after {len(history)} action(s). "
                                      f"Now at {_where(final)}.{_page_text(getattr(agent.browser, 'target', None))}"), len(history), None
        last_actions = ", ".join(str(item.get("action", "?"))[:60] for item in history[-3:])
        reason = ("Jev chose DONE but the independent completion check disagreed"
                  if status == "done" or progress.rejections else "blocked")
        return ActionResult(False, f"Browser task NOT verified ({reason}) after {len(history)} action(s); "
                                   f"now at {_where(final)}; last actions: {last_actions}.{progress.summary()}"
                                   f"{_untried(final, history)} "
                                   "Inspect the page (describe_screen) before reporting anything as done."), len(history), None
    except Exception as error:
        log.exception("browser task stopped; retaining its tab for inspection")
        count = len(agent.state.get("history", [])) if agent else 0
        return None, count, error
