import unittest
from unittest.mock import patch

from omarchy_ai.execution import catalog


class ForgeVoiceTests(unittest.TestCase):
    def resolve(self, request, **filled):
        tool = {
            "name": "forge",
            "description": "Assembly viewer",
            "parameters": {
                "required": ["operation"],
                "properties": {
                    key: {}
                    for key in ("operation", "scene", "model_id", "target", "model_ids")
                },
            },
        }
        with patch.object(catalog, "catalog", return_value={"forge": tool}):
            return catalog.resolve(
                {"name": "forge", "request": request}, fill=lambda *_: filled
            )

    def test_explicit_clear_and_show_only_edits_references(self):
        r = self.resolve(
            "clear the playground scene and show only the frame m_frame on the projector",
            operation="show",
            target="phone",
            model_id="m_frame",
        )
        self.assertTrue(r.run)
        self.assertEqual(
            r.args,
            {
                "operation": "playground",
                "target": "projector",
                "scene": {"model_id": "m_frame", "refs": [], "name": None},
            },
        )

    def test_edit_does_not_open_phone_from_call_origin(self):
        r = self.resolve(
            "clear the scene and show only the frame m_frame",
            operation="show",
            target="phone",
        )
        self.assertNotIn("target", r.args)
        self.assertEqual(r.args["scene"]["refs"], [])

    def test_negated_clear_does_not_remove_references(self):
        r = self.resolve(
            "do not clear the scene and show only m_frame",
            operation="show",
            model_id="m_frame",
        )
        self.assertNotIn("scene", r.args)

    def test_placement_cannot_be_filled_as_library_edit(self):
        r = self.resolve(
            "transform camera by translating it a millimeter up",
            operation="transform",
            model_id="m_camera",
        )
        self.assertEqual(r.args, {"operation": "playground"})

    def test_plain_show_keeps_scene(self):
        r = self.resolve(
            "show the frame m_frame on the projector",
            operation="show",
            target="projector",
            model_id="m_frame",
        )
        self.assertEqual(r.args["operation"], "show")
        self.assertNotIn("scene", r.args)

    def test_connect_does_not_replace_pose_with_lineup(self):
        r = self.resolve(
            "connect the current part to the support",
            operation="playground",
            model_ids=["m_frame", "m_part"],
        )
        self.assertEqual(r.args, {"operation": "playground"})

    def test_ambiguous_clear_requires_clarification(self):
        r = self.resolve(
            "clear the scene and show only the model", operation="show", target="phone"
        )
        self.assertFalse(r.run)


class ReviewApprovalTests(unittest.TestCase):
    def test_confirmation_requires_new_user_evidence(self):
        from omarchy_ai.voice import switchboard as sb

        args = {
            "operation": "projection",
            "step": "sliced",
            "approval_id": "example",
            "confirmed": True,
        }
        ctx = sb.Context("no", [], None, [])
        self.assertIn("confirmed", sb.questions("forge", ctx, args))
        answers = {
            "route": {"choice": "execute", "p": 1},
            "matches": {"p": 1},
            "gap": {"choice": "none"},
        }
        self.assertEqual(sb.decide(answers, "forge", args, ctx).action, "reject")
        self.assertEqual(
            sb.Switchboard().review("forge", args, sb.Context("", [], None, [])).action,
            "reject",
        )
        self.assertTrue(
            sb.forge_approval("forge", {"operation": "print", "confirmed": True})
        )
        self.assertFalse(sb.forge_approval("forge", {"operation": "projection"}))
        self.assertFalse(
            sb.forge_approval("forge", {"operation": "projection", "confirmed": False})
        )


class ReferenceTests(unittest.TestCase):
    def test_display_aliases_preserve_explicit_targets(self):
        from omarchy_ai.execution.forge_references import normalize

        self.assertEqual(
            normalize({"action": "show", "display": "Projector"}),
            {"operation": "show", "target": "projector"},
        )
        self.assertEqual(
            normalize({"operation": "show", "display": "pc", "target": "phone"})[
                "target"
            ],
            "phone",
        )
        self.assertNotIn("target", normalize({"operation": "print", "display": "pc"}))

    def test_rejected_reference_cannot_return_by_title_id_or_label(self):
        from omarchy_ai.execution import forge_references as refs

        data = {
            "m_device": {
                "role": "camera",
                "evidence": "lens and body",
                "rejected": {"m_old": "Camera base"},
            }
        }
        with patch.object(refs, "identities", return_value=data):
            for args in [
                {"operation": "playground", "scene": '{"refs":[{"model_id":"m_old"}]}'},
                {"operation": "show", "model_ids": ["m_frame", " Camera Base "]},
                {
                    "operation": "playground",
                    "scene": {"refs": [{"model_id": "m_old", "label": "camera"}]},
                },
            ]:
                self.assertIn("m_device", refs.conflict(args))
            self.assertFalse(
                refs.conflict(
                    {"operation": "playground", "model_ids": ["m_old", "m_device"]}
                )
            )
            self.assertFalse(
                refs.conflict({"operation": "playground", "scene": {"refs": []}})
            )
            note = refs.guidance("m_other 'Camera-holder'")
            self.assertIn("camera = m_device", note)
            self.assertIn("device: m_other", note)

    def test_source_comparison_only_for_compatible_pose(self):
        import json
        from omarchy_ai.execution import forge_references as refs

        target = {"position": [1, 2, 3], "rotation": [0, 0, 0], "scale": 1}
        data = {"part": {"assemblies": {"frame": target}}}
        ref = {"id": "r1", "model_id": "part", "position": [1, 3, 2]}
        scene = {"model_id": "frame", "refs": [ref]}
        with patch.object(refs, "identities", return_value=data):

            def compare():
                return json.loads(refs.compare_pose(json.dumps({"scene": scene})))

            self.assertEqual(
                compare()["assembly_comparison"][0]["delta_mm_to_source"], [0, -1, 1]
            )
            ref["scale"] = 2
            self.assertNotIn("delta_mm_to_source", compare()["assembly_comparison"][0])
            scene["model_transform"] = {"rotation": [0, 0, 90]}
            self.assertNotIn("assembly_comparison", compare())
