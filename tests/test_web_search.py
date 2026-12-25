"""Questions about public facts are answered by a search API, not the browser."""

import json
import unittest
from unittest.mock import patch

import no_live_desktop  # noqa: F401 -- run alone too: no real notification, push or desktop command
from omarchy_ai.config import Config
from omarchy_ai.execution import provenance, web_search
from omarchy_ai.execution.actions import ActionResult
from omarchy_ai.execution.verified_input import InputGuard
from omarchy_ai.voice.omarchy import GatewayError
from omarchy_ai.voice.switchboard import Context, Switchboard

GOAL = {"url": "https://www.google.com", "goal": "Find the Rovers game result"}


class SearchTests(unittest.TestCase):
    def search(self, reply):
        class Client:
            sent = None

            def __init__(self, config):
                pass

            def _request(self, path, body, content_type, *, timeout):
                Client.sent = json.loads(body)
                if isinstance(reply, Exception):
                    raise reply
                return json.dumps(
                    {"choices": [{"message": {"content": reply}}]}
                ).encode()

        with (
            patch("omarchy_ai.config.load_config", return_value=Config()),
            patch("omarchy_ai.voice.omarchy.GatewayClient", Client),
        ):
            return web_search.web_search({"query": "Did Rovers  win today?"}), Client

    def test_the_answer_comes_back_without_citation_marks(self):
        result, client = self.search("No, they lost 104-107.[1][2] From ESPN. [3]")
        self.assertEqual(
            (result.ok, result.message), (True, "No, they lost 104-107. From ESPN.")
        )
        self.assertEqual(client.sent["messages"][1]["content"], "Did Rovers win today?")
        self.assertRegex(client.sent["messages"][0]["content"], r"now \w+ \d{4}-\d\d")

    def test_no_answer_and_no_service_send_her_to_the_browser(self):
        for reply in (
            "NOT_FOUND: only last week's game.",
            "",
            GatewayError("timed out"),
        ):
            result, _ = self.search(reply)
            self.assertFalse(result.ok)
            self.assertIn("browser_task", result.message)
            self.assertNotIn("NOT_FOUND", result.message)

    def test_an_empty_query_is_not_sent(self):
        self.assertFalse(web_search.web_search({"query": " "}).ok)


class RoutingTests(unittest.TestCase):
    def review(self, lookup, args=GOAL, calls=(), failed=()):
        class Jev:
            asked = None

            def ask(self, state, questions, **_):
                Jev.asked = questions
                return {
                    "route": {"choice": "execute", "p": 0.95},
                    "matches": {"p": 0.95},
                    "gap": {"choice": "none", "p": 0.9},
                    "lookup": {"p": lookup},
                }

        context = Context("did they win?", [], None, list(calls))
        context.failed_tools = frozenset(failed)
        with patch("omarchy_ai.execution.user_tools.schemas", return_value=[]):
            return Switchboard(Jev()).review("browser_task", args, context), Jev.asked

    def test_a_question_goes_to_the_search_with_her_goal_and_the_users_words(self):
        verdict, _ = self.review(0.95)
        self.assertEqual((verdict.action, verdict.tool), ("reroute", "web_search"))
        self.assertIn("Rovers game result", verdict.args["query"])
        self.assertIn("did they win?", verdict.args["query"])

    def test_a_site_to_open_or_use_stays_in_the_browser(self):
        verdict, _ = self.review(0.14)
        self.assertEqual((verdict.action, verdict.tool), ("execute", "browser_task"))

    def test_the_browser_is_free_after_a_search_or_on_an_open_page(self):
        for kwargs in (
            {"calls": [("web_search", {"query": "x"})]},
            {"failed": ["web_search"]},
            {"args": {**GOAL, "resume": True}},
            {"args": {**GOAL, "files": ["/tmp/a.png"]}},
        ):
            verdict, asked = self.review(0.99, **kwargs)
            self.assertEqual(verdict.tool, "browser_task", kwargs)
            self.assertNotIn("lookup", asked)


class PrivacyTests(unittest.TestCase):
    def run_search(self, query, source, content):
        guard, ran = InputGuard(), []
        guard.taint.heard("what is on my mind")
        if content:
            guard.taint.mark(source, content)

        def execute(name, args):
            ran.append(args["query"])
            return ActionResult(True, "found")

        return guard.run(execute, "web_search", {"query": query}), ran

    def test_words_of_private_content_are_not_sent(self):
        result, ran = self.run_search(
            "Zyxelborough settlement", "external:gmail", "The Zyxelborough settlement."
        )
        self.assertFalse(result.ok)
        self.assertEqual(ran, [])
        self.assertIn("zyxelborough", result.message)

    def test_a_follow_up_on_public_results_runs(self):
        source = provenance.of("web_search", {"query": "x"})
        self.assertEqual(source, provenance.PUBLIC_SEARCH)
        self.assertTrue(provenance.untrusted(source))
        result, ran = self.run_search(
            "Zyxelborough final score", source, "Zyxelborough won."
        )
        self.assertTrue(result.ok)
        self.assertEqual(len(ran), 1)


if __name__ == "__main__":
    unittest.main()
