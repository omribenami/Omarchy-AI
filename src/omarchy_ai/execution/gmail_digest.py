"""Gmail results as she reads them: a provider's nested message list, and a
compact digest of each message (sender, date, subject, thread, links,
attachment ids and its text, shortened evenly to fit).

Used for Composio's Gmail results (execution/decisions.py `_observe`).
"""

from __future__ import annotations

import base64
import html
import json
import re


def gmail_messages(value: object) -> list:
    """Find a provider's nested Gmail message list without assuming wrappers."""
    if isinstance(value, dict):
        messages = value.get("messages")
        if isinstance(messages, list):
            return messages
        for child in value.values():
            found = gmail_messages(child)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = gmail_messages(child)
            if found:
                return found
    return []


# The whole digest stays under the result refinement threshold (16k chars,
# voice/result_refinement.py), so she gets every message whole rather than a
# record Jev picks from the raw payload. 2026-09-30 13:29-13:35: from ~1 MB
# per search it picked the first message's attachment list or its headers,
# six searches in a row.
DIGEST_CHARS = 14_000


def _links(payload: object) -> list[str]:
    """The links in a message's HTML parts, unescaped. 2026-11-03: a Concur
    sign-in email's only link was in its HTML; the plain text had none, so
    she could not sign in."""
    links: list[str] = []
    parts = [payload] if isinstance(payload, dict) else []
    while parts:
        part = parts.pop(0)
        parts.extend(p for p in part.get("parts") or [] if isinstance(p, dict))
        data = (
            (part.get("body") or {}).get("data")
            if part.get("mimeType") == "text/html"
            else None
        )
        if not isinstance(data, str):
            continue
        try:
            text = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode(
                "utf-8", "replace"
            )
        except ValueError:
            continue
        for href in re.findall(r"""href\s*=\s*["']([^"']+)["']""", text, re.I):
            href = html.unescape(href).strip()
            if href.lower().startswith(("http://", "https://")) and href not in links:
                links.append(href)
    return links[:10]


def gmail_digest(messages: list) -> list[dict]:
    """Each message as she needs it: who, when, what, the thread to reply in,
    its links and attachment ids, and its text, shortened evenly to fit."""
    rows: list[dict] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        preview = message.get("preview")
        if not isinstance(preview, dict):
            preview = {}
        listed = [
            a
            for a in message.get("attachmentList") or []
            if isinstance(a, dict) and a.get("filename")
        ]
        attachments = [a["filename"] for a in listed]
        links = _links(message.get("payload"))
        rows.append(
            {
                "message_id": message.get("messageId") or message.get("id"),
                "thread_id": message.get("threadId"),
                "date": message.get("messageTimestamp"),
                "from": message.get("sender"),
                "to": message.get("to"),
                "subject": message.get("subject") or preview.get("subject"),
                "unread": "UNREAD" in (message.get("labelIds") or []),
                "sent": "SENT" in (message.get("labelIds") or []),  # the user wrote it
                "attachments": attachments[:10],
                **(
                    {
                        "attachment_ids": {
                            a["filename"]: a["attachmentId"]
                            for a in listed[:10]
                            if a.get("attachmentId")
                        }
                    }
                    if any(a.get("attachmentId") for a in listed)
                    else {}
                ),
                **({"links": links} if links else {}),
                "text": " ".join(
                    str(message.get("messageText") or preview.get("body") or "").split()
                ),
            }
        )
    if rows:
        fixed = sum(
            len(json.dumps({**row, "text": ""}, ensure_ascii=False)) for row in rows
        )
        room = max(200, (DIGEST_CHARS - fixed) // len(rows))
        for row in rows:
            if len(row["text"]) > room:
                row["text"] = row["text"][:room] + "…"
    return rows
