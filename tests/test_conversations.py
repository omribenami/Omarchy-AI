import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
import unittest.mock
from unittest.mock import patch

import no_live_desktop  # noqa: F401 -- run alone too: no real notification, push or desktop command
from omarchy_ai.core import conversations, skills
from omarchy_ai.phone import server

OPEN_QUESTION = conversations._open_question  # before the conftest fixture swaps it


class ConversationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for target, value in (("DIR", Path(self.tmp.name)), ("_cache", {}), ("_dirty", {})):
            patcher = patch.object(conversations, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(skills, "SKILLS_DIR", Path(self.tmp.name) / "skills")  # conftest.py is pytest-only
        patcher.start()
        self.addCleanup(patcher.stop)
        # No titles from the Gateway in tests, no keyring for redaction.
        for target in ("_maybe_title",):
            patcher = patch.object(conversations, target)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(conversations, "_redact", side_effect=lambda text, speech: text.replace("hunter2", "***"))
        patcher.start()
        self.addCleanup(patcher.stop)
        # conftest.py's no_jev_for_question_cards, for unittest runs too (no network).
        patcher = patch.object(conversations, "_open_question", lambda question: False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tasks = {}

    def lookup(self, task_id):
        return self.tasks.get(task_id)

    def test_each_speaker_keeps_its_own_conversation_and_says_which_it_is(self):
        first = conversations.desktop("satellite", "10.0.0.1")
        conversations.add_line(first, "user", "hello")
        self.assertEqual(conversations.desktop("satellite", "10.0.0.1"), first)
        other = conversations.desktop("satellite", "10.0.0.2")
        self.assertNotEqual(other, first)
        self.assertEqual((conversations.device(first), conversations.device(other)), ("10.0.0.1", "10.0.0.2"))
        self.assertEqual(conversations.device(conversations.create("phone-voice")), "")

    def test_a_call_transcript_lands_in_its_conversation(self):
        cid = conversations.create("phone-voice")
        transcript = conversations.Transcript(cid)
        for role, text in (("user", "turn off "), ("user", "the TV"), ("assistant", "Done."), ("user", "thanks")):
            transcript.append({"role": role, "text": text})
        self.assertEqual(len(transcript), 4)  # still the session's own list
        lines = conversations.get(cid, self.lookup)["lines"]
        self.assertEqual([(l["role"], l["text"]) for l in lines],
                         [("user", "turn off the TV"), ("assistant", "Done."), ("user", "thanks")])
        conversations._cache.clear()  # what was saved to disk
        self.assertEqual(len(conversations.get(cid, self.lookup)["lines"]), 3)

    def test_passwords_are_masked_in_the_joined_line(self):
        cid = conversations.create("phone-text")
        conversations.add_line(cid, "user", "the password is hun")
        conversations.add_line(cid, "user", "ter2")
        self.assertEqual(conversations.get(cid, self.lookup)["lines"][0]["text"], "the password is ***")

    def test_task_cards_come_back_and_only_the_open_one_waits(self):
        cid = conversations.create("phone-voice")
        conversations.add_line(cid, "user", "email Chris")
        task = SimpleNamespace(id="t1", conversation=cid, status="waiting_user", question="Send it?",
                               pending_approval=None, result="")
        self.tasks["t1"] = task
        conversations.task_event(task, "waiting_user")
        conv = conversations.get(cid, self.lookup)
        card = conv["lines"][-1]
        self.assertEqual((card["role"], card["kind"], card["status"], card["question"]),
                         ("card", "question", "waiting", "Send it?"))
        self.assertEqual(conversations.summaries(self.lookup)["waiting"], 1)
        task.status, task.result = "certified", "Sent the reply to Chris."
        conversations.task_event(task, "certified")
        lines = conversations.get(cid, self.lookup)["lines"]
        self.assertEqual([l.get("status") for l in lines if l["role"] == "card"], ["done", "done"])
        self.assertEqual(lines[-1]["text"], "Sent the reply to Chris.")
        self.assertEqual(conversations.summaries(self.lookup)["waiting"], 0)

    def test_an_approval_card_waits_for_that_exact_request(self):
        cid = conversations.create("phone-text")
        task = SimpleNamespace(id="t2", conversation=cid, status="waiting_approval", question=None, result="",
                               pending_approval={"fingerprint": "fp1", "subject": "git push", "risk": "ELEVATED",
                                                 "reasons": ["publishes commits"]})
        self.tasks["t2"] = task
        conversations.task_event(task, "waiting_approval")
        card = conversations.get(cid, self.lookup)["lines"][-1]
        self.assertEqual((card["kind"], card["fingerprint"], card["risk"], card["status"]),
                         ("approval", "fp1", "ELEVATED", "waiting"))
        task.pending_approval = {"fingerprint": "fp2"}
        self.assertEqual(conversations.get(cid, self.lookup)["lines"][-1]["status"], "done")

    def test_progress_event_adds_a_highlight_to_its_own_chat(self):
        cid = conversations.create("phone-text")
        task = SimpleNamespace(id="t-progress", conversation=cid, status="running", phase="browser:work",
                               steps=[{"n": 2, "executor": "WORKFLOW_AGENT", "role": "work",
                                       "outcome": "running", "claim": ""}])
        conversations.task_event(task, "progress")
        card = conversations.get(cid, self.lookup)["lines"][-1]
        self.assertEqual(card["kind"], "progress")
        self.assertEqual(card["text"], "Working on it…")  # the worker's name is not news for the user

    def test_progress_event_uses_the_runtime_live_stage_when_available(self):
        cid = conversations.create("phone-text")
        task = SimpleNamespace(id="t-stage", conversation=cid, status="running",
                               phase="status:Step 2: Fetching October receipt", steps=[])
        conversations.task_event(task, "progress")
        self.assertEqual(conversations.get(cid, self.lookup)["lines"][-1]["text"],
                         "Step 2: Fetching October receipt")

    def test_read_reconciles_missing_terminal_event_without_mutating_history(self):
        cid = conversations.create("phone-text")
        task = SimpleNamespace(id="t-ended", conversation=cid, status="running",
                               phase="status:Choosing next action", steps=[], result="")
        self.tasks[task.id] = task
        conversations.task_event(task, "progress")
        for status in ("certified", "unverified", "failed", "cancelled"):
            task.status, task.result = status, "Final outcome"
            for _ in range(2):
                lines = conversations.get(cid, self.lookup)["lines"]
                self.assertEqual(len(lines), 2)
                self.assertEqual((lines[-1]["kind"], lines[-1]["event"], lines[-1]["text"]),
                                 ("result", status, "Final outcome"))
        self.assertEqual(len(conversations._load(cid)["lines"]), 1)

    def test_read_refreshes_progress_from_persisted_task(self):
        cid = conversations.create("phone-text")
        task = SimpleNamespace(id="t-live", conversation=cid, status="running",
                               phase="status:Choosing next action", steps=[], result="")
        self.tasks[task.id] = task
        conversations.task_event(task, "progress")
        task.phase = "status:Verifying saved changes"
        self.assertEqual(conversations.get(cid, self.lookup)["lines"][-1]["text"],
                         "Verifying saved changes")
        task.status, task.question = "waiting_user", "Which account?"
        card = conversations.get(cid, self.lookup)["lines"][-1]
        self.assertEqual((card["kind"], card["status"], card["question"]),
                         ("question", "waiting", "Which account?"))

    # 2026-10-26 15:08, "mirror the screen to the living-room TV": what the phone's chat got.
    WHICH_SCREEN = ("I need your input to continue: מצאתי את הטלוויזיה בסלון, אבל השיקוף עדיין לא התחיל. "
                    "**איזה מסך לשקף — הטלפון, המחשב או מכשיר אחר?**\n\nSUMMARY: Identified the living-room TV; "
                    "awaiting source clarification.\nFILES CHANGED: None.\nTESTS RUN: `adb devices -l` — device\n"
                    "RISKS: none\nCOMMANDS THAT DID IT:")

    def test_a_question_card_is_just_the_question_in_the_users_language(self):
        cid = conversations.create("desktop-voice")
        task = SimpleNamespace(id="t-q", conversation=cid, status="waiting_user", question=self.WHICH_SCREEN,
                               pending_approval=None, result="", certification={})
        self.tasks[task.id] = task
        conversations.task_event(task, "waiting_user")
        card = conversations.get(cid, self.lookup)["lines"][-1]
        self.assertEqual(card["question"], "מצאתי את הטלוויזיה בסלון, אבל השיקוף עדיין לא התחיל. "
                                           "איזה מסך לשקף — הטלפון, המחשב או מכשיר אחר?")
        self.assertEqual(card["text"], "")  # Flux shows the question once
        self.assertEqual(card["status"], "waiting")  # still matched to the task's raw question

    def test_results_are_short_and_plain(self):
        from omarchy_ai.runtime import questions
        self.assertEqual(questions.result_text("The **light** is on.\n\nSUMMARY: x\nFILES CHANGED: none\n\n"
                                               "Not verified: Jev did not certify it."), "The light is on. (Not verified.)")
        self.assertEqual(questions.result_text("I could not complete this: Jev judged that the acceptance criteria "
                                               "are not met."), "I could not complete this.")
        long = " ".join(f"Sentence number {i} says something." for i in range(40))
        self.assertLessEqual(len(questions.result_text(long)), 280)
        self.assertTrue(questions.result_text(long).endswith("."))

    def test_identical_consecutive_cards_are_not_repeated(self):
        cid = conversations.create("phone-text")
        task = SimpleNamespace(id="t-c", conversation=cid, status="cancelled", result="Cancelled by the user.")
        conversations.task_event(task, "cancelled")
        conversations.task_event(task, "cancelled")
        cards = [l for l in conversations._load(cid)["lines"] if l["role"] == "card"]
        self.assertEqual([c["text"] for c in cards], ["Cancelled by the user."])

    def test_runtime_plumbing_does_not_become_cards(self):
        cid = conversations.create("desktop-voice")
        task = SimpleNamespace(id="t-p", conversation=cid, status="running", steps=[],
                               goal="תשקפי את המסך בטלוויזיה של הסלון", question=None, result="",
                               pending_approval=None, certification={})
        self.tasks[task.id] = task
        for phase in ("starting", "status:Sending to Jev: planning", "status:Planning the task",
                      "status:Sending to Jev: choosing tools", "status:Jev decision: WORKFLOW AGENT",
                      "status:Workflow Agent", "status:Codex", "status:Codex is working",
                      "status:Choosing next action", "status:Running adb devices", "status:Still working: starting."):
            task.phase = phase
            conversations.task_event(task, "progress")
        task.phase = "status:Step 2: Fetching October receipt"  # a real stage
        conversations.task_event(task, "progress")
        conversations.task_event(task, "progress")
        texts = [l["text"] for l in conversations._load(cid)["lines"] if l["role"] == "card"]
        self.assertEqual(texts, ["עובדת על זה…", "Step 2: Fetching October receipt"])
        # After a question, the next stretch of work gets its own "working on it".
        task.status, task.question = "waiting_user", self.WHICH_SCREEN
        conversations.task_event(task, "waiting_user")
        task.status, task.question, task.phase = "running", None, "status:Codex is working"
        conversations.task_event(task, "progress")
        kinds = [l["kind"] for l in conversations._load(cid)["lines"] if l["role"] == "card"]
        self.assertEqual(kinds, ["progress", "progress", "question", "progress"])

    def test_interrupted_task_explains_why_its_chat_stopped_moving(self):
        cid = conversations.create("phone-text")
        task = SimpleNamespace(id="t-interrupted", conversation=cid, status="interrupted", result="")
        conversations.task_event(task, "interrupted")
        card = conversations.get(cid, self.lookup)["lines"][-1]
        self.assertEqual(card["kind"], "result")
        self.assertIn("restarted", card["text"])

    def test_a_task_without_a_conversation_adds_nothing(self):
        conversations.task_event(SimpleNamespace(id="t3", conversation="", status="failed", result="x"), "failed")
        self.assertEqual(conversations.summaries(self.lookup)["conversations"], [])

    def test_list_is_newest_first_and_hides_empty_talks(self):
        first, empty, second = (conversations.create(s) for s in ("phone-text", "phone-voice", "desktop-voice"))
        conversations.add_line(first, "user", "one")
        time.sleep(0.01)
        conversations.add_line(second, "user", "two")
        rows = conversations.summaries(self.lookup)["conversations"]
        self.assertEqual([r["id"] for r in rows], [second, first])
        self.assertEqual(rows[0]["preview"], "two")
        self.assertTrue(conversations.delete(first))
        self.assertEqual([r["id"] for r in conversations.summaries(self.lookup)["conversations"]], [second])
        self.assertIsNone(conversations.get("../../etc/passwd", self.lookup))

    def test_context_for_a_reopened_conversation(self):
        cid = conversations.create("phone-text")
        conversations.add_line(cid, "user", "my colour is teal")
        conversations.add_line(cid, "assistant", "Noted.")
        self.assertEqual(conversations.context(cid), "User: my colour is teal\nOmarchy: Noted.")

    def test_a_saved_skill_is_noted_in_the_talk_it_happened_in(self):
        from omarchy_ai.core import skills
        cid, other, heard = conversations.create("phone-text"), conversations.create("phone-text"), []
        conversations.add_line(cid, "user", "save that as a skill")
        with patch.object(conversations, "NOTE_LISTENERS", [lambda c, text: heard.append((c, text))]):
            token = conversations.CURRENT.set(cid)
            try:
                skills.save("water-plants", "Water the plants for five minutes.", "1. Open the valve\n2. Close it")
                skills.save("water-plants", "Water the plants for five minutes.", "1. Open the valve\n2. Wait\n3. Close it")
            finally:
                conversations.CURRENT.reset(token)
            skills.save("feed-the-cat", "Fill the cat's bowl when it is empty.", "1. Open the feeder\n2. Fill the bowl", conversation="")
        notes = [l for l in conversations.get(cid, self.lookup)["lines"] if l["role"] == "card"]
        self.assertEqual([(n["kind"], n["text"], n["status"]) for n in notes],
                         [("note", "Skill created: water-plants", "done"),
                          ("note", "Skill updated: water-plants (revision 2)", "done")])
        self.assertEqual(conversations.get(other, self.lookup)["lines"], [])
        self.assertEqual(heard[-1], ("", "Skill created: feed-the-cat"))  # no saved talk: listeners only
        self.assertIn("[Note] Skill created: water-plants", conversations.context(cid))

    def test_an_open_question_is_marked_so_no_yes_or_no_is_offered(self):
        from omarchy_ai.core import jev
        asked = []

        def gateway(state, questions, timeout=8):
            asked.append(state)
            return {"answers": {"yes_no": {"type": "boolean", "probability": 0.9 if "Shall" in state else 0.1}}}

        def down(state, questions, timeout=8):
            raise RuntimeError("HTTP 503")
        fresh = OPEN_QUESTION  # the module's own function; a fixture swaps it out for every test
        # Earlier tests that simulate a Gateway outage leave the shared breaker open.
        with patch.object(jev, "BREAKER", jev._Breaker()), patch.object(jev.Jev, "_client", lambda self: gateway):
            self.assertTrue(fresh("Can you tell me more precisely what you want done?"))
            self.assertFalse(fresh("Shall I restart the bar now?"))
            self.assertFalse(fresh(" "))
        with patch.object(jev, "BREAKER", jev._Breaker()), patch.object(jev.Jev, "_client", lambda self: down):
            self.assertFalse(fresh("Which file?"))
        self.assertEqual(len(asked), 2)

    def test_chat_attachments_are_scoped_persisted_and_deleted_with_the_chat(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(conversations, "ATTACHMENTS_DIR", Path(tmp) / "files"):
            cid = conversations.create("phone-text")
            meta = conversations.store_attachment(cid, "../photo.png", "image/png", b"picture")
            self.assertEqual(conversations.attachment(cid, meta["id"])[0].read_bytes(), b"picture")
            conversations.add_line(cid, "user", "What is this?", [meta])
            saved = conversations.get(cid, self.lookup)["lines"][-1]
            self.assertEqual(saved["attachments"][0]["name"], "photo.png")
            path, found = conversations.attachment(cid, meta["id"])
            self.assertEqual((path.read_bytes(), found["mime"]), (b"picture", "image/png"))
            self.assertIsNone(conversations.attachment("../../etc", meta["id"]))
            self.assertTrue(conversations.delete(cid))
            self.assertFalse(path.exists())

    def test_an_attachment_with_a_long_name_outside_ascii_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(conversations, "ATTACHMENTS_DIR", Path(tmp) / "files"):
            cid = conversations.create("phone-text")
            meta = conversations.store_attachment(cid, "א" * 170 + ".pdf", "application/pdf", b"document")
            path, found = conversations.attachment(cid, meta["id"])
            self.assertEqual(path.read_bytes(), b"document")
            self.assertRegex(found["name"], r"^א{100,}\.pdf$")

    def test_desktop_sessions_close_together_share_a_conversation(self):
        first = conversations.desktop()
        conversations.add_line(first, "user", "hi")
        self.assertEqual(conversations.desktop(), first)
        with patch.object(conversations, "DESKTOP_GAP", -1):
            self.assertNotEqual(conversations.desktop(), first)

    def test_a_speaker_talk_picked_up_on_the_phone_is_held_on_the_phone(self):
        # Live 2026-11-04: a task started from the phone in a talk begun at
        # the speaker asked its question on the speaker.
        cid = conversations.desktop("satellite", "speaker-host")
        conversations.add_line(cid, "user", "hi")
        self.assertEqual(conversations.continue_or_create(cid, "phone-voice"), cid)
        self.assertEqual(conversations.source(cid), "phone-voice")
        self.assertEqual(conversations.device(cid), "speaker-host")
        self.assertEqual(conversations.desktop("satellite", "speaker-host"), cid)  # back at the speaker
        self.assertEqual(conversations.source(cid), "satellite")

    def test_notifications_point_to_their_conversation(self):
        conversations.notified("Omarchy AI · Approval: Omarchy task needs approval", "c1")
        self.assertEqual(conversations.for_notification("Omarchy AI · Approval: Omarchy task needs approval"), "c1")
        self.assertIsNone(conversations.for_notification("other"))

    def test_phone_api(self):
        cid = conversations.create("phone-text")
        conversations.add_line(cid, "user", "hello")
        with patch.object(conversations, "_task_lookup", return_value=self.lookup), \
                patch("omarchy_ai.execution.flux_approve.available", return_value=True):
            status, body = server.conversation_get("/api/conversations", {})
            self.assertEqual((status, body["conversations"][0]["id"]), (200, cid))
            status, body = server.conversation_get(f"/api/conversations/{cid}", {})
            self.assertEqual((status, body["lines"][0]["text"], body["fingerprint"]), (200, "hello", True))
            self.assertEqual(server.conversation_get("/api/conversations/nope-nope-nope", {})[0], 404)
            conversations.notified("Omarchy AI · Omarchy task done ✓", cid)
            status, body = server.conversation_get("/api/conversations/for-notification",
                                                   {"title": ["Omarchy AI · Omarchy task done ✓"]})
            self.assertEqual((status, body), (200, {"id": cid}))


class TitleTests(unittest.TestCase):
    def test_title_comes_from_the_gateway_model(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(conversations, "DIR", Path(tmp)), \
                patch.object(conversations, "_cache", {}), patch.object(conversations, "_dirty", {}), \
                patch.object(conversations, "_redact", side_effect=lambda text, speech: text):
            cid = conversations.create("phone-text")
            with patch.object(conversations, "_maybe_title"):
                conversations.add_line(cid, "user", "reply to Chris about the flooring quote")
                conversations.add_line(cid, "assistant", "Sent.")
            with patch("omarchy_ai.voice.omarchy.GatewayClient") as client, \
                    patch("omarchy_ai.config.load_config"):
                client.return_value.complete_json.return_value = {"title": '"Flooring quote reply to Chris."'}
                conversations._title(cid)
            self.assertEqual(conversations.get(cid, lambda _: None)["title"], "Flooring quote reply to Chris")

    def test_a_title_made_too_late_does_not_bring_a_deleted_chat_back(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(conversations, "DIR", Path(tmp)), \
                patch.object(conversations, "ATTACHMENTS_DIR", Path(tmp) / "files"), \
                patch.object(conversations, "_cache", {}), patch.object(conversations, "_dirty", {}):
            cid = conversations.create("phone-text")

            def deleted_meanwhile(*_args, **_kwargs):
                conversations.delete(cid)
                return {"title": "Flooring quote"}

            with patch("omarchy_ai.voice.omarchy.GatewayClient") as client, \
                    patch("omarchy_ai.config.load_config"):
                client.return_value.complete_json.side_effect = deleted_meanwhile
                conversations._title(cid)
            self.assertFalse(conversations.exists(cid))


if __name__ == "__main__":
    unittest.main()


class ScopedApprovalTests(unittest.TestCase):
    """2026-09-30: "approved" typed in one chat answered another chat's email task."""

    def setUp(self):
        from omarchy_ai.runtime.task import Task, TaskStore
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for target, value in (("DIR", root / "conversations"), ("_cache", {}), ("_dirty", {}), ("_carded", set())):
            patcher = patch.object(conversations, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target in ("_maybe_title",):
            patcher = patch.object(conversations, target)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(conversations, "_redact", side_effect=lambda text, speech: text)
        patcher.start()
        self.addCleanup(patcher.stop)
        from omarchy_ai.execution import user_tools
        patcher = patch.object(user_tools, "INSTALL_REQUESTS", root / "installs.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.store = TaskStore(root / "tasks")
        self.runtime = SimpleNamespace(store=self.store, respond=unittest.mock.MagicMock(
            return_value={"ok": True, "message": "resumed"}))
        patcher = patch("omarchy_ai.runtime.service.get_runtime", return_value=self.runtime)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.here, self.there = conversations.create("phone-text"), conversations.create("phone-voice")
        self.Task = Task

    def respond(self, conversation, **args):
        from omarchy_ai.runtime import service
        token = conversations.CURRENT.set(conversation)
        try:
            return service.task_respond(args)
        finally:
            conversations.CURRENT.reset(token)

    def test_another_conversations_request_is_not_answered(self):
        self.store.save(self.Task(id="chris", goal="email Chris", workspace="/", status="waiting_user",
                                  question="Send it?", conversation=self.there))
        result = self.respond(self.here, approve=True)
        self.assertFalse(result.ok)
        self.assertIn("nothing in this conversation waits", result.message)
        result = self.respond(self.here, approve=True, task_id="chris")
        self.assertFalse(result.ok)
        self.assertIn("another conversation", result.message)
        self.runtime.respond.assert_not_called()

    def test_the_one_request_of_this_conversation_is_answered(self):
        self.store.save(self.Task(id="chris", goal="email Chris", workspace="/", status="waiting_user",
                                  question="Send it?", conversation=self.here))
        self.assertTrue(self.respond(self.here, approve=True).ok)
        self.runtime.respond.assert_called_once_with("chris", approve=True, answer=None, channel="voice")

    def test_a_tool_install_is_a_card_and_yes_sends_the_fingerprint_prompt(self):
        from omarchy_ai.execution import user_tools
        rid = user_tools._open_install_request("smart_home", "installs smart_home")
        with patch("omarchy_ai.core.outbox._chat") as notify, patch("omarchy_ai.core.outbox._push") as push, \
                patch("omarchy_ai.execution.flux_approve.available", return_value=True):
            conversations.sync_installs()
            conversations.sync_installs()  # once only
        notify.assert_called_once()
        push.assert_called_once()
        system = notify.call_args.args[2]
        card = conversations.get(system, lambda _: None)["lines"][-1]
        self.assertEqual((card["kind"], card["status"], card["fingerprint"]), ("approval", "waiting", rid))
        with patch("omarchy_ai.execution.flux_approve.available", return_value=True), \
                patch("omarchy_ai.phone.server._fingerprint_install") as prompt:
            result = self.respond(system, approve=True)
            deadline = time.monotonic() + 5  # it is sent from a thread of its own
            while not prompt.called and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertTrue(result.ok)
        self.assertIn("fingerprint prompt", result.message)
        prompt.assert_called_once()
        user_tools.decide_install(rid, True, "approved with a fingerprint on the phone")
        self.assertEqual(conversations.get(system, lambda _: None)["lines"][-1]["status"], "done")
