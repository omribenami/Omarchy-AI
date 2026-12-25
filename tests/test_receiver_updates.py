from contextlib import ExitStack
import unittest
from unittest.mock import patch

from omarchy_ai.execution.actions import casting
from omarchy_ai.execution.actions.base import ActionResult


class ReceiverUpdateTests(unittest.TestCase):
    def update(self, local, installed, responses=()):
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    casting,
                    "_ensure_receiver_apk_built",
                    return_value=ActionResult(True, "current"),
                )
            )
            stack.enter_context(
                patch.object(casting, "_local_apk_version", return_value=local)
            )
            stack.enter_context(
                patch.object(
                    casting, "_installed_receiver_version", return_value=installed
                )
            )
            stack.enter_context(
                patch.object(casting, "_aapt_path", return_value="/fake/aapt")
            )
            run = stack.enter_context(
                patch.object(casting, "_run", side_effect=responses)
            )
            result = casting._install_or_update_receiver("192.0.2.20:5555")
            return result, run.call_args_list

    def test_same_version_does_not_install(self):
        result, calls = self.update("abc", "abc")
        self.assertTrue(result.ok)
        self.assertEqual(calls, [])

    def test_a_new_commit_with_the_same_source_does_not_install(self):
        result, calls = self.update("new1234-digest", "old1234-digest")
        self.assertTrue(result.ok)
        self.assertEqual(calls, [])

    def test_a_cast_does_not_wait_for_an_update(self):
        with (
            patch.object(casting, "_installed_receiver_version", return_value="old"),
            patch.object(casting, "_update_receiver") as update,
        ):
            casting._ensure_receiver_current("192.0.2.20:5555")
        update.assert_not_called()

    def test_unknown_local_version_does_not_install(self):
        result, calls = self.update(None, "abc")
        self.assertFalse(result.ok)
        self.assertEqual(calls, [])

    def test_unknown_remote_version_does_not_reinstall_existing_app(self):
        for response in (
            ActionResult(True, "package:/data/app/base.apk"),
            ActionResult(False, "offline"),
        ):
            with self.subTest(response=response):
                result, calls = self.update("abc", None, [response])
                self.assertFalse(result.ok)
                self.assertEqual(len(calls), 1)
                self.assertIn("path", calls[0].args[0])

    def test_missing_app_is_installed(self):
        result, calls = self.update(
            "abc",
            None,
            [
                ActionResult(True, ""),
                ActionResult(True, "Success"),
            ],
        )
        self.assertTrue(result.ok)
        self.assertIn("install", calls[-1].args[0])

    def test_newer_build_installs_but_older_build_does_not(self):
        for local_code, expected in ((9, False), (10, True), (11, True)):
            with self.subTest(local_code=local_code):
                result, calls = self.update(
                    "abc-new",
                    "abc-old",
                    [
                        ActionResult(True, f"versionCode='{local_code}'"),
                        ActionResult(True, "versionCode=10"),
                        ActionResult(True, "Success"),
                    ],
                )
                self.assertTrue(result.ok)
                self.assertEqual(
                    any("install" in call.args[0] for call in calls), expected
                )
