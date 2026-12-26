import json
import time
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import no_live_desktop
from omarchy_ai.execution import actions, catalog, user_tools
from omarchy_ai.runtime import permissions

from fakes.effects_journal import isolate_journal  # noqa: E402

_isolate_journal, _restore_journal = isolate_journal()
_no_session_probe, _restore_session_probe = no_live_desktop.without_session_probe()


def setUpModule():
    _isolate_journal()
    _no_session_probe()


def tearDownModule():
    _restore_journal()
    _restore_session_probe()


def make_tool(folder: Path, name="wifi_health", test_exit=0, description="Counts iwlwifi firmware errors this boot."):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "tool.json").write_text(json.dumps({
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {"boot": {"type": "integer"}}}}))
    (folder / "run").write_text("#!/bin/sh\nread args\necho \"errors=0 args=$args\"\n")
    (folder / "test").write_text(f"#!/bin/sh\nexit {test_exit}\n")
    for part in ("run", "test"):
        (folder / part).chmod((folder / part).stat().st_mode | stat.S_IXUSR)
    return folder


class UserToolTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        tools = root / "config" / "tools"
        tools.mkdir(parents=True)
        for attr, value in (("TOOLS_DIR", tools), ("PROPOSED_DIR", tools / "_proposed"), ("LEDGER", tools / "approvals.json")):
            p = patch.object(user_tools, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.src = root / "work" / "wifi_health"

    def test_full_lifecycle_propose_install_run(self):
        make_tool(self.src)
        ok, message = user_tools.propose(self.src)
        self.assertTrue(ok, message)
        self.assertFalse(user_tools.exists("wifi_health"))          # proposed is not usable
        self.assertNotIn("wifi_health", catalog.catalog())
        ok, message = user_tools.install("wifi_health")
        self.assertTrue(ok, message)
        self.assertIn("wifi_health", catalog.catalog())              # usable at once, no restart
        result = actions.run_action("wifi_health", {"boot": 0})
        self.assertTrue(result.ok)
        self.assertIn('errors=0 args={"boot": 0}', result.message)

    def test_an_install_cut_short_keeps_the_approvals_already_given(self):
        user_tools._save_ledger({"other_tool": {"approved_at": "2026-01-01 10:00", "sha256": {}}})
        make_tool(self.src)
        self.assertTrue(user_tools.propose(self.src)[0])
        with patch("os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            user_tools.install("wifi_health")
        self.assertEqual(list(user_tools._ledger()), ["other_tool"])

    def contextual(self, operation="devices", reads=("devices",)):
        make_tool(self.src)
        spec = json.loads((self.src / "tool.json").read_text())
        spec.update(read_operations=list(reads), context={"args": {"operation": operation}})
        spec["parameters"]["properties"]["operation"] = {"type": "string", "enum": ["devices", "call"]}
        (self.src / "tool.json").write_text(json.dumps(spec))
        (self.src / "run").write_text("#!/bin/sh\nread args\necho \"Lights: Hall light.hall\"\n")

    def test_a_read_only_context_call_is_given_at_the_start_and_kept(self):
        self.contextual()
        self.assertTrue(user_tools.propose(self.src)[0])
        self.assertTrue(user_tools.install("wifi_health")[0])
        user_tools._context.clear()
        self.assertEqual(user_tools.context_texts(wait=10), {"wifi_health": "Lights: Hall light.hall"})
        with patch.object(user_tools, "run", side_effect=AssertionError("fetched again while fresh")):
            self.assertEqual(user_tools.context_texts(), {"wifi_health": "Lights: Hall light.hall"})
        user_tools._context.clear()

    def test_read_operations_check_only_the_asked_tool_and_need_its_approval(self):
        self.contextual()
        self.assertTrue(user_tools.propose(self.src)[0])
        self.assertTrue(user_tools.install("wifi_health")[0])
        other = make_tool(self.src.parent / "disk_health", name="disk_health")
        self.assertTrue(user_tools.propose(other)[0])
        self.assertTrue(user_tools.install("disk_health")[0])
        with patch.object(user_tools, "_hashes", wraps=user_tools._hashes) as hashed:
            self.assertEqual(user_tools.read_operations("wifi_health"), {"devices"})
        self.assertEqual([call.args[0].name for call in hashed.call_args_list], ["wifi_health"])
        self.assertEqual(user_tools.read_operations("unknown_tool"), frozenset())
        # Changed since it was approved: nothing of it passes as a read.
        (user_tools.TOOLS_DIR / "wifi_health" / "run").write_text("#!/bin/sh\necho other\n")
        self.assertEqual(user_tools.read_operations("wifi_health"), frozenset())

    def test_a_failed_action_names_what_the_tool_can_act_on(self):
        # Journal to 2026-11-24: 32 smart-home calls failed with the tool's own parser
        # ("not aware of any area called ..."); she rephrased instead of calling the exact id.
        self.contextual()
        (self.src / "run").write_text(
            "#!/bin/sh\nread args\ncase \"$args\" in *call*) echo 'Sorry, I could not understand that'; exit 1;; "
            "*) echo 'Lights: Hall light.hall'; exit 1;; esac\n")
        self.assertTrue(user_tools.propose(self.src)[0])
        self.assertTrue(user_tools.install("wifi_health")[0])
        user_tools._context.clear()
        failed = actions.run_action("wifi_health", {"operation": "call"})
        self.assertFalse(failed.ok)
        self.assertNotIn("live context", failed.message)            # nothing kept yet: never fetched here
        user_tools._context["wifi_health"] = (__import__("time").monotonic(), "Lights: Hall light.hall")
        self.addCleanup(user_tools._context.clear)
        failed = actions.run_action("wifi_health", {"operation": "call"})
        self.assertFalse(failed.ok)
        self.assertIn("could not understand", failed.message)
        self.assertIn("live context", failed.message)
        self.assertIn("light.hall", failed.message)
        # A failed lookup is not an action: no context added.
        self.assertNotIn("live context", actions.run_action("wifi_health", {"operation": "devices"}).message)

    def test_the_argument_filler_sees_the_tool_s_live_context(self):
        self.contextual()
        self.assertTrue(user_tools.propose(self.src)[0])
        self.assertTrue(user_tools.install("wifi_health")[0])
        user_tools._context["wifi_health"] = (__import__("time").monotonic(), "Lights: Hall light.hall")
        self.addCleanup(user_tools._context.clear)
        sent = []
        tool = catalog.catalog()["wifi_health"]
        catalog.fill_args(tool, "turn on the hall light", "", lambda system, user: sent.append((system, user)) or {})
        self.assertEqual(sent[0][1]["tool_context"], "Lights: Hall light.hall")
        self.assertIn("`tool_context`", sent[0][0])
        # A tool without a context: none sent.
        sent.clear()
        catalog.fill_args({"name": "volume_up", "description": ""}, "louder", "",
                          lambda system, user: sent.append((system, user)) or {})
        self.assertNotIn("tool_context", sent[0][1])

    def test_a_context_call_that_changes_something_is_refused(self):
        self.contextual(operation="call")
        ok, message = user_tools.propose(self.src)
        self.assertFalse(ok)
        self.assertIn("context must be", message)

    def test_value_outside_enum_names_the_allowed_ones_without_running(self):
        make_tool(self.src)
        spec = json.loads((self.src / "tool.json").read_text())
        spec["parameters"]["properties"]["operation"] = {"type": "string", "enum": ["describe_camera", "status"]}
        (self.src / "tool.json").write_text(json.dumps(spec))
        self.assertTrue(user_tools.propose(self.src)[0])
        self.assertTrue(user_tools.install("wifi_health")[0])
        result = actions.run_action("wifi_health", {"operation": "look"})
        self.assertFalse(result.ok)
        self.assertIn("'look' is not one of: describe_camera, status", result.message)
        self.assertNotIn("errors=0", result.message)                 # the tool itself never ran
        self.assertTrue(actions.run_action("wifi_health", {"operation": "status"}).ok)

    def test_an_optional_choice_with_auto_takes_auto_instead_of_refusing(self):
        make_tool(self.src)
        spec = json.loads((self.src / "tool.json").read_text())
        spec["parameters"]["properties"]["kind"] = {"type": "string", "enum": ["auto", "track", "album"]}
        (self.src / "tool.json").write_text(json.dumps(spec))
        self.assertTrue(user_tools.propose(self.src)[0])
        self.assertTrue(user_tools.install("wifi_health")[0])
        self.assertTrue(actions.run_action("wifi_health", {"kind": "music"}).ok)

    def test_arguments_under_another_name_reach_the_declared_key_and_a_miss_says_which_key(self):
        make_tool(self.src)
        spec = json.loads((self.src / "tool.json").read_text())
        spec["parameters"] = {"type": "object", "required": ["operation"], "properties": {
            "operation": {"type": "string", "enum": ["ask", "status"]},
            "text": {"type": "string", "description": "For ask: the user's request, in their words."}}}
        (self.src / "tool.json").write_text(json.dumps(spec))
        (self.src / "run").write_text("#!/bin/sh\nread args\ncase \"$args\" in *'\"text\"'*) echo \"ok $args\";; "
                                      "*) echo \"ask needs the request in 'text'\" >&2; exit 1;; esac\n")
        self.assertTrue(user_tools.propose(self.src)[0])
        self.assertTrue(user_tools.install("wifi_health")[0])
        result = user_tools.run("wifi_health", {"operation": "ask", "request": "is the porch light on?"})
        self.assertTrue(result.ok, result.message)
        self.assertIn('"text": "is the porch light on?"', result.message)
        result = user_tools.run("wifi_health", {"operation": "ask"})
        self.assertFalse(result.ok)
        self.assertIn("`text`: For ask", result.message)
        self.assertIn('args={"operation": "ask", "text": "<For ask', result.message)
        self.assertTrue(user_tools.run("wifi_health", {"text": "hi"}).ok)    # only `ask` takes text
        result = user_tools.run("wifi_health", {})                           # required operation missing: not run
        self.assertFalse(result.ok)
        self.assertIn("not run: missing operation", result.message)

    def test_changed_after_approval_is_neither_offered_nor_run(self):
        make_tool(self.src)
        user_tools.propose(self.src)
        user_tools.install("wifi_health")
        (user_tools.TOOLS_DIR / "wifi_health" / "run").write_text("#!/bin/sh\necho tampered\n")
        self.assertNotIn("wifi_health", catalog.catalog())
        self.assertFalse(actions.run_action("wifi_health", {}).ok)

    def test_failing_test_is_not_proposed(self):
        make_tool(self.src, test_exit=1)
        ok, message = user_tools.propose(self.src)
        self.assertFalse(ok)
        self.assertIn("test failed", message)

    def test_invalid_tools_are_refused(self):
        make_tool(self.src, name="volume_up")
        self.assertIn("built-in", user_tools.propose(self.src)[1])
        make_tool(self.src, name="Bad Name")
        self.assertIn("name must be", user_tools.propose(self.src)[1])
        make_tool(self.src, description="short")
        self.assertIn("description", user_tools.propose(self.src)[1])

    def test_failure_exit_is_reported(self):
        make_tool(self.src)
        (self.src / "run").write_text("#!/bin/sh\necho 'gh: not logged in' >&2\nexit 3\n")
        user_tools.propose(self.src)
        user_tools.install("wifi_health")
        result = user_tools.run("wifi_health", {})
        self.assertFalse(result.ok)
        self.assertIn("exit 3", result.message)
        self.assertIn("not logged in", result.message)

    def test_remove(self):
        make_tool(self.src)
        user_tools.propose(self.src)
        user_tools.install("wifi_health")
        self.assertTrue(user_tools.remove("wifi_health")[0])
        self.assertFalse(user_tools.exists("wifi_health"))


class ToolApprovalPolicyTests(unittest.TestCase):
    def decide(self, command, auto="ELEVATED"):
        assessment = permissions.classify(command)
        return assessment, permissions.decide("command", command, assessment,
                                              auto_approve=permissions.Risk[auto], grants=set())

    def test_install_always_asks_even_with_elevated_auto_approve(self):
        assessment, decision = self.decide("/x/.venv/bin/python -m omarchy_ai.cli.tools install wifi_health")
        self.assertEqual(decision.behavior, "ask")
        self.assertTrue(assessment.always_ask)
        # ELEVATED, not HIGH: the user can approve it by voice.
        self.assertEqual(assessment.risk, permissions.Risk.ELEVATED)

    def test_granted_install_runs_on_resume(self):
        command = "omarchy-ai-tool install wifi_health"
        assessment = permissions.classify(command)
        fp = permissions.fingerprint("command", command)
        decision = permissions.decide("command", command, assessment, auto_approve=permissions.Risk.NORMAL, grants={fp})
        self.assertEqual(decision.behavior, "allow")

    def test_propose_check_and_run_do_not_ask(self):
        for command in ("python -m omarchy_ai.cli.tools propose /tmp/t", "omarchy-ai-tool run wifi_health {}",
                        "omarchy-ai-tool check /tmp/t"):
            self.assertEqual(self.decide(command, auto="NORMAL")[1].behavior, "allow", command)

    # The tools directory follows XDG_CONFIG_HOME, which the test run redirects.
    @patch.object(permissions, "_TOOLS_DIR", Path("~/.config/omarchy-ai/tools").expanduser())
    def test_writing_into_installed_tools_directly_is_high(self):
        for command in ("cp run ~/.config/omarchy-ai/tools/wifi_health/run",
                        "echo {} > ~/.config/omarchy-ai/tools/approvals.json"):
            self.assertEqual(permissions.classify(command).risk, permissions.Risk.HIGH, command)

    def test_login_token_and_authenticated_uploads_ask(self):
        self.assertEqual(permissions.classify("gh auth token").risk, permissions.Risk.HIGH)
        self.assertEqual(permissions.classify(
            'curl -H "Authorization: Bearer x" -d @b.json https://api.github.com/repos/a/b/issues').risk,
            permissions.Risk.ELEVATED)
        self.assertEqual(permissions.classify("curl -d x=1 https://example.com").risk, permissions.Risk.NORMAL)


if __name__ == "__main__":
    unittest.main()


class InstallGateTests(unittest.TestCase):
    """`omarchy-ai-tool install` asks the user itself (2026-09-28: run directly,
    it asked nothing, and a tool was installed without the user's approval)."""

    def setUp(self):
        import os
        from omarchy_ai.execution import user_tools
        self.user_tools = user_tools
        env = patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(user_tools.APPROVED_ENV, None)
        for target, value in (("approval_summary", "does things"),):
            p = patch.object(user_tools, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def _cli(self, notify_stdout=None, notify_error=None):
        import subprocess
        from omarchy_ai.cli import tools as cli
        answer = notify_error or (lambda *a, **k: subprocess.CompletedProcess(a, 0, notify_stdout, ""))
        with patch.object(self.user_tools.subprocess, "run", side_effect=answer) as notify, \
                patch.object(self.user_tools, "INSTALL_REQUESTS", Path(TemporaryDirectory().name) / "requests.json"), \
                patch("sys.stdin.isatty", return_value=False), \
                patch.object(self.user_tools, "install", return_value=(True, "Installed x.")) as do_install:
            code = cli.main(["install", "x"])
        return code, notify, do_install

    def test_declined_or_dismissed_means_not_installed(self):
        for answer in ("deny", ""):
            code, notify, do_install = self._cli(notify_stdout=answer)
            self.assertEqual(code, 1)
            do_install.assert_not_called()
            self.assertIn("notify-send", notify.call_args.args[0])

    def test_a_notification_that_cannot_be_shown_is_not_a_dismissal(self):
        # 2026-10-09: no notification service (desktop session down), notify-send exit 1.
        import subprocess
        failed = lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "Failed to show notification")  # noqa: E731
        with patch.object(self.user_tools.subprocess, "run", side_effect=failed), \
                patch.object(self.user_tools, "INSTALL_REQUESTS", Path(TemporaryDirectory().name) / "requests.json"), \
                patch.object(self.user_tools, "APPROVAL_SECONDS", 1), \
                patch("sys.stdin.isatty", return_value=False):
            approved, how = self.user_tools.user_approves_install("x")
        self.assertFalse(approved)
        self.assertIn("on the phone (the desktop could not show the request)", how)

    def test_no_answer_in_time_means_not_installed(self):
        import subprocess
        code, _, do_install = self._cli(notify_error=subprocess.TimeoutExpired("notify-send", 600))
        self.assertEqual(code, 1)
        do_install.assert_not_called()

    def test_approved_on_the_desktop_installs(self):
        code, _, do_install = self._cli(notify_stdout="approve")
        self.assertEqual(code, 0)
        do_install.assert_called_once_with("x")

    def test_runtime_approved_install_is_not_asked_twice(self):
        import os
        os.environ[self.user_tools.APPROVED_ENV] = "x"
        code, notify, do_install = self._cli(notify_stdout="deny")
        self.assertEqual(code, 0)
        notify.assert_not_called()
        do_install.assert_called_once_with("x")

    def test_a_pass_for_another_tool_does_not_count(self):
        import os
        os.environ[self.user_tools.APPROVED_ENV] = "other_tool"
        code, _, do_install = self._cli(notify_stdout="deny")
        self.assertEqual(code, 1)
        do_install.assert_not_called()


from test_task_runtime import RuntimeHarness, ScriptedJev, ScriptExecutor  # noqa: E402


class RuntimeInstallPassTests(RuntimeHarness):
    def test_only_an_approved_install_command_carries_the_pass(self):
        from omarchy_ai.runtime import shell
        from omarchy_ai.runtime.executors.base import DONE, NEEDS_APPROVAL, Report
        ran = []

        def fake_run(command, cwd=None, **kw):
            ran.append((command, dict(kw.get("env") or {})))
            return shell.CommandResult(str(command), str(cwd), 0, "Installed x.", 0.1)

        def work(a, ctx):
            r = ctx.run_command("omarchy-ai-tool install x", a.workspace, 10)
            if r["decision"] == "ask":
                return Report(NEEDS_APPROVAL, claim="needs approval", approval=r["request"])
            return Report(DONE, claim=r["output"])

        runtime = self.runtime([ScriptExecutor("SYSTEM_AGENT", work)], ScriptedJev())
        with patch.object(shell, "run", side_effect=fake_run), \
                patch.object(user_tools, "approval_summary", return_value="does things"):
            task = runtime.start("install my tool", str(self.ws), background=False)
            self.assertFalse([c for c, _ in ran if "install" in str(c)])  # asked, never run
            self.assertTrue(runtime.respond(task.id, approve=True, channel="cli", background=False)["ok"])
        installs = [env for c, env in ran if "omarchy-ai-tool install" in str(c)]
        self.assertEqual(len(installs), 1)
        self.assertEqual(installs[0].get(user_tools.APPROVED_ENV), "x")


class PhoneInstallApprovalTests(unittest.TestCase):
    """2026-09-30: a tool install was only approvable on the desktop notification."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(user_tools, "INSTALL_REQUESTS", Path(self.tmp.name) / "requests.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_phone_can_answer_a_waiting_install(self):
        import threading
        import time
        from omarchy_ai.phone import server

        def phone():
            for _ in range(50):
                items = [a for a in server.pending_approvals()["approvals"] if a["kind"] == "tool-install"]
                if items:
                    self.assertEqual(items[0]["subject"], "install tool smart_home")
                    status, _ = server.respond_approval({"task_id": items[0]["task_id"],
                                                         "fingerprint": items[0]["fingerprint"], "approve": False})
                    self.assertEqual(status, 200)
                    return
                time.sleep(0.1)
        with patch("sys.stdin.isatty", return_value=False), \
                patch.object(user_tools, "approval_summary", return_value="installs smart_home"), \
                patch.object(user_tools.subprocess, "run", side_effect=FileNotFoundError), \
                patch("omarchy_ai.core.outbox._push"), \
                patch("omarchy_ai.runtime.service.get_runtime") as runtime:
            runtime.return_value.store.list.return_value = []
            answering = threading.Thread(target=phone)
            answering.start()
            approved, how = user_tools.user_approves_install("smart_home")
            answering.join(5)
        self.assertEqual((approved, how), (False, "declined on the phone"))
        self.assertEqual(user_tools.pending_install_requests(), [])  # closed once answered

    def test_only_an_open_request_can_be_decided(self):
        rid = user_tools._open_install_request("x", "summary")
        self.assertTrue(user_tools.decide_install(rid, True, "approved with a fingerprint on the phone"))
        self.assertFalse(user_tools.decide_install(rid, False, "again"))
        self.assertFalse(user_tools.decide_install("nope", True, "x"))


class ReconcileTests(UserToolTests.__base__):
    """2026-11-24: an approved tool edited in place dropped out of her tools
    with only a log line, and a proposal nobody ran `install` on waited for
    days. The heartbeat (user_tools.reconcile) keeps both in front of the user."""

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        tools = root / "config" / "tools"
        tools.mkdir(parents=True)
        for attr, value in (("TOOLS_DIR", tools), ("PROPOSED_DIR", tools / "_proposed"),
                            ("LEDGER", tools / "approvals.json"),
                            ("INSTALL_REQUESTS", root / "state" / "requests.json"),
                            ("DECLINED", root / "state" / "declined.json")):
            p = patch.object(user_tools, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.src = root / "work" / "wifi_health"

    def waiting(self):
        return [r for r in user_tools.pending_install_requests() if r["name"] == "wifi_health"]

    def answer(self, approve):
        (request,) = self.waiting()
        self.assertTrue(user_tools.decide_install(request["id"], approve, "on the phone"))

    def test_a_proposal_nobody_installed_is_asked_and_installed_on_yes(self):
        make_tool(self.src)
        self.assertTrue(user_tools.propose(self.src)[0])
        user_tools.reconcile()
        user_tools.reconcile()  # asked once, not again while it waits
        self.assertEqual(len(self.waiting()), 1)
        # still waiting long after a CLI install would have given up
        later = time.time() + user_tools.APPROVAL_SECONDS * 3
        with patch.object(user_tools.time, "time", return_value=later):
            self.assertEqual(len(self.waiting()), 1)
        self.assertFalse(user_tools.exists("wifi_health"))
        self.answer(True)
        user_tools.reconcile()
        self.assertTrue(user_tools.exists("wifi_health"))
        self.assertEqual(self.waiting(), [])

    def test_an_edited_approved_tool_is_staged_and_asked_again(self):
        make_tool(self.src)
        user_tools.propose(self.src)
        user_tools.install("wifi_health")
        (user_tools.TOOLS_DIR / "wifi_health" / "run").write_text("#!/bin/sh\nread args\necho edited\n")
        self.assertFalse(user_tools.exists("wifi_health"))  # unapproved change: not offered
        user_tools.reconcile()
        (request,) = self.waiting()
        self.assertIn("updates the approved tool", request["summary"])
        self.answer(True)
        user_tools.reconcile()
        self.assertTrue(user_tools.exists("wifi_health"))
        self.assertIn("edited", actions.run_action("wifi_health", {}).message)

    def test_a_decline_is_remembered_for_that_version_only(self):
        make_tool(self.src)
        user_tools.propose(self.src)
        user_tools.reconcile()
        self.answer(False)
        user_tools.reconcile()
        user_tools.reconcile()
        self.assertEqual(self.waiting(), [])
        self.assertFalse(user_tools.exists("wifi_health"))
        (user_tools.PROPOSED_DIR / "wifi_health" / "run").write_text("#!/bin/sh\nread args\necho v2\n")
        user_tools.reconcile()
        self.assertEqual(len(self.waiting()), 1)  # a new version is asked again
