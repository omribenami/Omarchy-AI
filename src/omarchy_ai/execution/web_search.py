"""Answers from the web through the AI Gateway, without opening a browser.

Use browser_task when the user wants to view or interact with a page.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime

from .actions.base import ActionResult

log = logging.getLogger(__name__)

SECONDS = 20.0
_NOT_FOUND = "NOT_FOUND"
_SYSTEM = (
    "You search the web for a voice assistant. It is now {now} ({zone}). Answer the question from current search "
    "results in one to four plain sentences: the answer itself first, with exact figures, names and dates as "
    "published, then the name of the site it is from. Read 'today', 'tonight' and 'tomorrow' by the time given. No "
    "markdown and no addresses. If the results do not answer it, start with NOT_FOUND and say what they do show; "
    "never guess."
)
_CITATION = re.compile(r"\s*\[\d+\]")


def web_search(args: dict) -> ActionResult:
    from ..config import load_config
    from ..voice.omarchy import GatewayClient, GatewayError

    query = " ".join(str((args or {}).get("query") or "").split())[:500]
    if not query:
        return ActionResult(False, "web_search needs a query", harness=True)
    config = load_config()
    now = datetime.now().astimezone()
    body = {
        "model": config.web_search_model,
        "max_tokens": 500,
        "messages": [
            {
                "role": "system",
                "content": _SYSTEM.format(
                    now=now.strftime("%A %Y-%m-%d %H:%M"), zone=now.tzname() or "local"
                ),
            },
            {"role": "user", "content": query},
        ],
    }
    try:
        raw = GatewayClient(config)._request(
            "/chat/completions",
            json.dumps(body).encode(),
            "application/json",
            timeout=SECONDS,
        )
        text = str(json.loads(raw)["choices"][0]["message"]["content"] or "")
    except (GatewayError, OSError, ValueError, LookupError, TypeError) as error:
        log.warning("web search failed: %s", str(error)[:300])
        return ActionResult(
            False,
            f"The web search did not work ({str(error)[:160]}). Use browser_task for this question.",
            harness=True,
        )
    text = _CITATION.sub("", text).strip()
    if not text or _NOT_FOUND in text[:40]:
        found = text.replace(_NOT_FOUND, "").strip(" .:-\n")
        return ActionResult(
            False,
            f"The web search did not find the answer. {found}\nTry browser_task once.",
        )
    return ActionResult(True, text)
