"""Failure detection and recovery context for the live assistant.

The detector's historical "escalation" briefs now trigger direct recovery in
GeminiLiveSession. Only independently classified specialist requests start a
mission automatically. A failure by itself never launches another agent.

Historical motivation:

Real sessions 2026-09-26 23:05-23:41: asked four times to file the iwlwifi
freeze on Omarchy's GitHub, the live model tried report_issue and
browser_task, each failed, and she told the user "I can't, no access" --
while start_task (Claude Code workers with a shell, gh logged in, and an
approval gate) could have done it. A prompt rule asking her to delegate is
a suggestion to the very model that gave up; here the harness decides.

It escalates when, within FAILURE_WINDOW seconds:
- two different tool calls fail (ok=False; not guard messages she corrects
  herself; the same call repeated counts once, until SAME_CALL_LOOP), or
- one fails and she then tells the user she can't / it failed, or
- one fails and the user asks her to find out why.

"Can't" and "why" are judged by Jev from the meaning, in any language (they
were English and Hebrew regexes until 2026-09-28).

Nothing failing is not the same as being right (journal 2026-10-05
16:04-16:09, phone): asked to ssh to the home server and find a folder, she
ran eleven finds and listings on THIS computer, every one ok=True, and told
the user three times it was not there while they answered "are you sure that
is the path?", "that cannot be, the folder exists for certain" and finally
the server's address again. With no failure on record nothing above could
fire. So when the user disputes a result she got from her own tool calls:
- the first time, her next tool result carries a self-check listing those
  calls (each says where it ran) and what to compare them against;
- the second time within REVIEW_WINDOW, the job is escalated with those calls.

Saying it is not doing it (2026-10-12): asked to start a saved procedure of
five timed steps, she read it (load_skill), told the user "on it, starting
the countdown" and made no other call. Nothing ran. Two minutes later the
user wrote that nothing had been heard and she answered that she was making
sure it was running, again without a call; earlier that day the same request
got "I'll take care of it" and no call at all. No tool failed and no result
was disputed, so nothing above could fire. So when a reply to the user's own
words is complete and no tool that acts ran for them (none, or only ones
that read), Jev judges two things: does her reply say she is doing, has
started, will do or has done something, and did the user ask for something
to be done or say it did not happen. Both -> the job is escalated.

Then the session starts a task itself with a brief of what the user said and
what was tried, and she tells the user it was handed over. Once per incident:
the failures are cleared, and nothing escalates again for COOLDOWN seconds or
while she has started a task herself.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import re
import subprocess
import sys
import time

log = logging.getLogger("omarchy_ai.voice.gemini")

FAILURE_WINDOW = 180.0
COOLDOWN = 120.0
FAILURES_TO_ESCALATE = 2
SAME_CALL_LOOP = 3  # the same call failing this often is a loop, not one attempt
REVIEW_WINDOW = 300.0
REVIEW_NOTE_TTL = 120.0
REVIEW_STEPS = 8

# Calls whose failure is not the job failing: control flow, the escalation
# target itself, and HUD cosmetics.
IGNORED_TOOLS = frozenset(
    {
        "end_conversation",
        "start_task",
        "task_status",
        "task_respond",
        "show_window_labels",
        "hide_window_labels",
        "get_recent_actions",
        "remember_preference",
        # Connected services are Jev's (execution/composio_agent.py): a miss there is said, never handed to a
        # coding worker.
        "composio",
    }
)
# Failures that are not the job failing: the user cut in, or a guard telling
# her how to correct the call (focus first, pick a terminal, the real file
# name, re-read the request). Replayed on 2026-09-24..26 journals, counting
# these escalated 23 times in 50 sessions, almost all while she was about to
# correct herself; the real incidents (the Omarchy issue) all had a genuine
# failure followed by "I can't".
# 2026-09-27 01:14: a desktop_task handoff back to her plus the "you just read
# a multi-step script, use run_mission" guard escalated the user's live
# commercial to a background task, and the notice told her to stop -- so the
# commercial never ran. Every "Not executed:" is a guard, and a handoff is the
# job coming back to her on purpose.
_NOT_A_FAILURE = re.compile(
    r"^Not executed:|judged the request .* ambiguous|^Not run: Jev checked|^Not run: the screen is locked|^Input NOT sent"
    # The approval policy holding a call for the user's tap or words: waiting
    # on them, not the job failing (2026-10-20 00:49: escalated as a failure).
    r"|^NOT run:"
    r'|name one|does not exist|similar names|"status": "handoff"'
    # Waiting on the user, not failing: which TV (2026-09-27 02:06), and a
    # sign-in only they can finish (2026-09-27 00:44, 10:24).
    r"|ask the user which one|needs the user's password|needs a human"
    # A guard holding a call back, not the tool failing (2026-11: switchboard
    # and taint refusals were counted, and her "I can't" about them escalated):
    # every switchboard verdict, the confirm gate, a send without its approval,
    # and the focus check.
    r"|^Not run:|^N[Oo][Tt] sent:|^Focus could not be verified",
    re.S,
)

# Her own loop breakers (gemini_live: use_tool offers again and again, the same
# refused call sent back again) also start "Not run:", but a loop is the job
# failing, not a guard holding one call: it still counts toward escalation.
_LOOP_BROKEN = re.compile(
    r"^Not run: (?:use_tool has returned parameters again and again|this exact \S+ call was already sent back)"
)

# A failure outside this computer: a service or device that is down or
# unreachable (HTTP 5xx and Cloudflare's 52x, a refused or dropped
# connection, the vault or keyring not answering, a camera that gave no
# picture). 2026-11: each of these went to a coding worker that spent up to
# fifty minutes on an outage no code here can fix. She retries once, then
# tells the user; nothing is escalated.
_OUTAGE = re.compile(
    r"\bHTTP(?: Error| error|/\d(?:\.\d)?)? ?5\d\d\b|\b(?:status|code|error)[ :=]*5\d\d\b"
    r"|\b5\d\d (?:Server Error|Internal Server Error|Bad Gateway|Service Unavailable|Gateway Time-?out)"
    r"|Bad Gateway|Service Unavailable|Gateway Time-?out"
    r"|connection (?:was )?(?:refused|reset|closed|aborted)|ECONNREFUSED|ECONNRESET|Remote end closed connection"
    r"|RemoteDisconnected|Connection(?:Refused|Reset|Aborted)Error|Max retries exceeded|Failed to establish a new "
    r"connection|Temporary failure in name resolution|Name or service not known|Network is unreachable"
    r"|No route to host|host is unreachable|ConnectTimeout|connect timeout|Read timed out"
    r"|\b(?:vault|keyring|secret service)\b[^.\n]{0,40}\b(?:locked|unavailable|unreachable|down|not running|"
    r"not answering|did not answer|timed out)|couldn't read the \w+ vault|org\.freedesktop\.secrets"
    r"|Could not (?:look at a camera|get a picture from)"
    # A device that took the command and did not do it: 2026-11-24 16:43 a
    # jammed front-door lock went to a background task, which ran a saved
    # skill for another lock and asked the family about a computer.
    r"|accepted the call but[^.\n]{0,60}did not reach the requested state",
    re.I,
)
OUTAGE_RETRIES = 1  # she tries the same call once more, then tells the user

# One of these means the assistant lacks a capability, rather than that one
# ordinary attempt happened to fail. Waiting for a second identical failure
# only makes it repeat itself. Escalate immediately so a coding worker can
# add a reusable, approval-gated tool and resume the original goal.
_CAPABILITY_GAP = re.compile(
    r"No catalog tool does this|no (?:available|approved) tool|not an approved tool|"
    r"isn't voice-reachable|not voice-reachable|unsupported (?:action|operation)|"
    r"cannot .* with (?:the )?(?:available|current) tools|missing capability",
    re.I,
)

GIVE_UP_P = 0.8
ASKS_WHY_P = 0.8
DISPUTES_P = 0.8
CLAIMS_P = 0.8
ASKS_ACTION_P = 0.8
NEEDS_TOOL_P = 0.5
NOT_DONE_P = 0.8
# A reply that half-claims the job ("On it!") to a request for action, with
# no tool run: below CLAIMS_P it is not handed over, but she is sent back to it.
ACK_CLAIM_P = 0.5
OVERCLAIM_P = 0.7
ACK_NOTICE = (
    "You told the user you are on it, but you called no tool, so nothing is happening. Do the job now with "
    "your tools, step by step, until it is done; do not just say it again."
)


# Work already done or set up this recently may be what a restated request
# asks for (2026-11: "remind me at six" said again two minutes after
# schedule_task had set it was handed to a coding worker as an empty claim).
RESTATED_SECONDS = 300.0
ALREADY_DONE_P = 0.7


class Turns(list):
    """The user's turns for a brief, oldest first; the first `handled` of them
    came before her last action that succeeded, so they were dealt with.
    2026-11: every brief carried the last five turns, so a volume change and
    a fan already done were done again by the task the brief started."""

    def __init__(self, items=(), handled: int = 0):
        super().__init__(items)
        self.handled = max(0, min(int(handled or 0), len(self) - 1)) if self else 0


def proactive_goal(user_turns: list[str]) -> str:
    """Build a self-contained handoff for a newly recognized whole task.

    The latest command is often only "give it a try" or "do that now".  A
    background worker does not share the live model's hidden context, so give
    it the recent user-authored requirements instead of inventing a summary.
    """
    handled = getattr(user_turns, "handled", 0)
    marked = [
        (" ".join(str(turn).split()), n < handled) for n, turn in enumerate(user_turns)
    ]
    marked = [(turn, done) for turn, done in marked if turn]
    latest = marked[-1][0] if marked else ""
    # Turns before her last action that succeeded were dealt with (Turns):
    # context only, never the job (2026-11: a done volume change was redone).
    context = "\n".join(
        f"- {turn[-700:]}"
        + (" [already handled -- context only, do not do it again]" if done else "")
        for turn, done in marked[-6:-1]
    )
    goal = (
        "Continue this user-requested job autonomously until it is completed, or until a real approval or "
        "missing input requires the user. Do not stop merely to report an intermediate successful step. "
        "Respect all permission and confirmation gates, and report the verified result.\n\n"
        + (
            f"Relevant earlier user requirements, oldest first:\n{context}\n\n"
            if context
            else ""
        )
        + f"Current request:\n{latest}"
    )
    return goal[:3900]


def jev_judge(last_reply: str, latest: str) -> tuple[bool, bool]:
    """(she told the user she can't / it failed, the user asks her to find
    out why), judged in any language. Both False when Jev is unavailable:
    then only repeated failures escalate."""
    from ..core.jev import Jev, JevError, boolean

    questions = {
        "gave_up": boolean(
            "Does the assistant's reply tell the user that it cannot do the task, has no access or "
            "permission, that there is no way, or that the attempt failed? Judge the meaning, in any "
            "language. A reply that is still trying, or correcting itself, is not giving up."
        ),
        "asks_why": boolean(
            "Does the user's latest message ask the assistant to find out why something failed, "
            "to investigate, debug or figure it out? Judge the meaning, in any language."
        ),
    }
    try:
        answers = Jev().ask(
            {
                "assistant_reply": last_reply[-400:],
                "user_latest_message": latest[-400:],
            },
            questions,
            timeout=3,
            retries=0,
            fail_fast=True,
        )
    except JevError:
        return False, False
    return answers["gave_up"]["p"] >= GIVE_UP_P, answers["asks_why"]["p"] >= ASKS_WHY_P


def jev_wants_self(user_turns: list[str]) -> bool:
    """The user asked her to do this herself, not to hand it to a background
    task, in any language. 2026-10-19 21:35 "you are not a sub-agent" and
    2026-10-20 00:48 "yourself, not a background task" were each followed by
    an automatic hand-over. False when Jev is unavailable."""
    from ..core.jev import Jev, JevError, boolean

    said = "\n".join(f"- {t[-300:]}" for t in user_turns[-6:])
    if not said:
        return False
    questions = {
        "self": boolean(
            "Does the user ask the assistant to do the job herself -- not to hand it to a background task, a "
            "sub-agent or a worker --, ask her to try it again herself now, or complain that she handed it off? "
            "Judge the meaning, in any language."
        )
    }
    try:
        answers = Jev().ask(
            {"user_messages_oldest_first": said},
            questions,
            timeout=3,
            retries=0,
            fail_fast=True,
        )
    except JevError:
        return False
    return answers["self"]["p"] >= ASKS_ACTION_P


def persist_notice(goal: str) -> str:
    """In place of a hand-over the user ruled out: the same moment, turned
    into her own next attempt."""
    tried = goal.split("What the voice assistant tried", 1)[-1].split(
        "Do the user's actual request", 1
    )[0]
    return (
        "The user wants you to do this yourself, so it was NOT handed to a background task. Do not tell "
        "them you can't. Look at what failed below, then take a different route yourself now: read the "
        "real state first (inspect_browser, list_windows, read_file), change one thing (another tool, "
        "another button, another address, browser_control step by step), and keep going until the job is "
        "done or only the user can unblock it (a CAPTCHA, a password, an approval)."
        + tried[:1500]
    )


def take_back_notice(task_ids: list[str]) -> str:
    """The user asked her to retry or do it herself after it was handed over:
    the task doing it was stopped, and the job is hers again."""
    return (
        f"The user wants you to do this yourself, so background task {', '.join(task_ids)} was stopped and will "
        "do nothing more. Do the job now with your own tools, step by step; do not tell them it is with a "
        "background task, and do not start another one for it."
    )


def jev_already_done(latest: str, reply: str, work: list[str]) -> bool:
    """The user's latest words restate, or ask about, work already done or
    already set up (a call minutes ago, a scheduled job, a task of any
    conversation), so her reply is about that work and not an empty claim.
    False when Jev is unavailable."""
    from ..core.jev import Jev, JevError, boolean

    if not work:
        return False
    questions = {
        "already": boolean(
            "The listed work was already done or set up before the user's latest message. Does that message "
            "ask for, restate, or ask about one of these (the same request said again, or a question about its "
            "progress), so that the assistant's reply is about work that already exists? A request for "
            "something new or different is not. Judge the meaning, in any language."
        )
    }
    try:
        answers = Jev().ask(
            {
                "user_latest_message": latest[-400:],
                "assistant_reply": reply[-300:],
                "work_already_done_or_running": [w[:240] for w in work[-12:]],
            },
            questions,
            timeout=3,
            retries=0,
            fail_fast=True,
        )
    except JevError:
        return False
    return answers["already"]["p"] >= ALREADY_DONE_P


def outage_note(count: int) -> str:
    """For the result of a call that failed outside this computer."""
    if count <= OUTAGE_RETRIES:
        return (
            "\n\n[assistant note, automatic] This failed outside this computer: the service or device did not "
            "answer or did not do it (it is down, unreachable or stuck). Make this same call once more now. If it fails again, tell the "
            "user plainly what is unreachable and stop; an outage is not handed to a background task."
        )
    return (
        "\n\n[assistant note, automatic] It failed the same way again: the service or device is down, "
        "unreachable or stuck right now. Tell the user that in one sentence, with what failed, and stop. Do not retry "
        "again, and do not start a background task for it: no code here can fix an outage."
    )


def jev_handed_back(last_reply: str, latest: str) -> bool:
    """Her reply, instead of doing the request, says she can't, or asks the
    user for something she could find or decide herself. 2026-10-20 01:24:
    "you didn't say which messages to send; write the three for me", to "send
    it three more messages in YOUR conversation", with no tool called. False
    when Jev is unavailable."""
    from ..core.jev import Jev, JevError, boolean

    questions = {
        "misheard": boolean(
            "Is the assistant asking for a repeat or clarification because it could not hear or "
            "understand the utterance? Exclude requests to repeat work or supply missing task details."
        ),
        "handed_back": boolean(
            "Instead of doing what the user asked, does the assistant's reply say it cannot, or ask the user to "
            "supply content, a choice or a detail that the assistant could find out itself (on the screen, in the "
            "open page, in files or earlier messages) or decide itself (what to write, which of equal options)? A "
            "question about what only the user knows or must approve (a password, money, whom to send something "
            "to as them, which of two things they meant) is not. Judge the meaning, in any language."
        ),
    }
    try:
        answers = Jev().ask(
            {
                "user_latest_message": latest[-400:],
                "assistant_reply": last_reply[-400:],
            },
            questions,
            timeout=3,
            retries=0,
            fail_fast=True,
        )
    except JevError:
        return False
    return (
        answers["handed_back"]["p"] >= GIVE_UP_P
        and answers["misheard"]["p"] < GIVE_UP_P
    )


def untried_notice(reply: str, tools: list[dict]) -> str:
    """She told the user she can't, and nothing she tried failed: what her
    tools can do, so the next move is an attempt, not a question."""
    listed = "\n".join(f"- {t['name']}: {t['summary']}" for t in tools)
    return (
        "You just told the user you can't, or asked them to do part of the job, without having tried: "
        f"{reply[-200:]!r}. Your tools can do it. Likeliest first:\n{listed}\n"
        "A tool not in your function list runs through use_tool (name and args). Do it now and carry on "
        "with the job; ask the user only for what only they can give (a password, an approval, what they "
        "want)."
    )


def jev_disputes(last_reply: str, latest: str) -> bool:
    """The user says her result is wrong, in any language. False when Jev is
    unavailable: then she is simply not prompted to check herself."""
    from ..core.jev import Jev, JevError, boolean

    questions = {
        "disputes": boolean(
            "Does the user's latest message tell the assistant that the result or answer it just gave is wrong or "
            "cannot be right: that something it could not find does exist, that it looked in the wrong place or at "
            "the wrong thing, or a doubt such as asking whether it is sure? Judge the meaning, in any language. A new "
            "request, an ordinary follow-up question, a correction of the user's own earlier words, or thanks is not."
        )
    }
    try:
        answers = Jev().ask(
            {
                "assistant_reply": last_reply[-400:],
                "user_latest_message": latest[-400:],
            },
            questions,
            timeout=3,
            retries=0,
            fail_fast=True,
        )
    except JevError:
        return False
    return answers["disputes"]["p"] >= DISPUTES_P


def jev_unbacked(last_reply: str, latest: str) -> tuple[bool, dict]:
    """(her reply says an action is under way or done AND the user asked for
    one, the two probabilities), judged in any language. False when Jev is
    unavailable: then a reply with nothing behind it is not caught."""
    from ..core.jev import Jev, JevError, boolean

    questions = {
        # Worded as one judgment. The first wording listed what counts (doing,
        # started, will take care of, checking, completed) and what does not;
        # replayed on the 2026-10-12 exchanges it scored the two replies that
        # began this, "on it, I'll remind them every minute" and "on it,
        # starting the countdown", 0.74 and 0.62: below the bar. This one
        # scored them 0.92 and 0.95, and a clarifying question or "I couldn't
        # connect" under 0.5. It also says yes to a plain answer (0.94 for a
        # description of what a camera shows): asks_action is what rules
        # those out (0.09 there).
        "claims_action": boolean(
            "Does the assistant's reply accept the user's request and say or imply that the assistant is carrying "
            "it out, will carry it out, or has carried it out? Judge the meaning, in any language."
        ),
        "asks_action": boolean(
            "Does the user's latest message ask for something to be done, or say that something that should have "
            "happened did not? Judge the meaning, in any language. Chat, a question that can be answered by "
            "talking, or thanks is not."
        ),
        # 2026-10-27 20:55: "talk to me in the parents' bedroom", said to the
        # bedroom speaker, and "I'm listening here; how can I help?" scored
        # 0.94 and 0.92 and became a twelve-minute background task. Replayed:
        # 0.08 for that and for "talk to me" / "explain this tool", 0.86-0.96
        # for a light, a song, a reminder and a countdown.
        "needs_tool": boolean(
            "To do what the user's latest message asks, must the assistant operate a device, app, service, timer "
            "or reminder, or look something up? Answer no when talking with the user is all it takes (for example "
            "a request to talk, listen, explain or keep them company). Judge the meaning, in any language."
        ),
    }
    try:
        answers = Jev().ask(
            {
                "assistant_reply": last_reply[-400:],
                "user_latest_message": latest[-400:],
            },
            questions,
            timeout=3,
            retries=0,
            fail_fast=True,
        )
    except JevError as exc:
        return False, {"unavailable": str(exc)[:120]}
    claims, asks, needs = (
        answers[name]["p"] for name in ("claims_action", "asks_action", "needs_tool")
    )
    return (
        claims >= CLAIMS_P and asks >= ASKS_ACTION_P and needs >= NEEDS_TOOL_P,
        {"claims_action": claims, "asks_action": asks, "needs_tool": needs},
    )


def jev_told_not_done(reply: str) -> bool:
    """Her reply tells the user that what was asked did not happen or is not
    confirmed, judged in any language. False when Jev is unavailable: then
    she is corrected, since a second "it did not work" costs less than a
    false "done"."""
    from ..core.jev import Jev, JevError, boolean

    questions = {
        "not_done": boolean(
            "Does the assistant's reply tell the user that what they asked for did not happen, failed, is not "
            "confirmed, or changed nothing (for example that it already was that way)? Judge the meaning, in any "
            "language. A reply that says it is done, or is being done, is not."
        )
    }
    try:
        answers = Jev().ask(
            {"assistant_reply": reply[-400:]},
            questions,
            timeout=3,
            retries=0,
            fail_fast=True,
        )
    except JevError:
        return False
    return answers["not_done"]["p"] >= NOT_DONE_P


def jev_overclaims(reply: str, results: list[str]) -> bool:
    """Her reply tells the user more than the results of the calls behind it
    show, judged in any language. 2026-10-29: "the computer is locked"
    one second after a background task to lock it had only started (it failed
    73 minutes later), and "the notifications just did not close" after every
    key press was refused unsent. False when Jev is unavailable."""
    from ..core.jev import Jev, JevError, boolean

    questions = {
        "overclaims": boolean(
            "Compare the assistant's reply with the results of the tool calls it made for it. Does the reply tell the "
            "user something those results do not show: that a job is done when it only started or is still running, "
            "that an action happened when the results say it was not sent, not run or failed, or a cause or outcome "
            "the results do not give? Judge the meaning, in any language. A reply that says it started, is in "
            "progress, failed, or is not confirmed, as the results say, does not."
        )
    }
    try:
        answers = Jev().ask(
            {
                "assistant_reply": reply[-400:],
                "tool_results": [r[-300:] for r in results[-6:]],
            },
            questions,
            timeout=3,
            retries=0,
            fail_fast=True,
        )
    except JevError:
        return False
    return answers["overclaims"]["p"] >= OVERCLAIM_P


def overclaim_notice(results: list[str]) -> str:
    return (
        "Correction needed: your last reply told the user more than your tool results show. The results were: "
        + " | ".join(r[:200] for r in results[-4:])
        + ". Tell the user now, in one or two sentences, in their "
        "language, what actually happened according to these results (started and still running, not sent, "
        "failed, or not confirmed). Do not invent a cause, and do not apologize at length."
    )


def report_failure(config, details: dict) -> bool:
    """Hand a job she could not finish to the user's escalation_command (one
    JSON object on its standard input), detached: the user's request,
    2026-10-29, to have every such failure fixed at its cause. True if it
    was started."""
    command = getattr(config, "escalation_command", None)
    if not command:
        return False
    try:
        process = subprocess.Popen(
            command,
            shell=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            text=True,
        )
        assert process.stdin is not None
        process.stdin.write(
            json.dumps({**details, "at": time.time()}, ensure_ascii=False, default=str)
        )
        process.stdin.close()
    except (OSError, ValueError) as exc:
        log.warning("escalation_command could not start: %s", exc)
        return False
    log.info(
        "Escalation reported to escalation_command: task=%s", details.get("task_id")
    )
    return True


def review_note(steps: list) -> str:
    tried = "\n".join(
        f"- {s.tool}({_short(s.args)[:160]}) -> {' '.join(s.message.split())[:260]}"
        for s in steps
    )
    return (
        "\n\n[assistant note, automatic self-check] The user says the result you gave is wrong, and none of "
        "your steps reported an error, so one of your own assumptions is wrong. Before you answer or search "
        "again, compare your steps below with the user's words: (1) the machine -- each result says WHERE IT "
        "RUNS; is that the machine the user named? (2) the exact host, path and name the user gave, against "
        "the ones you used; (3) whether the output you read belongs to the command you ran. Then tell the "
        "user in one sentence what you got wrong and redo it correctly. Do not repeat a check that already "
        f"came back empty. Your recent steps, oldest first:\n{tried}"
    )


@dataclass
class Failure:
    tool: str
    args: dict
    message: str
    at: float
    times: int = 1


class Escalator:
    def __init__(
        self,
        judge=jev_judge,
        disputes=jev_disputes,
        unbacked=jev_unbacked,
        already=jev_already_done,
    ):
        self._judge = judge
        self._disputes = disputes
        self._unbacked = unbacked
        self._already = already
        self._refused_at = -COOLDOWN  # a guard last held one of her calls back
        self._outages: dict[str, int] = {}  # failures outside this computer, by call
        self._outage_at = -COOLDOWN
        self._outage_note = ""
        self._failures: list[Failure] = []
        self._steps: list[Failure] = []  # her recent calls, failed or not
        self._reviewed_at: float | None = None
        self._review_note = ""
        self._last_escalation = -COOLDOWN
        self._own_task_at = -COOLDOWN

    def observe_call(
        self, tool: str, args: dict, ok: bool, message: str, now: float
    ) -> None:
        if tool == "start_task":
            # She delegated herself: this incident is handled.
            self._own_task_at = now
            self._failures.clear()
            self._steps.clear()
            return
        if tool in IGNORED_TOOLS:
            return
        self._steps = [
            *self._steps,
            Failure(tool, dict(args or {}), message or "", now),
        ][-REVIEW_STEPS:]
        if ok:
            return
        if _NOT_A_FAILURE.search(message or "") and not _LOOP_BROKEN.search(
            message or ""
        ):
            self._refused_at = now
            return
        if _OUTAGE.search(message or "") and not _CAPABILITY_GAP.search(message or ""):
            # Outside this computer: not the job failing, nothing a worker can fix.
            key = json.dumps(
                [tool, args or {}], sort_keys=True, ensure_ascii=False, default=str
            )
            self._outages[key] = self._outages.get(key, 0) + 1
            self._outage_at, self._outage_note = now, outage_note(self._outages[key])
            return
        # The same call again is one attempt, not a second approach: 2026-10-19
        # 21:21 one browser_task sent twice 3 s apart was "2 attempts failed"
        # and the job left her before she had tried anything else.
        # Sent three times it is a loop (2026-09-27: ~60 identical offers), and escalates.
        same = [
            f for f in self._failures if (f.tool, f.args) == (tool, dict(args or {}))
        ]
        self._failures = [f for f in self._failures if f not in same]
        self._failures.append(
            Failure(
                tool,
                dict(args or {}),
                message or "",
                now,
                sum(f.times for f in same) + 1,
            )
        )

    def take_outage_note(self) -> str:
        """The retry-once-then-tell note, once, for the outage result she reads now."""
        note, self._outage_note = self._outage_note, ""
        return note

    def outage_since(self, since: float) -> bool:
        """A call failed outside this computer since `since`: what she says
        about it (that it is down) is the right answer, not giving up untried."""
        return self._outage_at >= since

    def _overtaken(self, now: float) -> bool:
        """The job was handed over while Jev was asked about it (the checks
        run beside the conversation): by her own start_task, or by another
        check. A second hand-over would do the job twice."""
        return max(self._own_task_at, self._last_escalation) > now

    def pending(self, now: float) -> bool:
        """A recent failure that could escalate (cheap; due() may call Jev)."""
        return (
            any(now - f.at <= FAILURE_WINDOW for f in self._failures)
            and now - self._last_escalation >= COOLDOWN
            and now - self._own_task_at >= COOLDOWN
        )

    def reviewable(self, now: float) -> bool:
        """She has recent work a user could be disputing (cheap; disputed() calls Jev)."""
        return (
            any(now - s.at <= REVIEW_WINDOW for s in self._steps)
            and now - self._last_escalation >= COOLDOWN
            and now - self._own_task_at >= COOLDOWN
        )

    def disputed(
        self, now: float, user_turns: list[str], last_reply: str
    ) -> str | None:
        """Ask Jev whether the user's latest words dispute her result. The
        first dispute arms the self-check note; the second within
        REVIEW_WINDOW returns the start_task goal. Run it off the event loop."""
        steps = [s for s in self._steps if now - s.at <= REVIEW_WINDOW]
        latest = user_turns[-1] if user_turns else ""
        if (
            not steps
            or not latest
            or not self.reviewable(now)
            or not self._disputes(last_reply, latest)
            or self._overtaken(now)
        ):
            return None
        if self._reviewed_at is not None and now - self._reviewed_at <= REVIEW_WINDOW:
            goal = brief(
                user_turns,
                steps,
                last_reply,
                "the user said twice that her result is wrong",
                outcome="each reported success, but the user says the result is wrong",
            )
            self._steps, self._failures, self._reviewed_at, self._review_note = (
                [],
                [],
                None,
                "",
            )
            self._last_escalation = now
            return goal
        self._reviewed_at, self._review_note = now, review_note(steps)
        return None

    def claimable(self, now: float) -> bool:
        """Nothing was just handed over, by her or by an escalation (cheap; unbacked() calls Jev)."""
        return (
            now - self._last_escalation >= COOLDOWN
            and now - self._own_task_at >= COOLDOWN
        )

    def unbacked(
        self,
        now: float,
        user_turns: list[str],
        last_reply: str,
        since: float = 0.0,
        work: list[str] | tuple[()] = (),
    ) -> tuple[str | None, dict]:
        """(the start_task goal, Jev's probabilities) when her reply tells the
        user something is being done that no tool did. The caller has
        established that no tool that acts ran since the user's latest words
        (`since`); the calls that only read are listed in the brief. `work`
        is what was already done or set up (calls of the last minutes,
        scheduled jobs, open tasks of any conversation): a request restated,
        or her status talk about one of them, is not an empty claim. Run it
        off the event loop."""
        latest = user_turns[-1] if user_turns else ""
        if not latest or not last_reply or not self.claimable(now):
            return None, {}
        claimed, evidence = self._unbacked(last_reply, latest)
        if not claimed:
            return None, evidence
        if work and self._already(latest, last_reply, list(work)):
            return None, {**evidence, "already": True}
        if self._overtaken(now):
            return None, evidence
        goal = brief(
            user_turns,
            [s for s in self._steps if s.at >= since],
            last_reply,
            "she told the user it was being done, but no tool that does it ran",
            outcome="none of which carried it out",
        )
        self._failures = []
        self._last_escalation = now
        return goal, evidence

    def take_review_note(self, now: float) -> str:
        """The pending self-check, once, for the tool result she reads next."""
        note, self._review_note = self._review_note, ""
        return (
            note
            if note
            and self._reviewed_at is not None
            and now - self._reviewed_at <= REVIEW_NOTE_TTL
            else ""
        )

    def due(self, now: float, user_turns: list[str], last_reply: str) -> str | None:
        """The start_task goal if this is the moment to escalate, else None.
        May call Jev: run it off the event loop."""
        self._failures = [f for f in self._failures if now - f.at <= FAILURE_WINDOW]
        if not self._failures:
            return None
        if now - self._last_escalation < COOLDOWN or now - self._own_task_at < COOLDOWN:
            return None
        latest = user_turns[-1] if user_turns else ""
        reason = None
        capability = next(
            (f for f in reversed(self._failures) if _CAPABILITY_GAP.search(f.message)),
            None,
        )
        if capability is not None:
            reason = f"missing capability: {capability.message[:180]}"
        elif len(self._failures) >= FAILURES_TO_ESCALATE:
            reason = f"{len(self._failures)} attempts failed"
        elif (looped := max(f.times for f in self._failures)) >= SAME_CALL_LOOP:
            reason = f"the same call failed {looped} times"
        elif last_reply or latest:
            gave_up, asks_why = self._judge(last_reply, latest)
            # Her "I can't" after a guard held a call back is about the guard
            # (a confirmation, focus, a refused route), not the failure.
            if self._overtaken(now) or not self._failures:
                return None
            held = self._refused_at >= max(f.at for f in self._failures)
            if gave_up and not held:
                reason = "she told the user she could not do it"
            elif asks_why:
                reason = "the user asked her to find out why it failed"
        if not reason:
            return None
        goal = brief(user_turns, self._failures, last_reply, reason)
        self._failures = []
        self._last_escalation = now
        return goal


def _short(args: dict) -> str:
    text = json.dumps(
        {k: (v[:200] if isinstance(v, str) else v) for k, v in (args or {}).items()},
        ensure_ascii=False,
    )
    return text[:400]


def brief(
    user_turns: list[str],
    failures: list[Failure],
    last_reply: str,
    reason: str,
    outcome: str = "which failed",
) -> str:
    handled = getattr(user_turns, "handled", 0)
    done, asked = list(user_turns[:handled]), list(user_turns[handled:])
    said = "\n".join(f"- {t[-300:]}" for t in asked[-5:]) or "- (nothing transcribed)"
    earlier = "\n".join(f"- {t[-200:]}" for t in done[-3:])
    tried = "\n".join(
        f"- {f.tool}({_short(f.args)}) -> {f.message[:300]}" for f in failures[-6:]
    )
    capability = reason.startswith("missing capability")
    goal = (
        f"Escalated from the voice assistant ({reason}). Finish what the user asked, properly.\n\n"
        + (
            "Earlier in the conversation, before her last action that succeeded. Context only: these were "
            f"already handled, do NOT do them again:\n{earlier}\n\n"
            if earlier
            else ""
        )
        + "What the user said, oldest first. This is speech recognition: words are often misrecognized as words in "
        "other languages, so read it for meaning and use the earlier turns:\n"
        f"{said}\n\n"
        + (
            f"What the voice assistant tried, {outcome}:\n{tried}\n\n"
            if tried
            else "What the voice assistant tried: nothing. No tool was called for this request.\n\n"
        )
        + (
            f"What she last told the user: {last_reply[-300:]}\n\n"
            if last_reply
            else ""
        )
        + "Do the user's actual request end to end with whatever works on this machine: logged-in CLIs (gh is "
        "signed in to GitHub), logs, files, installed tools. Do not repeat the approach that already failed "
        "unless you found and fixed why it failed. If it truly cannot be done, find out exactly why from evidence "
        "and say what would make it possible. Anything public or irreversible (posting, sending, deleting) needs "
        "the user's approval first.\n\n"
        "Use the assistant's installed tools, not hand-made requests: `omarchy-ai-tool list` shows them and "
        "`omarchy-ai-tool run <name> '<json args>'` runs one (the smart-home tool for any device in the house). "
        "Never build API calls by hand with stored credentials or tokens (curl with a key). If an outside service "
        "or device is down or unreachable (an HTTP 5xx, a refused or closed connection, the vault not answering), "
        "report that with the error and stop: an outage is not fixed by code here.\n\n"
        + (
            "CAPABILITY INVARIANT: this accepted task may not be abandoned merely because a tool is missing. First "
            "use the System agent's installed commands and APIs. If Omarchy lacks a reusable capability, route the "
            "implementation to Claude Code or Codex, build and test a narrowly scoped user tool, then run "
            f"`{sys.executable} -m omarchy_ai.cli.tools format`, `propose <dir>`, and `install <name>`. Installation "
            "must wait for the user's approval. After approval, resume this SAME task and use the installed tool to "
            "finish the original goal. A final failure is acceptable only with concrete evidence of an external "
            "blocker that code or a new tool cannot overcome; otherwise remain running or waiting for the specific "
            "approval/input needed."
            if capability
            else "Do exactly what was asked and stop when it is done: a device, a setting or a lookup is one call "
            "with an installed tool, not a project. Do not build or install new tools for it."
        )
    )
    return goal[:3900]


# What she says about a job that was handed over while it runs. Until
# 2026-11 it was "Do not retry it yourself", and when the user then asked her
# to retry she refused; a request to retry now takes the job back
# (gemini_live._take_back).
_YOURS_IF_ASKED = (
    "Do not also do it yourself while it runs; but if the user asks you to retry or to do it yourself, do it: "
    "the task is then stopped for you."
)


def notice(
    task_id: str,
    existing: bool = False,
    proactive: bool = False,
    unbacked: bool = False,
) -> str:
    if unbacked:
        context = "You told the user this was happening, but no tool ran, so nothing happened. "
        doing = (
            "already doing this job was given the request"
            if existing
            else "is doing it now"
        )
    else:
        context = ""
        doing = (
            "is already working on this; the new information was added to it"
            if existing
            else "is now working on this"
        )
    return (
        f"{context}Supervised task {task_id} {doing}. You remain responsible for the user's result. "
        "Say who is helping once if task_status identifies the executor, and that you are following the work. "
        f"{_YOURS_IF_ASKED} Progress, required questions and the verified outcome return to this conversation. "
        "Use task_status to inspect it and task_respond guidance to correct its course. "
        "When it finishes, answer the original request with the actual result and evidence."
    )


def task_update(turn: str) -> str:
    """What the user said after a job was handed over, for the task doing it
    (TaskRuntime.steer). Speech recognition, like the brief's own turns."""
    return (
        f'In the same conversation, after this task started, the user said: "{turn[:1500]}" (speech recognition). '
        "If it takes back, changes or cancels what you were asked, follow it and do not do what it takes back; "
        "if it is about something else, the voice assistant is handling it."
    )
