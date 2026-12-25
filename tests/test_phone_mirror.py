"""The paired Flux desktop reader expects length-delimited PNG frames."""

import io
import subprocess
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from omarchy_ai.phone import server


class PhoneMirrorTests(unittest.TestCase):
    def setUp(self):
        self.handler = Mock(path="/mirror/stream", wfile=io.BytesIO())
        self.handler._is_paired.return_value = True
        self.enterContext(patch.object(server, "_mirror_on", True))
        self.enterContext(patch.object(server, "_mirror_started_at", None))
        self.enterContext(patch.object(server, "desktop_env", return_value={}))
        self.run_capture = self.enterContext(patch.object(server.subprocess, "run"))

    def test_stream_recovers_and_sends_png_from_stdout(self):
        image = io.BytesIO()
        Image.new("RGB", (4, 3)).save(image, "PNG")
        png = image.getvalue()
        self.run_capture.side_effect = [
            subprocess.TimeoutExpired("grim", 4),
            subprocess.CompletedProcess([], 0, stdout=png),
        ]

        def stop_after_frame(delay):
            if self.handler.wfile.tell():
                server._mirror_on = False

        with patch.object(server.time, "sleep", side_effect=stop_after_frame):
            server._Handler.do_GET(self.handler)

        self.assertEqual(self.run_capture.call_count, 2)
        args, kwargs = self.run_capture.call_args
        self.assertIn("grim", args[0])
        self.assertEqual(args[0][-1], "-")
        self.assertTrue(kwargs["capture_output"])
        self.assertTrue(kwargs["check"])
        self.assertEqual(kwargs["env"], {})
        self.handler.send_header.assert_any_call(
            "Content-Type", "multipart/x-mixed-replace; boundary=frame"
        )
        self.assertEqual(
            self.handler.wfile.getvalue(),
            f"--frame\r\nContent-Type: image/png\r\nContent-Length: {len(png)}\r\n\r\n".encode()
            + png
            + b"\r\n",
        )

    def test_repeated_empty_output_ends_stream_without_sending_invalid_frames(self):
        self.run_capture.side_effect = [
            subprocess.CompletedProcess([], 0, stdout=b"")
        ] * 3
        with patch.object(server.time, "sleep"), self.assertLogs(server.log, "WARNING"):
            server._Handler.do_GET(self.handler)
        self.assertEqual(self.run_capture.call_count, 3)
        self.assertEqual(self.handler.wfile.getvalue(), b"")

    def test_unpaired_request_cannot_capture(self):
        self.handler._is_paired.return_value = False
        server._Handler.do_GET(self.handler)
        self.assertEqual(self.handler._send_json.call_args.args[0], 403)
        self.run_capture.assert_not_called()

    def test_stream_requires_explicit_start_consent(self):
        server._mirror_on = False
        self.handler.path = "/mirror/start"
        self.handler._read_json_body.return_value = {}
        server._Handler.do_POST(self.handler)
        self.assertEqual(self.handler._send_json.call_args.args[0], 400)
        self.handler.path = "/mirror/stream"
        server._Handler.do_GET(self.handler)
        self.run_capture.assert_not_called()
