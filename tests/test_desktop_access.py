"""Desktop prerequisites must run only with the caller's identity."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from omarchy_ai.execution import desktop_access
from omarchy_ai.execution.actions import ActionResult


class DesktopAccessTests(unittest.TestCase):
    def test_unknown_lock_state_never_types_a_password(self):
        with (
            patch.object(desktop_access.desktop, "_screen_locked", return_value=None),
            patch.object(desktop_access.desktop.sudo_approval, "retrieve") as retrieve,
        ):
            result = desktop_access.desktop.unlock_screen_for_paired_phone()
        self.assertFalse(result.ok)
        retrieve.assert_not_called()

    def attempt(self, *, phone=False, recognized=False, states=(True, False), ok=True):
        run = Mock(return_value=ActionResult(True, "input sent"))
        with (
            patch.object(
                desktop_access.identities,
                "current",
                return_value=SimpleNamespace(recognized_owner=recognized),
            ),
            patch.object(desktop_access.desktop, "_screen_locked", side_effect=states),
            patch.object(
                desktop_access.desktop,
                "unlock_screen_for_paired_phone",
                return_value=ActionResult(ok, "unlock result"),
            ) as unlock,
        ):
            result = desktop_access.execute(
                SimpleNamespace(from_paired_phone=phone),
                run,
                "type_text",
                {"text": "hello"},
            )
        return result, run, unlock

    def test_phone_and_recognized_owner_unlock_then_continue(self):
        for phone, recognized in ((True, False), (False, True)):
            result, run, unlock = self.attempt(phone=phone, recognized=recognized)
            self.assertTrue(result.ok)
            unlock.assert_called_once_with()
            run.assert_called_once_with("type_text", {"text": "hello"})

    def test_unknown_voice_does_not_gain_unlock_authority(self):
        _, run, unlock = self.attempt()
        unlock.assert_not_called()
        # The normal keyboard guard still refuses input to a locked screen.
        run.assert_called_once()

    def test_failed_or_unverified_unlock_never_sends_original_input(self):
        for ok, states in (
            (False, (True,)),
            (True, (True, True)),
            (True, (True, None)),
        ):
            result, run, _ = self.attempt(phone=True, states=states, ok=ok)
            self.assertFalse(result.ok)
            run.assert_not_called()

    def test_already_unlocked_does_not_unlock_again(self):
        result, run, unlock = self.attempt(phone=True, states=(False,))
        self.assertTrue(result.ok)
        unlock.assert_not_called()
        run.assert_called_once()
