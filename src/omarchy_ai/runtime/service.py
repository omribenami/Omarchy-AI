"""The daemon's single TaskRuntime and the voice-facing tool handlers.

The live voice model starts, checks and answers tasks through three small
tools (start_task, task_status, task_respond); the work itself happens in
runtime threads, so the conversation is never blocked. delegate starts the
lighter background worker (runtime/workers.py); the same task_status and
task_respond list, cancel and redirect it. Results reach an
open conversation through the daemon's announce hook; otherwise they are
shown where the user is (core/outbox.py), once.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
import subprocess
import threading
import time

from ..execution.actions import ActionResult

log = logging.getLogger(__name__)

_LINK_TURNS = 6  # the user's latest turns searched for links the goal lost
_LINK_WINDOW = 30 * 60  # ... and how old one may be, in seconds

_runtime = None
_lock = threading.Lock()


_workers = None


def get_workers():
    """The daemon's background workers (runtime/workers.py)."""
    global _workers
    with _lock:
        if _workers is None:
            from .workers import Workers

            _workers = Workers()
        return _workers


def delegate(args: dict) -> ActionResult:
    """A bounded background worker for a research or browser job; a files
    job goes to the Task Runtime, which already does file work."""
    from . import workers

    kind = str(args.get("kind") or "").strip().lower()
    text = str(args.get("brief") or "").strip()
    if kind not in workers.KINDS:
        return ActionResult(
            False, f"delegate kind must be one of: {', '.join(workers.KINDS)}"
        )
    if not text or len(text) > 4000:
        return ActionResult(
            False, "delegate needs the job's complete brief (1-4000 characters)."
        )
    if kind in workers.TASK_KINDS:
        log.info("delegate(%s) routed to start_task", kind)
        return start_task({"goal": text})
    from ..core import conversations
    from ..execution import provenance

    try:
        worker = get_workers().start(
            kind,
            text,
            url=str(args.get("url") or "").strip(),
            conversation=conversations.CURRENT.get(),
            turn=provenance.current_turn(),
        )
    except workers.Busy as exc:
        return ActionResult(False, str(exc))
    return ActionResult(
        True,
        json.dumps(
            {
                "task_id": worker.id,
                "kind": kind,
                "status": worker.status,
                "note": (
                    "Keep ownership of this request while the worker helps. Return its actual answer when its "
                    "result is announced; task_status with this task_id shows it, task_respond with cancel=true "
                    "stops it and with guidance=... redirects it."
                ),
            }
        ),
    )


def get_runtime():
    global _runtime
    with _lock:
        if _runtime is None:
            from ..core import conversations
            from .runtime import TaskRuntime

            _runtime = TaskRuntime()
            _runtime.listeners.append(
                conversations.task_event
            )  # its cards go back to the talk it came from
            # TaskRuntime marks work interrupted during construction, before a
            # conversation listener exists.  Replay that recovery state once
            # so a restart cannot leave the originating chat looking frozen.
            from .task import INTERRUPTED

            for task in _runtime.store.list(50):
                if task.status == INTERRUPTED and task.conversation:
                    conversations.task_event(task, "interrupted")
            # Also cover a task marked interrupted by the immediately prior
            # daemon instance before this recovery policy existed.  A recent
            # interruption is restart fallout, not a user cancellation.
            recent = [
                task.id
                for task in _runtime.store.list(50)
                if task.status == INTERRUPTED and time.time() - task.updated_at < 3600
            ]
            from ..core import health

            if (
                health.active
            ):  # crash-loop safe mode: a resumed task may be what crashed it
                log.warning(
                    "safe mode: not resuming interrupted tasks after the restart"
                )
                return _runtime
            recovered = _runtime.recover_after_restart(
                list(dict.fromkeys([*_runtime._restart_recoveries, *recent]))
            )
            if recovered:
                log.info(
                    "resumed %d task(s) after daemon restart: %s",
                    len(recovered),
                    ", ".join(recovered),
                )
        return _runtime


# A voice task this recent and still open may be the same job as a new
# request (real case 2026-09-27 10:40-10:49: four escalations of one README
# video job ran at once, plus a fifth waiting for approval).
SAME_JOB_HOURS = 6
SAME_JOB_P = 0.6
SAME_JOB_IDLE_MINUTES = (
    20  # a task neither this new nor working this recently is not joined
)


def _job_text(goal: str) -> str:
    """What the user wants, without an escalation brief's boilerplate."""
    if goal.startswith("Escalated from the voice assistant"):
        said = goal.split("What the user said", 1)[-1].split(
            "What the voice assistant tried", 1
        )[0]
        turns = [line[2:] for line in said.splitlines() if line.startswith("- ")]
        # The job is often the earliest of them ("open ChatGPT and talk to
        # it"), the latest only "logged in" (2026-10-19 21:21): keep the
        # latest whole and as much of the earlier ones as fits.
        text = " / ".join(turns[-5:])[-600:]
        # The words alone may not name the thing: 2026-11-24 16:43 "so lock
        # it" (the front door she had just mentioned) fitted a saved skill
        # that locks a family member's computer 0.78. The requests she sent
        # her tools carry what the words meant.
        tried = goal.split("What the voice assistant tried", 1)[-1].split("\n\n", 1)[0]
        meant = list(dict.fromkeys(re.findall(r'"request": "([^"]{1,200})"', tried)))[
            :3
        ]
        if text and meant:
            text += " (she took it as: " + "; ".join(meant) + ")"
        return text or goal[:400]
    from ..core import skills

    if name := skills.skill_of_goal(
        goal
    ):  # a skill being carried out: the request, not its steps
        return f"{skills.request_of_goal(goal) or 'run it'} (saved skill {name})"[:400]
    return goal[:400]


def _scheduled_jobs() -> list[dict]:
    """The active scheduled jobs set up in the last SAME_JOB_HOURS
    (core/agenda.py), as their summaries, newest last."""
    try:
        from ..core import agenda

        cutoff = time.time() - SAME_JOB_HOURS * 3600
        return [
            agenda.summary(j)
            for j in agenda._load()
            if j.get("status") == "active" and float(j.get("created_at") or 0) >= cutoff
        ][-10:]
    except Exception:  # noqa: BLE001 -- unsure: only the tasks are compared
        log.debug("scheduled jobs unavailable for the same-job check", exc_info=True)
        return []


def _job_summary(job: dict) -> str:
    what = f"{job.get('title', '')}"
    if job.get("condition"):
        what += f" -- watching for: {job['condition']}"
    return f"{what} (scheduled {job.get('kind')}, {job.get('schedule', '')})"[:400]


def _same_job(runtime, goal: str, jev=None, jobs=None):
    """The open voice task already doing this job (a Task), or the scheduled
    job already set up for it (its summary, a dict), if any (Jev decides).
    2026-11: a request already scheduled minutes before was started again as
    a task, because only tasks were compared."""
    from .task import ACTIVE, INTERRUPTED, WAITING_APPROVAL, WAITING_USER

    open_states = ACTIVE | {WAITING_APPROVAL, WAITING_USER, INTERRUPTED}
    cutoff = time.time() - SAME_JOB_HOURS * 3600
    from .task import AWAITING_CONFIRMATION

    # One that only waits to hear whether it worked has done its job: the
    # same request again is a new run, not a nudge to that one.
    # One that is not working right now joins a new request only while it is
    # fresh. 2026-11-05 23:37: "mirror the screen to the TV" was added to a
    # task from 22:27 that had sat an hour on an unanswered question; woken,
    # it went back to its own goal ("close all the windows", which the user
    # had taken back) and at 23:45 closed the Claude Code window the user had
    # just asked another task to watch.
    now = time.time()
    candidates = [
        t
        for t in runtime.store.list(20)
        if t.status in open_states
        and t.source == "voice"
        and t.updated_at >= cutoff
        and (
            t.status in ACTIVE
            and now - t.updated_at <= SAME_JOB_IDLE_MINUTES * 60
            or now - t.created_at <= SAME_JOB_IDLE_MINUTES * 60
        )
        and t.certification.get("status") != AWAITING_CONFIRMATION
    ]
    jobs = {
        f"job:{j['id']}": j
        for j in (_scheduled_jobs() if jobs is None else jobs)
        if j.get("id")
    }
    if not candidates and not jobs:
        return None
    from ..core.jev import Jev, JevError, choice

    criteria = {t.id: f"{_job_text(t.goal)} (status: {t.status})" for t in candidates}
    criteria.update({key: _job_summary(job) for key, job in jobs.items()})
    criteria["new"] = (
        "None of these: a different job, or one of these was already finished or given up"
    )
    try:
        answer = (jev or Jev()).ask(
            {"new_request": _job_text(goal)},
            {
                "job": choice(
                    "Is `new_request` the same job as one of these open tasks, i.e. does it want the same "
                    "end result (even if worded differently, a retry, a follow-up about its progress, or "
                    "with more detail)? Speech recognition may garble words.",
                    criteria,
                )
            },
            timeout=5,
            retries=1,
        )["job"]
    except (JevError, KeyError, ValueError, Exception) as exc:  # noqa: BLE001 -- unsure: start the task
        log.warning(
            "same-job check unavailable, starting a new task: %s", str(exc)[:160]
        )
        return None
    if answer["choice"] == "new" or answer["p"] < SAME_JOB_P:
        return None
    if answer["choice"] in jobs:
        return jobs[answer["choice"]]
    return next(t for t in candidates if t.id == answer["choice"])


STANDING_WATCH_P = 0.8


def _is_skill_goal(goal: str) -> bool:
    from ..core import skills

    try:
        return bool(skills.skill_of_goal(goal))
    except Exception:  # noqa: BLE001
        return False


def _standing_watch(goal: str) -> bool:
    """Whether the job is a standing watch: keep looking at something over
    time and react each time a condition happens (Jev judges the meaning).
    2026-11: "watch that terminal and approve whenever it asks" ran 23 minutes
    as a background task; schedule_task kind 'watch' is what keeps watching.
    False when Jev is unavailable: the task starts as asked."""
    try:
        from ..core.jev import Jev, boolean

        answer = Jev().ask(
            {
                "request": (
                    _job_text(goal) if goal.startswith("Escalated from") else goal
                )[-1500:]
            },
            {
                "q": boolean(
                    "Does `request` ask to keep watching or monitoring something over a period of time (a terminal "
                    "or window, a file, a command's output, a camera, the screen, a device) and to react each time, "
                    "or as soon as, a condition happens -- rather than to do a job once now? Judge the meaning, in "
                    "any language."
                )
            },
            timeout=4,
            retries=0,
            fail_fast=True,
        )
        return answer["q"]["p"] >= STANDING_WATCH_P
    except Exception:  # noqa: BLE001 -- without Jev the task runs as before
        return False


ANSWER_WINDOW = (
    30 * 60
)  # a question asked longer ago than this is not what the next words answer


def _question_here(runtime, cid: str):
    """(the task, when its question was put here) when a task of this
    conversation, or one whose question was said here (runtime/asking.py),
    waits on its question and the user has said at most one thing in this
    conversation since: those words are its answer. None when there is no
    such task, or several."""
    from . import asking
    from .task import WAITING_USER

    if not cid:
        return None
    now = time.time()
    found = []
    try:
        listed = runtime.store.list(30)
    except Exception:  # noqa: BLE001 -- no task store: nothing waits
        return None
    for t in listed:
        if t.status != WAITING_USER or t.source == "cli":
            continue
        put = asking.put_at(t.id, cid)
        if t.conversation != cid and put is None:
            continue
        asked = max(float(t.budget.get("question_asked") or 0), put or 0)
        if asked and now - asked <= ANSWER_WINDOW:
            found.append((t, asked))
    if len(found) != 1:
        return None
    task, asked = found[0]
    from ..core import conversations

    try:
        said = conversations.user_lines_before(
            cid, now + 1, limit=10, window=now + 1 - asked
        )
    except Exception:  # noqa: BLE001 -- unsure: not an answer
        return None
    if len(said) > 1:
        return None  # the user went on to other things: not the next turn
    return task, (said[-1] if said else "")


SKILL_FITS_P = 0.7
REFERENCE_CHARS = 900  # of a related skill's text shown to the worker as reference
_REFERENCE_MIN = 300  # less room than this in the goal: no reference


def _skill_for(goal: str, jev=None) -> str | None:
    """The goal rewritten to carry out the saved skill that does this job, if
    Jev finds one (core/skills.py suggest). 2026-10-12 22:15: a skill for
    exactly this job was saved, the live model sent the request straight
    here in its own words, and the task knew nothing of the skill's device
    or steps. The bar is higher than find_skill's: there the model reads the
    skill and may set it aside; here its steps go to a worker as the job.

    A skill that is related but not this job (a fit of at least
    skills.FITS_THRESHOLD) is added to the goal as reference only.
    2026-10-15 20:47: a request to lock one family member's computer fitted
    a saved countdown that ends by locking it 0.57 -- right not to run the
    countdown, but the worker never learned the command in it that locks
    that computer, and gave up not knowing which machine it was. None: the
    goal stays as it is."""
    from ..core import skills

    if skills.skill_of_goal(goal):
        return None  # run_skill already built it
    try:
        request = _job_text(goal)
        picked = skills.suggest(request, jev)
        name = picked.get("skill")
        fits = (picked.get("fits") or {}).get(name, 0)
        skill = skills.load(name) if name and fits >= skills.FITS_THRESHOLD else None
    except Exception as exc:  # noqa: BLE001 -- unsure: the task starts as it was asked
        log.warning(
            "skill check unavailable, starting the task as asked: %s", str(exc)[:160]
        )
        return None
    run = skill is not None and fits >= SKILL_FITS_P
    log.info(
        "start_task: skill for %r -> %s (fits=%s)",
        request[:120],
        (name if run else f"{name} as reference") if skill else None,
        picked.get("fits"),
    )
    if skill is None:
        return None
    return skills.run_goal(skill, request) if run else _with_reference(goal, skill)


def _with_reference(goal: str, skill: dict) -> str | None:
    """`goal` plus a related saved skill, marked as reference and not the job,
    within the goal's length limit (core/skills.py GOAL_CHARS)."""
    from ..core import skills

    head = (
        f"\n\nREFERENCE ONLY -- a related saved skill, '{skill['name']}'. It is NOT this job: do not carry "
        "it out. Facts in it (device and entity ids, machines, commands that worked) may be reused for this "
        f"job.\nDescription: {skill.get('description', '')}\nSaved text:\n"
    )
    room = min(REFERENCE_CHARS, skills.GOAL_CHARS - len(goal) - len(head))
    if room < _REFERENCE_MIN:
        return None  # the goal is long already: it goes as asked
    body = str(skill.get("body") or "")
    return goal + head + (body if len(body) <= room else body[: room - 1] + "…")


_AGENTS = {
    "codex": "CODEX",
    "claude_code": "CLAUDE_CODE",
    "claude": "CLAUDE_CODE",
    "claude code": "CLAUDE_CODE",
}
_NAMED = [
    (re.compile(r"(?i)(?<![\w-])codex(?![\w-])"), "codex"),
    (re.compile(r"(?i)(?<![\w-])claude(?:[ -]?code)?(?![\w-])"), "claude_code"),
]
_UNSANDBOXED = re.compile(
    r"(?i)--?yolo\b|\byolo\b|dangerously|skip[- ]permissions|without (?:the |its )?sandbox|full access"
)


def named_agent(text: str) -> tuple[str, bool]:
    """The coding agent the user asked for by name in `text` ("open codex
    --yolo and ask him ..."), and whether without its sandbox."""
    for pattern, agent in _NAMED:
        if pattern.search(text or ""):
            return agent, bool(_UNSANDBOXED.search(text))
    return "", False


_ESCALATED_SAID = re.compile(
    r"\AEscalated from the voice assistant.*?What the user said[^\n]*\n(.*?)\n\n", re.S
)


def _user_words(goal: str) -> str:
    """The part of `goal` the user said. An escalated goal's own text names
    Claude Code and Codex; 2026-11-02 that pinned an expense report (a
    browser job) to Codex as if the user had asked for it."""
    said = _ESCALATED_SAID.match(goal or "")
    return said[1] if said else goal


def start_task(args: dict) -> ActionResult:
    from ..config import load_config

    if not getattr(load_config(), "task_runtime_enabled", True):
        return ActionResult(
            False, "The task runtime is disabled in settings (task_runtime_enabled)."
        )
    goal = str(args.get("goal") or "").strip()
    if not goal or len(goal) > 4000:
        return ActionResult(
            False, "start_task needs the user's complete goal (1-4000 characters)."
        )
    # An automatic failure detector is not a request for a separate mission.
    # Return recovery to the live assistant before constructing any runtime.
    if goal.startswith("Escalated from the voice assistant"):
        from ..voice.request_policy import recovery_notice

        return ActionResult(False, recovery_notice(goal))
    runtime = get_runtime()
    from ..core import conversations

    cid = conversations.CURRENT.get()
    if (waiting := _question_here(runtime, cid)) is not None:
        # The user's next words after a task's question are its answer, not a
        # new job: 2026-11 a task asked "which screen?" four times, as each
        # answer started a new planning pass instead of reaching it.
        task, said = waiting
        answer = said or _job_text(goal)
        result = runtime.respond(task.id, answer=answer, channel="voice")
        if result.get("ok"):
            log.info(
                "start_task: answered task %s's question instead: %r",
                task.id,
                answer[:120],
            )
            return ActionResult(
                True,
                json.dumps(
                    {
                        "task_id": task.id,
                        "answered": True,
                        "note": (
                            f'NOT a new task: task {task.id} had asked the user "{str(task.question)[:200]}", and '
                            "their words were passed to it as the answer. Tell the user in one sentence that it "
                            "goes on with that."
                        ),
                    },
                    ensure_ascii=False,
                ),
            )
    named, named_unsandboxed = named_agent(_user_words(goal))
    if not named and _myapi_job(goal):
        from ..composio import status

        if status()["connected"]:
            from ..execution.composio_agent import run

            return run({"request": goal})
        return ActionResult(
            False,
            "Not started: this job is in the user's connected services, so it goes to the "
            "myapi tool (Jev runs it) -- call myapi with the request. Coding agents never do "
            "email, calendar or other MyApi work.",
        )
    # Not by a named agent's mention: "watch the Claude Code terminal" names
    # what to watch, not who should do it.
    if not args.get("agent") and not _is_skill_goal(goal) and _standing_watch(goal):
        return ActionResult(
            False,
            "NOT started: this is a standing watch, and a background task is the wrong tool for it. Call "
            "schedule_task with kind='watch', exactly one source (terminal, window, path, command, camera or "
            "screen), the condition to look for, and repeat=true to keep going after it fires (for_minutes for a "
            "camera or the screen). Each time it fires the user is told, and they approve or answer then.",
        )
    requested = str(args.get("agent") or "").strip().lower()
    unsandboxed = bool(args.get("unsandboxed"))
    # The assistant may select a specialist; the user's explicit choice wins.
    # Keep the legacy access metadata; mission CLI defaults live in coding_agents.
    if requested and requested not in _AGENTS:
        return ActionResult(False, "agent must be codex or claude_code.")
    agent = _AGENTS.get(named or requested, "")
    unsandboxed = (unsandboxed and bool(named)) or named_unsandboxed
    skill = _skill_for(goal)
    if skill:
        goal = skill
    existing = _same_job(runtime, goal)
    if isinstance(existing, dict):
        return ActionResult(
            True,
            json.dumps(
                {
                    "scheduled": existing,
                    "existing": True,
                    "note": (
                        f"NOT started: scheduled job {existing.get('id')} ({existing.get('title')}) already does "
                        "this. Tell the user it is already set up, and when it runs (`when`/`schedule`). To change "
                        "it, schedule_task with replace_id."
                    ),
                },
                ensure_ascii=False,
            ),
        )
    if existing is not None and named and agent and existing.agent != agent:
        # A user-selected replacement continues the same mission; never run
        # two agents against the same goal concurrently. An assistant's
        # suggested executor does not displace an already running worker.
        changed = runtime.reassign(existing.id, agent, unsandboxed=unsandboxed)
        if not changed.get("ok"):
            return ActionResult(
                False,
                str(changed.get("message") or "Could not change the mission's agent."),
            )
        existing = runtime.store.load(existing.id) or existing
    if existing is not None:
        runtime.steer(existing.id, _job_text(goal))
        summary = existing.summary()
        return ActionResult(
            True,
            json.dumps(
                {
                    "task_id": existing.id,
                    "status": existing.status,
                    "existing": True,
                    "last_step": summary.get("last_step"),
                    "pending_approval": summary.get("pending_approval"),
                    "question": summary.get("question"),
                    "note": (
                        "NOT started again: this task is already doing that job, and the new request was added to it. "
                        "Tell the user it is already on it and what it is doing now (status, last step). If it is "
                        "going the wrong way, correct it with task_respond(task_id, guidance=...), or cancel it and "
                        "start one with a better goal. If it waits for approval or an answer, say so."
                    ),
                },
                ensure_ascii=False,
            ),
        )
    workspace, elsewhere = _local_workspace(args.get("workspace"))
    try:
        # The daemon's own cwd is this project's checkout; a voice task must not
        # silently work (and checkpoint/roll back) inside it (code review 2026-09-23).
        task = runtime.start(
            _with_user_links(_with_origin(goal, cid), cid) + elsewhere,
            workspace,
            source="voice",
            agent=agent,
            unsandboxed=unsandboxed,
            conversation=cid,
        )
    except ValueError as exc:
        return _not_started(goal, str(exc), cid)
    return ActionResult(
        True,
        json.dumps(
            {
                "task_id": task.id,
                "status": "started",
                "workspace": task.workspace,
                "agent": task.agent or "chosen by Jev",
                **(
                    {
                        "workspace_note": "The folder you named is not on this computer; the worker was told to find it or "
                        "reach the machine it is on."
                    }
                    if elsewhere
                    else {}
                ),
                "note": (
                    "This mission is supervised: execution, recovery and verification remain tracked until it settles. "
                    "Tell the user who is helping once and that you are following the work. Stay responsible for "
                    "the answer; progress, questions and the final result return to this conversation. Use "
                    "task_status to inspect it and task_respond guidance to correct it. Report the actual answer "
                    "when it arrives, not just its task ID. Only certified means verified done."
                ),
            }
        ),
    )


def _with_origin(goal: str, cid: str) -> str:
    """The goal plus where the request came from and who asked
    (core/origin.py), when known. 2026-10-15: a task did not know whether
    "here" was a room with a speaker, the phone or this desk."""
    try:
        from ..core import origin

        said = origin.describe(origin.current(cid or ""))
    except Exception:  # noqa: BLE001 -- origin only informs the worker
        log.debug("request origin unavailable", exc_info=True)
        said = ""
    if not said:
        return goal
    extra = "\n\nWhere this request came from: " + said
    return goal[: max(0, 4000 - len(extra))] + extra


def _with_user_links(goal: str, cid: str) -> str:
    """The goal plus the links the user gave in this conversation that the
    live model left out of it. 2026-10-07: the user pasted the docs of the
    API to use; the goal the model wrote had no link, so no worker saw it."""
    from ..core import conversations
    from .runtime import links

    conv = conversations._load(cid) if cid else None
    said = [
        line for line in (conv or {}).get("lines", []) if line.get("role") == "user"
    ][-_LINK_TURNS:]
    recent = " ".join(
        str(line.get("text") or "")
        for line in said
        if time.time() - float(line.get("at") or 0) <= _LINK_WINDOW
    )
    missing = [link for link in links(recent) if link not in goal]
    if not missing:
        return goal
    extra = (
        "\n\nLinks the user gave in this conversation (use the ones this job needs): "
        + " ".join(missing)
    )
    return goal[: max(0, 4000 - len(extra))] + extra


def _local_workspace(named) -> tuple[str, str]:
    """(the folder the task runs in, what to add to its goal about the one named).

    2026-10-07 20:56: the user gave two jobs, one on this computer and one on
    a home server. The live model started both, but the second
    with the server's folder as workspace, four times; each start was refused
    as "not a directory" and only one job ever ran. A folder that is not here
    is information for the worker, not a reason to refuse the job."""
    home = str(Path.home())
    if not named:
        return home, ""
    path = Path(str(named)).expanduser()
    if path.is_dir():
        return str(path), ""
    if (found := _same_name_checkout(path)) is not None:
        return str(found), ""
    return home, (
        f"\n\nThe folder named for this job, {named}, does not exist on this computer. If the job is on "
        "another machine, work on that machine over ssh and treat this as the path there; if it is a local "
        "folder under another name, find it first."
    )


# Where the user's checkouts usually live: "~/omarchy-ai" means ~/Git/omarchy-ai.
_CODE_ROOTS = ("Git", "git", "src", "code", "projects", "dev", "repos")


def _same_name_checkout(path: Path) -> Path | None:
    """The one folder of that name directly under a code root in the home
    folder, for a named folder that is not there. 2026-10-29 21:36: "open
    Claude in the omarchy-ai folder" went to ~/omarchy-ai, and the worker spent
    four and a half minutes finding ~/Git/omarchy-ai."""
    home = Path.home()
    if path.parent != home or not path.name:
        return None
    found = [
        home / root / path.name
        for root in _CODE_ROOTS
        if (home / root / path.name).is_dir()
    ]
    unique = {p.resolve() for p in found}
    return found[0] if len(unique) == 1 else None


def _not_started(goal: str, reason: str, cid: str) -> ActionResult:
    """A refused start, said so that it cannot pass for a start. 2026-10-07
    21:00: one of two tasks failed on its workspace and the user was told
    "both are starting now"; nothing ever said that one had not."""
    if cid:
        from ..core import conversations

        conversations.add_card(
            cid,
            {
                "kind": "result",
                "task_id": f"{conversations.ACTION}start-{time.time_ns():x}",
                "event": "failed",
                "text": f"Task not started: {reason}\n{goal[:200]}",
            },
        )
    return ActionResult(
        False,
        f"NOT STARTED: {reason}. No task is running for this goal. Until a start_task "
        "call for it succeeds, tell the user plainly that this one did not start and why; "
        "never say it started or is running.",
    )


def _git(workspace: str, *argv: str) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", workspace, *argv],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def change_preview(workspace: str, limit: int = 3000) -> dict | None:
    """What approving would publish or keep: the workspace's unpushed commits
    and uncommitted changes, so she can explain the change when asked. Real
    case (2026-09-27): a task waited to `git push` a README edit that swapped
    the demo video for a tag GitHub strips; the approval showed only the
    command, so nobody could see what was being pushed."""
    if not workspace or _git(workspace, "rev-parse", "--is-inside-work-tree") != "true":
        return None
    upstream = _git(workspace, "rev-parse", "--abbrev-ref", "@{u}")
    base = upstream or "HEAD"
    preview = {
        "unpushed_commits": _git(workspace, "log", "--oneline", f"{upstream}..HEAD")
        if upstream
        else "",
        "uncommitted": _git(workspace, "status", "--short"),
        "stat": _git(workspace, "diff", "--stat", base),
        "diff": _git(workspace, "diff", base)[:limit],
    }
    return {k: v for k, v in preview.items() if v} or None


def task_status(args: dict) -> ActionResult:
    from . import workers

    requested_id = str(args.get("task_id") or "")
    if workers.is_worker(requested_id):
        # Its report is untrusted: execution/provenance.py makes this call's result external:worker.
        worker = get_workers().get(requested_id)
        if worker is None:
            return ActionResult(False, "No task found.")
        return ActionResult(True, workers.report_json(worker))
    runtime = get_runtime()
    if args.get("list"):
        # Compact: 2026-09-27 19:21 the full summaries were 22,254 chars, she
        # acted on none of it and never saw a waiting task's what_to_do.
        listed = [_brief(t.summary()) for t in runtime.store.list(8)]
        # Background workers too, without their (untrusted) reports: task_status(task_id) reads one.
        listed += [w.summary(report=False) for w in get_workers().recent(4)]
        return ActionResult(True, json.dumps(listed, ensure_ascii=False))
    summary = runtime.status(requested_id or None)
    if summary is None and requested_id:
        # Speech models occasionally reverse the date portion of an id, while
        # retaining its time/random suffix. Recover only when that suffix maps
        # to exactly one task; never guess for a mutating task operation.
        parts = requested_id.split("-")
        suffix = "-".join(parts[-2:]) if len(parts) >= 3 else ""
        matches = [
            task
            for task in runtime.store.list(50)
            if suffix and task.id.endswith(suffix)
        ]
        if len(matches) == 1:
            log.warning(
                "task_status repaired malformed task id %s -> %s",
                requested_id,
                matches[0].id,
            )
            summary = runtime.status(matches[0].id)
    if summary is None:
        return ActionResult(False, "No task found.")
    if summary.get("pending_approval"):
        task = runtime.store.load(summary["id"])
        summary["change_preview"] = change_preview(task.workspace if task else "")
    return ActionResult(True, json.dumps(_with_next_step(summary), ensure_ascii=False))


def _brief(summary: dict) -> dict:
    brief = {
        "id": summary["id"],
        "goal": _job_text(summary.get("goal", ""))[:240],
        "status": summary.get("status"),
    }
    if summary.get("pending_approval"):
        request = summary["pending_approval"]
        brief["pending_approval"] = {
            k: request.get(k) for k in ("kind", "subject", "risk")
        }
    if summary.get("question"):
        brief["question"] = summary["question"][:400]
    if summary.get("result"):
        brief["result"] = str(summary["result"])[:240]
    return _with_next_step(brief)


def _with_next_step(summary: dict) -> dict:
    if summary.get("status") == "waiting_user" and summary.get("question"):
        # Real case 2026-09-27 18:55: the task asked the user to set up an SSH
        # key; she called it "waiting for your approval", then answered "I
        # gave you credentials" / "so you run it" herself with "I cannot"
        # instead of passing the replies on, and the task stayed stuck.
        summary["what_to_do"] = (
            f"Task {summary['id']} is NOT waiting for approval: it asked the user a question. Say the question in "
            "plain words. Whatever the user replies (an answer, details, credentials, or 'you do it') goes to the "
            f"task word for word: task_respond with task_id {summary['id']} and answer=<their reply>. The task "
            "does the work; never tell the user you can't or that they must do it themselves."
        )
    return summary


def _myapi_job(goal: str) -> bool:
    """Whether a job lives only in the user's online accounts (Jev judges it).
    2026-09-30: emailing Chris went to a Codex task three times and was never
    sent; MyApi work is Jev's (execution/myapi_agent.py)."""
    try:
        from .. import myapi
        from ..composio import status

        if not myapi.is_connected() and not status()["connected"]:
            return False
        from ..core.jev import Jev, boolean

        answer = Jev().ask(
            {"goal": goal[-1500:]},
            {
                "q": boolean(
                    "Is `goal` only about the user's online accounts or services (email, calendar, cloud files, GitHub, "
                    "messaging, social...), with nothing to do on this computer (no files, programs, terminals, system "
                    "settings or local code)?"
                )
            },
            timeout=4,
            retries=0,
            fail_fast=True,
        )
        return answer["q"]["p"] >= 0.8
    except Exception:  # noqa: BLE001 -- without Jev the task runs as before
        return False


def task_respond(args: dict) -> ActionResult:
    from . import workers

    if workers.is_worker(args.get("task_id")):
        worker_id = str(args["task_id"])
        if args.get("cancel"):
            result = get_workers().cancel(worker_id)
        elif args.get("guidance"):
            result = get_workers().redirect(worker_id, str(args["guidance"]))
        else:
            result = {
                "ok": False,
                "message": f"{worker_id} is a background worker: it takes cancel=true or "
                "guidance=<the new brief>, nothing else.",
            }
        return ActionResult(result["ok"], result["message"])
    runtime = get_runtime()
    if args.get("guidance"):
        task_id = args.get("task_id") or ""
        if not task_id:
            return ActionResult(
                False, "guidance needs the task_id of the task to correct"
            )
        result = runtime.steer(task_id, str(args["guidance"]))
        return ActionResult(result["ok"], result["message"])
    if args.get("cancel"):
        task_id = args.get("task_id") or None
        if not task_id:
            task_id, refusal = _cancel_target(runtime)
            if refusal:
                return ActionResult(False, refusal)
        result = runtime.cancel(task_id)
        return ActionResult(result["ok"], result["message"])
    if args.get("agent"):
        agent = _AGENTS.get(str(args["agent"]).strip().lower(), "")
        if not agent:
            return ActionResult(
                False, f"agent must be one of: {', '.join(sorted(_AGENTS))}"
            )
        result = runtime.reassign(
            args.get("task_id") or None,
            agent,
            unsandboxed=bool(args.get("unsandboxed")),
        )
        return ActionResult(result["ok"], result["message"])
    approve = args.get("approve")
    approve = approve if isinstance(approve, bool) else None
    task_id = args.get("task_id") or None
    if approve is not None or args.get("answer"):
        task_id, refusal = _in_this_conversation(runtime, task_id)
        if refusal:
            return ActionResult(False, refusal)
    if task_id and task_id.startswith(conversations_tool_install()):
        return _answer_install(task_id, approve)
    if task_id and task_id.startswith("action:"):
        # A prepared MyApi action (execution/myapi_agent.py): the user's yes in its chat sends it.
        from ..execution import myapi_agent

        if args.get("answer") in myapi_agent.CHOICES:
            # One that may already have been sent (core/pending_actions.py): check, resend or drop.
            ok, message = myapi_agent.resolve(
                task_id[len("action:") :],
                args["answer"],
                "by voice in the chat",
                by="voice",
            )
            return ActionResult(ok, message)
        if approve is None:
            return ActionResult(
                False,
                "Answer the prepared action with approve=true (send it) or false (cancel).",
            )
        # A yes relayed by the model: core/approvals.py says whether it counts
        # (never for a card held back by the taint check, execution/myapi_agent.ask_tap).
        ok, message = myapi_agent.decide(
            task_id[len("action:") :], approve, "by voice in the chat", by="voice"
        )
        return ActionResult(ok, message)
    result = runtime.respond(
        task_id, approve=approve, answer=args.get("answer") or None, channel="voice"
    )
    return ActionResult(result["ok"], result["message"])


def conversations_tool_install() -> str:
    from ..core import conversations

    return conversations.TOOL_INSTALL


def _cancel_target(runtime):
    """(task_id, refusal) for a cancel that names no task: the one open task
    of this conversation, or whose question or approval was put to it
    (runtime/asking.py). 2026-11: runtime.cancel(None) stopped the newest open
    task anywhere -- another conversation's job."""
    from ..core import conversations
    from . import asking
    from .task import ACTIVE, INTERRUPTED, WAITING_APPROVAL, WAITING_USER

    current = conversations.CURRENT.get()
    open_states = ACTIVE | {WAITING_APPROVAL, WAITING_USER, INTERRUPTED}
    tasks = [
        t
        for t in runtime.store.list(50)
        if t.status in open_states and t.source != "cli"
    ]
    mine = [
        t
        for t in tasks
        if current and (t.conversation == current or asking.was_put_to(t.id, current))
    ]
    if not current:
        mine = tasks  # no conversation (a CLI caller): only when there is exactly one
    if len(mine) == 1:
        return mine[0].id, None
    if not mine:
        return None, (
            "Not cancelled: no open task belongs to this conversation. Ask the user which task they mean "
            "(task_status list=true shows them) and cancel it by its task_id."
        )
    listed = "; ".join(f"{t.id}: {_job_text(t.goal)[:80]}" for t in mine[:5])
    return None, (
        f"Not cancelled: several tasks are open here ({listed}). Ask the user which one, then cancel it by its "
        "task_id."
    )


def _in_this_conversation(runtime, task_id):
    """(task_id, refusal): an approval or answer given in a conversation goes
    only to a request of that conversation. 2026-09-30: the user typed
    "approved" in a chat opened for a tool install, and it answered the Chris
    email task's question from another talk -- she started sending the email."""
    from ..core import conversations
    from .task import WAITING_APPROVAL, WAITING_USER

    current = conversations.CURRENT.get()
    if not current:
        return task_id, None
    ask = (
        "Ask the user which request they mean; do not answer any other. Each request's card is in its own chat "
        "in the phone's Text with Omarchy."
    )
    if task_id and (
        task_id.startswith(conversations.TOOL_INSTALL)
        or task_id.startswith(conversations.ACTION)
    ):
        return task_id, None
    from . import asking

    if task_id:
        task = runtime.store.load(task_id)
        # Tasks from before conversations existed have none: they stay answerable.
        # A question she said in this conversation (on a speaker, from the
        # wall tablet; runtime/asking.py) is answered here too.
        if (
            task is not None
            and task.conversation
            and task.conversation != current
            and not asking.was_put_to(task.id, current)
        ):
            return (
                None,
                f"Not answered: task {task_id} belongs to another conversation. {ask}",
            )
        return task_id, None
    waiting = [
        t
        for t in runtime.store.list(50)
        if t.status in (WAITING_APPROVAL, WAITING_USER)
        and (t.conversation == current or asking.was_put_to(t.id, current))
    ]
    installs = [
        line
        for line in (conversations.get(current) or {}).get("lines", [])
        if line.get("role") == "card"
        and line.get("status") == "waiting"
        and (
            str(line.get("task_id", "")).startswith(conversations.TOOL_INSTALL)
            or line.get("kind") in ("confirm", "uncertain")
        )
    ]
    if len(waiting) + len(installs) == 1:
        return (waiting[0].id if waiting else installs[0]["task_id"]), None
    if not waiting and not installs:
        return (
            None,
            f"Not answered: nothing in this conversation waits for an approval or an answer. {ask}",
        )
    return (
        None,
        f"Not answered: several requests wait in this conversation; name the task. {ask}",
    )


def _answer_install(task_id: str, approve: bool | None) -> ActionResult:
    """A tool install waiting in this chat: a yes sends the fingerprint prompt
    (a model-relayed yes never installs code by itself), a no declines it."""
    from ..execution import flux_approve, user_tools
    from ..phone import server

    request = server._install_request(task_id)
    if request is None:
        return ActionResult(False, "That install is no longer waiting.")
    if approve is False:
        user_tools.decide_install(
            request["id"], False, "declined by the user in the chat"
        )
        return ActionResult(True, "Declined: the tool will not be installed.")
    if not flux_approve.available():
        return ActionResult(
            False,
            "Not installed: approve it on the desktop notification (no phone is set up for "
            "fingerprint approval). Tell the user that in one sentence.",
        )
    import threading

    threading.Thread(
        target=server._fingerprint_install, args=(request,), daemon=True
    ).start()
    return ActionResult(
        True,
        "Not installed yet: a fingerprint prompt went to the phone; it installs when the user "
        "touches it. Tell the user that in one sentence.",
    )


# Outcomes the user must hear even if they hung up before the task ended.
_OUTCOMES = {
    "certified": "finished and verified",
    "unverified": "finished, but the result could not be verified",
    "failed": "failed",
    "interrupted": "was cut off by a restart before it finished",
    "cancelled": "was cancelled",
    "waiting_approval": "is paused, waiting for your approval",
    "waiting_user": "is paused with a question for you",
}


def _remember(task, event):
    """Queue a spoken-task outcome for the user's next conversation (heard
    now if one is open). CLI tasks are watched in their own terminal."""
    if task.source == "cli" or event not in _OUTCOMES:
        return None
    from ..core import agenda

    detail = {
        "waiting_approval": f"needs approval: {json.dumps(task.pending_approval)}",
        "waiting_user": f"question: {task.question}",
    }.get(event, task.result)
    from .task import request_text

    return agenda.task_result(
        task.id,
        request_text(task.goal),
        event,
        f"Task {task.id} {_OUTCOMES[event]}. {detail or ''}".strip(),
    )


# Events that wake the assistant to say them now, even with no conversation
# open: the task is stuck until the user answers (the user's request,
# 2026-09-27, after a push approval sat unnoticed).
WAKE_EVENTS = frozenset({"waiting_approval"})


def announce_to(session_getter, loop, wake=None) -> None:
    """Forward task events to an open voice conversation (daemon hook), and
    keep the ones the user must hear until a conversation delivers them.
    Task events fire on runtime threads; the session's announcement queue
    belongs to the daemon's event loop, so hand over with call_soon_threadsafe.
    `wake(entry)` (the daemon's _on_agenda_result) says a WAKE_EVENTS entry
    now: in the open conversation or phone call, else by starting one."""
    from ..core import outbox
    from . import asking
    from . import runtime as runtime_module
    from .supervision import Supervisor, result_notice
    from .task import TERMINAL

    supervisor = Supervisor()

    def session_for(task):
        session = session_getter()
        if session is None or not hasattr(session, "announce"):
            return None
        cid = getattr(getattr(session, "_transcript", None), "conversation", "")
        if task.conversation and cid != task.conversation:
            return None
        return session

    def listener(task, event):
        progress = supervisor.update(task, event)
        if progress is not None:
            session = session_for(task)

            # Progress only goes to the requesting conversation while open.
            # The persisted task card remains available after disconnects.
            def say_progress():
                outbox.announce_to_calls(progress)
                if session is not None and not outbox.attached(session):
                    session.announce(progress)

            loop.call_soon_threadsafe(say_progress)
        if event not in _OUTCOMES or task.source == "cli":
            return
        if event == "waiting_user" and not asking.shown(task):
            log.warning(
                "task %s: question with no words in it not said: %r",
                task.id,
                str(task.question or "")[:200],
            )
            return
        entry = _remember(task, event)
        if entry is None:
            return  # duplicate outcome, including one delivered before restart
        if event in TERMINAL:
            entry.update(notice=result_notice(task, event), untrusted=f"task:{task.id}")
        if getattr(task, "conversation", ""):
            entry["strict_conversation"] = True
            entry["for_conversation"] = (
                task.conversation
            )  # said in that chat's call (outbox.announce_to_calls)
        if event == "waiting_user":
            entry.update(
                question=asking.shown(task), question_id=asking.question_id(task)
            )
            if asking.deliver(task, entry):
                return  # said on the speaker it was asked on (runtime/asking.py)
        if wake is not None and event in WAKE_EVENTS:
            loop.call_soon_threadsafe(wake, entry)
            return
        session = session_for(task)
        has_session = session is not None
        if not (has_session or outbox.calls_open(task.conversation)):
            # Shown where the user is by runtime._notify; it also stays in the
            # agenda inbox, so the next conversation's prompt carries it.
            return

        def say():
            outbox.announce_to_calls(entry)  # a phone call hears it now too
            if has_session and not outbox.attached(session):
                loop.call_soon_threadsafe(session.announce, entry)

        # Said here, so runtime._notify's notice with the same key is not shown as well.
        _, _, fingerprint = runtime_module.notice(task, event)
        outbox.once(
            runtime_module.outbox_key(task, fingerprint),
            say,
            origin_id=f"task-{task.id}",
        )

    runtime = get_runtime()
    runtime.listeners.append(
        asking.on_event
    )  # open questions on a display (satellite_state_command)
    runtime.listeners.append(listener)
    # Tasks a restart cut off never emit an event (the runtime marks them
    # interrupted before anyone listens): queue those once as well.
    for task in runtime.store.list(20):
        if task.status == "interrupted" and time.time() - task.updated_at < 86400:
            _remember(task, "interrupted")
