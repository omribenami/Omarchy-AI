"""execution/forge_missions.py: a new model goes to Codex, a fit check to Codex, each with its brief."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from omarchy_ai.execution import forge_missions as fm
from omarchy_ai.execution.actions import ActionResult


class ForgeMissionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        (base / "design.md").write_text("DESIGN {request} / {name} / {{literal}}")
        (base / "fit.md").write_text("FIT {request} / {call}")
        for attr, path in (
            ("DESIGN_BRIEF", base / "design.md"),
            ("FIT_BRIEF", base / "fit.md"),
        ):
            p = patch.object(fm, attr, path)
            p.start()
            self.addCleanup(p.stop)
        from omarchy_ai.runtime.service import start_task

        self.real_start = start_task
        self.started = []
        p = patch("omarchy_ai.runtime.service.start_task", self._start)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(fm, "_said", lambda: "make me a hook for my broom")
        p.start()
        self.addCleanup(p.stop)

    def _start(self, args, *, forge_mission=False):
        self.assertTrue(forge_mission)
        self.started.append(args)
        return ActionResult(True, json.dumps({"task_id": "t_1", "status": "started"}))

    def test_runtime_preserves_forge_brief_and_agent(self):
        from omarchy_ai.runtime import service
        from unittest.mock import Mock

        runtime = Mock()
        runtime.start.return_value = Mock(id="t_1", workspace="/tmp", agent="CODEX")
        goal = "Previously asked Claude Code. " + "a" * 3900 + " Verify retention."
        with (
            patch.object(service, "get_runtime", return_value=runtime),
            patch.object(service, "_question_here", return_value=None),
            patch.object(service, "_same_job", return_value=None),
            patch.object(service, "_with_origin", return_value="truncated"),
        ):
            result = self.real_start(
                {"goal": goal, "agent": "codex"}, forge_mission=True
            )
        self.assertTrue(result.ok)
        self.assertEqual(runtime.start.call_args.args[0], goal)
        self.assertEqual(runtime.start.call_args.kwargs["agent"], "CODEX")

    def test_which_calls_are_missions(self):
        self.assertEqual(
            fm.mission({"operation": "design", "description": "a hook"}), "design"
        )
        self.assertEqual(
            fm.mission({"operation": "generate", "prompt": "a cube"}), "design"
        )
        for fit in (
            {"check_fit": True, "ref_id": "r1"},
            {"mate_points": True},
            {"inspect_mesh": True},
            {"model_ids": ["m_1", "m_2"]},
            {"scene": {"refs": [{"shape": "model", "model_id": "m_2"}]}},
            {"scene": json.dumps({"refs": [{"shape": "box"}]})},
        ):
            self.assertEqual(fm.mission({"operation": "playground", **fit}), "fit", fit)
        for plain in (
            {"operation": "playground"},
            {"operation": "playground", "target": "projector"},
            {
                "operation": "playground",
                "clear": True,
                "scene": {"refs": [{"shape": "box"}]},
            },
            {
                "operation": "playground",
                "ref_id": "r1",
                "direction": "left",
                "distance_mm": 5,
            },
            {"operation": "edit_design"},
            {"operation": "search", "query": "benchy"},
            {"operation": "print"},
        ):
            self.assertEqual(fm.mission(plain), "", plain)

    def test_revision_keeps_source_and_constraints(self):
        fm.handoff(
            {
                "operation": "edit_design",
                "model_id": "m_base",
                "instruction": "open underneath",
            }
        )
        [args] = self.started
        self.assertEqual(args["agent"], "codex")
        self.assertIn("m_base", args["goal"])
        self.assertIn("open underneath", args["goal"])
        self.assertIsNone(
            fm.handoff({"operation": "edit_design", "instruction": "change it"})
        )

    def test_history_cannot_truncate_checks_or_latest_correction(self):
        history = "horizontal mount\n" + "noise " * 1000 + "\nפתח מלמטה"
        goal = fm.goal("design", {"description": "keep 5 mm"}, history)
        for value in ("horizontal mount", "פתח מלמטה", "keep 5 mm", "{literal}"):
            self.assertIn(value, goal)
        self.assertLessEqual(len(goal), 4000)

    def test_oversize_call_never_starts_partial_mission(self):
        result = fm.handoff({"operation": "design", "description": "x" * 4100})
        self.assertFalse(result.ok)
        self.assertEqual(self.started, [])

    def test_a_design_goes_to_codex_with_the_filled_brief(self):
        result = fm.handoff(
            {
                "operation": "design",
                "description": "a wall hook for a 20 mm handle",
                "name": "hook",
            }
        )
        [args] = self.started
        self.assertEqual(args["agent"], "codex")
        self.assertIn("DESIGN make me a hook for my broom", args["goal"])
        self.assertIn("a wall hook for a 20 mm handle", args["goal"])
        self.assertIn("/ hook / {literal}", args["goal"])
        note = json.loads(result.message)["handoff"]
        self.assertTrue(result.ok and "Codex" in note and "t_1" in note)

    def test_a_fit_check_goes_to_codex(self):
        fm.handoff(
            {"operation": "playground", "check_fit": True, "ref_id": "r1", "target": ""}
        )
        [args] = self.started
        self.assertEqual(args["agent"], "codex")
        self.assertIn('"check_fit": true', args["goal"])
        self.assertNotIn("target", args["goal"])

    def test_without_a_brief_or_a_mission_the_call_runs_as_it_was(self):
        self.assertIsNone(fm.handoff({"operation": "playground", "target": "pc"}))
        with patch.object(fm, "DESIGN_BRIEF", Path("/nonexistent/brief.md")):
            self.assertIsNone(fm.handoff({"operation": "design", "description": "x"}))
        self.assertEqual(self.started, [])

    def test_a_refused_task_is_passed_back(self):
        with patch(
            "omarchy_ai.runtime.service.start_task",
            lambda a, **kwargs: ActionResult(False, "runtime off"),
        ):
            result = fm.handoff({"operation": "design", "description": "x"})
        self.assertEqual((result.ok, result.message), (False, "runtime off"))

    def test_the_goal_stays_within_start_task_limits(self):
        with patch.object(fm, "_said", lambda: "word " * 2000):
            self.assertLessEqual(
                len(fm.goal("design", {"operation": "design"}, fm._said())), 4000
            )

    def test_codex_missions_take_the_configured_model_and_effort(self):
        from omarchy_ai.runtime.executors import coding_agents

        config = type(
            "C", (), {"codex_model": "gpt-6.3-astra", "codex_reasoning_effort": "high"}
        )()
        with patch("omarchy_ai.config.load_config", lambda: config):
            self.assertEqual(
                coding_agents._codex_choices(),
                ["-m", "gpt-6.3-astra", "-c", 'model_reasoning_effort="high"'],
            )
        empty = type("C", (), {"codex_model": "", "codex_reasoning_effort": ""})()
        with patch("omarchy_ai.config.load_config", lambda: empty):
            self.assertEqual(coding_agents._codex_choices(), [])


if __name__ == "__main__":
    unittest.main()
