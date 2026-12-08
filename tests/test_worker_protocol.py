"""Malformed proposals are repairable feedback, never partial execution."""

import unittest
from unittest.mock import Mock, patch

from omarchy_ai.runtime.executors.base import Assignment
from omarchy_ai.runtime.executors.system_agent import SystemAgent
from omarchy_ai.runtime.llm import WorkerModelError


class WorkerProtocolTests(unittest.TestCase):
    def setUp(self):
        self.assignment = Assignment("protocol", "work", "inspect", "inspect", "/tmp")
        self.ctx = Mock(cancel_requested=False)
        self.ctx.user_updates.return_value = []
        self.ctx.run_command.return_value = {"exit_code": 0, "output": "observed"}
        self.ctx.screen.return_value = {"ok": True, "message": "visible"}
        self.inventory = patch(
            "omarchy_ai.runtime.discovery.inventory", return_value={}
        )
        self.inventory.start()
        self.addCleanup(self.inventory.stop)

    def test_invalid_proposals_are_repaired_without_partial_execution(self):
        malformed = [
            {"action": []},
            {"action": {"name": [], "args": {}}},
            {"action": "run", "commands": "touch accidental"},
            {"action": "run", "commands": ["true", 42]},
            {"action": "run", "commands": ["true"] * 5},
            {"action": "run", "commands": ["true"], "cwd": []},
            {"action": "run", "commands": ["true"], "timeout": float("nan")},
            {"action": "run", "commands": ["true"], "timeout": 10**400},
            {"action": "assistant_tool", "name": "inspect_browser", "args": []},
            {"action": "desktop", "goal": {"wrong": "shape"}},
            {"action": "finish", "test_commands": "test -f output"},
            {"action": "finish", "status": "needs_user"},
            {"action": "finish", "status": "needs_approval"},
        ]
        for proposal in malformed:
            with self.subTest(proposal=proposal):
                self.ctx.reset_mock()
                model = Mock()
                model.complete.side_effect = [
                    proposal,
                    {"action": "run", "commands": ["true"]},
                    {"action": "finish", "summary": "verified"},
                ]
                report = SystemAgent(model).run(self.assignment, self.ctx)
                self.assertEqual(report.status, "done")
                self.ctx.run_command.assert_called_once()
                self.assertEqual(self.ctx.run_command.call_args.args[0], "true")
                self.ctx.action.assert_not_called()
                self.ctx.desktop.assert_not_called()
                repair = model.complete.call_args_list[1].args[1]
                self.assertEqual(
                    repair["recent_actions"][0]["result"]["decision"], "not_run"
                )
                self.assertIn("Correct its arguments", repair["runtime_warnings"][0])

    def test_tool_inputs_survive_checkpoint_resume_and_history_compaction(self):
        model = Mock()
        model.complete.side_effect = [
            {"action": "screen", "question": "Is the requested document open?"},
            {"action": "finish"},
        ]
        SystemAgent(model).run(self.assignment, self.ctx)
        saved = self.ctx.checkpoint.call_args.args[0]
        self.assertEqual(
            saved[0]["input"]["question"], "Is the requested document open?"
        )
        self.assignment.context["worker_checkpoint"] = {"history": saved}
        resumed = Mock()
        resumed.complete.side_effect = [
            {"action": "screen", "question": f"Inspect state {i}"} for i in range(7)
        ] + [{"action": "finish"}]
        SystemAgent(resumed).run(self.assignment, self.ctx)
        brief = resumed.complete.call_args.args[1]
        self.assertIn("requested document", brief["earlier_actions"][0])
        self.assertIn("visible", brief["earlier_actions"][0])

    def test_separate_model_outages_do_not_accumulate_after_recovery(self):
        model = Mock()
        model.complete.side_effect = [
            WorkerModelError("temporary outage"),
            {"action": "screen", "question": "Inspect state"},
            WorkerModelError("another temporary outage"),
            {"action": "finish"},
        ]
        report = SystemAgent(model).run(self.assignment, self.ctx)
        self.assertEqual(report.status, "done")
        self.ctx.screen.assert_called_once()

    def test_persistent_invalid_proposals_are_bounded(self):
        model = Mock()
        model.complete.return_value = {"action": "run", "commands": "true"}
        report = SystemAgent(model, max_actions=3).run(self.assignment, self.ctx)
        self.assertEqual(report.status, "blocked")
        self.assertEqual(model.complete.call_count, 3)
        self.ctx.run_command.assert_not_called()
