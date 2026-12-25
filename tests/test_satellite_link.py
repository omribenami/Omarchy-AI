"""The voice satellite's link (voice/satellite.py): the device is pinged
while connected, a deaf device is asked again less and less often, a device
that keeps dropping is not a warning a minute, a state command that dies is
restarted with backoff, and a reply fetch always ends. Fakes and local
processes only: no network, no device."""

import asyncio
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from omarchy_ai.config import Config
from omarchy_ai.voice import satellite as satellite_module
from omarchy_ai.voice.satellite import Satellite


def make(**overrides):
    satellite = Satellite(
        Config(
            provider="gemini",
            jev_fast_path=False,
            satellite_host="speaker.test",
            **overrides,
        )
    )
    satellite._event = lambda *a, **k: None
    return satellite


class FakeWriter:
    def __init__(self):
        self.data = bytearray()
        self.closed = False

    def write(self, data):
        self.data.extend(data)

    async def drain(self):
        await asyncio.sleep(0)

    def close(self):
        self.closed = True


def request(path):
    reader = asyncio.StreamReader()
    reader.feed_data(f"GET {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
    reader.feed_eof()
    return reader


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class ReplyFetchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.satellite = make()
        self.stream = SimpleNamespace(
            chunks=asyncio.Queue(),
            cut=asyncio.Event(),
            seconds=1.0,
            delivered=False,
            path="/reply/a.mp3",
        )
        self.satellite._streams["/reply/a.mp3"] = self.stream

    def tearDown(self):
        self.satellite._pool.shutdown(wait=False)

    async def test_two_fetches_of_one_reply_both_end(self):
        writers = [FakeWriter(), FakeWriter()]
        with patch.object(satellite_module, "STREAM_LEAD_SECONDS", 1000):
            fetches = [
                asyncio.create_task(
                    self.satellite._serve_reply(request("/reply/a.mp3"), w)
                )
                for w in writers
            ]
            await asyncio.sleep(0.01)
            self.assertEqual(len(self.satellite._fetches), 2)  # held while they wait
            self.stream.chunks.put_nowait(b"mp3")
            self.stream.chunks.put_nowait(None)
            await asyncio.wait_for(asyncio.gather(*fetches), 2)
        self.assertEqual(self.satellite._fetches, set())
        for writer in writers:
            self.assertTrue(writer.closed)
            self.assertTrue(writer.data.endswith(b"0\r\n\r\n"))

    async def test_a_reply_sent_in_full_is_not_found_again(self):
        first, again = FakeWriter(), FakeWriter()
        self.stream.chunks.put_nowait(b"mp3")
        self.stream.chunks.put_nowait(None)
        with patch.object(satellite_module, "STREAM_LEAD_SECONDS", 1000):
            await asyncio.wait_for(
                self.satellite._serve_reply(request("/reply/a.mp3"), first), 2
            )
            await asyncio.wait_for(
                self.satellite._serve_reply(request("/reply/a.mp3"), again), 2
            )
        self.assertIn(b"mp3", first.data)
        self.assertTrue(again.data.startswith(b"HTTP/1.1 404"))

    async def test_a_reply_that_never_ends_still_ends_the_fetch(self):
        writer = FakeWriter()
        with (
            patch.object(satellite_module, "REPLY_IDLE_SECONDS", 0.05),
            self.assertLogs("omarchy_ai.voice.satellite", "INFO") as logged,
        ):
            await asyncio.wait_for(
                self.satellite._serve_reply(request("/reply/a.mp3"), writer), 2
            )
        self.assertTrue(writer.closed)
        self.assertEqual(self.satellite._fetches, set())
        self.assertIn("fetch ended early: TimeoutError", "\n".join(logged.output))

    async def test_stop_cancels_open_fetches(self):
        writer = FakeWriter()
        fetch = asyncio.create_task(
            self.satellite._serve_reply(request("/reply/a.mp3"), writer)
        )
        await asyncio.sleep(0.01)
        await self.satellite.stop()
        self.assertTrue(fetch.done())
        self.assertTrue(writer.closed)


class StreamWatchTests(unittest.IsolatedAsyncioTestCase):
    async def watch(self, ticks, heard=None):
        """Run _stream_watch for this many 10 s ticks of a fake clock; the
        times it re-subscribed. heard(now) -> True: audio arrived then."""
        satellite = make()
        clock = Clock()
        satellite._phase = "idle"
        satellite._unsubscribe = lambda: None
        satellite._subscribed = clock.now
        satellite._device_heard = clock.now
        subscribed = []
        done = asyncio.Event()
        count = 0

        def subscribe():
            satellite._subscribed = clock.now
            subscribed.append(clock.now)

        def tick():
            nonlocal count
            count += 1
            clock.now += 10
            if heard and heard(clock.now):
                satellite._device_heard = clock.now
            if count >= ticks:
                done.set()

        satellite._subscribe = subscribe
        satellite._keep_alive = tick
        with (
            patch.object(satellite_module, "KEEPALIVE_SECONDS", 0),
            patch.object(satellite_module, "time", clock),
        ):
            task = asyncio.create_task(satellite._stream_watch())
            await asyncio.wait_for(done.wait(), 5)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        satellite._pool.shutdown(wait=False)
        return [t - 1000.0 for t in subscribed]

    async def test_a_deaf_device_is_asked_less_and_less_often(self):
        with self.assertLogs("omarchy_ai.voice.satellite", "DEBUG") as logged:
            times = await self.watch(400)
        gaps = [b - a for a, b in zip(times, times[1:])]
        self.assertLessEqual(times[0], 50)
        self.assertEqual(gaps, sorted(gaps))  # never more often
        self.assertGreaterEqual(gaps[0], 60)
        self.assertLessEqual(max(gaps), satellite_module.STREAM_RETRY_MAX_SECONDS + 10)
        self.assertLess(len(times), 15)  # 4000 s: was 130 tries at 30 s
        warnings = [line for line in logged.output if line.startswith("WARNING")]
        self.assertLessEqual(
            len(warnings), 1 + 4000 // satellite_module.STREAM_RETRY_MAX_SECONDS
        )

    async def test_audio_resets_the_backoff(self):
        # Deaf for 1000 s, then streaming for 200 s, then deaf again.
        times = await self.watch(160, heard=lambda now: 1000 <= now - 1000 < 1200)
        after = [t for t in times if t > 1200]
        self.assertTrue(after)
        self.assertLessEqual(after[0] - 1200, 50)  # back to the short wait

    async def test_a_streaming_device_is_never_asked_again(self):
        times = await self.watch(100, heard=lambda now: True)
        self.assertEqual(times, [])


class KeepAliveTests(unittest.TestCase):
    def setUp(self):
        ping = patch.object(satellite_module, "PING_DEVICE", True)
        ping.start()
        self.addCleanup(ping.stop)

    def test_off_by_default_no_ping(self):
        self.addCleanup(patch.stopall)
        patch.object(satellite_module, "PING_DEVICE", False).start()
        satellite = make()
        sent = []
        satellite._client = SimpleNamespace(
            _connection=SimpleNamespace(send_message=sent.append)
        )
        satellite._keep_alive()
        satellite._pool.shutdown(wait=False)
        self.assertEqual(sent, [])

    def test_pings_the_device_over_the_connection(self):
        from aioesphomeapi.api_pb2 import PingRequest

        satellite = make()
        sent = []
        satellite._client = SimpleNamespace(
            _connection=SimpleNamespace(send_message=sent.append)
        )
        satellite._keep_alive()
        satellite._pool.shutdown(wait=False)
        self.assertEqual(len(sent), 1)
        self.assertIsInstance(sent[0], PingRequest)

    def test_no_connection_no_ping_and_errors_are_quiet(self):
        satellite = make()
        satellite._client = SimpleNamespace(_connection=None)
        satellite._keep_alive()

        def broken(message):
            raise ConnectionError("gone")

        satellite._client = SimpleNamespace(
            _connection=SimpleNamespace(send_message=broken)
        )
        satellite._keep_alive()
        satellite._pool.shutdown(wait=False)


class DisconnectLogTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_flapping_device_is_one_warning_with_a_count(self):
        satellite = make()
        clock = Clock()
        with (
            patch.object(satellite_module, "time", clock),
            self.assertLogs("omarchy_ai.voice.satellite", "DEBUG") as logged,
        ):
            for _ in range(10):
                satellite._connected_at = clock.now
                clock.now += 60
                await satellite._disconnected(False)
            clock.now += satellite_module.DROP_WARN_SECONDS
            await satellite._disconnected(False)
        satellite._pool.shutdown(wait=False)
        warnings = [line for line in logged.output if line.startswith("WARNING")]
        self.assertEqual(len(warnings), 2)
        self.assertIn(
            "speaker.test disconnected (expected=False) after 60s", warnings[0]
        )
        self.assertIn("9 more drop(s)", warnings[1])
        self.assertEqual(satellite._phase, "off")


class ConnectSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_setup_timeout_drops_the_link_instead_of_raising(self):
        """A device that times out on DeviceInfo after the handshake: the
        connect callback must not raise into ReconnectLogic's task (it left
        the link up and deaf); it drops the link so a reconnect follows."""
        from aioesphomeapi.core import TimeoutAPIError

        satellite = make()
        dropped = []

        async def device_info():
            raise TimeoutAPIError("Timeout waiting for DeviceInfoResponse after 10.0s")

        satellite._client = SimpleNamespace(
            device_info=device_info, force_disconnect=lambda: dropped.append(True)
        )
        with self.assertLogs("omarchy_ai.voice.satellite", "WARNING") as logged:
            await satellite._connected()
        satellite._pool.shutdown(wait=False)
        self.assertEqual(dropped, [True])
        self.assertIn(
            "setup after connecting failed (TimeoutAPIError", logged.output[0]
        )
        self.assertIsNone(satellite._unsubscribe)
        self.assertEqual(satellite._connected_at, 0.0)


class StopTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_device_stuck_mid_handshake_does_not_hold_up_the_stop(self):
        """systemd allows the whole daemon 2 s to stop on Omarchy: a device
        whose handshake (ReconnectLogic's lock) and disconnect request never
        finish is cut off after the grace instead."""
        satellite = make()
        hang = asyncio.Event()
        dropped = []

        def force_disconnect():
            dropped.append(True)
            hang.set()  # closing the socket ends the stuck handshake

        async def reconnect_stop():
            await hang.wait()

        async def disconnect():
            await asyncio.sleep(30)

        satellite._reconnect = SimpleNamespace(stop=reconnect_stop)
        satellite._client = SimpleNamespace(
            disconnect=disconnect, force_disconnect=force_disconnect
        )
        loop = asyncio.get_running_loop()
        started = loop.time()
        await satellite.stop()
        elapsed = loop.time() - started
        self.assertLess(elapsed, 3 * satellite_module.STOP_GRACE_SECONDS)
        self.assertEqual(dropped, [True, True])


class StartModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_wake_model_role_gets_its_own_model(self):
        """The models load together (startup time); each role still has its
        own one, so one's frames never run into another's state."""
        satellite = make(
            satellite_wake_channel=1,
            satellite_wake_phases=2,
            satellite_state_command="",
            custom_wake_model_paths=["word.onnx"],
        )
        built = []

        def model(**kwargs):
            built.append(SimpleNamespace(models={"word": None}, **kwargs))
            return built[-1]

        class Reconnect:
            def __init__(self, **kwargs):
                pass

            async def start(self):
                pass

        server = SimpleNamespace(close=lambda: None)

        async def start_server(*args):
            return server

        with (
            patch("openwakeword.model.Model", model),
            patch("aioesphomeapi.APIClient", lambda *a, **k: None),
            patch("aioesphomeapi.ReconnectLogic", Reconnect),
            patch.object(satellite_module.asyncio, "start_server", start_server),
        ):
            await satellite.start()
        for task in satellite._tasks:
            task.cancel()
        await asyncio.gather(*satellite._tasks, return_exceptions=True)
        satellite._pool.shutdown(wait=False)
        self.assertEqual(len(built), 3)
        self.assertEqual(
            len(
                {
                    id(satellite._model),
                    id(satellite._clean_model),
                    id(satellite._shift_models[0][2]),
                }
            ),
            3,
        )
        self.assertEqual(built[0].wakeword_model_paths, ["word.onnx"])

    def test_four_phases_score_the_first_channel_cut_20_40_and_60_ms_later(self):
        satellite = make()
        seen = {}

        def model(name):
            def predict(samples):
                seen[name] = samples.copy()
                return {"word": 0.0}

            return SimpleNamespace(predict=predict)

        satellite._model = model("raw")
        satellite._shift_models = [
            (f"shift{20 * k}", k / 4, model(f"shift{20 * k}")) for k in (1, 2, 3)
        ]
        first = np.arange(1280, dtype="<i2")
        second = np.arange(1280, 2560, dtype="<i2")
        satellite._predict((first.tobytes(), None))
        scores = satellite._predict((second.tobytes(), None))
        self.assertEqual(set(scores), {"raw", "shift20", "shift40", "shift60"})
        both = np.concatenate((first, second))
        for k in (1, 2, 3):
            np.testing.assert_array_equal(
                seen[f"shift{20 * k}"], both[320 * k : 320 * k + 1280]
            )
        satellite._pool.shutdown(wait=False)


class HookLoopTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_command_that_dies_at_start_backs_off_and_warns_twice(self):
        satellite = make(satellite_state_command="exit 3")
        starts = []
        real = asyncio.create_subprocess_shell

        async def counted(*args, **kwargs):
            starts.append(1)
            return await real(*args, **kwargs)

        with (
            patch.object(satellite_module, "HOOK_RETRY_SECONDS", 1 / 1024),
            patch.object(satellite_module, "HOOK_RETRY_MAX_SECONDS", 8 / 1024),
            patch("asyncio.create_subprocess_shell", counted),
            self.assertLogs("omarchy_ai.voice.satellite", "DEBUG") as logged,
        ):
            task = asyncio.create_task(satellite._hook_loop())
            while len(starts) < 8:
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        satellite._pool.shutdown(wait=False)
        warnings = [line for line in logged.output if line.startswith("WARNING")]
        self.assertEqual(
            len(warnings), 2
        )  # the first stop, and reaching the longest wait
        self.assertIn("exit status 3", warnings[0])
        self.assertIn("keeps stopping", warnings[1])

    async def test_a_working_command_gets_each_line(self):
        out = Path(tempfile.mkdtemp()) / "lines"
        satellite = make(satellite_state_command=f"cat > {out}")
        task = asyncio.create_task(satellite._hook_loop())
        satellite._tell({"state": "listening"})
        satellite._tell({"state": "idle"})
        for _ in range(200):
            if out.exists() and out.read_text().count("\n") >= 2:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        satellite._pool.shutdown(wait=False)
        self.assertEqual(
            out.read_text().splitlines(),
            [
                '{"state": "listening", "speaker": "speaker.test"}',
                '{"state": "idle", "speaker": "speaker.test"}',
            ],
        )

    def test_a_second_speaker_tells_the_first_ones_command_and_an_idle_one_is_not_told_idle_again(
        self,
    ):
        first, second = (
            make(satellite_state_command="true"),
            make(satellite_state_command="true"),
        )
        second.config.satellite_host = "speaker.two"
        second._hook_owner = first
        second._show("listening")
        second._show("idle")
        first._show("idle")  # a drop of an idle speaker: nothing for the display
        for satellite in (first, second):
            satellite._pool.shutdown(wait=False)
        lines = [
            first._hook_lines.get_nowait() for _ in range(first._hook_lines.qsize())
        ]
        self.assertEqual(
            lines,
            [
                {"state": "listening", "speaker": "speaker.two"},
                {"state": "idle", "speaker": "speaker.two"},
            ],
        )
        self.assertTrue(second._hook_lines.empty())


if __name__ == "__main__":
    logging.basicConfig()
    unittest.main()


class AnnounceTests(unittest.TestCase):
    def test_said_on_the_speaker_it_was_asked_on_else_the_first(self):
        said = []

        def speaker(host):
            loop = SimpleNamespace(
                is_closed=lambda: False,
                call_soon_threadsafe=lambda fn, entry: said.append(
                    (host, entry["title"])
                ),
            )
            return SimpleNamespace(
                _loop=loop,
                _phase="idle",
                _announce=None,
                config=Config(provider="gemini"),
            )

        with patch.dict(
            satellite_module._running,
            {"10.0.0.1": speaker("10.0.0.1"), "10.0.0.2": speaker("10.0.0.2")},
            clear=True,
        ):
            self.assertTrue(
                satellite_module.announce({"title": "Food", "speaker": "10.0.0.2"})
            )
            self.assertTrue(satellite_module.announce({"title": "Tea", "speaker": ""}))
            self.assertTrue(
                satellite_module.announce({"title": "Gone", "speaker": "10.0.0.9"})
            )
        self.assertEqual(
            said, [("10.0.0.2", "Food"), ("10.0.0.1", "Tea"), ("10.0.0.1", "Gone")]
        )


class CastSpeakerTests(unittest.IsolatedAsyncioTestCase):
    async def test_replies_go_to_the_cast_speaker_with_its_later_start_and_a_cut_stops_it(
        self,
    ):
        satellite = make()
        said = []
        satellite._cast = SimpleNamespace(
            play=lambda url: said.append(("play", url)),
            stop=lambda: said.append(("stop",)),
        )
        satellite._address = "http://10.0.0.9:8799"
        satellite._speak(bytes(4800))
        stream = satellite._stream
        self.assertEqual(said, [("play", "http://10.0.0.9:8799" + stream.path)])
        self.assertEqual(
            stream.start,
            satellite_module.PLAY_START_SECONDS + satellite_module.CAST_START_SECONDS,
        )
        self.assertEqual(stream.lead, satellite_module.CAST_LEAD_SECONDS)
        self.assertTrue(satellite._cut())
        self.assertEqual(said[-1], ("stop",))
        satellite._pool.shutdown(wait=False)


class FakeModel:
    def __init__(self, scores):
        self.models = {"omachy": None}
        self.scores = list(scores)

    def predict(self, samples):
        return {"omachy": self.scores.pop(0) if self.scores else 0.0}

    def reset(self):
        pass


class WakeChannelTests(unittest.IsolatedAsyncioTestCase):
    """The wake word is looked for on both of a Voice PE's channels: the
    raw first and the noise-suppressed second at 4x; either wakes her."""

    async def feed(self, satellite, data, data2=None):
        satellite._phase = "wake"
        satellite._wake_buffer.clear()
        satellite._clean_buffer.clear()
        await satellite._on_audio(data, data2)
        return satellite._wake_frames.get_nowait()

    def two_channel(self, **overrides):
        satellite = make(**overrides)
        satellite._model = FakeModel([])
        satellite._clean_model = FakeModel([]) if satellite._wake_channel == 1 else None
        return satellite

    async def test_both_channels_go_to_the_detector_the_second_raised(self):
        raw = np.full(1280, 300, dtype="<i2").tobytes()
        frame, second = await self.feed(
            self.two_channel(), raw, np.full(1280, 50, dtype="<i2").tobytes()
        )
        self.assertEqual(frame, raw)
        self.assertTrue((np.frombuffer(second, dtype="<i2") == 200).all())

    async def test_the_gain_does_not_wrap_around(self):
        _, second = await self.feed(
            self.two_channel(),
            b"\0" * 2560,
            np.full(1280, 20000, dtype="<i2").tobytes(),
        )
        self.assertTrue((np.frombuffer(second, dtype="<i2") == 32767).all())

    async def test_a_one_channel_device_sends_its_first_only(self):
        raw = np.full(1280, 300, dtype="<i2").tobytes()
        self.assertEqual(await self.feed(self.two_channel(), raw), (raw, None))

    async def test_the_second_channel_can_be_left_out(self):
        raw = np.full(1280, 300, dtype="<i2").tobytes()
        self.assertEqual(
            await self.feed(
                self.two_channel(satellite_wake_channel=0), raw, b"\1" * 2560
            ),
            (raw, None),
        )

    async def wakes(self, raw_scores, clean_scores, shifts=()):
        satellite = self.two_channel(wake_trigger_frames=2)
        satellite._shift_models = list(shifts)
        satellite._model, satellite._clean_model = (
            FakeModel(raw_scores),
            FakeModel(clean_scores),
        )
        begun = []
        satellite._begin = lambda woke, proactive=False: (
            begun.append(woke),
            setattr(satellite, "_phase", "talk"),
        )
        satellite._phase = "wake"
        frame = b"\0" * 2560
        for _ in range(len(raw_scores)):
            satellite._wake_frames.put_nowait((frame, frame))
        loop = asyncio.create_task(satellite._wake_loop())
        with self.assertLogs("omarchy_ai.voice.satellite", "INFO") as logged:
            for _ in range(50):
                await asyncio.sleep(0.01)
                if satellite._wake_frames.empty() and begun:
                    break
            satellite._metrics = {}  # an INFO line so assertLogs has one when nothing woke
            logging.getLogger("omarchy_ai.voice.satellite").info("done")
        loop.cancel()
        satellite._pool.shutdown(wait=False)
        return begun, logged.output

    async def test_the_second_channel_alone_wakes_her_and_the_line_says_so(self):
        begun, output = await self.wakes([0.1, 0.1, 0.1], [0.1, 0.6, 0.7])
        self.assertEqual(begun, [True])
        self.assertTrue(
            any(
                "wake word detected: omachy on clean (raw=0.10 clean=0.70" in line
                for line in output
            ),
            output,
        )

    async def test_the_first_channel_alone_wakes_her(self):
        begun, _ = await self.wakes([0.6, 0.7, 0.1], [0.0, 0.0, 0.0])
        self.assertEqual(begun, [True])

    async def test_one_loud_frame_on_each_channel_is_not_a_word(self):
        begun, _ = await self.wakes([0.7, 0.1, 0.1], [0.1, 0.7, 0.1])
        self.assertEqual(begun, [])

    async def test_a_later_cut_alone_wakes_her(self):
        """A wake word can be detected only at a shifted frame boundary."""
        shifts = [
            ("shift20", 0.25, FakeModel([0.1, 0.1, 0.1])),
            ("shift40", 0.5, FakeModel([0.1, 0.1, 0.1])),
            ("shift60", 0.75, FakeModel([0.6, 0.7, 0.1])),
        ]
        begun, output = await self.wakes(
            [0.1, 0.1, 0.1, 0.1], [0.0, 0.0, 0.0, 0.0], shifts
        )
        self.assertEqual(begun, [True])
        self.assertTrue(any("on shift60" in line for line in output), output)


class IdleStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_audio_with_no_run_open_brings_back_the_wake_word(self):
        satellite = make()
        satellite._model = FakeModel([])
        satellite._phase = "idle"
        clock = [100.0]
        with (
            patch.object(satellite_module.time, "monotonic", lambda: clock[0]),
            self.assertLogs("omarchy_ai.voice.satellite", "WARNING"),
        ):
            for _ in range(4):
                await satellite._on_audio(b"\0" * 1024)
                clock[0] += 1.0
        self.assertEqual(satellite._phase, "wake")
        satellite._pool.shutdown(wait=False)

    async def test_a_short_gap_between_runs_is_left_alone(self):
        satellite = make()
        satellite._phase = "idle"
        clock = [100.0]
        with patch.object(satellite_module.time, "monotonic", lambda: clock[0]):
            await satellite._on_audio(b"\0" * 1024)
            clock[0] += 1.0
            await satellite._on_audio(b"\0" * 1024)
        self.assertEqual(satellite._phase, "idle")


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_off_unless_a_folder_is_set(self):
        satellite = make()
        satellite._phase = "wake"
        satellite._model = FakeModel([])
        await satellite._on_audio(b"\0" * 1024, b"\0" * 1024)
        self.assertEqual(len(satellite._capture_ring), 0)

    async def test_both_channels_saved_and_only_the_newest_kept(self):
        import wave

        with tempfile.TemporaryDirectory() as folder:
            satellite = make(satellite_capture_dir=folder)
            for name in [
                f"2026010{i}-000000-x-old.wav"
                for i in range(satellite_module.CAPTURE_KEEP)
            ]:
                (Path(folder) / name).write_bytes(b"")
            first = np.full(512, 7, dtype="<i2").tobytes()
            second = np.full(512, -3, dtype="<i2").tobytes()
            with self.assertLogs("omarchy_ai.voice.satellite", "INFO"):
                satellite._capture("button", [(first, second), (first, None)])
                for _ in range(100):
                    await asyncio.sleep(0.01)
                    if any(Path(folder).glob("*-button.wav")):
                        break
                await asyncio.sleep(0.05)
            saved = sorted(Path(folder).glob("*.wav"))
            self.assertEqual(len(saved), satellite_module.CAPTURE_KEEP)
            [new] = [path for path in saved if path.name.endswith("-button.wav")]
            with wave.open(str(new)) as recording:
                self.assertEqual(
                    (recording.getnchannels(), recording.getframerate()), (2, 16000)
                )
                frames = np.frombuffer(
                    recording.readframes(recording.getnframes()), dtype="<i2"
                ).reshape(-1, 2)
            self.assertTrue((frames[:512] == [7, -3]).all())
            self.assertTrue((frames[512:] == [7, 0]).all())


class TrainingRecordingTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_flag_file_records_for_its_time_and_the_word_wakes_no_one(self):
        with tempfile.TemporaryDirectory() as folder:
            satellite = make(satellite_capture_dir=folder)
            satellite._model = FakeModel([])
            satellite._phase = "wake"
            (Path(folder) / "record-word-speaker.test").write_text("")
            (Path(folder) / "record-room-other.test").write_text(
                ""
            )  # another speaker's
            clock = [100.0]
            saved = []
            satellite._capture = lambda kind, chunks, keep=True: saved.append(
                (kind, len(chunks), keep)
            )
            with (
                patch.object(satellite_module.time, "monotonic", lambda: clock[0]),
                self.assertLogs("omarchy_ai.voice.satellite", "INFO"),
            ):
                await satellite._on_audio(b"\0" * 1024)
                self.assertFalse((Path(folder) / "record-word-speaker.test").exists())
                self.assertTrue((Path(folder) / "record-room-other.test").exists())
                for _ in range(3):
                    clock[0] += 50.0
                    await satellite._on_audio(b"\0" * 1024)
            self.assertEqual(saved, [("record-word", 3, False)])
            self.assertIsNone(satellite._record)
            satellite._pool.shutdown(wait=False)

    async def test_the_ring_keeps_thirty_seconds_whatever_the_chunk_size(self):
        with tempfile.TemporaryDirectory() as folder:
            satellite = make(satellite_capture_dir=folder)
            satellite._model = FakeModel([])
            satellite._phase = "wake"
            for _ in range(100):
                await satellite._on_audio(b"\0" * 32000)  # 1 s chunks
            self.assertEqual(
                sum(len(c[0]) for c in satellite._capture_ring), 30 * 32000
            )
            satellite._pool.shutdown(wait=False)


class LedTests(unittest.TestCase):
    def test_wake_listening_speaking_and_off_once_each(self):
        satellite = make(
            satellite_led_colors={
                "wake": [0, 0, 255],
                "listening": [0, 255, 0],
                "speaking": [128, 0, 255],
            }
        )
        sent = []
        satellite._client = SimpleNamespace(
            light_command=lambda key, **kw: sent.append((key, kw))
        )
        satellite._light = 7
        for state in ("wake", "listening", "listening", "speaking", ""):
            satellite._led(state)
        satellite._pool.shutdown(wait=False)
        self.assertEqual(
            [kw.get("rgb") for _, kw in sent],
            [(0, 0, 1), (0, 1, 0), (128 / 255, 0, 1), None],
        )
        self.assertFalse(sent[-1][1]["state"])

    def test_unset_leaves_the_led_to_the_firmware(self):
        satellite = make()
        satellite._client = SimpleNamespace(
            light_command=lambda *a, **k: self.fail("sent")
        )
        satellite._light = 7
        satellite._led("wake")
        satellite._pool.shutdown(wait=False)
