"""A page on the TV app's own screen: control socket `display {"where": "tv"}` -> U frame."""

import json
import unittest
from unittest.mock import patch

import no_live_desktop  # noqa: F401  (no test runs a real desktop or device command)

from omarchy_ai.core import inbound
from omarchy_ai.voice import tv_voice


class FakeConn:
    def __init__(self):
        self.sent = []
        self.device = "HY300Pro"

    def send(self, data):
        self.sent.append(data)
        return True


class TvDisplayTests(unittest.TestCase):
    def setUp(self):
        self.link = tv_voice.Link()
        patcher = patch.object(tv_voice, "link", self.link)
        patcher.start()
        self.addCleanup(patcher.stop)

    def frames(self, conn):
        return [(d[:1], json.loads(d[tv_voice.HEADER.size :])) for d in conn.sent]

    def test_a_page_goes_to_the_connected_tv(self):
        conn = FakeConn()
        self.link._conn = conn
        answer = inbound.display_command(
            json.dumps(
                {"where": "tv", "url": "http://forge.lan:8484/?display=projector"}
            )
        )
        self.assertEqual(answer, {"ok": True, "tv": True, "device": "HY300Pro"})
        self.assertEqual(
            self.frames(conn),
            [(b"U", {"url": "http://forge.lan:8484/?display=projector"})],
        )
        inbound.display_command(json.dumps({"where": "tv", "close": True}))
        self.assertEqual(self.frames(conn)[-1], (b"U", {"close": True}))
        self.assertIsNone(self.link.page)

    def test_no_tv_says_so_and_keeps_the_page_for_its_return(self):
        answer = inbound.display_command(
            json.dumps({"where": "tv", "url": "https://forge.lan/x"})
        )
        self.assertEqual(answer["tv"], False)
        self.assertEqual(self.link.page, {"url": "https://forge.lan/x"})

    def test_only_web_links(self):
        for url in ("file:///etc/passwd", "javascript:alert(1)", ""):
            answer = inbound.display_command(json.dumps({"where": "tv", "url": url}))
            self.assertFalse(answer["ok"])
        self.assertIsNone(self.link.page)


if __name__ == "__main__":
    unittest.main()
