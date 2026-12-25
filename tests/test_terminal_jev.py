"""The terminal lane (execution/terminal_jev.py) on a made-up program."""

import unittest

import no_live_desktop  # noqa: F401  (no test runs a real desktop command)
from omarchy_ai.execution import terminal_jev as tj


class Menu:
    """Three rows; Enter on a row ends the program."""

    def __init__(self, stuck=False, text=""):
        self.row, self.over, self.stuck, self.text, self.sent = (
            0,
            False,
            stuck,
            text,
            [],
        )

    def read(self, _):
        return self.text or f"Pick one, row {self.row}"

    def busy(self, _):
        return not self.over

    def send(self, _, key, times):
        self.sent.append((key, times))
        if not self.stuck:
            self.row += times if key == "Down" else 0
            self.over = key == "Enter"


def answer(key, p=0.95, times="1", risky=0.02, met=0.1):
    return {
        "key": {"choice": key, "p": p},
        "times": {"choice": times, "p": 0.95},
        "risky": {"p": risky},
        "goal_met": {"p": met},
    }


class TerminalTests(unittest.TestCase):
    def go(self, menu, *answers):
        left = list(answers)
        return tj.run(
            "s",
            "pick the third",
            [],
            lambda: False,
            ask=lambda *_, **__: left.pop(0),
            read=menu.read,
            send=menu.send,
            busy=menu.busy,
        )

    def test_arrows_go_together_and_enter_finishes(self):
        menu = Menu()
        finished, _, steps = self.go(menu, answer("down", times="2"), answer("enter"))
        self.assertTrue(finished)
        self.assertEqual(menu.sent, [("Down", 2), ("Enter", 1)])
        self.assertEqual(len(steps), 2)

    def test_unsure_risky_or_typed_answers_press_nothing(self):
        for given in (
            answer("enter", p=0.5),
            answer("yes", risky=0.9),
            answer("handoff"),
        ):
            menu = Menu()
            self.assertFalse(self.go(menu, given)[0])
            self.assertEqual(menu.sent, [])

    def test_a_password_prompt_is_never_answered(self):
        menu = Menu(text="[sudo] password for someone:")
        self.assertIn("password", self.go(menu)[1])
        self.assertEqual(menu.sent, [])

    def test_a_key_without_effect_is_not_a_step(self):
        menu = Menu(stuck=True)
        saved, tj.CHANGE_SECONDS = tj.CHANGE_SECONDS, 0.1
        self.addCleanup(setattr, tj, "CHANGE_SECONDS", saved)
        finished, why, steps = self.go(menu, answer("enter"))
        self.assertEqual((finished, steps), (False, []))
        self.assertIn("did not change", why)

    def test_the_highlighted_row_is_marked(self):
        self.assertEqual(
            tj.readable("a\n\x1b[7mb\x1b[0m\n\x1b[31mc\x1b[0m"), "a\n[highlighted] b\nc"
        )


if __name__ == "__main__":
    unittest.main()
