"""Daemon-local ownership. Never infer assistant ownership from a name or title."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import operator
from .actions.base import _hyprctl_dispatch, _run
from .actions.desktop import _screen_locked
from .desktop_env import desktop_env
from .tile_logs import _window_of

log = logging.getLogger(__name__)
ledger: Ledger | None = None
managed = False
_STORE = Path.home() / ".local/state/omarchy-ai/open-windows.json"
_BLANK = {"about:blank", "chrome://newtab/", "chrome://new-tab-page/"}
_TERMINALS = {"foot", "kitty", "alacritty", "ghostty", "com.mitchellh.ghostty"}


def explicit_show(args: dict) -> bool:
    return args.get("show") in (True, "yes", "true", "show")


def keep_page(args: dict) -> bool:
    """Only retire clear work pages. Navigation, viewing and ambiguous goals stay."""
    goal = str(args.get("goal", "")).lower()
    if explicit_show(args) or re.search(
        r"\b(open|show|display|watch|play|view|keep|leave|visit|go to|navigate)\b", goal
    ):
        return True
    return not re.search(
        r"\b(check|find|look up|research|compare|summari[sz]e|extract|read|report|"
        r"verify|calculate|download|upload|submit|send|add|search|tell me)\b",
        goal,
    )


def _hypr(query):
    result = _run(["hyprctl", query, "-j"], timeout=2)
    if not result.ok:
        raise OSError(query)
    return json.loads(result.message)


def _child_of(pid: int, parent: int) -> bool:
    return _window_of(pid, [{"pid": parent}]) is not None


def _children(pid: int) -> list[int]:
    return [
        int(child)
        for thread in Path(f"/proc/{pid}/task").iterdir()
        for child in (thread / "children").read_text().split()
    ]


def _prompt(pid: int, terminal: bool = False) -> bool:
    """Positive evidence of a single sleeping shell with no jobs. Fail closed."""
    try:
        if terminal:
            if Path(f"/proc/{pid}/comm").read_text().strip().lower() not in _TERMINALS:
                return False
            (pid,) = _children(pid)
        if Path(f"/proc/{pid}/comm").read_text().strip() == "script":
            (pid,) = _children(pid)
        proc = Path(f"/proc/{pid}")
        # A shell running a script or -c command isn't an interactive prompt.
        args = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        return (
            bool(args[0])
            and all(arg in (b"-i", b"-l", b"--login") for arg in args[1:])
            and (proc / "comm").read_text().strip()
            in {"bash", "zsh", "fish", "sh", "dash", "nu"}
            and (proc / "stat").read_text().rsplit(")", 1)[1].split()[0] == "S"
            and not _children(pid)
        )
    except (OSError, ValueError, IndexError):
        return False


@dataclass(eq=False)
class Item:
    reason: str
    keep: bool = False
    opened_at: float = field(default_factory=lambda: time.monotonic())
    last: float = field(init=False)
    window: dict = field(default_factory=dict)
    url: str = ""
    duplicate: bool = False
    pane: int = 0
    attached: str = ""
    viewer: int = 0
    close_on_exit: bool = False

    def __post_init__(self):
        self.last = self.opened_at

    def closed(self, kind, key, why):
        log.info(
            "closed %s %s reason=%s owner=%s idle=%.1fs opened_by=%s",
            kind,
            key,
            why,
            "user" if self.reason == "user" else "assistant",
            time.monotonic() - self.last,
            self.reason,
        )


def _hidden(window):
    monitors = _hypr("monitors")
    workspace = window["workspace"]["id"]
    return (
        bool(monitors)
        and workspace > 0
        and not window.get("pinned")
        and all(workspace != m["activeWorkspace"]["id"] for m in monitors)
    )


def _same(window, other):
    return bool(window) and all(
        window[k] == other.get(k) for k in ("address", "pid", "class")
    )


def _browser(clients):
    from .browser_jev import _dedicated_window

    window = _dedicated_window(clients)
    if window and sum(c["pid"] == window["pid"] for c in clients) == 1:
        return window
    return None


class Ledger:
    def __init__(self, config, store: Path | None = None) -> None:
        self.store = store  # what she opened, kept over a restart of the daemon
        self.saved = ""
        self.single = [str(name) for name in config.tidy_single_windows if name]
        self.single_due = bool(self.single)
        self.opened: list[str] = []  # window addresses, in the order they opened
        self.mine = config.tidy_assistant_idle_seconds
        self.user = config.tidy_user_idle_seconds
        self.windows: dict[str, Item] = {}
        self.sessions: dict[str, Item] = {}
        self.tabs: dict[str, Item] = {}
        self.task_tabs: set[str] = set()
        self.browser: dict = {}
        self.active = ""
        self.auto = ""
        self.expected: tuple[str, float] = ("", 0)
        self.departed = ""
        self.connected = False
        self.lock = threading.RLock()
        self.using = 0

    def items(self) -> list[Item]:
        return [*self.windows.values(), *self.sessions.values(), *self.tabs.values()]

    def save(self) -> None:
        if not self.store:
            return
        rows = {
            kind: {
                key: {
                    "reason": item.reason,
                    "keep": item.keep,
                    "window": {
                        k: item.window.get(k) for k in ("address", "pid", "class")
                    },
                    "url": item.url,
                }
                for key, item in items.items()
                if item.reason != "user" and item.window and not item.pane
            }
            for kind, items in (("windows", self.windows), ("tabs", self.tabs))
        }
        text = json.dumps(rows)
        if text == self.saved:
            return
        try:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            partial = self.store.with_suffix(".tmp")
            partial.write_text(text)
            os.replace(partial, self.store)
            self.saved = text
        except OSError:
            log.debug("could not save what is open", exc_info=True)

    def load(self) -> None:
        """The windows and tabs she opened before the daemon restarted. A sweep
        drops those that are gone or whose address is another window now."""
        try:
            rows = json.loads(self.store.read_text()) if self.store else {}
            for kind, items in (("windows", self.windows), ("tabs", self.tabs)):
                for key, row in rows.get(kind, {}).items():
                    items[key] = Item(
                        row["reason"],
                        keep=row["keep"],
                        window=row["window"],
                        url=row["url"],
                    )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            log.debug("nothing saved from before", exc_info=True)

    def page(self, item: Item) -> bool:
        """A web page she opened: a tab of her browser, or a web app's window."""
        app = item.window.get("class", "").lower()
        return item.reason != "user" and (
            item in self.tabs.values() or (app.startswith("chrome-") and "__" in app)
        )

    def lapsed(self, item: Item) -> bool:
        """The user looked at it once, but not for as long as a window of their
        own may stay idle. Looking used to keep it for good, so nothing she
        opened was ever closed."""
        return (
            item.keep
            and item.reason not in ("user", "open_editor")
            and time.monotonic() - item.last >= self.user
        )

    def one_window_each(self) -> None:
        """tidy_single_windows: only the newest window of each stays."""
        self.single_due = False
        clients = _hypr("clients")
        for name in self.single:
            same = [c for c in clients if name in c["class"]]
            same.sort(
                key=lambda c: (
                    self.opened.index(c["address"])
                    if c["address"] in self.opened
                    else -1,
                    -c.get("focusHistoryID", 0),
                )
            )
            for window in same[:-1]:
                addr = window["address"]
                if not re.fullmatch("0x[0-9a-f]+", addr):
                    continue
                item = self.windows.get(addr) or Item("user", window=window)
                if self.dispatch_close(addr):
                    item.closed("window", addr, "only one window")

    @staticmethod
    def dispatch_close(addr: str) -> bool:
        return _hyprctl_dispatch(
            f'hl.dsp.window.close({{ window = "address:{addr}" }})',
            ["closewindow", f"address:{addr}"],
        ).ok

    def expect_focus(self, address: str) -> None:
        self.expected = address, time.monotonic() + 2

    def focus(self, address: str) -> None:
        """socket2 reports even brief visits. An automatic reveal is not user input."""
        now = time.monotonic()
        if self.auto and self.auto != address:
            self.departed, self.auto = self.auto, ""
        if self.expected[0] == address and now <= self.expected[1]:
            self.auto = address
            self.expected = ("", 0)
        for item in self.items():
            addr = item.window.get("address")
            if addr and addr in (self.active, address):
                if item.reason == "user" or item.keep or self.windows.get(addr) is item:
                    item.last = now
                if item.reason != "user" and addr == address and self.auto != addr:
                    item.keep = True
        self.active = address

    def safe(self, item: Item) -> bool:
        lapsed = self.lapsed(item)
        if (item.keep and not lapsed) or not self.connected:
            return False
        if (locked := _screen_locked()) is not False:
            # Nobody is at the desktop: her idle pages can go. Terminals and
            # editors wait, they may hold work.
            return locked is True and self.page(item)
        active = _hypr("activewindow")
        if "address" not in active:
            return False
        if (
            self.departed
            and self.departed == item.window.get("address")
            and operator.user_active() is not False
        ):
            item.keep = True
        if active["address"] == item.window.get("address"):
            if item.reason == "user":
                item.last = time.monotonic()
                return False
            if self.auto != active["address"] or operator.user_active() is not False:
                item.keep = True
            if lapsed:
                item.last = time.monotonic()
                return False
        return self.connected and (lapsed or not item.keep)

    def match(self, before: set, pid: int, item: Item, marker: bytes = b"") -> None:
        try:
            for _ in range(30):
                if not self.connected:
                    return
                new = [w for w in _hypr("clients") if w["address"] not in before]
                matched = False
                for window in new:
                    addr, app = window["address"], window["class"].lower()
                    owned = bool(pid and _child_of(window["pid"], pid))
                    if marker:
                        try:
                            env = Path(f"/proc/{window['pid']}/environ").read_bytes()
                            owned = marker in env.split(b"\0")
                        except OSError:
                            pass
                    # A launcher can delegate to an existing process. Only accept
                    # an unambiguous expected app during an unattended launch.
                    webapp = app.startswith("chrome-") and "__" in app
                    if not owned:
                        expected = (
                            (webapp and (item.reason.endswith(":show") or item.url))
                            or (
                                item.reason == "open_files"
                                and app in {"nautilus", "org.gnome.nautilus"}
                            )
                            or (
                                item.reason == "open_editor"
                                and app in {"code", "dev.zed.zed", "zed"}
                            )
                            or (
                                item.url
                                and app in {"chromium", "google-chrome", "firefox"}
                            )
                        )
                        if (
                            len(new) != 1
                            or not expected
                            or time.monotonic() - item.opened_at > 4
                        ):
                            continue
                    if operator.user_active() is not False:
                        return
                    with self.lock:
                        if not self.connected:
                            return
                        if addr in self.windows:
                            continue
                        if matched:
                            item = Item(item.reason, keep=item.keep, url=item.url)
                        matched = True
                        item.window = window
                        item.last = time.monotonic()
                        self.windows[addr] = item
                        if self.active == addr:
                            self.auto = addr
                        for old in list(self.windows.values()):
                            if (
                                old is item
                                or old.keep
                                or old.reason == "user"
                                or old.pane
                            ):
                                continue
                            if old.window["class"] == window["class"] and (
                                (item.url and item.url == old.url)
                                or (webapp and not item.url and not old.url)
                            ):
                                old.duplicate = True
                if matched:
                    return
                time.sleep(0.1)
        except Exception:
            log.debug("could not match launched window", exc_info=True)

    def close_window(self, addr: str, item: Item, why: str) -> None:
        if (
            self.windows.get(addr) is not item
            or (item.keep and not self.lapsed(item))
            or not self.connected
        ):
            return
        if self.dispatch_close(addr):
            item.closed("window", addr, why)
            item.keep = True
            item.last = time.monotonic()  # it may ask first (unsaved work)

    def sweep_windows(self, clients: list[dict]) -> None:
        from ..core import agenda

        now = time.monotonic()
        current = {c["address"]: c for c in clients}
        for addr, recorded in list(self.windows.items()):
            if addr not in current or not _same(recorded.window, current[addr]):
                self.windows.pop(addr, None)
        for addr, window in current.items():
            if not re.fullmatch("0x[0-9a-f]+", addr):
                continue
            if window["class"].lower() not in _TERMINALS:
                item = self.windows.get(addr)
                if not item or item.pane or item.reason == "user":
                    continue
                if item.keep and addr != self.active and not self.lapsed(item):
                    continue
                if addr == self.active:
                    item.last = now
                    continue
                if not item.duplicate and now - item.last < self.mine:
                    continue
                if any(job.get("window") == addr for job in agenda.list_jobs()):
                    continue
                if not any(_same(window, w) for w in _hypr("clients")):
                    continue
                if (
                    self.safe(item)
                    and addr != self.active
                    and self.auto != addr
                    and (
                        (self.page(item) and _screen_locked() is True)
                        or operator.user_active() is False
                    )
                    and (item.duplicate or now - item.last >= self.mine)
                ):
                    self.close_window(
                        addr, item, "duplicate" if item.duplicate else "idle"
                    )
                continue
            item = self.windows.setdefault(addr, Item("user", window=window))
            # A viewer exits with tmux. Never dispatch a second window close.
            if item.pane or (
                item.keep and addr != self.active and not self.lapsed(item)
            ):
                continue
            pid = window["pid"]
            if addr == self.active or not _prompt(pid, terminal=True):
                item.last = now
                continue
            user = item.reason == "user"
            if now - item.last < (self.user if user else self.mine):
                continue
            fresh = _hypr("clients")
            same_pid = [c for c in fresh if c["pid"] == pid]
            if len(same_pid) != 1 or not _same(window, same_pid[0]):
                continue
            if user and not _hidden(same_pid[0]):
                continue
            if any(job.get("window") == addr for job in agenda.list_jobs()):
                continue
            if (
                self.safe(item)
                and _prompt(pid, terminal=True)
                and now - item.last >= (self.user if user else self.mine)
            ):
                self.close_window(addr, item, "idle prompt")

    def begin_browser(self) -> None:
        try:
            self.browser = _browser(_hypr("clients")) or {}
        except Exception:
            self.browser = {}

    def tab(self, target, keep=False, reason="browser_task") -> Item:
        item = self.tabs.get(target)
        if not item or item.reason == "user":
            item = self.tabs[target] = Item(reason)
        item.keep |= keep
        if reason in ("browser_task", "popup"):
            self.task_tabs.add(target)
            if self.browser:
                item.window = self.browser
        return item

    def close_tab(self, target: str, item: Item, why: str) -> None:
        from . import browser_control as control, browser_jev

        window = _browser(_hypr("clients"))
        if not window or not _same(item.window, window):
            return
        user = item.reason == "user"
        if user and not _hidden(window):
            return
        pages = control.tabs()
        if len(pages) == 1:
            if (
                user
                or pages[0]["id"] != target
                or pages[0]["url"] == "about:blank"
                or not self.safe(item)
            ):
                return
            control._http("/json/new?about:blank", method="PUT")
        # about:blank can be a populated document created by a script.
        if user and item.url == "about:blank":
            page = next((p for p in pages if p["id"] == target), None)
            if (
                not page
                or page["url"] != item.url
                or control._eval(
                    page,
                    'location.href === "about:blank" && document.body?.innerHTML === ""',
                )
                is not True
            ):
                return
        if not self.safe(item):
            return
        pages = control.tabs()
        page = next((p for p in pages if p["id"] == target), None)
        if (
            (item.keep and not self.lapsed(item))
            or not self.connected
            or len(pages) < 2
            or not page
            or page["url"] != item.url
        ):
            return
        if user and (
            page["url"] not in _BLANK or time.monotonic() - item.last < self.user
        ):
            return
        control._http(f"/json/close/{target}")
        item.closed("tab", target, why)
        self.tabs.pop(target, None)
        browser_jev.forget_tab(target)

    def sweep_tabs(self, clients: list[dict], finished: bool | None = None) -> None:
        from .browser_control import tabs

        window = _browser(clients)
        if not window:
            return
        pages = {p["id"]: p for p in tabs()}
        for target in list(self.tabs):
            if target not in pages:
                self.tabs.pop(target, None)
        for target, page in pages.items():
            url = page["url"]
            item = self.tabs.get(target)
            if item is None:
                if url not in _BLANK:
                    continue
                item = self.tabs[target] = Item("user", window=window, url=url)
            if finished is not None:
                if target not in self.task_tabs:
                    continue
                if item.window and not _same(item.window, window):
                    item.keep = True
                item.last = time.monotonic()
                item.url = url
                item.window = window
                if finished and not item.keep:
                    self.close_tab(target, item, "task complete")
                continue
            if item.keep and window["address"] == self.active:
                item.last = time.monotonic()
            if item.keep and not self.lapsed(item):
                continue
            user = item.reason == "user"
            if item.url != url or not _same(item.window, window):
                if not user:
                    item.keep = True
                item.last = time.monotonic()
                item.window, item.url = window, url
            if user and (url not in _BLANK or window["address"] == self.active):
                item.last = time.monotonic()
                continue
            if time.monotonic() - item.last >= (self.user if user else self.mine):
                self.close_tab(target, item, "idle")

    def finish_browser(self, args: dict, success: bool) -> None:
        try:
            for target in self.task_tabs:
                item = self.tabs[target]
                if item.reason != "popup":
                    item.keep |= keep_page(args)
            if self.task_tabs:
                with self.lock:
                    self.sweep_tabs(_hypr("clients"), success and self.using <= 1)
        except Exception:
            log.debug("browser cleanup deferred", exc_info=True)
        finally:
            self.task_tabs.clear()
            self.browser = {}

    def session(
        self, name: str, viewer: dict | None = None, token: str | None = None
    ) -> bool:
        """Only the viewer we spawned may be attached. Remember short visits too."""
        from .workbench import _tmux

        item = self.sessions[name]
        panes = _tmux(
            "list-panes",
            "-s",
            "-t",
            "=" + name,
            "-F",
            "#{pane_pid} #{session_attached} @#{session_last_attached}",
        )
        if panes.returncode:
            self.sessions.pop(name, None)
            return False
        fields = panes.stdout.split()
        if len(fields) != 3 or fields[0] != str(item.pane):
            item.keep = True
            return False
        _, count, attached = fields
        if viewer is not None or count != "0":
            clients = _tmux(
                "list-clients",
                "-t",
                "=" + name,
                "-F",
                "#{client_pid} #{client_created} #{client_activity}",
            )
            values = clients.stdout.split()
            if clients.returncode or count != "1" or len(values) != 3:
                item.keep = True
                return False
            pid, created, activity = values
            if viewer is not None and token:
                environ = Path(f"/proc/{int(pid)}/environ").read_bytes().split(b"\0")
                if token.encode() in environ and _child_of(int(pid), viewer["pid"]):
                    item.viewer = int(pid)
                    item.attached = attached
                    item.window = viewer
                    self.windows[viewer["address"]] = item
                    if viewer["address"] == self.active:
                        self.auto = self.active
            if item.viewer != int(pid) or created != activity:
                item.keep = True
        if count == "0":
            item.viewer = 0
        if attached != item.attached:
            item.keep = True
        return not item.keep and _prompt(item.pane)

    def sweep_sessions(self, full: bool) -> None:
        from . import workbench
        from ..core import agenda

        for name, item in list(self.sessions.items()):
            if item.keep or not (full or item.close_on_exit):
                continue
            now = time.monotonic()
            if not self.session(name):
                item.last = now
                continue
            if now - item.last < (3 if item.close_on_exit else self.mine):
                continue
            if any(
                job.get("terminal") and workbench._session(job["terminal"]) == name
                for job in agenda.list_jobs()
            ):
                item.last = now
                continue
            code, output = workbench._capture(name, 120)
            if code or not self.safe(item) or not self.session(name):
                continue
            if workbench._tmux("kill-session", "-t", "=" + name).returncode:
                continue
            self.sessions.pop(name, None)
            actual = name.removeprefix(workbench.PREFIX)
            workbench.pending_handover.discard(actual)
            workbench.completed[actual] = output[-6000:]
            if len(workbench.completed) > 32:
                workbench.completed.pop(next(iter(workbench.completed)))
            why = "command finished" if item.close_on_exit else "idle"
            item.closed("tmux", name, why)
            if item.window and item.viewer:
                item.closed("viewer", item.window["address"], why)

    def sweep(self, full: bool) -> None:
        from . import browser_jev
        from .runner import default_runner

        if self.single_due and self.connected:
            self.one_window_each()
        departed, self.departed = self.departed, ""
        if departed and operator.user_active() is not False:
            for item in self.items():
                if item.window.get("address") == departed and item.reason != "user":
                    item.keep = True
        if (
            self.auto
            and self.active == self.auto
            and operator.user_active() is not False
        ):
            self.auto = ""
            self.focus(self.active)
        duplicates = any(
            i.duplicate and not i.keep for i in list(self.windows.values())
        )
        if (
            not full
            and not duplicates
            and not any(
                i.close_on_exit and not i.keep for i in list(self.sessions.values())
            )
        ):
            return
        with self.lock:
            if not self.connected or self.using or default_runner().running():
                return
            self.save()
            self.sweep_sessions(full)
            if full or duplicates:
                clients = _hypr("clients")
                self.sweep_windows(clients)
                if full and browser_jev._task_lock.acquire(blocking=False):
                    try:
                        self.sweep_tabs(clients)
                    finally:
                        browser_jev._task_lock.release()

    async def listen(self) -> None:
        while True:
            writer = None
            try:
                env = await asyncio.to_thread(desktop_env)
                path = (
                    Path(env["XDG_RUNTIME_DIR"])
                    / "hypr"
                    / env["HYPRLAND_INSTANCE_SIGNATURE"]
                )
                reader, writer = await asyncio.open_unix_connection(
                    path / ".socket2.sock"
                )
                self.focus(
                    (await asyncio.to_thread(_hypr, "activewindow")).get("address", "")
                )
                self.connected = True
                while line := await reader.readline():
                    event, _, value = (
                        line.decode(errors="replace").strip().partition(">>")
                    )
                    if event == "activewindowv2":
                        self.focus("0x" + value.removeprefix("0x") if value else "")
                    elif event == "openwindow":
                        self.opened.append("0x" + value.partition(",")[0])
                        self.single_due = bool(self.single)
                    elif event == "closewindow":
                        self.windows.pop("0x" + value, None)
                        if "0x" + value in self.opened:
                            self.opened.remove("0x" + value)
            except Exception:
                log.debug("waiting for Hyprland focus events", exc_info=True)
            finally:
                self.connected = False
                if writer:
                    writer.close()
                for item in self.items():
                    if item.reason != "user":
                        item.keep = True
                    item.last = time.monotonic()
            await asyncio.sleep(5)


@contextmanager
def track_tool(name: str, program: str, payload: str | None, env: dict):
    current = ledger
    if current and current.connected and program == "run":
        try:
            args = json.loads(payload or "{}")
            item = Item(
                f"tool:{name}:{args.get('operation', '')}",
                url=str(args.get("url") or ""),
            )
            before = {w["address"] for w in _hypr("clients")}
            token = env["OMARCHY_AI_LAUNCH"] = secrets.token_hex()
            marker = f"OMARCHY_AI_LAUNCH={token}".encode()
        except Exception:
            log.debug("could not snapshot tool launch", exc_info=True)
        else:
            try:
                yield
            finally:
                threading.Thread(
                    target=current.match, args=(before, 0, item, marker), daemon=True
                ).start()
            return
    yield


@contextmanager
def using_desktop():
    current = ledger
    if current:
        with current.lock:
            current.using += 1
    try:
        yield
    finally:
        if current:
            with current.lock:
                current.using -= 1


async def run(config):
    global ledger, managed
    managed = True
    listener = None
    try:
        if not config.tidy_enabled:
            # Suppress legacy immediate blank-tab cleanup even when switched off.
            await asyncio.Event().wait()
            return
        ledger = current = Ledger(config, _STORE)
        current.load()
        listener = asyncio.create_task(current.listen())
        next_full = 0.0
        while True:
            await asyncio.sleep(2)
            full = time.monotonic() >= next_full
            if full:
                next_full = time.monotonic() + 60
            try:
                await asyncio.to_thread(current.sweep, full)
            except Exception:
                log.debug("cleanup deferred", exc_info=True)
    finally:
        ledger = None
        managed = False
        if listener:
            current.connected = False
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
