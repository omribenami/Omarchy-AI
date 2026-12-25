"""Jev switchboard: the final routing decision for every live-model tool call.

Two passes (docs/ADR-0003-jev-switchboard.md):

1. Fast pass (voice/jev_fast.py). As soon as the user stops talking, one Jev
   call runs a clear simple command at once and classifies the request into
   a route (instant, desktop goal, web, whole task, terminal, files, info,
   conversation). That route is the hint below.
2. Accurate pass (here). Gemini (or the phone's Gemini session) generates the
   payload -- the tool call. Before it runs, Jev decides: execute it, send it
   back because it does not match what the user asked, have the model ask
   the user, or reroute it to a better executor (the Task Runtime for a
   multi-step job, the Jev desktop loop for a native desktop goal).

Jev decides the tool, not only yes or no: every non-read review also offers
a short list of other tools that could carry out the request (a shortlist
code builds from the tool catalog), and gets where the request came from
(core/origin.py: the speaker in a room, the phone, this computer). 2026-10-15
19:58: "make it a bit calmer here", said to the speaker, ran the night light
on this computer's screen (execute p=0.9): Jev saw neither where the user
was nor any other tool.

Code owns everything exact: which reroutes a tool may take, their arguments
(the user's own words, never generated text), the thresholds, and when a
reroute is allowed at all (never in the middle of a chain the model already
started). Jev only answers typed questions. If Jev is unreachable the call
runs as before and the log says so; the assistant never stops working
because the Gateway is down.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import logging
import threading
import time

from ..core.jev import Jev, JevError, boolean, choice

log = logging.getLogger("omarchy_ai.voice.switchboard")


def forge_approval(tool: str, args: dict | None) -> bool:
    """Opening a question is safe. Consuming a stage or print approval needs review."""
    if tool != "forge" or not args:
        return False
    return args.get("confirmed") is True and args.get("operation") in (
        "projection",
        "print",
    )


def _writes(tool: str, args: dict | None) -> bool:
    """A call that consumes the user's approval of an outside change (a
    Forge stage or print)."""
    return forge_approval(tool, args)


# No side effects: these may start while Jev is still deciding, and their
# result is dropped if Jev rejects the call.
READ_ONLY = frozenset(
    {
        "task_status",
        "search_os_knowledge",
        "web_search",
        "get_release_notes",
        "list_scheduled_tasks",
        "find_skill",
        "load_skill",
        "list_skills",
        "check_assistant_updates",
        "get_update_status",
        "list_bar_icons",
        "list_files",
        "read_file",
        "read_tile_log",
        "list_windows",
        "list_commands",
        "get_recent_actions",
        "describe_screen",
        "terminal_read",
        "battery_status",
        "list_cast_targets",
        "list_reminders",
        "inspect_browser",
    }
)


def _reads(tool: str, args: dict | None) -> bool:
    """A core read-only tool, or a lookup operation a user tool declares
    (tool.json "read_operations"). 2026-10-08: after a smart-home user tool
    refused "turn off the living room TV" (two devices with that name), her
    three `list` calls to it were rejected as "the user did not ask for
    this" (matches 0.24-0.27), so she never saw the candidates."""
    if tool in READ_ONLY:
        return True
    operation = (args or {}).get("operation")
    if not isinstance(operation, str):
        return False
    try:
        from ..execution import user_tools

        return operation in user_tools.read_operations(tool)
    except ImportError:
        return False


# Code-owned reroutes: tool -> executors it may be handed to, and why.
REROUTES = {
    "start_task": {"terminal_task", "terminal_type", "type_text", "open_terminal"},
    "desktop_task": {"list_commands", "execute_command"},
}
EXECUTORS = {
    "start_task": "supervised specialist engineering beyond the available tools, or a coding agent explicitly "
    "requested by the user; ordinary command sequences and failures stay with the assistant",
    "desktop_task": "hand the request to the Jev desktop loop: a native desktop goal (workspaces, moving "
    "or focusing windows, volume, brightness, theme, bar panels)",
}

REROUTE_P = 0.9  # a reroute replaces the model's plan: only when clear
# Handing a desktop request to the verified desktop loop is low-risk, but
# only with a confident fast pass that agrees (live Jev, 2026-09-24: "move
# this window to workspace 4" via list_commands -> desktop_task at 0.81).
DESKTOP_REROUTE_P = 0.75
REJECT_P = 0.8
BETTER_P = 0.8  # Jev's other tool replaces the model's: only when clear
SHORTLIST = 8  # other tools offered with each review
USER_TOOLS_OFFERED = 3
REJECT_MATCH = 0.3  # ... and only if the call itself does not look right
FITS_MATCH = (
    0.8  # route execute, gap none and this match: no other tool displaces the call
)
HARD_MISMATCH = 0.1  # a call this far from the request never runs
READ_MISMATCH = 0.05  # reads are harmless: reject only obvious nonsense
ASK_P = 0.85
# Jev's own tool choice for the called tool, when the request and the call are
# in different languages: high enough that the tool is clearly right and only
# the translation is in doubt (journal: 0.88-0.99 for real requests; 0.78 for
# a "no, not that calendar" that was rightly sent back).
TRANSLATED_SUPPORT = 0.85
TRANSLATION_P = 0.4  # Jev's literal "same meaning, translated" (real 0.46-0.97, wrong calls <= 0.06)
# browser_task for something the user only wants to know runs as web_search:
# 2026-12-23, 44 Hebrew and English requests (live Jev): 0.93-0.99 for
# questions, 0.02-0.14 for sites to open, use or read.
LOOKUP_P = 0.8
CACHE_SECONDS = 30
TIMEOUT = 1.5  # 651 live reviews to 2026-09-28: p99 0.77s, max 0.91s


@dataclass
class Verdict:
    action: str  # execute | reject | ask | reroute
    tool: str = ""
    args: dict = field(default_factory=dict)
    message: str = ""
    evidence: dict = field(default_factory=dict)
    ms: float = 0.0


@dataclass
class Context:
    request: str  # the user's latest words
    earlier: list[str]  # a few previous user turns
    hint: dict | None  # the fast pass's route for this request
    calls: list[tuple[str, dict]]  # the model's calls since the request
    description: str = ""  # the tool's own description
    failed: dict | None = (
        None  # her last call, when it failed: {"tool", "args", "error"}
    )
    failed_tools: frozenset = (
        frozenset()
    )  # tools that genuinely failed for this job in the last minutes
    origin: dict | None = (
        None  # where the request came from (core/origin.py), None fields dropped
    )
    assistant_said: str = (
        ""  # her reply just before the request ("try it" carries out what she offered)
    )


LOOKUP_QUESTION = (
    "The assistant wants to use its web browser for the user's latest `request` (`call` is what it would do there; "
    "`earlier_user_turns` are context). Does the user only want to be told a publicly available fact or some "
    "information, so that a spoken answer from a web search fully satisfies them? True for scores, news, weather, "
    "opening hours, prices, facts, how-to questions, comparisons and recommendations. False if they want a site, "
    "page, video, map or results opened, shown or read from a page they named or already have open; want something "
    "done on a site (sign in, fill in, order, book, buy, download, post, play); or ask about their own accounts, "
    "orders, mail or devices. The request may be in any language and misheard: judge its meaning."
)


def _may_be_lookup(tool: str, args: dict | None, ctx: Context) -> bool:
    """A new browser_task that web_search could answer: not one that goes on
    with an open page or uploads files, and not after a search was tried."""
    return (
        tool == "browser_task"
        and not (args or {}).get("resume")
        and not (args or {}).get("files")
        and bool(str((args or {}).get("goal") or "").strip())
        and "web_search" not in ctx.failed_tools
        and all(name != "web_search" for name, _ in ctx.calls)
    )


def _options(tool: str, ctx: Context) -> dict:
    options = {
        "execute": "Run the call as it is: it does what the user asked (or is a sensible step toward it, such as "
        "listing, reading or focusing first), with the right target and values.",
        "reject": "Do not run it: it does something the user did not ask for, or has the wrong target, number, "
        "window, text or tool.",
        "ask_user": "Do not run it yet: the request is ambiguous about what to act on, so the user must be asked.",
    }
    started = any(name not in READ_ONLY for name, _ in ctx.calls)
    for executor, tools in REROUTES.items():
        if executor == "start_task" and not (
            ctx.hint
            and ctx.hint.get("route") == "whole_task"
            and ctx.hint.get("p", 0) >= 0.9
        ):
            continue
        if tool in tools and not started:
            options[executor] = EXECUTORS[executor] + " instead of this call."
    return options


# Said in every question that reads `origin`: what "here" means depends on it.
ORIGIN_NOTE = (
    "`origin` says where the request came from (channel, what the user talks to, room) and whether the user is "
    "at this computer. When at_this_computer is false (the voice speaker in a room, or the phone), 'here', 'this "
    "room', 'the lights', 'the atmosphere' mean the place where the user is, not this computer: a call that only "
    "changes this computer's screen (night light, windows, a desktop notification) does not carry it out unless "
    "they named the computer or its screen."
)

# Said in every question that compares the call with the request. Journal
# 2026-10-01..11-24: 97 calls sent back as "Jev checked ..."; 36 of those
# requests were Hebrew or Hindi beside English arguments ("תכבי את התנור" as
# "turn off the oven"; "close the garage door" against the transcript
# "מסגרת דלת של הגראז'"), judged "not asked" with Jev's own tool choice
# backing the very tool. Nothing told Jev the arguments are a translation.
LANGUAGE_NOTE = (
    "The user speaks any language and may switch between them. A spoken `request` is a separate "
    "speech-recognition transcript of the user's audio: it can be misheard, garbled, or even written in the wrong "
    "language or script. The live model hears the audio itself and usually writes the call's text in English, so "
    "when `languages` shows the request and the call in different languages, the call's words are its translation "
    "of what it heard: judge whether they mean what the request means (or what it plausibly was before it was "
    "misheard), never whether the words are the same."
)

# Letters of each script, to state in code (never ask Jev) whether the
# request and the call's text are in different languages.
_SCRIPTS = (
    ("Hebrew", re.compile(r"[֐-׿]")),
    ("Arabic", re.compile(r"[؀-ۿ]")),
    ("Devanagari", re.compile(r"[ऀ-ॿ]")),
    ("Cyrillic", re.compile(r"[Ѐ-ӿ]")),
    ("CJK", re.compile(r"[぀-ヿ一-鿿가-힯]")),
    ("Latin", re.compile(r"[A-Za-z]")),
)


def _script(text: str) -> str:
    """The script most of `text`'s letters are in, or "" when it has none."""
    counts = {name: len(pattern.findall(text or "")) for name, pattern in _SCRIPTS}
    best = max(counts, key=lambda name: counts[name])
    return best if counts[best] else ""


def _call_text(args: dict) -> str:
    """The call's own words: its string arguments, nested ones included."""

    def walk(value):
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            for item in value.values():
                yield from walk(item)
        elif isinstance(value, list):
            for item in value:
                yield from walk(item)

    return " ".join(walk(args or {}))


def languages(args: dict, ctx: Context) -> dict | None:
    """{"request": script, "call": script} when the user's words and the
    call's text are written in different scripts (a translation), else None."""
    said, call = _script(ctx.request), _script(_call_text(args))
    return {"request": said, "call": call} if said and call and said != call else None


def _pool() -> dict[str, dict]:
    """Every tool the model can reach: built-in and the user's own."""
    from ..execution.tools import TOOLS

    pool = {t["name"]: t for t in TOOLS}
    try:
        from ..execution import user_tools

        pool.update({t["name"]: t for t in user_tools.schemas()})
    except Exception:  # noqa: BLE001 -- the shortlist only informs the review
        pass
    return pool


# Executors for a whole kind of job: always worth offering.
ALWAYS_OFFERED = ("start_task", "desktop_task", "browser_task", "run_skill")


def _skills_summary(base: str) -> str:
    """run_skill with the saved procedures by name. 2026-10-15 19:52: "tell
    the kids they have 2 minutes, then lock" went to set_reminder and a
    desktop notification; the saved countdown skill was never among
    Jev's options, since nothing said which skills exist."""
    try:
        from ..core import skills

        listed = skills.index_text(limit=12, width=220)
    except Exception:  # noqa: BLE001 -- the skills only inform the choice
        listed = ""
    return f"{base} Saved skills:\n{listed}"[:1800] if listed.strip() else base


def shortlist(tool: str, args: dict, ctx: Context) -> dict[str, str]:
    """{tool: one-line description}: the called tool, the tools whose words
    match the request (catalog keyword rank over the request, the call's text
    arguments and this turn's use_tool requests), the user's own tools (their
    house, their services: what 'the lights' usually means) and the
    whole-job executors. Code chooses the candidates; Jev chooses among them."""
    from ..execution import catalog

    pool = _pool()
    try:
        from ..execution import user_tools

        added = {t["name"] for t in user_tools.schemas()}
    except Exception:  # noqa: BLE001
        added = set()
    words = " ".join(
        [
            ctx.request,
            *ctx.earlier[-1:],
            *(v for v in (args or {}).values() if isinstance(v, str)),
            *(str(a.get("request") or "") for _, a in ctx.calls),
        ]
    )
    matched = [t["name"] for t in catalog._keyword_rank(words, pool, matched_only=True)]
    ranked = [t["name"] for t in catalog._keyword_rank(words, pool)]
    names = [tool] if tool in pool else []
    names += [n for n in ranked if n in added][:USER_TOOLS_OFFERED]
    names += [n for n in ALWAYS_OFFERED if n in pool]
    names += matched
    picked = list(dict.fromkeys(names))[: SHORTLIST + 1]
    if tool not in picked:
        picked = [tool, *picked[:SHORTLIST]]
    offered = {
        n: (catalog._summary(pool[n]) if n in pool else ctx.description[:180] or n)
        for n in picked
    }
    if "run_skill" in offered:
        offered["run_skill"] = _skills_summary(offered["run_skill"])
    return offered


def questions(
    tool: str, ctx: Context, args: dict | None = None, offered: dict | None = None
) -> dict:
    writes = _writes(tool, args)
    result = {
        "route": choice(
            "The live model wants to make `call` for the user's latest `request` (earlier turns and the calls it "
            "already made this turn are context). Decide where this goes. "
            + ORIGIN_NOTE
            + " "
            + LANGUAGE_NOTE
            + " Relaying or typing text the user "
            "dictated into a terminal or to a coding agent (Claude Code, Codex) is exactly what they asked: "
            "execute it. A request that is cut off mid-sentence, or the user describing or explaining how "
            "something works, asks for nothing: reject a call that acts on it. The request is speech recognition "
            "output and often garbled: read it with the earlier turns. A short request that only makes sense as "
            "a follow-up (e.g. 'No ssh to it' right after 'So you run it', really 'Now ssh to it') asks for that "
            "follow-up; do not reject on a misheard word. A short reply such as 'try it', 'yes' or 'do it' asks "
            "for what the assistant proposed in `assistant_said_before_request`. If `failed_just_before` is given, the model's "
            "previous call failed with that error and the user is still waiting for that job: a call that looks "
            "up what is needed to recover, or does the same job on the right target, is a sensible step, even "
            "when the latest request is only a short reply such as 'it is clear enough' or 'the first one'.",
            _options(tool, ctx),
        ),
        "matches": boolean(
            "Does `call` carry out what the user's latest `request` asks, or a sensible step toward it, with the "
            "right target and values (numbers, names, text), in the place the user means (`origin`)? Read the "
            "request as the user meant it given the earlier turns, not its misheard words. "
            + LANGUAGE_NOTE
        ),
        "gap": choice(
            "If `call` does not fit the request, what is wrong with it? A call in another language than the "
            "request (`languages`) that says the same thing fits.",
            {
                "none": "Nothing, it fits.",
                "values": "Wrong number, name, window, path or text.",
                "tool": "The wrong kind of action for this request.",
                "not_asked": "The user did not ask for this (not: the user asked for it in another language).",
                "ambiguous": "The request does not say clearly what to act on.",
            },
        ),
    }
    if args is not None and languages(args, ctx):
        # One literal judgment (TypeSafe's guidance): only asked when code
        # sees two languages, and read by decide() only then.
        result["translation"] = boolean(
            "`request` is the user's words in one language, possibly misheard (a word can come out as a "
            "similar-sounding one); the text in `call`'s args is the live model's rendering of the same speech in "
            "another language (`languages`). Does that text say what the request says (or what it plausibly said "
            "before it was misheard), translated? Judge the meaning, not the exact words."
        )
    if _may_be_lookup(tool, args, ctx):
        result["lookup"] = boolean(LOOKUP_QUESTION)
    if offered and len(offered) > 1:
        result["better_tool"] = choice(
            "The user's latest `request` must be carried out where and for whom they meant (see `origin`: they "
            "may not be at this computer, and a request about other people or another room must reach them there). "
            "Which one of these tools does that best? Judge from the request itself, not from how `call` worded it.",
            offered,
        )
    if forge_approval(tool, args):
        result["confirmed"] = boolean(
            "Did the latest user turn approve this exact single Forge action, either as a yes after the "
            'assistant asked about it or by directly asking for this very step themselves ("slice it with '
            'supports", "show only the mount on the plate")? Check assistant_said_before_request and the '
            "step and pending_projector_step.options when present. Hebrew תתחילי אותו מחדש עם תמיכות "
            "in a slicing conversation asks for a fresh slice with supports, never a physical print. "
            "Plate displays only the primary. "
            "Sliced generates and displays toolpaths. Live only displays a matching running job. "
            "For print require explicit permission to heat and print with a clear bed. Permission to "
            "view or slice never authorizes printing. Reject an earlier approval, an unrelated yes, "
            "a correction, a refusal or an unclear answer."
        )
    elif writes:
        result["confirmed"] = boolean(
            "Did the user explicitly instruct or approve this exact external change? A direct command such as "
            "'send this email to X' is approval; a later clear yes after a read-back is also approval. Merely "
            "asking to write, compose, prepare, or draft an email is NOT approval to send it. Check recipient, "
            "subject/body, service target, and values against latest request plus earlier user turns. A refusal, "
            "correction not yet incorporated, ambiguity, or unrelated answer is false."
        )
    return result


def state(tool: str, args: dict, ctx: Context) -> dict:
    result: dict = {
        "request": ctx.request[-600:],
        "earlier_user_turns": [t[-200:] for t in ctx.earlier[-3:]],
        **(
            {"assistant_said_before_request": ctx.assistant_said[-300:]}
            if ctx.assistant_said
            else {}
        ),
        "fast_pass_route": ctx.hint,
        **({"origin": ctx.origin} if ctx.origin else {}),
        **({"languages": scripts} if (scripts := languages(args, ctx)) else {}),
        "calls_this_turn": [{"tool": n, "args": _short(a)} for n, a in ctx.calls[-6:]],
        "call": {
            "tool": tool,
            "args": _short(args, 2_000 if _writes(tool, args) else 300),
            "what_it_does": ctx.description[:240],
        },
    }
    if tool == "forge":
        from ..execution.forge_references import projection_context

        if args.get("operation") == "projection" and (
            pending := projection_context(args)
        ):
            result["pending_projector_step"] = pending
        result["call"]["what_it_does"] = {
            "playground": "Preview or position reference models together in a virtual assembly. שלט can mean a game controller.",
            "viewer": "Zoom or rotate the 3D view on an open screen without moving the printer.",
            "slice": "Generate a toolpath preview. Supports are a setting, תמיכות in Hebrew.",
            "projection": "Preview a stage. Repeating sliced with supports generates a new toolpath with תמיכות.",
        }.get(str(args.get("operation")), ctx.description[:240])
    if ctx.failed:
        result["failed_just_before"] = {
            "tool": ctx.failed.get("tool"),
            "args": _short(ctx.failed.get("args") or {}, 120),
            "error": str(ctx.failed.get("error") or "")[:300],
        }
    return result


def _short(args: dict, limit: int = 300) -> dict:
    return {
        k: (v[:limit] if isinstance(v, str) else v) for k, v in (args or {}).items()
    }


def _undoable(tool: str) -> bool:
    """Not an irreversible effect (execution/tools.py effect classes)."""
    try:
        from ..execution.tools import IRREVERSIBLE, effect_class

        return effect_class(tool) != IRREVERSIBLE
    except ImportError:
        return False


def _hint_allows(executor: str, hint: dict | None) -> bool:
    """A reroute must not contradict a confident fast-pass route."""
    if not hint or hint.get("p", 0) < 0.8:
        return True
    # "terminal" means typing or relaying into a terminal: never a Task Runtime job.
    wanted = {
        "start_task": {"whole_task"},
        "desktop_task": {"desktop_goal", "instant"},
    }[executor]
    return hint.get("route") in wanted


def decide(answers: dict, tool: str, args: dict, ctx: Context) -> Verdict:
    """Code-owned policy over Jev's answers."""
    route, p = answers["route"]["choice"], answers["route"]["p"]
    match, gap = answers["matches"]["p"], answers["gap"]["choice"]
    evidence = {
        "route": route,
        "p": round(p, 2),
        "matches": round(match, 2),
        "gap": gap,
    }
    if _writes(tool, args):
        confirmed = answers.get("confirmed", {}).get("p", 0)
        evidence["confirmed"] = round(confirmed, 2)
        # A projection only changes what the projector shows: a clear "yes"
        # scored 0.73 and was refused in a loop (phone, 2026-12-13 00:55).
        # Printing heats the printer and keeps the strict bar.
        bar = (
            0.6
            if forge_approval(tool, args) and args.get("operation") == "projection"
            else 0.8
        )
        if confirmed < bar:
            return Verdict(
                "reject",
                evidence=evidence,
                message="Forge stayed at the current stage. Ask for approval of this step only.",
            )
    lookup = (answers.get("lookup") or {}).get("p", 0.0)
    if _may_be_lookup(tool, args, ctx) and "lookup" in answers:
        evidence["lookup"] = round(lookup, 2)
        if lookup >= LOOKUP_P:
            # Her goal holds what the request leaves out (which team, which
            # city); the user's own words keep it from drifting.
            return Verdict(
                "reroute",
                "web_search",
                {
                    "query": f"{str(args['goal']).strip()} (asked: {ctx.request.strip()[-200:]})"
                },
                evidence=evidence,
                message="Answered with web_search instead of the browser: tell the user this answer.",
            )
    confident_hint = bool(ctx.hint and ctx.hint.get("p", 0) >= 0.8)
    bar = DESKTOP_REROUTE_P if route == "desktop_task" and confident_hint else REROUTE_P
    if (
        route in REROUTES
        and route in _options(tool, ctx)
        and p >= bar
        and _hint_allows(route, ctx.hint)
    ):
        goal = ctx.request.strip()
        rerouted: dict = {"goal": goal}
        if route == "start_task":
            from ..runtime.service import named_agent

            agent, unsandboxed = named_agent(goal)
            if agent:
                rerouted.update(agent=agent, unsandboxed=unsandboxed)
        return Verdict(
            "reroute",
            route,
            rerouted,
            evidence=evidence,
            message=f"Jev routed this request to {route} instead of {tool}.",
        )
    if route == "ask_user" and p >= ASK_P:
        return Verdict(
            "ask",
            evidence=evidence,
            message=(
                f"Not run: Jev judged the request {ctx.request[-200:]!r} ambiguous about what {tool} should act on. "
                "Ask the user one short question, then act."
            ),
        )
    reads = _reads(tool, args)
    floor = READ_MISMATCH if reads else HARD_MISMATCH
    # Another route after a failure is recovery, not a misfit: 2026-10-20
    # 01:41-01:43 browser_task kept failing on a chat page, and each
    # browser_control, focus_window and type_text she tried instead was
    # sent back with "the tool for this is browser_task". Then only wrong
    # values and calls far from the request are stopped.
    recovering = bool(ctx.failed_tools) and tool not in ctx.failed_tools
    if recovering:
        evidence["recovering_from"] = sorted(ctx.failed_tools)
    why = {
        "values": "the target or values are wrong",
        "tool": "it is the wrong kind of action",
        "not_asked": "the user did not ask for this",
        "ambiguous": "the request is ambiguous",
    }.get(gap, "it does not fit")
    # A call that does not fit: Jev thinks it more likely wrong than right
    # (matches < 0.5) AND names it the wrong kind of action or one nobody
    # asked for. Two of Jev's own answers agreeing, not one more threshold.
    # Reads stay lenient: a lookup is how a follow-up starts (2026-10-08).
    misfit = not reads and match < 0.5 and gap in ("tool", "not_asked")
    better = answers.get("better_tool") or {}
    if better:
        evidence.update(
            better=better.get("choice"), better_p=round(better.get("p", 0), 2)
        )
    # How much Jev's own tool choice backs the called tool. 2026-10-15 replays
    # (live Jev): "tell the kids they have 2 minutes, then lock" as
    # set_reminder got matches 0.6 but run_skill 0.93 / set_reminder 0.03;
    # "make it calmer here" said to the speaker as nightlight_toggle got route
    # reject 0.95, matches 0.72 and only 0.22 for the night light. matches
    # reads the call's own wording; the choice weighs it against the others.
    support = (better.get("probabilities") or {}).get(tool, 1.0) if better else 1.0
    if better:
        evidence["call_support"] = round(support, 2)
    # 2026-11-20 18:57: "תכבי את התנור" ("turn off the oven") as home_assistant
    # ask "turn off the oven" got matches 0.44, gap not_asked, route reject 0.68,
    # while Jev's own tool choice was home_assistant (0.65): the doubt was the
    # translation, not the call. A near coin-flip "not asked" that Jev's tool
    # choice contradicts is not a misfit; wrong values still are.
    if (
        misfit
        and gap == "not_asked"
        and match >= 0.4
        and p < REJECT_P
        and better.get("choice") == tool
        and support >= 0.6
    ):
        misfit = False
        evidence["backed_by_choice"] = True
    # The request and the call in different languages (code says so): Jev's
    # "matches" then mostly measures the translation, and is low for real
    # requests. Replayed 2026-11-24 (live Jev): "תכבי את התנור" as "turn off
    # the oven" matches 0.15 route reject 0.86 even with LANGUAGE_NOTE, but the
    # literal `translation` question 0.46 (wrong calls 0.01-0.06). 2026-10-16
    # 19:19 "close the garage door" against a garbled transcript of it was
    # sent back seven times (matches 0.16-0.26, home_assistant chosen at
    # 0.88-0.99). The call runs when Jev's own tool choice backs the tool and
    # either the translation holds or, for a call that can be undone, the
    # choice is clear and the reject route unsure. Wrong values, the wrong
    # kind of action and an ambiguous request are still sent back.
    if (translated := bool(languages(args, ctx))) and not reads:
        same = (answers.get("translation") or {}).get("p", 0.0)
        evidence.update(languages_differ=True, translation=round(same, 2))
        if (
            gap in ("none", "not_asked")
            and better.get("choice") == tool
            and match >= floor
            and (
                (same >= TRANSLATION_P and support >= 0.6)
                or (support >= TRANSLATED_SUPPORT and p < REJECT_P and _undoable(tool))
            )
        ):
            evidence["translated_call"] = True
            return Verdict("execute", tool, dict(args or {}), evidence=evidence)
    # A call Jev itself finds right on every count stays: 2026-10-29 20:04
    # "lock that computer" as a smart-home script call (route execute 0.93,
    # matches 0.87, gap none) was displaced by a saved countdown
    # skill, which ran 73 minutes and failed.
    fits = route == "execute" and match >= FITS_MATCH and gap == "none"
    displaced = (
        not reads
        and not fits
        and better.get("choice") not in (None, tool)
        and better.get("p", 0) >= BETTER_P
        and support < 0.2
    )
    doubted = (
        not reads
        and better
        and route == "reject"
        and p >= REJECT_P
        and support < 0.3
        and not recovering
    )
    if doubted and not displaced:
        ranked = sorted(
            (better.get("probabilities") or {}).items(), key=lambda kv: -kv[1]
        )
        likely = ", ".join([n for n, _ in ranked if n != tool][:2])
        where = ""
        if ctx.origin and ctx.origin.get("at_this_computer") is False:
            where = f" The user is talking through {ctx.origin.get('talking_to') or ctx.origin.get('channel')}, not at this computer."
        return Verdict(
            "reject",
            evidence=evidence,
            message=(
                f"Not run: Jev judged {tool} wrong for the user's request {ctx.request[-200:]!r}.{where} "
                f"More likely: {likely}. Make the right call for what and where the user meant, or ask them."
            ),
        )
    if (
        (misfit or displaced)
        and better.get("choice") not in (None, tool)
        and better.get("p", 0) >= BETTER_P
        and not recovering
    ):
        other = better["choice"]
        from ..execution import catalog

        direct = other in catalog.CORE
        where = ""
        if ctx.origin and ctx.origin.get("at_this_computer") is False:
            where = f" The user is talking through {ctx.origin.get('talking_to') or ctx.origin.get('channel')}, not at this computer."
        how = (
            f"call {other}"
            if direct
            else f"call {other} (through use_tool with name='{other}' if it is not declared to you)"
        )
        # tool_routing "retrieval": the session may run `other` itself
        # (voice/gemini_live.py _replace) instead of sending this back.
        evidence["replace_with"] = other
        return Verdict(
            "reject",
            evidence=evidence,
            message=(
                f"Not run: Jev checked {tool} against the user's request {ctx.request[-200:]!r}: {why}.{where} "
                f"The tool for this is {other}. Instead, {how} with arguments for what the user asked."
            ),
        )
    # 2026-10-15 20:48:02: hide_window_labels with route=reject p=0.72,
    # matches=0.16, gap=not_asked ran, because p was under REJECT_P. When the
    # route's own top choice is reject and the call is a misfit, three answers
    # agree: it does not run.
    if (
        match < floor
        or (recovering and gap == "values" and match < REJECT_MATCH)
        or (
            not recovering
            and (
                (misfit and route == "reject")
                or (
                    not reads
                    and route == "reject"
                    and p >= REJECT_P
                    and match < REJECT_MATCH
                )
            )
        )
    ):
        return Verdict(
            "reject",
            evidence=evidence,
            message=(
                f"Not run: Jev checked {tool} {json.dumps(_short(args), ensure_ascii=False)[:200]} against the user's "
                f"request {ctx.request[-200:]!r} and {why}. Re-read the request and make the right call, or ask."
            ),
        )
    return Verdict("execute", tool, dict(args or {}), evidence=evidence)


def _missing_agent(tool: str, args: dict, ctx: Context) -> Verdict | None:
    """Code-owned: the user named a coding agent, the task must use it.
    2026-09-27 15:45: "open codex --yolo and ask him as follows: ..." became
    start_task without Codex (Jev voted reject p=0.84 but matches 0.32 passed
    the 0.30 bar); the job ran on qwen, then grok."""
    if tool != "start_task" or (args or {}).get("agent"):
        return None
    from ..runtime.service import named_agent

    said = " ".join([*ctx.earlier[-1:], ctx.request])
    agent, unsandboxed = named_agent(said)
    if not agent:
        return None
    return Verdict(
        "reject",
        evidence={"missing_agent": agent},
        message=(
            f"Not run: the user asked for {agent} by name. Call start_task again with agent='{agent}'"
            + (
                ", unsandboxed=true (they asked for it without its sandbox)"
                if unsandboxed
                else ""
            )
            + ", the directory they named as workspace (absolute path), and their full request as the goal."
        ),
    )


def _relays_to_task(tool: str, args: dict) -> bool:
    args = args or {}
    return (
        tool == "task_respond"
        and "approve" not in args
        and not args.get("cancel")
        and bool(args.get("answer") or args.get("guidance"))
    )


# What users call a single key, in English and Hebrew. 2026-11-05 23:06:
# "תעשי רווח" ("make a space") in Claude Code was rejected four times as
# press_key space / type_text " ": Jev read רווח as "profit".
_KEY_WORDS = {
    "space": ("space", "רווח"),
    "return": ("enter", "return", "אנטר"),
    "down": ("down", "למטה"),
    "up": ("up", "למעלה"),
    "left": ("left", "שמאלה"),
    "right": ("right", "ימינה"),
    "tab": ("tab", "טאב"),
    "escape": ("escape", "esc", "אסקייפ"),
}


def _names_the_key(tool: str, args: dict, request: str) -> bool:
    """One plain key (no modifiers), or a typed space, that the user's latest
    words name: an instant keystroke they asked for, nothing for Jev to judge."""
    args = args or {}
    if tool == "press_key" and not args.get("modifiers"):
        key = str(args.get("key") or "").lower()
        key = {"enter": "return", "kp_enter": "return", "esc": "escape"}.get(key, key)
    elif tool == "type_text" and args.get("text") == " ":
        key = "space"
    else:
        return False
    said = request.lower()
    return any(
        re.search(rf"(?<!\w)(?:[והבלמשכ]-?)?{re.escape(w)}(?!\w)", said)
        for w in _KEY_WORDS.get(key, ())
    )


class Switchboard:
    def __init__(self, jev: Jev | None = None):
        self._jev = jev
        self._cache: dict[str, tuple[float, Verdict]] = {}
        self._lock = threading.Lock()

    def review(self, tool: str, args: dict, ctx: Context) -> Verdict:
        key = json.dumps(
            [
                tool,
                args,
                ctx.request,
                ctx.failed,
                ctx.origin,
                ctx.assistant_said if forge_approval(tool, args) else None,
            ],
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        )
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached and now - cached[0] < CACHE_SECONDS:
                return cached[1]
        started = time.monotonic()
        if not ctx.request.strip():
            if _writes(tool, args):
                verdict = Verdict(
                    "reject",
                    evidence={"confirmation": "no user request"},
                    message=(
                        f"{tool} action not run: there is no current user confirmation for this external change."
                    ),
                )
            else:
                verdict = Verdict(
                    "execute",
                    tool,
                    dict(args or {}),
                    evidence={"skipped": "no user request"},
                )
        elif (missing := _missing_agent(tool, args, ctx)) is not None:
            verdict = missing
        elif _names_the_key(tool, args, ctx.request):
            verdict = Verdict(
                "execute",
                tool,
                dict(args or {}),
                evidence={"skipped": "the user named the key"},
            )
        elif _relays_to_task(tool, args):
            # 2026-09-27 19:33: "I want you to do it. SSH to it yourself" relayed
            # verbatim as a task answer was rejected (matches 0.07: Jev saw
            # "send a message", not "SSH"), and she told the user she couldn't.
            # A relay is harmless: what the task then does passes its own
            # permission checks. Approve/deny stays reviewed.
            verdict = Verdict(
                "execute",
                tool,
                dict(args or {}),
                evidence={"skipped": "relays the user's words to a task"},
            )
        else:
            try:
                # Reads are never replaced by another tool, and a write's
                # question is its confirmation: neither gets a shortlist.
                offered = None
                if not (_reads(tool, args) or _writes(tool, args)):
                    try:
                        offered = shortlist(tool, args, ctx)
                    except Exception as exc:  # noqa: BLE001 -- the review still runs without it
                        log.warning("Switchboard shortlist failed: %s", str(exc)[:160])
                answers = (self._jev or Jev()).ask(
                    state(tool, args, ctx),
                    questions(tool, ctx, args, offered),
                    timeout=TIMEOUT,
                    retries=0,
                    fail_fast=True,
                )
                verdict = decide(answers, tool, args, ctx)
            except (JevError, KeyError) as exc:
                if _writes(tool, args):
                    log.warning(
                        "Switchboard unavailable, refusing %s: %s", tool, str(exc)[:160]
                    )
                    verdict = Verdict(
                        "reject",
                        evidence={"unavailable": str(exc)[:120]},
                        message=(
                            f"{tool} action not run: confirmation could not be verified because Jev is unavailable."
                        ),
                    )
                else:
                    log.warning(
                        "Switchboard unavailable, running %s unreviewed: %s",
                        tool,
                        str(exc)[:160],
                    )
                    verdict = Verdict(
                        "execute",
                        tool,
                        dict(args or {}),
                        evidence={"unavailable": str(exc)[:120]},
                    )
        verdict.ms = (time.monotonic() - started) * 1000
        with self._lock:
            self._cache = {
                k: v for k, v in self._cache.items() if now - v[0] < CACHE_SECONDS
            }
            self._cache[key] = (now, verdict)
        return verdict
