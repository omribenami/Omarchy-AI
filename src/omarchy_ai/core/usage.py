"""Provider-reported token usage: one JSON line per model response.

Until 2026-12-14 nothing kept what the providers report, so there was no
baseline for prompt or routing changes: Gemini Live sends usage_metadata
(prompt, response, cached and per-modality token counts) on its messages,
and Jev's Gateway response carries usage and cost; both were dropped.

usage.jsonl in STATE_DIR, appended, never read on a hot path. Each line:
{"at", "model", "kind", "session", "input", "output", ...extra}. Writing never
raises: a full disk or a read-only state dir only loses the line.
`summarize(lines)` is for scripts and reports.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

FILE_NAME = "usage.jsonl"
_lock = threading.Lock()


def path() -> Path:
    from ..config import STATE_DIR

    return Path(STATE_DIR) / FILE_NAME


def record(model: str, kind: str, input_tokens, output_tokens, **extra) -> None:
    line = {
        "at": round(time.time(), 3),
        "model": model,
        "kind": kind,
        "input": input_tokens,
        "output": output_tokens,
        **{k: v for k, v in extra.items() if v not in (None, [], {})},
    }
    try:
        target = path()
        with _lock:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
    except OSError as exc:
        log.debug("usage not recorded: %s", type(exc).__name__)


def _modalities(details) -> dict:
    out: dict = {}
    for d in details or []:
        name = getattr(getattr(d, "modality", None), "name", None) or str(
            getattr(d, "modality", "?")
        )
        out[name.lower()] = (out.get(name.lower()) or 0) + (
            getattr(d, "token_count", 0) or 0
        )
    return out


def gemini(session: str, model: str, metadata, kind: str = "live") -> None:
    """A Gemini Live usage_metadata (google.genai types.UsageMetadata)."""
    if metadata is None:
        return
    record(
        model,
        kind,
        getattr(metadata, "prompt_token_count", None),
        getattr(metadata, "response_token_count", None),
        session=session,
        total=getattr(metadata, "total_token_count", None),
        cached=getattr(metadata, "cached_content_token_count", None),
        tool_use=getattr(metadata, "tool_use_prompt_token_count", None),
        thoughts=getattr(metadata, "thoughts_token_count", None),
        input_by_modality=_modalities(getattr(metadata, "prompt_tokens_details", None)),
        output_by_modality=_modalities(
            getattr(metadata, "response_tokens_details", None)
        ),
    )


def jev(response: dict, kind: str = "evaluation") -> None:
    """A Jev Gateway response: its usage and the Gateway's cost."""
    if not isinstance(response, dict) or not isinstance(response.get("usage"), dict):
        return
    gateway = (response.get("providerMetadata") or {}).get("gateway") or {}
    record(
        str(response.get("model") or "jev"),
        kind,
        response["usage"].get("inputTokens"),
        response["usage"].get("outputTokens"),
        cost=gateway.get("cost"),
    )


def summarize(lines) -> dict:
    """Totals per (model, kind): calls, input, output, cost."""
    out: dict = {}
    for line in lines:
        key = f"{line.get('model')}/{line.get('kind')}"
        row = out.setdefault(key, {"calls": 0, "input": 0, "output": 0, "cost": 0.0})
        row["calls"] += 1
        row["input"] += line.get("input") or 0
        row["output"] += line.get("output") or 0
        row["cost"] += float(line.get("cost") or 0)
    return out
