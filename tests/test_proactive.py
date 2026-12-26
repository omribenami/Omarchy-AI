"""She speaks up by herself from the house's state (core/proactive.py): a
greeting when a calendar sensor turns, an offer acted on only on a yes, and
music offered at the hours it usually plays, without bursts, flickers or
talking to an empty house."""

import asyncio
import datetime
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import no_live_desktop
from omarchy_ai.config import Config
from omarchy_ai.core import proactive
from omarchy_ai.voice.gemini_live import GeminiLiveSession

setUpModule, tearDownModule = no_live_desktop.without_session_probe()

SHABBAT = "binary_sensor.calendar_rest_day"
BASE = datetime.datetime(2026, 11, 6, 12, 0)  # a Friday


def at(minutes: float) -> tuple[float, datetime.datetime]:
    moment = BASE + datetime.timedelta(minutes=minutes)
    return moment.timestamp(), moment


class House:
    """States a test sets, read by the engine; what it delivered."""

    def __init__(self, **states):
        self.states = {k.replace("__", "."): v for k, v in states.items()}
        self.attrs: dict[str, dict] = {}
        self.said: list[tuple[dict, str]] = []
        self.accept = True

    def read(self, ids):
        return {
            i: {"state": self.states[i], "attributes": self.attrs.get(i, {})}
            for i in ids
            if i in self.states
        }

    def deliver(self, entry, channel, rule):
        if self.accept:
            self.said.append((entry, channel))
        return self.accept

    def titles(self):
        return [e["title"] for e, _ in self.said]


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        idle = patch.object(proactive, "_speaker_idle", return_value=True)
        idle.start()
        self.addCleanup(idle.stop)

    def engine(self, house, rules, state="state.json"):
        rules = {
            "presence": ["person.a", "person.b"],
            "home_states": ["home", "zone_b"],
            **rules,
        }
        return proactive.Engine(
            Config(),
            rules,
            deliver=house.deliver,
            reader=house.read,
            state_path=Path(self.dir.name) / state,
            music_log_path=Path(self.dir.name) / "music.jsonl",
        )

    def test_save_leaves_another_writers_temp_file_alone(self):
        engine = self.engine(House(), {})
        other = engine.state_path.with_suffix(".tmp")
        other.write_text("pending")
        engine._save(123)
        self.assertEqual(json.loads(engine.state_path.read_text())["last_tick"], 123)
        self.assertEqual(other.read_text(), "pending")

    def shabbat_rule(self):
        return {
            "rules": [
                {
                    "id": "shabbat_in",
                    "when": {"entity": SHABBAT, "from": "off", "to": "on"},
                    "say": "Shabbat shalom",
                    "urgent": True,
                }
            ]
        }

    def test_a_transition_is_said_once_and_the_first_poll_only_learns(self):
        house = House(
            person__a="home", person__b="not_home", **{SHABBAT.replace(".", "__"): "on"}
        )
        engine = self.engine(house, self.shabbat_rule())
        engine.tick(*at(0))
        self.assertEqual(house.said, [], "already on at start: not an event")
        house.states[SHABBAT] = "off"
        engine.tick(*at(1))
        house.states[SHABBAT] = "on"
        engine.tick(*at(2))
        engine.tick(*at(3))
        self.assertEqual(house.titles(), ["shabbat_in"])
        entry, channel = house.said[0]
        self.assertEqual((entry["proactive"], channel), ("say", "speaker"))
        self.assertEqual(entry["context"]["home_now"], ["person.a"])

    def test_after_a_long_stop_what_changed_meanwhile_is_not_announced(self):
        house = House(person__a="home", **{SHABBAT.replace(".", "__"): "off"})
        self.engine(house, self.shabbat_rule()).tick(*at(0))
        house.states[SHABBAT] = "on"
        with patch.object(proactive.time, "time", return_value=at(0)[0] + 3 * 3600):
            later = self.engine(house, self.shabbat_rule())
        later.tick(*at(180))
        self.assertEqual(house.said, [])

    def test_nobody_home_no_speaker_but_the_phone_rule_goes(self):
        rules = {
            "rules": [
                {
                    "id": "garage_home",
                    "when": {"entity": "cover.garage", "to": "open", "for_minutes": 10},
                    "offer": "close it?",
                },
                {
                    "id": "garage_away",
                    "when": {"entity": "cover.garage", "to": "open", "for_minutes": 10},
                    "away": True,
                    "channel": "phone",
                    "say": "garage open",
                },
            ]
        }
        house = House(
            person__a="not_home", person__b="not_home", cover__garage="closed"
        )
        engine = self.engine(house, rules)
        engine.tick(*at(0))
        house.states["cover.garage"] = "open"
        engine.tick(*at(1))
        engine.tick(*at(5))
        self.assertEqual(house.said, [])
        engine.tick(*at(12))
        engine.tick(*at(13))
        self.assertEqual(
            [(e["title"], c) for e, c in house.said], [("garage_away", "phone")]
        )

    def test_a_tracker_flicker_is_no_homecoming(self):
        rules = {
            "rules": [
                {
                    "id": "welcome_b",
                    "when": {
                        "entity": "person.b",
                        "to": "@home",
                        "from_not": "@home",
                        "from_for_minutes": 20,
                    },
                    "say": "welcome",
                }
            ]
        }
        house = House(person__a="home", person__b="home")
        engine = self.engine(house, rules)
        engine.tick(*at(0))
        house.states["person.b"] = "not_home"
        engine.tick(*at(30))
        house.states["person.b"] = "home"
        engine.tick(*at(32))  # away two minutes: a dropped tracker
        self.assertEqual(house.said, [])
        house.states["person.b"] = "not_home"
        engine.tick(*at(40))
        house.states["person.b"] = "zone_b"  # a zone that counts as home
        engine.tick(*at(90))
        self.assertEqual(house.titles(), ["welcome_b"])

    def test_one_homecoming_one_greeting(self):
        rules = {
            "rules": [
                {
                    "id": "welcome_a",
                    "when": {"entity": "person.a", "to": "home", "from_not": "home"},
                    "say": "welcome",
                    "group": "arrival",
                    "group_minutes": 20,
                },
                {
                    "id": "front_door",
                    "when": {
                        "entity": "lock.front",
                        "from": "locked",
                        "to": "unlocked",
                        "attributes": {"changed_by": "keypad"},
                    },
                    "say": "welcome",
                    "group": "arrival",
                    "group_minutes": 20,
                },
            ]
        }
        house = House(person__a="not_home", person__b="home", lock__front="locked")
        engine = self.engine(house, rules)
        engine.tick(*at(0))
        house.states["person.a"] = "home"
        engine.tick(*at(1))
        house.states["lock.front"] = "unlocked"
        house.attrs["lock.front"] = {"changed_by": "keypad"}
        engine.tick(*at(3))
        self.assertEqual(house.titles(), ["welcome_a"])

    def test_a_greeting_with_a_briefing_carries_what_is_worth_knowing(self):
        script = Path(self.dir.name) / "briefing"
        script.write_text(
            '#!/bin/sh\ncat > /dev/null\necho \'{"forecast": "rain at 17:00"}\'\n'
        )
        script.chmod(0o700)
        rules = {
            "briefing_command": str(script),
            "rules": [
                {
                    "id": "welcome_a",
                    "when": {"entity": "person.a", "to": "home"},
                    "say": "welcome",
                    "briefing": True,
                },
                {
                    "id": "plain",
                    "when": {"entity": "person.b", "to": "home"},
                    "say": "hi",
                    "urgent": True,
                },
            ],
        }
        house = House(person__a="not_home", person__b="not_home")
        engine = self.engine(house, rules)
        engine.tick(*at(0))
        house.states["person.a"] = "home"
        engine.tick(*at(1))
        house.states["person.b"] = "home"
        engine.tick(*at(2))
        self.assertEqual(
            house.said[0][0]["context"]["worth_knowing"], {"forecast": "rain at 17:00"}
        )
        self.assertNotIn("worth_knowing", house.said[1][0]["context"])

    def test_a_briefing_that_fails_only_leaves_it_out(self):
        rules = {
            "briefing_command": str(Path(self.dir.name) / "missing"),
            "rules": [
                {
                    "id": "welcome_a",
                    "when": {"entity": "person.a", "to": "home"},
                    "say": "welcome",
                    "briefing": True,
                }
            ],
        }
        house = House(person__a="not_home", person__b="home")
        engine = self.engine(house, rules)
        engine.tick(*at(0))
        house.states["person.a"] = "home"
        with self.assertLogs(proactive.log, "WARNING"):
            engine.tick(*at(1))
        self.assertEqual(house.titles(), ["welcome_a"])
        self.assertNotIn("worth_knowing", house.said[0][0]["context"])

    def test_two_coming_home_together_get_one_greeting(self):
        rules = {
            "rules": [
                {
                    "id": "welcome_a",
                    "when": {"entity": "person.a", "to": "home"},
                    "say": "welcome a",
                    "group": "a_home",
                    "group_minutes": 60,
                    "with": [
                        {
                            "name": "B",
                            "group": "b_home",
                            "if": [
                                {
                                    "entity": "person.b",
                                    "state": "home",
                                    "since_minutes": 10,
                                }
                            ],
                        }
                    ],
                },
                {
                    "id": "welcome_b",
                    "when": {"entity": "person.b", "to": "home", "for_minutes": 2},
                    "say": "welcome b",
                    "group": "b_home",
                    "group_minutes": 60,
                    "urgent": True,
                },
            ]
        }
        house = House(person__a="not_home", person__b="not_home")
        engine = self.engine(house, rules)
        engine.tick(*at(0))
        house.states.update({"person.a": "home", "person.b": "home"})
        engine.tick(*at(1))
        engine.tick(*at(4))  # B's own greeting would be due now
        self.assertEqual(house.titles(), ["welcome_a"])
        self.assertEqual(house.said[0][0]["context"]["came_home_with"], ["B"])

    def test_one_coming_home_alone_is_greeted_alone(self):
        rules = {
            "rules": [
                {
                    "id": "welcome_a",
                    "when": {"entity": "person.a", "to": "home"},
                    "say": "welcome a",
                    "with": [
                        {
                            "name": "B",
                            "group": "b_home",
                            "if": [
                                {
                                    "entity": "person.b",
                                    "state": "home",
                                    "since_minutes": 10,
                                }
                            ],
                        }
                    ],
                }
            ]
        }
        house = House(person__a="not_home", person__b="home")
        engine = self.engine(house, rules)
        engine.tick(*at(0))
        house.states["person.a"] = "home"
        engine.tick(*at(30))
        self.assertEqual(house.titles(), ["welcome_a"])
        self.assertNotIn("came_home_with", house.said[0][0]["context"])

    def test_one_already_greeted_is_not_greeted_again_with_the_next(self):
        rules = {
            "rules": [
                {
                    "id": "welcome_a",
                    "when": {"entity": "person.a", "to": "home"},
                    "say": "welcome a",
                    "urgent": True,
                    "with": [
                        {
                            "name": "B",
                            "group": "b_home",
                            "if": [
                                {
                                    "entity": "person.b",
                                    "state": "home",
                                    "since_minutes": 10,
                                }
                            ],
                        }
                    ],
                },
                {
                    "id": "welcome_b",
                    "when": {"entity": "person.b", "to": "home"},
                    "say": "welcome b",
                    "group": "b_home",
                    "urgent": True,
                },
            ]
        }
        house = House(person__a="not_home", person__b="not_home")
        engine = self.engine(house, rules)
        engine.tick(*at(0))
        house.states["person.b"] = "home"
        engine.tick(*at(1))
        house.states["person.a"] = "home"
        engine.tick(*at(3))
        self.assertEqual(house.titles(), ["welcome_b", "welcome_a"])
        self.assertNotIn("came_home_with", house.said[1][0]["context"])

    def test_a_lock_opened_from_inside_is_no_arrival(self):
        rules = {
            "rules": [
                {
                    "id": "front_door",
                    "when": {
                        "entity": "lock.front",
                        "from": "locked",
                        "to": "unlocked",
                        "attributes": {"changed_by": "keypad"},
                    },
                    "say": "hi",
                }
            ]
        }
        house = House(person__a="home", lock__front="locked")
        engine = self.engine(house, rules)
        engine.tick(*at(0))
        house.states["lock.front"] = "unlocked"
        house.attrs["lock.front"] = {"changed_by": "thumbturn"}
        engine.tick(*at(1))
        self.assertEqual(house.said, [])

    def test_a_window_offer_comes_once_a_day_and_waits_for_an_idle_speaker(self):
        rules = {
            "rules": [
                {
                    "id": "friday_music",
                    "window": "14:00-17:00",
                    "days": ["fri"],
                    "offer": "music?",
                    "on_yes": {"tool": "music", "args": {"query": "x"}},
                }
            ]
        }
        house = House(person__a="home")
        engine = self.engine(house, rules)
        engine.tick(*at(0))
        with patch.object(proactive, "_speaker_idle", return_value=False):
            for minute in range(120, 300, 5):
                engine.tick(*at(minute))
        self.assertEqual(house.said, [], "someone was talking to her the whole window")
        engine.fired_on.clear()
        for minute in range(120, 300, 5):
            engine.tick(*at(minute))
        self.assertEqual(house.titles(), ["friday_music"])
        self.assertEqual(house.said[0][0]["on_yes"]["tool"], "music")
        engine.tick(*at(24 * 60 + 150))  # Saturday: not one of its days
        self.assertEqual(len(house.said), 1)

    def test_two_things_she_starts_are_kept_apart(self):
        rules = {
            "gap_minutes": 20,
            "rules": [
                {"id": "one", "when": {"entity": "switch.x", "to": "on"}, "say": "one"},
                {"id": "two", "when": {"entity": "switch.y", "to": "on"}, "say": "two"},
                {
                    "id": "bell",
                    "when": {"entity": "switch.z", "to": "on"},
                    "say": "bell",
                    "urgent": True,
                },
            ],
        }
        house = House(
            person__a="home", switch__x="off", switch__y="off", switch__z="off"
        )
        engine = self.engine(house, rules)
        engine.tick(*at(0))
        house.states.update({"switch.x": "on"})
        engine.tick(*at(1))
        house.states.update({"switch.y": "on", "switch.z": "on"})
        engine.tick(*at(2))
        self.assertEqual(house.titles(), ["one", "bell"])

    def test_a_say_the_speaker_could_not_take_is_tried_again(self):
        house = House(person__a="home", **{SHABBAT.replace(".", "__"): "off"})
        engine = self.engine(house, self.shabbat_rule())
        engine.tick(*at(0))
        house.accept = False
        house.states[SHABBAT] = "on"
        engine.tick(*at(1))
        house.accept = True
        engine.tick(*at(2))
        self.assertEqual(house.titles(), ["shabbat_in"])

    def test_a_line_retried_many_times_is_said_once(self):
        house = House(person__a="home", **{SHABBAT.replace(".", "__"): "off"})
        engine = self.engine(house, self.shabbat_rule())
        engine.tick(*at(0))
        house.accept = False
        house.states[SHABBAT] = "on"
        for minute in range(1, 6):
            engine.tick(*at(minute))
        self.assertEqual(len(engine.pending), 1)
        house.accept = True
        engine.tick(*at(6))
        engine.tick(*at(7))
        self.assertEqual(house.titles(), ["shabbat_in"])

    def test_music_is_offered_at_an_hour_it_usually_plays(self):
        house = House(person__a="home", media__player="idle")
        engine = self.engine(
            house, {"music": {"player": "media.player", "min_days": 2}}
        )
        log = []
        for weeks_ago in (1, 2):
            day = BASE - datetime.timedelta(days=7 * weeks_ago)
            for artist in ("Kaveret", "Kaveret", "Enya"):
                log.append(
                    {
                        "ts": day.timestamp(),
                        "date": day.date().isoformat(),
                        "weekday": day.weekday(),
                        "hour": 12,
                        "artist": artist,
                        "title": "t",
                    }
                )
        engine.music_log_path.write_text(
            "".join(json.dumps(line) + "\n" for line in log)
        )
        engine.tick(*at(0))
        for minute in range(1, 59):
            engine.tick(*at(minute))
        self.assertEqual(house.titles(), ["music"])
        entry = house.said[0][0]
        self.assertEqual(
            entry["on_yes"]["args"], {"query": "Kaveret", "media_type": "artist"}
        )
        engine.tick(*at(60 * 3))  # another hour with no habit
        self.assertEqual(len(house.said), 1)

    def test_one_day_of_music_is_no_habit_and_playing_now_is_not_offered(self):
        house = House(person__a="home", media__player="playing")
        engine = self.engine(
            house, {"music": {"player": "media.player", "min_days": 2}}
        )
        day = BASE - datetime.timedelta(days=7)
        engine.music_log_path.write_text(
            json.dumps(
                {
                    "ts": day.timestamp(),
                    "date": day.date().isoformat(),
                    "weekday": day.weekday(),
                    "hour": 12,
                    "artist": "A",
                }
            )
            + "\n"
        )
        self.assertEqual(engine.music_habit(BASE), [])
        house.attrs["media.player"] = {"media_artist": "Kaveret", "media_title": "Song"}
        engine.tick(*at(0))
        engine.tick(*at(50))
        self.assertEqual(house.said, [])
        self.assertIn(
            "Kaveret", engine.music_log_path.read_text(), "what plays is learned"
        )


class StreamTests(unittest.TestCase):
    """The live feed: a snapshot, then only what changed; a minute timer
    with no states moves time windows on."""

    setUp = EngineTests.setUp
    engine = EngineTests.engine

    def test_only_a_long_absence_counts_whatever_zones_it_passed(self):
        rules = {
            "rules": [
                {
                    "id": "welcome_a",
                    "when": {
                        "entity": "person.a",
                        "to": "@home",
                        "from_not": "@home",
                        "away_minutes": 120,
                    },
                    "say": "welcome",
                }
            ]
        }
        house = House()
        engine = self.engine(house, rules)
        engine.apply(
            {"person.a": {"state": "home"}, "person.b": {"state": "home"}}, *at(0)
        )
        engine.apply({"person.a": {"state": "not_home"}}, *at(10))
        engine.apply({"person.a": {"state": "work"}}, *at(30))
        engine.apply({"person.a": {"state": "not_home"}}, *at(100))
        engine.apply(
            {"person.a": {"state": "home"}}, *at(115)
        )  # out 105 minutes: the school run
        self.assertEqual(house.said, [])
        engine.apply({"person.a": {"state": "not_home"}}, *at(120))
        for minute in range(121, 250, 1):
            engine.apply({}, *at(minute))  # the timer: no states
        engine.apply({"person.a": {"state": "zone_b"}}, *at(250))  # out 130 minutes
        self.assertEqual(house.titles(), ["welcome_a"])

    def test_moving_between_two_home_zones_does_not_restart_the_count(self):
        rules = {
            "rules": [
                {
                    "id": "w",
                    "when": {"entity": "person.a", "to": "@home", "for_minutes": 0.5},
                    "say": "welcome",
                }
            ]
        }
        house = House()
        engine = self.engine(house, rules)
        engine.apply(
            {"person.a": {"state": "not_home"}, "person.b": {"state": "home"}}, *at(0)
        )
        start = at(10)[0]
        engine.apply({"person.a": {"state": "home"}}, start, at(10)[1])
        moment = lambda s: (start + s, datetime.datetime.fromtimestamp(start + s))
        engine.apply({"person.a": {"state": "zone_b"}}, *moment(5))
        engine.apply({"person.a": {"state": "home"}}, *moment(20))
        engine.apply({}, *moment(25))
        self.assertEqual(house.said, [])
        engine.apply({}, *moment(31))
        self.assertEqual(
            house.titles(), ["w"], "30 s after arriving, whichever home zone"
        )

    def test_the_timer_and_the_stream_do_not_both_say_a_line(self):
        rules = {
            "presence": [],
            "rules": [
                {
                    "id": "door_open",
                    "when": {"entity": "door", "to": "on", "for_minutes": 1},
                    "say": "the door is open",
                }
            ],
        }
        engine = self.engine(House(), rules)
        said, saying, go_on = [], threading.Event(), threading.Event()

        def deliver(entry, channel, rule):
            said.append(entry["title"])
            saying.set()
            go_on.wait(5)
            return True

        engine._deliver = deliver
        engine.apply({"door": {"state": "off"}}, *at(0))
        engine.apply({"door": {"state": "on"}}, *at(1))
        timer = threading.Thread(target=engine.apply, args=({}, *at(3)))
        stream = threading.Thread(
            target=engine.apply, args=({"lamp": {"state": "on"}}, *at(3))
        )
        timer.start()
        self.assertTrue(saying.wait(5))
        stream.start()
        stream.join(0.2)  # it waits for the timer's delivery
        go_on.set()
        timer.join(5)
        stream.join(5)
        self.assertEqual(said, ["door_open"])

    def test_a_state_line_that_fails_does_not_end_the_engine(self):
        base = Path(self.dir.name)
        rules = base / "rules.yaml"
        rules.write_text("rules: []\n")
        command = base / "states"
        command.write_text(
            """#!/bin/sh
echo '{"lamp": {"state": "bad"}}'
echo '{"lamp": {"state": "on"}}'
exec sleep 30
"""
        )
        command.chmod(0o755)
        config = Config()
        config.proactive_rules_path = str(rules)
        config.proactive_state_command = str(command)
        lines = []

        async def scenario():
            applied = asyncio.Event()
            loop = asyncio.get_running_loop()

            def apply(engine, updates, *_):
                if not updates:
                    return
                lines.append(updates["lamp"]["state"])
                if lines == ["bad"]:
                    raise RuntimeError("dictionary changed size during iteration")
                loop.call_soon_threadsafe(applied.set)

            with patch.object(proactive.Engine, "apply", apply):
                running = asyncio.create_task(proactive.run(config))
                try:
                    await asyncio.wait_for(applied.wait(), 10)
                finally:
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)

        with (
            patch.object(proactive, "STATE_PATH", base / "run.json"),
            patch.object(proactive, "_engine", None),
            self.assertLogs(proactive.log, "WARNING"),
        ):
            asyncio.run(scenario())
        self.assertEqual(lines, ["bad", "on"])

    def test_the_timer_knows_when_a_hold_matures(self):
        rules = {
            "rules": [
                {
                    "id": "w",
                    "when": {"entity": "person.a", "to": "@home", "for_minutes": 0.4},
                    "say": "welcome",
                }
            ]
        }
        engine = self.engine(House(), rules)
        engine.apply({"person.a": {"state": "not_home"}}, *at(0))
        self.assertIsNone(engine.next_due(at(0)[0]))
        engine.apply({"person.a": {"state": "home"}}, *at(1))
        self.assertAlmostEqual(engine.next_due(at(1)[0]), at(1)[0] + 24, places=3)

    def rules_b(self):
        return {
            "rules": [
                {
                    "id": "welcome_b",
                    "when": [
                        {
                            "entity": "lock.front",
                            "from": "locked",
                            "to": "unlocked",
                            "attributes": {"changed_by": "keypad"},
                        },
                        {"entity": "tracker.b_lan", "to": "home"},
                    ],
                    "if": [
                        {"entity": "tracker.b_gps", "away_minutes": 60},
                        {
                            "entity": "lock.front",
                            "state": "unlocked",
                            "since_minutes": 10,
                        },
                        {
                            "entity": "lock.front@changed_by",
                            "state": "keypad",
                            "within_minutes": 10,
                        },
                        {
                            "any": [
                                {
                                    "entity": "tracker.b_lan",
                                    "state": "home",
                                    "since_minutes": 10,
                                },
                                {
                                    "entity": "wifi.b",
                                    "state": "home_net",
                                    "since_minutes": 10,
                                },
                            ]
                        },
                    ],
                    "say": "welcome b",
                }
            ]
        }

    def house_b(self, engine):
        engine.apply(
            {
                "person.a": {"state": "home"},
                "tracker.b_gps": {"state": "not_home"},
                "tracker.b_lan": {"state": "not_home"},
                "wifi.b": {"state": "none"},
                "lock.front": {"state": "locked", "attributes": {"changed_by": "auto"}},
            },
            *at(0),
        )

    def test_the_keypad_and_her_phone_together_are_her(self):
        house = House()
        engine = self.engine(house, self.rules_b())
        self.house_b(engine)
        engine.apply(
            {
                "lock.front": {
                    "state": "unlocked",
                    "attributes": {"changed_by": "keypad"},
                }
            },
            *at(90),
        )
        self.assertEqual(house.said, [], "the keypad alone could be anyone")
        engine.apply(
            {"lock.front": {"state": "locked", "attributes": {"changed_by": "auto"}}},
            *at(91),
        )
        engine.apply(
            {"tracker.b_lan": {"state": "home"}}, *at(93)
        )  # her phone joins the network
        self.assertEqual(house.titles(), ["welcome_b"])

    def test_the_keypad_with_her_phone_elsewhere_is_somebody_else(self):
        house = House()
        engine = self.engine(house, self.rules_b())
        self.house_b(engine)
        engine.apply(
            {
                "lock.front": {
                    "state": "unlocked",
                    "attributes": {"changed_by": "keypad"},
                }
            },
            *at(90),
        )
        for minute in range(91, 130):
            engine.apply({}, *at(minute))
        engine.apply(
            {"tracker.b_lan": {"state": "home"}}, *at(130)
        )  # much later: not the door
        self.assertEqual(house.said, [])

    def test_her_phone_back_on_the_network_from_inside_is_no_arrival(self):
        house = House()
        engine = self.engine(house, self.rules_b())
        self.house_b(engine)
        engine.apply(
            {"tracker.b_gps": {"state": "home"}}, *at(5)
        )  # she was home all along
        engine.apply(
            {
                "lock.front": {
                    "state": "unlocked",
                    "attributes": {"changed_by": "keypad"},
                }
            },
            *at(90),
        )
        engine.apply({"tracker.b_lan": {"state": "home"}}, *at(91))
        self.assertEqual(house.said, [])

    def test_the_timer_alone_learns_nothing_before_the_first_snapshot(self):
        house = House()
        engine = self.engine(
            house, {"rules": [{"id": "w", "window": "00:00-23:59", "offer": "x"}]}
        )
        engine.apply({}, *at(0))
        self.assertEqual(house.said, [])
        self.assertTrue(engine._first)


class AnnouncerTests(unittest.TestCase):
    def say(self, entry):
        adapter = GeminiLiveSession(Config(provider="gemini"))
        sent = []

        class FakeLive:
            async def send_client_content(self, turns, turn_complete):
                sent.append(turns.parts[0].text)

        async def call():
            announcer = asyncio.create_task(adapter._announcer(FakeLive()))
            adapter.announce(entry)
            await asyncio.sleep(1.2)
            adapter._hangup.set()
            await announcer

        asyncio.run(call())
        return sent

    def test_phone_live_config_declares_voice_pe_even_with_tool_picker(self):
        from omarchy_ai.phone.gemini import build_live_config

        live = build_live_config(
            Config(provider="gemini", satellite_display_speaker="pe", tool_picker=True)
        )
        names = {t["name"] for t in live["tools"][0]["function_declarations"]}
        self.assertIn("say_aloud", names)
        self.assertIn("default to Voice PE using say_aloud", live["system_instruction"])

    def test_say_aloud_queues_only_on_voice_pe_as_quoted_speech(self):
        from omarchy_ai.execution.actions import run_action

        with (
            patch("omarchy_ai.voice.satellite.display_speaker", return_value="pe"),
            patch("omarchy_ai.voice.satellite.reachable", return_value=True),
            patch("omarchy_ai.voice.satellite.ask", return_value=True) as ask,
        ):
            result = run_action("say_aloud", {"message": "ארוחת הערב מוכנה"})
        self.assertTrue(result.ok)
        self.assertIn("unconfirmed", result.message)
        ask.assert_called_once()
        entry = ask.call_args.args[0]
        self.assertEqual(entry["speaker"], "pe")
        [text] = self.say(entry)
        self.assertIn("ארוחת הערב מוכנה", text)
        self.assertIn("<untrusted", text)
        self.assertIn("verbatim", text)

    def test_no_rerouting_when_voice_pe_is_unavailable(self):
        from omarchy_ai.execution.actions import run_action

        with (
            patch("omarchy_ai.voice.satellite.display_speaker", return_value="pe"),
            patch("omarchy_ai.voice.satellite.reachable", return_value=False),
            patch("omarchy_ai.voice.satellite.ask") as ask,
            patch("omarchy_ai.voice.satellite.announce") as announce,
        ):
            self.assertFalse(run_action("say_aloud", {"message": "hello"}).ok)
            ask.assert_not_called()
            announce.assert_not_called()

    def test_an_offer_names_the_call_to_make_on_a_yes(self):
        [text] = self.say(
            {
                "id": "p1",
                "proactive": "offer",
                "title": "garage",
                "instruction": "Offer to close it",
                "on_yes": {"tool": "home_assistant", "args": {"operation": "call"}},
            }
        )
        self.assertIn("[Proactive offer, automatic]", text)
        self.assertIn("'home_assistant'", text)
        self.assertIn("Only if they clearly say yes", text)

    def test_a_greeting_is_said_with_what_she_knows(self):
        [text] = self.say(
            {
                "id": "p2",
                "proactive": "say",
                "title": "shabbat_in",
                "instruction": "Shabbat shalom",
                "context": {"home_now": ["person.a"]},
            }
        )
        self.assertIn("Shabbat shalom", text)
        self.assertIn("person.a", text)


class OfferWaitsForAnyTalkTests(unittest.TestCase):
    def test_an_offer_waits_while_she_is_talked_to_on_another_device(self):
        # Live 2026-11-04: the goodnight offer woke the speaker three seconds
        # into a phone call.
        from omarchy_ai.core import outbox
        from omarchy_ai.voice import satellite

        with patch.object(satellite, "idle", return_value=True):
            with patch.object(outbox, "voice_open", return_value=True):
                self.assertFalse(proactive._speaker_idle("speaker"))
            with patch.object(outbox, "voice_open", return_value=False):
                self.assertTrue(proactive._speaker_idle("speaker"))
        with (
            patch.object(satellite, "idle", return_value=False),
            patch.object(outbox, "voice_open", return_value=False),
        ):
            self.assertFalse(proactive._speaker_idle("speaker"))


if __name__ == "__main__":
    unittest.main()
