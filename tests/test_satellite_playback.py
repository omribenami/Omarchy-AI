import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

import no_live_desktop  # noqa: F401 -- run alone too: no real notification, push or desktop command
from omarchy_ai.config import Config
from omarchy_ai.core import conversations
from omarchy_ai.execution import actions
from omarchy_ai.voice import satellite
from omarchy_ai.voice.satellite import NearGate, Satellite


class SayAloudInsideTheSpeakersOwnConversation(unittest.TestCase):
    """A speaker must not relay its own reply back into the active conversation."""

    def setUp(self):
        self.speaker = SimpleNamespace(_phase="talk", _talk_conversation="conv-1")
        patcher = patch.dict(satellite._running, {"10.0.0.5": self.speaker}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_open_conversation_on_that_speaker_is_recognised(self):
        self.assertTrue(satellite.speaking_here("10.0.0.5", "conv-1"))
        self.assertFalse(satellite.speaking_here("10.0.0.5", "conv-2"))
        self.assertFalse(satellite.speaking_here("10.0.0.5", ""))
        self.speaker._phase = "wake"
        self.assertFalse(satellite.speaking_here("10.0.0.5", "conv-1"))

    def test_say_aloud_there_tells_her_to_say_it_herself(self):
        token = conversations.CURRENT.set("conv-1")
        self.addCleanup(conversations.CURRENT.reset, token)
        with (
            patch.object(satellite, "display_speaker", return_value="10.0.0.5"),
            patch.object(satellite, "ask") as ask,
        ):
            result = actions.say_aloud({"message": "hello"})
        self.assertFalse(result.ok)
        self.assertIn("say the message yourself", result.message)
        ask.assert_not_called()

    def test_from_another_conversation_it_still_goes_to_the_speaker(self):
        token = conversations.CURRENT.set("phone-chat")
        self.addCleanup(conversations.CURRENT.reset, token)
        with (
            patch.object(satellite, "display_speaker", return_value="10.0.0.5"),
            patch.object(satellite, "reachable", return_value=True),
            patch.object(satellite, "ask", return_value=True) as ask,
        ):
            result = actions.say_aloud({"message": "dinner is ready"})
        self.assertTrue(result.ok)
        ask.assert_called_once()


class NearGatePassing(unittest.TestCase):
    def test_passing_is_this_frame_over_the_bar(self):
        gate = NearGate(100, 2.0, "test")
        frame = np.zeros(320, np.int16)
        gate.apply(frame, 150, False)
        self.assertTrue(gate.passing)
        gate.apply(frame, 50, False)
        self.assertFalse(gate.passing)
        gate.apply(frame, 150, True)  # while she speaks the bar is twice as high
        self.assertFalse(gate.passing)


class ButtonGateBar(unittest.TestCase):
    """A fixed threshold can miss quiet speech after a button press."""

    def make(self, levels):
        sat = Satellite(Config(satellite_near_gate=120.0))
        sat._two_channels = True
        now = time.monotonic()
        sat._near_levels.extend(
            (now - 0.02 * i, level) for i, level in enumerate(levels)
        )
        return sat

    def test_the_bar_follows_the_voice_before_the_press(self):
        gate = self.make([80.0] * 100)._near_gate(proactive=False)
        self.assertAlmostEqual(gate.bar, 32.0)
        self.assertIn("button", gate.origin)

    def test_never_above_the_bar_for_the_device_nor_under_the_floor(self):
        self.assertEqual(
            self.make([900.0] * 100)._near_gate(proactive=False).bar, 120.0
        )
        self.assertEqual(self.make([2.0] * 100)._near_gate(proactive=False).bar, 12.0)

    def test_old_levels_and_her_own_conversations_keep_the_fixed_bar(self):
        sat = Satellite(Config(satellite_near_gate=120.0))
        sat._two_channels = True
        sat._near_levels.append((time.monotonic() - 10, 5.0))
        self.assertEqual(sat._near_gate(proactive=False).bar, 120.0)
        self.assertEqual(self.make([5.0] * 100)._near_gate(proactive=True).bar, 120.0)


class DevicePlayback(unittest.IsolatedAsyncioTestCase):
    def make(self):
        sat = Satellite(Config())
        sat._client = MagicMock()
        sat._player = 7
        return sat

    async def test_an_interruption_stops_the_player_after_the_fetch_ends(self):
        from aioesphomeapi import MediaPlayerCommand

        sat = self.make()
        stream = MagicMock(closed=False, timing={"fetched": 1.0})
        stream.fetch_done = asyncio.Event()
        sat._stream = stream
        self.assertTrue(sat._cut())
        stream.stop.assert_called_once()
        await asyncio.sleep(0.05)
        sat._client.media_player_command.assert_not_called()  # the device still reads the stream
        stream.fetch_done.set()
        await sat._stopping
        sat._client.media_player_command.assert_called_once_with(
            7, command=MediaPlayerCommand.STOP, announcement=True
        )
        self.assertLess(sat._spoke_until - time.monotonic(), 0.5)

    async def test_a_fetch_that_never_ends_is_not_stopped_under_it(self):
        sat = self.make()
        stream = MagicMock(closed=False, timing={"fetched": 1.0})
        stream.fetch_done = asyncio.Event()
        sat._stream = stream
        sat._cut()
        await sat._stopping
        sat._client.media_player_command.assert_not_called()

    async def test_a_reply_sent_in_full_is_stopped_while_the_device_still_plays_it(
        self,
    ):
        from aioesphomeapi import MediaPlayerCommand

        sat = self.make()
        sat._stream = None
        sat._device_playing = True
        self.assertTrue(sat._cut())
        await sat._stopping
        sat._client.media_player_command.assert_called_once_with(
            7, command=MediaPlayerCommand.STOP, announcement=True
        )

    async def test_one_stop_for_two_interruptions_in_a_row(self):
        sat = self.make()
        sat._device_playing = True
        sat._cut()
        sat._cut()
        await sat._stopping
        self.assertEqual(sat._client.media_player_command.call_count, 1)

    def test_nothing_to_stop(self):
        sat = self.make()
        sat._stream = None
        self.assertFalse(sat._cut())
        sat._client.media_player_command.assert_not_called()

    def test_her_speech_ends_when_the_device_says_it_stopped(self):
        from aioesphomeapi import MediaPlayerEntityState, MediaPlayerState

        sat = self.make()
        sat._adapter = SimpleNamespace(_playback_until=time.monotonic() + 5)
        sat._spoke_until = time.monotonic() + 5
        sat._on_state(MediaPlayerEntityState(key=7, state=MediaPlayerState.ANNOUNCING))
        self.assertTrue(sat._device_playing)
        sat._on_state(MediaPlayerEntityState(key=7, state=MediaPlayerState.IDLE))
        self.assertFalse(sat._device_playing)
        self.assertLessEqual(sat._spoke_until, time.monotonic())
        self.assertLessEqual(sat._adapter._playback_until, time.monotonic())

    def test_a_still_open_reply_keeps_its_estimate(self):
        from aioesphomeapi import MediaPlayerEntityState, MediaPlayerState

        sat = self.make()
        sat._stream = MagicMock(closed=False, timing={})
        later = time.monotonic() + 5
        sat._spoke_until = later
        sat._on_state(MediaPlayerEntityState(key=7, state=MediaPlayerState.ANNOUNCING))
        sat._on_state(MediaPlayerEntityState(key=7, state=MediaPlayerState.IDLE))
        self.assertEqual(sat._spoke_until, later)  # more of her speech is still coming


if __name__ == "__main__":
    unittest.main()


class FakeVad:
    """The speech detector's answer is whatever the test says it hears."""

    def __init__(self):
        self.prob = 0.0

    def predict(self, samples, frame_size=480):
        return self.prob

    def reset_states(self):
        pass


class AdaptiveGateTests(unittest.TestCase):
    FRAME = np.full(320, 1000, np.int16)

    def make(self, bar=100.0):
        self.vad = FakeVad()
        return satellite.AdaptiveGate(
            bar, 2.0, "test", floor=12.0, cap=120.0, share=0.4, vad=self.vad
        )

    def feed(self, gate, level, frames, speech=False, speaking=False):
        self.vad.prob = 0.9 if speech else 0.0
        sent = []
        for _ in range(frames):
            sent += gate.apply(self.FRAME.copy(), level, speaking)
        return sum(int(np.any(f)) for f in sent)

    def quiet_room(self, gate):
        self.feed(gate, 2.0, 60)

    def test_quiet_speech_in_the_users_turn_opens_from_where_it_began(self):
        gate = self.make()
        self.quiet_room(gate)
        heard = self.feed(gate, 30.0, 40, speech=True)  # well under the bar of 100
        self.assertEqual(gate.rescued, 1)
        self.assertGreaterEqual(
            heard, 40
        )  # every frame (and the pre-roll), the first ones sent late
        self.assertLess(gate.bar, 30.0)

    def test_the_bar_follows_the_user_who_walks_away(self):
        gate = self.make(bar=60.0)
        for level in (150.0, 90.0, 50.0, 30.0):
            self.feed(gate, 5.0, 100, speaking=True)  # her answer
            self.quiet_room(gate)
            heard = self.feed(gate, level, 60, speech=True)
            self.feed(gate, 2.0, 40)
            self.assertGreaterEqual(heard, 45, level)
        self.assertLess(gate.bar, 20.0)

    def test_outside_the_users_turn_quiet_speech_stays_out_and_teaches_nothing(self):
        gate = self.make()
        self.feed(
            gate, 2.0, gate.EXPECT_FRAMES + 10
        )  # long after the start, she has not spoken
        self.assertEqual(self.feed(gate, 30.0, 60, speech=True), 0)
        self.feed(gate, 150.0, 60, speech=True)  # loud room talk passes the bar
        self.feed(gate, 2.0, 40)
        self.assertEqual(gate.bar, 100.0)

    def test_her_own_voice_never_opens_it(self):
        gate = self.make()
        self.quiet_room(gate)
        self.assertEqual(self.feed(gate, 60.0, 100, speech=True, speaking=True), 0)
        self.assertEqual(gate.rescued, 0)

    def test_over_her_the_learned_bar_is_not_used(self):
        gate = self.make()
        self.quiet_room(gate)
        self.feed(gate, 30.0, 40, speech=True)
        self.feed(gate, 2.0, 40)
        self.assertLess(gate.bar, 20.0)
        self.FRAME = np.full(
            320, 3000, np.int16
        )  # loud on the first channel: her echo got past it
        self.assertEqual(self.feed(gate, 60.0, 100, speech=True, speaking=True), 0)
        self.assertGreater(
            self.feed(gate, 300.0, 20, speech=True, speaking=True), 0
        )  # the user over her

    def test_noise_without_speech_stays_out(self):
        gate = self.make()
        self.quiet_room(gate)
        self.assertEqual(self.feed(gate, 60.0, 60), 0)

    def test_never_under_the_floor_nor_over_the_cap(self):
        gate = self.make()
        self.quiet_room(gate)
        self.feed(gate, 14.0, 60, speech=True)
        self.assertGreaterEqual(gate.bar, 12.0)
        gate.voice = 10000.0
        gate._set_bar("test")
        self.assertEqual(gate.bar, 120.0)

    def test_the_switch_picks_the_gate(self):
        sat = Satellite(Config(satellite_near_gate=120.0))
        sat._two_channels = True
        self.assertIs(type(sat._near_gate(proactive=True)), NearGate)
        sat = Satellite(Config(satellite_near_gate=120.0, satellite_adaptive_gate=True))
        sat._two_channels = True
        with patch("openwakeword.vad.VAD", FakeVad):
            self.assertIsInstance(
                sat._near_gate(proactive=True), satellite.AdaptiveGate
            )
