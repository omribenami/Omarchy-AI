"""Discover the same typed capabilities the conversational assistant uses.

Workers call these through WorkContext.action, retaining the harness policy,
credential broker, cancellation and evidence instead of shelling out to tools
inside a second, incompatible sandbox.
"""

from __future__ import annotations

import re
from typing import Any

from .direct import DIRECT_ACTIONS

WORKFLOW_TOOLS = frozenset(
    {
        "composio",
        "connect_composio",
        "browser_task",
        "inspect_browser",
        "myapi",
        "myapi_gmail_search",
        "myapi_gmail_search_attachments",
        "myapi_gmail_download_attachment",
    }
)
READ_TOOLS = frozenset(
    {"find_skill", "load_skill", "list_skills", "list_files", "read_file"}
)


def schemas() -> dict[str, dict[str, Any]]:
    from ...execution.tools import MYAPI_TOOLS, TOOLS
    from ...execution import user_tools

    from ...composio import status

    allowed = DIRECT_ACTIONS | WORKFLOW_TOOLS | READ_TOOLS
    # Composio replaces the MyApi tools, as in the live catalog (2026-11-03: a
    # worker kept trying myapi_gmail_search, HTTP 522 each time).
    legacy = [] if status()["connected"] else MYAPI_TOOLS
    tools = [t for t in [*TOOLS, *legacy] if t["name"] in allowed]
    tools.extend(user_tools.schemas())
    # Runtime delegation and conversational lifecycle stay with the owner.
    return {
        t["name"]: t
        for t in tools
        if t["name"]
        not in {
            "start_task",
            "task_respond",
            "run_skill",
            "run_mission",
            "end_conversation",
            "use_tool",
        }
    }


def discover(query: str) -> list[dict[str, Any]]:
    terms = re.findall(r"\w+", query.casefold())
    tools = list(schemas().values())

    def score(tool: dict[str, Any]) -> int:
        text = (tool["name"] + " " + tool.get("description", "")).casefold()
        return sum(
            3 if term in tool["name"].casefold() else 1
            for term in terms
            if term in text
        )

    tools.sort(key=score, reverse=True)
    return tools[:8]
