"""What the phone call's screen shows in front of the voice view (Flux's call panel).

`events(args)` turns a request into the data-channel events of one display:

    {"title": "Pikachu models", "images": [{"src": "https://.../1.jpg", "caption": "Low-Poly Pikachu"},
                                           {"path": "/home/me/snap.jpg", "caption": "The bed now"}]}
    {"title": "Phone stand", "url": "http://forge.lan:8484/?display=phone&kiosk=1"}
    {"close": true}

Web images stay links (http/https). A picture file of this computer is shrunk to a small JPEG and
sent inline, each in its own event (`omarchy.display.image`), because one data-channel message
carries at most 64 KB (aiortc). The phone shows images numbered 1..N, so the user can say "number 2".
"""

from __future__ import annotations

import base64
import io
import os
import re
import stat
from pathlib import Path
from typing import Any

MAX_IMAGES = 12
INLINE_BYTES = 45_000  # one inline picture, base64 included, stays well under 64 KB
_URL = re.compile(r"https?://[^\s\"'<>]{1,2000}")
_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


class DisplayError(ValueError):
    pass


def _text(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _inline(path: str) -> str:
    """A local picture as a data: URI of at most INLINE_BYTES."""
    from PIL import Image

    p = Path(os.path.expanduser(path))
    try:
        st = p.stat()
    except OSError:
        raise DisplayError(f"no such picture: {path}") from None
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_uid != os.getuid()
        or p.suffix.lower() not in _IMAGE_SUFFIXES
    ):
        raise DisplayError(f"not a picture file of this user: {path}")
    if st.st_size > 40_000_000:
        raise DisplayError(f"picture too large: {path}")
    try:
        with Image.open(p) as source:
            img = source.convert("RGB")
            for side, quality in ((720, 70), (560, 62), (420, 55), (320, 50)):
                small = img.copy()
                small.thumbnail((side, side))
                out = io.BytesIO()
                small.save(out, "JPEG", quality=quality, optimize=True)
                uri = (
                    "data:image/jpeg;base64,"
                    + base64.b64encode(out.getvalue()).decode()
                )
                if len(uri) <= INLINE_BYTES:
                    return uri
    except OSError as exc:
        raise DisplayError(f"cannot read the picture {path}: {exc}") from None
    raise DisplayError(f"picture too detailed to send: {path}")


def events(args: dict) -> list[dict]:
    if not isinstance(args, dict):
        raise DisplayError("display needs a JSON object")
    if args.get("close"):
        return [{"type": "omarchy.display.close"}]
    title = _text(args.get("title"), 120)
    url = str(args.get("url") or "").strip()
    raw = args.get("images") or []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, list):
        raise DisplayError("images must be a list")
    if url and not _URL.fullmatch(url):
        raise DisplayError("display needs an http(s) url")
    if not url and not raw:
        raise DisplayError("display needs a url or images")
    images: list[dict[str, str]] = []
    local: list[tuple[int, str, str]] = []
    for item in raw[:MAX_IMAGES]:
        item = {"src": item} if isinstance(item, str) else item
        if not isinstance(item, dict):
            raise DisplayError("each image is a url, a path, or {src|path, caption}")
        src = str(item.get("src") or item.get("url") or "").strip()
        path = str(item.get("path") or "").strip()
        if src and not _URL.fullmatch(src):
            path, src = path or src, ""
        if not src and not path:
            raise DisplayError("an image has no src or path")
        caption = _text(item.get("caption"), 160)
        if not src:  # a picture of this computer: sent inline in its own event below
            local.append((len(images), path, caption))
        images.append({"src": src, "caption": caption})
    head: dict[str, Any] = {"type": "omarchy.display", "title": title}
    if url:
        head["url"] = url
    urls = args.get("urls") or {}
    if not isinstance(urls, dict):
        raise DisplayError("urls must map lan and tailscale to http(s) urls")
    if urls:
        if not url or any(
            k not in ("lan", "tailscale")
            or not isinstance(v, str)
            or not _URL.fullmatch(v)
            for k, v in urls.items()
        ):
            raise DisplayError(
                "urls must map lan and tailscale to http(s) urls alongside url"
            )
        head["urls"] = urls
    if images:
        head["images"] = images
    out = [head]
    for index, path, caption in local:
        out.append(
            {
                "type": "omarchy.display.image",
                "index": index,
                "src": _inline(path),
                "caption": caption,
            }
        )
    return out
