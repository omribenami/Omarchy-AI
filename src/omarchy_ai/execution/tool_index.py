"""Tool retrieval: which catalog tools a request is most likely about.

With `tool_routing: retrieval` (config.py) the live model no longer sees the
catalog's signatures; it says what the user wants in use_tool's `request`,
and execution/catalog.py asks Jev to choose among the few tools this module
ranks first (then a broader list, then the whole catalog, only when Jev
says the tool is not among them).

The ranking fuses two orders by reciprocal rank (core/memory_index._fuse):
cosine similarity of Gateway embeddings (the same model and endpoint as the
memory index), and catalog._keyword_rank. Embeddings are a cache:
tool_index.sqlite3 in STATE_DIR keeps one vector per tool and digest of its
text, so a new or changed tool (a user tool approved mid-conversation, a
description edited) is embedded the next time anything is ranked, in the
same request as the query. Query vectors are kept in memory (QUERY_CACHE).
Any embedding failure ranks by keywords alone, and the evidence says so.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import closing
from pathlib import Path

log = logging.getLogger(__name__)

INDEX_NAME = "tool_index.sqlite3"
QUERY_CACHE = 256
QUERY_TIMEOUT = 2.0  # a voice request waits on this; keywords answer after it
WARM_TIMEOUT = 20.0

_lock = threading.Lock()
_vectors: dict[str, list[float]] = {}  # digest -> vector, loaded from the index
_loaded = False
_queries: OrderedDict[str, list[float]] = OrderedDict()


def index_path() -> Path:
    from ..config import STATE_DIR

    return Path(STATE_DIR) / INDEX_NAME


def tool_text(tool: dict) -> str:
    """What a tool is embedded as: its name in words, description, parameters."""
    props = (tool.get("parameters") or {}).get("properties") or {}
    params = ", ".join(props)
    text = f"{tool['name'].replace('_', ' ')}: {' '.join(str(tool.get('description') or '').split())}"
    return (text[:1500] + (f" Parameters: {params}." if params else ""))[:1800]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def _norm_query(text: str) -> str:
    return " ".join(str(text or "").lower().split())[:600]


def _open() -> sqlite3.Connection:
    path = index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=2)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS vectors (digest TEXT PRIMARY KEY, name TEXT, vector TEXT)"
    )
    return conn


def _load() -> None:
    global _loaded
    if _loaded:
        return
    try:
        with closing(_open()) as conn:
            for digest, vector in conn.execute("SELECT digest, vector FROM vectors"):
                _vectors[digest] = json.loads(vector)
    except (sqlite3.DatabaseError, OSError, ValueError):
        log.warning("tool index unreadable; rebuilding", exc_info=True)
        index_path().unlink(missing_ok=True)
        _vectors.clear()
    _loaded = True


def _store(rows: list[tuple[str, str, list[float]]]) -> None:
    try:
        with closing(_open()) as conn, conn:
            conn.executemany(
                "INSERT OR REPLACE INTO vectors (digest, name, vector) VALUES (?, ?, ?)",
                [(d, n, json.dumps(v)) for d, n, v in rows],
            )
    except (sqlite3.DatabaseError, OSError):
        log.warning("tool index not saved; vectors stay in memory", exc_info=True)


_conn = threading.local()  # one kept-alive HTTPS connection per thread


def _embed(texts: list[str], timeout: float) -> list[list[float]]:
    """One Gateway embeddings request: memory_index's model, endpoint and key
    file (the key is read there and never logged), with this call's timeout.
    The connection is kept alive per thread: measured 2026-12-14, a new TLS
    connection made a one-text request take ~417 ms (median), a reused one ~300 ms."""
    import http.client
    from urllib.parse import urlsplit

    from ..core import memory_index

    url = urlsplit(memory_index.EMBED_URL)
    body = json.dumps({"model": memory_index.EMBED_MODEL, "input": texts})
    headers = {
        "Authorization": "Bearer " + memory_index._gateway_key(),
        "Content-Type": "application/json",
    }
    for attempt in (0, 1):
        conn = getattr(_conn, "c", None)
        if conn is None:
            conn = _conn.c = http.client.HTTPSConnection(url.netloc, timeout=timeout)
        conn.timeout = timeout
        if conn.sock is not None:
            conn.sock.settimeout(timeout)
        try:
            conn.request("POST", url.path, body, headers)
            response = conn.getresponse()
            data = response.read()
        except (http.client.HTTPException, OSError):
            conn.close()
            _conn.c = None
            if attempt:  # a stale kept-alive connection gets one fresh try
                raise
            continue
        if response.status != 200:
            raise OSError(f"embeddings HTTP {response.status}")
        rows = sorted(json.loads(data)["data"], key=lambda r: r["index"])
        return [[float(x) for x in r["embedding"]] for r in rows]
    raise OSError("embeddings unavailable")


def _vectors_for(tools: dict[str, dict], query: str | None, timeout: float, embed=None):
    """(query vector or None, {name: vector}); one Gateway request embeds the
    query and every tool whose text is new or changed."""
    embed = embed or _embed
    with _lock:
        _load()
        digests = {name: _digest(tool_text(t)) for name, t in tools.items()}
        missing = [n for n in tools if digests[n] not in _vectors]
        key = _norm_query(query) if query else ""
        cached = _queries.get(key) if key else None
        if cached is not None:
            _queries.move_to_end(key)
    texts = ([query] if query and cached is None else []) + [
        tool_text(tools[n]) for n in missing
    ]
    if texts:
        vectors = embed(texts, timeout)
        if len(vectors) != len(texts):
            raise ValueError("embedding count mismatch")
        offset = 1 if query and cached is None else 0
        rows = [(digests[n], n, v) for n, v in zip(missing, vectors[offset:])]
        with _lock:
            for d, _, v in rows:
                _vectors[d] = v
            if offset:
                cached = vectors[0]
                _queries[key] = cached
                while len(_queries) > QUERY_CACHE:
                    _queries.popitem(last=False)
        if rows:
            _store(rows)
            log.info("tool index: embedded %d new or changed tool(s)", len(rows))
    with _lock:
        known = {n: _vectors[digests[n]] for n in tools if digests[n] in _vectors}
    return cached, known


def warm(tools: dict[str, dict], embed=None) -> int:
    """Embed every tool not yet indexed (run in the background at session
    start, so the first request does not pay for it). Returns how many."""
    with _lock:
        _load()
        todo = sum(_digest(tool_text(t)) not in _vectors for t in tools.values())
    if todo:
        try:
            _vectors_for(tools, None, WARM_TIMEOUT, embed)
        except Exception as exc:  # noqa: BLE001 -- the next ranking retries
            log.warning("tool index warm-up failed: %s", type(exc).__name__)
            return 0
    return todo


def warm_in_background(tools: dict[str, dict]) -> None:
    """warm() on a daemon thread; the voice session never waits for it."""
    threading.Thread(
        target=warm, args=(dict(tools),), name="tool-index-warm", daemon=True
    ).start()


def ranked(
    request: str, tools: dict[str, dict], *, embed=None
) -> tuple[list[str], dict]:
    """Every tool name, likeliest first for `request`, and how it was ranked."""
    from ..core.memory_index import _cosine, _fuse
    from .catalog import _keyword_rank

    started = time.monotonic()
    keyword = [t["name"] for t in _keyword_rank(request, tools, matched_only=True)]
    evidence: dict = {"semantic": False}
    orders = [keyword]
    try:
        query, vectors = _vectors_for(tools, request, QUERY_TIMEOUT, embed)
        if query is not None and vectors:
            semantic = sorted(vectors, key=lambda n: -_cosine(query, vectors[n]))
            orders.insert(0, semantic)
            evidence["semantic"] = True
    except Exception as exc:  # noqa: BLE001 -- keywords still rank
        evidence["embedding_error"] = type(exc).__name__
        log.warning("tool retrieval without embeddings: %s", type(exc).__name__)
    fused = _fuse(*orders)
    rest = [n for n in tools if n not in fused]  # matched nothing at all
    evidence["retrieval_ms"] = round((time.monotonic() - started) * 1000)
    return fused + rest, evidence


def reset_cache() -> None:
    """Forget the in-memory vectors (tests; a moved STATE_DIR)."""
    global _loaded
    with _lock:
        _vectors.clear()
        _queries.clear()
        _loaded = False
