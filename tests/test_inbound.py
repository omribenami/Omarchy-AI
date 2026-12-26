"""core/inbound.py: a notice from a local program reaches the user through the outbox,
kept in its own phone chat with its picture, at most once, fenced as outside content."""

import asyncio
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import no_live_desktop  # noqa: F401 -- no real notification, push or desktop command
from omarchy_ai.core import conversations, inbound, outbox
from omarchy_ai.core.daemon import OmaDaemon
from omarchy_ai.execution import provenance
from omarchy_ai.voice import control

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"


class InboundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.pushed, self.desktop, self.said = [], [], []
        for target, attr, value in (
            (conversations, "DIR", base / "conversations"),
            (conversations, "ATTACHMENTS_DIR", base / "attachments"),
            (conversations, "_cache", {}),
            (conversations, "_dirty", {}),
            (conversations, "_maybe_title", lambda cid: None),
            (conversations, "_redact", lambda text, speech: text),
            (inbound, "INDEX_PATH", base / "inbound_chats.json"),
            (outbox, "LEDGER_PATH", base / "outbox.json"),
            (outbox, "_voice_hooks", []),
            (outbox, "_calls", {}),
            (outbox, "_desk_state", lambda: None),
            (outbox, "_push", lambda *a, **k: self.pushed.append(a)),
            (outbox, "_desktop", lambda *a, **k: self.desktop.append(a)),
        ):
            patcher = patch.object(target, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.picture = base / "a_1.jpg"
        self.picture.write_bytes(JPEG)

    def notice(self, **extra):
        data = {
            "source": "forge",
            "title": "Print paused: possible spaghetti",
            "body": "Forge paused 'bracket' at 42%. Resume, cancel or ignore?",
            "key": "attention:a_1",
            "urgent": True,
            "image": str(self.picture),
            "chat": "3D printer",
        }
        data.update(extra)
        return inbound.parse(data)

    def test_a_notice_lands_in_its_chat_with_the_picture_and_the_push_opens_it(self):
        used = inbound.deliver(self.notice())
        self.assertIn(outbox.PUSH, used)
        self.assertIn(outbox.CHAT, used)
        cid = json.loads(inbound.INDEX_PATH.read_text())["forge"]
        chat = conversations.get(cid, lambda task_id: None)
        self.assertEqual(chat["title"], "3D printer")
        said = [line for line in chat["lines"] if line.get("role") == "assistant"]
        self.assertIn("Print paused: possible spaghetti", said[0]["text"])
        picture = said[-1]["attachments"][0]
        self.assertEqual(
            (picture["mime"], picture.get("untrusted")), ("image/jpeg", True)
        )
        self.assertEqual(Path(picture["path"]).read_bytes(), JPEG)
        self.assertEqual(self.pushed[0][0], "Print paused: possible spaghetti")
        title = conversations.for_notification(
            "Omarchy AI · Print paused: possible spaghetti"
        )
        self.assertEqual(title, cid)  # a tap on the push opens this chat
        # The next notice from the same program goes to the same chat, and the model never renames it.
        inbound.deliver(
            self.notice(key="attention:a_2", title="Print finished", urgent=False)
        )
        self.assertEqual(json.loads(inbound.INDEX_PATH.read_text())["forge"], cid)
        self.assertEqual(
            conversations.get(cid, lambda task_id: None)["title"], "3D printer"
        )

    def test_the_same_key_is_delivered_once(self):
        self.assertTrue(inbound.deliver(self.notice()))
        self.assertEqual(inbound.deliver(self.notice()), ())
        self.assertEqual(
            inbound.command(
                json.dumps({"source": "forge", "title": "x", "key": "attention:a_1"})
            ),
            {"ok": True, "duplicate": True},
        )
        cid = json.loads(inbound.INDEX_PATH.read_text())["forge"]
        lines = conversations.get(cid, lambda task_id: None)["lines"]
        self.assertEqual(
            sum(1 for line in lines if "spaghetti" in line.get("text", "")), 1
        )
        self.assertEqual(len(self.pushed), 1)

    def test_an_open_conversation_says_it_as_outside_content(self):
        outbox.register_voice(lambda: True, self.said.append)
        used = inbound.deliver(self.notice())
        self.assertEqual(used[0], outbox.VOICE)
        entry = self.said[0]
        self.assertEqual(entry["untrusted"], "external:forge")
        self.assertTrue(provenance.fenced(entry["detail"]))
        self.assertIn("Resume, cancel or ignore?", entry["detail"])
        self.assertTrue(entry["urgent"])

    def test_voice_only_says_nothing_when_no_conversation_is_open(self):
        used = inbound.deliver(self.notice(channels=["voice"], chat="", image=None))
        self.assertEqual(used, ())
        self.assertEqual((self.pushed, self.desktop, self.said), ([], [], []))
        self.assertFalse(inbound.INDEX_PATH.exists())

    def test_speaker_says_it_on_the_house_speaker_and_not_again_in_a_conversation(self):
        from omarchy_ai.core import proactive
        from omarchy_ai.voice import satellite

        announced = []
        outbox.register_voice(lambda: True, self.said.append)
        with (
            patch.object(proactive, "house_speaker", lambda: "speaker-host"),
            patch.object(satellite, "announce", lambda e: announced.append(e) or True),
        ):
            used = inbound.deliver(
                self.notice(speaker=True, channels=["voice", "desktop"])
            )
        [entry] = announced
        self.assertEqual(entry["speaker"], "speaker-host")
        self.assertTrue(provenance.fenced(entry["detail"]))
        self.assertEqual(self.said, [])  # said aloud once, on the speaker
        self.assertEqual(used, (outbox.DESKTOP,))

    def test_speaker_in_quiet_hours_falls_back_to_the_other_channels(self):
        from omarchy_ai.core import proactive
        from omarchy_ai.voice import satellite

        outbox.register_voice(lambda: True, self.said.append)
        with (
            patch.object(proactive, "house_speaker", lambda: "speaker-host"),
            patch.object(satellite, "announce", lambda e: False),
        ):
            used = inbound.deliver(
                self.notice(speaker=True, channels=["voice"], chat="", image=None)
            )
        self.assertEqual(used, (outbox.VOICE,))
        self.assertEqual(len(self.said), 1)

    def test_speaker_only_notice_is_said_on_the_speaker(self):
        from omarchy_ai.voice import satellite

        announced = []
        notice = self.notice(speaker=True, channels=["voice"], chat="", image=None)
        with patch.object(satellite, "announce", lambda e: announced.append(e) or True):
            self.assertEqual(inbound.deliver(notice), (outbox.SPEAKER,))
            self.assertEqual(inbound.deliver(notice), ())  # its key: said once
        self.assertEqual(len(announced), 1)

    def test_what_a_program_may_send(self):
        bad = [
            {"title": "no source"},
            {"source": "Forge!", "title": "x"},
            {"source": "forge", "title": " "},
            {"source": "forge", "title": "x", "key": "spaces are not keys"},
            {"source": "forge", "title": "x", "urgent": "yes"},
            {"source": "forge", "title": "x", "channels": ["fax"]},
            {"source": "forge", "title": "x", "image": "relative.jpg"},
            {
                "source": "forge",
                "title": "x",
                "image": str(Path(self.tmp.name) / "missing.jpg"),
            },
        ]
        text = Path(self.tmp.name) / "notes.jpg"
        text.write_text("not a picture at all")
        link = Path(self.tmp.name) / "link.jpg"
        link.symlink_to(self.picture)
        bad += [
            {"source": "forge", "title": "x", "image": str(text)},
            {"source": "forge", "title": "x", "image": str(link)},
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(ValueError):
                inbound.parse(data)
        self.assertFalse(inbound.command("not json")["ok"])
        ok = inbound.parse({"source": "forge", "title": " Done\x07 ", "body": "a\x00b"})
        self.assertEqual(
            (ok["title"], ok["body"], ok["image"], ok["channels"]),
            ("Done", "ab", None, None),
        )


class ControlSocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_notify_over_the_control_socket_is_accepted_and_delivered_off_the_loop(
        self,
    ):
        daemon = OmaDaemon.__new__(OmaDaemon)
        done = threading.Event()
        delivered = []

        def fake_deliver(notice):
            delivered.append((notice, threading.current_thread().name))
            done.set()

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, XDG_RUNTIME_DIR=directory),
            patch.object(inbound, "deliver", fake_deliver),
            patch.object(outbox, "LEDGER_PATH", Path(directory) / "outbox.json"),
        ):
            server = await control.serve(daemon.panel_command)
            async with server:
                reply = await asyncio.to_thread(
                    control.request,
                    "notify "
                    + json.dumps({"source": "forge", "title": "Print finished"}),
                )
                self.assertEqual(reply, {"ok": True, "accepted": True})
                self.assertTrue(await asyncio.to_thread(done.wait, 5))
                bad = await asyncio.to_thread(control.request, "notify {}")
        self.assertFalse(bad["ok"])
        self.assertEqual(delivered[0][0]["title"], "Print finished")
        self.assertEqual(delivered[0][1], "inbound-forge")


class DisplayTests(unittest.TestCase):
    """`display <json>`: a page on the screen of the phone call in progress."""

    def test_url_goes_to_the_phone_calls(self):
        from omarchy_ai.phone import gemini

        with patch.object(gemini, "display", return_value=1) as sent:
            reply = inbound.display_command(
                json.dumps(
                    {
                        "url": "http://forge.test:8484/?display=phone",
                        "title": "Phone\nstand",
                    }
                )
            )
        self.assertEqual(reply, {"ok": True, "phone_calls": 1})
        sent.assert_called_once_with(
            [
                {
                    "type": "omarchy.display",
                    "url": "http://forge.test:8484/?display=phone",
                    "title": "Phone stand",
                }
            ]
        )

    def test_close_and_refusals(self):
        from omarchy_ai.phone import gemini

        with patch.object(gemini, "display", return_value=0) as sent:
            self.assertEqual(
                inbound.display_command('{"close": true}'),
                {"ok": True, "phone_calls": 0},
            )
            sent.assert_called_once_with([{"type": "omarchy.display.close"}])
            for bad in (
                '{"url": "javascript:alert(1)"}',
                '{"url": "file:///etc/passwd"}',
                "[]",
                "nope",
                "{}",
            ):
                self.assertFalse(inbound.display_command(bad)["ok"], bad)
            self.assertEqual(sent.call_count, 1)

    def test_display_reaches_each_open_call_on_its_loop(self):
        from omarchy_ai.phone import gemini

        got = []
        loop = asyncio.new_event_loop()
        self.addCleanup(loop.close)
        with patch.object(gemini, "_screens", [(loop, got.append)]):
            self.assertEqual(gemini.display([{"type": "omarchy.display.close"}]), 1)
            loop.run_until_complete(asyncio.sleep(0))
        self.assertEqual(got, [{"type": "omarchy.display.close"}])


class DisplayEventTests(unittest.TestCase):
    """phone/display.py: numbered pictures (links or small inline files) or a page."""

    def test_links_stay_links_and_local_pictures_go_inline_in_order(self):
        from PIL import Image
        from omarchy_ai.phone import display

        with tempfile.TemporaryDirectory() as d:
            pic = Path(d) / "snap.png"
            Image.new("RGB", (3000, 2000), (200, 30, 30)).save(pic)
            events = display.events(
                {
                    "title": "Pick one",
                    "images": [
                        {"src": "https://cdn.test/1.jpg", "caption": "Low-Poly"},
                        {"src": str(pic), "caption": "The bed"},
                        "https://cdn.test/3.jpg",
                    ],
                }
            )
        head = events[0]
        self.assertEqual(head["type"], "omarchy.display")
        self.assertEqual(
            [i["src"] for i in head["images"]],
            ["https://cdn.test/1.jpg", "", "https://cdn.test/3.jpg"],
        )
        self.assertEqual(events[1]["type"], "omarchy.display.image")
        self.assertEqual(events[1]["index"], 1)
        self.assertTrue(events[1]["src"].startswith("data:image/jpeg;base64,"))
        for event in events:  # every event fits one data-channel message
            self.assertLess(len(json.dumps(event)), 60_000)

    def test_refusals(self):
        from omarchy_ai.phone import display

        for bad in (
            {},
            {"url": "javascript:x"},
            {"images": [{"src": "/etc/passwd"}]},
            {"images": 5},
            {"images": [{"caption": "no source"}]},
            [],
        ):
            with self.assertRaises(display.DisplayError, msg=str(bad)):
                display.events(bad)

    def test_inbound_takes_pictures(self):
        from omarchy_ai.phone import gemini

        with patch.object(gemini, "display", return_value=1) as sent:
            reply = inbound.display_command(
                json.dumps({"images": ["https://cdn.test/a.jpg"], "title": "A"})
            )
        self.assertEqual(reply, {"ok": True, "phone_calls": 1})
        self.assertEqual(
            sent.call_args[0][0][0]["images"],
            [{"src": "https://cdn.test/a.jpg", "caption": ""}],
        )


if __name__ == "__main__":
    unittest.main()
