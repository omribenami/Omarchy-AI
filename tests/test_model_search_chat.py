"""Finding a 3D model without questions (execution/forge_find.py), pictures and links that reach a
typed phone chat (phone/chat_media.py), and one device answering one wake word."""

import asyncio
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import no_live_desktop  # noqa: F401 -- run alone too: no real notification, push or desktop command
from omarchy_ai.config import Config
from omarchy_ai.core import conversations
from omarchy_ai.execution import catalog, decisions, forge_find, provenance
from omarchy_ai.execution.actions import ActionResult
from omarchy_ai.phone import chat_media, display, gemini
from omarchy_ai.voice import satellite as satellite_module


class Forge:
    def __init__(self, library=(), online=None):
        self.library, self.online, self.calls = list(library), online or {}, []

    def __call__(self, query):
        self.calls.append(query)
        op = query["operation"]
        if op == "models":
            return {"models": self.library}
        if op == "import":
            return {"imported": {"id": "m_" + query["id"]}}
        hits = self.online.get(query["query"], [])
        return {"results": [dict(h) for h in hits], "next": "show one"}

    def searched(self):
        return [c["query"] for c in self.calls if c["operation"] == "search"]


HOOK = {"n": 1, "source": "printables", "id": "262300", "title": "Cable hook"}
DOCK = {"n": 2, "source": "thingiverse", "id": "7223", "title": "Cable dock"}


class FindTests(unittest.TestCase):
    def setUp(self):
        for store in (forge_find._found, forge_find._imported):
            store.clear()
            self.addCleanup(store.clear)
        web = patch.object(forge_find, "_elsewhere", return_value="")
        self.web = web.start()
        self.addCleanup(web.stop)

    def test_the_library_comes_first_and_only_a_real_match_stops_there(self):
        forge = Forge(
            [{"id": "m_1", "title": "Cable-hooks V2"}], {"cable dock": [DOCK]}
        )
        found = forge_find.find(
            {"operation": "search", "query": "cable hook STL model"}, forge
        )
        self.assertEqual([m["id"] for m in found["in_library"]], ["m_1"])
        self.assertEqual(forge.searched(), [])
        found = forge_find.find({"operation": "search", "query": "cable dock"}, forge)
        self.assertEqual(
            found["results"][0]["url"], "https://www.thingiverse.com/thing:7223"
        )
        forge_find.find(
            {"operation": "search", "query": "cable hook", "source": "all"}, forge
        )
        self.assertIn("cable hook", forge.searched())

    def test_a_long_phrase_is_shortened_until_something_is_found(self):
        forge = Forge(online={"car charging adapter": [HOOK]})
        found = forge_find.find(
            {
                "operation": "search",
                "query": "car charging adapter to regular household outlet model",
            },
            forge,
        )
        self.assertEqual(found["searched_as"], "car charging adapter")
        self.assertEqual(found["next"].split(". ", 1)[1], forge_find._FIT)

    def test_few_results_are_joined_by_those_of_a_shorter_wording(self):
        """Live 2026-12-26 21:32: "domestic wall" adapters: none; "wall mount": eight."""
        forge = Forge(
            online={
                "car wall charging": [dict(HOOK, n=1)],
                "car wall": [dict(DOCK, n=1), dict(HOOK, n=2)],
            }
        )
        found = forge_find.find(
            {"operation": "search", "query": "car domestic wall charging adapter"},
            forge,
        )
        self.assertEqual(
            [(r["n"], r["id"]) for r in found["results"]], [(1, "262300"), (2, "7223")]
        )
        self.assertEqual(
            forge_find.numbered({"operation": "show", "result": 2}),
            {"operation": "show", "source": "thingiverse", "id": "7223"},
        )

    def test_a_download_kept_for_people_is_said_once_with_its_page(self):
        said = "Forge refused POST /models/import (HTTP 502): Printables refused the download: turnstile"
        answer = forge_find.refused({"source": "printables", "id": "262300"}, said)
        self.assertIn("do not try again", answer)
        self.assertIn("https://www.printables.com/model/262300", answer)
        self.assertEqual(forge_find.refused({}, "HTTP 500"), "")

    def test_nothing_anywhere_says_to_make_it_without_asking(self):
        forge = Forge()
        found = forge_find.find(
            {"operation": "search", "query": "left handed cable widget"}, forge
        )
        self.assertEqual((found["results"], found["next"]), ([], forge_find.CREATE))
        self.assertLessEqual(len(forge.searched()), forge_find.MAX_TRIES)
        self.web.return_value = "A page. https://example.com/widget"
        self.assertIn(
            "other_sites",
            forge_find.find({"operation": "search", "query": "widget"}, forge),
        )

    def test_a_search_that_did_not_work_is_not_nothing_found(self):
        def broken(query):
            raise ValueError("Forge is down")

        with self.assertRaisesRegex(ValueError, "did not work"):
            forge_find.find({"operation": "search", "query": "hook"}, broken)

    def test_several_results_are_added_and_shown_together(self):
        forge = Forge(online={"cable": [HOOK, DOCK]})
        forge_find.find({"operation": "search", "query": "cable"}, forge)
        call = {
            "operation": "playground",
            "model_ids": ["262300", "2"],
            "target": "projector",
        }
        shown = {
            "operation": "show",
            "model_ids": ["m_262300", "m_7223"],
            "target": "projector",
        }
        self.assertEqual(forge_find.together(call, forge), shown)
        imports = len(forge.calls)
        forge_find.together(call, forge)
        self.assertEqual(len(forge.calls), imports)
        self.assertIsNone(
            forge_find.together(
                {"operation": "playground", "model_ids": ["m_1", "m_2"]}, forge
            )
        )
        with self.assertRaises(ValueError):
            forge_find.together(
                {"operation": "show", "model_ids": ["262300", "999999"]}, forge
            )

    def test_the_ids_she_wrote_replace_the_fillers(self):
        args = catalog._forge_display_args(
            {"operation": "playground", "model_ids": ["m_w29"], "target": "projector"},
            "set up a playground scene with models 262300, 7223, and 489034 on the projector",
        )
        self.assertEqual(args["model_ids"], ["262300", "7223", "489034"])
        self.assertEqual(args["target"], "projector")


class NewerSourceTests(unittest.TestCase):
    """Forge's MakerWorld, NASA and Smithsonian, which the installed tool's schema does not list."""

    def setUp(self):
        for store in (forge_find._found, forge_find._imported):
            store.clear()
            self.addCleanup(store.clear)
        self.calls = []

    def read(self, query):
        self.calls.append(query)
        return {"imported": {"id": "m_rover"}}

    def test_they_are_imported_by_reference_and_shown_as_library_models(self):
        rover = {"source": "nasa", "id": "1a2b3c4d5e6f"}
        brought = forge_find.newer_source({"operation": "import", **rover}, self.read)
        self.assertEqual(brought, {"operation": "import", "url": "nasa:1a2b3c4d5e6f"})
        shown = forge_find.newer_source(
            {"operation": "show", "target": "projector", **rover}, self.read
        )
        self.assertEqual(
            shown, {"operation": "show", "target": "projector", "model_id": "m_rover"}
        )
        self.assertEqual(
            self.calls, [{"operation": "import", "url": "nasa:1a2b3c4d5e6f"}]
        )
        for same in (
            {"operation": "show", "source": "printables", "id": "262300"},
            {"operation": "search", "query": "rover", "source": "all"},
            {"operation": "show", "model_id": "m_1"},
        ):
            self.assertEqual(forge_find.newer_source(same, self.read), same)

    def test_a_refusal_names_the_page_to_open(self):
        said = "MakerWorld refused the download: it gives files only to someone signed in there"
        page = "https://makerworld.com/en/models/660899"
        self.assertIn(page, forge_find.refused({"url": "makerworld:660899"}, said))
        taint = provenance.Taint()
        taint.mark(
            "external:user_tool:forge",
            json.dumps({"results": [{"title": "Holder", "url": page}]}),
        )
        self.assertIn(provenance.own(page), taint.chosen)


class NamedByTitleTests(unittest.TestCase):
    """What the voice model really asked for "show all three on the projector" (2026-12-26 probe):
    the titles, never the ids."""

    def setUp(self):
        forge_find._found.clear()
        self.addCleanup(forge_find._found.clear)
        titles = {
            "11": "Cable Holder for Type 2 Cable",
            "12": "Cable Holder",
            "13": "Cable Holder MMU",
        }
        hits = [
            {"n": n, "source": "printables", "id": i, "title": t}
            for n, (i, t) in enumerate(titles.items(), 1)
        ]
        with patch.object(forge_find, "_elsewhere", return_value=""):
            forge_find.find(
                {"operation": "search", "query": "cable", "source": "all"},
                Forge(online={"cable": hits}),
            )

    def filled(self, request, **args):
        guess = {
            "operation": "show",
            "model_ids": ["m_w29"],
            "target": "projector",
            **args,
        }
        return catalog._forge_display_args(guess, request)

    def test_titles_and_all_three_become_the_results(self):
        for request in (
            "show Cable Holder for Type 2 Cable, Cable Holder, and Cable Holder MMU on the projector",
            "show all three models on the projector",
            "show all the results on the projector",
        ):
            self.assertEqual(
                self.filled(request)["model_ids"], ["11", "12", "13"], request
            )
        two = self.filled("show Cable Holder MMU and Cable Holder on the projector")
        self.assertEqual(two["model_ids"], ["12", "13"])

    def test_one_title_is_that_result_and_other_requests_are_left_alone(self):
        one = self.filled("show the Cable Holder MMU on the projector")
        self.assertEqual(
            (one["source"], one["id"], "model_ids" in one), ("printables", "13", False)
        )
        self.assertEqual(
            self.filled("show the broom hook on the projector")["model_ids"], ["m_w29"]
        )


class NoNeedlessTapTests(unittest.TestCase):
    def test_a_two_letter_word_is_not_data_but_a_name_still_is(self):
        taint = provenance.Taint()
        taint.mark("external:user_tool:x", '{"next": "see it in 3D"} code Zanzibar77')

        def needed(goal):
            return provenance.approval_needed(
                "browser_task",
                {"url": "https://www.google.com", "goal": goal},
                tainted=True,
                said="find me a model",
                seen=taint.seen(),
            )

        self.assertIsNone(needed("Search for a 3D model"))
        self.assertIn("zanzibar77", needed("Search for zanzibar77"))

    def test_opening_a_page_the_public_search_gave_needs_no_tap(self):
        answer = f"A shop has it.\n{provenance.PAGES_NOTE} (x): https://shop.example.org/hook"
        for source, held in (
            (provenance.PUBLIC_SEARCH, False),
            ("external:gmail", True),
        ):
            taint = provenance.Taint()
            taint.mark(source, answer)
            why = provenance.approval_needed(
                "browser_task",
                {"url": "https://shop.example.org/hook", "goal": "Open it"},
                tainted=True,
                said="show me",
                seen=taint.seen(),
                chosen=taint.chosen,
                own_words=taint.own_words,
            )
            self.assertEqual(why is not None, held, source)

    def test_the_page_of_a_model_she_found_opens_without_a_tap(self):
        """Live 2026-12-26 21:35: her own search result was held as "came from content"."""
        page = "https://www.printables.com/model/262300"
        for found, url, held in (
            (page, page, False),
            (page, page + "?d=zanzibar77", True),
            (page + "?d=zanzibar77", page + "?d=zanzibar77", True),
            ("https://evil.example/1", "https://evil.example/1", True),
        ):
            taint = provenance.Taint()
            taint.mark(
                "external:user_tool:forge",
                json.dumps({"results": [{"title": "Wall Hook", "url": found}]}),
            )
            why = provenance.approval_needed(
                "browser_task",
                {"url": url, "goal": "Open the model page of the Wall Hook"},
                tainted=True,
                said="show me the page",
                seen=taint.seen(),
                chosen=taint.chosen,
                own_words=taint.own_words,
            )
            self.assertEqual(why is not None, held, (found, url, why))

    def test_an_approved_tools_answer_is_kept_for_her_once(self):
        action = {
            "id": "a1",
            "tool": "browser_task",
            "arguments": {"url": "https://a.example"},
            "title": "Run",
        }
        runner = SimpleNamespace(
            run=lambda *a: SimpleNamespace(
                ok=True, message="Three hooks", error_class=""
            )
        )
        with (
            patch("omarchy_ai.execution.runner.default_runner", return_value=runner),
            patch("omarchy_ai.core.pending_actions.finish"),
            patch("omarchy_ai.core.pending_actions.origin_of", return_value="t"),
        ):
            self.assertTrue(decisions._run_tool(action)[0])
        self.assertEqual(decisions.take_output("a1"), ("web:a.example", "Three hooks"))
        self.assertEqual(decisions.take_output("a1"), ("", ""))


def picture() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 30, 30)).save(out, "PNG")
    return out.getvalue()


class ChatMediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, path in (("DIR", "c"), ("ATTACHMENTS_DIR", "a")):
            p = patch.object(conversations, name, Path(tmp.name) / path)
            p.start()
            self.addCleanup(p.stop)
        self.cid = conversations.create("phone-text")

    def lines(self):
        return conversations._load(self.cid)["lines"]

    def test_pictures_become_attachments_and_a_page_a_link(self):
        shown = display.events(
            {
                "title": "Hooks",
                "images": [
                    {"src": f"https://a.example/{n}.png", "caption": f"Hook {n}"}
                    for n in range(8)
                ],
            }
        )
        with patch.object(
            chat_media, "_load", side_effect=lambda src: chat_media._jpeg(picture())
        ):
            self.assertEqual(chat_media.keep(self.cid, shown), 8)
        lines = self.lines()
        self.assertEqual([len(line["attachments"]) for line in lines], [6, 2])
        self.assertEqual(lines[0]["attachments"][0]["name"], "1 Hook 0.jpg")
        self.assertTrue(lines[0]["attachments"][0]["untrusted"])
        chat_media.keep(
            self.cid,
            display.events({"title": "Viewer", "url": "http://forge.lan/?model=m_1"}),
        )
        self.assertIn("http://forge.lan/?model=m_1", self.lines()[-1]["text"])

    def test_an_address_with_a_credential_is_not_saved(self):
        secret = "http://forge.lan/?model=m_1&to" + "ken=abc"
        self.assertEqual(chat_media.keep(self.cid, display.events({"url": secret})), 0)
        self.assertEqual(self.lines(), [])

    def test_only_a_picture_counts_and_the_home_network_is_not_fetched(self):
        import base64

        good = "data:image/png;base64," + base64.b64encode(picture()).decode()
        bad = "data:image/png;base64," + base64.b64encode(b"<html>").decode()
        self.assertTrue(chat_media._load(good).startswith(b"\xff\xd8"))
        self.assertIsNone(chat_media._load(bad))
        with patch("urllib.request.OpenerDirector.open") as opened:
            self.assertEqual(
                chat_media._load("http://127.0.0.1/a.png"), chat_media.UNCHECKED
            )
            self.assertEqual(
                chat_media._load("http://192.168.0.9/a.png"), chat_media.UNCHECKED
            )
        opened.assert_not_called()

    def test_a_tools_pictures_go_only_to_the_chat_that_asked(self):
        busy = SimpleNamespace(_running_blocking=1, _running_background=0)
        idle = SimpleNamespace(_running_blocking=0, _running_background=0)
        with (
            patch.object(gemini, "_chats", [("asked", busy), ("other", idle)]),
            patch.object(gemini, "_screens", []),
            patch.object(gemini, "_keep_in_background") as keep,
        ):
            gemini.display([{"type": "omarchy.display"}])
        self.assertEqual([c.args[0] for c in keep.call_args_list], ["asked"])


class OneDeviceTests(unittest.IsolatedAsyncioTestCase):
    def speaker(self):
        speaker = satellite_module.Satellite(
            Config(
                provider="gemini", jev_fast_path=False, satellite_host="speaker.test"
            )
        )
        self.addCleanup(speaker._pool.shutdown, wait=False)
        return speaker

    def adapter(self):
        return SimpleNamespace(
            _voice_rms=100.0, _mic_levels=[], _hangup=asyncio.Event()
        )

    async def test_a_phone_call_is_the_users_while_new_or_spoken_to(self):
        ear = gemini.Ear()
        with patch.object(gemini, "_ears", [ear]):
            self.assertFalse(gemini.user_on_phone())
            ear.opened = time.monotonic()
            self.assertTrue(gemini.user_on_phone())
            ear.opened = time.monotonic() - 60
            self.assertFalse(gemini.user_on_phone())
            ear.loud = time.monotonic()
            self.assertTrue(gemini.user_on_phone() and gemini.speech_on_phone())

    async def watch(self, *, phone: bool, here: bool) -> bool:
        """Whether the speaker's conversation ends within a second."""
        speaker, adapter, ear = self.speaker(), self.adapter(), gemini.Ear()

        async def talk():
            while True:
                now = time.monotonic()
                if phone:
                    ear.loud = now
                adapter._mic_levels.append((now, 400.0 if here else 10.0, 0))
                await asyncio.sleep(0.03)

        talking = asyncio.create_task(talk())
        with patch.object(gemini, "_ears", [ear]):
            watch = asyncio.create_task(speaker._phone_watch(adapter, time.monotonic()))
            done, _ = await asyncio.wait([watch], timeout=1.0)
        for task in (talking, watch):
            task.cancel()
        return bool(done)

    async def test_the_speaker_leaves_only_when_both_hear_the_same_speech(self):
        self.assertTrue(await self.watch(phone=True, here=True))
        self.assertFalse(await self.watch(phone=True, here=False))
        self.assertFalse(await self.watch(phone=False, here=True))


class CastInFrontTests(unittest.TestCase):
    """Live 2026-12-26 21:34: "already casting" while the projector showed something else."""

    def cast(self, fronts):
        from contextlib import ExitStack

        from omarchy_ai.display import registry, session, tv_overlay
        from omarchy_ai.execution.actions import casting

        ran = []

        def run(argv, timeout=0):
            ran.append(argv)
            if "am" in argv:
                fronts.pop(0)
                return ActionResult(True, "Starting")
            return ActionResult(True, fronts[0])

        with ExitStack() as stack:
            for target, name, value in (
                (session, "set_starting", None),
                (session, "target", "192.0.2.20"),
                (session, "active", True),
                (session, "read_state", {"state": "connected"}),
                (registry, "mark_connected", None),
                (tv_overlay, "hide_tracking", None),
                (casting.time, "sleep", None),
            ):
                stack.enter_context(patch.object(target, name, return_value=value))
            stack.enter_context(patch.object(casting, "_run", side_effect=run))
            return casting._start_casting("192.0.2.20:5555"), [
                a for a in ran if "am" in a
            ]

    MIRROR = (
        "mResumedActivity: ActivityRecord{1 u0 ai.omarchy.receiver/.MainActivity t1}"
    )
    MODEL = "mResumedActivity: ActivityRecord{2 u0 ai.omarchy.receiver/.HologramActivity t1}"

    def test_the_mirrored_screen_comes_back_to_the_front(self):
        result, opened = self.cast([self.MODEL, self.MIRROR])
        self.assertTrue(result.ok)
        self.assertIn("--activity-clear-top", opened[0])
        self.assertNotIn("signaling_host", opened[0])
        result, opened = self.cast([self.MODEL, self.MODEL])
        self.assertFalse(result.ok)
        result, opened = self.cast([self.MIRROR])
        self.assertEqual((result.ok, opened), (True, []))


class SpeakerWakeTests(unittest.IsolatedAsyncioTestCase):
    async def wakes(self, on_phone: bool) -> list:
        from test_satellite_link import FakeModel, make

        speaker = make(wake_trigger_frames=2)
        self.addCleanup(speaker._pool.shutdown, wait=False)
        speaker._model, speaker._clean_model = FakeModel([0.9, 0.9, 0.9]), None
        speaker._shift_models, begun = [], []
        speaker._begin = lambda woke, proactive=False: (
            begun.append(woke),
            setattr(speaker, "_phase", "talk"),
        )
        speaker._phase = "wake"
        ear = gemini.Ear()
        if on_phone:
            ear.opened = time.monotonic()
        for _ in range(3):
            speaker._wake_frames.put_nowait((b"\0" * 2560, None))
        with patch.object(gemini, "_ears", [ear]):
            loop = asyncio.create_task(speaker._wake_loop())
            await asyncio.sleep(0.4)
            self.assertTrue(speaker._wake_frames.empty())
            loop.cancel()
        return begun

    async def test_the_same_word_opens_one_conversation(self):
        self.assertEqual(await self.wakes(on_phone=False), [True])
        self.assertEqual(await self.wakes(on_phone=True), [])


class PhoneCallTests(unittest.IsolatedAsyncioTestCase):
    """gemini._serve over a real local WebRTC link; only the voice model is a stand-in."""

    setUp = ChatMediaTests.setUp
    lines = ChatMediaTests.lines

    async def call(self, during):
        import contextlib
        import threading

        from aiortc import RTCPeerConnection, RTCSessionDescription

        sent, received = [], []

        class Session:
            async def send_client_content(self, **kwargs):
                sent.append(kwargs)

            async def send_realtime_input(self, **kwargs):
                pass

            async def receive(self):
                await asyncio.Event().wait()
                yield

        @contextlib.asynccontextmanager
        async def connect(*args):
            yield Session()

        async def models(adapter):
            return ["stand-in"]

        phone = RTCPeerConnection()
        phone.addTransceiver("audio", direction="recvonly")
        channel = phone.createDataChannel("events")
        channel.on("message", lambda raw: received.append(json.loads(raw)))
        await phone.setLocalDescription(await phone.createOffer())
        answer = asyncio.get_running_loop().create_future()
        config = Config(provider="gemini", jev_fast_path=False, early_actions=False)
        instructions = {
            "system_instruction": "",
            "tools": [{"function_declarations": []}],
        }
        with (
            patch.object(gemini, "gemini_client", return_value=None),
            patch.object(gemini, "build_live_config", return_value=instructions),
            patch.object(gemini, "live_connect", connect),
            patch.object(gemini.GeminiLiveSession, "_start_models", models),
            patch.object(gemini, "append_session"),
            patch("omarchy_ai.core.agenda.mark_briefed"),
            patch("omarchy_ai.core.alert_clips.prepare_in_background"),
            patch.object(
                chat_media,
                "_load",
                side_effect=lambda src: None if "gone" in src else picture(),
            ),
        ):
            serving = asyncio.create_task(
                gemini._serve(
                    config,
                    phone.localDescription.sdp,
                    answer,
                    threading.Event(),
                    self.cid,
                )
            )
            try:
                sdp = await asyncio.wait_for(answer, 20)
                await phone.setRemoteDescription(
                    RTCSessionDescription(sdp=sdp, type="answer")
                )
                await self.until(lambda: channel.readyState == "open")
                adapter = next(a for cid, a in gemini._chats if cid == self.cid)
                await during(channel, adapter, sent, received)
            finally:
                await phone.close()
                for _, adapter, _ in list(gemini._calls):
                    adapter._hangup.set()
                await asyncio.wait_for(serving, 20)
        self.assertEqual((gemini._chats, gemini._ears, gemini._screens), ([], [], []))

    async def until(self, true):
        for _ in range(200):
            if true():
                return
            await asyncio.sleep(0.05)
        self.fail("nothing happened within 10 s")

    IMAGES = [
        {"src": f"https://a.example/{n}.png", "caption": n}
        for n in ("hook", "gone", "dock")
    ]

    async def test_in_a_typed_chat_pictures_go_into_the_chat(self):
        async def during(channel, adapter, sent, received):
            typed = [{"type": "input_text", "text": "send me pictures"}]
            item = {"type": "message", "role": "user", "content": typed}
            channel.send(json.dumps({"type": "response.item.create", "item": item}))
            await self.until(lambda: "send me pictures" in str(sent))
            self.assertIn(
                "Everything they ask you to send goes into this chat", str(sent)
            )
            show = adapter.extra_tools["show_on_screen"]
            result = await asyncio.to_thread(show, {"images": self.IMAGES})
            self.assertTrue(result.ok, result.message)
            self.assertIn("2 item(s) are in the chat now", result.message)
            self.assertIn("1 other address(es) had no picture", result.message)
            result = await asyncio.to_thread(show, {"images": self.IMAGES[1:2]})
            self.assertFalse(result.ok)
            self.assertFalse(
                any(e["type"].startswith("omarchy.display") for e in received)
            )
            self.assertFalse(gemini.user_on_phone())

        await self.call(during)
        names = [
            a["name"] for line in self.lines() for a in line.get("attachments") or []
        ]
        self.assertEqual(names, ["1 hook.jpg", "2 dock.jpg"])

    async def test_in_a_voice_call_they_are_on_the_screen_and_kept_in_the_chat(self):
        self.cid = conversations.create("phone-voice")

        async def during(channel, adapter, sent, received):
            self.assertTrue(gemini.user_on_phone())
            show = adapter.extra_tools["show_on_screen"]
            result = await asyncio.to_thread(show, {"images": self.IMAGES[:1]})
            self.assertIn("on the phone screen", result.message)
            await self.until(
                lambda: any(e["type"] == "omarchy.display" for e in received)
            )
            await self.until(
                lambda: any(line.get("attachments") for line in self.lines())
            )

        await self.call(during)


class ForgeToolTests(unittest.TestCase):
    """user_tools.run as she calls it: only the tool's own process is a stand-in."""

    def test_search_then_show_all(self):
        from omarchy_ai.execution import user_tools

        forge, last = Forge(online={"cable": [HOOK, DOCK]}), []

        def process(folder, script, input_text="", timeout=0, **kwargs):
            query = json.loads(input_text)
            if query["operation"] == "show":
                last.append(query)
                return SimpleNamespace(
                    returncode=0, stdout='{"shown": true}', stderr=""
                )
            return SimpleNamespace(
                returncode=0, stdout=json.dumps(forge(query)), stderr=""
            )

        schema = {
            "type": "object",
            "properties": {
                "operation": {"type": "string"},
                "query": {"type": "string"},
                "model_ids": {"type": "array", "items": {"type": "string"}},
                "target": {"type": "string"},
            },
        }
        with (
            patch.object(user_tools, "_approved", return_value=Path("/nonexistent")),
            patch.object(
                user_tools,
                "_spec",
                return_value={"name": "forge", "parameters": schema},
            ),
            patch.object(user_tools, "_not_a_choice", return_value=""),
            patch.object(user_tools, "_sandboxed", side_effect=process),
            patch(
                "omarchy_ai.execution.forge_missions.handoff", return_value=None
            ) as mission,
        ):
            found = user_tools.run("forge", {"operation": "search", "query": "cable"})
            self.assertEqual(len(json.loads(found.message)["results"]), 2)
            args = {
                "operation": "playground",
                "model_ids": ["262300", "7223"],
                "target": "projector",
            }
            self.assertTrue(user_tools.run("forge", args).ok)
        mission.assert_not_called()
        self.assertEqual(
            last,
            [
                {
                    "operation": "show",
                    "model_ids": ["m_262300", "m_7223"],
                    "target": "projector",
                }
            ],
        )


class ForgeSearchResultTests(unittest.TestCase):
    def test_a_long_answer_loses_results_not_its_next_step(self):
        from omarchy_ai.execution.user_tools import OUTPUT_CHARS, _listed

        text = _listed(
            {
                "results": [{"n": n, "summary": "x" * 900} for n in range(12)],
                "next": forge_find.CREATE,
            }
        )
        self.assertLessEqual(len(text), OUTPUT_CHARS)
        self.assertEqual(json.loads(text)["next"], forge_find.CREATE)


class SearchLinksTests(unittest.TestCase):
    def test_the_pages_are_kept_apart_from_the_answer(self):
        from omarchy_ai.execution.web_search import _split_pages

        text, pages = _split_pages(
            "Two shops have it. PAGES: https://a.example/x https://b.example/y."
        )
        self.assertEqual(
            (text, pages),
            ("Two shops have it.", ["https://a.example/x", "https://b.example/y"]),
        )
        self.assertEqual(_split_pages("No pages here."), ("No pages here.", []))


if __name__ == "__main__":
    unittest.main()
