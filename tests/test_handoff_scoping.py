"""What a hand-over to a background task carries, and when there is none.

2026-11: 33 background tasks were cancelled by the user. Briefs carried
requests already done (a volume change, a fan), outages went to coding
workers for up to fifty minutes, a restated request that had already run was
"handed over" again, a cancel stopped another conversation's task, a reply to
an announced approval was refused, an answer to a task's question started a
new pass, and a standing watch ran as a task."""

import asyncio
import contextlib
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import no_live_desktop  # noqa: F401 -- no real desktop or device command
from omarchy_ai.core import conversations
from omarchy_ai.execution.actions import ActionResult
from omarchy_ai.runtime import asking, service
from omarchy_ai.runtime.task import Task
from omarchy_ai.voice import escalation, switchboard
from omarchy_ai.voice.escalation import Escalator

from test_task_runtime import RuntimeHarness, ScriptedJev


def judge(gave_up=False, asks_why=False):
    return lambda reply, latest: (gave_up, asks_why)


def session(transcript):
    from omarchy_ai.config import Config
    from omarchy_ai.voice.gemini_live import GeminiLiveSession

    with patch("omarchy_ai.voice.gemini_live.EchoCancellation"):
        s = GeminiLiveSession(Config())
    s._transcript = list(transcript)
    s._switchboard = SimpleNamespace(
        review=lambda tool, args, ctx: switchboard.Verdict("execute", tool, dict(args))
    )
    s._escalator = Escalator(judge())
    s._work_already = lambda since: []  # never the user's agenda or tasks
    return s


@contextlib.contextmanager
def in_conversation(cid):
    token = conversations.CURRENT.set(cid)
    try:
        yield
    finally:
        conversations.CURRENT.reset(token)


class StaleContextTests(unittest.TestCase):
    def test_turns_before_her_last_success_are_context_only(self):
        turns = escalation.Turns(
            ["turn the volume up", "turn on the fan", "open the budget sheet"],
            handled=2,
        )
        goal = escalation.brief(turns, [], "", "2 attempts failed")
        context, asked = goal.split("What the user said", 1)
        self.assertIn("do NOT do them again", context)
        self.assertIn("turn the volume up", context)
        self.assertIn("turn on the fan", context)
        self.assertNotIn("volume", asked)
        self.assertIn("open the budget sheet", asked)
        # The task's own job text (same-job check, request_text) is the live request only.
        self.assertNotIn("volume", service._job_text(goal))
        self.assertIn("budget sheet", service._job_text(goal))

    def test_a_whole_job_hand_over_marks_them_too(self):
        goal = escalation.proactive_goal(
            escalation.Turns(
                [
                    "turn the volume up",
                    "use the March bill",
                    "now make the expense report",
                ],
                handled=1,
            )
        )
        self.assertIn("turn the volume up [already handled", goal)
        self.assertNotIn("March bill [already handled", goal)
        self.assertIn("Current request:\nnow make the expense report", goal)

    def test_the_latest_turn_is_never_marked_handled(self):
        self.assertEqual(
            escalation.Turns(["set the volume and open the sheet"], handled=1).handled,
            0,
        )
        goal = escalation.brief(escalation.Turns(["a", "b"], handled=5), [], "", "x")
        self.assertIn("- b", goal.split("What the user said", 1)[1])

    def test_a_session_marks_what_came_before_its_last_success(self):
        s = session([{"role": "user", "text": "turn the volume up"}])

        async def scenario():
            ses = SimpleNamespace(send_tool_response=AsyncMock())
            with (
                patch(
                    "omarchy_ai.voice.gemini_live.run_action",
                    return_value=ActionResult(True, "volume 60"),
                ),
                patch(
                    "omarchy_ai.voice.gemini_live.LiveSession._current_window",
                    return_value={},
                ),
            ):
                await s._run_call(
                    ses, SimpleNamespace(id="c1", name="set_volume", args={"level": 60})
                )

        asyncio.run(scenario())
        s._transcript += [
            {"role": "assistant", "text": "Done."},
            {"role": "user", "text": "now open the sheet"},
        ]
        with patch.object(conversations, "user_lines_before", return_value=[]):
            turns = s._escalation_turns(s._user_turns()[0])
        self.assertEqual(list(turns), ["turn the volume up", "now open the sheet"])
        self.assertEqual(turns.handled, 1)

    def test_a_typed_message_session_knows_which_earlier_lines_were_handled(self):
        from omarchy_ai.voice import gemini_live

        s = session([{"role": "user", "text": "now open the sheet"}])
        s._transcript = conversations.Transcript.__new__(conversations.Transcript)
        list.__init__(s._transcript, [{"role": "user", "text": "now open the sheet"}])
        s._transcript.conversation = "c-phone"
        earlier = [
            "turn the volume up",
            "turn on the fan",
            "why did the sheet not open?",
        ]

        def lines(cid, before, limit=4, window=1800.0):
            # the fan line came after her last success in that conversation
            return earlier if window == 1800.0 else earlier[2:]

        with (
            patch.dict(gemini_live._LAST_ACTED, {"c-phone": s._started_wall - 60}),
            patch.object(conversations, "user_lines_before", side_effect=lines),
        ):
            turns = s._escalation_turns(["now open the sheet"])
        self.assertEqual(turns.handled, 2)


class OutageTests(unittest.TestCase):
    OUTAGES = [
        "HTTP Error 503: Service Unavailable",
        "error code: 522",
        "camera_snapshot failed: [Errno 111] Connection refused",
        "Remote end closed connection without response",
        "couldn't read the MyApi vault: timed out",
        "Could not get a picture from the driveway camera: timeout",
    ]

    def test_an_outage_is_retried_once_then_told_never_escalated(self):
        for message in self.OUTAGES:
            e = Escalator(judge(gave_up=True))
            e.observe_call("home_device", {"x": 1}, False, message, 1.0)
            self.assertIn("once more", e.take_outage_note(), message)
            self.assertEqual(e.take_outage_note(), "")  # once
            e.observe_call("home_device", {"x": 1}, False, message, 2.0)
            self.assertIn("do not start a background task", e.take_outage_note())
            self.assertFalse(e.pending(3.0), message)
            self.assertIsNone(
                e.due(3.0, ["turn it on"], "It is down, I can't reach it."), message
            )
            self.assertTrue(e.outage_since(0.5))

    def test_an_ordinary_failure_is_not_an_outage(self):
        e = Escalator(judge(gave_up=True))
        e.observe_call(
            "browser_task", {}, False, "Browser task stopped after 2 actions", 1.0
        )
        self.assertEqual(e.take_outage_note(), "")
        self.assertIsNotNone(e.due(2.0, ["open it"], "I can't"))

    def test_the_note_rides_on_the_failed_result(self):
        s = session([{"role": "user", "text": "show me the driveway"}])

        async def scenario():
            ses = SimpleNamespace(send_tool_response=AsyncMock())
            with (
                patch(
                    "omarchy_ai.voice.gemini_live.run_action",
                    return_value=ActionResult(False, "HTTP Error 502: Bad Gateway"),
                ),
                patch(
                    "omarchy_ai.voice.gemini_live.LiveSession._current_window",
                    return_value={},
                ),
            ):
                await s._run_call(
                    ses,
                    SimpleNamespace(
                        id="c1", name="camera_snapshot", args={"camera": "d"}
                    ),
                )
            return ses.send_tool_response.call_args.kwargs[
                "function_responses"
            ].response["message"]

        self.assertIn("failed outside this computer", asyncio.run(scenario()))

    def test_saying_it_is_down_is_not_giving_up_untried(self):
        s = session([])
        s._escalator.observe_call(
            "camera_snapshot", {}, False, "Connection refused", 5.0
        )
        with patch("omarchy_ai.voice.escalation.jev_handed_back") as handed_back:
            asyncio.run(
                s._check_untried(
                    ["show me the camera"], "The camera is not answering.", 1.0
                )
            )
        handed_back.assert_not_called()

    def test_a_guard_refusal_is_not_she_cant(self):
        e = Escalator(judge(gave_up=True))
        e.observe_call(
            "browser_task", {}, False, "Browser task stopped after 2 actions", 1.0
        )
        e.observe_call(
            "type_text",
            {},
            False,
            "Not run: Jev judged type_text wrong for the user's request 'x'.",
            2.0,
        )
        self.assertIsNone(e.due(3.0, ["type it"], "I can't do that."))
        e.observe_call(
            "myapi_send",
            {},
            False,
            "MyApi action not run: Jev did not find an explicit instruction",
            4.0,
        )
        e.observe_call(
            "x", {}, False, "NOT sent: the email has no matching approval", 5.0
        )
        self.assertIsNone(e.due(6.0, ["type it"], "I can't do that."))


class BriefScopeTests(unittest.TestCase):
    def test_a_device_request_does_not_get_the_capability_invariant(self):
        goal = escalation.brief(
            ["turn on the fan"], [], "", "she told the user she could not do it"
        )
        self.assertNotIn("CAPABILITY INVARIANT", goal)
        self.assertIn("omarchy-ai-tool run", goal)
        self.assertIn("Never build API calls by hand", goal)
        self.assertIn("Do not build or install new tools", goal)

    def test_a_missing_capability_keeps_it(self):
        goal = escalation.brief(
            ["water the garden"],
            [],
            "",
            "missing capability: No catalog tool does this",
        )
        self.assertIn("CAPABILITY INVARIANT", goal)
        self.assertNotIn("Do not build or install new tools", goal)

    def test_no_notice_forbids_a_retry_the_user_asks_for(self):
        for kw in ({}, {"existing": True}, {"proactive": True}, {"unbacked": True}):
            text = escalation.notice("t-1", **kw)
            self.assertNotIn("Do not retry it yourself", text)
            self.assertIn("if the user asks you to retry", text)


class RestatedRequestTests(unittest.TestCase):
    def test_a_restated_request_already_done_is_not_handed_over(self):
        seen = []

        def already(latest, reply, work):
            seen.append(work)
            return True

        e = Escalator(
            judge(),
            unbacked=lambda reply, latest: (True, {"claims_action": 0.9}),
            already=already,
        )
        work = ['done 120s ago: schedule_task({"kind": "remind", "at": "18:00"})']
        goal, evidence = e.unbacked(
            50.0, ["remind me at six"], "It is set for six.", since=40.0, work=work
        )
        self.assertIsNone(goal)
        self.assertTrue(evidence["already"])
        self.assertEqual(seen, [work])
        self.assertTrue(e.claimable(51.0))

    def test_without_matching_work_it_is_handed_over(self):
        e = Escalator(
            judge(), unbacked=lambda reply, latest: (True, {}), already=lambda *a: False
        )
        self.assertIsNotNone(
            e.unbacked(50.0, ["remind me at six"], "Done.", work=["something else"])[0]
        )
        e = Escalator(
            judge(),
            unbacked=lambda reply, latest: (True, {}),
            already=lambda *a: self.fail("asked with no work"),
        )
        self.assertIsNotNone(e.unbacked(50.0, ["remind me at six"], "Done.")[0])

    def test_the_session_lists_recent_calls_jobs_and_other_conversations_tasks(self):
        from omarchy_ai.voice.gemini_live import GeminiLiveSession

        s = session([])
        now = time.monotonic()
        s._executed = [
            ("schedule_task", {"kind": "remind"}, now - 100),
            ("list_files", {}, now - 50),
            ("set_volume", {"level": 5}, now - 4000),
        ]
        other = Task(
            id="t-other",
            goal="water the plants",
            workspace="/",
            status="running",
            source="voice",
            conversation="c-elsewhere",
        )
        store = SimpleNamespace(list=lambda n: [other])
        with (
            patch(
                "omarchy_ai.core.agenda.list_jobs",
                return_value=[
                    {
                        "id": "t-ab12",
                        "kind": "watch",
                        "schedule": "every 2 min",
                        "title": "Claude Code approvals",
                        "condition": "it asks for approval",
                    }
                ],
            ),
            patch("omarchy_ai.runtime.task.TaskStore", return_value=store),
        ):
            work = GeminiLiveSession._work_already(s, now - 10)
        self.assertTrue(any("schedule_task" in w for w in work))
        self.assertFalse(
            any("list_files" in w or "set_volume" in w for w in work)
        )  # a read; too old
        self.assertTrue(any("t-ab12" in w and "approval" in w for w in work))
        self.assertTrue(any("t-other" in w for w in work))

    def test_the_claim_check_stops_on_work_that_already_exists(self):
        s = session(
            [
                {"role": "user", "text": "remind me at six"},
                {"role": "assistant", "text": "It is set."},
            ]
        )
        s.CLAIM_SETTLE_SECONDS = 0
        s._task_running = lambda: False
        s._work_already = lambda since: ["done 60s ago: schedule_task({})"]
        s._escalator = Escalator(
            judge(),
            unbacked=lambda r, l: (True, {"claims_action": 0.95, "asks_action": 0.95}),
            already=lambda *a: True,
        )

        async def scenario():
            with patch("omarchy_ai.voice.gemini_live.run_action") as run:
                s._maybe_check_claim()
                while s._bg_tasks:
                    await asyncio.gather(*list(s._bg_tasks))
            return run

        asyncio.run(scenario()).assert_not_called()
        self.assertTrue(s._announcements.empty())


class ServiceTests(RuntimeHarness):
    def setUp(self):
        super().setUp()
        self.rt = self.runtime([], ScriptedJev())
        patch.object(service, "get_runtime", return_value=self.rt).start()
        patch("omarchy_ai.config.load_config").start()
        patch.object(service, "_myapi_job", return_value=False).start()
        patch.object(service, "_scheduled_jobs", return_value=[]).start()
        patch.object(service, "_skill_for", return_value=None).start()
        asking.reset_for_tests()
        self.addCleanup(asking.reset_for_tests)
        self.addCleanup(patch.stopall)

    def task(self, tid, conversation, status="running", **kw):
        task = Task(
            id=tid,
            goal=f"job {tid}",
            workspace=str(self.ws),
            status=status,
            source="voice",
            conversation=conversation,
            **kw,
        )
        self.store.save(task)
        return task

    # 5 -------------------------------------------------------------
    def test_cancel_without_an_id_stops_this_conversations_task_only(self):
        self.task("t-here", "c-here")
        self.task("t-there", "c-there")  # newer, another conversation's
        with in_conversation("c-here"):
            result = service.task_respond({"cancel": True})
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.store.load("t-here").status, "cancelled")
        self.assertEqual(self.store.load("t-there").status, "running")

    def test_cancel_without_an_id_asks_when_unsure(self):
        self.task("t-a", "c-here")
        self.task("t-b", "c-here")
        self.task("t-c", "c-there")
        with in_conversation("c-here"):
            many = service.task_respond({"cancel": True})
        with in_conversation("c-none"):
            none = service.task_respond({"cancel": True})
        self.assertFalse(many.ok)
        self.assertIn("several tasks", many.message)
        self.assertFalse(none.ok)
        for tid in ("t-a", "t-b", "t-c"):
            self.assertEqual(self.store.load(tid).status, "running")
        asking.put_to("t-c", "c-none")  # its card was put to that conversation
        with in_conversation("c-none"):
            self.assertTrue(service.task_respond({"cancel": True}).ok)
        self.assertEqual(self.store.load("t-c").status, "cancelled")

    # 6 -------------------------------------------------------------
    def test_an_approval_announced_here_is_answered_here(self):
        self.task(
            "t-push",
            "c-desk",
            status="waiting_approval",
            pending_approval={"kind": "command", "subject": "git push"},
        )
        with in_conversation("c-speaker"):
            refused = service._in_this_conversation(self.rt, "t-push")
        self.assertIn("belongs to another conversation", refused[1])
        asking.put_to("t-push", "c-speaker")
        with in_conversation("c-speaker"):
            self.assertEqual(
                service._in_this_conversation(self.rt, "t-push"), ("t-push", None)
            )
            self.assertEqual(
                service._in_this_conversation(self.rt, None), ("t-push", None)
            )

    def test_the_session_puts_an_announced_approval_to_its_conversation(self):
        s = session([])
        s._transcript = conversations.Transcript.__new__(conversations.Transcript)
        list.__init__(s._transcript, [])
        s._transcript.conversation = "c-speaker"
        s._still_waiting = lambda entry: True
        s._idle = lambda: True
        sent = AsyncMock()

        async def scenario():
            s._announcements.put_nowait(
                {
                    "outcome": "waiting_approval",
                    "task_id": "t-push",
                    "title": "push",
                    "detail": "git push",
                    "id": "a1",
                }
            )
            runner = asyncio.create_task(
                s._announcer(SimpleNamespace(send_client_content=sent))
            )
            while not sent.called:
                await asyncio.sleep(0.01)
            s._hangup.set()
            await runner

        asyncio.run(scenario())
        self.assertTrue(asking.was_put_to("t-push", "c-speaker"))

    # 7 -------------------------------------------------------------
    def test_the_next_words_after_a_question_answer_it(self):
        task = self.task(
            "t-screen", "c-here", status="waiting_user", question="Which screen?"
        )
        task.budget["question_asked"] = time.time() - 30
        self.store.save(task)
        with (
            in_conversation("c-here"),
            patch.object(
                conversations, "user_lines_before", return_value=["the left one"]
            ),
            patch.object(
                self.rt, "start", side_effect=AssertionError("a new task was started")
            ),
            patch.object(
                self.rt, "respond", return_value={"ok": True, "message": "answered"}
            ) as respond,
        ):
            result = service.start_task({"goal": "show it on the left screen"})
        respond.assert_called_once_with(
            "t-screen", answer="the left one", channel="voice"
        )
        body = json.loads(result.message)
        self.assertTrue(body["answered"])
        self.assertIn("NOT a new task", body["note"])

    def test_after_more_words_a_new_job_is_a_new_job(self):
        task = self.task(
            "t-screen", "c-here", status="waiting_user", question="Which screen?"
        )
        task.budget["question_asked"] = time.time() - 30
        self.store.save(task)
        with (
            in_conversation("c-here"),
            patch.object(service, "_standing_watch", return_value=False),
            patch.object(service, "_same_job", return_value=None),
            patch.object(
                conversations,
                "user_lines_before",
                return_value=["the left one", "and play music"],
            ),
            patch.object(
                self.rt, "start", return_value=Task(id="t-new", goal="g", workspace="/")
            ) as start,
            patch.object(self.rt, "respond") as respond,
        ):
            service.start_task({"goal": "play music"})
        respond.assert_not_called()
        start.assert_called_once()

    # 8 -------------------------------------------------------------
    def test_a_standing_watch_goes_to_the_scheduler(self):
        from omarchy_ai.core.jev import Jev

        answers = {"q": {"p": 0.93}}
        with (
            patch.object(Jev, "ask", return_value=answers) as ask,
            patch.object(
                self.rt, "start", side_effect=AssertionError("a watch ran as a task")
            ),
        ):
            result = service.start_task(
                {"goal": "watch the Claude Code terminal and approve whenever it asks"}
            )
        self.assertFalse(result.ok)
        self.assertIn("schedule_task with kind='watch'", result.message)
        self.assertIn("repeat=true", result.message)
        self.assertIn("approve whenever it asks", ask.call_args.args[0]["request"])
        answers["q"]["p"] = 0.1
        with (
            patch.object(Jev, "ask", return_value=answers),
            patch.object(service, "_same_job", return_value=None),
            patch.object(
                self.rt, "start", return_value=Task(id="t-new", goal="g", workspace="/")
            ) as start,
        ):
            self.assertTrue(service.start_task({"goal": "fix the build"}).ok)
        start.assert_called_once()

    # 4 -------------------------------------------------------------
    def test_a_job_already_scheduled_is_not_started_again(self):
        job = {
            "id": "t-ab12",
            "kind": "remind",
            "title": "Call the plumber",
            "schedule": "once at 18:00",
        }

        class PickJob:
            def ask(self, state, questions, **kw):
                self.criteria = questions["job"]["criteria"]
                return {"job": {"choice": "job:t-ab12", "p": 0.9}}

        jev = PickJob()
        self.assertIs(
            service._same_job(
                self.rt, "remind me to call the plumber at six", jev=jev, jobs=[job]
            ),
            job,
        )
        self.assertIn("Call the plumber", jev.criteria["job:t-ab12"])
        with (
            patch.object(service, "_standing_watch", return_value=False),
            patch.object(service, "_same_job", return_value=job),
            patch.object(self.rt, "start", side_effect=AssertionError("started again")),
        ):
            body = json.loads(
                service.start_task(
                    {"goal": "remind me to call the plumber at six"}
                ).message
            )
        self.assertEqual(body["scheduled"]["id"], "t-ab12")
        self.assertIn("already does this", body["note"])


class EscalateResultTests(unittest.TestCase):
    def run_escalate(self, result):
        s = session([{"role": "user", "text": "watch the terminal"}])
        with (
            patch("omarchy_ai.voice.escalation.jev_wants_self", return_value=False),
            patch("omarchy_ai.voice.escalation.report_failure", return_value=False),
            patch("omarchy_ai.voice.gemini_live.run_action", return_value=result),
        ):
            asyncio.run(
                s._escalate(
                    escalation.brief(["watch the terminal"], [], "", "x"),
                    proactive=True,
                    unbacked=True,
                )
            )
        return s

    def test_a_refused_hand_over_is_hers_to_act_on(self):
        s = self.run_escalate(
            ActionResult(
                False, "NOT started: this is a standing watch ... schedule_task"
            )
        )
        self.assertIn("schedule_task", s._announcements.get_nowait()["notice"])
        self.assertEqual(s._escalated_tasks, [])

    def test_an_answer_or_a_scheduled_job_is_not_tracked_as_a_hand_over(self):
        for body in (
            {"task_id": "t-q", "answered": True, "note": "NOT a new task: answered"},
            {
                "scheduled": {"id": "t-ab12"},
                "existing": True,
                "note": "NOT started: already does this",
            },
        ):
            s = self.run_escalate(ActionResult(True, json.dumps(body)))
            self.assertIn("NOT", s._announcements.get_nowait()["notice"])
            self.assertEqual(s._escalated_tasks, [])
            self.assertFalse(s._escalator.claimable(time.monotonic()))


if __name__ == "__main__":
    unittest.main()
