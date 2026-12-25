"""The wake word keeps up with the microphone on a busy machine."""

import unittest
from unittest.mock import patch

import numpy as np

import no_live_desktop  # noqa: F401
from omarchy_ai.config import Config
from omarchy_ai.voice import satellite as satellite_module
from omarchy_ai.voice import wake_process


class Model:
    def __init__(self):
        self.models = {"omachy": None}
        self.calls = 0
        self.resets = 0

    def predict(self, samples):
        self.calls += 1
        return {"omachy": 0.0}

    def reset(self):
        self.resets += 1


class BehindTests(unittest.TestCase):
    def setUp(self):
        self.satellite = satellite_module.Satellite(Config())
        self.addCleanup(self.satellite._pool.shutdown)
        self.addCleanup(self.satellite._scorers.shutdown)
        self.satellite._model = Model()
        self.satellite._clean_model = Model()
        self.shift = Model()
        self.satellite._shift_models = [("shift40", 0.5, self.shift)]
        quiet = patch.object(satellite_module.priority, "in_call", return_value=False)
        quiet.start()
        self.addCleanup(quiet.stop)
        self.frame = (bytes(satellite_module.WAKE_FRAME_BYTES),) * 2

    def test_every_channel_is_scored(self):
        self.satellite._predict(self.frame)
        scores = self.satellite._predict(self.frame)
        self.assertEqual(set(scores), {"raw", "shift40", "clean"})

    def test_the_extra_cuts_wait_until_it_has_caught_up(self):
        for _ in range(2):
            self.satellite._predict(self.frame)
        for _ in range(satellite_module.WAKE_BEHIND_FRAMES):
            self.satellite._wake_frames.put_nowait(self.frame)
        with self.assertLogs(satellite_module.log, "WARNING"):
            self.assertEqual(set(self.satellite._predict(self.frame)), {"raw", "clean"})
        self.satellite._wake_frames.get_nowait()
        self.assertNotIn("shift40", self.satellite._predict(self.frame))
        while not self.satellite._wake_frames.empty():
            self.satellite._wake_frames.get_nowait()
        self.satellite._predict(self.frame)
        self.assertIn("shift40", self.satellite._predict(self.frame))
        self.assertEqual(self.shift.resets, 1)


class LoadTests(unittest.TestCase):
    def test_the_short_buffer_scores_the_same(self):
        import openwakeword
        from openwakeword.model import Model as Whole

        path = [p for p in openwakeword.get_pretrained_model_paths() if "alexa" in p]
        path = [p for p in path if p.endswith(".onnx")] or path
        try:
            whole = Whole(wakeword_model_paths=path)
        except Exception as error:  # noqa: BLE001 -- the bundled models are a download
            self.skipTest(f"no bundled model: {error}")
        short = wake_process._load(path)
        noise = np.random.default_rng(1).integers(
            -9000, 9000, (30, 1280), dtype=np.int16
        )
        for frame in noise:
            self.assertEqual(whole.predict(frame), short.predict(frame))
        self.assertTrue(
            np.array_equal(
                whole.preprocessor.feature_buffer, short.preprocessor.feature_buffer
            )
        )
