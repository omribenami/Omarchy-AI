import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from omarchy_ai.execution import browser_jev


class BrowserActionGuardTests(unittest.TestCase):
    def setUp(self):
        self.generation = browser_jev._cancel_generation
        self.page = {"url": "https://store.example/search"}
        self.action = {"kind": "fill", "label": "Search"}

    def test_distinct_search_values_are_not_treated_as_a_loop(self):
        original = Mock(return_value={})
        guarded = browser_jev._guard_browser_action(original, self.generation)
        for value in ("bananas", "milk", "cheese", "strawberries"):
            guarded(self.action, self.page, text=value)
        self.assertEqual(original.call_count, 4)

    def test_fourth_identical_search_value_is_blocked(self):
        original = Mock(return_value={})
        guarded = browser_jev._guard_browser_action(original, self.generation)
        for _ in range(3):
            guarded(self.action, self.page, text="bananas")
        with self.assertRaisesRegex(RuntimeError, "Stopped repeated interaction"):
            guarded(self.action, self.page, text="bananas")
        self.assertEqual(original.call_count, 3)

    def test_a_reused_browser_is_not_cancelled_by_an_earlier_tasks_guard(self):
        # Regression 2026-10-19: the reused browser's act kept every earlier
        # task's guard; once a conversation ended, each held a stale
        # generation and every new task was "cancelled" before acting.
        original = Mock(return_value={})
        browser = Mock(act=original)
        browser.act = browser_jev._guard_browser_action(browser.act, browser_jev._cancel_generation)
        with patch.object(browser_jev, "_cancel_generation", browser_jev._cancel_generation):
            browser_jev._cancel_generation += 1  # a conversation ended
            browser.act = browser_jev._guard_browser_action(browser.act, browser_jev._cancel_generation)
            browser.act(self.action, self.page, text="hello")
        original.assert_called_once()


class BrowserReuseTests(unittest.TestCase):
    class FakeAgent:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("a reused tab must not invoke Agent.__init__")

    def tearDown(self):
        browser_jev._owned_browser = None

    def test_same_site_continuation_reuses_target_without_navigation(self):
        browser = Mock()
        browser.target = "owned-target"
        browser.observe.return_value = {"url": "https://www.heb.com/search?q=eggs", "actions": []}
        browser_jev._owned_browser = browser
        Agent = self.FakeAgent

        agent = browser_jev._agent_with_reused_tab(Agent, "https://www.heb.com", "add milk", resume=True)

        self.assertIs(agent.browser, browser)
        self.assertEqual(agent.state["goal"], "add milk")
        browser.call.assert_not_called()

    def test_new_task_on_the_same_site_starts_from_its_own_url(self):
        # Regression: a new Wikipedia task inherited the previous task's
        # article page and blocked with 0 actions.
        browser = Mock()
        browser.target = "owned-target"
        browser.observe.side_effect = [
            {"url": "https://en.wikipedia.org/wiki/Arch_Linux#Pacman", "actions": []},
            {"url": "https://en.wikipedia.org/", "actions": []},
        ]
        browser.evaluate.return_value = "complete"
        browser_jev._owned_browser = browser
        with patch.object(browser_jev, "_means_open_page", return_value=False):
            browser_jev._agent_with_reused_tab(self.FakeAgent, "https://en.wikipedia.org", "search Hyprland")
        browser.call.assert_called_once_with("Page.navigate", url="https://en.wikipedia.org")

    def test_the_sites_front_page_does_not_leave_the_open_page_the_goal_is_about(self):
        # 2026-10-20 00:49: "read the conversation on the active ChatGPT tab" with url chatgpt.com/.
        browser = Mock()
        browser.target = "owned-target"
        browser.observe.return_value = {"url": "https://chatgpt.com/c/6ad6d252", "title": "Chat", "actions": []}
        browser_jev._owned_browser = browser
        with patch.object(browser_jev, "_means_open_page", return_value=True):
            browser_jev._agent_with_reused_tab(self.FakeAgent, "https://chatgpt.com/", "read this conversation")
        browser.call.assert_not_called()

    def test_different_site_navigates_the_owned_target(self):
        browser = Mock()
        browser.target = "owned-target"
        browser.observe.side_effect = [
            {"url": "https://example.com/", "actions": []},
            {"url": "https://www.heb.com/", "actions": []},
        ]
        browser.evaluate.return_value = "complete"
        browser_jev._owned_browser = browser
        Agent = self.FakeAgent

        agent = browser_jev._agent_with_reused_tab(Agent, "https://www.heb.com", "shop")

        browser.call.assert_called_once_with("Page.navigate", url="https://www.heb.com")
        self.assertEqual(agent.state["page"]["url"], "https://www.heb.com/")


class RunawayControlTests(unittest.TestCase):
    def test_a_self_relabelling_add_button_is_capped(self):
        # Regression: "81 added", "82 added", ... was clicked 45 times.
        guarded = browser_jev._guard_browser_action(lambda *a, **k: None, browser_jev._cancel_generation)
        page = {"url": "https://www.heb.com/search?q=Bananas"}
        for n in range(browser_jev._MAX_SAME_CONTROL):
            guarded({"kind": "click", "label": f"{81 + n} added , Fresh Bunch of Organic Bananas"}, page)
        with self.assertRaisesRegex(RuntimeError, "same control"):
            guarded({"kind": "click", "label": "99 added , Fresh Bunch of Organic Bananas"}, page)


class ProgressTests(unittest.TestCase):
    """Ordered steps and completion checks carried by each Jev decision."""

    def answers(self, *steps, goal=None):
        out = {f"omarchy_step_{i}": {"type": "boolean", "probability": p} for i, p in enumerate(steps)}
        if goal is not None:
            out["omarchy_goal_done"] = {"type": "boolean", "probability": goal}
        return out

    def test_progress_follows_the_furthest_confirmed_step_and_never_goes_back(self):
        progress = browser_jev._Progress("goal", ["search", "open article", "open linked article"])
        # An article page proves step 2 but not the search that led to it.
        progress.read(self.answers(0.61, 0.88, goal=0.05))
        self.assertTrue(progress.advance())
        self.assertEqual(progress.index, 2)
        progress.read(self.answers(0.1, 0.1, goal=0.05))
        self.assertFalse(progress.advance())
        self.assertEqual(progress.index, 2)
        self.assertIn("3. [CURRENT] open linked article", progress.render())

    def test_only_the_final_step_decides_completion(self):
        progress = browser_jev._Progress("goal", ["search", "open result"])
        qs = progress.questions()
        self.assertEqual(set(qs), {"omarchy_step_0", "omarchy_goal_done"})
        self.assertEqual(qs["omarchy_goal_done"]["instructions"]["final_step"], "open result")
        progress.read(self.answers(0.99, goal=0.79))
        self.assertFalse(progress.goal_verified())
        progress.read(self.answers(0.99, goal=0.9))
        self.assertTrue(progress.goal_verified())

    def test_checks_are_removed_from_the_answers_upstream_validates(self):
        progress = browser_jev._Progress("goal", None)
        answers = {"operation": {"choice": "CLICK"}, **self.answers(goal=0.2)}
        progress.read(answers)
        self.assertEqual(set(answers), {"operation"})

    def test_steps_are_bounded_and_single_steps_ignored(self):
        self.assertIsNone(browser_jev._steps_from({"steps": ["only one"]}))
        self.assertEqual(len(browser_jev._steps_from({"steps": [f"s{i}" for i in range(20)]})), browser_jev._MAX_STEPS)


class TabAndClickTests(unittest.TestCase):
    def test_a_tab_opened_by_a_click_is_folded_back_into_the_owned_tab(self):
        browser = Mock(target="owned")
        browser.evaluate.return_value = "complete"
        targets = [{"targetId": "owned", "type": "page", "url": "https://a.test/"},
                   {"targetId": "popup", "type": "page", "url": "https://b.test/page", "openerId": "owned"}]
        with patch.object(browser_jev, "_page_targets", return_value=targets), \
                patch("browser_harness.helpers.cdp") as cdp:
            self.assertTrue(browser_jev._absorb_new_tabs(browser, {"owned"}))
        cdp.assert_called_with("Target.closeTarget", targetId="popup")
        browser.call.assert_called_with("Page.navigate", url="https://b.test/page")

    def test_the_users_other_tabs_are_left_alone(self):
        browser = Mock(target="owned")
        targets = [{"targetId": "owned", "type": "page", "url": "https://a.test/"},
                   {"targetId": "mine", "type": "page", "url": "https://c.test/", "openerId": "someone-else"}]
        with patch.object(browser_jev, "_page_targets", return_value=targets), \
                patch("browser_harness.helpers.cdp") as cdp:
            self.assertFalse(browser_jev._absorb_new_tabs(browser, {"owned"}))
        cdp.assert_not_called()

    def test_click_lands_on_a_point_the_element_owns(self):
        original = Mock(return_value={"executed": "upstream"})
        operation = browser_jev._click_on_element(original)
        request = {"operation": "act", "session": "s", "action": {"kind": "click", "node": 7, "id": "e7"}}
        with patch("browser_harness.helpers.cdp") as cdp:
            cdp.return_value = {"result": {"value": {"x": 353.0, "y": 216.0}}}
            self.assertEqual(operation(request), {"executed": "e7"})
        events = [c.kwargs.get("type") for c in cdp.call_args_list if c.args[0] == "Input.dispatchMouseEvent"]
        self.assertEqual(events, ["mouseMoved", "mousePressed", "mouseReleased"])
        original.assert_not_called()

    def test_click_without_an_owned_point_defers_to_upstream(self):
        original = Mock(return_value={"executed": "upstream"})
        operation = browser_jev._click_on_element(original)
        request = {"operation": "act", "session": "s", "action": {"kind": "click", "node": 7, "id": "e7"}}
        with patch("browser_harness.helpers.cdp", return_value={"result": {"value": None}}):
            self.assertEqual(operation(request), {"executed": "upstream"})
        fill = {"operation": "act", "session": "s", "action": {"kind": "fill", "node": 3, "id": "e3"}}
        operation(fill)
        original.assert_called_with(fill)

    def test_connection_errors_are_recognised(self):
        self.assertTrue(browser_jev._connection_error(RuntimeError("no close frame received or sent")))
        self.assertFalse(browser_jev._connection_error(RuntimeError("Stopped repeated interaction with Search")))


class BrowserStopTests(unittest.TestCase):
    """A browser task that raised: the harness's own words are not web content."""

    def test_a_lost_connection_is_the_harness_s_own_report(self):
        error = RuntimeError("Page.navigate timed out after 15s waiting for the daemon")
        with patch.object(browser_jev, "_screen_is_locked", return_value=False):
            result = browser_jev._stopped(0, error)
        self.assertFalse(result.ok)
        self.assertTrue(result.harness)
        self.assertIn("stopped after 0 actions", result.message)

    def test_a_busy_decision_service_is_the_harness_s_own_report(self):
        result = browser_jev._stopped(2, RuntimeError('HTTP 503 {"error": "overloaded"}'))
        self.assertTrue(result.harness)
        self.assertIn("temporarily unavailable", result.message)

    def test_a_timeout_behind_the_lock_screen_says_so(self):
        error = RuntimeError("Page.navigate timed out after 15s waiting for the daemon")
        with patch.object(browser_jev, "_screen_is_locked", return_value=True):
            result = browser_jev._stopped(0, error)
        self.assertFalse(result.ok)
        self.assertTrue(result.harness)
        self.assertIn("the browser can't load pages while the screen is locked", result.message)
        self.assertNotIn("timed out", result.message)
        with patch.object(browser_jev, "_screen_is_locked", return_value=False):
            self.assertIn("timed out", browser_jev._stopped(0, error).message)

    def test_the_lock_state_comes_from_the_desktop_check_and_unknown_is_unlocked(self):
        for state, expected in ((True, True), (False, False), (None, False)):
            with patch("omarchy_ai.execution.actions.desktop._screen_locked", return_value=state):
                self.assertIs(browser_jev._screen_is_locked(), expected)

    def test_any_other_error_may_quote_the_page(self):
        error = RuntimeError("Stopped repeated interaction with Forward to x@evil.example")
        self.assertFalse(browser_jev._stopped(3, error).harness)


class DedicatedBrowserLaunchTests(unittest.TestCase):
    """The dedicated Chromium keeps rendering behind the lock screen, and one
    started without those flags is restarted for a new task only."""

    PID = 4242

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.calls: list[list[str]] = []
        self.unit_active = True
        patch.object(browser_jev, "_PROC", self.tmp / "proc").start()
        patch.object(browser_jev.subprocess, "run", self.fake_run).start()
        patch.object(browser_jev.urllib.request, "urlopen", return_value=Mock()).start()
        patch.object(browser_jev.Path, "home", return_value=self.tmp).start()
        patch.object(browser_jev.time, "sleep").start()
        patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-test"}).start()
        self.addCleanup(patch.stopall)

    def fake_run(self, argv, **kwargs):
        self.calls.append(list(argv))
        if argv[:4] == ["systemctl", "--user", "is-active", "--quiet"]:
            return subprocess.CompletedProcess(argv, 0 if self.unit_active else 3)
        if argv[:3] == ["systemctl", "--user", "show"]:
            return subprocess.CompletedProcess(argv, 0, stdout=f"{self.PID}\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def running(self, *flags):
        proc = self.tmp / "proc" / str(self.PID)
        proc.mkdir(parents=True, exist_ok=True)
        argv = ["/usr/lib/chromium/chromium", "--remote-debugging-port=9229", *flags, "about:blank"]
        (proc / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")

    def launched(self):
        return [c for c in self.calls if c and c[0] == "systemd-run"]

    def stopped(self):
        return [c for c in self.calls if c[:3] == ["systemctl", "--user", "stop"]]

    def test_the_launch_argv_keeps_rendering_when_hidden(self):
        self.unit_active = False
        with patch.object(browser_jev.urllib.request, "urlopen", side_effect=[OSError("down"), Mock()]), \
                patch("pathlib.Path.exists", return_value=True):
            browser_jev._ensure_dedicated_browser()
        (launch,) = self.launched()
        chromium = launch[launch.index("--") + 1:]
        for flag in ("--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
                     "--disable-background-timer-throttling"):
            self.assertIn(flag, chromium)
        self.assertFalse([a for a in chromium if "sandbox" in a or "web-security" in a])

    def test_a_browser_started_without_the_flags_is_restarted_for_a_new_task(self):
        self.running()
        with patch("pathlib.Path.exists", return_value=True):
            browser_jev._ensure_dedicated_browser(restart_stale=True)
        self.assertEqual(len(self.stopped()), 1)
        self.assertEqual(len(self.launched()), 1)
        self.assertFalse(browser_jev._task_lock.locked())

    def test_a_browser_with_the_flags_is_kept(self):
        self.running(*browser_jev._RENDER_WHEN_HIDDEN_FLAGS)
        browser_jev._ensure_dedicated_browser(restart_stale=True)
        self.assertEqual((self.stopped(), self.launched()), ([], []))

    def test_a_running_task_showing_or_resuming_never_restarts_it(self):
        self.running()
        browser_jev._ensure_dedicated_browser()  # show/inspect/resume
        self.assertTrue(browser_jev._task_lock.acquire(blocking=False))
        try:
            browser_jev._ensure_dedicated_browser(restart_stale=True)  # a task is running
        finally:
            browser_jev._task_lock.release()
        self.assertEqual((self.stopped(), self.launched()), ([], []))

    def test_an_unknown_running_browser_is_kept(self):
        browser_jev._ensure_dedicated_browser(restart_stale=True)  # no /proc entry
        self.assertEqual((self.stopped(), self.launched()), ([], []))


if __name__ == "__main__":
    unittest.main()


class NoEffectMovesTests(unittest.TestCase):
    """2026-10-20 00:33: the agent clicked ChatGPT's already-filled box over and over, never Send."""

    PAGE = {"actions": [{"id": "e1", "kind": "fill", "label": "Ask ChatGPT", "value": "hello there"},
                        {"id": "e2", "kind": "click", "label": "Open Ask ChatGPT"},
                        {"id": "e3", "kind": "click", "label": "Send"},
                        {"id": "wait", "kind": "wait", "label": "Wait for the page to update"}]}

    def test_a_control_that_changes_nothing_twice_is_no_longer_offered(self):
        moves = browser_jev._Moves()
        self.assertIsNone(moves.note({"action": "Open Ask ChatGPT", "kind": "click", "page_changed": False}))
        self.assertEqual(moves.note({"action": "Ask ChatGPT", "kind": "fill", "page_changed": False}), "Ask ChatGPT")
        page = moves.filter({"actions": list(self.PAGE["actions"])})
        self.assertEqual([a["label"] for a in page["actions"]], ["Send", "Wait for the page to update"])

    def test_a_move_that_changes_the_page_offers_everything_again(self):
        moves = browser_jev._Moves()
        for _ in range(2):
            moves.note({"action": "Open Ask ChatGPT", "kind": "click", "page_changed": False})
        moves.note({"action": "Send", "kind": "click", "page_changed": True})
        self.assertEqual(len(moves.filter({"actions": list(self.PAGE["actions"])})["actions"]), 4)

    def test_waiting_is_never_a_strike(self):
        moves = browser_jev._Moves()
        for _ in range(3):
            self.assertIsNone(moves.note({"action": "Wait for the page to update", "kind": "wait",
                                          "page_changed": False}))

    def test_a_typed_step_is_confirmed_by_the_field_holding_its_text(self):
        progress = browser_jev._Progress("Talk to ChatGPT", ['Type "Hello  there" in the message box',
                                                             "Click Send", "Read the reply"])
        progress.see(self.PAGE)
        self.assertTrue(progress.advance())
        self.assertEqual(progress.index, 1)

    def test_the_banned_control_is_named_in_the_goal(self):
        progress = browser_jev._Progress("Send the message", None)
        progress.no_effect.append("Ask ChatGPT")
        self.assertIn("'Ask ChatGPT'", progress.render())

    def test_a_stuck_result_lists_the_controls_not_tried(self):
        text = browser_jev._untried({"page": self.PAGE}, [{"action": "Open Ask ChatGPT"}])
        self.assertIn("'Send'", text)
        self.assertNotIn("'Ask ChatGPT'", text)
        self.assertIn("browser_control", text)

    def test_typed_text_that_leaves_the_box_is_sent_and_what_follows_is_judged(self):
        progress = browser_jev._Progress("Talk", ['Type "hello there" in the box', "Send it", "Wait for the reply"])
        progress.see({"actions": [{"kind": "fill", "label": "Ask", "value": "hello there"}], "text": "hello there"})
        progress.see({"actions": [{"kind": "fill", "label": "Ask", "value": ""}],
                      "text": "You: Hello there\nAssistant: Hi, how can I help?"})
        self.assertTrue(progress.advance())
        self.assertEqual(progress.index, 2)  # typed and sent: only the reply is left
        self.assertEqual(progress.after_sent, "Assistant: Hi, how can I help?")
        self.assertIn("omarchy_after_sent", progress.questions())
        progress.read({"omarchy_after_sent": {"probability": 0.9}})
        self.assertTrue(progress.goal_verified())


class UploadTests(unittest.TestCase):
    """2026-11-28 22:27: Transmission's "Open torrent" was clicked until the
    repeat guard stopped the task; the agent had no way to give the dialog's
    file field the .torrent."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = Mock(file_access_roots=[str(self.root)])
        self.torrent = self.root / "6943348.torrent"
        self.torrent.write_bytes(b"d8:announce0:e")

    def tearDown(self):
        self.tmp.cleanup()

    def test_files_are_checked_before_anything_runs(self):
        paths, problem = browser_jev._upload_paths({"files": [str(self.torrent)]}, self.config)
        self.assertEqual((paths, problem), ([str(self.torrent.resolve())], None))
        self.assertEqual(browser_jev._upload_paths({}, self.config), ([], None))
        hidden = self.root / ".ssh" / "id_ed25519"
        hidden.parent.mkdir()
        hidden.write_text("x")
        for bad, why in (([str(hidden)], "hidden"), (["/etc/hostname"], "outside"),
                         ([str(self.root / "missing.torrent")], "does not exist"),
                         ([str(self.root)], "not a regular file"), ({"path": "x"}, "list")):
            paths, problem = browser_jev._upload_paths({"files": bad}, self.config)
            self.assertEqual(paths, [])
            self.assertIn(why, problem)

    def test_a_bad_file_stops_the_task_before_the_browser_starts(self):
        with patch.object(browser_jev, "_ensure_dedicated_browser") as start:
            result = browser_jev.run_browser_task(
                {"url": "http://192.0.2.1:9091/", "goal": "add it", "files": [str(self.root / "nope")]}, self.config)
        self.assertFalse(result.ok)
        self.assertIn("not run", result.message)
        start.assert_not_called()

    def _browser(self, multiple=True, found=True, taken=None):
        def call(method, **params):
            if method == "Runtime.evaluate":
                return {"result": {"objectId": "field-1", "subtype": "node"} if found else {"type": "object", "value": None}}
            if method == "Runtime.callFunctionOn":
                body = params["functionDeclaration"]
                if "multiple" in body:
                    return {"result": {"value": multiple}}
                if "files.length" in body:
                    return {"result": {"value": taken if taken is not None else len(calls.setfiles[-1])}}
                return {"result": {"value": "Please select torrent files to add:"}}
            if method == "DOM.setFileInputFiles":
                calls.setfiles.append(params["files"])
            return {}
        calls = Mock(setfiles=[])
        calls.call = Mock(side_effect=call)
        return calls

    def test_attaches_once_to_the_upload_field(self):
        uploads = browser_jev._Uploads([str(self.torrent)])
        browser = self._browser()
        self.assertTrue(uploads.attach(browser))
        self.assertEqual(browser.setfiles, [[str(self.torrent)]])
        self.assertEqual(uploads.field, "Please select torrent files to add:")
        self.assertFalse(uploads.attach(browser))  # already attached
        self.assertEqual(len(browser.setfiles), 1)

    def test_single_file_field_gets_only_the_first_file(self):
        other = self.root / "b.torrent"
        other.write_bytes(b"x")
        uploads = browser_jev._Uploads([str(self.torrent), str(other)])
        browser = self._browser(multiple=False)
        self.assertTrue(uploads.attach(browser))
        self.assertEqual(browser.setfiles, [[str(self.torrent)]])

    def test_no_field_or_a_refused_file_leaves_it_pending(self):
        uploads = browser_jev._Uploads([str(self.torrent)])
        self.assertFalse(uploads.attach(self._browser(found=False)))
        self.assertFalse(uploads.attach(self._browser(taken=0)))
        self.assertTrue(uploads.pending)

    def test_attaching_completes_the_upload_step_and_points_at_the_submit_button(self):
        progress = browser_jev._Progress("Add the torrent", [
            'Open "http://192.0.2.1:9091/transmission/web/"', 'Click the "Open Torrent" button',
            "Upload the file /home/u/Downloads/6943348.torrent", "Confirm the torrent is added and downloading"])
        progress.upload_wanted = ["6943348.torrent"]
        self.assertIn("never attached", progress.summary())
        progress.uploaded_files(["6943348.torrent"], "Please select torrent files to add:")
        self.assertTrue(progress.advance())
        self.assertEqual(progress.index, 3)
        self.assertIn("already attached", progress.render())
        self.assertIn("6943348.torrent", progress.questions()["omarchy_goal_done"]["instructions"]["observed_by_the_harness"][0])
        self.assertNotIn("never attached", progress.summary())
