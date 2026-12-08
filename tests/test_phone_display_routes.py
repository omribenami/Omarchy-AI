import unittest

from omarchy_ai.phone.display import DisplayError, events


class DisplayRouteTests(unittest.TestCase):
    def test_routes_reach_the_phone_unchanged(self):
        urls = {
            "lan": "http://192.0.2.2:8484/?model=m_one",
            "tailscale": "http://198.51.100.2:8484/?model=m_one",
        }
        self.assertEqual(events({"url": urls["lan"], "urls": urls})[0]["urls"], urls)

    def test_invalid_routes_are_rejected(self):
        for urls in (
            ["http://example.test"],
            {"lan": "file:///x"},
            {"other": "https://example.test"},
            {"lan": 1},
        ):
            with self.subTest(urls=urls), self.assertRaises(DisplayError):
                events({"url": "https://example.test", "urls": urls})
