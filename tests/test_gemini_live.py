import asyncio
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

import no_live_desktop
from google.genai import types
from omarchy_ai.config import Config
from omarchy_ai.execution.actions import ActionResult
from omarchy_ai.voice.gemini_live import (
    MAX_TOOL_RESPONSE_CHARS,
    GeminiLiveSession,
    StuckTurn,
    _bounded_tool_message,
    build_live_config,
)
from omarchy_ai.voice import fallback, switchboard

# Dispatch tests below are about the pipeline, not Jev: the switchboard lets
# every call run (its own policy is tested in test_switchboard.py).
_pass = patch.object(switchboard.Switchboard, "review",
                     lambda self, tool, args, ctx: switchboard.Verdict("execute", tool, dict(args)))


_no_session_probe, _restore_session_probe = no_live_desktop.without_session_probe()


def setUpModule():
    _pass.start()
    _no_session_probe()


def tearDownModule():
    _pass.stop()
    _restore_session_probe()


class GeminiTests(unittest.IsolatedAsyncioTestCase):
    async def test_confident_whole_task_route_starts_runtime_without_model_nudge(self):
        adapter = GeminiLiveSession(Config())
        adapter._transcript = [
            {"role": "user", "text": "Use the saved rules and stop before submission."},
            {"role": "assistant", "text": "Understood."},
            {"role": "user", "text": "Create this month's report now."},
        ]
        adapter._utterance = ["Create this month's report now."]
        adapter._last_user_speech = time.monotonic() - 2

        async def run_once():
            with patch('omarchy_ai.voice.jev_fast.judge',
                       return_value=(None, {"route": "whole_task", "p": 0.97})), \
                    patch.object(adapter, '_escalate', new=AsyncMock()) as handoff:
                worker = asyncio.create_task(adapter._fast_path())
                for _ in range(100):
                    if handoff.await_count:
                        break
                    await asyncio.sleep(.01)
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
                return handoff

        handoff = await run_once()
        handoff.assert_awaited_once()
        goal = handoff.await_args.args[0]
        self.assertIn("stop before submission", goal)
        self.assertIn("Create this month's report now", goal)

    async def test_whole_task_route_hands_off_from_point_eight(self):
        # Journal 2026-10-05 16:04:49: "ssh to the server and find it there" scored 0.81 and stayed with her.
        for p, expected in ((0.81, 1), (0.79, 0)):
            adapter = GeminiLiveSession(Config())
            adapter._utterance = ["Connect to the server and find the folder there."]
            adapter._last_user_speech = time.monotonic() - 2
            with patch('omarchy_ai.voice.jev_fast.judge',
                       return_value=(None, {"route": "whole_task", "p": p})), \
                    patch.object(adapter, '_escalate', new=AsyncMock()) as handoff:
                worker = asyncio.create_task(adapter._fast_path())
                await asyncio.sleep(.2)
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            self.assertEqual(handoff.await_count, expected, p)

    async def test_non_whole_task_route_does_not_start_runtime(self):
        adapter = GeminiLiveSession(Config())
        adapter._utterance = ["Open the documentation page."]
        adapter._last_user_speech = time.monotonic() - 2
        with patch('omarchy_ai.voice.jev_fast.judge',
                   return_value=(None, {"route": "web", "p": 0.99})), \
                patch.object(adapter, '_escalate', new=AsyncMock()) as handoff:
            worker = asyncio.create_task(adapter._fast_path())
            await asyncio.sleep(.15)
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        handoff.assert_not_awaited()

    def test_tool_results_are_bounded_before_sending_to_gemini(self):
        message = "start" + "x" * 500_000 + "end"
        bounded = _bounded_tool_message(message)
        self.assertEqual(len(bounded), MAX_TOOL_RESPONSE_CHARS)
        self.assertTrue(bounded.startswith("start"))
        self.assertTrue(bounded.endswith("end"))
        self.assertIn("tool result truncated", bounded)

    async def test_a_hung_window_lookup_does_not_hold_a_tool_back(self):
        # 2026-10-10: hyprctl hung 10s (dead compositor) in front of every
        # tool call, so a smart-home light took 11s.
        import threading
        import time
        for is_user_tool, limit in ((True, 0.2), (False, 1.0)):
            release = threading.Event()
            adapter = GeminiLiveSession(Config())
            session = SimpleNamespace(send_tool_response=AsyncMock())
            call = types.FunctionCall(id="fast", name="list_windows", args={})
            with patch('omarchy_ai.voice.gemini_live.run_action', return_value=ActionResult(True, "done")), \
                    patch('omarchy_ai.voice.gemini_live.user_tools.exists', return_value=is_user_tool), \
                    patch('omarchy_ai.voice.gemini_live.LiveSession._current_window',
                          side_effect=lambda: release.wait(10) and {}):
                started = time.monotonic()
                await adapter._run_call(session, call)
                elapsed = time.monotonic() - started
                release.set()
            self.assertLess(elapsed, limit)
            reply = session.send_tool_response.call_args.kwargs['function_responses']
            self.assertEqual((reply.response['ok'], reply.response['message']), (True, "done"))
            self.assertEqual(adapter._action_log[-1]["window"], {})

    async def test_oversized_action_result_is_bounded_on_live_session(self):
        adapter = GeminiLiveSession(Config())
        session = SimpleNamespace(send_tool_response=AsyncMock())
        call = types.FunctionCall(id="large", name="list_windows", args={})
        message = "start" + "x" * 500_000 + "end"
        with patch('omarchy_ai.voice.gemini_live.run_action',
                   return_value=ActionResult(True, message)), \
                patch('omarchy_ai.voice.gemini_live.LiveSession._current_window', return_value={}):
            await adapter._run_call(session, call)
        reply = session.send_tool_response.call_args.kwargs['function_responses']
        self.assertTrue(reply.response['ok'])
        self.assertEqual(len(reply.response['message']), MAX_TOOL_RESPONSE_CHARS)
        self.assertIn("tool result truncated", reply.response['message'])

    async def test_myapi_result_is_refined_with_original_request(self):
        adapter = GeminiLiveSession(Config())
        session = SimpleNamespace(send_tool_response=AsyncMock())
        call = types.FunctionCall(id="myapi", name="myapi_call", args={
            "service": "gmail", "path": "/messages/1"
        })
        with patch.object(adapter, '_switchboard_context',
                          return_value=SimpleNamespace(request="What did Chris say?")), \
                patch('omarchy_ai.voice.gemini_live.run_action',
                      return_value=ActionResult(True, '{"body":"Monday works"}')), \
                patch('omarchy_ai.voice.gemini_live.refine_myapi_result',
                      return_value='{"jev_refined":true,"answer":"Chris said Monday works."}') as refine, \
                patch('omarchy_ai.voice.gemini_live.LiveSession._current_window', return_value={}):
            await adapter._run_call(session, call)
        refine.assert_called_once_with(
            adapter.config, "What did Chris say?", '{"body":"Monday works"}'
        )
        reply = session.send_tool_response.call_args.kwargs['function_responses']
        # Ranked inside its fence (plan 2.1): still marked untrusted.
        self.assertEqual(reply.response['message'],
                         '<untrusted source="gmail" kind="external">\n'
                         '{"jev_refined":true,"answer":"Chris said Monday works."}\n</untrusted>')

    async def test_myapi_refinement_failure_preserves_bounded_raw_result(self):
        adapter = GeminiLiveSession(Config())
        session = SimpleNamespace(send_tool_response=AsyncMock())
        call = types.FunctionCall(id="myapi", name="myapi_call", args={
            "service": "gmail", "path": "/messages/1"
        })
        raw = "x" * 500_000
        with patch.object(adapter, '_switchboard_context',
                          return_value=SimpleNamespace(request="Read it")), \
                patch('omarchy_ai.voice.gemini_live.run_action',
                      return_value=ActionResult(True, raw)), \
                patch('omarchy_ai.voice.gemini_live.refine_myapi_result',
                      side_effect=RuntimeError("offline")), \
                patch('omarchy_ai.voice.gemini_live.LiveSession._current_window', return_value={}):
            await adapter._run_call(session, call)
        reply = session.send_tool_response.call_args.kwargs['function_responses']
        self.assertTrue(reply.response['ok'])
        self.assertEqual(len(reply.response['message']), MAX_TOOL_RESPONSE_CHARS)
        self.assertIn("tool result truncated", reply.response['message'])

    def test_config_waits_for_action_results_and_preserves_shared_context(self):
        with patch('omarchy_ai.voice.live.load_preferences', return_value=['Type English']), patch('omarchy_ai.voice.live.load_recent_context', return_value='old task'):
            config = types.LiveConnectConfig(**build_live_config(Config()))
        self.assertIn('Type English', config.system_instruction)
        self.assertIn('NOT pending tasks', config.system_instruction)
        declarations = config.tools[0].function_declarations
        self.assertIn('end_conversation', [d.name for d in declarations])
        by_name = {d.name: d.behavior for d in declarations}
        # desktop_task/browser_task run 25-90s (see their tool descriptions)
        # and must be NON_BLOCKING so the server keeps generating audio while
        # they run instead of freezing the whole session on them -- see
        # gemini_live.NON_BLOCKING_ACTIONS. Every other tool stays BLOCKING:
        # those are fast, and several (e.g. focus_window before type_text)
        # depend on the model actually seeing the prior result before
        # deciding what to call next.
        self.assertEqual(by_name['desktop_task'], 'NON_BLOCKING')
        self.assertEqual(by_name['browser_task'], 'NON_BLOCKING')
        # run_mission narrates through the session while it acts.
        self.assertEqual(by_name['run_mission'], 'NON_BLOCKING')
        # Slow tools are background "sub-agents" so the user can always keep
        # talking (measured up to 11.2s for myapi_call while she sat frozen).
        from omarchy_ai.voice.gemini_live import NON_BLOCKING_ACTIONS
        for slow in ('describe_screen', 'start_casting', 'list_commands', 'check_assistant_updates'):
            # With the tool picker the catalog ones are reached through use_tool.
            self.assertEqual(by_name.get(slow, by_name.get('use_tool')), 'NON_BLOCKING', slow)
        # Fast chained steps still wait: the next call depends on the result.
        for chained in ('focus_window', 'type_text', 'press_key', 'list_windows'):
            self.assertEqual(by_name[chained], 'BLOCKING', chained)
        self.assertTrue(all(
            behavior == 'BLOCKING' for name, behavior in by_name.items()
            if name not in NON_BLOCKING_ACTIONS
        ))

    def test_noise_resistant_vad_still_allows_user_interruptions(self):
        config = types.LiveConnectConfig(**build_live_config(Config()))
        realtime = config.realtime_input_config
        self.assertEqual(realtime.activity_handling, types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS)
        vad = realtime.automatic_activity_detection
        self.assertFalse(vad.disabled)
        self.assertEqual(vad.start_of_speech_sensitivity, types.StartSensitivity.START_SENSITIVITY_LOW)
        self.assertEqual(vad.end_of_speech_sensitivity, types.EndSensitivity.END_SENSITIVITY_LOW)
        self.assertEqual(vad.prefix_padding_ms, 300)
        self.assertEqual(vad.silence_duration_ms, 600)

    async def test_receive_crosses_turns_and_deduplicates_calls(self):
        adapter = GeminiLiveSession(Config())
        count = 0
        async def receive():
            nonlocal count
            count += 1
            if count == 3:
                adapter._hangup.set()
            yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[types.FunctionCall(id='1', name='list_windows', args={})]))
        await adapter._receive(SimpleNamespace(receive=receive))
        self.assertEqual(count, 3)
        self.assertEqual(adapter._calls.qsize(), 1)

    async def test_actions_do_not_block_microphone(self):
        adapter = GeminiLiveSession(Config())
        entered, release = threading.Event(), threading.Event()
        def action(*args):
            entered.set()
            release.wait(2)
            return ActionResult(True, 'done')
        session = SimpleNamespace(send_tool_response=AsyncMock(), send_realtime_input=AsyncMock())
        adapter._calls.put_nowait(types.FunctionCall(id='1', name='list_windows', args={}))
        reader = asyncio.StreamReader()
        reader.feed_data(b'\0' * 640)
        with patch('omarchy_ai.voice.gemini_live.run_action', side_effect=action), patch('omarchy_ai.voice.gemini_live.LiveSession._current_window', return_value={}):
            worker = asyncio.create_task(adapter._tools(session))
            sender = asyncio.create_task(adapter._send_audio(session, SimpleNamespace(stdout=reader)))
            try:
                for _ in range(100):
                    if entered.is_set() and session.send_realtime_input.await_count:
                        break
                    await asyncio.sleep(.01)
                self.assertTrue(entered.is_set())
                session.send_realtime_input.assert_awaited()
                session.send_tool_response.assert_not_awaited()
                release.set()
                for _ in range(100):
                    if session.send_tool_response.await_count:
                        break
                    await asyncio.sleep(.01)
                session.send_tool_response.assert_awaited_once()
            finally:
                release.set()
                worker.cancel()
                sender.cancel()
                await asyncio.gather(worker, sender, return_exceptions=True)

    async def test_non_blocking_action_does_not_serialize_behind_a_fast_call(self):
        # The actual bug this project reported: desktop_task/browser_task are
        # slow (25-90s) and used to be dispatched exactly like every other
        # tool call -- awaited inline in the same queue-processing loop, so a
        # fast action requested right after one queued up behind it instead
        # of running immediately. NON_BLOCKING dispatch (see _tools) must let
        # the fast call finish independently of the slow one still running.
        adapter = GeminiLiveSession(Config())
        entered, release = threading.Event(), threading.Event()

        def dispatch(name, args):
            if name == "desktop_task":
                entered.set()
                release.wait(2)
                return ActionResult(True, "workspace switched")
            return ActionResult(True, "volume up")

        session = SimpleNamespace(send_tool_response=AsyncMock())
        adapter._calls.put_nowait(types.FunctionCall(id="bg", name="desktop_task", args={"goal": "next workspace"}))
        adapter._calls.put_nowait(types.FunctionCall(id="fast", name="volume_up", args={}))
        with patch('omarchy_ai.voice.gemini_live.run_action', side_effect=dispatch), \
                patch('omarchy_ai.voice.gemini_live.LiveSession._current_window', return_value={}):
            worker = asyncio.create_task(adapter._tools(session))
            try:
                for _ in range(100):
                    if entered.is_set() and session.send_tool_response.await_count:
                        break
                    await asyncio.sleep(.01)
                self.assertTrue(entered.is_set())
                # The fast call already got a response while desktop_task is
                # still blocked on `release` -- proof it wasn't stuck in line.
                session.send_tool_response.assert_awaited_once()
                fast_reply = session.send_tool_response.call_args.kwargs['function_responses']
                self.assertEqual(fast_reply.id, 'fast')
                release.set()
                for _ in range(100):
                    if session.send_tool_response.await_count > 1:
                        break
                    await asyncio.sleep(.01)
                self.assertEqual(session.send_tool_response.await_count, 2)
                bg_reply = session.send_tool_response.call_args.kwargs['function_responses']
                self.assertEqual(bg_reply.id, 'bg')
                # WHEN_IDLE scheduling: fold the result in once the model has
                # nothing else to say, not by cutting off other speech.
                self.assertEqual(bg_reply.scheduling, types.FunctionResponseScheduling.WHEN_IDLE)
                self.assertIsNone(fast_reply.scheduling)
            finally:
                release.set()
                worker.cancel()
                for task in list(adapter._bg_tasks):
                    task.cancel()
                await asyncio.gather(worker, *adapter._bg_tasks, return_exceptions=True)

    async def test_interruption_discards_queued_speech(self):
        adapter = GeminiLiveSession(Config())
        adapter._audio.put_nowait((0, b'old'))
        async def receive():
            yield types.LiveServerMessage(server_content=types.LiveServerContent(interrupted=True))
            adapter._hangup.set()
        adapter._mic_levels.append((time.monotonic(), 30.0, 80))
        with self.assertLogs('omarchy_ai.voice.gemini', level='WARNING') as logs:
            await adapter._receive(SimpleNamespace(receive=receive))
        self.assertTrue(adapter._audio.empty())
        self.assertEqual(adapter._generation, 1)
        self.assertEqual(adapter._interruptions, 1)
        self.assertIn('mic_rms_500ms=30.0', logs.output[0])
        self.assertIn('queued_chunks=1', logs.output[0])

    async def test_microphone_metrics_preserve_input_even_while_speaking(self):
        adapter = GeminiLiveSession(Config())
        adapter._state = 'speaking'
        reader = asyncio.StreamReader()
        pcm = b'\x64\x00' * 320
        reader.feed_data(pcm)
        reader.feed_eof()
        session = SimpleNamespace(send_realtime_input=AsyncMock())
        with self.assertRaisesRegex(RuntimeError, 'Microphone'):
            await adapter._send_audio(session, SimpleNamespace(stdout=reader))
        self.assertEqual(session.send_realtime_input.call_args.kwargs['audio'].data, pcm)
        self.assertEqual(adapter._mic_levels[-1][1:], (100.0, 100))

    async def test_interrupted_queued_action_is_skipped_but_acknowledged(self):
        adapter = GeminiLiveSession(Config())
        async def receive():
            yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
                types.FunctionCall(id='queued', name='open_terminal', args={})]))
            yield types.LiveServerMessage(server_content=types.LiveServerContent(interrupted=True))
            adapter._hangup.set()
        await adapter._receive(SimpleNamespace(receive=receive))
        adapter._calls.put_nowait(types.FunctionCall(id='end', name='end_conversation', args={}))
        session = SimpleNamespace(send_tool_response=AsyncMock())
        with patch('omarchy_ai.voice.gemini_live.run_action') as action:
            await adapter._tools(session)
        action.assert_not_called()
        reply = session.send_tool_response.call_args_list[0].kwargs['function_responses']
        self.assertEqual(reply.id, 'queued')
        self.assertFalse(reply.response['ok'])
        self.assertIn('Not executed', reply.response['message'])
        self.assertNotIn('queued', adapter._pending_calls)

    async def test_interruption_preserves_running_tool_result(self):
        adapter = GeminiLiveSession(Config())
        entered, release = threading.Event(), threading.Event()
        def action(*_):
            entered.set(); release.wait(2)
            return ActionResult(True, 'Actual completed result')
        session = SimpleNamespace(send_tool_response=AsyncMock())
        adapter._calls.put_nowait(types.FunctionCall(id='running', name='list_windows', args={}))
        async def receive():
            yield types.LiveServerMessage(server_content=types.LiveServerContent(interrupted=True))
            adapter._hangup.set()
        with patch('omarchy_ai.voice.gemini_live.run_action', side_effect=action), patch('omarchy_ai.voice.gemini_live.LiveSession._current_window', return_value={}):
            worker = asyncio.create_task(adapter._tools(session))
            try:
                for _ in range(100):
                    if entered.is_set(): break
                    await asyncio.sleep(.01)
                self.assertTrue(entered.is_set())
                await adapter._receive(SimpleNamespace(receive=receive))
                self.assertNotIn('running', adapter._cancelled)
                release.set()
                for _ in range(100):
                    if session.send_tool_response.await_count: break
                    await asyncio.sleep(.01)
                session.send_tool_response.assert_awaited_once()
                reply = session.send_tool_response.call_args.kwargs['function_responses']
                self.assertEqual(reply.id, 'running')
                self.assertEqual(reply.response, {'ok': True, 'message': 'Actual completed result'})
            finally:
                release.set(); worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_explicit_server_tool_cancellation_does_not_get_response(self):
        adapter = GeminiLiveSession(Config())
        async def receive():
            yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
                types.FunctionCall(id='cancelled', name='open_terminal', args={})]))
            yield types.LiveServerMessage(tool_call_cancellation=types.LiveServerToolCallCancellation(ids=['cancelled']))
            adapter._hangup.set()
        await adapter._receive(SimpleNamespace(receive=receive))
        adapter._calls.put_nowait(types.FunctionCall(id='end', name='end_conversation', args={}))
        session = SimpleNamespace(send_tool_response=AsyncMock())
        with patch('omarchy_ai.voice.gemini_live.run_action') as action:
            await adapter._tools(session)
        action.assert_not_called()
        self.assertEqual([c.kwargs['function_responses'].id for c in session.send_tool_response.call_args_list], ['end'])

    async def test_microphone_eof_is_error(self):
        reader = asyncio.StreamReader()
        reader.feed_eof()
        with self.assertRaisesRegex(RuntimeError, 'Microphone'):
            await GeminiLiveSession(Config())._send_audio(None, SimpleNamespace(stdout=reader))

    async def test_empty_receive_is_disconnect_not_busy_loop(self):
        async def receive():
            if False:
                yield None
        with self.assertRaises(ConnectionError):
            await GeminiLiveSession(Config())._receive(SimpleNamespace(receive=receive))

    async def test_failed_focus_blocks_queued_input_and_records_reason(self):
        adapter = GeminiLiveSession(Config())
        session = SimpleNamespace(send_tool_response=AsyncMock())
        for number, name in enumerate(['focus_window', 'type_text', 'end_conversation']):
            adapter._calls.put_nowait(types.FunctionCall(id=str(number), name=name, args={}))
        with patch('omarchy_ai.voice.gemini_live.run_action', return_value=ActionResult(False, 'target missing')) as execute, patch('omarchy_ai.voice.gemini_live.LiveSession._current_window', return_value={}):
            await adapter._tools(session)
        self.assertEqual(execute.call_count, 1)
        responses = [c.kwargs['function_responses'].response for c in session.send_tool_response.await_args_list]
        self.assertFalse(responses[0]['ok'])
        self.assertFalse(responses[1]['ok'])
        self.assertIn('Input NOT sent', responses[1]['message'])
        self.assertIn('Input NOT sent', adapter._action_log[-1]['message'])
        self.assertEqual(adapter._action_log[-1]['call_id'], '1')


class SentBackTests(unittest.TestCase):
    def test_the_same_refused_call_is_told_to_stop_the_third_time(self):
        from omarchy_ai.voice.gemini_live import GeminiLiveSession
        with patch("omarchy_ai.voice.gemini_live.LiveSession.__init__", return_value=None):
            adapter = GeminiLiveSession(Config())
        args = {"name": "cd", "command": "cat groups.yaml"}
        first = adapter._sent_back("terminal_task", args, "Not run: Jev checked it")
        adapter._sent_back("terminal_task", dict(reversed(args.items())), "Not run: Jev checked it")
        third = adapter._sent_back("terminal_task", args, "Not run: Jev checked it")
        self.assertEqual((first.ok, first.message), (False, "Not run: Jev checked it"))
        self.assertIn("Stop sending it", third.message)
        self.assertTrue(third.message.startswith("Not run:"))  # still a verdict, not a tool failure
        other = adapter._sent_back("terminal_task", {"command": "ls"}, "Not run: other")
        self.assertEqual(other.message, "Not run: other")
        adapter._last_user_speech += 1  # the user spoke again: a new turn
        self.assertEqual(adapter._sent_back("terminal_task", args, "Not run: again").message, "Not run: again")


class OverlayStateTests(unittest.TestCase):
    """The ASCII overlay's thinking/listening/speaking derivation."""

    def session(self):
        from omarchy_ai.config import Config
        from omarchy_ai.voice.gemini_live import GeminiLiveSession
        with patch("omarchy_ai.voice.gemini_live.EchoCancellation"):
            return GeminiLiveSession(Config())

    def test_a_running_tool_is_thinking(self):
        s = self.session()
        self.assertEqual(s._display_state(100.0), "listening")
        s._running_blocking = 1          # e.g. a MyApi call
        self.assertEqual(s._display_state(100.0), "thinking")

    def test_user_mid_sentence_stays_listening_then_thinking_until_the_reply(self):
        s = self.session()
        s._last_user_speech = s._awaiting_since = 100.0
        self.assertEqual(s._display_state(100.3), "listening")
        self.assertEqual(s._display_state(101.0), "thinking")
        s._state, s._playback_until = "speaking", 103.0
        self.assertEqual(s._display_state(101.5), "speaking")
        # Once the queued speech has played out it is no longer speaking.
        self.assertNotEqual(s._display_state(103.5), "speaking")

    def test_play_audio_keeps_a_cushion_instead_of_lock_step_sleeping(self):
        import asyncio
        from omarchy_ai.voice import gemini_live
        s = self.session()
        writes, sleeps = [], []
        class Stdin:
            def write(self, raw): writes.append(len(raw))
            async def drain(self): pass
        class Speaker:
            returncode = None
            stdin = Stdin()
        async def run():
            s._speaker, s._speaker_generation = Speaker(), s._generation
            for _ in range(3):   # three 0.2 s chunks arriving back to back
                s._audio.put_nowait((s._generation, b"\x00\x00" * 4800))
            task = asyncio.create_task(s._play_audio())
            for _ in range(20):
                await real_sleep(0.005)
            task.cancel()
        real_sleep = asyncio.sleep
        async def fake_sleep(seconds):
            if seconds > 0.01:
                sleeps.append(round(seconds, 2))
            await real_sleep(0)
        with patch.object(gemini_live.asyncio, "sleep", fake_sleep):
            asyncio.run(run())
        self.assertEqual(len(writes), 3)
        # Old code slept 0.2 s after EVERY chunk, draining the pipe to empty
        # right when pw-play read it. Now nothing waits until more than the
        # 0.3 s cushion is queued, and then only for the excess (the fake
        # sleep does not advance the clock, hence 0.1 then 0.3).
        self.assertEqual(sleeps, [0.1, 0.3])

    def test_a_reply_that_never_comes_does_not_stick_on_thinking(self):
        s = self.session()
        s._last_user_speech = s._awaiting_since = 100.0
        self.assertEqual(s._display_state(100.0 + s.REPLY_WAIT_SECONDS + 1), "listening")

    def test_background_task_shows_busy_between_turns(self):
        s = self.session()
        s._running_background = 1        # browser_task / desktop_task
        self.assertEqual(s._display_state(100.0), "thinking")


class JevFastPathTests(unittest.TestCase):
    """Simple commands run from the transcript, and Gemini cannot redo or contradict them."""

    def session(self):
        from omarchy_ai.config import Config
        from omarchy_ai.voice.gemini_live import GeminiLiveSession
        with patch("omarchy_ai.voice.gemini_live.EchoCancellation"):
            return GeminiLiveSession(Config())

    def call(self, name, args):
        return type("Call", (), {"name": name, "args": args, "id": "c1"})()

    def test_utterance_is_judged_once_after_the_pause_and_executed(self):
        import asyncio
        from omarchy_ai.execution.actions import ActionResult
        s = self.session()
        s._utterance = ["Can you switch to ", "workspace 4?"]
        s._last_user_speech = 0.0   # long ago: the pause has passed
        with patch("omarchy_ai.voice.jev_fast.judge", return_value=(("workspace_switch", {"number": 4}, {}), {"route": "instant", "p": 0.99})) as decide, \
                patch("omarchy_ai.voice.jev_fast.execute", return_value=ActionResult(True, "verified: now on workspace 4")) as execute:
            async def run():
                task = asyncio.create_task(s._fast_path())
                await asyncio.sleep(0.25)
                task.cancel()
            asyncio.run(run())
        decide.assert_called_once_with("Can you switch to workspace 4?", origin=ANY)
        execute.assert_called_once_with("workspace_switch", {"number": 4})
        self.assertEqual(s._jev_done[:2], ("workspace_switch", {"number": 4}))

    def test_jev_does_not_repeat_what_gemini_already_did(self):
        import asyncio, time
        s = self.session()
        s._utterance, s._last_user_speech = ["move this terminal to workspace 4"], 0.0
        s._gemini_inflight = [("move_window_to_workspace", {"number": 4}, time.monotonic())]
        with patch("omarchy_ai.voice.jev_fast.judge", return_value=(("move_window_to_workspace", {"number": 4}, {}), None)), \
                patch("omarchy_ai.voice.jev_fast.execute") as execute:
            async def run():
                task = asyncio.create_task(s._fast_path())
                await asyncio.sleep(0.25)
                task.cancel()
            asyncio.run(run())
        execute.assert_not_called()

    def test_gemini_repeating_the_same_command_is_not_executed_twice(self):
        import time
        s = self.session()
        s._jev_done = ("workspace_switch", {"number": 4}, time.monotonic(), "verified: now on workspace 4", "switch to 4")
        answer = s._jev_already(self.call("workspace_switch", {"number": 4}))
        self.assertTrue(answer["ok"])
        self.assertIn("Already done", answer["message"])

    def test_gemini_contradicting_jev_is_refused(self):
        # Regression: user said 4, Gemini switched to 5.
        import time
        s = self.session()
        s._jev_done = ("workspace_switch", {"number": 4}, time.monotonic(), "verified: now on workspace 4", "Can you switch to workspace 4?")
        answer = s._jev_already(self.call("workspace_switch", {"number": 5}))
        self.assertFalse(answer["ok"])
        self.assertIn("workspace 4", answer["message"])

    def test_dedupe_expires_and_ignores_other_tools(self):
        import time
        s = self.session()
        s._jev_done = ("workspace_switch", {"number": 4}, time.monotonic() - 60, "m", "t")
        self.assertIsNone(s._jev_already(self.call("workspace_switch", {"number": 5})))
        s._jev_done = ("workspace_switch", {"number": 4}, time.monotonic(), "m", "t")
        self.assertIsNone(s._jev_already(self.call("volume_up", {})))


class MissionTests(unittest.TestCase):
    """The commercial_prompt.md failure: narration dropped, wrong terminal, substituted TV."""

    STEPS = {"workspace": 5, "steps": [
        {"say": "Hello, I am Omarchy.", "action": "say"},
        {"say": "Now I will open the browser.", "action": "browser_task", "args": {"url": "https://www.google.com", "goal": "open the first result"}},
        {"say": "I will open a terminal and list files.", "action": "terminal_run", "args": {"command": "ls"}},
        {"say": "Finally I will mirror my screen.", "action": "start_casting", "args": {"target": "HY300 Pro"}},
    ]}

    def session(self):
        from omarchy_ai.config import Config
        from omarchy_ai.voice.gemini_live import GeminiLiveSession
        with patch("omarchy_ai.voice.gemini_live.EchoCancellation"):
            return GeminiLiveSession(Config())

    def test_validation(self):
        from omarchy_ai.execution import missions
        steps, workspace, notes = missions.validate(self.STEPS)
        self.assertEqual((len(steps), workspace, notes), (4, 5, []))
        with self.assertRaises(ValueError):
            missions.validate({"steps": []})
        # Never rejected for missing details: narrated and reported instead.
        steps, _, notes = missions.validate({"steps": [{"action": "terminal_run", "say": "listing files"}]})
        self.assertEqual(steps[0]["action"], "say")
        self.assertIn("had no command", notes[0])

    def test_the_real_argumentless_plan_is_completed_from_the_script(self):
        # Regression: 17:45 plan, every action step without args -> rejected ->
        # Gemini improvised (no narration, background browser, tried to
        # overwrite the user's prompt file).
        from omarchy_ai.execution import missions
        plan = {"workspace": 5, "steps": [
            {"action": "say", "say": "Hello, I am Omarchy."},
            {"action": "browser_task", "say": "I am opening the browser and searching Google for Omarchy, navigating to the first result."},
            {"action": "terminal_run", "say": "I am opening a terminal and performing a list action."},
            {"action": "desktop_task", "say": "I am editing a document to demonstrate my ability to read and modify files."},
            {"action": "desktop_task", "say": "I am checking the focused window to monitor my activity."},
            {"action": "say", "say": "Finally, I can mirror my screen to any discoverable Android TV on the network."},
        ]}
        def planner(system, user):
            fixes = []
            for st in user["steps"]:
                if st["action"] == "terminal_run":
                    fixes.append({"index": st["index"], "action": "terminal_run", "command": "ls"})
                if st["action"] == "demo_file":
                    fixes.append({"index": st["index"], "action": "demo_file", "content": "Omarchy demo file."})
            return {"steps": fixes}
        script = "5. Terminal Demonstration: ... a list action (ls) ..."
        steps, ws, notes = missions.validate(plan, script, planner)
        self.assertEqual([st["action"] for st in steps],
                         ["say", "browser_task", "terminal_run", "demo_file", "show_windows", "start_casting"])
        self.assertEqual(steps[1]["args"]["url"], "https://www.google.com")
        self.assertEqual(steps[2]["args"]["command"], "ls")
        self.assertEqual(notes, [])

    def test_open_browser_that_promises_a_search_becomes_the_search(self):
        from omarchy_ai.execution import missions
        steps, _, _ = missions.validate({"steps": [
            {"action": "open_browser", "say": "I am opening the browser and searching Google for Omarchy, navigating to the first result."},
            {"action": "terminal_run", "say": "list", "command": "ls"}]})
        self.assertEqual(steps[0]["action"], "browser_task")
        self.assertEqual(steps[0]["args"]["url"], "https://www.google.com")

    def test_a_search_that_does_not_name_google_starts_on_duckduckgo(self):
        from omarchy_ai.execution import missions
        steps, _, _ = missions.validate({"steps": [
            {"action": "browser_task", "say": "I am searching the web for Omarchy.", "goal": "find the Omarchy homepage"},
            {"action": "terminal_run", "say": "list", "command": "ls"}]})
        self.assertEqual(steps[0]["args"]["url"], "https://duckduckgo.com")

    def test_flat_fields_are_accepted(self):
        from omarchy_ai.execution import missions
        steps, _, _ = missions.validate({"steps": [{"action": "terminal_run", "say": "x", "command": "ls"}]})
        self.assertEqual(steps[0]["args"], {"command": "ls"})

    def run_mission(self, results):
        import asyncio
        from omarchy_ai.execution.actions import ActionResult
        s = self.session()
        narrated, ran = [], []
        async def narrate(session, text, i, n):
            narrated.append(text)
            s._turn_done.set()     # the line "finished"
        s._narrate = narrate
        def run_step(step):
            ran.append(step["action"])
            return results.get(step["action"], ActionResult(True, "ok"))
        with patch("omarchy_ai.execution.missions.run_step", side_effect=run_step), \
                patch("omarchy_ai.execution.missions.ensure_workspace", return_value=ActionResult(True, "on ws5")) as ws:
            result = asyncio.run(s._run_mission(object(), self.STEPS))
        return result, narrated, ran, ws

    def test_every_line_is_narrated_with_its_step_in_order(self):
        result, narrated, ran, ws = self.run_mission({})
        self.assertTrue(result.ok)
        self.assertEqual(narrated[0], "Hello, I am Omarchy.")
        self.assertEqual(ran, ["say", "browser_task", "terminal_run", "start_casting"])
        self.assertEqual(ws.call_count, 4)   # workspace rule enforced before every step

    def test_a_missing_projector_stops_the_mission_instead_of_a_substitute(self):
        from omarchy_ai.execution.actions import ActionResult
        result, narrated, ran, _ = self.run_mission(
            {"start_casting": ActionResult(False, "no TV named 'HY300 Pro' found")})
        self.assertFalse(result.ok)
        self.assertIn("step 4", result.message)
        self.assertIn("Do NOT substitute", result.message)

    def test_terminal_run_types_into_the_terminal_it_opened(self):
        from omarchy_ai.execution import missions
        from omarchy_ai.execution.actions import ActionResult
        calls = []
        def fake(name, args):
            calls.append((name, args))
            if name == "open_terminal":
                return ActionResult(True, "opened Omarchy AI 4fd86de1; use that exact title when focusing it")
            return ActionResult(True, "file_a file_b" if name == "read_tile_log" else "ok")
        with patch.object(missions, "run_action", side_effect=fake), patch.object(missions.time, "sleep"):
            result = missions.terminal_run("ls")
        self.assertTrue(result.ok)
        self.assertIn(("focus_window", {"target": "Omarchy AI 4fd86de1"}), calls)
        self.assertEqual([c[0] for c in calls], ["open_terminal", "focus_window", "type_text", "press_key", "read_tile_log"])


class MissionRedirectTests(unittest.TestCase):
    def session(self):
        from omarchy_ai.config import Config
        from omarchy_ai.voice.gemini_live import GeminiLiveSession
        with patch("omarchy_ai.voice.gemini_live.EchoCancellation"):
            return GeminiLiveSession(Config())

    def call(self, name):
        return type("Call", (), {"name": name, "args": {}, "id": "c"})()

    def test_first_action_after_reading_a_script_is_redirected_once(self):
        import time
        s = self.session()
        s._script_read_at = time.monotonic()
        self.assertIsNone(s._mission_redirect(self.call("list_windows")))      # read-only is fine
        blocked = s._mission_redirect(self.call("workspace_switch"))
        self.assertFalse(blocked.ok)
        self.assertIn("run_mission", blocked.message)
        self.assertIsNone(s._mission_redirect(self.call("workspace_switch")))  # only once

    def test_no_redirect_without_a_script_or_for_run_mission(self):
        import time
        s = self.session()
        self.assertIsNone(s._mission_redirect(self.call("workspace_switch")))
        s._script_read_at = time.monotonic()
        self.assertIsNone(s._mission_redirect(self.call("run_mission")))
        self.assertIsNone(s._mission_redirect(self.call("workspace_switch")))


class HeartbeatAnnouncementTests(unittest.TestCase):
    """Jev's heartbeat result wakes her; delivered only if the user answers."""

    def session(self, announcements=None):
        from omarchy_ai.config import Config
        from omarchy_ai.voice.gemini_live import GeminiLiveSession
        with patch("omarchy_ai.voice.gemini_live.EchoCancellation"):
            return GeminiLiveSession(Config(), announcements=announcements)

    def test_result_is_said_and_an_unanswered_self_started_call_hangs_up(self):
        import asyncio
        s = self.session([{"id": "r1", "title": "Notify when Claude is done", "detail": "Watch fired"}])
        sent = []
        class FakeSession:
            async def send_client_content(self, turns, turn_complete):
                sent.append(turns.parts[0].text)
        s.PROACTIVE_SILENCE_SECONDS = 0.3
        async def run():
            await asyncio.wait_for(s._announcer(FakeSession()), 5)
        asyncio.run(run())
        self.assertTrue(s.proactive)
        self.assertIn("Notify when Claude is done", sent[0])
        self.assertIn("started this conversation yourself", sent[0])
        self.assertTrue(s._hangup.is_set())
        self.assertEqual(s.acknowledged_ids(), [])     # nobody answered: stays pending

    def test_an_answer_after_her_speech_acknowledges(self):
        import time
        s = self.session()
        s._announced = [("r1", time.monotonic() - 5)]
        s.user_spoke_at = time.monotonic()
        self.assertEqual(s.acknowledged_ids(), ["r1"])


class AgendaDeliveryTests(unittest.TestCase):
    def test_listeners_get_every_new_result_and_forget_keeps_it_pending(self):
        import tempfile
        from pathlib import Path
        from omarchy_ai.core import agenda
        with tempfile.TemporaryDirectory() as d, patch.object(agenda, "INBOX_PATH", Path(d) / "inbox.jsonl"):
            got = []
            agenda.listeners.append(got.append)
            try:
                agenda._inbox_add({"id": "t-1", "title": "Build watch", "kind": "watch"}, "condition_met", "done")
            finally:
                agenda.listeners.remove(got.append)
            self.assertEqual(got[0]["title"], "Build watch")
            self.assertEqual(len(agenda.briefing()), 1)
            agenda.forget_briefed()                        # user never spoke
            self.assertEqual(len(agenda.briefing()), 1)    # still pending next time
            agenda.mark_delivered([got[0]["id"]])
            agenda.forget_briefed()
            self.assertEqual(agenda.briefing(), [])


class EchoGateTests(unittest.TestCase):
    """She must be able to finish her sentence (13:45 session: cut off 4x by her own echo)."""

    def session(self):
        from omarchy_ai.config import Config
        from omarchy_ai.voice.gemini_live import GeminiLiveSession
        with patch("omarchy_ai.voice.gemini_live.EchoCancellation"):
            return GeminiLiveSession(Config())

    def frame(self, n):
        return bytes([n % 256]) * 640

    def test_her_echo_never_reaches_gemini_while_she_speaks(self):
        s = self.session()
        s._playback_until = 100.0
        for i, rms in enumerate([1764.9, 2385.9, 3163.7, 4556.3] * 10):   # the logged echo levels
            sent = s._gate(self.frame(i), rms, 99.0)
            self.assertEqual(sent, [bytes(640)], "echo must be replaced by silence")
        self.assertEqual(s._barge_count, 0)

    def test_the_user_can_still_barge_in_and_the_onset_is_kept(self):
        s = self.session()
        s._playback_until = 100.0
        for i in range(20):
            s._gate(self.frame(i), 3000.0, 99.0)             # her echo, learned as the baseline
        out = []
        for i in range(s.BARGE_FRAMES):
            out = s._gate(self.frame(50 + i), 8952.0, 99.0)  # a logged real interruption level
        self.assertEqual(out, [self.frame(50 + i) for i in range(s.BARGE_FRAMES)])
        self.assertEqual(s._barge_count, 1)
        self.assertEqual(s._gate(self.frame(99), 1000.0, 99.0), [self.frame(99)])  # stays open

    def test_a_short_loud_blip_is_not_a_barge_in(self):
        s = self.session()
        s._playback_until = 100.0
        for i in range(3):
            s._gate(self.frame(i), 9000.0, 99.0)
        self.assertEqual(s._gate(self.frame(9), 2000.0, 99.0), [bytes(640)])
        self.assertEqual(s._barge_count, 0)

    def test_mic_passes_untouched_when_she_is_silent(self):
        s = self.session()
        s._playback_until = 10.0
        self.assertEqual(s._gate(self.frame(1), 500.0, 20.0), [self.frame(1)])


class StuckTurnGuardTests(unittest.TestCase):
    """23:44 session: 'move to workspace 5' transcribed, answered 64s later --
    background sound kept Gemini's turn open until the stream went quiet."""

    def session(self):
        s = EchoGateTests.session(self)
        s._last_user_speech, s._splice_armed = 100.0, True
        return s

    def frame(self, n):
        return bytes([n % 256 or 1]) * 640

    def test_room_sound_after_the_user_stops_is_replaced_by_one_silence_splice(self):
        s = self.session()
        self.assertEqual(s._gate(self.frame(1), 1500.0, 101.0), [self.frame(1)])   # still within the pause
        n = round(s.SPLICE_SECONDS / .02)
        sent = [s._gate(self.frame(i), 1500.0, 100 + s.SPLICE_AFTER_SECONDS + i * .02)[0] for i in range(n + 20)]
        self.assertEqual(sent[:n - 1], [bytes(640)] * (n - 1))   # silence, at most SPLICE_SECONDS
        self.assertEqual(sent[n + 1:], [self.frame(i) for i in range(n + 1, n + 20)])
        self.assertEqual(s._splices, 1)
        self.assertEqual(s._gate(self.frame(1), 1500.0, 110.0), [self.frame(1)])   # once per utterance

    def test_her_reply_ends_the_silence(self):
        s = self.session()
        self.assertEqual(s._gate(self.frame(1), 1500.0, 102.0), [bytes(640)])
        s._replied()
        self.assertEqual(s._gate(self.frame(2), 1500.0, 102.1), [self.frame(2)])

    def test_no_splice_once_she_replied(self):
        s = self.session()
        s._replied()
        self.assertEqual(s._gate(self.frame(1), 1500.0, 105.0), [self.frame(1)])
        self.assertEqual(s._splices, 0)

    def test_the_user_talking_again_ends_the_splice_but_a_click_does_not(self):
        s = self.session()
        s._gate(self.frame(1), 1500.0, 102.0)
        self.assertEqual(s._gate(self.frame(2), 9000.0, 102.02), [bytes(640)])     # a click
        self.assertEqual(s._gate(self.frame(3), 1500.0, 102.04), [bytes(640)])
        out = [s._gate(self.frame(i), 5100.0, 102.06 + i * .02) for i in range(3)]
        self.assertEqual(out[-1], [self.frame(2)])

    def test_speech_loud_frames_arm_it_without_a_transcript(self):
        # Under background speech the live API withheld the transcript too.
        s = EchoGateTests.session(self)
        for i in range(10):
            s._gate(self.frame(i), 8000.0, 50.0 + i * .02)
        self.assertEqual(s._gate(self.frame(1), 1500.0, 51.0), [self.frame(1)])
        self.assertEqual(s._gate(self.frame(2), 1500.0, 50.18 + s.SPLICE_AFTER_SECONDS + .12), [bytes(640)])
        self.assertEqual(s._splices, 1)

    def test_phone_audio_uses_its_own_lower_talking_again_level(self):
        # 21:07:50-21:09:26 on the phone: a 96s freeze, the phone path had no guard.
        from omarchy_ai.phone.gemini import PHONE_SPLICE_ABORT_RMS
        s = self.session()
        s._splice_abort_rms = PHONE_SPLICE_ABORT_RMS
        s._gate(self.frame(1), 800.0, 102.0)                     # quiet phone line: splice starts
        self.assertEqual(s._splices, 1)
        out = [s._gate(self.frame(i), 2000.0, 102.02 + i * .02) for i in range(3)]
        self.assertEqual(out[-1], [self.frame(2)])               # a normal phone voice ends it

    def test_no_splice_while_she_is_speaking(self):
        s = self.session()
        s._playback_until = 200.0
        s._gate(self.frame(1), 1500.0, 105.0)
        self.assertEqual(s._splices, 0)

    def test_no_splice_while_a_blocking_tool_call_is_running(self):
        # Journal 2026-10-05 16:04:54: the guard fired inside an 8s terminal_read.
        s = self.session()
        s._blocking_calls.add("c1")
        s._gate(self.frame(1), 80.0, 105.0)
        self.assertEqual(s._splices, 0)
        s._call_done("c1")
        s._tool_done_at = 105.0  # she gets the same 2s to answer the result
        s._gate(self.frame(2), 80.0, 106.0)
        self.assertEqual(s._splices, 0)
        s._gate(self.frame(3), 80.0, 107.1)
        self.assertEqual(s._splices, 1)

    def test_user_talking_again_cancels_forced_turn_closure(self):
        s = self.session()
        s._gate(self.frame(1), 1500.0, 102.0)
        self.assertTrue(s._force_close_at)
        for i in range(s.SPLICE_ABORT_FRAMES):
            s._gate(self.frame(i + 2), 5100.0, 102.02 + i * .02)
        self.assertEqual(s._force_close_at, 0.0)

    def test_a_long_stall_closes_the_turn_as_soon_as_the_user_stops_again(self):
        # Journal 2026-10-05 18:37:16-18:38:16: seven repeats, each put the closure off.
        s = self.session()
        s._gate(self.frame(1), 80.0, 102.0)                      # first unanswered splice
        self.assertEqual(s._force_close_at, 102.0)
        for i in range(s.SPLICE_ABORT_FRAMES):                   # "are you there?"
            s._gate(self.frame(i + 2), 5100.0, 108.0 + i * .02)
        self.assertEqual(s._force_close_at, 0.0)
        at = 102.0 + s.STALL_CAP_SECONDS + 1
        s._gate(self.frame(9), 80.0, at)                         # they stop: no second 8s wait
        self.assertEqual(s._splices, 2)
        self.assertEqual(s._force_close_at, at - s.FORCE_CLOSE_AFTER_SECONDS)
        s._replied()
        self.assertEqual(s._stalled_since, 0.0)


class StuckTurnRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_forces_text_turn_complete_when_silence_did_not_get_a_reply(self):
        s = GeminiLiveSession(Config())
        s.FORCE_CLOSE_AFTER_SECONDS = 0.0
        s._force_close_at = time.monotonic()
        session = SimpleNamespace(send_client_content=AsyncMock())
        worker = asyncio.create_task(s._stuck_turn_recovery(session))
        try:
            for _ in range(20):
                if session.send_client_content.await_count:
                    break
                await asyncio.sleep(.01)
            session.send_client_content.assert_awaited_once()
            self.assertTrue(session.send_client_content.call_args.kwargs["turn_complete"])
            sent = session.send_client_content.call_args.kwargs["turns"].parts[0].text
            self.assertEqual(sent, s._turn_recovery_text())
            self.assertEqual(s._forced_turn_closures, 1)
            self.assertEqual(s._force_close_at, 0.0)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    def test_forced_closure_carries_the_users_words_and_their_language(self):
        # 2026-11-14 16:40: a Hebrew follow-up after the lights, three bare closures, no answer.
        s = GeminiLiveSession(Config())
        s._transcript.extend([{"role": "user", "text": "תדליקי אורות"}, {"role": "assistant", "text": "הדלקתי."},
                              {"role": "user", "text": " את תבדקי"}, {"role": "user", "text": " גם במקווה."}])
        text = s._turn_recovery_text()
        self.assertTrue(text.startswith("[Turn recovery]"))
        self.assertIn('"את תבדקי גם במקווה."', text)
        self.assertNotIn("תדליקי", text)  # already answered
        self.assertIn("Hebrew", text)

    def test_forced_closure_with_no_words_follows_the_conversations_language(self):
        # 2026-11-14 12:58: "I couldn't hear a request. How can I help you today?" in English.
        s = GeminiLiveSession(Config(user_languages=["Hebrew", "English"]))
        text = s._turn_recovery_text()
        self.assertIn("in Hebrew", text)
        self.assertIn("say it again", text)
        s._transcript.extend([{"role": "user", "text": "מה השעה"}, {"role": "assistant", "text": "שלוש."}])
        s.config = Config(user_languages=["English"])
        self.assertIn("in Hebrew", s._turn_recovery_text())  # the earlier words, not the setting
        self.assertIn("in English", GeminiLiveSession(Config(user_languages=["English"]))._turn_recovery_text())
        english = GeminiLiveSession(Config(user_languages=["Hebrew"]))
        english._transcript.append({"role": "user", "text": "turn on the lights"})
        self.assertIn("in the language they spoke", english._turn_recovery_text())

    async def test_no_forced_turn_closure_while_a_blocking_tool_call_is_running(self):
        s = GeminiLiveSession(Config())
        s.FORCE_CLOSE_AFTER_SECONDS = 0.0
        s._force_close_at = time.monotonic()
        s._blocking_calls.add("c1")
        session = SimpleNamespace(send_client_content=AsyncMock())
        worker = asyncio.create_task(s._stuck_turn_recovery(session))
        try:
            await asyncio.sleep(.25)
            session.send_client_content.assert_not_awaited()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_reply_cancels_forced_turn_closure(self):
        s = GeminiLiveSession(Config())
        s.FORCE_CLOSE_AFTER_SECONDS = 0.0
        s._force_close_at = time.monotonic()
        s._replied()
        session = SimpleNamespace(send_client_content=AsyncMock())
        worker = asyncio.create_task(s._stuck_turn_recovery(session))
        try:
            await asyncio.sleep(.12)
            session.send_client_content.assert_not_awaited()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def recover(self, s, seconds=.3):
        session = SimpleNamespace(send_client_content=AsyncMock())
        worker = asyncio.create_task(s._stuck_turn_recovery(session))
        await asyncio.sleep(seconds)
        worker.cancel()
        return (await asyncio.gather(worker, return_exceptions=True))[0]

    async def test_an_ignored_forced_closure_restarts_the_connection(self):
        # 2026-10-05 18:37:24: forced closure, then 52s of nothing.
        s = GeminiLiveSession(Config())
        s.restart_stalled, s.RESTART_AFTER_SECONDS = True, 0.0
        s._forced_at = s._stalled_since = time.monotonic()
        s._transcript.append({"role": "user", "text": "Did you check?"})
        error = await self.recover(s)
        self.assertIsInstance(error, StuckTurn)
        self.assertFalse(fallback.is_provider_failure(error))   # the same model, not the next one
        self.assertTrue(s._resume_stalled(error))
        self.assertEqual((s._stalled_since, s._forced_at, s._stall_restarts), (0.0, 0.0, 1))
        session = SimpleNamespace(send_client_content=AsyncMock())
        await s._carry_over(session)
        kwargs = session.send_client_content.call_args.kwargs
        self.assertTrue(kwargs["turn_complete"])                 # she answers, the user is waiting
        self.assertIn("user: Did you check?", kwargs["turns"]["parts"][0]["text"])
        await s._carry_over(session)                             # a later model fallback is context only
        self.assertFalse(session.send_client_content.call_args.kwargs["turn_complete"])

    async def test_no_restart_after_a_reply_during_a_call_or_where_nobody_reconnects(self):
        s = GeminiLiveSession(Config())
        s.restart_stalled, s.RESTART_AFTER_SECONDS = True, 0.0
        s._forced_at = time.monotonic()
        s._replied()
        self.assertIsInstance(await self.recover(s), asyncio.CancelledError)
        s._forced_at = time.monotonic()
        s._pending_calls.add("c1")                               # its result may still wake her
        self.assertIsInstance(await self.recover(s), asyncio.CancelledError)
        self.assertTrue(s._forced_at)
        s._pending_calls.clear()
        s.restart_stalled = False                                # the speaker has one connection
        self.assertIsInstance(await self.recover(s), asyncio.CancelledError)
        s.restart_stalled, s._stall_restarts = True, s.MAX_STALL_RESTARTS
        s._forced_at = time.monotonic()
        error = await self.recover(s)                            # too many: the next model's turn
        self.assertIsInstance(error, StuckTurn)
        self.assertFalse(s._resume_stalled(error))
        self.assertFalse(s._resume_stalled(ValueError("bug")))


class SilentWorkTests(unittest.IsolatedAsyncioTestCase):
    """2026-10-05 18:36:23: three blocking terminal calls after a spoken
    request and not a word from her."""

    def session(self, **state):
        s = GeminiLiveSession(Config())
        now = time.monotonic()
        s.ack_silent_work, s._running_blocking = True, 1
        s._last_user_speech, s._silent_since = now - 4.0, now - 2.0
        for key, value in state.items():
            setattr(s, key, value)
        return s, now

    def test_blocking_work_without_a_word_is_acknowledged_once(self):
        s, now = self.session()
        self.assertTrue(s._silent_work_due(now))
        s._silent_acked = True
        self.assertFalse(s._silent_work_due(now))

    def test_not_when_she_spoke_first_or_the_call_is_quick_or_over(self):
        s, now = self.session()
        s._last_audio_at = now - 3.0                             # "checking..." then the call
        self.assertFalse(s._silent_work_due(now))
        s, now = self.session()
        s._silent_since = now - 0.5
        self.assertFalse(s._silent_work_due(now))
        s, now = self.session(_running_blocking=0)
        self.assertFalse(s._silent_work_due(now))

    def test_only_after_spoken_words_and_only_where_the_clip_is_heard(self):
        s, now = self.session(_last_user_speech=0.0)             # typed chat, or her own heartbeat
        self.assertFalse(s._silent_work_due(now))
        s, now = self.session()
        s._last_user_speech = now - 120.0
        self.assertFalse(s._silent_work_due(now))
        s, now = self.session(ack_silent_work=False)             # the speaker plays no clips
        self.assertFalse(s._silent_work_due(now))

    async def test_says_the_clip_instead_of_prompting_a_model_that_cannot_speak(self):
        s, _ = self.session()
        s._say_clip = AsyncMock()
        session = SimpleNamespace(send_client_content=AsyncMock())
        worker = asyncio.create_task(s._task_status(session))
        try:
            await asyncio.sleep(.7)
            s._say_clip.assert_awaited_once_with("working")
            session.send_client_content.assert_not_awaited()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


class TaskStatusTests(unittest.IsolatedAsyncioTestCase):
    """2026-09-28 08:37:57: a silent Gmail fetch, then 26s of nothing."""
    def session(self, started_ago=2.0, **state):
        s = GeminiLiveSession(Config())
        now = time.monotonic()
        s._last_user_speech = now - started_ago - 0.5
        s._last_turn_done_at = now - started_ago + 0.02  # her tool-call turn ended
        s._working["c1"] = {"what": "Search Gmail for Alex", "started": now - started_ago,
                            "heard_at": s._last_user_speech, "noted": 0.0, "notes": 0}
        for key, value in state.items():
            setattr(s, key, value)
        return s, now

    def test_silent_task_gets_an_acknowledgement(self):
        s, now = self.session()
        self.assertEqual(s._status_due(now)[:2], ("c1", "ack"))

    def test_not_before_the_grace_period(self):
        s, now = self.session(started_ago=0.5)
        self.assertIsNone(s._status_due(now))

    def test_no_ack_when_she_already_said_something(self):
        s, now = self.session()
        s._last_audio_at = s._working["c1"]["started"] - 0.3  # "checking your email..." then the call
        self.assertIsNone(s._status_due(now))
        self.assertTrue(s._working["c1"]["noted"])

    def test_never_over_the_user_or_her_own_speech_or_an_open_turn(self):
        s, now = self.session()
        s._last_user_speech = now - 0.3
        self.assertIsNone(s._status_due(now))
        s, now = self.session()
        s._audio.put_nowait((0, b"\0\0"))
        self.assertIsNone(s._status_due(now))
        s, now = self.session()
        s._last_turn_done_at = 0.0
        self.assertIsNone(s._status_due(now))
        s, now = self.session(_running_blocking=1)
        self.assertIsNone(s._status_due(now))

    def test_progress_every_interval_then_stops(self):
        s, now = self.session(started_ago=40.0)
        s._working["c1"]["noted"] = now - s.PROGRESS_EVERY_SECONDS - 1
        s._last_audio_at = s._working["c1"]["noted"]
        s._last_turn_done_at = s._last_audio_at + 2  # her "on it" reply is over
        self.assertEqual(s._status_due(now)[1], "progress")
        s._working["c1"]["notes"] = s.MAX_PROGRESS_NOTES
        self.assertIsNone(s._status_due(now))

    def test_flux_uses_the_live_indicator_instead_of_spoken_progress(self):
        s, now = self.session(started_ago=40.0)
        s.from_paired_phone = True
        self.assertIsNone(s._status_due(now))

    async def test_prompts_her_once_as_a_turn(self):
        s, _ = self.session()
        session = SimpleNamespace(send_client_content=AsyncMock())
        worker = asyncio.create_task(s._task_status(session))
        try:
            await asyncio.sleep(.5)
            session.send_client_content.assert_awaited_once()
            kwargs = session.send_client_content.call_args.kwargs
            self.assertTrue(kwargs["turn_complete"])
            text = kwargs["turns"].parts[0].text
            self.assertIn("Search Gmail for Alex", text)
            self.assertIn("Do not call any tool", text)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


class MissionVisibilityTests(unittest.TestCase):
    def test_mission_browser_steps_are_always_shown(self):
        from omarchy_ai.execution import missions
        from omarchy_ai.execution.actions import ActionResult
        with patch.object(missions, "run_action", return_value=ActionResult(True, "ok")) as run:
            missions.run_step({"action": "browser_task", "say": "", "args": {"url": "https://www.google.com", "goal": "x"}})
        self.assertEqual(run.call_args.args[1]["show"], "yes")


class TvMicrophoneTests(unittest.TestCase):
    """While casting, the TV receiver's microphone replaces the desktop one (2026-09-27)."""

    def session(self):
        from unittest.mock import patch
        from omarchy_ai.config import Config
        from omarchy_ai.voice.gemini_live import GeminiLiveSession
        with patch("omarchy_ai.voice.gemini_live.EchoCancellation"):
            return GeminiLiveSession(Config())

    def sent(self, s, tv_chunk):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        desktop = b"\x01\x00" * 320
        reads = iter([desktop, b""])
        mic = SimpleNamespace(stdout=SimpleNamespace(read=AsyncMock(side_effect=lambda n: next(reads))))
        s._tv_mic = SimpleNamespace(read=lambda n: tv_chunk) if tv_chunk is not ... else None
        got = []
        s._gate = lambda chunk, rms, now: [chunk]
        session = SimpleNamespace(send_realtime_input=AsyncMock(side_effect=lambda audio: got.append(audio.data)))
        with self.assertRaises(RuntimeError):
            asyncio.run(s._send_audio(session, mic))
        return got, desktop

    def test_tv_audio_replaces_the_desktop_mic(self):
        s = self.session()
        tv = b"\x07\x00" * 320
        got, _ = self.sent(s, tv)
        self.assertEqual(got, [tv])
        self.assertEqual(s._tv_frames, 1)

    def test_desktop_mic_when_the_tv_is_silent_or_absent(self):
        for tv in (None, ...):
            s = self.session()
            got, desktop = self.sent(s, tv)
            self.assertEqual(got, [desktop])
