import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import no_live_desktop  # noqa: F401
from omarchy_ai.config import Config
from omarchy_ai.core import agenda
from omarchy_ai.execution import browser_control, browser_jev, tidy, workbench
from omarchy_ai.execution.actions import terminal


def window(address, pid, app="foot"):
    return {
        "address": address,
        "pid": pid,
        "class": app,
        "title": "test",
        "workspace": {"id": 3},
    }


class TidyTests(unittest.TestCase):
    def fake(self, module, name, *args, **kwargs):
        return self.enterContext(patch.object(module, name, *args, **kwargs))

    def setUp(self):
        self.clock = self.fake(tidy, "time")
        self.clock.monotonic.return_value = 100
        self.book = tidy.Ledger(Config())
        self.book.connected = True
        self.fake(tidy, "ledger", self.book)
        self.locked = self.fake(tidy, "_screen_locked", return_value=False)
        self.operator = self.fake(tidy.operator, "user_active", return_value=False)
        self.shell = self.fake(tidy, "_prompt", return_value=True)
        self.close = self.fake(tidy, "_hyprctl_dispatch")
        self.term, self.browser = window("0xa", 11), window("0xb", 12, "chromium")
        self.clients = [self.term, self.browser, window("0xc", 13, "editor")]
        self.desktop = {
            "clients": self.clients,
            "activewindow": {"address": "0xc"},
            "monitors": [{"activeWorkspace": {"id": 2}}],
        }
        self.hypr = self.fake(tidy, "_hypr", side_effect=self.desktop.__getitem__)
        self.fake(browser_jev, "_dedicated_window", return_value=self.browser)
        self.fake(browser_jev, "_owned_browser", None)
        self.pages = [{"id": "page", "url": "https://example.org/model"}]
        self.tabs = self.fake(
            browser_control, "tabs", side_effect=lambda: self.pages.copy()
        )
        self.http = self.fake(browser_control, "_http", side_effect=self.cdp)
        self.jobs = self.fake(agenda, "list_jobs", return_value=[])
        self.fake(workbench, "completed", {})
        self.fake(workbench, "pending_handover", set())
        self.fake(workbench, "aliases", {})
        self.panes = "25 0 @0"
        self.tmux = self.fake(workbench, "_tmux", side_effect=self.tmux_call)

    def cdp(self, path, method="GET"):
        if path == "/json/new?about:blank":
            self.pages.append({"id": "blank", "url": "about:blank"})
        else:
            self.assertGreater(len(self.pages), 1)
            self.pages[:] = [p for p in self.pages if path != "/json/close/" + p["id"]]

    def tmux_call(self, op, *args, **kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout={
                "new-session": "25 @0",
                "list-panes": self.panes,
                "capture-pane": "finished",
                "list-clients": "99 25 25",
            }.get(op, ""),
        )

    def advance(self, seconds):
        self.clock.monotonic.return_value += seconds

    def test_sandbox_launch_marker_identifies_multiple_owned_windows(self):
        from contextlib import nullcontext
        from omarchy_ai.execution import user_tools
        from omarchy_ai.runtime import sandbox

        env = {}
        thread = self.fake(tidy.threading, "Thread")
        self.fake(sandbox, "for_tool", return_value=None)
        self.fake(sandbox, "wrapped", return_value=nullcontext(["fake"]))

        def launch(*args, **kwargs):
            env.update(kwargs["env"])
            self.clients.extend(
                [window("0xd", 41, "editor"), window("0xe", 42, "files")]
            )

        self.fake(user_tools.subprocess, "run", side_effect=launch)
        self.fake(user_tools, "_spec", return_value={})
        user_tools._sandboxed(tidy.Path("fake"), "run", input_text="{}", timeout=1)
        marker = ("OMARCHY_AI_LAUNCH=" + env["OMARCHY_AI_LAUNCH"]).encode()
        kwargs = thread.call_args.kwargs
        with patch.object(tidy.Path, "read_bytes", return_value=marker):
            kwargs["target"](*kwargs["args"])
        self.assertEqual(set(self.book.windows), {"0xd", "0xe"})
        self.assertIsNot(self.book.windows["0xd"], self.book.windows["0xe"])

    def show_app(self, addr):
        app = window(addr, 12, "chrome-forge.example__-Default")
        thread = self.fake(tidy.threading, "Thread")
        with tidy.track_tool("forge", "run", '{"operation":"show"}', {}):
            self.clients.append(app)
        thread.return_value.start.assert_called_once()
        kwargs = thread.call_args.kwargs
        with patch.object(tidy.Path, "read_bytes", side_effect=PermissionError):
            kwargs["target"](*kwargs["args"])
        return app

    def test_shared_browser_launch_closes_only_older_owned_duplicate(self):
        self.clients.append(window("0xd", 12, "chrome-forge.example__-Default"))
        self.show_app("0xe")
        self.show_app("0xf")
        with self.assertLogs(tidy.log, "INFO") as logs:
            self.book.sweep(False)
        self.assertIn("reason=duplicate owner=assistant", logs.output[0])
        self.close.assert_called_once()
        self.assertEqual(self.close.call_args.args[1], ["closewindow", "address:0xe"])
        self.advance(599)
        self.book.sweep_windows(self.clients)
        self.assertEqual(self.close.call_count, 1)
        self.advance(1)
        self.book.sweep_windows(self.clients)
        self.assertEqual(self.close.call_args.args[1], ["closewindow", "address:0xf"])
        self.assertEqual(self.close.call_count, 2)

    def test_user_focus_protects_even_a_duplicate(self):
        self.show_app("0xd")
        self.book.focus("0xd")
        self.book.focus("0xc")
        self.show_app("0xe")
        self.advance(600)
        self.desktop["activewindow"] = self.clients[-1]
        self.book.sweep_windows(self.clients)
        self.assertTrue(self.book.windows["0xd"].keep)
        self.close.assert_not_called()

    def test_auto_reveal_idle_starts_on_departure(self):
        self.book.focus("0xd")
        self.show_app("0xd")
        self.advance(900)
        self.book.sweep_windows(self.clients)
        self.book.focus("0xc")
        self.advance(599)
        self.book.sweep_windows(self.clients)
        self.close.assert_not_called()
        self.advance(1)
        self.book.sweep_windows(self.clients)
        self.close.assert_called_once()

    def test_activity_during_reveal_protects_departed_window(self):
        self.book.focus("0xd")
        self.show_app("0xd")
        self.book.focus("0xc")
        self.operator.return_value = True
        self.book.sweep(False)
        self.assertTrue(self.book.windows["0xd"].keep)

    def test_unrelated_or_ambiguous_launch_is_not_claimed(self):
        before = {"0xa", "0xb"}
        self.book.match(before, 0, tidy.Item("tool:forge:show"))
        self.clients.append(window("0xd", 12, "chrome-example__-Default"))
        self.book.match(before, 0, tidy.Item("tool:forge:show"))
        self.operator.return_value = None
        self.book.match(before | {"0xc"}, 0, tidy.Item("tool:forge:show"))
        self.assertFalse(self.book.windows)

    def test_owned_editor_rechecks_lock_agenda_and_identity(self):
        with patch.object(tidy, "_child_of", return_value=True):
            self.book.match({"0xa", "0xb"}, 13, tidy.Item("open_editor"))
        self.advance(600)
        self.locked.return_value = True
        self.book.sweep_windows(self.clients)
        self.locked.return_value = False
        self.jobs.return_value = [{"window": "0xc"}]
        self.desktop["activewindow"] = self.browser
        self.book.sweep_windows(self.clients)
        self.jobs.return_value = []
        self.desktop["clients"] = [window("0xc", 99, "editor")]
        self.book.sweep_windows(self.clients)
        self.close.assert_not_called()
        self.desktop["clients"] = self.clients
        self.book.sweep_windows(self.clients)
        self.close.assert_called_once()

    def test_launch_only_claims_new_descendant_and_direct_open_is_kept(self):
        item = tidy.Item("open_terminal", keep=True)
        with patch.object(tidy, "_child_of", side_effect=lambda pid, parent: pid == 11):
            self.hypr.side_effect = [[self.browser], self.clients]
            self.book.match({"0xc"}, 10, item)
        self.assertEqual(self.book.windows, {"0xa": item})
        self.assertEqual(item.window, self.term)
        self.advance(7199)
        self.book.sweep_windows(self.clients)
        self.close.assert_not_called()

    def test_only_hidden_empty_unfocused_user_terminal_after_two_hours(self):
        self.book.sweep_windows(self.clients)
        self.advance(7100)
        self.book.focus("0xa")
        self.book.focus("0xc")
        self.advance(7199)
        self.book.sweep_windows(self.clients)
        self.close.assert_not_called()
        self.advance(1)
        self.desktop["monitors"].append({"activeWorkspace": {"id": 3}})
        self.book.sweep_windows(self.clients)
        self.close.assert_not_called()
        self.desktop["monitors"].pop()
        self.desktop["activewindow"] = self.term
        self.book.sweep_windows(self.clients)
        self.close.assert_not_called()
        self.desktop["activewindow"] = self.clients[-1]
        self.advance(7200)
        with self.assertLogs(tidy.log, "INFO") as logs:
            self.book.sweep_windows(self.clients)
        self.assertIn("owner=user idle=7200", logs.output[0])
        self.assertEqual(self.close.call_args.args[1], ["closewindow", "address:0xa"])

    def test_busy_locked_unknown_replaced_and_shared_process_are_preserved(self):
        self.book.sweep_windows(self.clients)
        self.advance(7200)
        self.shell.return_value = False
        self.book.sweep_windows(self.clients)
        self.shell.return_value = True
        self.book.sweep_windows(self.clients)
        self.advance(7200)
        for locked in (True, None):
            self.locked.return_value = locked
            self.book.sweep_windows(self.clients)
        self.locked.return_value = False
        self.desktop["clients"] = [window("0xa", 55)]
        self.book.sweep_windows(self.clients)
        self.desktop["clients"] = [self.term, window("0xf", 11)]
        self.book.sweep_windows(self.clients)
        self.close.assert_not_called()

    def test_task_page_closed_only_after_blank_replacement(self):
        self.book.tab("page")
        browser_jev._owned_browser = Mock(target="page")
        with self.assertLogs(tidy.log, "INFO") as logs:
            self.book.finish_browser({"goal": "Check prices"}, True)
        self.assertEqual(self.pages, [{"id": "blank", "url": "about:blank"}])
        self.assertIsNone(browser_jev._owned_browser)
        self.assertIn("owner=assistant", logs.output[0])

    def test_deliverables_and_ambiguous_goals_stay(self):
        for args in [
            {"goal": "Open YouTube"},
            {"goal": "find and show the page"},
            {"goal": "check this", "show": "yes"},
            {"goal": "unknown"},
        ]:
            self.assertTrue(tidy.keep_page(args))
        self.book.tab("page")
        self.book.finish_browser({"goal": "open YouTube"}, True)
        self.advance(7199)
        self.book.sweep_tabs(self.clients)
        self.http.assert_not_called()

    def test_failed_task_can_resume_then_idle_but_never_while_running(self):
        self.book.tab("page")
        self.book.finish_browser({"goal": "Check prices"}, False)
        self.advance(599)
        self.book.sweep(True)
        self.advance(1)
        with browser_jev._task_lock:
            self.book.sweep(True)
        with tidy.using_desktop():
            self.book.sweep(True)
        self.http.assert_not_called()
        self.book.sweep(True)
        self.http.assert_called_with("/json/close/page")

    def test_browser_focus_then_departure_keeps_it_for_the_users_idle_time(self):
        self.book.tab("page").window = self.browser
        self.book.focus("0xb")
        self.book.focus("0xc")
        self.book.finish_browser({"goal": "find a price"}, True)
        self.advance(7199)
        self.book.sweep_tabs(self.clients)
        self.http.assert_not_called()
        self.advance(1)
        self.book.sweep_tabs(self.clients)
        self.http.assert_called_with("/json/close/page")

    def test_a_visited_web_app_closes_later_even_while_locked(self):
        self.show_app("0xe")
        self.book.focus("0xe")
        self.book.focus("0xc")
        self.locked.return_value = True
        self.advance(7199)
        self.book.sweep_windows(self.clients)
        self.close.assert_not_called()
        self.advance(1)
        self.book.sweep_windows(self.clients)
        self.assertEqual(self.close.call_args.args[1], ["closewindow", "address:0xe"])
        self.book.sweep_windows(self.clients)  # still open: it asked something
        self.close.assert_called_once()

    def test_what_she_opened_is_known_after_a_restart(self):
        import tempfile

        with tempfile.TemporaryDirectory() as folder:
            store = tidy.Path(folder) / "open.json"
            self.book.store = store
            self.show_app("0xe")
            self.book.save()
            again = tidy.Ledger(Config(), store)
            again.load()
        again.connected = True
        self.advance(600)
        self.clients[0] = window("0xa", 77)
        again.sweep_windows(self.clients)
        self.assertEqual(self.close.call_args.args[1], ["closewindow", "address:0xe"])

    def test_only_the_newest_window_of_a_single_window_app_stays(self):
        book = tidy.Ledger(Config(tidy_single_windows=["forge.example"]))
        book.connected = True
        app = "chrome-forge.example__-Default"
        for number, addr in enumerate(("0xd1", "0xd2", "0xd3")):
            self.clients.append(window(addr, 12, app) | {"focusHistoryID": number})
        book.opened = ["0xd2"]  # the others were open before the daemon started
        with patch("omarchy_ai.execution.runner.default_runner"):
            book.sweep(False)
        closed = [c.args[1][1] for c in self.close.call_args_list]
        self.assertEqual(sorted(closed), ["address:0xd1", "address:0xd3"])
        self.assertFalse(book.single_due)

    def test_typing_during_auto_reveal_protects_the_tab(self):
        self.book.tab("page").window = self.browser
        self.book.auto = "0xb"
        self.book.focus("0xb")
        self.operator.return_value = True
        self.book.sweep(False)
        self.book.focus("0xc")
        self.book.finish_browser({"goal": "find a price"}, True)
        self.http.assert_not_called()

    def test_user_blank_only_when_hidden_and_still_blank(self):
        self.pages.append({"id": "blank", "url": "chrome://newtab/"})
        self.book.sweep_tabs(self.clients)
        self.advance(7200)
        self.browser["workspace"]["id"] = 2
        self.book.sweep_tabs(self.clients)
        self.http.assert_not_called()
        self.browser["workspace"]["id"] = 3
        self.tabs.side_effect = [
            self.pages,
            self.pages,
            [self.pages[0], {"id": "blank", "url": "https://example.org"}],
        ]
        self.book.sweep_tabs(self.clients)
        self.http.assert_not_called()
        self.tabs.side_effect = None
        self.tabs.return_value = self.pages
        self.book.sweep_tabs(self.clients)
        self.http.assert_called_once_with("/json/close/blank")

    def test_popup_requires_positive_opener(self):
        browser = Mock(target="page")
        browser.evaluate.return_value = "complete"
        targets = [
            {"targetId": "mine", "url": "https://example.org"},
            {"targetId": "child", "openerId": "page", "url": "https://example.org/new"},
        ]
        with patch.object(browser_jev, "_page_targets", return_value=targets):
            self.assertTrue(browser_jev._absorb_new_tabs(browser, {"page"}))
        self.assertEqual(self.book.task_tabs, {"child"})

    def start(self, show="no"):
        with (
            patch.object(workbench.shutil, "which", return_value="tmux"),
            patch.object(workbench, "exists", return_value=False),
            patch.object(workbench, "idle_terminal", return_value=None),
            patch.object(workbench, "show", return_value=Mock(ok=True)),
            patch.object(workbench, "send", return_value=Mock(ok=True)),
            patch.object(workbench, "where", return_value="local"),
        ):
            self.assertTrue(
                terminal.terminal_task(
                    {"name": "test", "command": "date", "show": show}
                ).ok
            )
        self.advance(5)
        return self.book.sessions["oai-test"]

    def test_terminal_waits_for_exit_and_watch_and_retains_output(self):
        self.start()
        self.shell.return_value = False
        self.book.sweep(False)
        self.shell.return_value = True
        self.jobs.return_value = [{"terminal": "test"}]
        self.advance(6)
        self.book.sweep(False)
        self.assertNotIn("kill-session", [c.args[0] for c in self.tmux.call_args_list])
        self.jobs.return_value = []
        self.advance(6)
        self.book.sweep(False)
        self.tmux.assert_called_with("kill-session", "-t", "=oai-test")
        with patch.object(workbench, "exists", return_value=False):
            self.assertEqual(workbench.read("test").message, "finished")

    def test_attached_or_previously_attached_client_never_killed(self):
        for panes in ("25 1 @25", "25 0 @25", "25 0 0\n27 0 0"):
            item = self.start()
            self.panes = panes
            self.book.sweep(False)
            self.assertTrue(item.keep)
        self.assertNotIn("kill-session", [c.args[0] for c in self.tmux.call_args_list])

    def test_shown_and_locked_sessions_stay(self):
        self.assertTrue(self.start("yes").keep)
        self.start()
        self.locked.return_value = True
        self.book.sweep(False)
        self.assertNotIn("kill-session", [c.args[0] for c in self.tmux.call_args_list])

    def test_workbench_viewer_is_not_mistaken_for_a_user_attachment(self):
        import secrets

        item = self.start()
        self.panes = "25 1 @25"
        token = secrets.token_hex()
        with (
            patch.object(tidy.Path, "read_bytes", return_value=token.encode()),
            patch.object(tidy, "_child_of", return_value=True),
        ):
            self.book.session("oai-test", self.term, token)
        self.assertFalse(item.keep)
        self.assertEqual(item.viewer, 99)
        self.book.focus("0xa")
        self.book.focus("0xc")
        self.advance(9000)
        self.book.sweep(True)
        self.assertTrue(item.keep)
        self.assertNotIn("kill-session", [c.args[0] for c in self.tmux.call_args_list])
        self.close.assert_not_called()

    def test_workbench_session_idle_threshold_and_no_focus_feed(self):
        item = self.start()
        item.close_on_exit = False
        self.advance(594)
        self.book.sweep(True)
        self.advance(1)
        self.book.connected = False
        self.book.sweep(True)
        self.assertNotIn("kill-session", [c.args[0] for c in self.tmux.call_args_list])
        self.book.connected = True
        self.book.sweep(True)
        self.tmux.assert_called_with("kill-session", "-t", "=oai-test")

    def test_run_browser_task_releases_created_target_on_success(self):
        from omarchy_ai.execution.actions import ActionResult

        def agent(*args):
            from jev_ultrafast.browser import cdp

            cdp("Target.createTarget", url="about:blank", background=True)
            return ActionResult(True), 1, None

        with (
            patch.object(browser_jev, "_ensure_dedicated_browser"),
            patch.object(browser_jev, "_owned_browser_alive", return_value=True),
            patch.object(browser_jev, "_run_agent", side_effect=agent),
            patch("browser_harness.helpers.cdp", return_value={"targetId": "page"}),
            patch("omarchy_ai.voice.omarchy.GatewayClient", return_value=Mock(key="")),
        ):
            result = browser_jev.run_browser_task(
                {"goal": "Check the model dimensions", "url": self.pages[0]["url"]},
                Config(),
            )
        self.assertTrue(result.ok)
        self.http.assert_called_with("/json/close/page")
        self.assertFalse(self.book.task_tabs)

    def test_user_page_is_never_repurposed_for_a_new_task(self):
        browser = browser_jev._owned_browser = Mock(target="user")
        browser.observe.return_value = {"url": "https://example.org/keep"}
        self.book.tab("user", keep=True, reason="open_url")
        agent = Mock()
        agent.return_value.browser.target = "new"
        with patch.object(browser_jev, "_remember_target"):
            browser_jev._agent_with_reused_tab(
                agent, "https://example.net/", "check a price"
            )
        browser.call.assert_not_called()
        agent.assert_called_once()

    def test_run_action_and_workbench_do_not_race_the_janitor(self):
        from omarchy_ai.execution import actions

        self.start()
        with patch.dict(actions.ACTIONS, {"probe": lambda args: self.book.sweep(True)}):
            actions.run_action("probe", {})
        self.assertNotIn("kill-session", [c.args[0] for c in self.tmux.call_args_list])

    def test_populated_about_blank_and_last_tab_are_left_alone(self):
        self.pages.append({"id": "empty", "url": "about:blank"})
        self.book.sweep_tabs(self.clients)
        self.advance(7200)
        with patch.object(browser_control, "_eval", return_value=False):
            self.book.sweep_tabs(self.clients)
        self.pages.pop(0)
        self.book.sweep_tabs(self.clients)
        self.http.assert_not_called()

    def test_configured_idle_thresholds_and_disabled_daemon(self):
        import asyncio

        config = Config(
            tidy_enabled=False,
            tidy_assistant_idle_seconds=20,
            tidy_user_idle_seconds=30,
        )
        self.assertEqual((tidy.Ledger(config).mine, tidy.Ledger(config).user), (20, 30))

        async def disabled():
            task = asyncio.create_task(tidy.run(config))
            await asyncio.sleep(0)
            self.assertIsNone(tidy.ledger)
            self.assertEqual(browser_control.tidy_blank_tabs(), 0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        with patch.object(tidy, "ledger", None):
            asyncio.run(disabled())
        self.hypr.assert_not_called()
        self.tabs.assert_not_called()


class PromptTests(unittest.TestCase):
    def test_only_an_interactive_shell_without_children_is_empty(self):
        with (
            patch.object(tidy.Path, "read_bytes", return_value=b"bash\0") as args,
            patch.object(tidy, "_children") as children,
        ):

            def files(path):
                return {"comm": "bash", "stat": "123 (bash) S 1"}[path.name]

            with patch.object(tidy.Path, "read_text", files):
                children.return_value = []
                self.assertTrue(tidy._prompt(123))
                args.return_value = b"bash\0-c\0read x"
                self.assertFalse(tidy._prompt(123))
                args.return_value = b"bash\0"
                children.return_value = [1]
                self.assertFalse(tidy._prompt(123))
                children.side_effect = PermissionError
                self.assertFalse(tidy._prompt(123))
