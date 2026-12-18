"""Look-ups in a row that change nothing get a nudge to act or finish."""

import unittest
from unittest.mock import Mock, patch

from omarchy_ai.runtime.executors import system_agent
from omarchy_ai.runtime.executors.base import Assignment
from omarchy_ai.runtime.executors.system_agent import SystemAgent


def _warnings(model):
    return [
        c.args[1].get("runtime_warnings") or [] for c in model.complete.call_args_list
    ]


def _nudged(model):
    return [any("look-up actions in a row" in w for w in ws) for ws in _warnings(model)]


class WorkerChurnTests(unittest.TestCase):
    def setUp(self):
        self.assignment = Assignment("churn", "work", "inspect", "inspect", "/tmp")
        self.ctx = Mock(cancel_requested=False)
        self.ctx.user_updates.return_value = []
        self.ctx.run_command.side_effect = lambda command, cwd, timeout: {
            "command": command,
            "exit_code": 0,
            "output": f"output of {command}",
            "decision": "allow",
            "risk": "LOW",
        }
        inventory = patch("omarchy_ai.runtime.discovery.inventory", return_value={})
        inventory.start()
        self.addCleanup(inventory.stop)

    def run_steps(self, steps):
        model = Mock()
        model.complete.side_effect = steps + [{"action": "finish", "summary": "done"}]
        SystemAgent(model).run(self.assignment, self.ctx)
        return model

    def test_distinct_read_only_commands_are_nudged_then_renudged(self):
        n = system_agent.CHURN_NUDGE + system_agent.CHURN_RENUDGE
        model = self.run_steps(
            [{"action": "run", "commands": [f"cat /etc/file{i}"]} for i in range(n)]
        )
        nudged = _nudged(model)
        # The brief after the 6th look-up, and again after the 9th.
        self.assertEqual(
            [i for i, x in enumerate(nudged) if x],
            [system_agent.CHURN_NUDGE, n],
        )

    def test_a_change_resets_the_count(self):
        steps = [{"action": "run", "commands": [f"cat /etc/a{i}"]} for i in range(5)]
        steps.append({"action": "run", "commands": ["touch /tmp/churn-marker"]})
        steps += [{"action": "help", "tool": f"tool{i}"} for i in range(5)]
        with patch(
            "omarchy_ai.runtime.discovery.tool_help", return_value={"help": "usage"}
        ):
            model = self.run_steps(steps)
        self.assertFalse(any(_nudged(model)))

    def test_unexecuted_proposals_do_not_reset_or_count(self):
        steps = [{"action": "run", "commands": [f"ls /a{i}"]} for i in range(3)]
        steps.append({"action": "assistant_tool", "name": "no_such_tool", "args": {}})
        steps += [{"action": "run", "commands": [f"ls /b{i}"]} for i in range(3)]
        model = self.run_steps(steps)
        self.assertTrue(_nudged(model)[7])

    def test_classification(self):
        allow = {"decision": "allow", "risk": "LOW"}
        self.assertTrue(
            system_agent._looked_only(
                "run", {}, [{**allow, "command": "journalctl -n 20"}]
            )
        )
        self.assertFalse(
            system_agent._looked_only(
                "run", {}, [{**allow, "command": "sed -i s/a/b/ x"}]
            )
        )
        self.assertFalse(
            system_agent._looked_only(
                "run",
                {},
                [{"command": "pytest", "decision": "allow", "risk": "NORMAL"}],
            )
        )
        self.assertFalse(
            system_agent._looked_only(
                "run",
                {},
                [{"command": "rm x", "decision": "not_run", "needs_approval": True}],
            )
        )
        self.assertIsNone(system_agent._looked_only("run", {}, []))
        self.assertTrue(
            system_agent._looked_only(
                "assistant_tool", {"name": "recall"}, {"ok": True}
            )
        )
        self.assertFalse(
            system_agent._looked_only(
                "assistant_tool", {"name": "start_task"}, {"ok": True}
            )
        )
        self.assertFalse(system_agent._looked_only("desktop", {}, {"ok": True}))


if __name__ == "__main__":
    unittest.main()
