"""Connection links shared by settings, conversations and the Flux phone."""

from __future__ import annotations

import json

from . import client
from ..core import conversations, identities
from ..execution.actions.base import ActionResult


def send_link(url: str, title: str) -> int:
    """Flux's public share.url opens a real tappable link on paired phones."""
    from ..execution.flux_approve import Fluxd
    from ..phone import flux_notify

    if not flux_notify._enabled():
        return 0
    owner = identities.owner()
    allowed = identities.phones(owner) if owner else None
    if owner and not allowed:
        return 0
    sent = 0
    try:
        flux = Fluxd(timeout=2)
        try:
            for device in flux.call("state", {}, timeout=5).get("devices", []):
                if not device.get("paired") or not device.get("online"):
                    continue
                if allowed is not None and device.get("id") not in allowed:
                    continue
                flux.call("share.url", {"device": device["id"], "url": url}, timeout=5)
                sent += 1
        finally:
            flux.close()
    except (OSError, ValueError):
        pass
    return sent


def setup_link() -> dict:
    from .auth import begin

    result = begin()
    result["phone_deliveries"] = send_link(result["url"], "Connect Composio")
    return result


def service_link(
    api: client.Client, toolkit: str, *, request: str = ""
) -> ActionResult:
    result = api.authorize(toolkit)
    url = result["url"]
    result["phone_deliveries"] = send_link(url, f"Connect {toolkit}")
    result["request"] = request
    result["note"] = (
        "Connection pending. Open the link, authorize the service, then say connected to resume the original request."
    )
    cid = conversations.CURRENT.get()
    if cid:
        conversations.add_card(
            cid,
            {
                "kind": "result",
                "event": "waiting_user",
                "text": f"Connect {toolkit}: {url}\n{result['note']}\nRequest: {request}",
            },
        )
    return ActionResult(True, json.dumps(result), harness=True)


def connect(args: dict) -> ActionResult:
    if reason := client.refusal():
        return ActionResult(False, reason, harness=True)
    try:
        if not client.status()["connected"]:
            return ActionResult(True, json.dumps(setup_link()), harness=True)
        service = str(args.get("service") or "").strip()
        api = client.Client()
        if not service:
            return ActionResult(
                True,
                json.dumps(
                    {
                        "connected": True,
                        "services": api.toolkits(connected=True),
                        "note": "Which service would you like to connect?",
                    }
                ),
            )
        choices = api.toolkits(service)
        exact = [
            t
            for t in choices
            if service.casefold()
            in (str(t.get("slug")).casefold(), str(t.get("name")).casefold())
        ]
        if len(exact) == 1:
            toolkit = exact[0]
        elif len(choices) == 1:
            toolkit = choices[0]
        else:
            return ActionResult(
                True,
                json.dumps(
                    {
                        "choices": [
                            {"slug": t.get("slug"), "name": t.get("name")}
                            for t in choices
                        ],
                        "note": "Choose a specific service (Google has separate Gmail, Calendar and Drive connections).",
                    }
                ),
            )
        if toolkit.get("connected") or toolkit.get("is_no_auth"):
            return ActionResult(
                True, json.dumps({"connected": True, "service": toolkit["slug"]})
            )
        return service_link(api, toolkit["slug"])
    except client.ComposioError as exc:
        return ActionResult(False, str(exc), harness=True)
