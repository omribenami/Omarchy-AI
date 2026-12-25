"""Early actions: what runs while the user is still talking (voice/early.py)."""

import asyncio
import time
import unittest
from unittest.mock import patch

import no_live_desktop  # noqa: F401  (no test runs a real desktop command)
from omarchy_ai.config import Config
from omarchy_ai.execution.actions import ActionResult
from omarchy_ai.voice import early
from omarchy_ai.voice.gemini_live import GeminiLiveSession


def partial(text):
    return {"type": "transcript-partial", "text": text}


def delta(text):
    return {"type": "transcript-delta", "delta": text}


class FakeJev:
    def __init__(self, key, p=0.95, settled=0.95, moved_on=0.05, lookup=0.02):
        self.answers = {
            "command": {"choice": key, "p": p},
            "settled": {"p": settled},
            "moved_on": {"p": moved_on},
            "unfinished": {"p": 0.03},
            "lookup": {"p": lookup},
        }

    def ask(self, state, questions, **_):
        self.state = state
        return self.answers


class TranscriptTests(unittest.TestCase):
    def test_a_partial_is_the_tail_after_the_confirmed_words(self):
        # The recognizer's own order (probe 2026-12-23).
        t = early.Transcript()
        t.update(partial("Switch to Workspace 4, then"))
        t.update(delta("Switch"))
        t.update(partial(" to Workspace 4, then make"))
        self.assertEqual(t.text, "Switch to Workspace 4, then make")

    def test_case_and_punctuation_are_no_change(self):
        t = early.Transcript()
        self.assertTrue(t.update(partial("Switch to workspace 4")))
        self.assertFalse(t.update(partial("Switch to Workspace 4.")))

    def test_a_revised_number_does_not_stand(self):
        self.assertTrue(early.still_said("to workspace 1", "To workspace 1, then"))
        self.assertFalse(early.still_said("to workspace 1", "to workspace 10"))


class JudgeTests(unittest.TestCase):
    def test_a_workspace_is_ready_at_once_and_volume_waits(self):
        d = early.judge("go to workspace 4", [], [], jev=FakeJev("workspace_4"))
        self.assertEqual(
            (d.tool, d.args, d.ready), ("workspace_switch", {"number": 4}, True)
        )
        self.assertFalse(
            early.judge("volume up", [], [], jev=FakeJev("volume_up")).ready
        )
        self.assertTrue(
            early.judge(
                "volume up and", [], [], jev=FakeJev("volume_up", moved_on=0.9)
            ).ready
        )

    def test_unsure_or_unfinished_words_do_nothing(self):
        for jev in (
            FakeJev("other"),
            FakeJev("workspace_4", p=0.6),
            FakeJev("workspace_4", settled=0.4),
        ):
            self.assertIsNone(early.judge("go to workspace 4", [], [], jev=jev))


LAMP = {
    "name": "Desk lamp (Study)",
    "actions": {"off": ("a_tool", {"id": "lamp", "to": "off"})},
}


class DeviceTests(unittest.TestCase):
    def judge(
        self, action="off", p=0.9, device="0", desktop=False, unfinished=0.05, **kwargs
    ):
        jev = FakeJev("other", **kwargs)
        jev.answers |= {
            "device_action": {"choice": action, "p": p},
            "device": {"choice": device, "p": 0.95},
            "unfinished": {"p": unfinished},
        }
        return early.judge(
            "turn off the desk lamp", [], [], devices=[LAMP], desktop=desktop, jev=jev
        )

    def test_a_named_device_waits_until_the_user_goes_on(self):
        d = self.judge()
        self.assertEqual(
            (d.tool, d.args, d.ready), ("a_tool", {"id": "lamp", "to": "off"}, False)
        )
        self.assertTrue(self.judge(moved_on=0.9).ready)

    def test_only_a_listed_action_on_one_clear_device(self):
        for case in (
            {"action": "on"},
            {"action": "other"},
            {"device": "none"},
            {"p": 0.5},
            {"settled": 0.7},
            {"unfinished": 0.9},
        ):
            self.assertIsNone(self.judge(**case))

    def test_a_clear_desktop_command_and_a_device_together_do_nothing(self):
        jev = FakeJev("media_play_pause")
        jev.answers |= {
            "device_action": {"choice": "off", "p": 0.9},
            "device": {"choice": "0", "p": 0.9},
            "unfinished": {"p": 0.0},
        }
        self.assertIsNone(
            early.judge("pause the lamp", [], [], devices=[LAMP], jev=jev)
        )


WINDOWS = [
    {"address": "0xa", "class": "chromium", "title": "Mail"},
    {"address": "0xb", "class": "foot", "title": "~"},
]


class CloseAndUnlockTests(unittest.TestCase):
    def judged(
        self, key, window="none", unfinished=0.03, unlock=None, later=0.05, **scores
    ):
        locked = unlock is not None
        jev = FakeJev(key, **scores)
        jev.answers["window"] = {"choice": window, "p": 0.95}
        jev.answers["unfinished"] = {"p": unfinished}
        jev.answers["unlock"] = {"p": unlock or 0.0}
        jev.answers["unlock_later"] = {"p": later}
        return early.judge(
            "do it now",
            [],
            [] if locked else WINDOWS,
            desktop=not locked,
            screen=not locked,
            unlock=locked,
            jev=jev,
        )

    def test_closing_needs_a_named_window_and_waits_for_a_pause(self):
        named = self.judged("close", "0", p=0.8)
        self.assertEqual(
            (named.tool, named.args, named.address), ("close_window", {}, "0xa")
        )
        self.assertFalse(named.ready)
        self.assertIsNone(self.judged("close", "unnamed"))
        self.assertIsNone(self.judged("close", "0", p=0.62))
        self.assertIsNone(self.judged("close", "0", settled=0.52))

    def test_showing_a_named_window_does_not_wait(self):
        self.assertTrue(self.judged("focus", "1", p=0.57).ready)
        self.assertFalse(self.judged("focus", "1", unfinished=0.5).ready)
        self.assertIsNone(self.judged("focus", "1", p=0.57, settled=0.6))
        self.assertIsNone(self.judged("focus", "unnamed"))

    def test_a_locked_screen_can_be_unlocked(self):
        unlocked = self.judged("other", unlock=0.95)
        self.assertEqual((unlocked.tool, unlocked.ready), ("unlock_screen", False))
        self.assertIsNone(self.judged("other", unlock=0.3))
        self.assertIsNone(self.judged("other", unlock=0.8, later=0.9))

    def test_the_recognizer_is_told_the_language(self):
        options = early.language_options
        self.assertEqual(
            options("google/x", ["he", "en"], "he"),
            {"google": {"languageCodes": ["he", "en"]}},
        )
        self.assertEqual(
            options("microsoft/x", ["he", "en"], "he"), {"azure": {"language": "he"}}
        )
        self.assertEqual(options("microsoft/x", ["he", "en"], "en"), {})


class EarTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = GeminiLiveSession(Config())
        self.ear = self.session._ear
        self.ran = []

        async def tool(name, args, execute, *_, **__):
            self.ran.append((name, args))
            return ActionResult(True, "done")

        self.session._tool = tool
        for target, value in (
            ("_around", lambda: (self.usable, [], self.devices)),
            ("judge", lambda heard, done, windows, **_: self.decide(heard, done)),
        ):
            p = patch.object(early, target, value)
            p.start()
            self.addCleanup(p.stop)
        self.usable, self.devices = True, []

    def decision(self, heard, key="workspace_4", ready=True):
        tool, args, _ = early.jev_fast.ACTIONS[key]
        return early.Decision(key, tool, dict(args), heard, {}, ready)

    async def hear(self, *events):
        for event in events:
            self.ear._on_event(event)
            await self.ear._step()

    async def test_two_instructions_run_in_order_before_the_end(self):
        def decide(heard, done):
            if not done and "4" in heard:
                return self.decision(heard)
            if len(done) == 1 and "full screen" in heard:
                return self.decision(heard, "fullscreen")

        self.decide = decide
        await self.hear(
            partial("Switch to"),
            partial("Switch to workspace 4"),
            partial("Switch to workspace 4, then make it"),
            partial("Switch to workspace 4, then make it full screen, and tell me"),
        )
        self.assertEqual(
            [name for name, _ in self.ran],
            ["workspace_switch", "window_fullscreen_toggle"],
        )

    async def test_words_that_changed_while_jev_thought_do_not_run(self):
        def decide(heard, done):
            self.ear.request.transcript.update(partial("Switch to workspace 10"))
            return self.decision(heard, "workspace_1")

        self.decide = decide
        await self.hear(partial("Switch to workspace 1"))
        self.assertEqual(self.ran, [])

    async def test_an_open_ended_command_waits_for_a_pause(self):
        self.decide = lambda heard, done: (
            None if done else self.decision(heard, "volume_up", ready=False)
        )
        await self.hear(partial("Turn the volume up"))
        self.assertEqual(self.ran, [])
        self.ear.request.grown_at -= early.QUIET_SECONDS
        await self.ear._step()
        self.assertEqual(self.ran, [("volume_up", {})])

    async def test_nothing_runs_on_a_locked_screen_or_from_her_own_voice(self):
        self.decide = lambda heard, done: self.decision(heard)
        self.usable = False
        await self.hear(partial("Switch to workspace 4"))
        self.usable, self.ear._desktop = True, None
        self.session._playback_until = time.monotonic() + 5
        await self.hear(partial("Switch to workspace 4 now please"))
        self.assertEqual(self.ran, [])

    async def test_devices_work_while_the_screen_is_locked(self):
        self.usable, self.devices = False, [LAMP]
        self.decide = lambda heard, done: (
            None
            if done
            else early.Decision(
                "device:off:x", "a_tool", {"id": "lamp"}, heard, {}, True, "Lamp: off"
            )
        )
        await self.hear(partial("Turn off the lamp and"))
        self.assertEqual(self.ran, [("a_tool", {"id": "lamp"})])
        self.assertEqual(self.ear.request.acts[0].label, "Lamp: off")

    async def test_gemini_and_the_fast_path_do_not_repeat_it(self):
        self.decide = lambda heard, done: (
            None if done else self.decision(heard, "volume_up")
        )
        await self.hear(partial("Volume up"))
        self.assertTrue(self.ear.did("volume_up", {}))
        self.assertTrue(self.session._jev_already_named("volume_up", {})["ok"])
        # One act answers one call: a second one is a new wish.
        self.assertIsNone(self.session._jev_already_named("volume_up", {}))
        self.assertEqual(
            self.ear.brief("desktop_task", {"goal": "x"})["already_done"],
            ["Turn the output volume up."],
        )

    async def test_more_words_can_withdraw_a_waiting_command(self):
        self.decide = lambda heard, done: (
            None if "door" in heard else self.decision(heard, "volume_up", ready=False)
        )
        await self.hear(partial("Unlock it"), partial("Unlock it at the door"))
        self.ear.request.grown_at -= early.QUIET_SECONDS
        await self.ear._step()
        self.assertEqual(self.ran, [])

    async def test_rewriting_the_same_words_is_not_speaking(self):
        self.decide = lambda heard, done: (
            None if done else self.decision(heard, "volume_up", ready=False)
        )
        await self.hear(partial("Turn the volume up"))
        self.ear.request.grown_at -= early.QUIET_SECONDS
        said = self.ear.request.grown_at
        await self.hear(partial("Turn the vol"), partial("Turn the volume up."))
        self.assertEqual(self.ear.request.grown_at, said)
        await self.ear._step()
        self.assertEqual(self.ran, [("volume_up", {})])

    async def test_a_window_is_shown_once_for_one_request(self):
        self.decide = lambda heard, done: early.Decision(
            "focus", "focus_window", {"target": "0xa"}, heard, {}, True, address="0xa"
        )
        await self.hear(
            partial("Open the browser"),
            partial("Open the browser and then"),
            partial("Open the browser and then close"),
        )
        self.assertEqual(self.ran, [("focus_window", {"target": "0xa"})])

    async def test_one_order_never_closes_two_windows(self):
        self.decide = lambda heard, done: (
            None
            if done
            else early.Decision("close", "close_window", {}, heard, {}, True)
        )
        await self.hear(partial("Close it"))
        self.assertEqual(self.ran, [("close_window", {})])
        for tool, args in (
            ("close_window", {}),
            ("press_key", {"key": "w", "modifiers": ["ctrl"]}),
            ("press_key", {"key": "F4", "modifiers": ["alt"]}),
        ):
            self.assertTrue(self.session._jev_already_named(tool, args)["ok"], tool)
        self.assertIsNone(self.session._jev_already_named("press_key", {"key": "w"}))

    async def search(self, query, same):
        from omarchy_ai.execution import web_search

        asked = []

        def search(args):
            asked.append(args["query"])
            return ActionResult(True, "Portland won 110-98.")

        self.decide = lambda heard, done: early.Decision(
            "lookup", "web_search", {}, heard, {}, False
        )
        with (
            patch.object(web_search, "web_search", search),
            patch.object(early, "Jev") as jev,
        ):
            jev.return_value.ask.return_value = {"same": {"p": same}}
            await self.hear(partial("Did Portland win today"))
            self.assertEqual(asked, [])
            self.ear.request.grown_at -= early.QUIET_SECONDS
            await self.ear._step()
            found = await asyncio.to_thread(self.ear.searched, {"query": query})
        self.assertEqual(asked, ["Did Portland win today"])
        self.assertEqual(self.ran, [])
        return found

    async def test_a_search_starts_at_the_pause_and_geminis_call_collects_it(self):
        found = await self.search("Portland Trail Blazers result today", 0.95)
        self.assertEqual(found.message, "Portland won 110-98.")
        self.assertIsNone(self.ear.searched({"query": "again"}))

    async def test_a_search_for_something_else_is_not_used(self):
        self.assertIsNone(await self.search("Poland election result", 0.1))

    async def test_only_the_paired_phone_unlocks_early(self):
        self.usable = False
        self.decide = lambda heard, done: (
            None
            if done
            else early.Decision("unlock", "unlock_screen", {}, heard, {}, True)
        )
        await self.hear(partial("Unlock the screen"))
        self.assertEqual(self.ran, [])
        self.session.from_paired_phone = True
        await self.hear(partial("Unlock the screen please"))
        self.assertEqual(self.ran, [("unlock_screen", {})])

    async def test_the_language_follows_the_users_latest_words(self):
        self.session.config.user_languages = ["Hebrew", "English"]
        said = []
        self.session._user_turns = lambda: (said, None)
        self.assertEqual(self.ear._language(), "he")
        said.append("switch to workspace four")
        self.assertEqual(self.ear._language(), "en")
        said.append("תסגרי אותו")
        self.assertEqual(self.ear._language(), "he")

    async def test_words_after_a_pause_are_a_new_request(self):
        self.decide = lambda heard, done: None if done else self.decision(heard)
        await self.hear(partial("Switch to workspace 4"))
        self.ear.request.changed_at -= early.UTTERANCE_GAP + 1
        await self.hear(partial("Switch to workspace 4. Go to workspace 4"))
        self.assertEqual(self.ear.request.heard, "Go to workspace 4")
        self.assertEqual(len(self.ran), 2)

    async def test_a_dead_recognizer_never_ends_the_conversation(self):
        calls = []

        async def fail(config, model, frames, on_event, options):
            calls.append(model)
            raise ConnectionError("no")

        async def soon(_):
            await real_sleep(0)

        real_sleep = asyncio.sleep
        with (
            patch.object(early, "recognize", fail),
            patch.object(early.asyncio, "sleep", soon),
        ):
            worker = asyncio.create_task(self.ear.run())
            for _ in range(60):
                await real_sleep(0.005)
            self.assertFalse(worker.done())
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        config = Config()
        self.assertEqual(calls, [config.early_model, config.early_fallback_model] * 2)

    async def test_the_microphone_reaches_the_ear_as_gemini_hears_it(self):
        self.ear._frames = asyncio.Queue(2)
        for frame in (b"\x01\x00" * 320, b"\x02\x00" * 320, b"\x03\x00" * 320):
            self.session._gate(frame, 900.0, time.monotonic())
        self.assertEqual(
            self.ear._frames.get_nowait(), b"\x02\x00" * 320
        )  # the oldest is dropped


if __name__ == "__main__":
    unittest.main()
