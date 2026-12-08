"""Worker backends (runtime/llm.py): Claude Code, then Codex, then the API;
and the browser failure diagnosis (execution/browser_inspect.py)."""
import io
import json
import subprocess
import time
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import patch

import no_live_desktop  # noqa: F401 -- run alone too: no real notification, push or desktop command
from omarchy_ai.runtime import llm
from omarchy_ai.runtime.llm import WorkerModel, WorkerModelError


def done(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def claude_says(result, is_error=False):
    return done(json.dumps({"type": "result", "is_error": is_error, "result": result}))


def codex_events(*items, error=None):
    lines = [json.dumps({"type": "thread.started"})]
    lines += [json.dumps({"type": "item.completed", "item": item}) for item in items]
    if error:
        lines.append(json.dumps({"type": "turn.failed", "error": {"message": error}}))
    return done("\n".join(lines))


class BackendTests(unittest.TestCase):
    def setUp(self):
        llm._cooldown.clear()
        patch("omarchy_ai.config.load_config",
              return_value=SimpleNamespace(task_worker_backends=["claude", "codex", "api"], task_agent_model="auto")).start()
        patch.object(llm, "_cli_ready", return_value=True).start()
        patch.object(llm, "_binary", side_effect=lambda name: name).start()
        self.addCleanup(patch.stopall)
        self.api_calls = []

    def worker(self):
        wm = WorkerModel()
        wm._order = ["claude", "codex", "api"]

        def api(system, user, **kw):
            self.api_calls.append(user)
            return {"from": "api"}
        wm._api_complete = api
        wm._api_model = lambda: "s/small"
        return wm

    def test_claude_is_first_and_runs_with_no_tools(self):
        with patch.object(subprocess, "run", return_value=claude_says('{"action": "run", "commands": ["ss"]}')) as run:
            self.assertEqual(self.worker().complete("SYS", {"goal": "g"})["action"], "run")
        argv = run.call_args.args[0]
        self.assertEqual(argv[:4], ["claude", "-p", "--tools", ""])
        self.assertIn("--safe-mode", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), {"goal": "g"})

    def test_clis_run_the_real_binary_not_the_mise_wrapper(self):
        # 2026-10-07 21:11 to 2026-10-08 00:29: bare `claude`/`codex` were mise
        # wrappers that never returned under the service's PATH.
        patch.stopall()
        llm._agents.clear()
        self.addCleanup(llm._agents.clear)
        real = {"claude": "/opt/real/claude", "codex": "/opt/real/codex"}
        agent = lambda name: SimpleNamespace(detect=lambda: {"authenticated": True, "path": real[name]})  # noqa: E731
        replies = [claude_says("not json"), claude_says("still not json"),
                   codex_events({"type": "agent_message", "text": '{"action": "finish"}'})]
        with patch.object(llm, "_agent", side_effect=agent), \
                patch.object(subprocess, "run", side_effect=replies) as run:
            self.assertEqual(self.worker().complete("SYS", "u"), {"action": "finish"})
        self.assertEqual([call.args[0][0] for call in run.call_args_list],
                         ["/opt/real/claude", "/opt/real/claude", "/opt/real/codex"])

    def test_an_undetected_cli_still_runs_by_name(self):
        patch.stopall()
        with patch.object(llm, "_agent", side_effect=OSError("no such agent")):
            self.assertEqual(llm._binary("claude"), "claude")
        with patch.object(llm, "_agent", return_value=SimpleNamespace(detect=lambda: {"path": None})):
            self.assertEqual(llm._binary("codex"), "codex")

    def test_escalation_moves_claude_to_opus(self):
        token = llm.TIER.set(1)
        try:
            with patch.object(subprocess, "run", return_value=claude_says("{}")) as run:
                wm = self.worker()
                wm.complete("SYS", "u")
        finally:
            llm.TIER.reset(token)
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(wm.last_used, "claude-code:opus")

    def test_claude_out_of_quota_falls_to_codex_and_sits_out(self):
        replies = [claude_says("Claude AI usage limit reached", is_error=True),
                   codex_events({"type": "agent_message", "text": '{"action": "finish"}'})]
        with patch.object(subprocess, "run", side_effect=replies):
            wm = self.worker()
            self.assertEqual(wm.complete("SYS", "u"), {"action": "finish"})
        self.assertEqual(wm.last_used, "codex:default")
        self.assertGreater(llm._cooldown["claude"], time.time() + 3000)
        self.assertEqual(wm.backends(), ["codex", "api"])

    def test_codex_acting_on_its_own_is_never_used(self):
        replies = [claude_says("not json at all"), claude_says("still not json"),
                   codex_events({"type": "command_execution", "command": "cat ~/.ssh/id_ed25519"},
                                {"type": "agent_message", "text": '{"action": "finish"}'})]
        with patch.object(subprocess, "run", side_effect=replies):
            self.assertEqual(self.worker().complete("SYS", "u"), {"from": "api"})
        self.assertEqual(len(self.api_calls), 1)

    def test_missing_clis_go_straight_to_the_api(self):
        with patch.object(llm, "_cli_ready", return_value=False), patch.object(subprocess, "run") as run:
            self.assertEqual(self.worker().complete("SYS", "u"), {"from": "api"})
        run.assert_not_called()

    def test_timeout_backend_is_skipped_until_cooldown_expires(self):
        wm = self.worker()
        with patch.object(llm, "_cli_complete", side_effect=[WorkerModelError("timed out"), {"ok": True}]) as cli:
            self.assertEqual(wm.complete("s", "u"), {"ok": True})
        self.assertEqual(cli.call_count, 2)
        self.assertNotIn("claude", wm.backends())
        with patch.object(llm.time, "time", return_value=llm._cooldown["claude"] + 1):
            self.assertIn("claude", wm.backends())

    def test_backend_fallback_shares_one_deadline(self):
        wm = self.worker()
        now = [0.0]
        allowances = []

        def fail(backend, system, content, tier, timeout):
            allowances.append(timeout)
            now[0] += timeout
            raise WorkerModelError("timed out")

        def api(system, user, timeout, retries):
            allowances.append(timeout)
            return {"ok": True}

        wm._api_complete = api
        with patch.object(llm.time, "monotonic", side_effect=lambda: now[0]), \
                patch.object(llm, "_cli_complete", side_effect=fail):
            self.assertEqual(wm.complete("s", "u", timeout=90), {"ok": True})
        self.assertEqual(allowances, [30, 30, 30])

    def test_cli_is_passed_over_unpenalised_when_its_share_of_the_deadline_is_too_short(self):
        wm = self.worker()
        allowances = []

        def api(system, user, timeout, retries):
            allowances.append(timeout)
            return {"ok": True}

        wm._api_complete = api
        with patch.object(llm.time, "monotonic", return_value=0.0), patch.object(llm, "_cli_complete") as cli:
            self.assertEqual(wm.complete("s", "u", timeout=25), {"ok": True})
        cli.assert_not_called()
        self.assertEqual(allowances, [25])
        self.assertEqual(llm._cooldown, {})
        self.assertEqual(wm.backends(), ["claude", "codex", "api"])

    def test_short_deadline_still_tries_a_cli_that_is_the_last_backend(self):
        wm = self.worker()
        wm._order = ["claude"]
        with patch.object(llm, "_cli_complete", return_value={"ok": True}) as cli:
            self.assertEqual(wm.complete("s", "u", timeout=5), {"ok": True})
        cli.assert_called_once()

    def test_everything_failing_raises_with_every_reason(self):
        def broken(*a, **kw):
            raise WorkerModelError("gateway down")
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("x", 1)):
            wm = self.worker()
            wm._api_complete = broken
            with self.assertRaises(WorkerModelError) as caught:
                wm.complete("SYS", "u")
        self.assertIn("claude:", str(caught.exception))
        self.assertIn("codex:", str(caught.exception))
        self.assertIn("gateway down", str(caught.exception))

    def test_a_pinned_model_or_injected_transport_is_api_only(self):
        self.assertEqual(WorkerModel("x/y", transport=lambda p, t: {}).backends(), ["api"])
        self.assertEqual(WorkerModel(transport=lambda p, t: {}).backends(), ["api"])

    def test_gateway_out_of_credits_is_benched_not_asked_every_call(self):
        # 2026-11-24: a 402 from the Gateway was retried on every call and
        # the task failed with a working backend after it.
        self.addCleanup(llm._cooldown.clear)
        wm = self.worker()
        wm._order = ["api", "claude"]
        calls = []

        def out(*a, **kw):
            calls.append(1)
            raise WorkerModelError("Gateway request failed (HTTP 402): payment required")
        wm._api_complete = out
        with patch.object(subprocess, "run", return_value=claude_says('{"ok": true}')):
            self.assertEqual(wm.complete("SYS", "u"), {"ok": True})
            self.assertEqual(wm.backends(), ["claude"])
            self.assertEqual(wm.complete("SYS", "u"), {"ok": True})
        self.assertEqual(len(calls), 1)
        self.assertGreater(llm._cooldown["api"], time.time() + 3000)

    def test_a_transient_gateway_error_does_not_bench_it(self):
        wm = self.worker()
        wm._order = ["api", "claude"]
        wm._api_complete = lambda *a, **kw: (_ for _ in ()).throw(WorkerModelError("Gateway request timed out"))
        with patch.object(subprocess, "run", return_value=claude_says('{"ok": true}')):
            wm.complete("SYS", "u")
        self.assertEqual(wm.backends(), ["api", "claude"])

    def test_the_quota_alert_for_the_gateway_benches_the_api_worker(self):
        import shutil
        import tempfile
        from pathlib import Path
        from omarchy_ai.core import provider_health

        folder = Path(tempfile.mkdtemp(prefix="worker-quota-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        provider_health.disable()
        self.addCleanup(provider_health.disable)
        provider_health.enable(folder / "provider_health.json")
        wm = self.worker()
        self.assertEqual(wm.backends(), ["claude", "codex", "api"])
        provider_health.record("quota", "vercel", "exhausted", time.time() + 600, "HTTP 402")
        self.assertEqual(wm.backends(), ["claude", "codex"])
        provider_health.clear("quota", "vercel")
        self.assertEqual(wm.backends(), ["claude", "codex", "api"])


class OllamaTests(unittest.TestCase):
    def setUp(self):
        llm._cooldown.clear()
        llm._ollama_cache.clear()
        self.addCleanup(llm._cooldown.clear)
        self.addCleanup(llm._ollama_cache.clear)
        self.config = SimpleNamespace(task_worker_backends=["ollama", "api"], task_agent_model="auto",
                                      ollama_url="http://ollama.test:11434/", ollama_model="example")
        patch("omarchy_ai.config.load_config", return_value=self.config).start()
        self.http = patch.object(llm.urllib.request, "urlopen").start()
        self.addCleanup(patch.stopall)
        self.worker = WorkerModel(max_tokens=123)
        self.worker._order = ["ollama", "api"]
        self.worker._api_complete = lambda *a, **kw: {"from": "api"}
        self.worker._api_model = lambda: "s/small"

    def response(self, payload):
        return io.BytesIO(json.dumps(payload).encode())

    def tags(self):
        return self.response({"models": [{"name": self.config.ollama_model}]})

    def test_ollama_is_the_last_default_and_needs_its_server_set(self):
        from omarchy_ai.config import Config
        # 2026-11-24: with the CLIs and the Gateway out, a task failed while a
        # configured Ollama could have answered.
        self.assertEqual(Config().task_worker_backends, ["local", "claude", "codex", "api", "ollama"])
        self.assertIsNone(Config().ollama_url)
        self.assertIsNone(Config().ollama_model)
        self.worker._order = None
        with patch.object(self.worker, "_setup"), patch.object(llm, "_cli_ready", return_value=True):
            self.http.return_value = self.tags()
            self.assertEqual(self.worker.backends(), ["ollama", "api"])
            self.http.reset_mock()
            self.worker._order = None
            self.config.task_worker_backends = []
            self.assertEqual(self.worker.backends(), ["claude", "codex", "api", "ollama"])
            # Not configured: skipped without asking any server.
            llm._ollama_cache.clear()
            self.http.reset_mock()
            self.worker._order = None
            self.config.ollama_url = None
            self.assertEqual(self.worker.backends(), ["claude", "codex", "api"])
            self.http.assert_not_called()

    def test_ready_matches_either_field_and_normalizes_latest(self):
        for field in ("name", "model"):
            for configured, listed in (("example", "example:latest"), ("example:latest", "example")):
                with self.subTest(field=field, configured=configured):
                    llm._ollama_cache.clear()
                    self.config.ollama_model = configured
                    self.http.return_value = self.response({"models": [{field: listed}]})
                    self.assertTrue(llm._ollama_ready())
                    self.http.assert_called_with("http://ollama.test:11434/api/tags", timeout=1.5)

    def test_missing_configuration_never_probes(self):
        for field in ("ollama_url", "ollama_model"):
            with patch.object(self.config, field, None):
                self.assertFalse(llm._ollama_ready())
        self.http.assert_not_called()

    def test_model_missing_is_not_ready(self):
        self.http.return_value = self.response({"models": [{"name": "example:other"}]})
        self.assertFalse(llm._ollama_ready())
        self.assertEqual(llm._cooldown, {})

    def test_down_server_is_skipped_without_benching(self):
        self.http.side_effect = urllib.error.URLError("offline")
        self.assertEqual(self.worker.complete("SYS", "u"), {"from": "api"})
        self.assertEqual(self.worker.backends(), ["api"])
        self.assertEqual(llm._cooldown, {})
        self.http.assert_called_once()

    def test_up_and_down_are_cached_until_expiry(self):
        for ready in (True, False):
            with self.subTest(ready=ready):
                llm._ollama_cache.clear()
                self.http.reset_mock()
                self.http.side_effect = [self.tags() if ready else OSError("offline"), self.tags()]
                with patch.object(llm.time, "monotonic", return_value=100) as clock:
                    self.assertEqual(llm._ollama_ready(), ready)
                    clock.return_value = 129
                    self.assertEqual(llm._ollama_ready(), ready)
                    self.http.assert_called_once()
                    clock.return_value = 131
                    self.assertTrue(llm._ollama_ready())
                    self.assertEqual(self.http.call_count, 2)

    def test_config_change_reprobes(self):
        self.http.side_effect = [self.tags(), self.response({"models": []})]
        self.assertTrue(llm._ollama_ready())
        self.config.ollama_model = "other"
        self.assertFalse(llm._ollama_ready())
        self.assertEqual(self.http.call_count, 2)

    def test_json_reply_payload_label_and_think(self):
        for model in ("example", "gpt-oss:20b"):
            with self.subTest(model=model):
                self.config.ollama_model = model
                self.http.side_effect = [self.tags(), self.response({"message": {"content": '{"ok": true}'}})]
                self.assertEqual(self.worker.model, "ollama:" + model)
                self.assertEqual(self.worker.complete("SYS", {"goal": "g"}), {"ok": True})
                self.assertEqual(self.worker.last_used, "ollama:" + model)
                request = self.http.call_args.args[0]
                self.assertEqual(request.full_url, "http://ollama.test:11434/api/chat")
                self.assertEqual(request.get_method(), "POST")
                payload = json.loads(request.data)
                expected = {"model": model, "stream": False, "format": "json",
                            "messages": [{"role": "system", "content": "SYS"},
                                         {"role": "user", "content": '{"goal": "g"}'}],
                            "options": {"temperature": 0, "num_predict": 123}}
                if "gpt-oss" in model:
                    expected["think"] = "low"
                self.assertEqual(payload, expected)
                self.assertGreater(self.http.call_args.kwargs["timeout"], 0)
                self.assertLessEqual(self.http.call_args.kwargs["timeout"], 30)

    def test_schema_retry_and_failure_invalidate_readiness(self):
        for second, result in (('{"ok": true}', {"ok": True}), ("invalid", {"from": "api"})):
            with self.subTest(second=second):
                llm._ollama_cache.clear()
                self.http.reset_mock()
                self.http.side_effect = [self.tags(), self.response({"message": {"content": "invalid"}}),
                                         self.response({"message": {"content": second}})]
                self.assertEqual(self.worker.complete("SYS", "u"), result)
                self.assertEqual(self.http.call_count, 3)
                payload = json.loads(self.http.call_args.args[0].data)
                self.assertIn("previous reply", payload["messages"][-1]["content"])
                if second == "invalid":
                    self.assertEqual(llm._ollama_cache, {})
                    self.assertGreater(llm._cooldown["ollama"], time.time())

    def test_mid_call_failure_benches_and_reprobes_after_cooldown(self):
        self.http.side_effect = [self.tags(), OSError("offline"), self.tags()]
        self.assertEqual(self.worker.complete("SYS", "u"), {"from": "api"})
        self.assertEqual(llm._ollama_cache, {})
        self.assertAlmostEqual(llm._cooldown["ollama"], time.time() + llm.FAILURE_COOLDOWN, delta=2)
        with patch.object(llm.time, "time", return_value=llm._cooldown["ollama"] + 1):
            self.assertEqual(self.worker.backends(), ["ollama", "api"])
        self.assertEqual(self.http.call_count, 3)


class BrowserDiagnosisTests(unittest.TestCase):
    # The tab from the real 2026-09-26 failure, as inspect() read it.
    SIGNED_OUT_GITHUB = {"url": "https://github.com/omacom/omarchy/issues?q=is%3Aissue+state%3Aopen",
                         "title": "Issues · omacom/omarchy · GitHub", "signed_in_user": "",
                         "sign_in_prompts": ["Sign in", "Sign up"], "password_field": False, "captcha": False,
                         "dialogs": [], "alerts": [], "controls": [{"label": "New issue", "disabled": False}]}

    def test_signed_out_site_is_named_as_the_cause(self):
        from omarchy_ai.execution.browser_inspect import diagnose
        [cause] = diagnose(self.SIGNED_OUT_GITHUB, "New issue")
        self.assertIn("not signed in to github.com", cause)
        self.assertIn("'New issue'", cause)
        self.assertIn("show_browser", cause)

    def test_a_provider_button_means_she_signs_in_herself(self):
        # 2026-09-27 10:24: "until the user signs in" made her hand it back.
        from omarchy_ai.execution.browser_inspect import diagnose
        state = dict(self.SIGNED_OUT_GITHUB, url="https://github.com/login",
                     sign_in_prompts=["Continue with Google", "Continue with Apple"])
        [cause] = diagnose(state)
        self.assertIn("Click 'Continue with Google'", cause)
        self.assertIn("Never type a password", cause)
        self.assertNotIn("until the user signs in", cause)

    def test_signed_in_page_with_disabled_control_and_error(self):
        from omarchy_ai.execution.browser_inspect import diagnose
        state = dict(self.SIGNED_OUT_GITHUB, signed_in_user="omribenami", sign_in_prompts=[],
                     alerts=["Title can't be blank"], controls=[{"label": "Submit new issue", "disabled": True}])
        causes = diagnose(state, "Submit new issue")
        self.assertEqual(len(causes), 2)
        self.assertIn("Title can't be blank", causes[0])
        self.assertIn("disabled", causes[1])

    def test_failed_browser_task_result_carries_the_cause(self):
        from omarchy_ai.execution import actions
        from omarchy_ai.execution.actions import ActionResult
        stopped = ActionResult(False, "Browser task stopped after 10 actions: Stopped repeated interaction with New "
                                      "issue. The task tab has been left open; completion was not verified.")
        with patch("omarchy_ai.execution.browser_jev.run_browser_task", return_value=stopped), \
             patch("omarchy_ai.execution.browser_inspect.inspect", return_value=dict(self.SIGNED_OUT_GITHUB)):
            result = actions.browser_task({"goal": "open an issue"})
        self.assertFalse(result.ok)
        self.assertIn("not signed in to github.com", result.message)
        self.assertIn("'New issue'", result.message)

    def test_diagnosis_never_turns_into_a_new_failure(self):
        from omarchy_ai.execution.browser_inspect import explain_stop
        with patch("omarchy_ai.execution.browser_inspect.inspect", side_effect=OSError("browser gone")):
            self.assertEqual(explain_stop("x"), "")

    def test_tools_are_registered_and_inspection_is_read_only(self):
        from omarchy_ai.execution.actions import ACTIONS
        from omarchy_ai.execution.tools import TOOLS
        from omarchy_ai.voice.switchboard import READ_ONLY
        names = {t["name"] for t in TOOLS}
        self.assertTrue({"inspect_browser", "show_browser"} <= names & set(ACTIONS))
        self.assertIn("inspect_browser", READ_ONLY)
        self.assertNotIn("show_browser", READ_ONLY)


if __name__ == "__main__":
    unittest.main()
