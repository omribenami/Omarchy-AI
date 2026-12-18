"""The phone-push transport of the outbox (core/outbox.py), through Flux,
and send_files(): files pushed onto the phone itself (the send_to_phone tool).

Flux shows a notification on its paired phone for fluxd's `notify.send`
(the call behind `flux-cli notify TITLE BODY`). Nothing calls this module to
tell the user something: the outbox decides whether a message goes to the
phone (the user is away from the desk, the phone page is open, or it is
urgent) and calls deliver() off its caller's thread.

Best effort: without Flux, or with no phone connected, nothing happens.
`flux_notifications: false` in config.yaml turns it off.
"""

from __future__ import annotations

import logging
import threading

log = logging.getLogger(__name__)


def _enabled() -> bool:
    try:
        from ..config import load_config
        return bool(getattr(load_config(), "flux_notifications", True))
    except Exception:  # noqa: BLE001 -- a notification must never break its caller
        return True


def _masked(text: str) -> str:
    """A phone notification never carries a saved secret (execution/passwords.py)."""
    from ..execution.passwords import for_speech
    return for_speech(text)


def _titled(title: str, kind: str) -> str:
    """The title as the phone shows it (deliver adds the marker)."""
    marker = "Omarchy AI · Approval: " if kind == "approval" else "Omarchy AI · "
    return title if title.startswith(marker) else marker + title.removeprefix("Omarchy AI · ")


def deliver(title: str, body: str = "", kind: str = "other", devices: list[str] | None = None) -> int:
    """Sends now and returns how many phones got it (for tests and callers that wait)."""
    from ..execution.flux_approve import Fluxd
    title, body = _titled(_masked(title), kind), _masked(body)
    try:
        fluxd = Fluxd(timeout=2)
    except OSError:
        return 0  # no Flux on this computer
    sent = 0
    try:
        connected = fluxd.call("state", {}, timeout=5).get("devices") or []
        for device in connected:
            if not (device.get("paired") and device.get("online")) or (devices and device.get("id") not in devices):
                continue
            try:
                fluxd.call("notify.send", {"device": device["id"], "title": title[:120], "body": body[:600]}, timeout=5)
                sent += 1
            except OSError as exc:
                log.info("flux notify: %s did not take it: %s", device.get("name"), exc)
    except (OSError, ValueError) as exc:
        log.info("flux notify: fluxd did not answer: %s", exc)
    finally:
        fluxd.close()
    return sent


# --- files onto the phone itself (the send_to_phone tool) ----------------------
# fluxd's `share.files` (the call behind `flux-cli share FILE`) pushes files
# to a paired phone, where Flux saves them as downloads -- outside any chat.
# Conversation 2026-12-17 16:01-16:20: asked to send an STL "to my device via
# Flux", she re-posted it into the chat with share_file four times and said
# it had reached the phone.
SEND_WAIT = 20.0  # seconds to watch the transfer before answering
_PHONE_TYPES = ("phone", "tablet")


def _pick_phone(devices: list[dict], wanted: str = "") -> tuple[dict | None, str]:
    """The paired, online phone to send to (by name or id when `wanted`), or
    (None, why not)."""
    paired = [d for d in devices if d.get("paired")]
    online = [d for d in paired if d.get("online")]
    if wanted:
        key = wanted.strip().lower()
        named = [d for d in paired if key in (str(d.get("id", "")).lower(), str(d.get("name", "")).lower())]
        if not named:
            names = ", ".join(str(d.get("name")) for d in paired) or "none"
            return None, f"no paired Flux device is called {wanted!r} (paired: {names})"
        if not named[0].get("online"):
            return None, f"{named[0].get('name')} is paired but not connected to Flux right now"
        return named[0], ""
    for kind in _PHONE_TYPES:
        for device in online:
            if str(device.get("type") or "").lower() == kind:
                return device, ""
    others = [d for d in online if str(d.get("type") or "").lower() not in ("desktop", "laptop")]
    if others:
        return others[0], ""
    if paired:
        return None, "the phone is paired with Flux but not connected right now"
    return None, "no phone is paired with Flux"


def send_files(paths: list[str], device: str = "", wait: float = SEND_WAIT, *, poll: float = 1.0) -> tuple[bool, str]:
    """Push existing files to the paired phone through fluxd and watch the
    transfers for up to `wait` seconds. (ok, what happened): ok only when
    fluxd took the files; the text says whether they arrived, failed or are
    still on the way."""
    import time
    from ..execution.flux_approve import Fluxd
    try:
        fluxd = Fluxd(timeout=2)
    except OSError:
        return False, "Not sent: Flux (fluxd) is not running on this computer."
    try:
        try:
            state = fluxd.call("state", {}, timeout=5)
        except (OSError, ValueError) as exc:
            return False, f"Not sent: fluxd did not answer ({exc})."
        phone, why = _pick_phone(state.get("devices") or [], device)
        if phone is None:
            return False, f"Not sent: {why}."
        name = str(phone.get("name") or "the phone")
        try:
            reply = fluxd.call("share.files", {"device": phone["id"], "paths": list(paths)}, timeout=10)
        except (OSError, ValueError) as exc:
            return False, f"Not sent: Flux refused to send to {name}: {exc}."
        ids = [str(i) for i in reply.get("transfers") or []]
        files = ", ".join(p.rsplit("/", 1)[-1] for p in paths)
        deadline = time.monotonic() + max(0.0, wait)
        seen: dict[str, dict] = {}
        while ids:
            try:
                transfers = fluxd.call("state", {}, timeout=5).get("transfers") or []
            except (OSError, ValueError):
                break
            seen = {str(t.get("id")): t for t in transfers if str(t.get("id")) in ids}
            states = [str(seen.get(i, {}).get("state") or "queued") for i in ids]
            if all(s in ("done", "failed", "canceled") for s in states) or time.monotonic() >= deadline:
                break
            time.sleep(poll)
        failed = [t for t in seen.values() if t.get("state") in ("failed", "canceled")]
        done = [t for t in seen.values() if t.get("state") == "done"]
        if failed:
            detail = "; ".join(f"{t.get('name')}: {t.get('error') or t.get('state')}" for t in failed)
            got = f" ({len(done)} of {len(ids)} arrived)" if done else ""
            return False, f"Flux could not send to {name}: {detail}{got}."
        if ids and len(done) == len(ids):
            return True, f"Sent to {name} through Flux: {files}. The phone received it (Flux saves it in its downloads)."
        size = sum(int(t.get("size") or 0) for t in seen.values())
        part = sum(int(t.get("done") or 0) for t in seen.values())
        progress = f" ({part * 100 // size}% so far)" if size else ""
        return True, (f"Flux is sending {files} to {name}{progress}; it has not arrived yet, so do not say it was "
                      "received. Flux on the phone shows the transfer.")
    finally:
        fluxd.close()
