#!/usr/bin/env python3
"""Replay logged use_tool requests through both catalog routings.

    .venv/bin/python scripts/replay_routing.py build --since "-30 days" --out cases.json
    .venv/bin/python scripts/replay_routing.py run cases.json --out results.json

`build` reads the service journal: every use_tool call that named a catalog
tool AND carried a `request`, ran with ok=True and was not sent back by the
switchboard becomes a case {request, label}. The tool's own name is scrubbed
from the request (with tool_routing "retrieval" the model no longer knows
names). Labels are the live model's choices: review them before trusting a
score. Cases hold the user's words: keep the files out of the repository.

`run` asks Jev for the tool, once per routing, through catalog.resolve with
no argument filler: resolve only decides, it never executes a tool, so a
replay cannot act on anything. Jev's provider-reported tokens and cost are
recorded per call; so are embedding tokens.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

STARTED = re.compile(
    r"Gemini action started: session=\S+ call=(\S+) name=use_tool args=(\{.*\})$"
)
FINISHED = re.compile(
    r"Gemini action finished: session=\S+ call=(\S+) name=use_tool ok=(True|False)"
)
REVIEWED = re.compile(r"Switchboard: call=(\S+) name=\S+ decision=(\w+)")


def scrub(request: str, name: str) -> str:
    words = name.split("_")
    out = re.sub(rf"\b{re.escape(name)}\b", " ", request, flags=re.I)
    out = re.sub(
        r"\b" + r"[ _-]".join(map(re.escape, words)) + r"\b", " ", out, flags=re.I
    )
    out = re.sub(
        r"\b(?:use|using|via|with|through)\s+(?:the\s+)?(?:tool\s+)?(?=[,.:]|\s|$)",
        " ",
        out,
        flags=re.I,
    )
    return " ".join(out.split()).strip(" ,.:")


def build(since: str, per_tool: int) -> list[dict]:
    from omarchy_ai.execution import catalog

    tools = catalog.catalog()
    text = subprocess.run(
        [
            "journalctl",
            "--user",
            "-u",
            "omarchy-ai.service",
            "--since",
            since,
            "--no-pager",
            "-o",
            "cat",
        ],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    calls, ok, rejected = {}, {}, set()
    for line in text.splitlines():
        if m := STARTED.search(line):
            try:
                calls[m.group(1)] = ast.literal_eval(m.group(2))
            except (ValueError, SyntaxError):
                continue
        elif m := FINISHED.search(line):
            ok[m.group(1)] = m.group(2) == "True"
        elif (m := REVIEWED.search(line)) and m.group(2) != "execute":
            rejected.add(m.group(1))
    cases, seen, per = [], set(), Counter()
    for call, args in calls.items():
        name, request = str(args.get("name") or ""), str(args.get("request") or "")
        if name not in tools or not request or not ok.get(call) or call in rejected:
            continue
        cleaned = scrub(request, name)
        key = cleaned.casefold()
        if len(cleaned.split()) < 2 or key in seen or per[name] >= per_tool:
            continue
        seen.add(key)
        per[name] += 1
        cases.append(
            {"call": call, "request": cleaned, "label": name, "original": request}
        )
    return cases


class Meter:
    """Jev transport that keeps the provider's usage for each call."""

    def __init__(self):
        from omarchy_ai.config import load_config
        from omarchy_ai.voice.omarchy import GatewayClient

        self.client = GatewayClient(load_config())
        self.calls: list[dict] = []

    def __call__(self, state, questions, *, timeout=8):
        started = time.monotonic()
        raw = self.client.evaluate_response(state, questions, timeout=max(timeout, 8))
        gateway = (raw.get("providerMetadata") or {}).get("gateway") or {}
        self.calls.append(
            {
                "ms": round((time.monotonic() - started) * 1000),
                "input_tokens": (raw.get("usage") or {}).get("inputTokens"),
                "output_tokens": (raw.get("usage") or {}).get("outputTokens"),
                "cost": float(gateway.get("cost") or 0),
                "state_chars": len(state)
                + len(json.dumps(questions, ensure_ascii=False)),
            }
        )
        return raw


def run(cases: list[dict]) -> dict:
    from omarchy_ai.core.jev import Jev
    from omarchy_ai.execution import catalog, tool_index

    embed_usage = []

    def embed(texts, timeout):
        started = time.monotonic()
        vectors = tool_index._embed(texts, max(timeout, 5))
        embed_usage.append(
            {"texts": len(texts), "ms": round((time.monotonic() - started) * 1000)}
        )
        return vectors

    tools = catalog.catalog()
    warm = tool_index.warm(tools, embed=embed)
    print(f"indexed {warm} tools", file=sys.stderr)
    rows = []
    for n, case in enumerate(cases, 1):
        accept = set(case.get("accept") or [case["label"]])
        row = {
            "request": case["request"],
            "label": case.get("label") or "|".join(sorted(accept)),
            "accept": sorted(accept),
            "kind": case.get("kind", "logged"),
        }
        for mode in ("legacy", "retrieval"):
            meter = Meter()
            started = time.monotonic()
            pick = catalog.resolve(
                {"request": case["request"]},
                "",
                jev=Jev(meter),
                fill=None,
                origin={},
                mode=mode,
                embed=embed,
            )
            ev = pick.evidence
            # A decision: a tool Jev chose at PICK_P or more (run now, or its
            # parameters sent back), or a confident none/unclear. Anything else
            # went back to the live model as a list of candidates.
            decided = (ev.get("p") or 0) >= catalog.PICK_P
            chosen = pick.tool if pick.run else (ev.get("pick") if decided else None)
            acted = chosen if chosen in tools else None
            correct = (
                (acted in accept)
                if acted
                else ("NO_ACTION" in accept or (chosen in accept))
            )
            row[mode] = {
                "pick": chosen,
                "p": ev.get("p"),
                "ran": pick.run,
                "offered": chosen is None,
                "correct": correct,
                "wrong_tool": bool(acted) and acted not in accept,
                "ms": round((time.monotonic() - started) * 1000),
                "jev_calls": len(meter.calls),
                "input_tokens": sum(c["input_tokens"] or 0 for c in meter.calls),
                "output_tokens": sum(c["output_tokens"] or 0 for c in meter.calls),
                "cost": sum(c["cost"] for c in meter.calls),
                "stages": ev.get("stages"),
                "semantic": ev.get("semantic"),
                "in_shortlist": None,
            }
        order, _ = tool_index.ranked(case["request"], tools, embed=embed)
        ranks = [order.index(a) + 1 for a in accept if a in order]
        row["label_rank"] = min(ranks) if ranks else None
        rows.append(row)
        print(
            f"{n}/{len(cases)} {row['label']}: legacy={row['legacy']['pick']} retrieval={row['retrieval']['pick']}",
            file=sys.stderr,
        )
    return {"rows": rows, "embed_calls": embed_usage}


def summary(result: dict) -> dict:
    rows = result["rows"]
    out = {"cases": len(rows)}
    for mode in ("legacy", "retrieval"):
        r = [row[mode] for row in rows]
        out[mode] = {
            "accuracy": round(sum(x["correct"] for x in r) / len(r), 3),
            "wrong_tool_chosen": sum(x["wrong_tool"] for x in r),
            "sent_back_as_offer": sum(x["offered"] for x in r),
            "median_ms": statistics.median(x["ms"] for x in r),
            "p90_ms": sorted(x["ms"] for x in r)[int(0.9 * (len(r) - 1))],
            "jev_calls": sum(x["jev_calls"] for x in r),
            "jev_input_tokens": sum(x["input_tokens"] for x in r),
            "jev_input_tokens_per_case": round(
                statistics.mean(x["input_tokens"] for x in r)
            ),
            "jev_output_tokens": sum(x["output_tokens"] for x in r),
            "jev_cost_usd": round(sum(x["cost"] for x in r), 5),
        }
    tooled = [row for row in rows if row.get("label_rank")]
    out["retrieval"]["label_in_top8"] = (
        f"{sum(r['label_rank'] <= 8 for r in tooled)}/{len(tooled)}"
    )
    out["retrieval"]["label_in_top24"] = (
        f"{sum(r['label_rank'] <= 24 for r in tooled)}/{len(tooled)}"
    )
    by_kind = defaultdict(lambda: [0, 0, 0])
    for row in rows:
        k = by_kind[row["kind"]]
        k[0] += 1
        k[1] += row["legacy"]["correct"]
        k[2] += row["retrieval"]["correct"]
    out["by_kind"] = {
        k: {"n": v[0], "legacy": v[1], "retrieval": v[2]}
        for k, v in sorted(by_kind.items())
    }
    out["retrieval"]["broadened"] = sum(
        len(row["retrieval"]["stages"] or []) > 1 for row in rows
    )
    per = defaultdict(lambda: [0, 0, 0])
    for row in rows:
        per[row["label"]][0] += 1
        per[row["label"]][1] += row["legacy"]["correct"]
        per[row["label"]][2] += row["retrieval"]["correct"]
    out["per_tool"] = {
        k: {"n": v[0], "legacy": v[1], "retrieval": v[2]}
        for k, v in sorted(per.items())
    }
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--since", default="-30 days")
    b.add_argument("--per-tool", type=int, default=6)
    b.add_argument("--out", required=True)
    r = sub.add_parser("run")
    r.add_argument("cases")
    r.add_argument("--out", required=True)
    args = parser.parse_args()
    if args.cmd == "build":
        cases = build(args.since, args.per_tool)
        Path(args.out).write_text(json.dumps(cases, indent=1, ensure_ascii=False))
        print(f"{len(cases)} cases, {len(set(c['label'] for c in cases))} tools")
    else:
        from omarchy_ai.core import usage

        # A replay's Jev calls are not the assistant's: keep them beside the results.
        ledger = Path(args.out).with_suffix(".usage.jsonl")
        usage.path = lambda: ledger
        result = run(json.loads(Path(args.cases).read_text()))
        result["summary"] = summary(result)
        Path(args.out).write_text(json.dumps(result, indent=1, ensure_ascii=False))
        print(json.dumps(result["summary"], indent=1))


if __name__ == "__main__":
    main()
