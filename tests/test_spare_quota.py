import no_live_desktop  # noqa: F401 -- run alone too: no real notification or desktop command

import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from omarchy_ai.core import spare_quota

NOW = 1_800_000_000.0
HOUR = 3600


def config(**kw):
    base = dict(
        spare_quota_enabled=True,
        spare_quota_agents=["claude", "codex"],
        spare_quota_lead_hours=5.0,
        spare_quota_min_left_percent=5.0,
        spare_quota_repo="/repo",
    )
    base.update(kw)
    return SimpleNamespace(**base)


class SpareQuotaTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        for name, value in (
            ("STATE_PATH", self.dir / "state.json"),
            ("RUNS_DIR", self.dir / "runs"),
        ):
            p = patch.object(spare_quota, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.windows = {"claude": None, "codex": None}
        p = patch.dict(
            spare_quota.READERS,
            {a: (lambda a=a: self.windows[a]) for a in ("claude", "codex")},
        )
        p.start()
        self.addCleanup(p.stop)

    def readers(self):
        return {
            agent: Mock(side_effect=lambda a=agent: self.windows[a])
            for agent in spare_quota.AGENTS
        }

    def scheduled(self, reset, **extra):
        return dict(
            reset_at=reset, start_at=reset - 5 * HOUR, used=40, checked=NOW, **extra
        )

    def test_daily_frequency_and_schedule_for_both_providers(self):
        for agent in spare_quota.AGENTS:
            self.windows[agent] = spare_quota.Window(agent, NOW + 72 * HOUR, 40)
        readers = self.readers()
        with patch.dict(spare_quota.READERS, readers):
            self.assertEqual(spare_quota.tick(config(), NOW), 600)
            for offset in (600, HOUR, 24 * HOUR - 1):
                spare_quota.tick(config(), NOW + offset)
            for reader in readers.values():
                reader.assert_called_once()
            spare_quota.tick(config(), NOW + 24 * HOUR)
            for reader in readers.values():
                self.assertEqual(reader.call_count, 2)
        state = spare_quota.load_state()
        self.assertEqual(state["checked_at"], NOW + 24 * HOUR)
        for schedule in state["schedule"].values():
            self.assertEqual(schedule["start_at"], NOW + 67 * HOUR)

    def test_daily_reschedules_only_changes_over_one_hour(self):
        self.windows["claude"] = spare_quota.Window("claude", NOW + 72 * HOUR, 40)
        spare_quota.tick(config(), NOW)
        self.windows["claude"].reset_at += HOUR
        spare_quota.tick(config(), NOW + 24 * HOUR)
        self.assertEqual(
            spare_quota.load_state()["schedule"]["claude"]["reset_at"], NOW + 72 * HOUR
        )
        self.windows["claude"].reset_at += HOUR
        with self.assertLogs(spare_quota.log, level="INFO") as logs:
            spare_quota.tick(config(), NOW + 48 * HOUR)
        self.assertTrue(any("claude rescheduled" in line for line in logs.output))
        self.assertEqual(
            spare_quota.load_state()["schedule"]["claude"]["start_at"], NOW + 69 * HOUR
        )

    def test_unavailable_daily_keeps_future_drops_expired_never_guesses(self):
        spare_quota.save_state(
            {
                "schedule": {
                    "claude": self.scheduled(NOW + 30 * HOUR),
                    "codex": self.scheduled(NOW - HOUR),
                }
            }
        )
        readers = self.readers()
        with patch.dict(spare_quota.READERS, readers):
            spare_quota.tick(config(), NOW)
            state = spare_quota.load_state()
            self.assertIn("claude", state["schedule"])
            self.assertNotIn("codex", state["schedule"])
            spare_quota.tick(config(), NOW + HOUR)
            readers["codex"].assert_called_once()
            spare_quota.tick(config(), NOW + 24 * HOUR)
            self.assertEqual(readers["codex"].call_count, 2)
            spare_quota.tick(config(), NOW + 48 * HOUR)
        self.assertEqual(spare_quota.load_state()["schedule"], {})

    def test_prestart_reschedules_and_runs_only_if_new_start_due(self):
        for reset, should_run in ((NOW + 12 * HOUR, False), (NOW + 4 * HOUR, True)):
            with self.subTest(reset=reset):
                spare_quota.save_state(
                    {
                        "checked_at": NOW,
                        "schedule": {"claude": self.scheduled(NOW + 2 * HOUR)},
                    }
                )
                self.windows["claude"] = spare_quota.Window("claude", reset, 40)
                with patch.object(
                    spare_quota,
                    "launch",
                    return_value={"reset_at": reset, "name": "claude-x"},
                ) as go:
                    spare_quota.tick(config(), NOW)
                self.assertEqual(go.called, should_run)
                self.assertEqual(
                    spare_quota.load_state()["schedule"]["claude"]["reset_at"], reset
                )

    def test_prestart_skips_low_quota_and_persists_across_restart(self):
        self.windows["claude"] = spare_quota.Window("claude", NOW + 6 * HOUR, 40)
        spare_quota.tick(config(), NOW)
        self.windows["claude"].used = 96
        with patch.object(spare_quota, "launch") as go:
            spare_quota.tick(config(), NOW + HOUR)
            spare_quota.tick(config(), NOW + 2 * HOUR)
        go.assert_not_called()
        self.assertEqual(
            spare_quota.load_state()["runs"]["claude"]["skipped"], "insufficient quota"
        )

    def test_prestart_unavailable_retries_after_fifteen_minutes(self):
        reset = NOW + 2 * HOUR
        spare_quota.save_state(
            {"checked_at": NOW, "schedule": {"claude": self.scheduled(reset)}}
        )
        readers = self.readers()
        with (
            patch.dict(spare_quota.READERS, readers),
            patch.object(
                spare_quota,
                "launch",
                return_value={"reset_at": reset, "name": "claude-x"},
            ) as go,
        ):
            spare_quota.tick(config(), NOW)
            self.assertEqual(
                spare_quota.load_state()["schedule"]["claude"]["retry_at"], NOW + 900
            )
            self.assertEqual(spare_quota.tick(config(), NOW + 600), 300)
            readers["claude"].assert_called_once()
            self.windows["claude"] = spare_quota.Window("claude", reset, 40)
            spare_quota.tick(config(), NOW + 900)
            spare_quota.tick(config(), NOW + 1200)
            go.assert_called_once()

    def test_restart_during_lead_starts_once_for_each_provider(self):
        for agent in spare_quota.AGENTS:
            self.windows[agent] = spare_quota.Window(agent, NOW + 6 * HOUR, 40)
        spare_quota.tick(config(), NOW)

        def launched(cfg, win, now):
            return {"reset_at": win.reset_at, "name": win.agent + "-x", "started": now}

        with patch.object(spare_quota, "launch", side_effect=launched) as go:
            spare_quota.tick(config(), NOW + 2 * HOUR)
            spare_quota.tick(config(), NOW + 3 * HOUR)
        self.assertEqual(go.call_count, 2)

    def test_handled_reset_tolerance_and_stop_boundary(self):
        for reset, last in ((NOW + HOUR, NOW + 2 * HOUR), (NOW + 600, None)):
            with self.subTest(reset=reset):
                state = {
                    "checked_at": NOW,
                    "schedule": {"claude": self.scheduled(reset)},
                }
                if last:
                    state["runs"] = {
                        "claude": {"reset_at": last, "skipped": "insufficient quota"}
                    }
                spare_quota.save_state(state)
                readers = self.readers()
                with (
                    patch.dict(spare_quota.READERS, readers),
                    patch.object(spare_quota, "launch") as go,
                ):
                    spare_quota.tick(config(), NOW)
                readers["claude"].assert_not_called()
                go.assert_not_called()

    def test_status_fetches_only_before_first_daily_check_and_never_launches(self):
        self.windows["claude"] = spare_quota.Window("claude", NOW + HOUR, 40)
        readers = self.readers()
        with (
            patch.dict(spare_quota.READERS, readers),
            patch.object(spare_quota, "launch") as go,
        ):
            text = spare_quota.status(config(), NOW)
            spare_quota.status(config(), NOW + 48 * HOUR)
        go.assert_not_called()
        for reader in readers.values():
            reader.assert_called_once()
        for text_part in ("last daily check:", "40% used", "resets", "run starts"):
            self.assertIn(text_part, text)

    def test_reset_announcement_deadline_and_persistence(self):
        reset = NOW + 200
        spare_quota.save_state(
            {
                "checked_at": NOW,
                "runs": {"claude": {"name": "claude-x", "reset_at": reset}},
            }
        )
        self.assertEqual(spare_quota.tick(config(), NOW), 200)
        spare_quota.RUNS_DIR.mkdir(parents=True)
        (spare_quota.RUNS_DIR / "claude-x.result.json").write_text(
            json.dumps({"commits": 0, "status": "done"})
        )
        with patch("omarchy_ai.core.outbox.send") as send:
            spare_quota.tick(config(), reset)
            spare_quota.tick(config(), reset + 1)
        send.assert_called_once()

    def test_first_tick_inside_lead_checks_live_usage_and_starts(self):
        self.windows["codex"] = spare_quota.Window("codex", NOW + 2 * HOUR, 95)
        readers = self.readers()
        with (
            patch.dict(spare_quota.READERS, readers),
            patch.object(
                spare_quota,
                "launch",
                return_value={"reset_at": NOW + 2 * HOUR, "name": "codex-x"},
            ) as go,
        ):
            spare_quota.tick(config(), NOW)
            spare_quota.tick(config(), NOW + 600)
        go.assert_called_once()
        self.assertEqual(readers["codex"].call_count, 2)

    def test_unavailable_prestart_does_not_block_other_agent_or_retry_at_cutoff(self):
        reset = NOW + 1200
        spare_quota.save_state(
            {
                "checked_at": NOW,
                "schedule": {
                    agent: self.scheduled(reset) for agent in spare_quota.AGENTS
                },
            }
        )
        self.windows["codex"] = spare_quota.Window("codex", reset, 40)
        readers = self.readers()
        with (
            patch.dict(spare_quota.READERS, readers),
            patch.object(
                spare_quota,
                "launch",
                return_value={"reset_at": reset, "name": "codex-x"},
            ) as go,
        ):
            spare_quota.tick(config(), NOW)
            spare_quota.tick(config(), NOW + 900)
        go.assert_called_once()
        readers["claude"].assert_called_once()
        self.assertEqual(go.call_args.args[1].agent, "codex")

    def test_launch_is_a_transient_unit_stopped_at_the_reset(self):
        win = spare_quota.Window("codex", NOW + 4 * HOUR, 30.0)
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return SimpleNamespace(
                returncode=1 if argv[0] == "systemctl" else 0, stdout="", stderr=""
            )

        with patch.object(spare_quota.subprocess, "run", side_effect=fake_run):
            run = spare_quota.launch(config(), win, NOW)
        argv = calls[-1]
        self.assertEqual(argv[:2], ["systemd-run", "--user"])
        self.assertIn("--unit=omarchy-ai-spare-codex", argv)
        self.assertIn(f"--property=RuntimeMaxSec={4 * HOUR}", argv)
        self.assertEqual(argv[-6:-4], ["run", "codex"])
        self.assertEqual(argv[-1], "pr")  # spare_quota_push_to_main is off by default
        self.assertEqual(run["reset_at"], win.reset_at)

    def test_launch_skips_while_a_run_is_active(self):
        win = spare_quota.Window("claude", NOW + HOUR, 30.0)
        ok = SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch.object(spare_quota.subprocess, "run", return_value=ok) as run:
            self.assertIsNone(spare_quota.launch(config(), win, NOW))
        self.assertEqual(run.call_args[0][0][0], "systemctl")

    def test_codex_week_not_started_has_nothing_to_spend(self):
        auth = self.dir / "auth.json"
        auth.write_text(
            json.dumps({"tokens": {"access_token": "t" * 8, "account_id": "a"}})
        )
        idle = {
            "rate_limit": {
                "secondary_window": {
                    "used_percent": 0,
                    "limit_window_seconds": 604800,
                    "reset_after_seconds": 604800,
                    "reset_at": NOW + 604800,
                }
            }
        }
        busy = {
            "rate_limit": {
                "secondary_window": {
                    "used_percent": 12,
                    "limit_window_seconds": 604800,
                    "reset_after_seconds": 9000,
                    "reset_at": NOW + 9000,
                }
            }
        }
        with patch.object(spare_quota, "CODEX_AUTH", auth):
            self.assertIsNone(spare_quota.codex_window(lambda u, h: idle, NOW))
            win = spare_quota.codex_window(lambda u, h: busy, NOW)
        self.assertEqual((win.reset_at, win.used), (NOW + 9000, 12.0))

    def test_claude_window_reads_the_weekly_reset(self):
        creds = self.dir / "creds.json"
        creds.write_text(
            json.dumps(
                {
                    "claudeAiOauth": {
                        "accessToken": "x" * 8,
                        "expiresAt": (NOW + HOUR) * 1000,
                    }
                }
            )
        )
        reset = datetime.fromtimestamp(NOW + 5000, timezone.utc).isoformat()
        seen = {}

        def fetch(url, headers):
            seen["url"] = url
            return {"seven_day": {"utilization": 83.0, "resets_at": reset}}

        with patch.object(spare_quota, "CLAUDE_CREDENTIALS", creds):
            win = spare_quota.claude_window(fetch, NOW)
            with patch.object(spare_quota, "_renew_claude_login", return_value=None):
                self.assertIsNone(
                    spare_quota.claude_window(fetch, NOW + 2 * HOUR)
                )  # expired, not renewed
        self.assertEqual(seen["url"], spare_quota.CLAUDE_USAGE_URL)
        self.assertAlmostEqual(win.reset_at, NOW + 5000)
        self.assertEqual(win.used, 83.0)

    def test_expired_claude_login_is_renewed_before_reading_usage(self):
        creds = self.dir / "creds.json"
        fresh_token = "y" * 8

        def write(expires, token):
            creds.write_text(
                json.dumps(
                    {
                        "claudeAiOauth": {
                            "accessToken": token,
                            "expiresAt": expires * 1000,
                        }
                    }
                )
            )

        write(NOW - HOUR, "x" * 8)
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv[1])
            if argv[1] == "-p":  # auth status alone did not renew it
                write(NOW + 8 * HOUR, fresh_token)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        reset = datetime.fromtimestamp(NOW + 5000, timezone.utc).isoformat()
        seen = {}

        def fetch(url, headers):
            seen["auth"] = headers["Authorization"]
            return {"seven_day": {"utilization": 40.0, "resets_at": reset}}

        with (
            patch.object(spare_quota, "CLAUDE_CREDENTIALS", creds),
            patch.object(spare_quota.subprocess, "run", side_effect=fake_run),
        ):
            win = spare_quota.claude_window(fetch, NOW)
        self.assertEqual(calls, ["auth", "-p"])
        self.assertEqual(seen["auth"], f"Bearer {fresh_token}")
        self.assertEqual(win.used, 40.0)

    def test_finished_run_is_announced_once(self):
        spare_quota.RUNS_DIR.mkdir(parents=True)
        (spare_quota.RUNS_DIR / "claude-x.result.json").write_text(
            json.dumps({"pr": "https://example.invalid/pr/1", "commits": 1})
        )
        state = {"runs": {"claude": {"name": "claude-x", "reset_at": NOW}}}
        with patch("omarchy_ai.core.outbox.send") as send:
            spare_quota._follow_up(config(), state, NOW)
            spare_quota._follow_up(config(), state, NOW)
        send.assert_called_once()
        self.assertIn("pr/1", send.call_args[0][0].body)

    def test_launch_passes_push_to_main_mode(self):
        win = spare_quota.Window("claude", NOW + 4 * HOUR, 30.0)
        calls = []

        def fake_run(argv, **kw):
            calls.append(argv)
            return SimpleNamespace(
                returncode=1 if argv[0] == "systemctl" else 0, stdout="", stderr=""
            )

        with patch.object(spare_quota.subprocess, "run", side_effect=fake_run):
            spare_quota.launch(config(spare_quota_push_to_main=True), win, NOW)
        self.assertEqual(calls[-1][-1], "main")

    def _pushed(self, name="claude-x"):
        spare_quota.RUNS_DIR.mkdir(parents=True, exist_ok=True)
        (spare_quota.RUNS_DIR / f"{name}.result.json").write_text(
            json.dumps({"pushed_to_main": True, "commits": 2, "shas": ["a", "b"],
                        "subjects": ["Fix the thing", "Speed up the other"],
                        "summary": "Fixed a crash in X; made Y faster."})
        )  # fmt: skip
        return {"runs": {"claude": {"name": name, "reset_at": NOW}}}

    def test_deploy_waits_for_open_conversation_then_tells_once(self):
        state = self._pushed()
        with (
            patch.object(spare_quota, "_conversation_open", return_value=True),
            patch.object(spare_quota, "launch_deploy") as go,
            patch("omarchy_ai.core.outbox.send") as send,
        ):
            spare_quota._follow_up(config(), state, NOW)
            send.assert_not_called()
            later = NOW + spare_quota.WAIT_NOTICE_SECONDS
            spare_quota._follow_up(config(), state, later)
            spare_quota._follow_up(config(), state, later + 600)
        go.assert_not_called()
        send.assert_called_once()
        self.assertIn("once no conversation is open", send.call_args[0][0].body)
        self.assertFalse(state["runs"]["claude"].get("announced"))

    def test_deploy_starts_when_free_and_reports_live_with_summary(self):
        state = self._pushed()
        with (
            patch.object(spare_quota, "_conversation_open", return_value=False),
            patch.object(spare_quota, "launch_deploy", return_value=True) as go,
            patch("omarchy_ai.core.outbox.send") as send,
        ):
            spare_quota._follow_up(config(), state, NOW)
            go.assert_called_once_with(unittest.mock.ANY, "claude-x")
            self.assertIn(
                "deploy_started", spare_quota.load_state()["runs"]["claude"]
            )  # saved before the restart
            spare_quota._follow_up(config(), state, NOW + 60)  # no deploy result yet
            send.assert_not_called()
            (spare_quota.RUNS_DIR / "claude-x.deploy.json").write_text(
                json.dumps({"status": "live"})
            )
            spare_quota._follow_up(config(), state, NOW + 200)
            spare_quota._follow_up(config(), state, NOW + 400)
        go.assert_called_once()
        send.assert_called_once()
        body = send.call_args[0][0].body
        self.assertIn("live now", body)
        self.assertIn("Fixed a crash in X", body)
        self.assertIn("Fix the thing; Speed up the other", body)

    def test_rolled_back_deploy_is_reported(self):
        body = spare_quota._message(
            "codex",
            {"pushed_to_main": True, "subjects": ["A"]},
            {"status": "rolled_back"},
        )
        self.assertIn("did not come back healthy", body)
        self.assertIn("still on main", body)


def git(repo, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}  # fmt: skip
    out = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    return out.stdout.strip()


class DeployTests(unittest.TestCase):
    """Real throwaway git repositories: an origin, the live checkout on a
    feature branch with uncommitted work, and a run's worktree."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        for name, value in (
            ("STATE_PATH", self.dir / "state.json"),
            ("RUNS_DIR", self.dir / "runs"),
        ):
            p = patch.object(spare_quota, name, value)
            p.start()
            self.addCleanup(p.stop)
        spare_quota.RUNS_DIR.mkdir()
        identity = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}  # fmt: skip
        p = patch.dict(os.environ, identity)
        p.start()
        self.addCleanup(p.stop)
        self.origin = self.dir / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True
        )
        seed = self.dir / "seed"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(seed)], check=True)
        git(seed, "checkout", "-q", "-b", "main")
        (seed / "a.py").write_text("a = 1\n")
        (seed / "b.py").write_text("b = 1\n")
        git(seed, "add", ".")
        git(seed, "commit", "-q", "-m", "base")
        git(seed, "push", "-q", "origin", "main")
        self.live = self.dir / "live"
        subprocess.run(
            ["git", "clone", "-q", str(self.origin), str(self.live)], check=True
        )
        git(self.live, "checkout", "-q", "-b", "feature")
        (self.live / "b.py").write_text("b = 2  # uncommitted work\n")
        self.base = git(seed, "rev-parse", "HEAD")
        self.seed = seed

    def run_commit(self, text="a = 2\n"):
        (self.seed / "a.py").write_text(text)
        git(self.seed, "commit", "-q", "-am", "fix a")
        sha = git(self.seed, "rev-parse", "HEAD")
        git(self.seed, "push", "-q", "origin", "main")
        (spare_quota.RUNS_DIR / "r.result.json").write_text(json.dumps({"shas": [sha]}))
        return sha

    def test_applies_to_live_branch_and_keeps_uncommitted_work(self):
        self.run_commit()
        with patch.object(spare_quota, "_systemctl", return_value="") as ctl, \
                patch.object(spare_quota, "_healthy", return_value=True):  # fmt: skip
            out = spare_quota.deploy("r", self.live)
        self.assertEqual(out["status"], "live", out)
        self.assertEqual((self.live / "a.py").read_text(), "a = 2\n")
        self.assertIn("uncommitted work", (self.live / "b.py").read_text())
        ctl.assert_any_call("restart", spare_quota.SERVICE)

    def test_unhealthy_restart_rolls_back_and_restarts_again(self):
        self.run_commit()
        before = git(self.live, "rev-parse", "HEAD")
        with patch.object(spare_quota, "_systemctl", return_value="") as ctl, \
                patch.object(spare_quota, "_healthy", return_value=False):  # fmt: skip
            out = spare_quota.deploy("r", self.live)
        self.assertEqual(out["status"], "rolled_back")
        self.assertEqual(git(self.live, "rev-parse", "HEAD"), before)
        self.assertEqual((self.live / "a.py").read_text(), "a = 1\n")
        self.assertIn("uncommitted work", (self.live / "b.py").read_text())
        self.assertEqual(
            [c.args for c in ctl.call_args_list].count(
                ("restart", spare_quota.SERVICE)
            ),
            2,
        )

    def test_conflict_with_uncommitted_work_blocks_without_restart(self):
        (self.live / "a.py").write_text("a = 9  # mine\n")
        self.run_commit()
        before = git(self.live, "rev-parse", "HEAD")
        with patch.object(spare_quota, "_systemctl", return_value="") as ctl:
            out = spare_quota.deploy("r", self.live)
        self.assertEqual(out["status"], "blocked")
        self.assertEqual(git(self.live, "rev-parse", "HEAD"), before)
        self.assertEqual((self.live / "a.py").read_text(), "a = 9  # mine\n")
        ctl.assert_not_called()

    def test_push_to_main_after_gates_and_refused_when_main_moved(self):
        tree = self.dir / "tree"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(tree)], check=True)
        (tree / "a.py").write_text("a = 3\n")
        git(tree, "commit", "-q", "-am", "fix")
        with patch.object(
            spare_quota, "_gates", return_value=(False, "pytest failed: 1 failed")
        ):
            self.assertEqual(
                spare_quota._push_to_main(tree, self.base, {}, 60),
                "pytest failed: 1 failed",
            )
        with patch.object(spare_quota, "_gates", return_value=(True, "")):
            self.assertIsNone(spare_quota._push_to_main(tree, self.base, {}, 60))
        self.assertEqual(
            git(self.origin, "rev-parse", "main"), git(tree, "rev-parse", "HEAD")
        )
        with patch.object(
            spare_quota, "_gates", return_value=(True, "")
        ):  # main has moved past base now
            self.assertEqual(
                spare_quota._push_to_main(tree, self.base, {}, 60),
                "main moved during the run",
            )


if __name__ == "__main__":
    unittest.main()
