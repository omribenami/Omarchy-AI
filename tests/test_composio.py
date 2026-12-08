"""Offline contract and lifecycle tests for personal Composio connections."""

import datetime
import io
import json
import secrets
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from omarchy_ai.composio import auth, client, connections
from omarchy_ai.core import approvals, conversations, effects, pending_actions
from omarchy_ai.execution import composio_agent, dispatch, catalog, myapi_agent


class FakeComposio:
    def __init__(self):
        self.key = secrets.token_urlsafe(30)
        self.login_id = secrets.token_hex(16)
        self.linked = False
        self.service_active = False
        self.calls = []
        self.execute_response = {
            "result_type": "completed",
            "data": {"pages": [{"id": "page1", "title": "Trip"}]},
            "error": None,
        }
        self.slug = "NOTION_SEARCH"
        self.full_schema = True
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):  # noqa: N802
                self.handle_request()

            def do_POST(self):  # noqa: N802
                self.handle_request()

            def handle_request(self):
                body = json.loads(
                    self.rfile.read(int(self.headers.get("Content-Length", "0")))
                    or b"{}"
                )
                fake.calls.append((self.command, self.path, body, dict(self.headers)))
                data = fake.respond(self.path, body)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def respond(self, path, body):
        if path.endswith("/cli/create-session"):
            return {
                "id": self.login_id,
                "scope": "project",
                "status": "pending",
                "expiresAt": (
                    datetime.datetime.now(datetime.timezone.utc)
                    + datetime.timedelta(minutes=10)
                ).isoformat(),
            }
        if "/cli/get-session?" in path:
            return {
                "id": self.login_id,
                "status": "linked" if self.linked else "pending",
                "api_key": self.key if self.linked else None,
            }
        if path.endswith("/auth/session/info"):
            return {"org_member": {"id": "member1"}}
        if path.endswith("/tool_router/session"):
            return {"session_id": "trs_fixture"}
        if "/toolkits?" in path:
            return {
                "items": [
                    {
                        "slug": "notion",
                        "name": "Notion",
                        "is_no_auth": False,
                        "connected_account": {
                            "id": "ca_fixture",
                            "status": "ACTIVE" if self.service_active else "INITIATED",
                        },
                    }
                ]
            }
        if path.endswith("/link"):
            return {
                "redirect_url": "https://connect.composio.dev/link/ln_fixture",
                "connected_account_id": "ca_fixture",
            }
        if path.endswith("/search"):
            return {
                "success": True,
                "toolkit_connection_statuses": [
                    {"toolkit": "notion", "has_active_connection": self.service_active}
                ],
                "tool_schemas": {
                    self.slug: {
                        "toolkit": "notion",
                        "description": "Search pages"
                        if self.slug == "NOTION_SEARCH"
                        else "Create a page",
                        "input_schema": {
                            "type": "object",
                            "properties": {"query": {"type": "string"}},
                            "required": ["query"],
                        },
                        "hasFullSchema": self.full_schema,
                    }
                },
            }
        if "/tools/" in path:
            return {
                "input_parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                }
            }
        if path.endswith("/execute"):
            return self.execute_response
        raise AssertionError(path)


class ComposioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.api = FakeComposio()
        self.addCleanup(self.api.close)
        self.directory = Path(self.tmp.name) / "composio"
        self.patch(client, "DIRECTORY", self.directory)
        self.patch(
            client,
            "BASE_URL",
            f"http://127.0.0.1:{self.api.server.server_port}/api/v3.1",
        )
        self.patch(client, "refusal", Mock(return_value=None))
        self.patch(composio_agent, "refusal", Mock(return_value=None))
        self.patch(connections.identities, "owner", Mock(return_value=None))
        self.patch(connections, "send_link", Mock(return_value=1))
        self.patch(pending_actions, "PATH", Path(self.tmp.name) / "actions.json")
        self.patch(
            effects, "journal_path", lambda: Path(self.tmp.name) / "effects.jsonl"
        )
        self.patch(
            effects, "index_path", lambda: Path(self.tmp.name) / "effects-index.json"
        )

    def patch(self, target, name, value):
        patcher = patch.object(target, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def configured(self):
        client.configure(self.api.key)

    def login(self):
        with patch.object(auth.subprocess, "Popen") as spawn:
            result = auth.begin()
        self.assertNotIn(self.api.key, json.dumps(result))
        self.assertEqual(spawn.call_args.args[0][-1], "omarchy_ai.composio.auth")
        self.assertEqual(self.api.calls[-1][2]["scope"], "project")
        self.assertFalse(
            any(k.lower().endswith("api-key") for k in self.api.calls[-1][3])
        )
        return result

    def test_browser_login_to_service_authorization_and_jev_answer(self):
        login = self.login()
        self.assertIn(self.api.login_id, login["url"])
        self.assertTrue(auth.poll_once())
        self.assertFalse(client.status()["connected"])
        self.api.linked = True
        self.assertFalse(auth.poll_once())
        self.assertTrue(client.status()["connected"])
        self.assertFalse(auth.status()["pending"])
        self.assertEqual(
            (self.directory / "project.json").stat().st_mode & 0o777, 0o600
        )
        self.assertNotIn(self.api.key, (self.directory / "login.json").read_text())
        with patch.object(myapi_agent, "_choose", return_value=(self.api.slug, 0.99)):
            missing = composio_agent.run({"request": "Find my Trip page in Notion"})
        payload = json.loads(missing.message)
        self.assertFalse(payload["connected"])
        self.assertEqual(payload["phone_deliveries"], 1)
        self.assertFalse(any(p.endswith("/execute") for _, p, _, _ in self.api.calls))
        self.api.service_active = True
        answer = self.read_request()
        self.assertTrue(answer.ok, answer.message)
        self.assertIn("Trip", answer.message)
        executed = [b for _, p, b, _ in self.api.calls if p.endswith("/execute")]
        self.assertEqual(
            executed, [{"tool_slug": "NOTION_SEARCH", "arguments": {"query": "Trip"}}]
        )

    def read_request(self):
        with (
            patch.object(
                myapi_agent,
                "_choose",
                side_effect=[(self.api.slug, 0.99), ("done", 0.99)],
            ),
            patch.object(myapi_agent, "_yes", return_value=0.99),
            patch.object(myapi_agent, "_writes", return_value=False),
            patch.object(
                myapi_agent,
                "_observe",
                side_effect=lambda s, m, q, raw: json.loads(raw),
            ),
            patch.object(composio_agent, "_fill", return_value={"query": "Trip"}),
        ):
            return composio_agent.run({"request": "Find my Trip page"})

    def test_user_credential_uses_user_header_and_member_identity(self):
        self.api.key = "uak_" + secrets.token_urlsafe(24)
        self.login()
        self.api.linked = True
        auth.poll_once()
        call = next(c for c in self.api.calls if c[1].endswith("/tool_router/session"))
        headers = {k.lower(): v for k, v in call[3].items()}
        self.assertEqual(headers["x-user-api-key"], self.api.key)
        self.assertNotIn("x-api-key", headers)
        self.assertEqual(call[2]["user_id"], "member1")

    def test_login_expiry_wrong_session_and_disconnect_do_not_connect(self):
        self.login()
        data = auth._read()
        client.write_private(self.directory / "login.json", {**data, "expires": 1})
        self.assertFalse(auth.poll_once())
        self.assertIn("expired", auth.status()["error"])
        self.login()
        self.api.login_id = secrets.token_hex(16)
        self.api.linked = True
        self.assertFalse(auth.poll_once())
        self.assertFalse(client.status()["connected"])
        self.login()
        client.disconnect()
        self.assertFalse(auth.poll_once())
        self.assertFalse(client.status()["connected"])

    def test_incomplete_discovery_fetches_full_schema_before_execution(self):
        self.configured()
        self.api.service_active = True
        self.api.full_schema = False
        self.assertTrue(self.read_request().ok)
        paths = [p for _, p, _, _ in self.api.calls]
        self.assertLess(
            paths.index("/api/v3.1/tools/NOTION_SEARCH"),
            paths.index("/api/v3.1/tool_router/session/trs_fixture/execute"),
        )

    def test_http_success_with_tool_failure_is_not_success(self):
        self.configured()
        self.api.service_active = True
        self.api.execute_response = {
            "result_type": "failed",
            "data": {},
            "error": "missing scope",
        }
        result = self.read_request()
        self.assertFalse(result.ok)
        self.assertIn("missing scope", result.message)

    def test_pending_service_is_never_reported_connected(self):
        self.configured()
        result = connections.connect({"service": "Notion"})
        self.assertFalse(json.loads(result.message)["connected"])
        self.api.service_active = True
        self.assertTrue(
            json.loads(connections.connect({"service": "Notion"}).message)["connected"]
        )

    def test_external_write_requires_exact_approval_and_is_not_replayed(self):
        self.configured()
        self.api.service_active = True
        self.api.slug = "NOTION_CREATE_PAGE"
        cid = "composio-offline-" + secrets.token_hex(4)
        token = conversations.CURRENT.set(cid)
        self.addCleanup(conversations.CURRENT.reset, token)
        with (
            patch.object(conversations, "context", return_value=""),
            patch.object(conversations, "add_card") as card,
        ):
            prepared = self.read_request()
        self.assertIn("NOT run", prepared.message)
        action = pending_actions.waiting_in(cid)[0]
        self.assertEqual(action["tool"], "composio_execute")
        self.assertTrue(card.called)
        self.assertFalse(any(p.endswith("/execute") for _, p, _, _ in self.api.calls))
        args = action["arguments"]
        with patch.object(conversations, "add_card"):
            ok, message = myapi_agent.decide(
                action["id"], True, "on the phone", by="tap"
            )
            self.assertTrue(ok, message)
            again, _ = myapi_agent.decide(action["id"], True, "on the phone", by="tap")
            self.assertFalse(again)
        self.assertEqual(
            pending_actions.get(action["id"])["status"], pending_actions.DONE
        )
        with (
            effects.origin(pending_actions.origin_of(action)),
            approvals.approved_call("composio_execute", args, "tap"),
        ):
            self.assertTrue(composio_agent.execute(args).ok)
            self.assertTrue(composio_agent.execute(args).ok)
            self.assertIsNotNone(effects.lookup(pending_actions.effect_key(action)))
        self.assertEqual(
            sum(p.endswith("/execute") for _, p, _, _ in self.api.calls), 1
        )
        changed = {**args, "arguments": {"query": "different"}}
        with (
            approvals.approved_call("composio_execute", args, "tap"),
            patch.object(composio_agent, "_prepare") as hold,
        ):
            composio_agent.execute(changed)
            hold.assert_called_once()

    def test_confirmation_cards_distinguish_exact_payloads_and_hide_session_details(
        self,
    ):
        token = conversations.CURRENT.set("composio-cards-" + secrets.token_hex(4))
        self.addCleanup(conversations.CURRENT.reset, token)
        args = {
            "tool_slug": "NOTION_CREATE_PAGE",
            "arguments": {"title": "Trip"},
            "session_id": "trs_fixture",
        }
        with patch.object(conversations, "add_card") as card:
            composio_agent._prepare(args)
            composio_agent._prepare(args)
            composio_agent._prepare({**args, "arguments": {"title": "Budget"}})
        self.assertEqual(card.call_count, 2)
        cards = [call.args[1] for call in card.call_args_list]
        self.assertEqual(cards[0]["action"]["title"], "Notion Create Page")
        self.assertNotIn("trs_fixture", json.dumps(cards))
        self.assertEqual(cards[1]["action"]["fields"][0]["value"], "Budget")

    def test_uncertain_write_is_journaled_and_never_automatically_retried(self):
        self.configured()
        args = {
            "tool_slug": "NOTION_CREATE_PAGE",
            "arguments": {"query": "Trip"},
            "session_id": "trs_fixture",
        }
        with (
            effects.origin("composio-test-" + secrets.token_hex(8)),
            approvals.approved_call("composio_execute", args, "tap"),
            patch.object(
                client.Client,
                "execute",
                side_effect=client.ComposioError("network lost"),
            ) as execute,
        ):
            first = composio_agent.execute(args)
            second = composio_agent.execute(args)
        self.assertFalse(first.ok)
        self.assertEqual(json.loads(first.message)["status"], "uncertain")
        self.assertEqual(json.loads(second.message)["status"], "uncertain")
        execute.assert_called_once()

    def test_duplicate_login_poller_exits_without_waiting(self):
        import fcntl

        self.login()
        with (self.directory / "poller.lock").open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(auth, "poll_once") as poll:
                auth.poll()
                poll.assert_not_called()

    def test_auth_links_and_meta_tools_cannot_redirect_credentials_or_execute(self):
        self.configured()
        api = client.Client()
        for url in (
            "http://connect.composio.dev/a",
            "https://composio.dev.attacker.test/a",
            "https://app.composio.dev@attacker.test/a",
        ):
            with (
                patch.object(api, "session", return_value={"redirect_url": url}),
                self.assertRaises(client.ComposioError),
            ):
                api.authorize("notion")
        with self.assertRaises(client.ComposioError):
            api.execute("COMPOSIO_REMOTE_BASH_TOOL", {})

    def test_flux_delivers_link_only_to_owners_paired_online_phone(self):
        # No real Flux socket is touched.
        flux = Mock()
        flux.call.return_value = {
            "devices": [
                {"id": "owner", "paired": True, "online": True},
                {"id": "other", "paired": True, "online": True},
                {"id": "offline", "paired": True, "online": False},
            ]
        }
        with (
            patch("omarchy_ai.execution.flux_approve.Fluxd", return_value=flux),
            patch.object(connections.identities, "owner", return_value="me"),
            patch.object(connections.identities, "phones", return_value=["owner"]),
            patch("omarchy_ai.phone.flux_notify._enabled", return_value=True),
        ):
            self.assertEqual(
                _SEND_LINK("https://connect.composio.dev/link/fixture", "Notion"), 1
            )
        self.assertEqual(
            [c.args[0] for c in flux.call.call_args_list], ["state", "share.url"]
        )
        self.assertEqual(flux.call.call_args.args[1]["device"], "owner")

    def test_settings_and_tool_registry_expose_browser_login_without_key_input(self):
        from omarchy_ai.cli import settings

        with (
            patch.object(
                auth,
                "begin",
                return_value={"url": "https://dashboard.composio.dev/?cliKey=fixture"},
            ) as begin,
            patch.object(settings.sys, "stdin", io.StringIO("must not be read")),
        ):
            result = settings.cmd_composio(SimpleNamespace(command="connect-composio"))
        self.assertIn("url", result)
        begin.assert_called_once_with()
        for tools in (dispatch.registry_tools(False), catalog.declared(False)):
            self.assertTrue(
                {"composio", "connect_composio"} <= {t["name"] for t in tools}
            )
            self.assertNotIn("composio_execute", {t["name"] for t in tools})

    def test_connected_project_replaces_legacy_tools_on_every_catalog_path(self):
        self.configured()
        for declared in (
            dispatch.registry_tools(True),
            catalog.declared(True),
            list(catalog.catalog(True).values()),
        ):
            self.assertFalse(any(t["name"].startswith("myapi") for t in declared))
        self.assertNotIn("myapi(", catalog.signatures(True))

    def test_settings_does_not_reauthorize_an_active_service(self):
        from omarchy_ai.cli import settings

        self.configured()
        self.api.service_active = True
        result = settings.cmd_composio(
            SimpleNamespace(command="connect-composio-service", service="notion")
        )
        self.assertTrue(result["connected"])
        self.assertFalse(any(p.endswith("/link") for _, p, _, _ in self.api.calls))


_SEND_LINK = connections.send_link
