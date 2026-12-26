"""The wake-word models and browser tasks run in programs of their own
(voice/wake_process.py, execution/browser_process.py)."""

import os
import signal
import socket
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from omarchy_ai.core import quota
from omarchy_ai.execution import browser_jev, browser_process, tidy
from omarchy_ai.voice import priority, wake, wake_process

FRAME = np.zeros(1280, dtype=np.int16)


class WakeProcessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import openwakeword

        cls.paths = openwakeword.get_pretrained_model_paths()[:1]
        cls.model = wake_process.RemoteModel(wakeword_model_paths=cls.paths)

    @classmethod
    def tearDownClass(cls):
        wake_process.helper.stop()

    def test_it_scores_as_the_model_does_here(self):
        here = wake.Model(wakeword_model_paths=self.paths)
        self.model.reset()
        here.reset()
        noise = np.random.default_rng(1).integers(-3000, 3000, 1280 * 50, "<i2")
        for start in range(0, len(noise), 1280):
            frame = noise[start : start + 1280]
            there, local = self.model.predict(frame), here.predict(frame)
        self.assertEqual(list(there), list(here.models))
        for name in local:
            self.assertAlmostEqual(there[name], float(local[name]), places=4)

    def test_a_dead_helper_is_started_again(self):
        first = wake_process.helper.pid
        os.kill(first, signal.SIGKILL)
        self.assertEqual(set(self.model.predict(FRAME).values()), {0.0})
        self.model._retry_at = 0.0
        self.assertTrue(self.model.predict(FRAME))
        self.assertIsNotNone(self.model._socket)
        self.assertNotEqual(wake_process.helper.pid, first)

    def test_a_service_stop_leaves_it_to_the_daemon_to_end_it(self):
        self.assertTrue(self.model.predict(FRAME))
        first = wake_process.helper.pid
        os.kill(first, signal.SIGTERM)
        time.sleep(0.2)
        with self.assertNoLogs(wake_process.log, "WARNING"):
            self.assertTrue(self.model.predict(FRAME))
        self.assertEqual(wake_process.helper.pid, first)

    def test_it_ends_when_the_daemon_is_gone(self):
        helper = wake_process._Helper()
        helper._start()
        process = helper._proc
        os.kill(process.pid, signal.SIGTERM)
        helper._control.close()  # as the kernel does for a daemon that died
        self.assertIsNotNone(process.wait(10))

    def test_a_model_that_cannot_load_is_an_error(self):
        with self.assertRaises(RuntimeError):
            wake_process.RemoteModel(wakeword_model_paths=["/nonexistent.onnx"])

    def test_it_keeps_its_own_nice(self):
        self.assertIn(wake_process.helper.pid, priority._own_nice)


class Item(SimpleNamespace):
    pass


class BrowserProcessTests(unittest.TestCase):
    """Both ends in this process, joined by a socket."""

    def setUp(self):
        ours, theirs = socket.socketpair()
        self.host = browser_process.Host()
        self.link = self.host._link = browser_process._Link(ours)
        self.host._proc = SimpleNamespace(
            poll=lambda: None, wait=lambda *_: 0, kill=lambda: None
        )
        inbox = self.host._inbox

        def read():
            while (message := self.link.receive()) is not None:
                inbox.put(message)
            inbox.put(None)

        threading.Thread(target=read, daemon=True).start()
        self.far = browser_process._Link(theirs)
        self.addCleanup(self.far.close)
        self.addCleanup(self.link.close)

    def answer(self, script):
        """Plays the helper: script(far, first message)."""
        threading.Thread(
            target=lambda: script(self.far, self.far.receive()), daemon=True
        ).start()

    def run_task(self, stopped=lambda: False, background=lambda: None):
        return self.host.run({"goal": "x"}, stopped, background)

    def test_the_daemon_keeps_the_ledger_and_the_alerts(self):
        calls, answers = [], []
        ledger = SimpleNamespace(
            active="0x1",
            tabs={"T": Item(keep=True, reason="user", other="not sent")},
            tab=lambda *a, **k: calls.append((a, k)),
        )

        def script(far, message):
            self.assertTrue(message["ledger"])
            call = lambda name, *a, **k: (  # noqa: E731
                far.send({"type": "call", "name": name, "args": a, "given": k}),
                answers.append(far.receive()["value"]),
            )
            call("active")
            call("get", "T")
            call("get", "gone")
            call("tab", "N", keep=True, reason="popup")
            call("quota", "vercel", "HTTP 402")
            call("save")  # not one it may ask for
            far.send({"type": "result", "ok": True, "message": "done", "harness": True})

        self.answer(script)
        with (
            patch.object(tidy, "ledger", ledger),
            patch.object(quota, "report", return_value=True) as report,
        ):
            result = self.run_task()
        self.assertEqual(
            (result.ok, result.message, result.harness), (True, "done", True)
        )
        self.assertEqual(
            answers, ["0x1", {"keep": True, "reason": "user"}, None, None, True, None]
        )
        self.assertEqual(calls, [(("N",), {"keep": True, "reason": "popup"})])
        report.assert_called_once_with("vercel", "HTTP 402")

    def test_a_stop_reaches_the_task(self):
        got = []

        def script(far, message):
            got.append(far.receive())
            far.send({"type": "result", "ok": False, "message": "cancelled"})

        self.answer(script)
        self.assertEqual(self.run_task(stopped=lambda: True).message, "cancelled")
        self.assertEqual(got, [{"type": "cancel"}])

    def test_a_helper_that_ignores_the_stop_is_ended(self):
        self.answer(lambda far, message: None)
        with patch.object(browser_process, "STOP_SECONDS", 0.1):
            result = self.run_task(stopped=lambda: True)
        self.assertFalse(result.ok)
        self.assertIsNone(self.host._link)

    def test_a_helper_that_dies_ends_the_task_unverified(self):
        self.answer(lambda far, message: far.close())
        result = self.run_task()
        self.assertFalse(result.ok)
        self.assertIn("not verified", result.message)

    def test_one_task_at_a_time_and_the_lock_is_free_after(self):
        shown = []

        def script(far, message):
            far.send({"type": "background"})
            time.sleep(0.1)
            shown.append(browser_jev._background_task)
            far.send({"type": "result", "ok": True, "message": "done"})

        self.answer(script)
        with (
            patch.object(browser_jev, "host", self.host),
            patch.object(browser_jev, "_ensure_dedicated_browser"),
        ):
            task = {"url": "https://example.com", "goal": "x"}
            with browser_jev._task_lock:
                self.assertIn(
                    "already running", browser_jev.run_browser_task(task, None).message
                )
            self.assertTrue(browser_jev.run_browser_task(task, None).ok)
        self.assertEqual(shown, [True])
        self.assertFalse(browser_jev._background_task)
        self.assertFalse(browser_jev._task_lock.locked())

    def test_the_real_helper_starts_answers_and_ends_with_the_daemon(self):
        host = browser_process.Host()
        self.addCleanup(host.stop)
        # Refused by the helper before it touches any browser.
        result = host.run({"url": "nope", "goal": ""}, lambda: False, lambda: None)
        self.assertIn("requires an http(s) URL", result.message)
        self.assertTrue(result.harness)
        proc = host._proc
        host._link.close()
        self.assertEqual(proc.wait(10), 0)


if __name__ == "__main__":
    unittest.main()
