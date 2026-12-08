"""Small REST v3.1 adapter. Credentials never enter a tool argument or result.

One personal project per OS installation, protected by the same household
owner boundary as the former MyApi account. The random user ID survives key
rotation and reconnects. Writes are never retried by this transport.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from ..config import CONFIG_DIR
from ..core.statefile import locked

DIRECTORY = CONFIG_DIR / "composio"
BASE_URL = "https://backend.composio.dev/api/v3.1"
DASHBOARD = "https://dashboard.composio.dev/"
MAX_RESPONSE = 4 * 1024 * 1024


class ComposioError(Exception):
    pass


def _read() -> dict:
    try:
        data = json.loads((DIRECTORY / "project.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def status() -> dict:
    data = _read()
    return {
        "connected": bool(data.get("api_key") and data.get("session_id")),
        "dashboard_url": DASHBOARD,
    }


def refusal() -> str | None:
    from ..core import identities

    reason = identities.myapi_refusal()
    return reason.replace("MyApi", "Composio") if reason else None


def configure(key: str) -> dict:
    key = key.strip()
    if not key or len(key) > 1024 or any(c.isspace() for c in key):
        raise ComposioError("Composio issued an invalid credential. Sign in again.")
    with locked(DIRECTORY / "project.json"):
        previous = _read()
        user_id = previous.get("user_id") or "omarchy_" + secrets.token_hex(16)
        client = Client({"api_key": key, "user_id": user_id})
        if key.startswith("uak_"):
            info = client.request("GET", "/auth/session/info")
            user_id = (info.get("org_member") or {}).get("id")
            if not isinstance(user_id, str) or not user_id:
                raise ComposioError("Composio did not identify the signed-in user.")
        session = client.request(
            "POST",
            "/tool_router/session",
            {
                "user_id": user_id,
                "instant": False,
                "workbench": {"enable": False},
                "proxy_execute": {"enable": False},
                "manage_connections": {
                    "enable": True,
                    "enable_connection_removal": False,
                },
            },
        )
        session_id = session.get("session_id")
        if not isinstance(session_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]+", session_id
        ):
            raise ComposioError("Composio returned no valid session ID.")
        write_private(
            DIRECTORY / "project.json",
            {
                "api_key": key,
                "user_id": user_id,
                "session_id": session_id,
            },
        )
    return status()


def disconnect() -> dict:
    with locked(DIRECTORY / "login.json"), locked(DIRECTORY / "project.json"):
        write_private(DIRECTORY / "login.json", {"status": "cancelled"})
        previous = _read()
        write_private(DIRECTORY / "project.json", {"user_id": previous.get("user_id")})
    return status()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward a project key to a redirect target.


class Client:
    def __init__(
        self,
        project: dict | None = None,
        *,
        anonymous: bool = False,
        timeout: float = 30,
    ):
        self.project = project if project is not None else _read()
        self.timeout = timeout
        if not anonymous and not self.project.get("api_key"):
            raise ComposioError(
                "Connect your Composio project in Settings → Connections first."
            )

    def request(self, method: str, path: str, body: dict | None = None) -> dict:
        if not path.startswith("/") or path.startswith("//"):
            raise ComposioError("Invalid Composio endpoint.")
        headers = {"Content-Type": "application/json"}
        if self.project.get("api_key"):
            header = (
                "x-user-api-key"
                if self.project["api_key"].startswith("uak_")
                else "x-api-key"
            )
            headers[header] = self.project["api_key"]
        request = urllib.request.Request(
            BASE_URL + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.build_opener(_NoRedirect).open(
                request, timeout=self.timeout
            ) as response:
                raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise ComposioError(
                    "Composio returned too much data; narrow the request."
                )
            result = json.loads(raw)
        except urllib.error.HTTPError as exc:
            # Provider error bodies can echo credentials or user data.
            raise ComposioError(
                f"Composio HTTP {exc.code}; check project access, connection and request."
            ) from None
        except (OSError, ValueError) as exc:
            raise ComposioError(
                "Composio did not return a valid response; check connectivity."
            ) from exc
        if not isinstance(result, dict):
            raise ComposioError("Unexpected Composio response.")
        return result

    def session(
        self, suffix: str, body: dict | None = None, *, method: str = "POST"
    ) -> dict:
        sid = self.project.get("session_id")
        if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", sid):
            raise ComposioError("Reconnect the Composio project to create a session.")
        return self.request(method, f"/tool_router/session/{sid}/{suffix}", body)

    def toolkits(self, search: str = "", *, connected: bool = False) -> list[dict]:
        query = {"limit": "50", "search": search}
        if connected:
            query["is_connected"] = "true"
        result = self.session("toolkits?" + urllib.parse.urlencode(query), method="GET")
        return [
            {
                "slug": r.get("slug"),
                "name": r.get("name"),
                "connected": isinstance(r.get("connected_account"), dict)
                and r["connected_account"].get("status") == "ACTIVE",
                "is_no_auth": bool(r.get("is_no_auth")),
            }
            for r in result.get("items", [])
            if isinstance(r, dict)
        ]

    def authorize(self, toolkit: str) -> dict:
        result = self.session("link", {"toolkit": toolkit})
        url = str(result.get("redirect_url") or "")
        parsed = urllib.parse.urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.hostname
            not in {"connect.composio.dev", "app.composio.dev", "backend.composio.dev"}
            or parsed.username
            or parsed.password
        ):
            raise ComposioError("Composio returned an invalid connection URL.")
        return {
            "toolkit": toolkit,
            "url": url,
            "connected_account_id": result.get("connected_account_id"),
            "connected": False,
        }

    def search(self, request: str) -> dict:
        return self.session(
            "search",
            {"queries": [{"use_case": request}], "search_strategy": "tool_search"},
        )

    def schema(self, slug: str) -> dict:
        if not re.fullmatch(r"[A-Z0-9_]+", slug) or slug.startswith("COMPOSIO_"):
            raise ComposioError("Invalid app tool.")
        tool = self.request("GET", "/tools/" + slug)
        schema = tool.get("input_parameters")
        if not isinstance(schema, dict):
            raise ComposioError("Composio did not provide a full input schema.")
        return schema

    def execute(self, slug: str, arguments: dict[str, Any]) -> dict:
        if not re.fullmatch(r"[A-Z0-9_]+", slug) or slug.startswith("COMPOSIO_"):
            raise ComposioError("Only discovered app tools can be executed.")
        return self.session("execute", {"tool_slug": slug, "arguments": arguments})
