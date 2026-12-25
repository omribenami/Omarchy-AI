import asyncio
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import unittest
from unittest.mock import patch

from websockets.asyncio.server import serve

from omarchy_ai.display import registry, session, tv_overlay
from omarchy_ai.display.signaling import Relay
from omarchy_ai.execution.actions import casting
from omarchy_ai.execution.actions.base import ActionResult


class EndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_listener_is_not_a_relay(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_error(404)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            url = f"ws://127.0.0.1:{server.server_port}"
            self.assertFalse(await asyncio.to_thread(casting._signaling_ready, url))
            self.assertTrue(thread.is_alive())
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    async def test_websocket_probe_preserves_registered_viewer(self):
        from websockets.asyncio.client import connect

        relay = Relay()
        async with serve(relay.handle, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            async with connect(url, proxy=None) as viewer:
                await viewer.send('{"role":"viewer"}')
                await viewer.ping()
                self.assertTrue(await asyncio.to_thread(casting._signaling_ready, url))
                self.assertIn("viewer", relay.peers)
                self.assertNotIn("sender", relay.peers)


class StartEndpointTests(unittest.TestCase):
    def run_cast(self, readiness, update_error=None):
        with ExitStack() as stack:

            def mock(obj, name, **kwargs):
                return stack.enter_context(patch.object(obj, name, **kwargs))

            for name in ("show_and_track", "hide_tracking", "push_update", "select"):
                mock(tv_overlay, name)
            for name in ("mark_connecting", "mark_connected", "mark_failed"):
                mock(registry, name)
            mock(session, "target", return_value=None)
            mock(session, "active", return_value=False)
            mock(session, "local_address", return_value="192.0.2.10")
            mock(session, "wait_connected", return_value=(True, "connected"))
            start = mock(session, "start")
            mock(session, "set_starting")
            mock(session, "cancelled", return_value=False)
            stack.enter_context(
                patch(
                    "omarchy_ai.execution.actions.desktop._screen_locked",
                    return_value=False,
                )
            )
            mock(casting, "_installed_receiver_version", return_value=None)
            mock(
                casting,
                "_install_or_update_receiver",
                return_value=ActionResult(False, "installation failed"),
                side_effect=update_error,
            )
            probe = mock(casting, "_signaling_ready", side_effect=readiness)
            run = mock(
                casting,
                "_run",
                side_effect=lambda argv, **kw: ActionResult(
                    True, "device" if "get-state" in argv else "connected"
                ),
            )
            launch = mock(casting.subprocess, "run")
            mock(casting.time, "sleep")
            result = casting._start_casting("192.0.2.20:5555")
            self.assertTrue(result.ok, result.message)
            self.assertEqual(
                start.call_args.args[0][-2:],
                ["--signaling-url", "ws://192.0.2.10:8765"],
            )
            opened = next(c.args[0] for c in run.call_args_list if "am" in c.args[0])
            self.assertEqual(opened[-2:], ["signaling_host", "192.0.2.10"])
            for call in probe.call_args_list:
                self.assertEqual(call.args, ("ws://192.0.2.10:8765",))
            return launch

    def test_existing_lan_relay_used_by_both_peers(self):
        self.run_cast([True]).assert_not_called()

    def test_missing_relay_starts_on_tv_routed_address(self):
        launch = self.run_cast([False, True])
        self.assertEqual(
            launch.call_args.args[0][-4:], ["--host", "192.0.2.10", "--port", "8765"]
        )

    def test_update_exception_still_launches_receiver_and_connects(self):
        self.run_cast([True], OSError("build unavailable")).assert_not_called()
