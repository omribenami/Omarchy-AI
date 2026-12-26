"""tool_routing "retrieval": ranked shortlists for Jev, request-only use_tool,
and a switchboard "the tool for this is X" run in-process (re-reviewed)."""

import asyncio
import dataclasses
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import no_live_desktop  # noqa: F401 -- no test reaches the real desktop

from omarchy_ai.config import Config
from omarchy_ai.execution import catalog, tool_index
from omarchy_ai.voice import switchboard

_WORDS = (
    "lock",
    "volume",
    "sound",
    "audio",
    "light",
    "lamp",
    "remind",
    "camera",
    "music",
    "song",
    "print",
    "forge",
)


def fake_embed(calls):
    """Vectors from word presence: similar words land close, deterministically."""

    def embed(texts, timeout):
        calls.append(list(texts))
        return [[float(w in t.lower()) for w in _WORDS] + [0.01] for t in texts]

    return embed


class StageJev:
    """Answers each catalog choice from `answers` in turn: (choice, p)."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def ask(self, state, questions, **kwargs):
        options = list(questions["tool"]["criteria"])
        self.calls.append(options)
        pick, p = self.answers.pop(0)
        if pick not in options:
            pick = options[0]
        rest = (1 - p) / max(1, len(options) - 1)
        return {
            "tool": {
                "choice": pick,
                "p": p,
                "probabilities": {o: (p if o == pick else rest) for o in options},
            }
        }


class _Isolated(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        index = patch.object(
            tool_index, "index_path", lambda: Path(tmp.name) / "tool_index.sqlite3"
        )
        users = patch("omarchy_ai.execution.user_tools.schemas", return_value=[])
        for p in (index, users):
            p.start()
            self.addCleanup(p.stop)
        tool_index.reset_cache()
        self.addCleanup(tool_index.reset_cache)
        self.tools = catalog.catalog()


class ToolIndexTests(_Isolated):
    def test_tools_are_embedded_once_then_only_queries(self):
        calls = []
        order, how = tool_index.ranked(
            "turn the volume up", self.tools, embed=fake_embed(calls)
        )
        self.assertTrue(how["semantic"])
        self.assertEqual(
            len(calls[0]), len(self.tools) + 1
        )  # query + every tool, one request
        self.assertIn("volume_up", order[:8])
        tool_index.ranked("turn the sound down", self.tools, embed=fake_embed(calls))
        self.assertEqual(calls[-1], ["turn the sound down"])
        tool_index.ranked("turn the volume up", self.tools, embed=fake_embed(calls))
        self.assertEqual(len(calls), 2)  # the repeated query came from the cache

    def test_a_changed_or_new_tool_is_indexed_on_the_next_ranking(self):
        calls = []
        tool_index.ranked("music please", self.tools, embed=fake_embed(calls))
        changed = dict(self.tools)
        changed["screenshot"] = {
            **changed["screenshot"],
            "description": "Capture a song on the speakers.",
        }
        changed["new_tool"] = {
            "name": "new_tool",
            "description": "Water the garden lamp.",
            "parameters": {},
        }
        tool_index.ranked("music please", changed, embed=fake_embed(calls))
        self.assertEqual(
            len(calls[-1]), 2
        )  # only the two changed texts; the query was cached
        self.assertTrue(any(t.startswith("screenshot:") for t in calls[-1]))
        self.assertTrue(any(t.startswith("new tool:") for t in calls[-1]))

    def test_vectors_survive_a_restart(self):
        calls = []
        tool_index.ranked("volume", self.tools, embed=fake_embed(calls))
        tool_index.reset_cache()  # a new process: memory empty, the sqlite cache stays
        tool_index.ranked("lamp", self.tools, embed=fake_embed(calls))
        self.assertEqual(calls[-1], ["lamp"])

    def test_embedding_failure_ranks_by_keywords(self):
        def down(texts, timeout):
            raise OSError("network")

        order, how = tool_index.ranked("volume up", self.tools, embed=down)
        self.assertFalse(how["semantic"])
        self.assertEqual(how["embedding_error"], "OSError")
        self.assertEqual(order[0], "volume_up")
        self.assertEqual(sorted(order), sorted(self.tools))


class RetrievalPickTests(_Isolated):
    def resolve(self, request, jev, **kw):
        return catalog.resolve(
            {"request": request},
            "",
            jev=jev,
            mode="retrieval",
            embed=fake_embed([]),
            origin={},
            **kw,
        )

    def test_jev_chooses_from_a_shortlist_not_the_catalog(self):
        jev = StageJev(("volume_up", 0.95))
        pick = self.resolve("turn the volume up", jev)
        self.assertTrue(pick.run)
        self.assertEqual(pick.tool, "volume_up")
        self.assertTrue(pick.picked)
        listed = [o for o in jev.calls[0] if o in self.tools]
        self.assertEqual(len(listed), catalog.STAGES[0])
        self.assertIn("another_tool", jev.calls[0])
        self.assertIn("unclear", jev.calls[0])

    def test_another_tool_widens_then_reaches_the_whole_catalog(self):
        jev = StageJev(
            ("another_tool", 0.9), ("another_tool", 0.9), ("battery_status", 0.9)
        )
        pick = self.resolve("how much charge is left", jev)
        self.assertEqual(
            [len([o for o in c if o in self.tools]) for c in jev.calls],
            [catalog.STAGES[0], catalog.STAGES[1], len(self.tools)],
        )
        self.assertNotIn(
            "another_tool", jev.calls[2]
        )  # nothing is left out at the last stage
        self.assertEqual(pick.tool, "battery_status")
        self.assertEqual(len(pick.evidence["stages"]), 3)

    def test_unclear_asks_the_user_and_none_answers(self):
        pick = self.resolve("turn it off", StageJev(("unclear", 0.9)))
        self.assertFalse(pick.run)
        self.assertIn("Ask the user one short question", pick.message)
        pick = self.resolve("tell me a joke", StageJev(("none", 0.9)))
        self.assertFalse(pick.run)
        self.assertIn("No catalog tool does this", pick.message)

    def test_an_unsure_pick_is_offered_not_run(self):
        pick = self.resolve("volume", StageJev(("volume_up", 0.4)))
        self.assertFalse(pick.run)
        self.assertIn("not sure", pick.message)

    def test_missing_required_values_are_not_invented(self):
        # volume_set needs a percentage; without a filler it comes back with its parameters.
        pick = self.resolve("set the volume", StageJev(("volume_set", 0.95)))
        self.assertFalse(pick.run)
        self.assertIn("volume_set", pick.message)

    def test_a_named_call_skips_retrieval_in_both_modes(self):
        for mode in ("legacy", "retrieval"):
            jev = StageJev()
            pick = catalog.resolve(
                {"name": "volume_up"}, "", jev=jev, mode=mode, embed=fake_embed([])
            )
            self.assertTrue(pick.run)
            self.assertEqual(jev.calls, [])

    def test_legacy_still_offers_the_whole_catalog(self):
        jev = StageJev(("volume_up", 0.95))
        catalog.resolve({"request": "volume up"}, "", jev=jev, origin={})
        self.assertEqual(
            len([o for o in jev.calls[0] if o in self.tools]), len(self.tools)
        )


class BuildArgsTests(_Isolated):
    def test_carries_what_fits_and_invents_nothing(self):
        tool = self.tools["volume_set"]
        self.assertIsNone(
            catalog.build_args(tool, {"other": 1}, "set the volume", "", None)
        )
        self.assertEqual(
            catalog.build_args(
                tool, {"percent": 30, "x": 1}, "set it to 30", "", None
            ).get("percent"),
            30,
        )

    def test_body_text_is_never_filled_from_the_request(self):
        tool = self.tools["write_file"]
        filled = []

        def fill(t, request, heard):
            filled.append(t["name"])
            return {"path": "~/x.txt", "content": "made up"}

        self.assertIsNone(
            catalog.build_args(tool, {}, "write something to x", "", fill)
        )
        self.assertEqual(filled, [])


class PromptTests(unittest.TestCase):
    def test_retrieval_drops_signatures_and_names(self):
        cfg = dataclasses.replace(Config(), tool_routing="retrieval")
        self.assertEqual(catalog.routing(cfg), "retrieval")
        self.assertEqual(
            catalog.routing(dataclasses.replace(Config(), tool_routing="bogus")),
            "legacy",
        )
        use = next(
            t for t in catalog.declared(mode="retrieval") if t["name"] == "use_tool"
        )
        self.assertEqual(use["parameters"]["required"], ["request"])
        self.assertNotIn(
            "(", catalog.RETRIEVAL_PROMPT.split("TOOL CATALOG:")[1].split(".")[0]
        )
        legacy = next(t for t in catalog.declared() if t["name"] == "use_tool")
        self.assertIs(legacy, catalog.USE_TOOL)

    def test_prompt_v2_has_no_catalog_signatures_under_retrieval(self):
        from omarchy_ai.voice import prompt_v2

        with patch.object(
            catalog,
            "signatures",
            side_effect=AssertionError("signatures in the prompt"),
        ):
            text = prompt_v2.render_prompt(
                dataclasses.replace(Config(), tool_routing="retrieval")
            )
        self.assertIn(catalog.RETRIEVAL_PROMPT, text)
        legacy = prompt_v2.render_prompt(Config())
        self.assertIn(catalog.signatures(), legacy)
        self.assertLess(len(text), len(legacy))


class ReplaceTests(unittest.TestCase):
    def setUp(self):
        from omarchy_ai.voice.gemini_live import GeminiLiveSession

        self.s = GeminiLiveSession(
            dataclasses.replace(Config(), tool_routing="retrieval")
        )
        self.ctx = switchboard.Context(
            request="turn the living room light off", earlier=[], hint=None, calls=[]
        )
        patches = [
            patch.object(self.s, "_switchboard_context", return_value=self.ctx),
            patch.object(self.s, "_origin", return_value={}),
            patch.object(self.s, "_filler", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.call = type(
            "Call",
            (),
            {"id": "c1", "name": "use_tool", "args": {"request": "turn the light off"}},
        )()
        self.rejected = switchboard.Verdict(
            "reject", evidence={"replace_with": "home_assistant"}, message="Not run"
        )

    def replace(self, verdict, review):
        with patch.object(
            self.s._switchboard, "review", side_effect=review
        ) as reviewed:
            out = asyncio.run(
                self.s._replace(self.call, "nightlight_toggle", {}, verdict)
            )
        return out, reviewed

    def test_replacement_is_reviewed_again_then_rerouted(self):
        pool = {
            "home_assistant": {
                "name": "home_assistant",
                "description": "Control the house.",
                "parameters": {
                    "type": "object",
                    "properties": {"request": {"type": "string"}},
                    "required": ["request"],
                },
            }
        }
        with (
            patch.object(switchboard, "_pool", return_value=pool),
            patch.object(catalog, "_WANTS_REQUEST", __import__("re").compile("")),
        ):
            out, reviewed = self.replace(
                self.rejected, lambda t, a, c: switchboard.Verdict("execute", t, a)
            )
        self.assertEqual(out.action, "reroute")
        self.assertEqual(out.tool, "home_assistant")
        self.assertEqual(out.args, {"request": "turn the light off"})
        self.assertEqual(reviewed.call_args.args[0], "home_assistant")
        self.assertEqual(out.evidence["replaced"], "nightlight_toggle")

    def test_a_rejected_re_review_sends_the_call_back(self):
        pool = {
            "home_assistant": {
                "name": "home_assistant",
                "description": "x",
                "parameters": {"type": "object", "properties": {}},
            }
        }
        with patch.object(switchboard, "_pool", return_value=pool):
            out, _ = self.replace(
                self.rejected,
                lambda t, a, c: switchboard.Verdict("reject", message="no"),
            )
        self.assertIsNone(out)

    def test_missing_arguments_send_the_call_back_unreviewed(self):
        pool = {"volume_set": catalog.catalog()["volume_set"]}
        verdict = switchboard.Verdict("reject", evidence={"replace_with": "volume_set"})
        with patch.object(switchboard, "_pool", return_value=pool):
            out, reviewed = self.replace(
                verdict, lambda t, a, c: switchboard.Verdict("execute", t, a)
            )
        self.assertIsNone(out)
        reviewed.assert_not_called()

    def test_a_corrected_call_is_replaced_after_one_with_missing_arguments(self):
        pool = {"volume_set": catalog.catalog()["volume_set"]}
        verdict = switchboard.Verdict("reject", evidence={"replace_with": "volume_set"})

        def run(t, a, c):
            return switchboard.Verdict("execute", t, a)

        with (
            patch.object(switchboard, "_pool", return_value=pool),
            patch.object(
                catalog, "build_args", side_effect=[None, {"percent": 40}, {}]
            ) as build,
        ):
            self.assertIsNone(self.replace(verdict, run)[0])
            self.assertEqual(self.replace(verdict, run)[0].args, {"percent": 40})
            # It ran: the same call again does not run it twice.
            self.assertIsNone(self.replace(verdict, run)[0])
            self.assertEqual(build.call_count, 2)

    def test_writes_and_start_task_are_never_automatic(self):
        for other, writes in (("start_task", False), ("composio", True)):
            pool = {
                other: {
                    "name": other,
                    "description": "x",
                    "parameters": {"type": "object", "properties": {}},
                }
            }
            verdict = switchboard.Verdict("reject", evidence={"replace_with": other})
            with (
                patch.object(switchboard, "_pool", return_value=pool),
                patch.object(switchboard, "_writes", return_value=writes),
            ):
                out, reviewed = self.replace(
                    verdict, lambda t, a, c: switchboard.Verdict("execute", t, a)
                )
            self.assertIsNone(out, other)
            reviewed.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class HebrewStageTests(_Isolated):
    def test_a_hebrew_request_starts_at_the_broader_list(self):
        self.assertEqual(catalog._first_stage("תגבירי את הווליום"), 1)
        self.assertEqual(catalog._first_stage("turn the volume up"), 0)
        self.assertEqual(catalog._first_stage("תפתחי את Spotify"), 1)
        jev = StageJev(("volume_up", 0.95))
        catalog.resolve(
            {"request": "תגבירי את הווליום"},
            "",
            jev=jev,
            mode="retrieval",
            embed=fake_embed([]),
            origin={},
        )
        self.assertEqual(
            len([o for o in jev.calls[0] if o in self.tools]), catalog.STAGES[1]
        )


class DirectionTests(_Isolated):
    """The user's own words decide the direction of an opposite-action pair."""

    CASES = [
        # (tool chosen, the user's words, expected)
        ("unlock_screen", "תנעלי את המחשב", ("swap", "lock_screen")),
        ("lock_screen", "unlock the screen", ("swap", "unlock_screen")),
        ("lock_screen", "תבטלי את הנעילה", ("swap", "unlock_screen")),
        ("unlock_screen", "תעשי lock ל-PC", ("swap", "lock_screen")),
        ("lock_screen", "אל תנעלי את המחשב", ("refuse", "lock_screen")),
        ("lock_screen", "don't lock the screen", ("refuse", "lock_screen")),
        ("lock_screen", "lock the computer", ("ok", "lock_screen")),
        ("volume_up", "תנמיכי את הווליום", ("swap", "volume_down")),
        ("volume_up", "תשימי volume down", ("swap", "volume_down")),
        ("volume_down", "turn it up", ("swap", "volume_up")),
        ("brightness_up", "תחשיכי קצת את המסך", ("swap", "brightness_down")),
        ("start_casting", "תעצרי את ה-cast", ("swap", "stop_casting")),
        ("start_casting", "stop casting to the TV", ("swap", "stop_casting")),
        ("start_casting", "תעשי cast למסך ל-HY300Pro", ("ok", "start_casting")),
        ("show_tasks_hud", "תסגרי את המשימות", ("swap", "hide_tasks_hud")),
        ("media_prev", "תעבירי לשיר הבא", ("swap", "media_next")),
        (
            "home_assistant",
            "תנעלי את ה-PC של מורן",
            ("ok", "home_assistant"),
        ),  # not a pair
    ]

    def test_pairs(self):
        tools = {
            **self.tools,
            "home_assistant": {"name": "home_assistant", "description": "x"},
        }
        for tool, heard, expected in self.CASES:
            with self.subTest(tool=tool, heard=heard):
                self.assertEqual(catalog.polarity(tool, heard, "", tools), expected)

    def test_a_negation_covers_only_its_own_clause(self):
        tools = {"unlock_screen": {}, "lock_screen": {}}
        for heard, expected in (
            ("לא, אל תשתפי, תפתחי את הנעילה של המסך.", "ok"),
            ("don't share it, unlock the screen", "ok"),
            ("אל תפתחי את הנעילה", "refuse"),
            ("no, don't unlock it", "refuse"),
        ):
            self.assertEqual(
                catalog.polarity("unlock_screen", heard, "", tools)[0], expected, heard
            )

    def test_the_users_words_outrank_the_models_request(self):
        # The live model wrote the wrong direction; the user's words win.
        self.assertEqual(
            catalog.polarity(
                "unlock_screen", "תנעלי את המחשב", "Unlock the screen", self.tools
            ),
            ("swap", "lock_screen"),
        )
        # No direction in the user's words: the request decides.
        self.assertEqual(
            catalog.polarity(
                "unlock_screen", "תעשי את זה", "Lock the screen", self.tools
            ),
            ("swap", "lock_screen"),
        )

    def test_jevs_wrong_pick_is_corrected_before_anything_runs(self):
        # The replay of 2026-12-14: Jev chose unlock_screen for "lock the computer" in Hebrew.
        for mode in ("legacy", "retrieval"):
            pick = catalog.resolve(
                {"request": "Lock the computer"},
                "תנעלי את המחשב",
                jev=StageJev(("unlock_screen", 0.94)),
                mode=mode,
                embed=fake_embed([]),
                origin={},
            )
            self.assertTrue(pick.run, mode)
            self.assertEqual(pick.tool, "lock_screen", mode)
            self.assertEqual(pick.evidence["polarity"], "swap")

    def test_a_named_call_is_checked_too(self):
        pick = catalog.resolve(
            {"name": "unlock_screen"}, "תנעלי את המחשב", jev=StageJev()
        )
        self.assertEqual(pick.tool, "lock_screen")
        pick = catalog.resolve(
            {"name": "lock_screen"}, "אל תנעלי את המחשב", jev=StageJev()
        )
        self.assertFalse(pick.run)
        self.assertIn("Not run", pick.message)

    def test_mixed_language_requests_start_broad(self):
        for text in (
            "תפתחי את Spotify",
            "תציגי את ה-Pikachu model על ה-tablet",
            "תשימי את ה-volume על 40",
        ):
            self.assertEqual(catalog._first_stage(text), 1, text)
        self.assertEqual(catalog._first_stage("Open Spotify"), 0)

    def test_the_request_field_asks_for_english_with_details_verbatim(self):
        described = catalog.USE_TOOL_REQUEST["parameters"]["properties"]["request"][
            "description"
        ]
        self.assertIn("English", described)
        self.assertIn("negation", described)


class FillGuardTests(_Isolated):
    """Replay 2026-12-15: every catalog call goes through the filler under retrieval routing."""

    CAST = {
        "name": "start_casting",
        "description": "Cast.",
        "parameters": {
            "type": "object",
            "properties": {"target": {"type": "string", "description": "Which TV."}},
            "required": [],
        },
    }
    FORGE = {
        "name": "forge",
        "description": "Forge.",
        "parameters": {
            "type": "object",
            "properties": {
                "operation": {"type": "string"},
                "model_id": {"type": "string"},
                "query": {"type": "string"},
            },
            "required": ["operation"],
        },
    }

    def test_an_optional_value_the_user_named_is_filled(self):
        pick = catalog._settle(
            self.CAST,
            {},
            "Cast this screen to HY300Pro",
            "",
            lambda t, r, h: {"target": "HY300Pro"},
            {},
        )
        self.assertTrue(pick.run)
        self.assertEqual(pick.args, {"target": "HY300Pro"})

    def test_a_failed_fill_of_optional_values_still_runs_the_call(self):
        def broken(tool, request, heard):
            raise TimeoutError("gateway")

        pick = catalog._settle(self.CAST, {}, "Cast this screen", "", broken, {})
        self.assertTrue(pick.run)
        self.assertEqual(pick.args, {})

    def test_an_id_for_something_not_named_is_dropped(self):
        listing = "Library models: m_dzq5wdei 'Magnus Xbox V3'; m_ktpqwpas 'Articulated Whale Shark'"
        with patch.object(catalog, "_tool_context", lambda name: listing):
            wrong = catalog._settle(
                self.FORGE,
                {},
                "Slice the Pikachu model",
                "",
                lambda t, r, h: {"operation": "slice", "model_id": "m_dzq5wdei"},
                {},
            )
            right = catalog._settle(
                self.FORGE,
                {},
                "Show the whale shark model",
                "",
                lambda t, r, h: {"operation": "show", "model_id": "m_ktpqwpas"},
                {},
            )
        self.assertNotIn("model_id", wrong.args)
        self.assertEqual(right.args["model_id"], "m_ktpqwpas")

    def test_a_non_id_value_found_in_the_list_is_kept(self):
        ha = {
            "name": "home_assistant",
            "description": "HA.",
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {"type": "string"},
                    "service": {"type": "string"},
                    "entity_id": {"type": "string"},
                },
                "required": ["operation"],
            },
        }
        listing = (
            "Lights: Living Room Lights (Living Room) light.living_room_lights\n"
            "Projector (script.turn_on on one of these): script.projector_turn_on"
        )
        with patch.object(catalog, "_tool_context", lambda name: listing):
            pick = catalog._settle(
                ha,
                {},
                "Turn on the living room lights",
                "",
                lambda t, r, h: {
                    "operation": "call",
                    "service": "turn_on",
                    "entity_id": "light.living_room_lights",
                },
                {},
            )
        self.assertEqual(pick.args["service"], "turn_on")
        self.assertEqual(pick.args["entity_id"], "light.living_room_lights")


class DirectCallDirectionTests(unittest.TestCase):
    """A tool called by name (not through use_tool) gets the same direction check."""

    def setUp(self):
        from omarchy_ai.voice.gemini_live import GeminiLiveSession

        self.s = GeminiLiveSession(Config())
        for p in (
            patch.object(self.s, "_origin", return_value={}),
            patch.object(self.s, "_filler", return_value=None),
        ):
            p.start()
            self.addCleanup(p.stop)

    def check(self, tool, heard):
        with patch.object(self.s, "_user_turns", return_value=([heard], None)):
            return asyncio.run(self.s._direction_checked(tool, {}))

    def test_the_opposite_is_called_when_the_words_say_so(self):
        tool, args, refused = self.check("unlock_screen", "תנעלי את המחשב")
        self.assertEqual((tool, args, refused), ("lock_screen", {}, None))

    def test_a_negated_action_is_refused(self):
        tool, _, refused = self.check("lock_screen", "אל תנעלי את המחשב")
        self.assertEqual(tool, "lock_screen")
        self.assertIn("Not run", refused.message)

    def test_a_matching_call_is_unchanged(self):
        self.assertEqual(
            self.check("lock_screen", "lock the screen"), ("lock_screen", {}, None)
        )
        self.assertEqual(
            self.check("focus_window", "focus the terminal"), ("focus_window", {}, None)
        )


class HybridRoutingTests(_Isolated):
    def test_a_named_call_stays_instant_and_a_request_is_shortlisted(self):
        jev = StageJev(("volume_up", 0.95))
        named = catalog.resolve(
            {"name": "volume_up"},
            "louder",
            jev=jev,
            mode="hybrid",
            embed=fake_embed([]),
        )
        self.assertEqual((named.tool, named.evidence.get("by")), ("volume_up", "name"))
        self.assertEqual(jev.calls, [])
        asked = catalog.resolve(
            {"request": "turn the volume up"},
            "louder",
            jev=jev,
            mode="hybrid",
            embed=fake_embed([]),
            origin={},
        )
        self.assertEqual(asked.tool, "volume_up")
        self.assertIn("stages", asked.evidence)

    def test_hybrid_keeps_the_legacy_use_tool_and_prompt(self):
        self.assertIn(catalog.USE_TOOL, catalog.declared(False, "hybrid"))

    def test_a_named_call_with_only_a_request_gets_its_optional_values(self):
        cast = {
            "name": "start_casting",
            "description": "Cast.",
            "parameters": {
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": [],
            },
        }
        with patch.object(catalog, "catalog", return_value={"start_casting": cast}):
            pick = catalog.resolve(
                {"name": "start_casting", "request": "Cast this screen to HY300Pro"},
                "",
                jev=StageJev(),
                fill=lambda t, r, h: {"target": "HY300Pro"},
                mode="hybrid",
            )
        self.assertEqual(pick.args, {"target": "HY300Pro"})
