import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from omarchy_ai.voice import priority


class PriorityTests(unittest.TestCase):
    def test_programs_she_started_yield_and_her_audio_does_not(self):
        work = subprocess.Popen(["sleep", "30"])
        audio = subprocess.Popen(["sleep", "30"])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                Path(tmp, "cgroup.procs").write_text(
                    f"{os.getpid()}\n{work.pid}\n{audio.pid}\n999999999\n"
                )
                read = Path.read_text

                def comm(path, *args, **kwargs):
                    if str(path) == f"/proc/{audio.pid}/comm":
                        return "pw-play\n"
                    return read(path, *args, **kwargs)

                own = os.getpriority(os.PRIO_PROCESS, 0)
                nicer = min(19, own + 3)  # the tests may run at a nice level themselves
                with (
                    patch.object(Path, "read_text", comm),
                    patch.object(priority, "CHILD_NICE", nicer),
                ):
                    self.assertEqual(priority.yield_children(Path(tmp)), 1)
                    self.assertEqual(priority.yield_children(Path(tmp)), 0)
            nice = [os.getpriority(os.PRIO_PROCESS, p.pid) for p in (work, audio)]
            self.assertEqual(nice, [nicer, own])
            self.assertEqual(os.getpriority(os.PRIO_PROCESS, 0), own)
        finally:
            for p in (work, audio):
                p.kill()
                p.wait()

    def test_outside_the_service_nothing_is_touched(self):
        with patch.object(
            Path,
            "read_text",
            return_value="0::/user.slice/user-1000.slice/session-1.scope\n",
        ):
            self.assertIsNone(priority._own_cgroup())

    def test_late_frames_are_reported(self):
        late = priority.Lateness("the phone")
        for seconds in (0.0, 0.01, 0.2):
            late.add(seconds)
        with self.assertLogs("omarchy_ai.voice.priority", "INFO") as logs:
            late.report()
        self.assertIn("frames=3 late(>60ms)=1 worst=200ms", logs.output[0])

    def test_a_held_up_call_is_explained_in_the_log(self):
        import asyncio
        import time

        async def call():
            watch = asyncio.create_task(priority.StallWatch().run())
            await asyncio.sleep(0.05)
            time.sleep(0.5)
            watch.cancel()

        with self.assertLogs(priority.log, "INFO") as logs:
            asyncio.run(call())
        self.assertRegex(
            logs.output[0], r"held up \d+ms .*test_voice_priority.py:\d+ call"
        )
