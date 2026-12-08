"""Machine-readable worker handoff; process success is not task success."""

from __future__ import annotations

import json
import re

from .base import BLOCKED, DONE, FAILED, NEEDS_CODE_CHANGE, NEEDS_USER, Report

MARKER = "OMARCHY_REPORT:"
REPORT_RULES = """
Finish with OMARCHY_REPORT: followed by one JSON object (not inside a code fence):
{"status":"done|blocked|failed|needs_user|needs_code_change",
 "summary":"what actually happened, including remaining work",
 "question":null, "findings":["observed fact and its source"],
 "test_commands":["read-only assertion that exits nonzero if the result is wrong"]}
Use done only when the assignment is finished, never for a plan or a process still running.
Use needs_user with a specific question only for information or access you cannot obtain.
Use blocked for unfinished work another worker can continue. Keep all relevant paths and
identifiers in findings. Propose checks of the resulting state, never repeat the action
(sending, toggling, installing, etc.) as verification. Omarchy runs the checks through
its permission policy and independently judges whether they prove the acceptance criteria.
Place any other report sections BEFORE OMARCHY_REPORT.
"""


def parse_report(text: str, meta: dict) -> Report:
    """Reject malformed handoffs without inferring completion from prose."""
    matches = list(re.finditer(r"(?m)^OMARCHY_REPORT:\s*", text))
    try:
        if not matches:
            raise ValueError("missing OMARCHY_REPORT")
        data = json.loads(text[matches[-1].end() :].strip())
        if not isinstance(data, dict):
            raise ValueError("report must be an object")
        status = data.get("status")
        if status not in (DONE, BLOCKED, FAILED, NEEDS_USER, NEEDS_CODE_CHANGE):
            raise ValueError("invalid status")
        summary = data.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("missing summary")
        question = data.get("question")
        if status == NEEDS_USER and (
            not isinstance(question, str) or not question.strip()
        ):
            raise ValueError("needs_user requires a question")
        for key in ("findings", "test_commands"):
            values = data.get(key, [])
            if not isinstance(values, list) or any(
                not isinstance(v, str) for v in values
            ):
                raise ValueError(f"{key} must be a list of strings")
        return Report(
            status,
            claim=summary[:4000],
            question=question[:800]
            if isinstance(question, str) and status == NEEDS_USER
            else None,
            findings=[f[:1200] for f in data.get("findings", [])][:12],
            test_commands=[c for c in data.get("test_commands", []) if c.strip()][:8],
            meta=meta,
        )
    except (ValueError, TypeError) as exc:
        return Report(
            BLOCKED,
            claim=f"Worker handoff invalid ({exc}). Inspect existing work before continuing.\n{text[-2400:]}",
            meta={**meta, "failure_kind": "report_protocol"},
        )
