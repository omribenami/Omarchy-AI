"""The screen lane (execution/screen_jev.py) on made-up pictures."""

import unittest
from unittest.mock import Mock, patch

from PIL import Image

import no_live_desktop  # noqa: F401  (no test runs a real desktop command)
from omarchy_ai.core.jev import JevError
from omarchy_ai.execution import screen_jev as sj

MONITOR = {"name": "TEST-1", "rect": (100, 50, 400, 300)}


def shot(color="white", window="0x1", mark=None):
    image = Image.new("RGB", (800, 600), color)
    if mark:
        image.paste("black", mark)
    return sj.Shot(image, MONITOR, window, "Notes")


def box(left, right, top, bottom):
    return {"box": {"left": left, "right": right, "top": top, "bottom": bottom}}


class Client:
    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []

    def decide_response(self, parts, questions, **_):
        self.asked.append(questions)
        return {"answers": self.answers.pop(0)}


def look(seen=0.95, risky=0.05):
    return {
        "where": box(0.4, 0.6, 0.4, 0.6),
        "seen": {"probability": seen},
        "risky": {"probability": risky},
    }


def step(operation, met=0.1, **kwargs):
    return {
        **look(**kwargs),
        "operation": {"choice": operation, "probabilities": {operation: 0.95}},
        "goal_met": {"probability": met},
    }


CENTER = {"where": box(0.5, 0.5, 0.5, 0.5)}


class ScreenTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(sj, "blocked", return_value=None)
        self.blocked = p.start()
        self.addCleanup(p.stop)
        self.pressed = False

    def take(self, monitor=None):
        return shot(mark=(0, 0, 300, 300)) if self.pressed else shot()

    def click(self, monitor, x, y, **_):
        self.pressed, self.at = True, (round(x), round(y))

    def press(self, *answers, **kwargs):
        eyes = sj.Eyes(Client(*answers), "m")
        return sj.press(
            "click save", eyes=eyes, take=self.take, click=self.click, **kwargs
        )

    def test_the_press_lands_in_layout_coordinates(self):
        self.assertIn("screen changed", self.press(look(), CENTER))
        # The middle of an 800x600 picture of a 400x300 output placed at 100,50.
        self.assertEqual(self.at, (300, 200))

    def test_what_is_absent_or_hard_to_undo_is_not_pressed(self):
        for answer in (look(seen=0.02), look(risky=0.9)):
            with self.assertRaises(sj.ScreenError):
                self.press(answer)
        self.assertFalse(self.pressed)

    def test_nothing_is_pressed_when_locked_cancelled_or_changed(self):
        with self.assertRaises(sj.ScreenError):
            self.press(look(), CENTER, allowed=lambda: False)
        shots = [shot(), shot(window="0x2")]
        with self.assertRaises(sj.ScreenError):
            sj.press(
                "click save",
                eyes=sj.Eyes(Client(look(), CENTER), "m"),
                take=lambda *_: shots.pop(0),
                click=self.click,
            )
        self.blocked.return_value = "The screen is locked."
        with self.assertRaises(sj.ScreenError):
            self.press()
        self.assertFalse(self.pressed)

    def test_what_moves_by_itself_is_not_the_effect_of_a_press(self):
        frames = iter(range(100_000))

        def take(monitor=None):  # a meter in the corner that never stops
            x = 20 * (next(frames) % 2)
            return shot(mark=(x, 0, x + 40, 40))

        eyes = sj.Eyes(Client(look(), CENTER), "m")
        with self.assertRaisesRegex(sj.ScreenError, "nothing visible changed"):
            sj.press("click save", eyes=eyes, take=take, click=self.click)

    def test_a_malformed_answer_presses_nothing(self):
        for bad in (
            {"where": {}, **{k: v for k, v in look().items() if k != "where"}},
            {},
        ):
            with self.assertRaises(JevError):
                self.press(bad)
        self.assertFalse(self.pressed)

    def test_a_goal_runs_until_the_screen_shows_it(self):
        mouse = Mock()
        mouse.click.side_effect = self.click
        eyes = sj.Eyes(Client(step("click"), CENTER, step("done", met=0.9)), "m")
        finished, _, steps = sj.run(
            "open save", [], lambda: False, eyes=eyes, take=self.take, mouse=mouse
        )
        self.assertTrue(finished)
        self.assertEqual([s["action"] for s in steps], ["screen_click"])

    def test_done_without_a_step_is_not_a_completion(self):
        eyes = sj.Eyes(Client(step("done", met=0.9)), "m")
        self.assertFalse(
            sj.run("x", [], lambda: False, eyes=eyes, take=self.take, mouse=Mock())[0]
        )

    def test_each_window_has_its_lane(self):
        self.assertEqual(sj.lane({"class": "foot"}), "terminal")
        self.assertEqual(sj.lane({"class": "org.gnome.Nautilus"}), "screen")
        with patch(
            "omarchy_ai.execution.browser_jev._dedicated_window",
            side_effect=[{"x": 1}, None],
        ):
            self.assertEqual(sj.lane({"class": "chromium-browser"}), "browser")
            self.assertEqual(sj.lane({"class": "chromium"}), "screen")


if __name__ == "__main__":
    unittest.main()
