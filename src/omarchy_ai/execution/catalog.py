"""The tool catalog: Jev picks the tool, the live model fills its arguments.

Journals 2026-09-24..26: ~800 live tool calls from 89 declared tools (50k
characters of schema on every connect). Some 20 tools made over 95% of the
calls, and start_task -- the one route that could have filed the Omarchy
issue -- was called once. The live model is fast at words and poor at
choosing among a hundred tools; Jev (TypeSafe) is a fast, calibrated
chooser that never generates text. So:

- The live model is declared only CORE (what it uses constantly) plus
  `use_tool`. Everything else, and every tool the user approves later
  (execution/user_tools.py), is in the catalog.
- use_tool(request) -> one Jev choice over the whole catalog. A pick that
  needs no arguments runs at once; otherwise its parameters go back and the
  model calls use_tool again with name and args (a known name skips Jev).
- The catalog is read fresh on every call, so a tool approved mid-conversation
  is usable in that same conversation, with no restart.

Code owns thresholds, validation and the fallback: if Jev is unreachable the
best keyword matches are returned for the model to choose from.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import re
import time

from .tools import TOOLS, _tool

log = logging.getLogger(__name__)

# Declared to the live model directly: the tools it actually uses turn to turn
# (journal counts above), the ones _run_call handles itself, and the routes
# the prompt tells it to take by default.
CORE = frozenset(
    {
        "say_aloud",
        "type_text",
        "press_key",
        "read_tile_log",
        "list_windows",
        "focus_window",
        "describe_screen",
        "list_files",
        "read_file",
        "terminal_task",
        "terminal_read",
        "workspace_switch",
        "browser_task",
        "web_search",
        "desktop_task",
        "start_task",
        "task_status",
        "task_respond",
        "show_window_labels",
        "run_mission",
        "composio",
        "connect_composio",
    }
)
# In the catalog since 2026-10-11, to keep their declarations out of every
# session's prompt: close_window, hide_window_labels and get_recent_actions
# take no argument or one Jev can pick (the session still answers
# get_recent_actions itself: voice/gemini_live.py _run_call). workspace_switch
# stays declared: without it the model sent "switch to workspace 3" to
# desktop_task, the slow background loop (probes that day, 2 of 2).

# Config context_trims "rare_tools": declared tools with no call in the 30 days
# to 2026-12-14 (journal) whose arguments the filler can build from a request,
# moved behind use_tool. Not run_mission or remember_voice (the session runs
# them by their call name), not composio (an email body is content, _NO_FILL).
RARE = frozenset({"show_window_labels", "connect_composio"})


TRIMS = frozenset(
    {
        "archive_summaries",
        "merged_routing",
        "rare_tools",
        "ha_on_demand",
        "short_tools",
        "domain_notes",
    }
)


def trims(config) -> frozenset:
    """The config's known context_trims (an unknown name is ignored)."""
    return (
        frozenset(str(t) for t in (getattr(config, "context_trims", None) or ()))
        & TRIMS
    )


def core(trims=()) -> frozenset:
    """The declared tools under the config's context_trims."""
    return CORE - RARE if "rare_tools" in (trims or ()) else CORE


# context_trims "short_tools": what a declaration says about how the harness
# is built, which the live model needs no part of (Gateway tokenizer:
# browser_task 596 -> see tests/test_context_trims.py).
_SHORTER = {
    "browser_task": (
        " Uses one persistent owned Chromium tab with the installed browser-use/jev-ultrafast Agent, "
        "typesafe-ai/jev policy model, structured live DOM, fresh-target checks and bounded execution.",
        "",
    ),
}
_COMPAT_FIELDS = ("unsandboxed",)  # start_task, task_respond: ignored by the runtime


def shortened(tool: dict) -> dict:
    """`tool` without implementation notes and compatibility-only fields."""
    tool = dict(tool)
    cut = _SHORTER.get(tool["name"])
    if cut and cut[0] in tool.get("description", ""):
        tool["description"] = tool["description"].replace(*cut)
    for key in ("parameters", "parameters_json_schema"):
        schema = tool.get(key)
        if isinstance(schema, dict) and any(
            f in (schema.get("properties") or {}) for f in _COMPAT_FIELDS
        ):
            props = {
                k: v for k, v in schema["properties"].items() if k not in _COMPAT_FIELDS
            }
            tool[key] = {
                **schema,
                "properties": props,
                "required": [
                    r for r in schema.get("required", []) if r not in _COMPAT_FIELDS
                ],
            }
    return tool


PICK_P = 0.6  # below this Jev's pick is offered, not run
CANDIDATES = 3
TIMEOUT = 3.0
_DESCRIPTION_CHARS = 1000
_NONE = "none"

USE_TOOL = _tool(
    "use_tool",
    "Your other tools (casting, reminders, bar panels, brightness, media, Bluetooth, night light, themes and "
    "Omarchy commands, skills, schedules, updates, GitHub issues, screenshots, browser tabs, files, sudo "
    "and tools the user added) are in a catalog. Say what to do in `request` and Jev picks the right tool at "
    "once: one that needs nothing more runs immediately; otherwise you get its parameters and call use_tool "
    "again with `name` and `args`. If you already know the tool's name (e.g. one named in your instructions), "
    "pass `name` and `args` directly.",
    {
        "type": "object",
        "properties": {
            "request": {
                "type": "string",
                "description": "What to do, resolved and specific (English is fine).",
            },
            "name": {
                "type": "string",
                "description": "Exact catalog tool name, when known.",
            },
            "args": {"type": "object", "description": "That tool's arguments."},
        },
    },
)

# tool_routing "retrieval": the model never needs a catalog name.
USE_TOOL_REQUEST = _tool(
    "use_tool",
    "Everything you have no direct tool for (casting, reminders, bar panels, brightness, media, Bluetooth, night "
    "light, themes and Omarchy commands, smart home, skills, schedules, updates, GitHub issues, screenshots, "
    "browser tabs, files, sudo, email and services, the 3D printer, and tools the user added) is reached here. "
    "Put what the user wants in `request`: the action and every detail they gave (which thing, which value, "
    "where), resolved from the conversation, in plain words. Jev picks the tool and fills it; you do not need "
    "tool names. If the result asks for something only the user knows, ask them.",
    {
        "type": "object",
        "properties": {
            "request": {
                "type": "string",
                "description": "What to do, in English whatever language the user spoke, resolved and specific: "
                "keep every name, number, negation and condition exactly as the user said it. One action per "
                "call: for 'X and then Y', call use_tool for X, then again for Y.",
            },
            "name": {
                "type": "string",
                "description": "Only when a result gave you an exact tool name to use.",
            },
            "args": {
                "type": "object",
                "description": "That tool's arguments, when a result listed them.",
            },
        },
        "required": ["request"],
    },
)

# "hybrid": the legacy prompt and use_tool (a call naming its tool runs at once,
# with the arguments the live model gave), and a call with only a request goes to
# the retrieval shortlist. Replay 2026-12-15: a named call skips Jev and the filler,
# while full retrieval sends every catalog call through them (+~1.4 s median).
ROUTINGS = ("legacy", "retrieval", "hybrid")
SHORTLISTED = ("retrieval", "hybrid")  # a request-only call goes to _retrieval_pick


def routing(config) -> str:
    """config.tool_routing, "legacy" for anything unknown."""
    mode = str(getattr(config, "tool_routing", "legacy") or "legacy").strip().lower()
    return mode if mode in ROUTINGS else "legacy"


def catalog(trims=()) -> dict[str, dict]:
    declared_names = core(trims)
    tools = [t for t in TOOLS if t["name"] not in declared_names]
    try:
        from . import user_tools

        tools += user_tools.schemas()
    except ImportError:
        pass
    return {t["name"]: t for t in tools}


def signatures(trims=()) -> str:
    """name(param*, param) per catalog tool, * = required: enough for the live
    model to fill args in one call when it already knows the tool.

    Tools the user added also carry their description: the instructions cover
    the built-in ones, not these. Journal 2026-09-29 18:58: seeing only a
    smart-home user tool's bare signature, the model asked it to "list all
    devices to find" the one the user named, twice (each ran as a command and
    switched on the wrong device), and needed four calls for one command."""

    def sig(t):
        schema = t.get("parameters") or {}
        required = set(schema.get("required") or [])
        return f"{t['name']}({', '.join(k + ('*' if k in required else '') for k in schema.get('properties') or {})})"

    try:
        from . import user_tools

        added = {t["name"] for t in user_tools.schemas()}
    except ImportError:
        added = set()
    tools = catalog(trims).values()
    return ", ".join(sig(t) for t in tools if t["name"] not in added) + "".join(
        f"\n- {sig(t)}: {t['description']}" for t in tools if t["name"] in added
    )


def declared(mode: str = "legacy", trims=()) -> list[dict]:
    """The live model's function list when the picker is on."""
    names = core(trims)
    short = "short_tools" in (trims or ())
    return [shortened(t) if short else t for t in TOOLS if t["name"] in names] + [
        USE_TOOL_REQUEST if mode == "retrieval" else USE_TOOL
    ]


# The prompt's catalog paragraph under tool_routing "retrieval": no
# signatures (execution/tool_index.py finds the tool from the request).
RETRIEVAL_PROMPT = (
    "TOOL CATALOG: only your most used tools are declared directly. Everything else is reached with use_tool: "
    "put what the user wants in `request`, resolved and with every detail they gave, and Jev picks the tool. "
    "You do not need tool names. Never tell the user you lack a tool before asking use_tool."
)
_PURPOSE_CHARS = 110


def capabilities(trims=()) -> str:
    """What use_tool reaches, as names, so the model knows it exists: the
    built-in tools by name, the user's own tools by name and first sentence
    (no instructions describe those). A/B 2026-12-14: with no list at all,
    "show the Pikachu model on the tablet" became list_files("~"), because
    nothing told the model a 3D-printing tool (a user tool) exists."""
    try:
        from . import user_tools

        added = {t["name"] for t in user_tools.schemas()}
    except ImportError:
        added = set()
    tools = catalog(trims).values()

    def purpose(t):
        first = re.split(
            r"(?<=[.!?])\s",
            " ".join(str(t.get("description") or "").split()),
            maxsplit=1,
        )[0]
        return first[:_PURPOSE_CHARS]

    built_in = ", ".join(t["name"] for t in tools if t["name"] not in added)
    own = "".join(f"\n- {t['name']}: {purpose(t)}" for t in tools if t["name"] in added)
    return f"{RETRIEVAL_PROMPT} Reachable this way: {built_in}." + (
        f" The user's own tools:{own}" if own else ""
    )


@dataclass
class Resolution:
    run: bool  # True: run `tool` with `args` now
    tool: str = ""
    args: dict = field(default_factory=dict)
    message: str = ""  # when not run: what the model gets back
    picked: bool = (
        False  # Jev chose it (the switchboard would ask the same question again)
    )
    evidence: dict = field(default_factory=dict)


def _summary(tool: dict) -> str:
    text = " ".join(tool["description"].split())
    # Later sentences often name independent capabilities (e.g. Forge displays).
    # Dropping them makes the picker choose generic casting for a model viewer.
    return text[:_DESCRIPTION_CHARS]


def _problems(tool: dict, args: dict) -> list[str]:
    schema = tool.get("parameters") or {}
    props = schema.get("properties") or {}
    missing = [k for k in schema.get("required") or [] if k not in args]
    unknown = [k for k in args if props and k not in props]
    return ([f"missing {', '.join(missing)}"] if missing else []) + (
        [f"unknown {', '.join(unknown)}"] if unknown else []
    )


def _offer(tools: list[dict], lead: str) -> str:
    return json.dumps(
        {
            "note": lead + " Call use_tool again with `name` and `args`.",
            "tools": [
                {
                    "name": t["name"],
                    "description": t["description"][:400],
                    "parameters": (t.get("parameters") or {}).get("properties", {}),
                    "required": (t.get("parameters") or {}).get("required", []),
                }
                for t in tools
            ],
        },
        ensure_ascii=False,
    )


# Parameters that hold a body of text the user composes (a file's content, an
# edit): never filled from a one-line `request`, or a vague "add that to the
# file" would overwrite the file with an invented body.
_NO_FILL = frozenset({"content", "old_text", "new_text", "body", "text"})

_FILL_SYSTEM = (
    "Fill the arguments of one tool call. Input: the tool (name, description, JSON-schema parameters), `request` "
    "(what the voice assistant asked for) and `user_said` (speech recognition, possibly garbled). Return a JSON "
    'object {"call_arguments": {...}} holding the tool\'s parameters, exactly as its schema and description say (follow the '
    "description's own examples for the exact values). `request` decides what the call does (its action or "
    "operation); `user_said` may only supply details the request leaves out, never a different action. Use only what "
    "the request, the user's words and the description support; leave out any parameter you would have to guess. "
    "`tool_context`, when given, is the tool's own live list of what it can act on, with exact ids: when the "
    "request names one of those things (in any language) and the schema has an operation that acts on an exact "
    "id, use that operation with the exact id from the list instead of passing the request on as free text. "
    "`origin`, when given, says where the user is and what they are talking to: when a tool has a display or "
    "target parameter and the user says 'here' or leaves the display out, prefer where they are (e.g. phone on a "
    "phone call, not pc). "
    # Replay 2026-12-15 (129 cases, every catalog call through this fill): "Cast this screen to
    # HY300Pro" lost the TV, "slice the Pikachu model" took the id of another library model,
    # "turn off the lights and then lock" became one light call on both.
    "A name the user gave for a target (a device, TV, display, room, person) is passed as they said it, even when "
    "the description says such names usually come from another tool's list. Never take an id from `tool_context` "
    "for something whose name is not in it: when the thing named is not listed, leave the id out and use the "
    "tool's search or lookup operation if it has one. One call does one action: when the request asks for "
    "several, fill only the first."
)


def _tool_context(name: str) -> str:
    """A user tool's live context (tool.json "context", as last fetched): a
    smart-home tool's devices with their exact ids. Journal 2026-10-01..11-24:
    30 free-text requests ("turn on the lights in the attic", "list all
    lights") were filled as the tool's free-text question, which its own parser
    could not understand, while the context named the exact devices."""
    try:
        from . import user_tools

        return user_tools.kept_context(name)
    except Exception:  # noqa: BLE001 -- the fill works without it
        return ""


def fill_args(
    tool: dict,
    request: str,
    heard: str,
    complete_json,
    *,
    origin: dict | None = None,
) -> dict:
    """The tool's arguments from the request, by the Gateway text model."""
    where = {k: v for k, v in (origin or {}).items() if v is not None}
    answer = complete_json(
        _FILL_SYSTEM,
        {
            "tool": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool.get("parameters") or {},
            },
            "request": request[:600],
            "user_said": heard[-300:],
            **({"origin": where} if where.get("channel") else {}),
            **(
                {"tool_context": context}
                if (context := _tool_context(tool["name"]))
                else {}
            ),
        },
    )
    # Not "args": run_omarchy_command's own parameter is called args.
    args = answer.get("call_arguments")
    return args if isinstance(args, dict) else {}


def _normalize(args: dict, tools: dict[str, dict]) -> tuple[str, dict]:
    """(name, args) from the shapes the live model actually sends.

    Journal 2026-09-27: {"name": "list_commands", "query": "screen recording"}
    (the tool's parameter beside `name`, not in `args`) and {"args": {"name":
    "run_omarchy_command", "args": [...]}} (the name inside `args`)."""
    name = str(args.get("name") or "").strip()
    given = dict(args["args"]) if isinstance(args.get("args"), dict) else {}
    if not name and str(given.get("name") or "") in tools:
        name = given.pop("name")
    # 2026-09-30 13:35: {"args": {"name": "<tool>", "args": {...}}} -- the whole call nested once more.
    if set(given) == {"args"} and isinstance(given["args"], dict):
        given = dict(given["args"])
    props = ((tools.get(name) or {}).get("parameters") or {}).get("properties") or {}
    # A tool with its own `args` parameter (schedule_task: the call to make
    # later) sent flat: use_tool(name=schedule_task, kind=..., tool=..., args={the
    # later call's arguments}). Those `args` belong to the tool, not to use_tool.
    if (
        "args" in props
        and given
        and not set(given) & set(props)
        and any(k in props for k in args if k not in ("name", "args", "request"))
    ):
        given = {"args": given}
    for key, value in args.items():
        if key not in ("name", "args", "request") and key in props:
            given.setdefault(key, value)
    if name == "forge":
        from .forge_references import normalize

        given = normalize(given)
    if name in tools:
        given, moved = conform(tools[name].get("parameters") or {}, given)
        if moved:
            log.info(
                "Catalog call to %s fitted to its schema: %s", name, ", ".join(moved)
            )
    return name, given


# Argument names the live model uses for the same thing. Journal
# 2026-10-26: a smart-home user tool failed "ask needs the request in
# 'text'" three times running; the request was sent as `request`.
_SYNONYMS = (
    frozenset(
        {
            "text",
            "request",
            "query",
            "q",
            "prompt",
            "message",
            "msg",
            "question",
            "input",
            "utterance",
            "sentence",
            "phrase",
            "instruction",
            "instructions",
            "command",
            "say",
            "words",
            "search",
            "search_query",
            "content",
            "body",
        }
    ),
    frozenset(
        {
            "entity_id",
            "entity_ids",
            "entity",
            "entities",
            "device",
            "device_id",
            "device_name",
            "target",
            "targets",
        }
    ),
    frozenset({"camera", "camera_name", "cam", "camera_id"}),
    frozenset({"area", "room", "location", "zone", "place"}),
    frozenset({"operation", "op", "action", "mode"}),
    frozenset({"url", "link", "href", "uri", "address", "website"}),
    frozenset({"path", "file", "file_path", "filepath", "filename"}),
    frozenset({"service", "service_name"}),
    frozenset({"service_data", "data", "params", "parameters", "attributes"}),
)


def _type_fits(prop: dict, value) -> bool:
    kinds = {prop.get("type")} | {
        (o or {}).get("type") for o in (prop.get("oneOf") or prop.get("anyOf") or [])
    }
    kinds.discard(None)
    if not kinds:
        return True
    by_type: dict[str, type | tuple[type, ...]] = {
        "string": str,
        "array": list,
        "object": dict,
        "boolean": bool,
        "integer": int,
        "number": (int, float),
    }
    return any(isinstance(value, by_type[k]) for k in kinds if k in by_type)


def _mentions(text: str | None, value: str) -> bool:
    return bool(
        re.search(
            rf"(?<![\w]){re.escape(value.casefold())}(?![\w])", (text or "").casefold()
        )
    )


def conform(schema: dict, args: dict) -> tuple[dict, list[str]]:
    """`args` fitted to the tool's declared schema where the intent is plain:
    a value under a synonym of a missing parameter (`request` for `text`),
    the one unexpected string where one required string is missing, an enum
    value in the wrong case, and a missing required enum (`operation`) that
    the other arguments' descriptions all point to ("For call" on domain and
    service -> operation "call"; live 2026-10-24 a garage call was sent with
    domain/service/entity_id and no operation). Returns (args, what moved)."""
    props = (schema or {}).get("properties") or {}
    if not props or not isinstance(args, dict):
        return args, []
    args, notes = dict(args), []
    required = [k for k in (schema.get("required") or []) if k in props]

    def missing(key):
        return key not in args or args[key] in (None, "")

    # Forge calls often arrive with action=show and display=projector.
    # Only map to a declared display choice, never a free-form device target.
    if "display" in args and "display" not in props and missing("target"):
        choices = (props.get("target") or {}).get("enum") or []
        display = args["display"]
        if (
            isinstance(display, str)
            and display.casefold() in choices
            and "projector" in choices
        ):
            args["target"] = args.pop("display").casefold()
            notes.append("display->target")
    for key in [k for k in args if k not in props]:
        group = next((g for g in _SYNONYMS if key.casefold() in g), None)
        if group is None:
            continue
        targets = [
            p
            for p in props
            if p.casefold() in group and missing(p) and _type_fits(props[p], args[key])
        ]
        if len(targets) > 1:
            targets = [p for p in targets if p in required] or targets
        if len(targets) == 1:
            args[targets[0]] = args.pop(key)
            notes.append(f"{key}->{targets[0]}")
    unknown = [
        k
        for k in args
        if k not in props and isinstance(args[k], str) and args[k].strip()
    ]
    wanted = [
        k
        for k in required
        if missing(k)
        and (props[k] or {}).get("type") == "string"
        and not (props[k] or {}).get("enum")
    ]
    if len(unknown) == 1 and len(wanted) == 1:
        args[wanted[0]] = args.pop(unknown[0])
        notes.append(f"{unknown[0]}->{wanted[0]}")
    for key, prop in props.items():
        allowed = (prop or {}).get("enum")
        if not allowed:
            continue
        value = args.get(key)
        if isinstance(value, str) and value not in allowed:
            folded = re.sub(r"[\s-]+", "_", value.strip().casefold())
            same = [
                a
                for a in allowed
                if isinstance(a, str) and re.sub(r"[\s-]+", "_", a.casefold()) == folded
            ]
            if not same and folded:
                # A shortened value ("play" for play_music / play_movie),
                # settled by the other arguments: a value naming the rest
                # (media_type "music"), or a description naming the option
                # ("media type for play_music"). Live 2026-10-26: a song
                # request failed on operation "play" and was escalated.
                same = [
                    a
                    for a in allowed
                    if isinstance(a, str)
                    and folded in re.sub(r"[\s-]+", "_", a.casefold()).split("_")
                ]
                if len(same) > 1:
                    said = [
                        str(v).casefold()
                        for k, v in args.items()
                        if k != key and isinstance(v, str)
                    ]
                    same = [
                        a
                        for a in same
                        if any(
                            part in said
                            for part in a.casefold().split("_")
                            if part != folded
                        )
                        or any(
                            _mentions((props.get(k) or {}).get("description"), a)
                            for k in args
                            if k != key and k in props
                        )
                    ] or same
            if len(same) == 1:
                args[key] = same[0]
                notes.append(f"{key}={same[0]}")
        elif missing(key) and key in required:
            pointed = None
            for other, value in args.items():
                if other == key or other not in props:
                    continue
                matches = {
                    a
                    for a in allowed
                    if isinstance(a, str)
                    and _mentions((props[other] or {}).get("description"), a)
                }
                if matches:
                    pointed = matches if pointed is None else pointed & matches
            if pointed is not None and len(pointed) == 1:
                args[key] = next(iter(pointed))
                notes.append(f"{key}={args[key]} (from the other arguments)")
    return args, notes


def usage(tool: dict, keys, given: dict | None = None) -> str:
    """How to pass `keys` to this tool: their names, what they hold, and a
    call to copy (with the values already `given`), so a retry gets the
    argument names right."""
    schema = tool.get("parameters") or {}
    props = schema.get("properties") or {}
    given = {
        k: v for k, v in (given or {}).items() if k in props and v not in (None, "")
    }
    example: dict = {}
    for key in dict.fromkeys([*(schema.get("required") or []), *given, *keys]):
        prop = props.get(key) or {}
        if key in given:
            example[key] = given[key]
        elif prop.get("enum"):
            example[key] = prop["enum"][0]
        else:
            example[key] = f"<{(prop.get('description') or key).split('.')[0][:60]}>"
    described = "; ".join(
        f"`{k}`: {(props.get(k) or {}).get('description', '')[:120]}" for k in keys
    )
    return (
        f"Use exactly these argument names ({described}). For example: use_tool(name={tool['name']!r}, "
        f"args={json.dumps(example, ensure_ascii=False)})."
    )


_CONTENT_ARGS = frozenset({"text", "message", "body", "content"})
# A parameter that wants the user's request itself (a smart-home tool's
# `text`: "the user's request, in their words") is filled with use_tool's
# `request` when the filler paraphrased it.
_WANTS_REQUEST = re.compile(
    r"user'?s (own )?(request|words)|in (their|the user's) (own )?words", re.I
)


def _request_into(tool: dict, given: dict, request: str) -> dict:
    """`given` plus use_tool's `request` in the parameter that wants the
    user's request, when it is missing and applies to the chosen operation
    (its description names none of the tool's enum values, or names the one
    given)."""
    props = (tool.get("parameters") or {}).get("properties") or {}
    if not request:
        return given
    for key, prop in props.items():
        if (
            key in given
            or (prop or {}).get("type") != "string"
            or not _WANTS_REQUEST.search(str((prop or {}).get("description") or ""))
        ):
            continue
        description = str(prop.get("description") or "")
        named = {
            (k, v)
            for k, p in props.items()
            for v in ((p or {}).get("enum") or [])
            if isinstance(v, str) and _mentions(description, v)
        }
        if not named or any(given.get(k) == v for k, v in named):
            return {**given, key: request}
    return given


def _same_words(part: str, whole: str) -> bool:
    """`part` appears in `whole`, ignoring case, punctuation and spacing."""

    def norm(text):
        return " ".join(re.findall(r"\w+", text.casefold()))

    return bool(norm(part)) and f" {norm(part)} " in f" {norm(whole)} "


def _forge_display_args(args: dict, request: str) -> dict | None:
    """Keep an argument filler from satisfying an assembly edit by opening a URL."""
    if args.get("operation") == "transform" and re.search(
        r"\b(?:move|translate|translating|translation|nudge|shift|reposition|moving)\b",
        request,
        re.I,
    ):
        # A library operation can permanently recenter the mesh. Recover the
        # actual ref_id and its current position before attempting placement.
        return {"operation": "playground"}
    if args.get("operation") not in ("show", "playground"):
        return args
    listed = list(dict.fromkeys(re.findall(r"\bm_[a-z0-9]+\b|\b\d{4,}\b", request)))
    if not listed:
        from .forge_find import named

        found = named(request)
        listed = [str(r["id"]) for r in found]
        if (
            len(found) == 1
            and args.get("operation") == "show"
            and found[0].get("source")
        ):
            drop = ("model_id", "model_ids", "query", "result")
            args = {k: v for k, v in args.items() if k not in drop}
            return {**args, "source": found[0]["source"], "id": listed[0]}
    if len(listed) > 1 and not (args.get("scene") or args.get("gcode_id")):
        # The ids she wrote herself, search results included (forge_find.together).
        # Live 2026-12-26 17:13: three were asked for; the filler swapped in one
        # unrelated library model, and that is what the projector showed.
        args = {
            k: v for k, v in args.items() if k not in ("model_id", "query", "result")
        }
        return {**args, "model_ids": listed}
    words = request.strip().casefold()
    if re.match(
        r"^(?:please )?(?:clear|empty) (?:the )?(?:playground |assembly )?scene and (?:show|keep) only\b",
        words,
    ):
        ids = re.findall(r"\bm_[a-z0-9]+\b", request)
        if len(ids) != 1 or args.get("model_ids") or args.get("gcode_id"):
            return None
        if args.get("model_id", ids[0]) != ids[0]:
            return None
        # A scene edit broadcasts to existing displays. Never infer a new
        # display from the microphone that happened to hear the request.
        edit = {
            "operation": "playground",
            "scene": {"model_id": ids[0], "refs": [], "name": None},
        }
        for target in ("projector", "tablet", "phone", "pc"):
            if re.search(rf"\b(?:on|to) (?:the )?{target}\b", words):
                edit["target"] = target
                break
        return edit
    if re.match(r"^(?:connect|join|mate|align)\b", words) and not (
        args.get("mate_points")
        or args.get("scene")
        or args.get("view")
        or args.get("inspect_mesh")
    ):
        # A side-by-side layout would replace the current assembly.
        return {"operation": "playground"}
    return args


def _optional_only(tool: dict, given: dict) -> bool:
    """No argument given to a tool whose parameters are all optional. Replay
    2026-12-15: "Cast this screen to HY300Pro" ran start_casting with no
    target (casting to the default TV), since only a missing required value
    sent a call to the filler."""
    props = (tool.get("parameters") or {}).get("properties") or {}
    return (
        bool(props) and not given and not (tool.get("parameters") or {}).get("required")
    )


def _complete(tool: dict, given: dict, request: str, heard: str, fill) -> dict | None:
    """`given` plus arguments filled from the request, when that makes a valid
    call. Journal 2026-09-27 01:33: use_tool(name=run_omarchy_command,
    request="stop screen recording") with no args got the schema back ~60
    times in 50s; the model never moved the request into args."""
    schema = tool.get("parameters") or {}
    missing = [k for k in schema.get("required") or [] if k not in given]
    if (
        not fill
        or not (missing or _optional_only(tool, given))
        or not (request or heard)
        or _NO_FILL & set(missing)
    ):
        return None
    if given.get("confirmed") is True and "operation" in missing:
        # An approval must name what it approves: phone 2026-12-13 01:00,
        # forge {gcode_id, confirmed: true} was filled as "answer" and closed
        # an unrelated printer question.
        log.info(
            "Catalog fill for %s refused: confirmed without an operation", tool["name"]
        )
        return None
    try:
        filled = fill(tool, request, heard)
    except Exception as exc:  # the offer below still works without it
        log.warning(
            "Catalog argument fill failed for %s: %s", tool["name"], str(exc)[:160]
        )
        return None
    # Text to type or send is content: it must be in her request, never made
    # up by the filler. 2026-10-20 01:29: "press Enter" was filled as typing
    # the user's own instruction ("another 3 messages") and sent to ChatGPT.
    props = schema.get("properties") or {}
    for key in _CONTENT_ARGS & set(filled) - set(given):
        if not _same_words(str(filled[key]), request):
            if request and _WANTS_REQUEST.search(
                str((props.get(key) or {}).get("description") or "")
            ):
                log.info(
                    "Catalog fill for %s: %s is the request itself", tool["name"], key
                )
                filled[key] = request
                continue
            log.info(
                "Catalog fill for %s dropped %s: not in the request", tool["name"], key
            )
            filled.pop(key)
    _named_choices(props, filled, given, request, tool["name"])
    _grounded_ids(tool["name"], filled, given, request)
    args = {**filled, **given}
    if tool["name"] == "forge" and "operation" not in given:
        corrected = _forge_display_args(args, request)
        if corrected is None:
            return None
        args = corrected
    return None if _problems(tool, args) else args


_ID_STOP = frozenset(
    "the and for with this that from into onto please turn show set get model models call open close start stop use "
    "using tool all now".split()
)


def _words(text: str) -> set:
    return {
        w[:-1] if w.endswith("s") and len(w) > 3 else w
        for w in re.findall(r"[a-z0-9]{3,}", text.casefold())
    }


def _grounded_ids(name: str, filled: dict, given: dict, request: str) -> None:
    """Drop an id the filler took from the tool's live context for a thing the
    request does not name: that context entry must share a word with the
    request. Replay 2026-12-15: "slice the Pikachu model" (not in the library)
    was filled with the model_id of 'Magnus Xbox V3'. Only for a mostly-Latin
    request (the English one the live model writes): a Hebrew request shares no
    word with an English list."""
    context = _tool_context(name)
    letters = [c for c in request if c.isalpha()]
    if (
        not context
        or not letters
        or sum(c.isascii() for c in letters) / len(letters) < 0.7
    ):
        return
    asked = _words(request) - _ID_STOP
    entries = [e for e in re.split(r"[;\n]", context) if e.strip()]

    def named(value: str) -> bool:
        if not re.search(r"[._\d]", value):  # a word ("show", "tablet"), not an id
            return True
        holding = [e for e in entries if value in e]
        return not holding or any(asked & (_words(e) - _ID_STOP) for e in holding)

    for key in list(set(filled) - set(given)):
        if not re.search(
            r"(^|_)ids?$", key
        ):  # entity_id, model_id: not service "turn_on"
            continue
        value = filled[key]
        if isinstance(value, str) and len(value) >= 4 and not named(value):
            log.info(
                "Catalog fill for %s dropped %s=%s: the request names no such entry",
                name,
                key,
                value,
            )
            filled.pop(key)
        elif isinstance(value, list) and all(isinstance(v, str) for v in value):
            kept = [v for v in value if len(v) < 4 or named(v)]
            if len(kept) != len(value):
                log.info(
                    "Catalog fill for %s dropped %s ids the request does not name",
                    name,
                    key,
                )
                if kept:
                    filled[key] = kept
                else:
                    filled.pop(key)


def _named_choices(
    props: dict, filled: dict, given: dict, request: str, name: str
) -> None:
    """A choice the filler made that the request never names gives way to
    the one the request names first. 2026-10-29 21:30: use_tool(name=
    browser_control, request='click "SUBSCRIBE"') was filled as a scroll
    from the user's earlier "scroll to the middle", three times."""
    words = re.findall(r"\w+", request.casefold())
    # A tool that takes the user's own words ("list cameras in the house" as
    # a smart-home question) reads a verb in them as words, not as a choice.
    if not words or any(
        _WANTS_REQUEST.search(str((p or {}).get("description") or ""))
        for p in props.values()
    ):
        return
    for key, prop in props.items():
        options = {
            v.casefold(): v
            for v in (prop or {}).get("enum") or []
            if isinstance(v, str)
        }
        if (
            key in given
            or key not in filled
            or str(filled[key]).casefold() in words
            or words[0] not in options
        ):
            continue
        log.info(
            "Catalog fill for %s: %s %r -> %r, as the request says",
            name,
            key,
            filled[key],
            options[words[0]],
        )
        filled[key] = options[words[0]]


def _keyword_rank(
    request: str, tools: dict[str, dict], matched_only: bool = False
) -> list[dict]:
    """Tools by how many of the request's (English) words they contain;
    `matched_only` leaves out the ones that share none."""
    words = {w for w in re.findall(r"[a-z]{3,}", request.lower())}

    def score(t):
        hay = (t["name"].replace("_", " ") + " " + t["description"]).lower()
        return sum(w in hay for w in words) + 2 * sum(w in t["name"] for w in words)

    ranked = sorted(tools.values(), key=score, reverse=True)
    return [t for t in ranked if score(t) > 0] if matched_only else ranked


def _origin(given: dict | None) -> dict | None:
    """Where the request came from (core/origin.py), None fields dropped;
    read from the conversation and person in context when not given."""
    if given is None:
        try:
            from ..core import origin

            given = origin.current()
        except Exception:  # noqa: BLE001 -- origin only informs the pick
            return None
    info = {k: v for k, v in (given or {}).items() if v is not None}
    return info if info.get("channel") else None


def resolve(
    args: dict,
    heard: str = "",
    *,
    jev=None,
    fill=None,
    origin: dict | None = None,
    mode: str = "legacy",
    embed=None,
    trims=(),
) -> Resolution:
    """_resolve, then the direction check on whatever tool it chose (by
    name or by Jev): the user's own words (`heard`) stay the authority."""
    res = _resolve(
        args,
        heard,
        jev=jev,
        fill=fill,
        origin=origin,
        mode=mode,
        embed=embed,
        trims=trims,
    )
    return _checked(
        res, catalog(trims), str(args.get("request") or "").strip(), heard, fill
    )


def _resolve(
    args: dict,
    heard: str = "",
    *,
    jev=None,
    fill=None,
    origin: dict | None = None,
    mode: str = "legacy",
    embed=None,
    trims=(),
) -> Resolution:
    """What a use_tool call means: a tool to run now, or what to tell the model.

    `mode` "retrieval": Jev chooses among the tools execution/tool_index.py
    ranks first for the request (_retrieval_pick) instead of the whole
    catalog. A call by name is the same in both modes.

    A call by name runs without a Jev pick here; the session's switchboard
    still reviews it (voice/gemini_live.py _run_call: only `picked` skips
    that), and the review offers Jev the other tools that could fit.
    `origin` (core/origin.py) tells Jev where the request came from.

    `fill(tool, request, heard) -> dict` fills missing arguments from the
    request (fill_args with the Gateway model); a filled call is not `picked`,
    so the switchboard still reviews it."""
    tools = catalog(trims)
    name, given = _normalize(args, tools)
    request = str(args.get("request") or "").strip()
    if name in core(trims):
        return Resolution(
            False,
            message=f"{name} is one of your own tools: call it directly, not through use_tool.",
        )
    if name in tools:
        tool = tools[name]
        given = _request_into(tool, given, request)
        problems = _problems(tool, given)
        if (problems or (request and _optional_only(tool, given))) and (
            filled := _complete(tool, given, request, heard, fill)
        ) is not None:
            return Resolution(
                True, name, filled, evidence={"by": "name", "filled": True}
            )
        if problems:
            return Resolution(
                False, message=_offer([tool], f"{name}: {'; '.join(problems)}.")
            )
        return Resolution(True, name, given, evidence={"by": "name"})
    if name:
        request = f"{request} ({name})".strip()
    if not request:
        return Resolution(
            False, message="use_tool needs `request` (what to do) or an exact `name`."
        )
    if mode in SHORTLISTED:
        return _retrieval_pick(tools, given, request, heard, jev, fill, origin, embed)
    started = time.monotonic()
    from ..core.jev import Jev, JevError, choice

    criteria = {n: _summary(t) for n, t in tools.items()}
    criteria[_NONE] = (
        "No tool here does this (it is conversation, or needs a core tool or start_task)."
    )
    state: dict = {"request": request[:600], "user_said": heard[-300:]}
    if (where := _origin(origin)) is not None:
        state["origin"] = where
    # 2026-10-15 19:52: "tell the kids they have 2 minutes to leave the
    # computer" (said to the speaker) was picked as set_reminder, a desktop
    # notification on this computer; Jev did not know who was where.
    try:
        answer = (jev or Jev()).ask(
            state,
            {
                "tool": choice(
                    "Which one tool carries out `request` (the user's words are `user_said`, speech "
                    "recognition, possibly garbled)? Pick the tool whose job this is. `origin` says where "
                    "the request came from and whether the user is at this computer: when they are not "
                    "(the voice speaker in a room, the phone), 'here', 'this room', 'the lights' mean the "
                    "place where they are, and a tool that only shows or changes something on this "
                    "computer's screen (night light, a desktop notification or reminder) reaches only "
                    "someone at this computer.",
                    criteria,
                )
            },
            timeout=TIMEOUT,
            retries=0,
        )["tool"]
    except (JevError, KeyError, ValueError) as exc:
        log.warning(
            "Catalog pick unavailable, offering keyword matches: %s", str(exc)[:160]
        )
        return Resolution(
            False,
            message=_offer(
                _keyword_rank(request, tools)[:CANDIDATES],
                "Jev was unavailable; these match best.",
            ),
            evidence={"unavailable": str(exc)[:120]},
        )
    ms = round((time.monotonic() - started) * 1000)
    ranked = sorted(answer["probabilities"].items(), key=lambda kv: kv[1], reverse=True)
    evidence = {"pick": answer["choice"], "p": round(answer["p"], 2), "ms": ms}
    if answer["choice"] == _NONE and answer["p"] >= PICK_P:
        return Resolution(
            False,
            message="No catalog tool does this. Use your own tools, start_task for a job "
            "with several steps, or just answer.",
            evidence=evidence,
        )
    top = [tools[n] for n, _ in ranked if n in tools][:CANDIDATES]
    if answer["choice"] == _NONE or answer["p"] < PICK_P:
        return Resolution(
            False,
            message=_offer(
                top, "Jev is not sure which tool fits; the likeliest are below."
            ),
            evidence=evidence,
        )
    return _settle(tools[answer["choice"]], given, request, heard, fill, evidence)


# Opposite actions: (tool, its opposite, words for the tool, words for the
# opposite), English and Hebrew; a side in _WINS decides when both appear
# ("stop the cast" names casting as what to stop). The replay of 2026-12-14 (live Jev) picked
# unlock_screen for "תנעלי את המחשב" ("lock the computer") in both routings.
_NEG = r"(?:don'?t|do not|never|not|no|אל|לא|בלי)"
_POLARITY = (
    (
        "unlock_screen",
        "lock_screen",
        r"\bunlock|(?:בטל|תבטל|שחרר|תשחרר|פתח|תפתח)\w*\s+(?:את\s+)?(?:ה)?נעיל|פתיחת\s+(?:ה)?נעיל",
        r"(?<!un)\block\b|(?:^|\s)(?:ת|ל)?נע[ול]\w*",
    ),
    (
        "stop_casting",
        "start_casting",
        r"\b(?:stop|end|quit|disconnect)\b|(?:^|\s)(?:ת)?(?:פסיק|עצור|עצר|סיים|נתק)\w*",
        r"\b(?:cast|mirror|project)\b|(?:^|\s)(?:ת)?שדר\w*",
    ),
    (
        "volume_down",
        "volume_up",
        r"\b(?:down|lower|quieter|softer|decrease|reduce)\b|(?:^|\s)(?:ת)?(?:נמיך|הנמיך|חליש|הוריד|וריד)\w*|יותר\s+(?:חלש|שקט)",
        r"\b(?:up|louder|raise|increase)\b|(?:^|\s)(?:ת)?(?:גביר|הגביר|עלה|רים)\w*|יותר\s+חזק",
    ),
    (
        "brightness_down",
        "brightness_up",
        r"\b(?:dim|dimmer|darker|down|lower|decrease)\b|(?:^|\s)(?:ת)?(?:חשיך|עמעם|נמיך|וריד)\w*|יותר\s+(?:חשוך|כהה)",
        r"\b(?:bright|brighter|up|raise|increase)\b|(?:^|\s)(?:ת)?(?:בהיר|גביר|עלה)\w*|יותר\s+בהיר",
    ),
    (
        "hide_tasks_hud",
        "show_tasks_hud",
        r"\b(?:hide|close|dismiss)\b|(?:^|\s)(?:ת)?(?:סתיר|סגור|סגר|עלים)\w*",
        r"\b(?:show|open|display)\b|(?:^|\s)(?:ת)?(?:ציג|ראה|פתח)\w*",
    ),
    (
        "hide_routines_hud",
        "show_routines_hud",
        r"\b(?:hide|close|dismiss)\b|(?:^|\s)(?:ת)?(?:סתיר|סגור|סגר|עלים)\w*",
        r"\b(?:show|open|display)\b|(?:^|\s)(?:ת)?(?:ציג|ראה|פתח)\w*",
    ),
    (
        "media_prev",
        "media_next",
        r"\b(?:previous|prev|back)\b|הקודם|אחורה",
        r"\b(?:next|skip)\b|הבא|(?:^|\s)(?:ת)?דלג\w*",
    ),
)


# Hebrew final letters as their regular forms, in the text and the patterns:
# "תנמיכי" (turn it down) has a regular kaf where the stem "נמיך" ends in a final one.
_FINALS = str.maketrans("ךםןףץ", "כמנפצ")


_WINS = {"stop_casting"}


def _direction(
    text: str, words_a: str, words_b: str, wins: str = ""
) -> tuple[str | None, bool]:
    """("a" | "b" | None, negated): which side the text names, None for both
    or neither; negated when that side's word follows a negation."""
    text = (text or "").translate(_FINALS)
    hits = {}
    for side, words in (("a", words_a), ("b", words_b)):
        found = re.search(words.translate(_FINALS), text, re.I)
        if found:
            # A negation in a previous clause does not apply to this command.
            before = re.split(r"[,.;!?]", text[: found.start()])[-1].split()[-2:]
            hits[side] = any(re.fullmatch(_NEG, w.strip(",.!?"), re.I) for w in before)
    if len(hits) == 2 and wins in hits:
        return wins, hits[wins]
    if len(hits) != 1:
        return None, False
    side, negated = next(iter(hits.items()))
    return side, negated


def polarity(name: str, heard: str, request: str, tools: dict) -> tuple[str, str]:
    """("ok" | "swap" | "refuse", tool): does `name` act in the direction the
    user said? The user's own words (`heard`) decide; the live model's
    `request` only when they name no direction. A clear opposite swaps to
    the opposite tool; an action the user said not to do is refused."""
    for a, b, words_a, words_b in _POLARITY:
        if name not in (a, b):
            continue
        mine = "a" if name == a else "b"
        wins = "a" if a in _WINS else ("b" if b in _WINS else "")
        side, negated = _direction(heard, words_a, words_b, wins)
        if side is None:
            side, negated = _direction(request, words_a, words_b, wins)
        if side is None:
            return "ok", name
        if negated and side == mine:
            return "refuse", name
        if side != mine and not negated:
            other = b if name == a else a
            return ("swap", other) if other in tools else ("refuse", name)
        return "ok", name
    return "ok", name


def _checked(
    res: Resolution, tools: dict, request: str, heard: str, fill
) -> Resolution:
    """`res` after the direction check (polarity): the opposite tool when the
    user's words clearly name it, sent back when they say not to do it."""
    if not res.run:
        return res
    verdict, other = polarity(res.tool, heard, request, tools)
    if verdict == "ok":
        return res
    evidence = {**res.evidence, "polarity": verdict, "picked": res.tool}
    log.info("Catalog direction check: %s %s -> %s", res.tool, verdict, other)
    if verdict == "refuse":
        return Resolution(
            False,
            message=f"Not run: the user's words do not ask for {res.tool} (they say the opposite or say not to). "
            "Check what they asked, or ask them.",
            evidence=evidence,
        )
    swapped = _settle(tools[other], {}, request, heard, fill, evidence)
    return swapped


def _settle(
    tool: dict, given: dict, request: str, heard: str, fill, evidence: dict
) -> Resolution:
    """Jev's pick with its arguments: the model's own, the request where the
    tool wants it, then the filler; never a call with a required value missing."""
    given, _moved = conform(tool.get("parameters") or {}, given)
    given = _request_into(tool, given, request)
    if not _problems(tool, given) and not _optional_only(tool, given):
        return Resolution(True, tool["name"], given, picked=True, evidence=evidence)
    if (filled := _complete(tool, given, request, heard, fill)) is not None:
        return Resolution(
            True, tool["name"], filled, evidence={**evidence, "filled": True}
        )
    if not _problems(tool, given):  # optional values only, and the fill gave none
        return Resolution(True, tool["name"], given, picked=True, evidence=evidence)
    return Resolution(
        False, message=_offer([tool], f"Jev picked {tool['name']}."), evidence=evidence
    )


def build_args(
    tool: dict, carried: dict, request: str, heard: str, fill
) -> dict | None:
    """Arguments for `tool` when it replaces another call (voice/gemini_live.py,
    tool_routing "retrieval"): the replaced call's arguments that the new
    tool's schema has, the user's request where the tool wants it, then the
    filler. None when a required value is still missing: nothing is made up."""
    props = (tool.get("parameters") or {}).get("properties") or {}
    given = {k: v for k, v in (carried or {}).items() if k in props}
    given, _moved = conform(tool.get("parameters") or {}, given)
    given = _request_into(tool, given, request)
    if not _problems(tool, given) and not _optional_only(tool, given):
        return given
    filled = _complete(tool, given, request, heard, fill)
    return filled if filled is not None or _problems(tool, given) else given


# tool_routing "retrieval": how many ranked tools Jev sees, stage by stage.
# Jev's "another tool" answer (or most of its weight there) widens the list;
# the last stage is the whole catalog, as in legacy routing.
STAGES = (8, 24, None)
_OTHER = "another_tool"
_UNCLEAR = "unclear"
OTHER_P = 0.3  # this much weight on "another tool" widens the list


def _first_stage(request: str) -> int:
    """Where the stages start. A request with a fair share of non-Latin
    letters (Hebrew, or Hebrew mixed with app and product names: "תפתחי את
    Spotify") starts at the broader list: keyword ranking is English-only,
    and the replay of 2026-12-14 (23 Hebrew requests, live Jev) picked right
    15 times from 8 candidates against 20 from the whole catalog; the right
    tool was in the first 24 for 21 of them. An English `request` (what the
    live model is asked to write) starts at the shortlist."""
    letters = [c for c in request if c.isalpha()]
    other = sum(not c.isascii() for c in letters)
    return 1 if letters and other / len(letters) >= 0.3 else 0


def _retrieval_pick(
    tools, given, request, heard, jev, fill, origin, embed
) -> Resolution:
    from ..core.jev import Jev, JevError, choice
    from . import tool_index

    started = time.monotonic()
    order, how = tool_index.ranked(
        " ".join(filter(None, [request, heard[-200:]])), tools, embed=embed
    )
    state: dict = {"request": request[:600], "user_said": heard[-300:]}
    if (where := _origin(origin)) is not None:
        state["origin"] = where
    evidence: dict = {**how, "stages": []}
    answer = None
    for stage, size in list(enumerate(STAGES))[_first_stage(request) :]:
        names = order if size is None else order[:size]
        criteria = {n: _summary(tools[n]) for n in names}
        criteria[_NONE] = (
            "No assistant tool does this (it is conversation, or needs a core tool or start_task)."
        )
        if size is not None and len(names) < len(order):
            criteria[_OTHER] = "Another assistant tool, not listed here, does this."
        criteria[_UNCLEAR] = (
            "The request does not say enough to act on (which thing, which value, where), and only the user "
            "can say it."
        )
        try:
            answer = (jev or Jev()).ask(
                state,
                {
                    "tool": choice(
                        "Which one tool carries out `request` (the user's words are `user_said`, speech "
                        "recognition, possibly garbled)? Pick the tool whose job this is. `origin` says where "
                        "the request came from and whether the user is at this computer: when they are not "
                        "(the voice speaker in a room, the phone), 'here', 'this room', 'the lights' mean the "
                        "place where they are, and a tool that only shows or changes something on this "
                        "computer's screen (night light, a desktop notification or reminder) reaches only "
                        "someone at this computer.",
                        criteria,
                    )
                },
                timeout=TIMEOUT,
                retries=0,
            )["tool"]
        except (JevError, KeyError, ValueError) as exc:
            log.warning(
                "Catalog pick unavailable, offering ranked matches: %s", str(exc)[:160]
            )
            return Resolution(
                False,
                message=_offer(
                    [tools[n] for n in order[:CANDIDATES]],
                    "Jev was unavailable; these match best.",
                ),
                evidence={**evidence, "unavailable": str(exc)[:120]},
            )
        probs = answer["probabilities"]
        evidence["stages"].append(
            {"size": len(names), "pick": answer["choice"], "p": round(answer["p"], 2)}
        )
        if (
            size is not None
            and len(names) < len(order)
            and (answer["choice"] == _OTHER or probs.get(_OTHER, 0) >= OTHER_P)
        ):
            continue
        break
    if answer is None:
        return Resolution(
            False, message="No catalog selection was made.", evidence=evidence
        )
    evidence.update(
        pick=answer["choice"],
        p=round(answer["p"], 2),
        ms=round((time.monotonic() - started) * 1000),
    )
    if answer["choice"] == _UNCLEAR and answer["p"] >= PICK_P:
        return Resolution(
            False,
            message="Not run: the request does not say enough to act on. Ask the user one short question "
            "(which thing, which value or where), then call use_tool again with their answer in `request`.",
            evidence=evidence,
        )
    if answer["choice"] == _NONE and answer["p"] >= PICK_P:
        return Resolution(
            False,
            message="No catalog tool does this. Use your own tools, start_task for a job "
            "with several steps, or just answer.",
            evidence=evidence,
        )
    ranked = sorted(probs.items(), key=lambda kv: kv[1], reverse=True)
    if answer["choice"] not in tools or answer["p"] < PICK_P:
        top = [tools[n] for n, _ in ranked if n in tools][:CANDIDATES]
        return Resolution(
            False,
            message=_offer(
                top, "Jev is not sure which tool fits; the likeliest are below."
            ),
            evidence=evidence,
        )
    return _settle(tools[answer["choice"]], given, request, heard, fill, evidence)


def suggest(need: str, *, jev=None, count: int = 4) -> list[dict]:
    """The tools, declared or in the catalog, likeliest to do `need`, best
    first ({name, summary, p}). For when the model says it cannot do
    something without having tried (voice/gemini_live.py _judge_claim):
    2026-10-20 01:06 she told the user she could not read the open ChatGPT
    conversation, never having looked at inspect_browser in the catalog."""
    tools = {t["name"]: t for t in TOOLS if t["name"] in CORE} | catalog()
    from ..core.jev import Jev, choice

    answer = (jev or Jev()).ask(
        {"need": need[:600]},
        {
            "tool": choice(
                "Which tool does `need`, or the first step toward it?",
                {n: _summary(t) for n, t in tools.items()},
            )
        },
        timeout=TIMEOUT,
        retries=0,
    )["tool"]
    ranked = sorted(answer["probabilities"].items(), key=lambda kv: kv[1], reverse=True)
    return [
        {"name": n, "summary": _summary(tools[n]), "p": round(p, 2)}
        for n, p in ranked
        if n in tools
    ][:count]
