"""Pictures and pages shown on the phone, kept in the chat itself.

The call screen's display events (display.py) are drawn only by the voice view. Live 2026-12-26
16:08: in a typed chat the pictures went to that view, she said "you can see them now", and the user
had nothing. Each picture is fetched here, so an address that has none is found before she says so,
and is stored as an attachment: the typed chat shows it now, and a call's pictures are there later.
"""

from __future__ import annotations

import base64
import io
import ipaddress
import logging
import re
import socket
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, urlsplit

log = logging.getLogger(__name__)

FETCH_SECONDS = 6
MAX_BYTES = 12 * 1024 * 1024
SIDE = 1280
UNCHECKED = b""  # the site would not say: it may still open on the phone
_SECRET = re.compile(
    r"token|secret|password|passwd|signature|api_?key|^key$|^auth", re.I
)


def _public(url: str) -> bool:
    """Every address of the host is on the public internet: a picture's address can come from
    outside content, and must not reach into the home network."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    found = socket.getaddrinfo(
        parts.hostname, parts.port or 443, type=socket.SOCK_STREAM
    )
    return all(
        ipaddress.ip_address(str(item[4][0]).partition("%")[0]).is_global
        for item in found
    )


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _public(newurl):
            raise urllib.error.URLError("redirected off the public internet")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _jpeg(raw: bytes) -> bytes:
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as source:
        picture = source.convert("RGB")
    picture.thumbnail((SIDE, SIDE))
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=85)
    return out.getvalue()


def _load(src: str) -> bytes | None:
    """The picture as a JPEG, UNCHECKED, or None when there is no picture at that address."""
    try:
        if src.startswith("data:"):
            return _jpeg(base64.b64decode(src.partition(",")[2]))
        if not _public(src):
            return UNCHECKED
        request = urllib.request.Request(
            src, headers={"User-Agent": "Mozilla/5.0", "Accept": "image/*"}
        )
        with urllib.request.build_opener(_Redirect).open(
            request, timeout=FETCH_SECONDS
        ) as reply:
            raw = reply.read(MAX_BYTES + 1)
        return _jpeg(raw) if len(raw) <= MAX_BYTES else UNCHECKED
    except urllib.error.HTTPError as exc:
        return None if exc.code in (400, 404, 410) else UNCHECKED
    except socket.gaierror:
        return None
    except (TimeoutError, urllib.error.URLError):
        return UNCHECKED
    except Exception:  # noqa: BLE001 -- PIL raises many kinds: what came back is not a picture
        return None


def load(events: list[dict]) -> list[bytes | None]:
    """Each picture of a display (display.events), in order: see _load."""
    sources = [str(image.get("src") or "") for image in events[0].get("images") or []]
    for event in events[1:]:
        sources[event["index"]] = event["src"]
    if not sources:
        return []
    with ThreadPoolExecutor(6, thread_name_prefix="chat-media") as pool:
        return list(pool.map(_load, sources))


def _speakable(url: str) -> bool:
    """The address carries no credential, so it can stand in a saved chat."""
    parts = urlsplit(url)
    return not parts.username and not any(
        _SECRET.search(name) for name, _ in parse_qsl(parts.query)
    )


def keep(
    cid: str, events: list[dict], pictures: list[bytes | None] | None = None
) -> int:
    """Put a display into the chat; how many pictures and links it got."""
    from ..core import conversations

    head = events[0]
    if head.get("type") != "omarchy.display" or not conversations.exists(cid):
        return 0
    title = str(head.get("title") or "")
    pictures = load(events) if pictures is None else pictures
    stored, links = [], []
    for number, (image, picture) in enumerate(
        zip(head.get("images") or [], pictures), 1
    ):
        caption = str(image.get("caption") or "")
        if picture:
            name = " ".join(
                re.sub(
                    r"[/\\:]", " ", f"{number} {caption or title or 'picture'}"
                ).split()
            )
            stored.append(
                conversations.store_attachment(
                    cid, name[:80] + ".jpg", "image/jpeg", picture, untrusted=True
                )
            )
        elif picture == UNCHECKED and image.get("src") and _speakable(image["src"]):
            links.append(f"{number}. {caption} {image['src']}".replace("  ", " "))
    if head.get("url") and _speakable(head["url"]):
        links.append(f"{title}: {head['url']}" if title else head["url"])
    size = conversations.MAX_ATTACHMENTS_PER_TURN
    for start in range(0, len(stored), size):
        conversations.add_line(
            cid,
            "assistant",
            title if not start else "",
            stored[start : start + size],
            separate=True,
        )
    if links:
        conversations.add_line(cid, "assistant", "\n".join(links), separate=True)
    conversations.flush(cid)
    return len(stored) + len(links)
