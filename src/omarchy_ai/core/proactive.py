"""Things she says or offers by herself, from the house's own state.

The user's rules file (proactive_rules_path, YAML) names entities of a smart
home and what to do when they change: say something on a speaker ("Shabbat
shalom" when a calendar sensor turns on, a greeting when a person comes
home), offer something and act only on a yes (start the goodnight
routine), or push it to the phone. A local program (proactive_state_command)
streams the states: JSON {"entities": [...]} on stdin, then one line
{entity_id: {"state": ..., "attributes": {...}}} with all of them and a line
each time one changes; it is started again when it exits. No polling: a
minute timer checks time windows against the states already known. An id
"entity@attribute" reads one attribute as a state (who unlocked a door).

A `music` section learns when music plays (a media player's artist, by
weekday and hour) and offers it at those hours while someone is home.

Everything goes through voice/satellite.announce(), so quiet hours and the
2026-10-29 guards (a wake-word conversation holds it until the user speaks)
apply. On top of that: nothing when nobody is home, an offer only while the
speaker is idle and no talk is open on another device, at most one offer per
rule a day, and a gap between any two things she starts (the user disliked
bursts of announcements, 2026-10).

A rule with `briefing: true` (a greeting) also gets what is worth knowing
right now: the top-level `briefing_command` (local, personal) is run when it
fires, JSON {"rule", "home_now"} on stdin, and prints one JSON object (the
forecast, the thermostats, today's events, anything left open...) that goes
into the line's context as "worth_knowing"; the rule's text says what to make
of it. A command that fails or is slow only leaves it out.

A greeting's `with` (a list of {name, if, group}) names who may have come
home together with them: the names whose conditions hold go into the line as
"came_home_with" (not one whose own greeting went out in the last
`group_minutes`, 60 by default), and their own greeting's group counts as fired (one hello
for both, not a second one twenty minutes later).

A top-level `quiet_when` (a list of conditions, each with an optional
`window`) keeps every speaker quiet while any of them holds, like quiet hours
(the goodnight routine switched on early, user 2026-11-04).
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
import threading
import time
from pathlib import Path

import yaml

from ..config import STATE_DIR
from . import statefile

log = logging.getLogger(__name__)

STATE_PATH = STATE_DIR / "proactive.json"
MUSIC_LOG_PATH = STATE_DIR / "proactive_music.jsonl"
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
TIMER_SECONDS = (
    10  # local only (no Home Assistant call): "for N seconds" rules land on time
)
RETURN_GRACE_SECONDS = 900  # "back from an absence" counts this long after it
RESTART_SECONDS = (10, 30, 60, 300)
PENDING_SECONDS = 600  # a "say" the speaker could not take is retried this long
MUSIC_LOG_DAYS = 120
DEFAULT_GAP_MINUTES = 15
STALE_SECONDS = 600  # saved states older than this are not compared with
BRIEFING_SECONDS = 8  # a greeting waits this long at most for what is worth knowing


def _list(value) -> list:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def _window(spec: str) -> tuple[datetime.time, datetime.time] | None:
    try:
        start, end = (
            datetime.time.fromisoformat(p.strip()) for p in str(spec).split("-")
        )
    except ValueError:
        return None
    return start, end


def _inside(spec: str, at: datetime.datetime) -> bool:
    span = _window(spec)
    if span is None:
        return False
    start, end = span
    t = at.time()
    return start <= t < end if start <= end else (t >= start or t < end)


def _day_ok(rule: dict, at: datetime.datetime) -> bool:
    days = [str(d).lower()[:3] for d in _list(rule.get("days"))]
    return not days or DAYS[at.weekday()] in days


def _seed(*parts) -> int:
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:8], 16)


class Engine:
    """One poll a tick: compare states with the last poll and fire rules."""

    def __init__(
        self,
        config,
        rules: dict,
        *,
        deliver=None,
        state_path: Path | None = None,
        music_log_path: Path | None = None,
        reader=None,
    ):
        self.config = config
        self.rules = rules or {}
        self.state_path = state_path or STATE_PATH
        self.music_log_path = music_log_path or MUSIC_LOG_PATH
        self._deliver = deliver or _deliver
        self._read = (
            reader  # tests: a function of the entity ids; live, run() feeds apply()
        )
        self.prev: dict[str, str] = {}
        self.since: dict[str, float] = {}  # entity -> when it took its current state
        self.seen: dict[str, float] = {}  # "entity=state" -> last time it had it
        self.fired: dict[str, float] = {}  # rule id -> last time
        self.fired_on: dict[str, str] = {}  # rule id -> date of the last fire
        self.lasted: dict[
            str, float
        ] = {}  # entity -> how long its previous state lasted
        self.returned: dict[
            str, float
        ] = {}  # entity -> how long it was away before it came home
        self.entered: dict[
            str, float
        ] = {}  # "entity=state" -> when it last turned to it
        self.held: dict[
            str, bool
        ] = {}  # rule id -> its for_minutes already fired in this stretch
        self.last_started = 0.0  # the last thing she started, any rule
        self.music_last: str = ""
        self.pending: list[dict] = []
        self._attrs: dict[str, dict] = {}
        self._before: dict[str, float] = {}
        self._first = True
        # The state stream and the timer apply from threads of their own: a
        # rule still being delivered by one (a greeting waits seconds for its
        # briefing) must not be fired again by the other.
        self._lock = threading.Lock()
        self._load()

    # ------------------------------------------------------------ persistence
    def _load(self) -> None:
        try:
            data = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return
        self.prev = data.get("prev", {})
        self.since = data.get("since", {})
        self.seen = data.get("seen", {})
        self.fired = data.get("fired", {})
        self.fired_on = data.get("fired_on", {})
        self.lasted = data.get("lasted", {})
        self.returned = data.get("returned", {})
        self.entered = data.get("entered", {})
        self.held = data.get("held", {})
        self.last_started = data.get("last_started", 0.0)
        self.music_last = data.get("music_last", "")
        # Down for a while: what changed meanwhile is old news, not an event
        # (a restart two hours into Shabbat says no "Shabbat shalom"). A
        # last tick in the future (the clock went back) is as unknown as an old one.
        self._first = (
            not self.prev or abs(time.time() - data.get("last_tick", 0)) > STALE_SECONDS
        )

    def _save(self, now: float) -> None:
        """`now` is the tick's own clock, the one every other saved time uses."""
        data = {
            "prev": self.prev,
            "since": self.since,
            "seen": self.seen,
            "fired": self.fired,
            "fired_on": self.fired_on,
            "lasted": self.lasted,
            "returned": self.returned,
            "entered": self.entered,
            "held": self.held,
            "last_started": self.last_started,
            "music_last": self.music_last,
            "last_tick": now,
        }
        try:
            statefile.atomic_write_text(
                self.state_path, json.dumps(data, ensure_ascii=False)
            )
        except OSError:
            log.warning("proactive: state not saved", exc_info=True)

    # ------------------------------------------------------------- the rules
    def _rule_list(self) -> list[dict]:
        return [
            r
            for r in _list(self.rules.get("rules"))
            if isinstance(r, dict) and r.get("id") and r.get("enabled", True)
        ]

    def _home_states(self) -> list[str]:
        return [str(s) for s in _list(self.rules.get("home_states") or ["home"])]

    def watched(self) -> list[str]:
        """Every id the rules name, "entity@attribute" ones included."""
        ids = set(_list(self.rules.get("presence")))

        def conds(items):
            for cond in _list(items):
                if isinstance(cond, dict):
                    ids.add(cond.get("entity"))
                    conds(cond.get("any"))

        music = self.rules.get("music") or {}
        for rule in self._rule_list() + [music]:
            for trig in _list(rule.get("when")):
                ids.add(trig.get("entity"))
            conds(rule.get("if"))
            ids.update(_list(rule.get("context")))
        if music.get("player"):
            ids.add(music["player"])
        conds(self.rules.get("quiet_when"))
        return sorted(i for i in ids if isinstance(i, str) and i)

    def entities(self) -> list[str]:
        """What the state program is asked for: the real entities."""
        return sorted({i.split("@", 1)[0] for i in self.watched()})

    def someone_home(self) -> bool:
        people = _list(self.rules.get("presence"))
        if not people:
            return True
        return any(self.prev.get(p) in self._home_states() for p in people)

    def who_home(self) -> list[str]:
        return [
            p
            for p in _list(self.rules.get("presence"))
            if self.prev.get(p) in self._home_states()
        ]

    def quiet(self, now: float | None = None) -> bool:
        """A `quiet_when` condition holds (inside its window, if it has one)."""
        now = time.time() if now is None else now
        at = datetime.datetime.fromtimestamp(now)
        return any(
            isinstance(c, dict)
            and (not c.get("window") or _inside(c["window"], at))
            and self._condition({k: v for k, v in c.items() if k != "window"}, now)
            for c in _list(self.rules.get("quiet_when"))
        )

    def _matches(self, value, want) -> bool:
        if want is None:
            return True
        wanted = [str(w) for w in _list(want)]
        if "@home" in wanted:
            wanted = [w for w in wanted if w != "@home"] + self._home_states()
        return str(value) in wanted

    def _conditions(self, rule: dict, now: float) -> bool:
        return all(
            self._condition(cond, now)
            for cond in _list(rule.get("if"))
            if isinstance(cond, dict)
        )

    def _condition(self, cond: dict, now: float) -> bool:
        if "any" in cond:
            return any(
                self._condition(c, now)
                for c in _list(cond["any"])
                if isinstance(c, dict)
            )
        entity = str(cond.get("entity") or "")
        value = self.prev.get(entity)
        if "away_minutes" in cond:
            # Out of the home states that long, or back from such an absence
            # within the last few minutes (a phone that told the house first).
            limit = float(cond["away_minutes"]) * 60
            if value in self._home_states():
                return (
                    now - self.since.get(entity, -1e18) <= RETURN_GRACE_SECONDS
                    and self.returned.get(entity, 0) >= limit
                )
            last = max(
                (self.seen.get(f"{entity}={w}", -1e18) for w in self._home_states()),
                default=-1e18,
            )
            return now - last >= limit
        if "since_minutes" in cond:  # turned to that state lately (not merely is in it)
            limit = float(cond["since_minutes"]) * 60
            return any(
                now - self.entered.get(f"{entity}={x}", -1e18) <= limit
                for x in _list(cond.get("state"))
            )
        if (
            "within_minutes" in cond
        ):  # had that state at some point lately (now included)
            limit = float(cond["within_minutes"]) * 60
            states = [str(x) for x in _list(cond.get("state"))]
            return any(
                value == x or now - self.seen.get(f"{entity}={x}", -1e18) <= limit
                for x in states
            )
        if "state" in cond and not self._matches(value, cond["state"]):
            return False
        if "not" in cond and self._matches(value, cond["not"]):
            return False
        if (
            "for_minutes" in cond
            and now - self.since.get(entity, now) < float(cond["for_minutes"]) * 60
        ):
            return False  # in that state, but not for long enough
        return True

    def next_due(self, now: float) -> float | None:
        """When the next "for N minutes" trigger matures (the timer wakes
        then, not on its next round), or None."""
        due = []
        for rule in self._rule_list():
            for trig in _list(rule.get("when")):
                entity = trig.get("entity")
                if trig.get("for_minutes") is None or self.held.get(
                    f"{rule['id']}:{entity}"
                ):
                    continue
                if entity in self.prev and self._matches(
                    self.prev[entity], trig.get("to")
                ):
                    at = (
                        self._in_since(entity, trig.get("to"), now)
                        + float(trig["for_minutes"]) * 60
                    )
                    if at > now:
                        due.append(at)
        return min(due) if due else None

    def _in_since(self, entity: str, want, now: float) -> float:
        """When it entered the wanted states: a move between two of them (two
        overlapping home zones) does not start the count again."""
        out = [
            t
            for key, t in self.seen.items()
            if key.startswith(entity + "=")
            and not self._matches(key.split("=", 1)[1], want)
        ]
        return (
            max(out) if out else self.since.get(entity, now)
        )  # seen["x=out"]: when it left that state

    def _triggered(
        self, rule: dict, changed: dict, now: float, at: datetime.datetime
    ) -> bool | str:
        rid = rule["id"]
        triggers = _list(rule.get("when"))
        if rule.get("window") and not triggers:
            # Once a day at a moment inside the window, the same moment all
            # day (a restart does not move it); not before it.
            span = _window(rule["window"])
            if span is None or not _day_ok(rule, at) or not _inside(rule["window"], at):
                return False
            start = datetime.datetime.combine(at.date(), span[0])
            if span[1] > span[0]:
                length = (
                    datetime.datetime.combine(at.date(), span[1]) - start
                ).total_seconds()
            else:
                length = 3600.0
            offset = _seed(rid, at.date()) % max(60, int(length * 0.6))
            return (at - start).total_seconds() >= offset
        for trig in triggers:
            entity = trig.get("entity")
            if not entity:
                continue
            value = self.prev.get(entity)
            if trig.get("for_minutes") is not None:
                key = f"{rid}:{entity}"
                if not self._matches(value, trig.get("to")):
                    self.held.pop(key, None)
                    continue
                if self.held.get(key):
                    continue
                if (
                    now - self._in_since(entity, trig.get("to"), now)
                    >= float(trig["for_minutes"]) * 60
                ):
                    return key  # marked held once it fires: open with nobody home, then someone comes
                continue
            if entity not in changed:
                continue
            old = changed[entity]
            if old is None:
                continue  # first time seen: no transition
            if not self._matches(value, trig.get("to")):
                continue
            if "from" in trig and not self._matches(old, trig["from"]):
                continue
            if "from_not" in trig and self._matches(old, trig["from_not"]):
                continue
            if (
                "from_for_minutes" in trig
                and self.lasted.get(entity, 0) < float(trig["from_for_minutes"]) * 60
            ):
                continue  # a flicker (a tracker that drops for a minute), not a real change
            if "away_minutes" in trig:
                # Away that long: since it was last in a `to` state, whatever
                # it passed through meanwhile (work, a shop, the road).
                wanted = [str(t) for t in _list(trig.get("to"))]
                if "@home" in wanted:
                    wanted = [w for w in wanted if w != "@home"] + self._home_states()
                last = max(
                    (self._before.get(f"{entity}={w}", -1e18) for w in wanted),
                    default=-1e18,
                )
                if now - last < float(trig["away_minutes"]) * 60:
                    continue
            attrs = self._attrs.get(entity) or {}
            if any(
                str(attrs.get(k)) not in [str(v) for v in _list(want)]
                for k, want in (trig.get("attributes") or {}).items()
            ):
                continue
            return True
        return False

    def _allowed(self, rule: dict, now: float, at: datetime.datetime) -> bool:
        rid = rule["id"]
        if (
            rule.get("window")
            and _list(rule.get("when"))
            and not _inside(rule["window"], at)
        ):
            return False
        if not _day_ok(rule, at):
            return False
        cooldown = float(rule.get("cooldown_minutes", 0)) * 60
        if cooldown and now - self.fired.get(rid, -1e18) < cooldown:
            return False
        if (
            rule.get("once_a_day", bool(rule.get("offer") or rule.get("window")))
            and self.fired_on.get(rid) == at.date().isoformat()
        ):
            return False
        if (
            rule.get("home", True)
            and rule.get("channel", "speaker") == "speaker"
            and not self.someone_home()
        ):
            return False
        if rule.get("away") and self.someone_home():
            return False
        if (
            rule.get("group")
            and now - self.fired.get("group:" + str(rule["group"]), -1e18)
            < float(rule.get("group_minutes", 30)) * 60
        ):
            return False  # one homecoming, one greeting
        if not self._conditions(rule, now):
            return False
        return True

    def _gap_ok(self, rule: dict, now: float) -> bool:
        if rule.get("urgent") or rule.get("channel", "speaker") != "speaker":
            return True
        gap = float(self.rules.get("gap_minutes", DEFAULT_GAP_MINUTES)) * 60
        return now - self.last_started >= gap

    def _context(self, rule: dict, now: float) -> dict:
        ctx: dict[str, object] = {}
        for entity in _list(rule.get("context")):
            if entity in self.prev:
                extra = {
                    k: v
                    for k, v in (self._attrs.get(entity) or {}).items()
                    if k != "friendly_name"
                }
                ctx[entity] = (
                    {"state": self.prev[entity], **extra}
                    if extra
                    else self.prev[entity]
                )
        home = self.who_home()
        if home:
            ctx["home_now"] = home
        together = [c for c in self._companions(rule, now) if c.get("name")]
        if together:
            ctx["came_home_with"] = [str(c["name"]) for c in together]
        if rule.get("briefing"):
            brief = self._briefing(rule, home)
            if brief:
                ctx["worth_knowing"] = brief
        return ctx

    def _companions(self, rule: dict, now: float) -> list[dict]:
        # Not one already greeted (their own hello went out a minute ago).
        return [
            c
            for c in _list(rule.get("with"))
            if isinstance(c, dict)
            and self._conditions(c, now)
            and not (
                c.get("group")
                and now - self.fired.get("group:" + str(c["group"]), -1e18)
                < float(c.get("group_minutes", 60)) * 60
            )
        ]

    def _briefing(self, rule: dict, home: list[str]) -> dict:
        command = self.rules.get("briefing_command")
        if not command:
            return {}
        import subprocess

        try:
            done = subprocess.run(
                [str(Path(str(command)).expanduser())],
                capture_output=True,
                text=True,
                input=json.dumps({"rule": rule["id"], "home_now": home}),
                timeout=BRIEFING_SECONDS,
            )
            data = json.loads(done.stdout or "{}")
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            log.warning("proactive: briefing for %s left out: %s", rule["id"], exc)
            return {}
        if done.returncode or not isinstance(data, dict):
            log.warning(
                "proactive: briefing for %s left out: %s",
                rule["id"],
                (done.stderr or "")[-200:],
            )
            return {}
        return data

    def _entry(self, rule: dict, now: float) -> dict:
        kind = "offer" if rule.get("offer") else "say"
        entry = {
            "id": f"proactive:{rule['id']}:{int(now)}",
            "proactive": kind,
            "title": rule["id"],
            "instruction": str(rule.get("offer") or rule.get("say") or ""),
            "context": self._context(rule, now),
        }
        if rule.get("speaker") or self.rules.get("speaker"):
            entry["speaker"] = rule.get("speaker") or self.rules.get("speaker")
        if rule.get("on_yes"):
            entry["on_yes"] = rule["on_yes"]
        return entry

    def _fire(
        self, rule: dict, now: float, at: datetime.datetime, retry: bool = False
    ) -> bool:
        entry = self._entry(rule, now)
        channel = rule.get("channel", "speaker")
        if (
            channel == "speaker"
            and entry["proactive"] == "offer"
            and not _speaker_idle(entry.get("speaker"))
        ):
            return False  # someone is talking to her: not now (a window rule tries again next tick)
        if not self._deliver(entry, channel, rule):
            if (
                channel == "speaker"
                and entry["proactive"] == "say"
                and _list(rule.get("when"))
                and not retry
            ):
                self.pending.append({"rule": rule, "until": now + PENDING_SECONDS})
            return False
        self.fired[rule["id"]] = now
        self.fired_on[rule["id"]] = at.date().isoformat()
        if rule.get("group"):
            self.fired["group:" + str(rule["group"])] = now
        names = set(entry["context"].get("came_home_with") or [])
        for companion in _list(rule.get("with")):
            if (
                isinstance(companion, dict)
                and companion.get("group")
                and str(companion.get("name")) in names
            ):
                self.fired["group:" + str(companion["group"])] = now
        if channel == "speaker":
            self.last_started = now
        log.info("proactive: %s %s (%s)", entry["proactive"], rule["id"], channel)
        return True

    # ------------------------------------------------------------------ music
    def _log_music(self, now: float, at: datetime.datetime) -> None:
        music = self.rules.get("music") or {}
        player = music.get("player")
        if not player:
            return
        state = self.prev.get(player)
        attrs = self._attrs.get(player) or {}
        artist = str(attrs.get("media_artist") or "").strip()
        if state != "playing" or not artist:
            return
        key = f"{artist}|{attrs.get('media_title') or ''}"
        if key == self.music_last:
            return
        self.music_last = key
        line = {
            "ts": now,
            "date": at.date().isoformat(),
            "weekday": at.weekday(),
            "hour": at.hour,
            "artist": artist,
            "title": str(attrs.get("media_title") or ""),
        }
        try:
            self.music_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.music_log_path.open("a") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
        except OSError:
            log.warning("proactive: music log not written", exc_info=True)

    def music_habit(self, at: datetime.datetime) -> list[str]:
        """The artists usually played at this weekday and hour (on at least
        min_days different days), most played first; [] when none."""
        music = self.rules.get("music") or {}
        min_days = int(music.get("min_days", 2))
        cutoff = time.time() - MUSIC_LOG_DAYS * 86400
        days: set[str] = set()
        counts: dict[str, int] = {}
        try:
            lines = self.music_log_path.read_text().splitlines()
        except OSError:
            return []
        for raw in lines:
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if (
                line.get("ts", 0) < cutoff
                or line.get("weekday") != at.weekday()
                or line.get("hour") != at.hour
            ):
                continue
            days.add(line.get("date", ""))
            for artist in str(line.get("artist", "")).split(","):
                artist = artist.strip()
                if artist:
                    counts[artist] = counts.get(artist, 0) + 1
        if len(days) < min_days:
            return []
        return [a for a, _ in sorted(counts.items(), key=lambda kv: -kv[1])][:3]

    def _music_offer(self, now: float, at: datetime.datetime) -> None:
        music = self.rules.get("music") or {}
        if not music.get("player") or not music.get("offer", True):
            return
        rid = "music"
        if (
            self.fired_on.get(rid) == at.date().isoformat()
            and int(music.get("max_per_day", 1)) <= 1
        ):
            return
        if music.get("window") and not _inside(music["window"], at):
            return
        if at.minute < _seed(rid, at.date(), at.hour) % 40:
            return  # not on the hour: a moment inside it
        if self.prev.get(music["player"]) == "playing" or not self.someone_home():
            return
        if not self._conditions(music, now):
            return
        artists = self.music_habit(at)
        if not artists:
            return
        rule = {
            "id": rid,
            "speaker": music.get("speaker"),
            "offer": (
                f"Around this time the household usually listens to {', '.join(artists)}. Offer, in one "
                f"short sentence, to put on {artists[0]} (or something similar)."
            ),
            "on_yes": {
                "tool": music.get("tool", "music"),
                "args": {"query": artists[0], "media_type": "artist"},
            },
        }
        if self._gap_ok(rule, now):
            self._fire(rule, now, at)

    # ------------------------------------------------------------------- tick
    def tick(
        self, now: float | None = None, at: datetime.datetime | None = None
    ) -> None:
        """Read every state (tests' reader) and apply them."""
        self.apply(self._read(self.entities()) if self._read else {}, now, at)

    def apply(
        self,
        updates: dict,
        now: float | None = None,
        at: datetime.datetime | None = None,
    ) -> None:
        """New states from the stream ({} from the minute timer: only time
        windows and how long things have lasted move on)."""
        with self._lock:
            self._apply(updates, now, at)

    def _apply(
        self,
        updates: dict,
        now: float | None,
        at: datetime.datetime | None,
    ) -> None:
        now = time.time() if now is None else now
        at = at or datetime.datetime.fromtimestamp(now)
        updates = {k: v for k, v in (updates or {}).items() if isinstance(v, dict)}
        if self._first and not updates:
            return  # nothing known yet
        for entity, data in list(updates.items()):
            self._attrs[entity] = data.get("attributes") or {}
            for pseudo in self.watched():
                if pseudo.startswith(entity + "@"):
                    updates[pseudo] = {
                        "state": self._attrs[entity].get(pseudo.split("@", 1)[1])
                    }
        self._before = dict(self.seen)
        changed: dict[str, str | None] = {}
        for entity, data in updates.items():
            value = str(data.get("state"))
            old = self.prev.get(entity)
            if old != value:
                changed[entity] = None if self._first else old
                self.lasted[entity] = now - self.since.get(entity, now)
                if old is not None:
                    self.seen[f"{entity}={old}"] = now  # had it until now
                    homes = self._home_states()
                    if value in homes and old not in homes:  # how long it was away
                        self.returned[entity] = now - max(
                            (self._before.get(f"{entity}={w}", -1e18) for w in homes),
                            default=-1e18,
                        )
                self.prev[entity] = value
                self.since[entity] = now
                if old is not None:
                    self.entered[f"{entity}={value}"] = now
        for entity, value in self.prev.items():
            self.seen[f"{entity}={value}"] = now
        first, self._first = self._first, False
        if not first:
            self._log_music(now, at)
            self.pending = [p for p in self.pending if p["until"] > now]
            for item in list(self.pending):
                if self._gap_ok(item["rule"], now) and self._fire(
                    item["rule"], now, at, retry=True
                ):
                    self.pending.remove(item)
            for rule in self._rule_list():
                hit = self._triggered(rule, changed, now, at)
                if not hit:
                    continue
                if not self._allowed(rule, now, at) or not self._gap_ok(rule, now):
                    continue
                pending = len(self.pending)
                if (
                    self._fire(rule, now, at) or len(self.pending) > pending
                ) and isinstance(hit, str):
                    self.held[hit] = True
            self._music_offer(now, at)
        self._save(now)


# --------------------------------------------------------------- delivery
_engine: Engine | None = None  # the live one (run()); satellite.quiet_now asks it


def house_speaker() -> str | None:
    """The speaker the house's lines are said on (proactive.yaml top-level `speaker`), if set."""
    engine = _engine
    speaker = engine.rules.get("speaker") if engine is not None else None
    return str(speaker) if speaker else None


def speaker_quiet(now: float | None = None) -> bool:
    """The house says the speakers keep quiet now (`quiet_when`)."""
    engine = _engine
    try:
        return bool(engine is not None and engine.quiet(now))
    except Exception:
        log.warning("proactive: quiet_when check failed", exc_info=True)
        return False


def _speaker_idle(host: str | None) -> bool:
    """The speaker waits for its wake word and nobody talks to her anywhere
    else either (the phone, the desktop, the text chat): an offer does not cut
    in on a talk on another device (live 2026-11-04: the goodnight offer woke
    the speaker three seconds into a phone call)."""
    from ..voice import satellite
    from . import outbox

    return satellite.idle(host or "") and not outbox.voice_open()


def _deliver(entry: dict, channel: str, rule: dict) -> bool:
    if channel == "phone":
        from . import outbox

        used = outbox.send(
            outbox.Message(
                kind=outbox.ALERT,
                title=str(rule.get("title") or rule["id"]),
                body=str(rule.get("say") or rule.get("offer") or ""),
                channels=(outbox.PUSH,),
                dedupe_key=entry["id"],
            )
        )
        return bool(used)
    from ..voice import satellite

    return satellite.announce(entry)


def load(path) -> dict:
    try:
        data = yaml.safe_load(Path(path).expanduser().read_text()) or {}
    except FileNotFoundError:
        return {}
    except (OSError, yaml.YAMLError):
        log.warning(
            "proactive: %s is not readable YAML; no proactive rules",
            path,
            exc_info=True,
        )
        return {}
    return data if isinstance(data, dict) else {}


async def run(config) -> None:
    """The daemon's loop while a rules file and a state command are set up:
    the command's stream feeds the engine, a minute timer moves time on, and
    the rules are re-read when the file changes (the stream started again
    when they name other entities)."""
    import asyncio

    path = Path(str(getattr(config, "proactive_rules_path", "") or "")).expanduser()
    command = getattr(config, "proactive_state_command", None)
    if not command or not path.is_file():
        return
    global _engine
    engine = _engine = Engine(config, load(path))
    log.info("proactive: %d rule(s) from %s", len(engine._rule_list()), path)
    mtime = path.stat().st_mtime

    async def timer():
        nonlocal mtime
        while True:
            due = engine.next_due(time.time())
            await asyncio.sleep(
                TIMER_SECONDS
                if due is None
                else max(0.2, min(TIMER_SECONDS, due - time.time() + 0.05))
            )
            try:
                current = path.stat().st_mtime if path.is_file() else None
                if current != mtime:
                    mtime = current
                    engine.rules = load(path) if current else {}
                    log.info("proactive: rules reloaded (%d)", len(engine._rule_list()))
                await asyncio.to_thread(engine.apply, {})
            except Exception:
                log.warning("proactive timer failed", exc_info=True)

    clock = asyncio.create_task(timer())
    failures = 0
    try:
        while True:
            asked = engine.entities()
            started = time.monotonic()
            try:
                proc = await asyncio.create_subprocess_exec(
                    str(Path(command).expanduser()),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=4 * 1024 * 1024,
                )
            except OSError as exc:
                log.warning("proactive: state command did not start: %s", exc)
                proc = None
            if proc is not None:
                assert proc.stdin and proc.stdout and proc.stderr  # all three are PIPEs
                try:
                    proc.stdin.write((json.dumps({"entities": asked}) + "\n").encode())
                    await proc.stdin.drain()
                except OSError:
                    pass  # it ended at once: its output below says why
                proc.stdin.close()
                try:
                    while engine.entities() == asked:
                        try:
                            raw = await asyncio.wait_for(
                                proc.stdout.readline(), TIMER_SECONDS
                            )
                        except asyncio.TimeoutError:
                            continue
                        if not raw:
                            break
                        try:
                            line = json.loads(raw)
                        except ValueError:
                            continue
                        if isinstance(line, dict):
                            try:
                                await asyncio.to_thread(engine.apply, line)
                            except Exception:  # noqa: BLE001 -- the next line still counts
                                log.warning(
                                    "proactive: state line failed", exc_info=True
                                )
                    else:
                        log.info(
                            "proactive: rules name other entities; starting the state stream again"
                        )
                finally:
                    if proc.returncode is None:
                        proc.kill()
                    err = (await proc.stderr.read()).decode(errors="replace").strip()
                    await proc.wait()
                if err:
                    log.warning("proactive: state stream ended: %s", err[-200:])
            failures = 0 if time.monotonic() - started > 300 else failures + 1
            await asyncio.sleep(
                RESTART_SECONDS[min(failures, len(RESTART_SECONDS) - 1)]
            )
    finally:
        clock.cancel()
