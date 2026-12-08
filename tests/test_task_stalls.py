"""Background tasks that stalled or failed on 2026-11-24, one class per cause:
read-only commands judged risky and the owner's policy missing from tasks,
one approval ending the whole assignment, the phone no longer asked after
~20 s, and the paid API worker asked for in the owner's own task."""

import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import no_live_desktop  # noqa: F401 -- no real notification, push or desktop command
from omarchy_ai.runtime import runtime as runtime_mod
from omarchy_ai.runtime.executors.base import (
    DIAGNOSE,
    DONE,
    NEEDS_APPROVAL,
    TEST,
    WORK,
    Assignment,
    Report,
)
from omarchy_ai.runtime.executors.system_agent import SystemAgent
from omarchy_ai.runtime.permissions import Assessment, Risk, Scope, classify, decide

from test_task_runtime import (
    FakeModel,
    RuntimeHarness,
    ScriptedJev,
    ScriptExecutor,
    git_repo,
)

setUpModule, tearDownModule = no_live_desktop.without_session_probe()


# ------------------------------------------------------------------ RC1 rules
class ReadOnlyRiskTests(unittest.TestCase):
    ws = Path.home() / "proj"

    def assess(self, command):
        return classify(command, self.ws, Scope(workspaces=[self.ws]))

    def test_read_only_forms_of_floor_tools_are_reads(self):
        for command in (
            "crontab -l",
            "ufw status",
            "nft list ruleset",
            "iptables -L -n",
            "iptables -nvL",
            "firewall-cmd --list-all",
            "fdisk -l",
            "parted -l",
            "parted /dev/sdz print",
            "modprobe -n snd_dummy",
            "passwd -S",
            "chsh -l",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.assess(command).risk, Risk.LOW)
        self.assertEqual(self.assess("nc -zv host.example 22").risk, Risk.NORMAL)

    def test_their_changing_forms_keep_the_floor(self):
        for command, risk in (
            ("crontab -e", Risk.ELEVATED),
            ("crontab jobs.txt", Risk.ELEVATED),
            ("crontab -r", Risk.ELEVATED),
            ("ufw allow 22", Risk.HIGH),
            ("iptables -A INPUT -j DROP", Risk.HIGH),
            ("iptables -L -Z", Risk.HIGH),
            ("nft add rule inet x y drop", Risk.HIGH),
            ("firewall-cmd --add-port=22/tcp", Risk.HIGH),
            ("fdisk /dev/sdz", Risk.HIGH),
            ("parted /dev/sdz rm 1", Risk.HIGH),
            ("modprobe snd_dummy", Risk.HIGH),
            ("nc host.example 22", Risk.ELEVATED),
            ("sudo crontab -l", Risk.HIGH),
            ("crontab -l > /etc/cron.d/x", Risk.HIGH),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.assess(command).risk, risk)
        self.assertTrue(self.assess("crontab -r").owner_asks)

    def test_read_only_systemctl_verbs(self):
        for command in (
            "systemctl --user show-environment",
            "systemctl show-environment",
            "systemctl --user list-jobs",
            "systemctl is-system-running",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.assess(command).risk, Risk.LOW)
        self.assertEqual(
            self.assess("systemctl --user set-environment A=1").risk, Risk.ELEVATED
        )

    def test_a_secret_that_cannot_reach_the_output_is_not_a_secret_read(self):
        for command in (
            "secret-tool lookup service example >/dev/null 2>&1 && echo stored",
            "secret-tool lookup service example | wc -c",
            "secret-tool search service example | grep -c label",
            "secret-tool search service example | grep '^attribute'",
            "secret-tool search service example 2>&1 | grep -v '^secret'",
            "printenv EXAMPLE_TOKEN >/dev/null && echo set",
            '[ -n "$EXAMPLE_TOKEN" ]',
            'TOKEN=$(omarchy-ai-vault get "Example service"); '
            'curl -s -H "Authorization: Bearer $TOKEN" https://api.example.com/v1/items',
        ):
            with self.subTest(command=command):
                assessment = self.assess(command)
                self.assertLess(assessment.risk, Risk.HIGH, assessment.reasons)
                self.assertEqual(
                    decide(
                        "command",
                        command,
                        assessment,
                        auto_approve=Risk.NORMAL,
                        grants=set(),
                    ).behavior,
                    "allow",
                )

    def test_a_secret_read_into_the_output_still_asks(self):
        for command in (
            "secret-tool lookup service example",
            "secret-tool lookup service example 2>/dev/null",
            "secret-tool search service example",
            "secret-tool search service example | grep secret",
            "X=$(secret-tool lookup service example); echo $X",
            'curl -H "Authorization: Bearer $(secret-tool lookup service example)" https://x.example >/dev/null',
            "echo $EXAMPLE_TOKEN",
            "printenv EXAMPLE_API_KEY",
            'curl -H "Authorization: Bearer $EXAMPLE_TOKEN" https://x.example',
            "cat ~/.ssh/id_ed25519",
            "gh auth token",
        ):
            with self.subTest(command=command):
                self.assertEqual(self.assess(command).risk, Risk.HIGH)


class OwnerDecisionTests(unittest.TestCase):
    def owner(self, assessment):
        return decide(
            "command",
            "x",
            assessment,
            auto_approve=Risk.NORMAL,
            grants=set(),
            owner_task=True,
        ).behavior

    def test_owner_task_runs_up_to_elevated(self):
        self.assertEqual(
            self.owner(Assessment(Risk.ELEVATED, ["restarts a service"])), "allow"
        )
        self.assertEqual(
            decide(
                "command",
                "x",
                Assessment(Risk.ELEVATED, ["restarts a service"]),
                auto_approve=Risk.NORMAL,
                grants=set(),
            ).behavior,
            "ask",
        )

    def test_high_destructive_sends_and_always_ask_still_ask(self):
        self.assertEqual(self.owner(Assessment(Risk.HIGH, ["runs as root"])), "ask")
        self.assertEqual(
            self.owner(Assessment(Risk.ELEVATED, ["x"], always_ask=True)), "ask"
        )
        self.assertEqual(
            self.owner(Assessment(Risk.BLOCKED, ["formats a filesystem"])), "deny"
        )
        ws = Path.home() / "proj"
        for command in (
            "git push",
            "git reset --hard",
            "git clean -fd",
            "gh issue create -t x -b y",
            "curl -X POST -H 'Authorization: x' https://x.example",
            "sshpass ssh admin@host.example uptime",
            "rm -r ~/Downloads/old",
            "find . -name '*.tmp' -delete",
        ):
            with self.subTest(command=command):
                assessment = classify(command, ws, Scope(workspaces=[ws]))
                self.assertTrue(assessment.owner_asks, assessment.reasons)
                self.assertEqual(self.owner(assessment), "ask")


class OwnerTaskRuntimeTests(RuntimeHarness):
    def setUp(self):
        super().setUp()
        from omarchy_ai.core import identities

        identities.add("owner")
        identities.add("guest")
        identities.set_owner("owner")

    def run_as(self, person, how, command):
        from omarchy_ai.core import identities

        seen = []

        def work(a, ctx):
            r = ctx.run_command(command, a.workspace, 10)
            seen.append(r)
            if "request" in r:
                return Report(NEEDS_APPROVAL, claim="needs it", approval=r["request"])
            return Report(DONE, claim="ran it")

        runtime = self.runtime(
            [ScriptExecutor("SYSTEM_AGENT", work)], ScriptedJev(directives=["FAIL"])
        )
        token = identities.set_current(identities.Identity(person, how))
        try:
            task = runtime.start("a job", str(self.ws), background=False)
        finally:
            identities.reset_current(token)
        return self.store.load(task.id), seen[0]

    def test_the_owners_elevated_command_runs_and_a_guests_asks(self):
        # `eval true`: ELEVATED ("evaluates a dynamic string") and harmless.
        task, result = self.run_as("owner", "voice", "eval true")
        self.assertEqual(
            (result["decision"], result.get("exit_code")), ("allow", 0), result
        )
        self.assertIsNone(task.pending_approval)
        task, result = self.run_as("guest", "voice", "eval true")
        self.assertEqual(result["decision"], "ask")
        self.assertEqual(task.status, "waiting_approval")

    def test_the_owners_push_still_asks(self):
        git_repo(self.ws)
        task, result = self.run_as("owner", "phone", "git push origin main")
        self.assertEqual(result["decision"], "ask", result)
        self.assertEqual(task.status, "waiting_approval")


# ------------------------------------------------------- RC2 one approval
class AskingCtx:
    cancel_requested = False

    def __init__(self, asks):
        self.asks, self.commands, self.ran = set(asks), [], []

    def run_command(self, command, cwd=None, timeout=120):
        self.commands.append(command)
        if command in self.asks:
            return {
                "command": command,
                "decision": "ask",
                "risk": "ELEVATED",
                "exit_code": None,
                "request": {
                    "fingerprint": f"command:{command}",
                    "subject": command,
                    "command": command,
                    "risk": "ELEVATED",
                    "reasons": ["restarts a service"],
                },
                "output": "NEEDS USER APPROVAL (ELEVATED): restarts a service",
            }
        self.ran.append(command)
        return {"command": command, "decision": "allow", "exit_code": 0, "output": "ok"}


def run(cmd):
    return {"action": "run", "commands": [cmd]}


def finish(status="done"):
    return {"action": "finish", "status": status, "summary": "s"}


class OneApprovalTests(unittest.TestCase):
    def assignment(self, role=WORK):
        return Assignment("t", role, "fix audio", "do it", "/tmp")

    def test_the_model_learns_it_needs_approval_and_takes_another_way(self):
        model = FakeModel(
            [run("systemctl --user restart x"), run("x-tool fix"), finish()]
        )
        ctx = AskingCtx({"systemctl --user restart x"})
        report = SystemAgent(model).run(self.assignment(), ctx)
        self.assertEqual(report.status, DONE)
        self.assertEqual(ctx.ran, ["x-tool fix"])
        told = model.briefs[1]["recent_actions"][-1]["result"][0]
        self.assertEqual(told["decision"], "not_run")
        self.assertIn("restarts a service", told["output"])
        self.assertNotIn("request", told)

    def test_asking_again_stops_for_that_approval(self):
        model = FakeModel(
            [run("systemctl --user restart x"), run("systemctl --user restart x")]
        )
        report = SystemAgent(model).run(
            self.assignment(), AskingCtx({"systemctl --user restart x"})
        )
        self.assertEqual(report.status, NEEDS_APPROVAL)
        self.assertEqual(report.approval["command"], "systemctl --user restart x")

    def test_giving_up_with_no_other_way_asks_for_it(self):
        for status in ("failed", "blocked"):
            with self.subTest(status=status):
                model = FakeModel([run("systemctl --user restart x"), finish(status)])
                report = SystemAgent(model).run(
                    self.assignment(), AskingCtx({"systemctl --user restart x"})
                )
                self.assertEqual(report.status, NEEDS_APPROVAL)
                self.assertEqual(
                    report.approval["fingerprint"], "command:systemctl --user restart x"
                )

    def test_checking_roles_keep_going_around_it(self):
        for role in (TEST, DIAGNOSE):
            with self.subTest(role=role):
                cmd = "systemctl --user restart x"
                model = FakeModel([run(cmd), run(cmd), run("true"), finish()])
                ctx = AskingCtx({cmd})
                report = SystemAgent(model, default_role=role).run(
                    self.assignment(role), ctx
                )
                self.assertEqual(report.status, DONE)
                self.assertEqual(ctx.ran, ["true"])
                self.assertIn(
                    "only checking",
                    model.briefs[1]["recent_actions"][-1]["result"][0]["output"],
                )
                model = FakeModel([run(cmd)] * 3)
                report = SystemAgent(model, default_role=role).run(
                    self.assignment(role), AskingCtx({cmd})
                )
                self.assertEqual(report.status, NEEDS_APPROVAL)


# ------------------------------------------------- RC3 the phone keeps asking
class PhoneApprovalTests(RuntimeHarness):
    def waiting_task(self):
        git_repo(self.ws)

        def work(a, ctx):
            r = ctx.run_command("git clean -n", a.workspace, 10)
            return Report(NEEDS_APPROVAL, claim="need git clean", approval=r["request"])

        runtime = self.runtime([ScriptExecutor("SYSTEM_AGENT", work)], ScriptedJev())
        task = runtime.start("tidy the repo", str(self.ws), background=False)
        return runtime, self.store.load(task.id)

    def test_the_prompt_is_handed_a_lasting_notice_and_the_backoff(self):
        runtime, task = self.waiting_task()
        started, real_thread = [], threading.Thread
        with (
            patch.object(runtime_mod, "_phone") as phone,
            patch.object(runtime_mod, "_flux_approval_available", return_value=True),
            patch.object(runtime_mod, "_approval_prompt"),
            patch.object(
                runtime_mod.threading,
                "Thread",
                side_effect=lambda target, args=(), kwargs=None, **kw: (
                    started.append((target, args, kwargs or {}))
                    or real_thread(target=lambda: None)
                ),
            ),
        ):
            runtime_mod._notify(runtime, task, "waiting_approval")
        phone.assert_not_called()  # one ping when the fingerprint is answered at once
        [prompt] = [s for s in started if s[0] is runtime_mod._fingerprint_prompt]
        self.assertTrue(prompt[2]["again"])
        self.assertIn("fingerprint", prompt[2]["notice"][1])

    def test_the_fingerprint_prompt_comes_back_while_it_waits(self):
        # 2026-11-24: fluxd dropped the prompt after ~20 s and nothing asked again.
        runtime, task = self.waiting_task()
        answers = [
            (None, "no answer on the phone in time"),
            (None, "no answer on the phone in time"),
            (True, "approved with a fingerprint"),
        ]
        sleeps = []
        with (
            patch(
                "omarchy_ai.execution.flux_approve.request", side_effect=answers
            ) as asked,
            patch.object(runtime_mod, "_phone") as phone,
            patch.object(runtime, "respond") as respond,
        ):
            runtime_mod._fingerprint_prompt(
                runtime,
                task,
                task.pending_approval["fingerprint"],
                again=(1, 2),
                notice=("Approve?", "body"),
                sleep=sleeps.append,
            )
        self.assertEqual(asked.call_count, 3)
        self.assertEqual(sleeps, [1, 2])
        phone.assert_called_once_with(
            "Approve?", "body", kind="approval", conversation=task.conversation
        )
        respond.assert_called_once_with(task.id, approve=True, channel="fingerprint")

    def test_it_stops_once_the_approval_is_answered_elsewhere(self):
        runtime, task = self.waiting_task()

        def answered_meanwhile(seconds):
            current = self.store.load(task.id)
            current.status, current.pending_approval = "running", None
            self.store.save(current)

        with (
            patch(
                "omarchy_ai.execution.flux_approve.request",
                return_value=(None, "no answer on the phone in time"),
            ) as asked,
            patch.object(runtime, "respond") as respond,
        ):
            runtime_mod._fingerprint_prompt(
                runtime,
                task,
                task.pending_approval["fingerprint"],
                again=(1,),
                sleep=answered_meanwhile,
            )
        self.assertEqual(asked.call_count, 1)
        respond.assert_not_called()

    def test_no_enrolled_phone_is_not_asked_again(self):
        runtime, task = self.waiting_task()
        with patch(
            "omarchy_ai.execution.flux_approve.request",
            return_value=(None, "no phone is enrolled for fingerprint approval"),
        ) as asked:
            runtime_mod._fingerprint_prompt(
                runtime,
                task,
                task.pending_approval["fingerprint"],
                again=(1,),
                sleep=lambda s: None,
            )
        self.assertEqual(asked.call_count, 1)


# ------------------------------------------ RC6 the owner's paid API worker
class OwnerApiWorkerTests(RuntimeHarness):
    def test_the_owners_task_uses_the_api_worker_without_asking(self):
        from omarchy_ai.core import identities

        identities.add("owner")
        identities.set_owner("owner")
        self.config["task_api_worker"] = "fallback"
        for person, how, waits in (("owner", "voice", False), (None, None, True)):
            with self.subTest(person=person):
                agent = ScriptExecutor(
                    "SYSTEM_AGENT", lambda a, ctx: Report(DONE, claim="done")
                )
                runtime = self.runtime([agent], ScriptedJev())
                token = identities.set_current(identities.Identity(person, how))
                try:
                    with patch.object(type(runtime), "_coding_ready", return_value=[]):
                        task = self.store.load(
                            runtime.start("a job", str(self.ws), background=False).id
                        )
                finally:
                    identities.reset_current(token)
                if waits:
                    self.assertEqual(task.status, "waiting_approval")
                    self.assertEqual(task.pending_approval["kind"], "api")
                else:
                    self.assertNotEqual(task.status, "waiting_approval", task.result)
                    self.assertIn(f"api-worker:{task.id}", task.grants)
                    self.assertTrue(agent.calls)


if __name__ == "__main__":
    unittest.main()
