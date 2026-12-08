import unittest

import numpy as np

import no_live_desktop  # noqa: F401 -- run alone too: no real notification, push or desktop command
from omarchy_ai.voice.satellite import TalkGain, level_summary


class LevelSummaryTests(unittest.TestCase):
    def test_room_and_speech_show_in_the_percentiles(self):
        # A quiet room for most of a conversation, speech for a tenth of it.
        levels = [20.0] * 900 + [260.0] * 90 + [420.0] * 10
        summary = level_summary(levels, 120.0, 300.0)
        self.assertIn("frames=1000", summary)
        self.assertIn("p50=20", summary)
        self.assertIn("p95=260", summary)
        self.assertIn("p99=420", summary)
        self.assertIn("max=420", summary)
        self.assertIn("at_or_above_voice_rms(120)=10.0%", summary)
        self.assertIn("at_or_above_speech_rms(300)=1.0%", summary)

    def test_voice_level_defaults_to_the_speech_level(self):
        self.assertIn("at_or_above_voice_rms(300)=50.0%", level_summary([100.0, 400.0], None, 300.0))

    def test_no_frames(self):
        self.assertEqual(level_summary([], 120.0, 300.0), "frames=0")


def _rms(samples) -> float:
    values = samples.astype(np.float32)
    return float(np.sqrt(np.mean(values * values)))


class TalkGainTests(unittest.TestCase):
    def setUp(self):
        self.random = np.random.default_rng(7)

    def room(self, rms: float = 2.0):
        return np.clip(self.random.normal(0, rms, 320), -32768, 32767).astype(np.int16)

    def speech(self, rms: float):
        return (np.sin(np.arange(320) * 2 * np.pi * 200 / 16000) * rms * 2 ** 0.5).astype(np.int16)

    def run_frames(self, gain, frames, echo=False):
        return [_rms(gain.apply(frame, echo)) for frame in frames]

    def test_speech_from_across_the_room_arrives_like_speech_beside_the_device(self):
        gain = TalkGain(16.0)
        self.run_frames(gain, [self.room() for _ in range(100)])
        heard = self.run_frames(gain, [self.speech(40) for _ in range(50)])
        self.assertTrue(400 <= heard[-1] <= 900, heard[-1])
        self.assertGreater(heard[10], 150)  # and within the first words, not after a sentence

    def test_speech_beside_the_device_is_left_as_it_is(self):
        gain = TalkGain(16.0)
        self.run_frames(gain, [self.room() for _ in range(100)])
        heard = self.run_frames(gain, [self.speech(600) for _ in range(50)])
        self.assertTrue(480 <= heard[-1] <= 720, heard[-1])

    def test_a_quiet_room_stays_quiet(self):
        gain = TalkGain(16.0)
        self.assertLess(max(self.run_frames(gain, [self.room() for _ in range(250)])), 40)

    def test_the_room_between_far_words_stays_under_the_voice_level(self):
        gain = TalkGain(16.0)
        self.run_frames(gain, [self.room() for _ in range(100)])
        self.run_frames(gain, [self.speech(40) for _ in range(50)])
        self.assertLess(max(self.run_frames(gain, [self.room() for _ in range(100)])), 120)

    def test_a_loud_steady_room_is_not_amplified(self):
        gain = TalkGain(16.0)
        frames = [self.room(700) for _ in range(250)]
        heard = self.run_frames(gain, frames)
        self.assertLess(heard[-1], 1.05 * _rms(frames[-1]))

    def test_her_own_voice_is_raised_little_and_teaches_nothing(self):
        gain = TalkGain(16.0)
        self.run_frames(gain, [self.room() for _ in range(100)])
        self.run_frames(gain, [self.speech(40) for _ in range(50)])
        echoed = self.run_frames(gain, [self.speech(20) for _ in range(200)], echo=True)
        self.assertLessEqual(max(echoed[1:]), 4.05 * 20)  # the first frame ramps down
        heard = self.run_frames(gain, [self.speech(40) for _ in range(30)])
        self.assertTrue(400 <= heard[-1] <= 900, heard[-1])

    def test_one_bang_does_not_hold_the_gain_down(self):
        gain = TalkGain(16.0)
        self.run_frames(gain, [self.room() for _ in range(100)])
        self.run_frames(gain, [self.speech(40) for _ in range(50)])
        self.run_frames(gain, [self.speech(5000) for _ in range(3)])
        heard = self.run_frames(gain, [self.speech(40) for _ in range(30)])
        self.assertGreater(heard[-1], 400)

    def test_off(self):
        frame = self.speech(40)
        self.assertIs(TalkGain(1.0).apply(frame, False), frame)

    def test_loud_speech_does_not_clip(self):
        gain = TalkGain(16.0)
        self.run_frames(gain, [self.room() for _ in range(100)])
        for _ in range(50):
            out = gain.apply(self.speech(3000), False)
            self.assertLess(int(np.max(np.abs(out.astype(np.int32)))), 32767)

    def test_summary(self):
        gain = TalkGain(16.0)
        self.assertEqual(gain.summary(), "frames=0")
        self.run_frames(gain, [self.room() for _ in range(100)] + [self.speech(40) for _ in range(50)])
        self.assertRegex(gain.summary(), r"frames=150 raw p50=\d+ p90=\d+ p99=\d+ max=\d+ gain p50=[\d.]+ max=[\d.]+")


if __name__ == "__main__":
    unittest.main()
