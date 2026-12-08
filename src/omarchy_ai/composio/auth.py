"""Composio's official browser/CLI login protocol, scoped to a personal project.

Contract: @composio/client 0.1.0-alpha.76 resources/cli/cli.ts. Omarchy
initiates login and polls its own session; the browser only visits Composio.
There is no key-entry page, callback server or credential on a subprocess argv.
"""

from __future__ import annotations

import datetime
import fcntl
import json
import re
import subprocess
import sys
import time

from . import client
from ..core import identities
from ..core.statefile import locked


def _read() -> dict:
    try:
        data = json.loads((client.DIRECTORY / "login.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def status() -> dict:
    data = _read()
    pending = data.get("status") == "pending" and data.get("expires", 0) > time.time()
    return {"pending": bool(pending), "error": data.get("error", "")}


def begin(*, background: bool = True) -> dict:
    path = client.DIRECTORY / "login.json"
    with locked(path):
        data = _read()
        if (
            data.get("status") != "pending"
            or data.get("expires", 0) <= time.time()
            or data.get("owner") != identities.owner()
        ):
            response = client.Client({}, anonymous=True, timeout=8).request(
                "POST",
                "/cli/create-session",
                {"scope": "project", "source": "Omarchy AI"},
            )
            login_id = response.get("id")
            if not isinstance(login_id, str) or not re.fullmatch(
                r"[A-Za-z0-9_-]{16,128}", login_id
            ):
                raise client.ComposioError(
                    "Composio returned an invalid login session."
                )
            try:
                expiry = datetime.datetime.fromisoformat(
                    response["expiresAt"].replace("Z", "+00:00")
                ).timestamp()
            except (KeyError, ValueError, TypeError):
                raise client.ComposioError(
                    "Composio returned an invalid login expiry."
                ) from None
            data = {
                "id": login_id,
                "expires": min(expiry, time.time() + 600),
                "status": "pending",
                "owner": identities.owner(),
            }
            client.write_private(path, data)
    if background:
        subprocess.Popen(
            [sys.executable, "-m", "omarchy_ai.composio.auth"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    return {
        "connected": False,
        "pending": True,
        "url": "https://dashboard.composio.dev/?cliKey=" + data["id"],
        "expires_in": max(0, int(data["expires"] - time.time())),
        "note": "Sign in to Composio and authorize your project. Omarchy will finish connecting automatically.",
    }


def poll_once() -> bool:
    """Return whether login still needs polling; persist only sanitized status."""
    path = client.DIRECTORY / "login.json"
    with locked(path):
        data = _read()
        if data.get("status") != "pending":
            return False
        if (
            data.get("expires", 0) <= time.time()
            or data.get("owner") != identities.owner()
        ):
            client.write_private(
                path, {"status": "expired", "error": "Login expired. Connect again."}
            )
            return False
        try:
            response = client.Client({}, anonymous=True).request(
                "GET", "/cli/get-session?id=" + data["id"]
            )
            if response.get("id") != data["id"]:
                raise client.ComposioError(
                    "Composio returned a different login session."
                )
            if response.get("status") == "pending":
                return True
            key = response.get("api_key")
            if (
                response.get("status") != "linked"
                or not isinstance(key, str)
                or not key
            ):
                raise client.ComposioError("Composio did not confirm the login.")
            client.configure(key)
        except client.ComposioError as exc:
            client.write_private(path, {**data, "status": "failed", "error": str(exc)})
            return False
        client.write_private(path, {"status": "connected"})
        return False


def poll() -> None:
    # Multiple Settings/chat clicks share one poller. No authentication is
    # initiated here; it only completes the login the user already requested.
    client.DIRECTORY.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (client.DIRECTORY / "poller.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        while poll_once():
            time.sleep(3)


if __name__ == "__main__":
    poll()
