"""Self-tests of the fault-injection kit: crashpoints and the restart harness."""

import json
import tempfile
import time
import unittest
import urllib.request
import uuid
from pathlib import Path
from unittest import mock

from chaos.harness import ChaosHarness
from omarchy_ai.core import crashpoints


class CrashpointTest(unittest.TestCase):
    def tearDown(self):
        crashpoints.arm("")

    def test_unarmed_point_does_nothing(self):
        crashpoints.crashpoint("chaos.anything")
        crashpoints.arm("chaos.other=raise")
        crashpoints.crashpoint("chaos.anything")

    def test_raise_mode_is_not_swallowed_by_except_exception(self):
        crashpoints.arm({"chaos.here": "raise"})
        with self.assertRaises(crashpoints.CrashpointHit) as caught:
            try:
                crashpoints.crashpoint("chaos.here")
            except Exception:  # noqa: BLE001 -- what tool wrappers do
                self.fail("CrashpointHit was caught as an Exception")
        self.assertEqual(caught.exception.name, "chaos.here")

    def test_spec_parsing(self):
        self.assertEqual(
            crashpoints.parse(" a=raise, b ,c=exit,"),
            {"a": "raise", "b": "exit", "c": "exit"},
        )
        for bad in ("a=explode", "=raise"):
            with self.assertRaises(ValueError):
                crashpoints.parse(bad)


class HarnessTest(unittest.TestCase):
    def setUp(self):
        self.h = ChaosHarness()
        self.addCleanup(self.h.cleanup)

    def test_child_dirs_are_inside_the_temp_root(self):
        run = self.h.run("chaos.targets:where")
        self.assertTrue(run.ok, run.stderr)
        for name, path in run.result.items():
            self.assertTrue(Path(path).is_relative_to(self.h.root), (name, path))

    def test_child_refuses_to_run_with_state_outside_the_root(self):
        elsewhere = Path(tempfile.mkdtemp(prefix="omarchy-chaos-elsewhere-"))
        self.addCleanup(
            lambda: __import__("shutil").rmtree(elsewhere, ignore_errors=True)
        )
        env = self.h.env
        with mock.patch.object(
            self.h, "env", lambda *a: {**env(*a), "XDG_STATE_HOME": str(elsewhere)}
        ):
            with self.assertRaises(RuntimeError):
                self.h.run("chaos.targets:decide_action")
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_exit_between_claim_and_finish_leaves_the_action_running(self):
        crashed, after = self.h.crash_then_restart(
            "chaos.targets:decide_action",
            "chaos.after_claim",
            restart="chaos.targets:pending_snapshot",
        )
        self.assertEqual(crashed.crashed_at, "chaos.after_claim")
        self.assertIsNone(crashed.result)
        self.assertTrue(after.ok, after.stderr)
        (action,) = after.result.values()
        self.assertEqual(action["status"], "running")
        self.assertEqual(self.h.state("pending_actions.json"), after.result)

    def test_raise_mode_runs_finally_blocks_before_dying(self):
        crashed, after = self.h.crash_then_restart(
            "chaos.targets:decide_action",
            "chaos.before_finish",
            mode="raise",
            restart="chaos.targets:pending_snapshot",
        )
        self.assertEqual(crashed.crashed_at, "chaos.before_finish")
        (action,) = after.result.values()
        self.assertEqual(action["status"], "done")

    def test_unarmed_run_completes(self):
        run = self.h.run("chaos.targets:decide_action")
        self.assertTrue(run.ok, run.stderr)
        self.assertIsNone(run.crashed_at)
        self.assertEqual(
            self.h.state("pending_actions.json")[run.result]["status"], "done"
        )

    def test_crash_that_never_fires_fails_loudly(self):
        with self.assertRaises(AssertionError):
            self.h.crash_then_restart(
                "chaos.targets:decide_action", "chaos.not_on_this_path"
            )

    def test_restart_sees_agenda_job_saved_before_the_crash(self):
        crashed, after = self.h.crash_then_restart(
            "chaos.targets:add_reminder",
            "chaos.after_agenda_create",
            args=("stretch",),
            restart="chaos.targets:agenda_snapshot",
        )
        self.assertEqual(crashed.crashed_at, "chaos.after_agenda_create")
        self.assertEqual([j["title"] for j in after.result], ["stretch"])


if __name__ == "__main__":
    unittest.main()
