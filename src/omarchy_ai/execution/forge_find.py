"""Finding a 3D model: the user's own library, then online, then make it.

One search call takes all the steps that need no decision, so nothing is asked in between. Live
2026-12-26: a search with one long phrase found nothing, she asked whether to look online, the
online search waited for a tap, and nobody offered to design the part.

`read` runs one Forge operation and returns its JSON (user_tools.run); it raises ValueError or
subprocess.TimeoutExpired when Forge refuses or is slow.
"""

from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger(__name__)

Read = Callable[[dict], dict]
_FAILED = (ValueError, TypeError, AttributeError, OSError, subprocess.TimeoutExpired)
# Words that describe the request, not the thing: no title has to hold them.
_FILLER = frozenset(
    "a an the and or of for to with in on my your our some any this that model models stl 3mf obj file files 3d "
    "print printable printed printing prints regular standard normal suitable compatible domestic household".split()
)
MAX_TRIES = 4
MAX_TOGETHER = 6
_PAGE = {
    "printables": "https://www.printables.com/model/{}",
    "thingiverse": "https://www.thingiverse.com/thing:{}",
    "makerworld": "https://makerworld.com/en/models/{}",
    "smithsonian": "https://3d.si.edu/object/3d/{}",
}
CREATE = (
    "Nothing like it exists in the library or online. The user's standing wish is that you then make it, without "
    "asking first: call operation design now, with description = what they asked for in full, its use and every size "
    "they gave. Tell them in one sentence that nothing was found and it is being designed."
)
_FIT = (
    "Tell the user the ones closest to what they asked for and go on with the one they want. Do not design anything "
    "while there are results: only when the user says that none of them fits."
)
# Live 2026-12-26 21:33: Printables wants its human check before a download, for every file.
REFUSED = (
    "The site gives this file only to a person in a browser, so do not try again, not for its other models either. "
    "Nothing was added or shown. Say so in one sentence and offer to open the model's page for them on this computer "
    "(browser_task with the page; start_casting puts this screen on the projector) so that they press Download "
    "themselves. Never answer the human check for them. Then: operation import with the file's path, then show. Design "
    "one instead only if they say so."
)
ENOUGH = 4  # fewer results than this: the shorter wordings are asked too

_found: dict[str, dict] = {}  # the last search's results, by number and by id
_imported: dict[tuple[str, str], str] = {}  # (source, id) -> library model


def _words(text: str) -> list[str]:
    words = re.findall(r"[^\W_]+", str(text or "").casefold())
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words]


def _subject(query: str) -> list[str]:
    return [w for w in query.split() if set(_words(w)) - _FILLER]


def in_library(models: list, query: str) -> list[dict]:
    """Library models whose title holds every word of the query that names the thing."""
    wanted = set(_words(" ".join(_subject(query)))) - _FILLER
    if not wanted:
        return []
    return [
        m
        for m in models
        if isinstance(m, dict) and wanted <= set(_words(str(m.get("title") or "")))
    ]


def phrasings(query: str) -> list[str]:
    """The query, then shorter ones: the model sites match every word."""
    subject = _subject(query)
    tries = [query, " ".join(subject)]
    tries += [" ".join(subject[:n]) for n in (3, 2) if len(subject) > n]
    return list(dict.fromkeys(t for t in tries if t))[:MAX_TRIES]


def _elsewhere(query: str) -> str:
    """A web search for sites Forge does not search, or ""."""
    from .web_search import web_search

    result = web_search(
        {
            "query": f"{query}: 3D printable STL model to download (Printables, MakerWorld, Thingiverse, Cults3D)"
        }
    )
    return result.message if result.ok and "https://" in result.message else ""


def find(args: dict, read: Read) -> dict:
    """The answer to operation search. Naming a source means online only."""
    query = " ".join(str(args.get("query") or "").split())
    if not args.get("source"):
        try:
            own = in_library(
                read({"operation": "models", "limit": 200}).get("models") or [], query
            )
        except _FAILED as exc:
            log.warning("forge find: library not read: %s", str(exc)[:200])
            own = []
        if own:
            return {
                "in_library": own[:12],
                "next": "These are already in the user's library: operation show with model_id. If they are not what "
                "the user means, call search again with source all to look online, without asking.",
            }
    data: dict = {}
    results: list[dict] = []
    searched: list[str] = []
    answered = False
    error: Exception | None = None
    for attempt in phrasings(query):
        try:
            data = read({**args, "query": attempt})
        except _FAILED as exc:
            error = exc
            break  # Forge itself does not answer: another wording will not help
        answered = True
        fresh = [
            r
            for r in data.get("results") or []
            if isinstance(r, dict)
            and (r.get("source"), r.get("id"))
            not in {(k.get("source"), k.get("id")) for k in results}
        ]
        if fresh and attempt != query:
            searched.append(attempt)
        results += fresh
        if len(results) >= ENOUGH:
            break
    if not answered:
        raise ValueError(f"the online search did not work: {str(error)[:200]}")
    if searched:
        data["searched_as"] = ", ".join(searched)
    for n, result in enumerate(results, 1):
        result["n"] = n
    data["results"] = results
    _found.clear()
    for result in results:
        page = _PAGE.get(str(result.get("source") or ""))
        if page and result.get("id"):
            result["url"] = page.format(result["id"])
        _found[str(result.get("n"))] = result
    # An id wins over another result's number.
    _found.update({str(r["id"]): r for r in results if r.get("id")})
    if results:
        data["next"] = f"{data.get('next') or ''}. {_FIT}".lstrip(". ")
        return data
    if other := _elsewhere(query):
        return {
            "results": [],
            "other_sites": other,
            "next": "Forge's sites have nothing. If a page here is the thing, operation import with its url. "
            + _FIT,
        }
    return {"results": [], "next": CREATE}


_ALL = re.compile(
    r"\ball (?:the )?(?:(two|three|four|five|six)\b|(?:search )?(?:results|options)\b)",
    re.I,
)
_COUNT = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6}


def named(request: str) -> list[dict]:
    """The last search's results a request names by title or as "all three": she says titles, not
    ids, and whoever fills in the call has not seen the search."""
    results = list({id(r): r for r in _found.values() if r.get("id")}.values())
    left = " ".join(_words(request))
    hits = []
    for title in sorted(
        {" ".join(_words(str(r.get("title") or ""))) for r in results},
        key=len,
        reverse=True,
    ):
        # The longest first, each taken out: one title is often the start of another.
        pattern = rf"(?<!\w){re.escape(title)}(?!\w)"
        if len(title.split()) > 1 and re.search(pattern, left):
            left = re.sub(pattern, "|", left, count=1)
            hits.append(title)
    chosen = [r for r in results if " ".join(_words(str(r.get("title") or ""))) in hits]
    if len(chosen) < 2 and (every := _ALL.search(request)):
        count = _COUNT.get((every[1] or "").lower(), min(len(results), MAX_TOGETHER))
        if count <= len(results):
            return results[:count]
    return chosen[:MAX_TOGETHER]


def numbered(args: dict) -> dict:
    """ "Number 2" as its source and id: Forge numbers only its own last search, and the list the
    user heard can hold several."""
    chosen = _found.get(str(args.get("result") or ""))
    if not chosen or not chosen.get("id") or args.get("model_id"):
        return args
    rest = {k: v for k, v in args.items() if k != "result"}
    return {**rest, "source": chosen.get("source"), "id": str(chosen["id"])}


def reference(source: object, ident: object) -> dict:
    """How import is told which result: the tool's own list of sources is older than Forge's,
    which also takes "nasa:1a2b" as a URL."""
    if str(source) in ("printables", "thingiverse", "myminifactory"):
        return {"source": str(source), "id": str(ident)}
    return {"url": f"{source}:{ident}"}


def newer_source(args: dict, read: Read) -> dict:
    """A call for a result of a source the tool's schema does not know: imported by reference,
    and shown as the library model it became."""
    source, ident = str(args.get("source") or ""), args.get("id")
    if not ident or source in ("", "all") or "url" not in reference(source, ident):
        return args
    rest = {k: v for k, v in args.items() if k not in ("source", "id")}
    if args.get("operation") == "show":
        return {**rest, "model_id": _bring_in(source, str(ident), read)}
    return (
        {**rest, **reference(source, ident)}
        if args.get("operation") == "import"
        else args
    )


def _bring_in(source: str, ident: str, read: Read, title: str = "") -> str:
    """The library model of a search result, imported once."""
    key = (source, ident)
    if key not in _imported:
        answer = read({"operation": "import", **reference(source, ident)})
        model = (answer.get("imported") or {}).get("id")
        if not model:
            raise ValueError(f"{title or ident} could not be added")
        _imported[key] = model
    return _imported[key]


def refused(args: dict, output: str) -> str:
    """What to do when the site keeps the file for a person in a browser, or ""."""
    if "refused the download" not in output:
        return ""
    page = str(args.get("url") or "")
    if not page and args.get("id"):
        page = _PAGE.get(str(args.get("source") or "printables"), "").format(args["id"])
    known = re.match(r"(\w+):([\w-]+)$", page)
    if known and known[1] in _PAGE:
        page = _PAGE[known[1]].format(known[2])
    return f"{output[:200]}. {REFUSED}" + (f" Page: {page}" if page else "")


def together(args: dict, read: Read) -> dict | None:
    """A show or playground call for several search results, with each one in the library, or None
    when the call is about something else. They are options side by side, not a fit check
    (forge_missions.py): live 2026-12-26 17:13 "show all three" put one unrelated model up."""
    if args.get("operation") not in ("show", "playground"):
        return None
    ids = args.get("model_ids")
    if not isinstance(ids, list) or not 1 < len(ids) <= MAX_TOGETHER:
        return None
    ids = [str(i).strip() for i in ids]
    if all(i.startswith("m_") for i in ids):
        return None

    def own(ident: str) -> str:
        if ident.startswith("m_"):
            return ident
        result = _found.get(ident)
        if result is None:
            raise ValueError(f"{ident} is not in the last search; search again")
        return _bring_in(
            str(result.get("source")),
            str(result.get("id")),
            read,
            str(result.get("title") or ""),
        )

    with ThreadPoolExecutor(3, thread_name_prefix="forge-import") as pool:
        models = list(pool.map(own, ids))
    call = {"operation": "show", "model_ids": models}
    if args.get("target"):
        call["target"] = args["target"]
    return call
