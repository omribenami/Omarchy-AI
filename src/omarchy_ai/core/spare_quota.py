"""Schedule spare weekly quota daily and spend it just before each agent resets.

Claude Code and Codex subscriptions come with a weekly usage limit; whatever
is unused when the week resets is lost. A few hours before each reset (the
lead, `spare_quota_lead_hours`, 5 by default: one five-hour session window,
the most a single run can spend anyway), the daemon starts one unattended
maintenance run of that agent on this repository:

    claude -p --dangerously-skip-permissions      codex exec --yolo

in a fresh git worktree off origin/main, on its own branch. The agent fixes
bugs and improves existing features and performance, runs the CI gates,
commits. The run is killed at the reset (`RuntimeMaxSec`), so it never eats
into the next week.

What happens to the commits: by default the branch is pushed and a pull
request opened (never merged). With `spare_quota_push_to_main`, the runner
re-runs the CI gates and, when they pass and main has not moved, pushes the
commits to main itself (otherwise it falls back to the pull request). The
daemon then waits until no conversation is open and starts a deploy unit
(`omarchy-ai-spare-deploy`) that applies the commits to the live checkout
(fast-forward on main, else cherry-picked onto its branch; uncommitted work
is never touched, and a conflict leaves everything as it was), restarts the
service, and resets the commits away and restarts again if the service does
not come back healthy. Either way the user gets a message (Flux push and the
desktop) with the agent's summary and the outcome.

Reset times come from the same endpoints the CLIs use for their own usage
screens, with the CLIs' own stored logins (read at call time, sent only to
that provider, never logged):
- Claude: GET api.anthropic.com/api/oauth/usage -> seven_day.resets_at
- Codex:  GET chatgpt.com/backend-api/wham/usage -> rate_limit.secondary_window
A daily check (persisted in the state file) stores each agent's reset and
schedules its run `lead` hours before it; a changed reset reschedules it. An
unavailable reset is never guessed: a still-future schedule is kept and the
next daily check tries again. At the scheduled start, usage is read once more
(15-minute retries while unavailable) and the run starts only with at least
`spare_quota_min_left_percent` left. Deadlines are wall-clock times, so they
hold across restarts and suspend. A Codex week that has not started (nothing
used) has nothing to lose, so it gets no run.

Each run is a transient systemd unit (`omarchy-ai-spare-<agent>`), so a
service restart does not kill it; the unit name doubles as the lock. The
runner leaves a result file; the daemon announces it to the user.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ..config import CACHE_DIR, STATE_DIR
from . import statefile

log = logging.getLogger("omarchy_ai.core.spare_quota")

WEEK = 7 * 86400
AGENTS = ("claude", "codex")
DAY = 24 * 3600
RETRY_SECONDS = 15 * 60
MAX_SLEEP = 10 * 60
STOP_BEFORE_RESET = 10 * 60  # never start a run with less time than this left
GATES_SECONDS = 25 * 60  # the runner's own CI gate run before pushing to main
HEALTH_SECONDS = 90  # a restarted service must stay up this long
WAIT_NOTICE_SECONDS = 2 * 3600  # a deploy held back by a conversation this long: say so
SERVICE = "omarchy-ai.service"
STATE_PATH = STATE_DIR / "spare_quota.json"
RUNS_DIR = CACHE_DIR / "spare-quota"
REPO_ROOT = Path(__file__).resolve().parents[3]
CLAUDE_CREDENTIALS = Path("~/.claude/.credentials.json").expanduser()
CODEX_AUTH = Path("~/.codex/auth.json").expanduser()
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
# Keys that would bill an API account instead of the subscription.
_API_KEYS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
)


@dataclass
class Window:
    agent: str
    reset_at: float  # epoch seconds
    used: float | None  # percent of the week used; None: unknown
    live: bool = True  # False: from the cache


# ------------------------------------------------------------------ usage


def _get_json(url: str, headers: dict[str, str]) -> Any:
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310 (fixed https URLs)
        return json.loads(response.read().decode())


Fetch = Callable[[str, dict[str, str]], Any]


def claude_window(fetch: Fetch = _get_json, now: float | None = None) -> Window | None:
    now = time.time() if now is None else now
    try:
        auth = json.loads(CLAUDE_CREDENTIALS.read_text())["claudeAiOauth"]
        token = auth["accessToken"]
        if float(auth.get("expiresAt") or 0) / 1000 < now:
            # Only Claude Code renews its login (about 8 h long), on its next
            # use: without one in the last hours, every check would fail.
            auth = _renew_claude_login(now) or {}
            token = auth.get("accessToken") or ""
            if not token:
                return None
        data = fetch(
            CLAUDE_USAGE_URL,
            {
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": "omarchy-ai",
            },
        )
        week = data.get("seven_day") or {}
        reset = datetime.fromisoformat(str(week["resets_at"])).timestamp()
        used = week.get("utilization")
        return Window("claude", reset, None if used is None else float(used))
    except (OSError, KeyError, TypeError, ValueError, urllib.error.URLError) as exc:
        log.info("spare quota: Claude usage unavailable (%s)", type(exc).__name__)
        return None


def _renew_claude_login(now: float) -> dict | None:
    """Have Claude Code renew its expired login; the renewed login, or None."""
    from ..runtime.executors.coding_agents import real_binary

    binary = real_binary("claude") or "claude"
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _API_KEYS and not k.startswith("CLAUDECODE")
    }
    for argv in (
        [binary, "auth", "status"],
        [
            binary,
            "-p",
            "--model",
            "haiku",
            "--max-turns",
            "1",
            "Reply with OK.",
        ],  # a few tokens
    ):
        try:
            subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=90,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            auth = json.loads(CLAUDE_CREDENTIALS.read_text())["claudeAiOauth"]
        except (OSError, KeyError, ValueError, subprocess.SubprocessError):
            continue
        if float(auth.get("expiresAt") or 0) / 1000 > now:
            log.info("spare quota: Claude login renewed (%s)", argv[1])
            return auth
    return None


def codex_window(fetch: Fetch = _get_json, now: float | None = None) -> Window | None:
    now = time.time() if now is None else now
    try:
        tokens = json.loads(CODEX_AUTH.read_text())["tokens"]
        headers = {
            "Authorization": f"Bearer {tokens['access_token']}",
            "User-Agent": "omarchy-ai",
        }
        if tokens.get("account_id"):
            headers["ChatGPT-Account-Id"] = tokens["account_id"]
        week = fetch(CODEX_USAGE_URL, headers)["rate_limit"]["secondary_window"]
        if not week:
            return None
        used = float(week.get("used_percent") or 0)
        length = float(week.get("limit_window_seconds") or WEEK)
        after = float(week.get("reset_after_seconds") or 0)
        if used == 0 and after >= length - 60:
            return None  # the week starts at first use: nothing to lose yet
        reset = float(week.get("reset_at") or now + after)
        return Window("codex", reset, used)
    except (OSError, KeyError, TypeError, ValueError, urllib.error.URLError) as exc:
        log.info("spare quota: Codex usage unavailable (%s)", type(exc).__name__)
        return None


READERS: dict[str, Callable[[], Window | None]] = {
    "claude": claude_window,
    "codex": codex_window,
}


# ------------------------------------------------------------------ state


def load_state() -> dict:
    try:
        data = json.loads(STATE_PATH.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    statefile.atomic_write_text(STATE_PATH, json.dumps(state, indent=1, sort_keys=True))


def repo_root(config) -> Path:
    return Path(getattr(config, "spare_quota_repo", None) or REPO_ROOT).expanduser()


def unit_name(agent: str) -> str:
    return f"omarchy-ai-spare-{agent}"


def _unit_active(agent: str) -> bool:
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", unit_name(agent)],
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


# ------------------------------------------------------------------ launch (daemon side)


def launch(config, win: Window, now: float) -> dict | None:
    """Start the run as a transient user unit that stops itself at the reset."""
    if _unit_active(win.agent):
        return None
    stamp = datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M")
    name = f"{win.agent}-{stamp}"
    seconds = int(win.reset_at - now)
    env = [
        f"--setenv={k}={os.environ[k]}"
        for k in ("PATH", "HOME", "LANG")
        if os.environ.get(k)
    ]
    argv = [
        "systemd-run", "--user", "--collect", "--quiet",
        f"--unit={unit_name(win.agent)}",
        f"--property=RuntimeMaxSec={seconds}",
        "--property=Nice=10",
        f"--working-directory={repo_root(config)}",
        *env,
        sys.executable, "-m", "omarchy_ai.core.spare_quota", "run",
        win.agent, str(int(win.reset_at)), name, str(repo_root(config)),
        "main" if getattr(config, "spare_quota_push_to_main", False) else "pr",
    ]  # fmt: skip
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("spare quota: could not start the %s run: %s", win.agent, exc)
        return None
    if proc.returncode != 0:
        log.warning(
            "spare quota: systemd-run for %s failed: %s",
            win.agent,
            proc.stderr.strip()[-300:],
        )
        return None
    log.info(
        "spare quota: started %s (%.0f%% of the week used, resets %s)",
        name, win.used if win.used is not None else -1, datetime.fromtimestamp(win.reset_at),
    )  # fmt: skip
    return {"reset_at": win.reset_at, "started": now, "name": name, "used": win.used}


def launch_deploy(config, name: str) -> bool:
    """The deploy runs outside the service, which it restarts."""
    env = [
        f"--setenv={k}={os.environ[k]}"
        for k in ("PATH", "HOME", "LANG")
        if os.environ.get(k)
    ]
    argv = [
        "systemd-run", "--user", "--collect", "--quiet", "--unit=omarchy-ai-spare-deploy",
        f"--working-directory={repo_root(config)}", *env,
        sys.executable, "-m", "omarchy_ai.core.spare_quota", "deploy", name, str(repo_root(config)),
    ]  # fmt: skip
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("spare quota: could not start the deploy of %s: %s", name, exc)
        return False
    if proc.returncode != 0:
        log.warning(
            "spare quota: deploy of %s failed to start: %s",
            name,
            proc.stderr.strip()[-300:],
        )
        return False
    log.info("spare quota: deploying %s", name)
    return True


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _conversation_open() -> bool:
    from . import outbox

    return outbox.voice_open()


def _send(name: str, body: str, part: str = "result") -> None:
    try:
        from . import outbox

        outbox.send(
            outbox.Message(
                kind=outbox.RESULT, title="Spare quota run", body=body[:1500],
                dedupe_key=f"spare-quota:{name}:{part}",
            )
        )  # fmt: skip
    except Exception:
        log.warning("spare quota: announcement failed", exc_info=True)


def _message(agent: str, result: dict, deploy: dict | None) -> str:
    label = "Claude Code" if agent == "claude" else "Codex"
    subjects = result.get("subjects") or []
    summary = str(result.get("summary") or "").strip()
    if result.get("pushed_to_main"):
        outcome = {
            "live": "pushed to main and live now (service restarted)",
            "blocked": "pushed to main, but not applied here: "
            + str((deploy or {}).get("detail") or "the live checkout refused it"),
            "rolled_back": "pushed to main, but the service did not come back healthy, so "
            "they were taken out of the live checkout again and the old version restarted; they are "
            "still on main",
        }.get(str((deploy or {}).get("status")), "pushed to main")
        head = f"{label} used the rest of this week's limit: {len(subjects)} changes {outcome}."
    elif result.get("pr"):
        why = f" ({result['not_pushed']})" if result.get("not_pushed") else ""
        head = f"{label} used the rest of this week's limit: pull request {result['pr']}{why}."
    elif result.get("commits"):
        head = f"{label} made {result['commits']} commits on {result.get('branch')}, but no pull request opened."
    else:
        return f"{label} spent the rest of this week's limit but changed nothing ({result.get('status')})."
    parts = [head]
    if summary:
        parts.append(summary)
    if subjects:
        parts.append("Commits: " + "; ".join(subjects))
    return "\n\n".join(parts)


def _follow_up(config, state: dict, now: float) -> None:
    """Finished runs: deploy what reached main (once no conversation is open),
    then tell the user."""
    for agent, run in (state.get("runs") or {}).items():
        if run.get("announced") or not run.get("name"):
            continue
        name = run["name"]
        result = _read_json(RUNS_DIR / f"{name}.result.json")
        if result is None:
            if now >= float(run.get("reset_at") or 0) + 3600:
                run["announced"] = (
                    True  # it never finished (killed at the reset): give up
                )
            continue
        deploy = None
        if result.get("pushed_to_main"):
            if not run.get("deploy_started"):
                if _conversation_open():
                    run.setdefault("deploy_waiting", now)
                    if now - run[
                        "deploy_waiting"
                    ] >= WAIT_NOTICE_SECONDS and not run.get("wait_told"):
                        run["wait_told"] = True
                        _send(name, _message(agent, result, None)
                              + "\n\nThey take effect once no conversation is open.", "waiting")  # fmt: skip
                    continue
                run["deploy_started"] = now
                save_state(state)  # the deploy restarts this daemon
                if not launch_deploy(config, name):
                    run.pop("deploy_started", None)
                continue
            deploy = _read_json(RUNS_DIR / f"{name}.deploy.json")
            if deploy is None and now - run["deploy_started"] < 1800:
                continue
        run["announced"] = True
        _send(name, _message(agent, result, deploy))


def _agents(config) -> list[str]:
    return [
        agent
        for agent in getattr(config, "spare_quota_agents", AGENTS) or ()
        if agent in READERS
    ]


def _schedule(config, state: dict, agent: str, win: Window, now: float) -> dict:
    schedules = state.setdefault("schedule", {})
    old = schedules.get(agent)
    if old is None or abs(old["reset_at"] - win.reset_at) > 3600:
        if old is not None:
            log.info("spare quota: %s rescheduled to reset %s", agent, win.reset_at)
        schedules[agent] = {
            "reset_at": win.reset_at,
            "start_at": win.reset_at
            - float(getattr(config, "spare_quota_lead_hours", 5.0)) * 3600,
            "used": win.used,
            "checked": now,
        }
    else:
        old.update(used=win.used, checked=now)
    return schedules[agent]


def _daily(config, state: dict, now: float) -> None:
    schedules = state.setdefault("schedule", {})
    for agent in _agents(config):
        win = READERS[agent]()
        if win is not None and win.reset_at > now:
            _schedule(config, state, agent, win, now)
        else:
            old = schedules.get(agent)
            keep = old is not None and old["reset_at"] > now
            if not keep:
                schedules.pop(agent, None)
            log.info(
                "spare quota: %s reset unavailable; %s; retry next daily check",
                agent,
                "keeping future schedule" if keep else "no schedule",
            )
    state["checked_at"] = now
    save_state(state)


def _handled(state: dict, agent: str, reset: float) -> bool:
    last = state.get("runs", {}).get(agent)
    return last is not None and abs(last["reset_at"] - reset) <= 3600


def _pending(state: dict, agent: str, schedule: dict, now: float) -> bool:
    return now < schedule["reset_at"] - STOP_BEFORE_RESET and not _handled(
        state, agent, schedule["reset_at"]
    )


def _wait(config, state: dict, now: float) -> float:
    events = [state["checked_at"] + DAY]
    for agent in _agents(config):
        schedule = state.get("schedule", {}).get(agent)
        if schedule and _pending(state, agent, schedule, now):
            event = max(schedule["start_at"], schedule.get("retry_at", 0))
            if event < schedule["reset_at"] - STOP_BEFORE_RESET:
                events.append(event)
    for run in state.get("runs", {}).values():
        if run.get("name") and not run.get("announced"):
            reset = run["reset_at"]
            # After reset, inspect for a late result at the capped wakeups.
            events.append(reset if reset > now else min(now + MAX_SLEEP, reset + 3600))
    return max(0.0, min(MAX_SLEEP, min(events) - now))


def tick(config, now: float) -> float:
    """Process due wall-clock events and return seconds until the next wakeup."""
    with statefile.locked(STATE_PATH):
        state = load_state()
        _follow_up(config, state, now)
        if "checked_at" not in state or now >= state["checked_at"] + DAY:
            _daily(config, state, now)
        for agent in _agents(config):
            schedule = state.get("schedule", {}).get(agent)
            if not schedule or not _pending(state, agent, schedule, now):
                continue
            if now < max(schedule["start_at"], schedule.get("retry_at", 0)):
                continue
            win = READERS[agent]()
            if win is None:
                schedule["retry_at"] = now + RETRY_SECONDS
                log.info(
                    "spare quota: %s pre-start usage unavailable; retry in 15 min",
                    agent,
                )
                save_state(state)
                continue
            schedule = _schedule(config, state, agent, win, now)
            if now < schedule["start_at"] or not _pending(state, agent, schedule, now):
                save_state(state)
                continue
            # The live reset is also the hard budget, even for small clock drift.
            if win.reset_at - now <= STOP_BEFORE_RESET:
                schedule["retry_at"] = now + RETRY_SECONDS
                save_state(state)
                continue
            if win.used is None:
                schedule["retry_at"] = now + RETRY_SECONDS
                log.info(
                    "spare quota: %s pre-start usage unavailable; retry in 15 min",
                    agent,
                )
                save_state(state)
                continue
            if _handled(state, agent, win.reset_at):
                continue
            if 100 - win.used < float(
                getattr(config, "spare_quota_min_left_percent", 5.0)
            ):
                state.setdefault("runs", {})[agent] = {
                    "reset_at": win.reset_at,
                    "skipped": "insufficient quota",
                    "checked": now,
                    "used": win.used,
                }
            else:
                run = launch(config, win, now)
                if run:
                    state.setdefault("runs", {})[agent] = run
                else:
                    schedule["retry_at"] = now + RETRY_SECONDS
            save_state(state)
        save_state(state)
        return _wait(config, state, now)


async def run(config) -> None:
    """Sleep to persisted daily checks, starts, retries, and completion deadlines."""
    log.info("spare quota: watching %s", ", ".join(_agents(config)))
    while True:
        try:
            now = time.time()
            wait = await asyncio.to_thread(tick, config, now)
            wait = max(0.0, min(MAX_SLEEP, now + wait - time.time()))
        except Exception:
            log.warning("spare quota check failed", exc_info=True)
            wait = float(MAX_SLEEP)
        await asyncio.sleep(wait)


# ------------------------------------------------------------------ the run itself (transient unit)


PROMPT = """\
You are working unattended on the Omarchy AI repository, in a git worktree on branch `{branch}`
(based on origin/main). This is a scheduled maintenance run that spends the {label} weekly usage left
before it resets at {reset}. The run is stopped before then, so have every change committed by
{deadline}.

Goal: find and fix real bugs, then improve existing features and their performance. In order:
1. Errors and warnings the running assistant logged recently (read only):
   `journalctl --user -u omarchy-ai.service --since "-7 days" -p warning --no-pager | tail -400`.
2. Failing or flaky tests and CI gates (AGENTS.md lists them).
3. Slow paths (startup, response latency, busy polling, needless work per turn) and rough edges in
   existing features.
No new features nobody asked for, no sweeping refactors; every change needs a reason you can state.

Rules:
- Work only inside this worktree. The live checkout at {repo}, ~/.config/omarchy-ai and
  ~/.local/state/omarchy-ai belong to the running assistant: read them if useful, never change them.
- Never start, stop or restart omarchy-ai.service; never run smart-home, device, phone or messaging
  commands; never send email or messages.
- Set up with `uv sync --frozen --group dev`; before each commit run the gates from AGENTS.md
  (`uv run --frozen ruff check`, `uv run --frozen ruff format --check`, `uv run --frozen mypy`,
  `CI=1 uv run --frozen pytest -q`). Add a regression test for each fix.
- No personal details (names, e-mail addresses, hosts, IPs, device or token names) in code, tests,
  docs or commit messages. Generate test secrets at run time; never commit a secret-looking literal.
- Small, focused commits with clear messages. Do not push, open pull requests or restart anything
  yourself: {publish}
  Never create tags or releases.
- When you are done, write a short plain-text summary for the owner's phone (what you changed and why,
  a few lines, no markdown) to {summary}.
"""

PUBLISH = {
    "main": "after you stop, the run re-runs the gates, pushes your commits to main and restarts the "
    "assistant so they take effect, so every commit must be safe to go live on its own.",
    "pr": "after you stop, the run pushes your branch and opens a pull request for review.",
}


def _command(agent: str) -> list[str]:
    from ..runtime.executors.coding_agents import real_binary

    binary = real_binary(agent) or agent
    if agent == "claude":
        return [
            binary,
            "-p",
            "--dangerously-skip-permissions",
            "--output-format",
            "text",
        ]
    return [binary, "exec", "--yolo", "--skip-git-repo-check", "--color", "never", "-"]


def _git(repo: Path, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _gates(tree: Path, env: dict, budget: float) -> tuple[bool, str]:
    """The CI gates from AGENTS.md, in the run's worktree."""
    uv = shutil.which("uv") or "uv"
    steps = [
        [uv, "sync", "--frozen", "--group", "dev"],
        [uv, "run", "--frozen", "ruff", "check"],
        [uv, "run", "--frozen", "ruff", "format", "--check"],
        [uv, "run", "--frozen", "mypy"],
        [uv, "run", "--frozen", "pytest", "-q", "-p", "no:cacheprovider"],
    ]
    deadline = time.time() + budget
    for argv in steps:
        left = deadline - time.time()
        if left <= 0:
            return False, "the checks ran out of time"
        try:
            proc = subprocess.run(argv, cwd=tree, env={**env, "CI": "1"}, capture_output=True,
                                  text=True, timeout=left, check=False)  # fmt: skip
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{' '.join(argv[1:4])}: {exc}"
        if proc.returncode != 0:
            tail = (proc.stdout + proc.stderr).strip().splitlines()[-1:] or [""]
            return False, f"{' '.join(argv[1:4])} failed: {tail[0][:200]}"
    return True, ""


def run_agent(
    agent: str, reset_at: float, name: str, repo: Path, mode: str = "pr"
) -> dict:
    """Worktree, agent, then the commits reach main (mode "main", after the
    gates) or a pull request."""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    branch = f"spare-quota/{name}"
    tree = RUNS_DIR / name
    summary_path = RUNS_DIR / f"{name}.summary.txt"
    result: dict[str, Any] = {
        "agent": agent,
        "branch": branch,
        "status": "started",
        "commits": 0,
        "pr": None,
        "pushed_to_main": False,
    }
    _git(repo, "fetch", "--quiet", "origin", "main")
    made = _git(repo, "worktree", "add", "-b", branch, str(tree), "origin/main")
    if made.returncode != 0:
        result["status"] = f"worktree failed: {made.stderr.strip()[-200:]}"
        return result
    base = _git(tree, "rev-parse", "HEAD").stdout.strip()
    label = "Claude Code" if agent == "claude" else "Codex"
    reserve = 300 + (
        GATES_SECONDS if mode == "main" else 0
    )  # gates and push before the unit stops
    prompt = PROMPT.format(
        branch=branch, label=label, repo=repo, summary=summary_path, publish=PUBLISH[mode],
        reset=datetime.fromtimestamp(reset_at).strftime("%a %H:%M"),
        deadline=datetime.fromtimestamp(reset_at - reserve - 600).strftime("%a %H:%M"),
    )  # fmt: skip
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _API_KEYS and not k.startswith("CLAUDECODE")
    }
    budget = max(60.0, reset_at - time.time() - reserve)
    with open(RUNS_DIR / f"{name}.log", "w") as out:
        try:
            proc = subprocess.run(
                _command(agent), input=prompt, cwd=tree, env=env, text=True,
                stdout=out, stderr=subprocess.STDOUT, timeout=budget, check=False,
            )  # fmt: skip
            result["status"] = f"exit {proc.returncode}"
        except subprocess.TimeoutExpired:
            result["status"] = "stopped at the reset"
        except OSError as exc:
            result["status"] = f"could not start: {exc}"
    try:
        result["summary"] = summary_path.read_text()[:1200]
    except OSError:
        pass
    shas = (
        _git(tree, "rev-list", "--reverse", f"{base}..HEAD").stdout.split()
        if base
        else []
    )
    result["commits"] = len(shas)
    if not shas:
        _git(repo, "worktree", "remove", "--force", str(tree))
        _git(repo, "branch", "-D", branch)
        return result
    result["shas"] = shas
    result["subjects"] = _git(
        tree, "log", "--reverse", "--format=%s", f"{base}..HEAD"
    ).stdout.splitlines()[:20]
    if mode == "main":
        why = _push_to_main(
            tree, base, env, max(60.0, min(GATES_SECONDS, reset_at - time.time() - 240))
        )
        if why is None:
            result["pushed_to_main"] = True
            _git(repo, "worktree", "remove", "--force", str(tree))
            _git(repo, "branch", "-D", branch)
            return result
        result["not_pushed"] = why
    _git(tree, "push", "--quiet", "-u", "origin", branch, timeout=300)
    result["pr"] = _pull_request(tree, branch, label)
    return result


def _push_to_main(tree: Path, base: str, env: dict, budget: float) -> str | None:
    """None when the commits reached main; else why not (then a pull request)."""
    if _git(tree, "status", "--porcelain").stdout.strip():
        _git(
            tree, "stash", "--include-untracked"
        )  # uncommitted leftovers stay out of the gates
    ok, why = _gates(tree, env, budget)
    if not ok:
        return why
    _git(tree, "fetch", "--quiet", "origin", "main")
    if _git(tree, "rev-parse", "origin/main").stdout.strip() != base:
        return "main moved during the run"
    pushed = _git(tree, "push", "--quiet", "origin", "HEAD:main", timeout=300)
    if pushed.returncode != 0:
        return f"push to main refused: {pushed.stderr.strip()[-200:]}"
    return None


# ------------------------------------------------------------------ the deploy (transient unit)


def _systemctl(*args: str) -> str:
    try:
        proc = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True,
                              timeout=120, check=False)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return ""
    return proc.stdout.strip()


def _healthy() -> bool:
    """Up, and the same process after HEALTH_SECONDS (no crash and restart)."""
    time.sleep(20)
    pid = _systemctl("show", SERVICE, "-p", "MainPID", "--value")
    if _systemctl("is-active", SERVICE) != "active" or pid in ("", "0"):
        return False
    time.sleep(HEALTH_SECONDS)
    return (
        _systemctl("is-active", SERVICE) == "active"
        and _systemctl("show", SERVICE, "-p", "MainPID", "--value") == pid
    )


def deploy(name: str, repo: Path) -> dict:
    """Apply a run's commits to the live checkout, restart, check, roll back."""
    result = _read_json(RUNS_DIR / f"{name}.result.json") or {}
    shas = [str(s) for s in result.get("shas") or []]
    if not shas:
        return {"status": "blocked", "detail": "no commits recorded"}
    previous = _git(repo, "rev-parse", "HEAD").stdout.strip()
    branch = _git(repo, "branch", "--show-current").stdout.strip()
    _git(repo, "fetch", "--quiet", "origin", "main")
    if branch == "main":
        applied = _git(repo, "merge", "--ff-only", "origin/main")
    else:
        applied = _git(repo, "cherry-pick", *shas)
        if applied.returncode != 0:
            _git(repo, "cherry-pick", "--abort")
    if applied.returncode != 0:
        _git(repo, "reset", "--keep", previous)
        detail = (applied.stderr or applied.stdout).strip().splitlines()[:1] or [
            "git refused"
        ]
        return {
            "status": "blocked",
            "detail": f"the live checkout ({branch or 'detached'}) refused it: {detail[0][:200]}",
        }
    log.info("spare quota: applied %s to %s; restarting", name, branch)
    _systemctl("restart", SERVICE)
    if _healthy():
        return {"status": "live", "branch": branch}
    log.warning(
        "spare quota: %s unhealthy after %s; rolling back to %s",
        SERVICE,
        name,
        previous,
    )
    _git(repo, "reset", "--keep", previous)
    _systemctl("restart", SERVICE)
    return {"status": "rolled_back", "branch": branch}


def _pull_request(tree: Path, branch: str, label: str) -> str | None:
    gh = shutil.which("gh") or "gh"

    def gh_run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [gh, *args],
            cwd=tree,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    found = gh_run(
        "pr",
        "list",
        "--head",
        branch,
        "--state",
        "all",
        "--json",
        "url",
        "--jq",
        ".[0].url",
    )
    if found.returncode == 0 and found.stdout.strip():
        return found.stdout.strip()
    made = gh_run(
        "pr", "create", "--base", "main", "--head", branch,
        "--title", f"Spare-quota maintenance ({label}, {branch.rsplit('/', 1)[-1]})",
        "--body", f"Unattended {label} run that spent the weekly limit left before its reset. "
        "Commits on this branch fix bugs and improve existing features; review each before merging.",
    )  # fmt: skip
    return (
        made.stdout.strip().splitlines()[-1]
        if made.returncode == 0 and made.stdout.strip()
        else None
    )


def status(config, now: float | None = None) -> str:
    now = time.time() if now is None else now
    with statefile.locked(STATE_PATH):
        state = load_state()
        if "checked_at" not in state:
            _daily(config, state, now)
    lead = float(getattr(config, "spare_quota_lead_hours", 5.0))
    lines = [
        f"enabled: {bool(getattr(config, 'spare_quota_enabled', False))}, lead {lead:g} h",
        f"last daily check: {datetime.fromtimestamp(state['checked_at']):%a %d %b %H:%M}",
    ]
    for agent in _agents(config):
        schedule = state.get("schedule", {}).get(agent)
        if schedule is None:
            lines.append(f"{agent}: no week in progress (or usage unavailable)")
        else:
            used = "?" if schedule["used"] is None else f"{schedule['used']:.0f}%"
            lines.append(
                f"{agent}: {used} used, resets {datetime.fromtimestamp(schedule['reset_at']):%a %d %b %H:%M}, "
                f"run starts {datetime.fromtimestamp(schedule['start_at']):%a %d %b %H:%M}"
            )
        last = state.get("runs", {}).get(agent)
        if last:
            outcome = (
                f"skipped: {last['skipped']}"
                if last.get("skipped")
                else last.get("name")
            )
            lines.append(
                f"  last run: {outcome}, reset {datetime.fromtimestamp(last['reset_at']):%a %d %b %H:%M}"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO)
    if args[:1] == ["deploy"] and len(args) == 3:
        outcome = deploy(args[1], Path(args[2]))
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        statefile.atomic_write_text(
            RUNS_DIR / f"{args[1]}.deploy.json", json.dumps(outcome)
        )
        print(json.dumps(outcome))
        return 0
    if args[:1] == ["run"] and len(args) in (5, 6):
        agent, reset_at, name, repo = args[1], float(args[2]), args[3], Path(args[4])
        mode = args[5] if len(args) == 6 and args[5] in PUBLISH else "pr"
        result = run_agent(agent, reset_at, name, repo, mode)
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        statefile.atomic_write_text(
            RUNS_DIR / f"{name}.result.json", json.dumps(result)
        )
        print(json.dumps(result))
        return 0
    from ..config import load_config

    print(status(load_config()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
