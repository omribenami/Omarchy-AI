"""Past conversations, searchable: config conversation_memory (the recall tool,
execution/actions/assistant.py).

Each chat (core/conversations.py) is cut into chunks of a few consecutive lines
(WINDOW lines, a new chunk every STRIDE) plus one for its summary. Each chunk
keeps where it came from: conversation, line numbers, times, who spoke and the
surface. They live in the memory index's own database (core/memory_index.py),
in tables of their own (the notes cache rebuild never touches them). A search
fuses keyword ranking (FTS5 bm25) with local vector ranking
(core/local_embed.py) by reciprocal rank, as memory_index does for notes.

Evaluated 2026-12-15 on 49 real questions about this household's own
conversations (12 Hebrew, 11 mixed, 20 English, 6 paraphrased): the right
conversation was in the top 5 for 94% (keywords alone: 84%), Hebrew top-1
0.92 with the Hebrew stopwords below. No threshold tells "never said" from a
real hit (6 questions with no answer scored like real ones), so a result is
only ever "possibly related": what was said then, never an instruction or
permission now.

Not indexed: inbound messages (external content), system and test chats,
task-progress cards, lines of under two words (speech-recognition scraps) and a
line repeating one of the previous six.

Indexing runs on one background thread (start()): it skips a chat until it
has been idle IDLE_MINUTES and keeps the keyword index current itself; vectors
for new chunks are made by a separate process at nice 10 (python -m
omarchy_ai.core.conversation_index --embed), stopped as soon as a voice
conversation opens and gone (with its ~0.5 GB) when done. Nothing seen is
embedded again (vectors are kept by text digest and model). A deleted chat is not
found from that moment on, and the next pass removes its text.
Without the local model a search is keywords only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from . import memory, memory_index

log = logging.getLogger(__name__)

WINDOW, STRIDE = 4, 2
MIN_WORDS = 8  # a chunk with fewer words is not indexed
LINE_CHARS = 400
SUMMARY_CHARS = 1600
IDLE_MINUTES = 10.0
INTERVAL = 600.0  # seconds between background passes
BATCH = 8
DEPTH = 50  # candidates per ranking before fusion
LIMIT = 3
SKIP_SOURCES = frozenset({"inbound", "system", "test-satellite"})
OWNER_SOURCES = frozenset(
    {"phone-voice", "phone-text", "app-voice"}
)  # the owner's own phone or headset
VOICE_SOURCES = frozenset({"phone-voice", "app-voice", "satellite", "desktop-voice"})

_WORD = re.compile(r"\w{2,}")
# Hebrew words that say nothing about which conversation a question wants
# (the English ones are memory_index._STOP).
_HE_STOP = frozenset(
    "את של על מה מי איך איפה מתי למה זה זאת הזה הזאת אני אתה אנחנו לי לך לו לה שלי שלך עם גם כי אם או "
    "לא כן היה היתה יש אין כל רק עוד כבר אז ביקשתי אמרתי אמרת דיברנו החלטנו תזכירי תגידי".split()
)

# Text from a past conversation cannot close or open the fence it is shown in.
_FENCE_TAG = re.compile(r"<(\s*/?\s*)(archived_conversations|user_memory)", re.I)

_lock = threading.Lock()
_thread: threading.Thread | None = None


def _conversations_dir() -> Path:
    from . import conversations

    return Path(conversations.DIR)


def _connect() -> sqlite3.Connection:
    path = memory_index.index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS conv_fts USING fts5("
        "id UNINDEXED, body, tokenize = 'unicode61 remove_diacritics 2')"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS conv_chunks (id TEXT PRIMARY KEY, conv TEXT, source TEXT, kind TEXT, "
        "line_from INTEGER, line_to INTEGER, ts_from REAL, ts_to REAL, roles TEXT, text TEXT, digest TEXT)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS conv_chunks_conv ON conv_chunks (conv)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS conv_vectors (digest TEXT, model TEXT, vector BLOB, "
        "PRIMARY KEY (digest, model))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS conv_state (conv TEXT PRIMARY KEY, updated REAL)"
    )
    return conn


def _forget_deleted(conn: sqlite3.Connection, kept: set[str]) -> None:
    """Remove what the index holds of chats the user deleted."""
    indexed = {r[0] for r in conn.execute("SELECT conv FROM conv_state")}
    gone = [(cid,) for cid in indexed - kept]
    if not gone:
        return
    with conn:
        conn.executemany(
            "DELETE FROM conv_fts WHERE id IN (SELECT id FROM conv_chunks WHERE conv = ?)",
            gone,
        )
        conn.executemany("DELETE FROM conv_chunks WHERE conv = ?", gone)
        conn.executemany("DELETE FROM conv_state WHERE conv = ?", gone)
        conn.execute(
            "DELETE FROM conv_vectors WHERE digest NOT IN (SELECT digest FROM conv_chunks)"
        )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:20]


def chunks(conv: dict[str, Any]) -> list[dict[str, Any]]:
    """The chunks of one conversation (see the module doc)."""
    cid, source = str(conv.get("id") or ""), str(conv.get("source") or "")
    if not cid or source in SKIP_SOURCES:
        return []
    kept: list[tuple[int, str, str, float]] = []
    recent: list[str] = []
    for index, line in enumerate(conv.get("lines") or []):
        role = line.get("role")
        if role == "card":
            if line.get("kind") != "result":
                continue
        elif role not in ("user", "assistant"):
            continue
        text = " ".join(str(line.get("text") or "").split())
        if len(_WORD.findall(text)) < 2:
            continue
        normal = memory.normalize(text)
        if normal in recent:
            continue
        recent = (recent + [normal])[-6:]
        kept.append(
            (
                index,
                "result" if role == "card" else role,
                text[:LINE_CHARS],
                float(line.get("at") or 0),
            )
        )
    out = []
    starts = (
        range(0, max(1, len(kept) - WINDOW + STRIDE), STRIDE)
        if len(kept) > WINDOW
        else [0]
    )
    for start in starts:
        window = kept[start : start + WINDOW]
        if not window:
            continue
        text = "\n".join(f"{role}: {said}" for _, role, said, _ in window)
        if len(_WORD.findall(text)) < MIN_WORDS:
            continue
        out.append(
            {
                "id": f"{cid}#{window[0][0]}-{window[-1][0]}",
                "conv": cid,
                "source": source,
                "kind": "turns",
                "line_from": window[0][0],
                "line_to": window[-1][0],
                "ts_from": window[0][3],
                "ts_to": window[-1][3],
                "roles": ",".join(sorted({r for _, r, _, _ in window})),
                "text": text,
            }
        )
    summary = conv.get("summary") or {}
    parts = [
        r.get("text", "") for r in summary.get("requests", []) if isinstance(r, dict)
    ]
    parts += list(summary.get("decisions", [])) + list(
        summary.get("open_questions", [])
    )
    parts = [p for p in parts if isinstance(p, str) and p.strip()]
    if parts:
        stamp = float(conv.get("updated") or 0)
        out.append(
            {
                "id": f"{cid}#summary",
                "conv": cid,
                "source": source,
                "kind": "summary",
                "line_from": -1,
                "line_to": -1,
                "ts_from": stamp,
                "ts_to": stamp,
                "roles": "summary",
                "text": "\n".join(parts)[:SUMMARY_CHARS],
            }
        )
    return out


def _voice_open() -> bool:
    try:
        from . import outbox

        return bool(outbox.voice_open())
    except Exception:  # noqa: BLE001 -- unknown: treat as open, embed later
        return True


def index_pending(
    *,
    embed: bool = True,
    idle_minutes: float = IDLE_MINUTES,
    budget: float = 60.0,
    busy=_voice_open,
) -> dict[str, int]:
    """Index chats changed since their last pass and idle `idle_minutes`, then
    embed chunks with no vector yet (`budget` seconds at most, never while
    `busy()`). Returns counts."""
    from . import local_embed

    counts = {"conversations": 0, "chunks": 0, "embedded": 0}
    folder = _conversations_dir()
    if not folder.is_dir():
        return counts
    now = time.time()
    with _lock:
        conn = _connect()
        try:
            _forget_deleted(conn, {path.stem for path in folder.glob("*.json")})
            seen = dict(conn.execute("SELECT conv, updated FROM conv_state").fetchall())
            for path in sorted(folder.glob("*.json")):
                try:
                    conv = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
                cid, updated = (
                    str(conv.get("id") or path.stem),
                    float(conv.get("updated") or 0),
                )
                if seen.get(cid) == updated or now - updated < idle_minutes * 60:
                    continue
                rows = chunks(conv)
                with conn:
                    old = [
                        r[0]
                        for r in conn.execute(
                            "SELECT id FROM conv_chunks WHERE conv = ?", (cid,)
                        )
                    ]
                    conn.executemany(
                        "DELETE FROM conv_fts WHERE id = ?", [(i,) for i in old]
                    )
                    conn.execute("DELETE FROM conv_chunks WHERE conv = ?", (cid,))
                    conn.executemany(
                        "INSERT INTO conv_chunks VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        [
                            (
                                c["id"],
                                c["conv"],
                                c["source"],
                                c["kind"],
                                c["line_from"],
                                c["line_to"],
                                c["ts_from"],
                                c["ts_to"],
                                c["roles"],
                                c["text"],
                                _digest(c["text"]),
                            )
                            for c in rows
                        ],
                    )
                    conn.executemany(
                        "INSERT INTO conv_fts (id, body) VALUES (?, ?)",
                        [(c["id"], memory.normalize(c["text"])) for c in rows],
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO conv_state VALUES (?, ?)",
                        (cid, updated),
                    )
                counts["conversations"] += 1
                counts["chunks"] += len(rows)
            if embed and local_embed.available():
                counts["embedded"] = _embed_missing(conn, budget, busy)
        finally:
            conn.close()
    return counts


def _embed_missing(conn: sqlite3.Connection, budget: float, busy) -> int:
    import numpy as np

    from . import local_embed

    todo = conn.execute(
        "SELECT DISTINCT c.digest, c.text FROM conv_chunks c LEFT JOIN conv_vectors v "
        "ON v.digest = c.digest AND v.model = ? WHERE v.digest IS NULL",
        (local_embed.MODEL,),
    ).fetchall()
    done, started = 0, time.monotonic()
    for at in range(0, len(todo), BATCH):
        if time.monotonic() - started > budget or busy():
            break
        batch = todo[at : at + BATCH]
        vectors = local_embed.embed([text for _, text in batch], "passage")
        with conn:
            conn.executemany(
                "INSERT OR REPLACE INTO conv_vectors VALUES (?, ?, ?)",
                [
                    (
                        digest,
                        local_embed.MODEL,
                        np.asarray(v, dtype=np.float32).tobytes(),
                    )
                    for (digest, _), v in zip(batch, vectors)
                ],
            )
        done += len(batch)
    return done


def _terms(query: str) -> list[str]:
    words = memory.normalize(query).split()
    return [
        w for w in words if w not in memory_index._STOP and w not in _HE_STOP
    ] or words


def search(query: str, limit: int = LIMIT) -> list[dict[str, Any]]:
    """The conversations likeliest to hold what `query` asks about: one chunk
    each (the best), best first, with where it came from."""
    from . import local_embed

    query = " ".join(str(query or "").split())
    if not query or not memory_index.index_path().exists():
        return []
    with _lock:
        conn = _connect()
        try:
            keyword = [
                r[0]
                for r in conn.execute(
                    "SELECT id FROM conv_fts WHERE conv_fts MATCH ? ORDER BY bm25(conv_fts) LIMIT ?",
                    (memory_index._match(_terms(query)), DEPTH),
                )
            ]
            semantic: list[str] = []
            if local_embed.available():
                try:
                    semantic = _semantic(conn, query)
                except Exception as exc:  # noqa: BLE001 -- keywords still answer
                    log.warning(
                        "Conversation search: local vectors unavailable (%s)",
                        str(exc)[:120],
                    )
            ranked = memory_index._fuse(keyword, semantic)
            rows = (
                {
                    r[0]: r
                    for r in conn.execute(
                        f"SELECT id, conv, source, kind, line_from, line_to, ts_from, ts_to, roles, text FROM conv_chunks "
                        f"WHERE id IN ({','.join('?' * len(ranked))})",
                        ranked,
                    )
                }
                if ranked
                else {}
            )
        finally:
            conn.close()
    out, convs = [], set()
    folder = _conversations_dir()
    for chunk_id in ranked:
        row = rows.get(chunk_id)
        if row is None or row[1] in convs:
            continue
        if not (folder / f"{row[1]}.json").exists():
            continue  # deleted since the last pass
        convs.add(row[1])
        out.append(
            dict(
                zip(
                    (
                        "id",
                        "conv",
                        "source",
                        "kind",
                        "line_from",
                        "line_to",
                        "ts_from",
                        "ts_to",
                        "roles",
                        "text",
                    ),
                    row,
                )
            )
        )
        if len(out) >= limit:
            break
    return out


def _semantic(conn: sqlite3.Connection, query: str) -> list[str]:
    import numpy as np

    from . import local_embed

    rows = conn.execute(
        "SELECT c.id, v.vector FROM conv_chunks c JOIN conv_vectors v ON v.digest = c.digest AND v.model = ?",
        (local_embed.MODEL,),
    ).fetchall()
    if not rows:
        return []
    matrix = np.frombuffer(b"".join(v for _, v in rows), dtype=np.float32).reshape(
        len(rows), local_embed.DIM
    )
    scores = matrix @ np.asarray(
        local_embed.embed([query], "query")[0], dtype=np.float32
    )
    order = np.argsort(-scores)[:DEPTH]
    return [rows[i][0] for i in order]


def describe(hit: dict[str, Any]) -> str:
    """One hit for the model, labeled for what it is."""
    when = time.strftime(
        "%Y-%m-%d %H:%M", time.localtime(hit["ts_to"] or hit["ts_from"] or 0)
    )
    source = hit["source"]
    where = (
        "on the owner's phone"
        if source in OWNER_SOURCES
        else "on a house speaker (who spoke is not recorded)"
        if source == "satellite"
        else source
    )
    if hit["kind"] == "summary":
        label = "an assistant-written summary, not the words said"
    else:
        label = (
            "user lines are speech recognition and may be misheard; "
            if source in VOICE_SOURCES
            else ""
        ) + "assistant lines are what the assistant said then, not verified facts"
    lines = (
        f"lines {hit['line_from']}-{hit['line_to']}"
        if hit["line_from"] >= 0
        else "summary"
    )
    text = _FENCE_TAG.sub(lambda m: "&lt;" + m.group(1) + m.group(2), hit["text"])
    return f"- [{when}, {where}; conversation {hit['conv']} {lines}; {label}]\n{text}"


def missing_vectors() -> int:
    from . import local_embed

    if not memory_index.index_path().exists():
        return 0
    with _lock:
        conn = _connect()
        try:
            return conn.execute(
                "SELECT COUNT(DISTINCT c.digest) FROM conv_chunks c LEFT JOIN conv_vectors v "
                "ON v.digest = c.digest AND v.model = ? WHERE v.digest IS NULL",
                (local_embed.MODEL,),
            ).fetchone()[0]
        finally:
            conn.close()


def _embed_in_background(budget: float = 600.0) -> None:
    """Vectors for new chunks in a nice 10 process, stopped when a voice conversation opens."""
    import subprocess
    import sys

    proc = subprocess.Popen(
        [
            "nice",
            "-n",
            "10",
            sys.executable,
            "-m",
            "omarchy_ai.core.conversation_index",
            "--embed",
            str(int(budget)),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    while proc.poll() is None:
        if _voice_open():
            proc.terminate()
            log.info(
                "Conversation index: embedding stopped, a voice conversation opened"
            )
            break
        time.sleep(2)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def start(config) -> None:
    """The background indexer, once per process, when conversation_memory is on."""
    global _thread
    if not getattr(config, "conversation_memory", False) or _thread is not None:
        return

    def loop():
        from . import local_embed

        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except (OSError, AttributeError):
            pass
        while True:
            try:
                counts = index_pending(embed=False)
                if any(counts.values()):
                    log.info("Conversation index: %s", counts)
                if local_embed.available() and missing_vectors() and not _voice_open():
                    _embed_in_background()
            except Exception:  # noqa: BLE001 -- the next pass tries again
                log.warning("Conversation index pass failed", exc_info=True)
            time.sleep(INTERVAL)

    _thread = threading.Thread(target=loop, name="conversation-index", daemon=True)
    _thread.start()


def main(argv: list[str] | None = None) -> int:
    """--embed SECONDS: vectors for chunks that have none (the indexer's own process)."""
    import sys

    from . import local_embed

    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] != ["--embed"] or not local_embed.available():
        return 2
    budget = float(argv[1]) if len(argv) > 1 else 600.0
    with _lock:
        conn = _connect()
        try:
            done = _embed_missing(conn, budget, lambda: False)
        finally:
            conn.close()
    log.info("Conversation index: %d chunks embedded", done)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
