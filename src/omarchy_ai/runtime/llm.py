"""JSON-only text model access for internal workers (System agent, planner,
internal reviewer). Jev never generates text; these workers do, and their
output is always parsed and checked by code before anything runs.

Backends, in the order of config task_worker_backends (default: local, Claude,
Codex, API, Ollama). The local backend is an optional OpenAI-compatible LAN
server and is skipped automatically when unavailable.

- claude: `claude -p --tools ""` -- Claude Code as a brain with every tool
  disabled, so it only answers with the next JSON step. Model alias "sonnet",
  escalating to "opus"; the aliases always name the newest models.
- codex: `codex exec --sandbox read-only` in an empty directory, told not to
  run anything. Codex has no switch that disables its shell, so its JSON
  event stream is checked: a reply after any command or file change of its
  own is discarded and the next backend answers instead.
- local: an OpenAI-compatible LAN model server, checked before use and
  skipped when down; ollama remains supported as a separate backend.
- api: the Vercel AI Gateway chat-completions endpoint (voice/omarchy.py
  GatewayClient) on runtime/models.py's auto-chosen ladder.

Every command the worker proposes still runs through the harness's own
permission checks (runtime.py WorkContextImpl), whichever backend proposed it.
A backend that is missing, logged out, failing, or out of quota is skipped
for that call (quota: for an hour; the API also while core/quota.py says the
Gateway's credits are gone). Both CLI backends passed the worker exam
on 2026-09-26 (claude avg 5.7s/step, codex 9.0s; the API ladder 10-30s).
There is a bounded schema-retry (MiniMax's verifier retries once with "the
previous reply had no parseable verdict"; same idea here).
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import subprocess
import tempfile
import threading
import time
import urllib.request

from ..core import provider_health, retry

log = logging.getLogger(__name__)

# A transient API failure is retried by core/retry.py's policy within the
# call's deadline: ~0.8 s, then ~1.6 s.
_API_RETRY = retry.Policy(base=0.8, factor=2.0)


class WorkerModelError(RuntimeError):
    pass


# The escalation step of the task being worked on (runtime.py sets it around
# each executor call; each task runs in its own thread).
TIER: contextvars.ContextVar[int] = contextvars.ContextVar(
    "worker_model_tier", default=0
)
ALLOW_API: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "worker_allow_api", default=True
)
# A task Jev judged to need no code change: her own model (the API ladder)
# thinks, the coding CLIs only after it. User, 2026-11-02, on an expense
# report run by claude -p: "she shouldnt send such easy task to you or to
# codex ... manage such an easy task herself."
OWN_FIRST: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "worker_own_first", default=False
)

BACKENDS = ("local", "claude", "codex", "api", "ollama")
CLAUDE_TIERS = ("sonnet", "opus")
_LIMIT = re.compile(
    r"usage limit|rate.?limit|quota|limit reached|too many requests|credit balance|\b429\b",
    re.I,
)
LIMIT_COOLDOWN = 3600
FAILURE_COOLDOWN = 300
# 2026-10-08 20:31: a step with ~25 s left gave claude 8 s. It answers in
# 6-10 s at best (codex 9-15 s), so it timed out and the healthy CLI was then
# benched for FAILURE_COOLDOWN. Below this a CLI is passed over, unpenalised,
# and its share of the deadline goes to the backends after it.
CLI_MIN_SECONDS = 15
_cooldown: dict[str, float] = {}
_cooldown_lock = threading.Lock()
_ollama_cache: dict[tuple[str, str], tuple[float, bool]] = {}
_ollama_lock = threading.Lock()
_local_cache: dict[tuple[str, str], tuple[float, bool]] = {}
_local_lock = threading.Lock()
_agents: dict = {}
HEALTH_KIND = "worker_backend"


def _bench(backend: str, seconds: float, state: str, reason: str) -> None:
    until = time.time() + seconds
    with _cooldown_lock:
        _cooldown[backend] = until
    provider_health.record(HEALTH_KIND, backend, state, until, reason)


def _restore_cooldowns(entries) -> None:
    """After a restart: a backend benched before it stays benched."""
    with _cooldown_lock:
        for e in entries:
            if e["provider"] in BACKENDS:
                _cooldown[e["provider"]] = max(
                    _cooldown.get(e["provider"], 0), e["until"]
                )


provider_health.register(HEALTH_KIND, _restore_cooldowns)

_UNAVAILABLE = re.compile(
    r"HTTP (400|404)\b.*model|model.{0,80}(not found|does not exist|not supported|unsupported|"
    r"unknown|deprecated|no longer|retired|not available)",
    re.I | re.S,
)

# 2026-12-25: a reasoning model refused `temperature` (HTTP 400) although the
# catalog says it takes one, failed its exam for it, and on the ladder would
# have been dropped as retired: _UNAVAILABLE matches that message too.
_NO_TEMPERATURE = re.compile(r"HTTP 400\b.*\btemperature\b", re.I | re.S)
_refuses_temperature: set[str] = set()


class WorkerModel:
    """complete(system, user) -> dict. `transport(payload, timeout) -> raw
    chat-completions JSON` is injectable for tests.

    The model is `model` if given, else config task_agent_model if it names
    one, else ("auto", the default) the step of runtime/models.py's
    qualified ladder for the current TIER -- resolved on every call, so a
    re-qualification or an escalation takes effect at the next step."""

    def __init__(
        self, model: str | None = None, transport=None, *, max_tokens: int = 2500
    ):
        self._pinned = model
        self._injected = transport is not None
        self._transport = transport
        self._fallback = None
        self._order: list[str] | None = None
        self.max_tokens = max_tokens
        self.last_used: str | None = None  # "<backend>:<model>" of the last answer

    def backends(self) -> list[str]:
        """Usable backends for this call, in preference order."""
        backends = self._backends()
        if OWN_FIRST.get() and "api" in backends:
            return ["api", *(b for b in backends if b != "api")]
        return [b for b in backends if b != "api" or ALLOW_API.get()]

    def _backends(self) -> list[str]:
        if self._pinned or self._injected:
            return ["api"]
        if self._order is None:
            from ..config import load_config

            configured = getattr(load_config(), "task_worker_backends", None) or (
                "local",
                "claude",
                "codex",
                "api",
                "local",
                "ollama",
            )
            self._order = [b for b in configured if b in BACKENDS] or ["api"]
            self._setup()
            if self._pinned:  # task_agent_model names a model: the API only
                return ["api"]
        now = time.time()
        return [
            b
            for b in self._order
            if (b == "api" and _api_ready(now))
            or (
                b != "api"
                and _cooldown.get(b, 0) <= now
                and (
                    _local_ready()
                    if b == "local"
                    else _ollama_ready()
                    if b == "ollama"
                    else _cli_ready(b)
                )
            )
        ]

    def _setup(self):
        if self._transport is None:
            from ..config import load_config
            from ..voice.omarchy import GatewayClient

            config = load_config()
            client = GatewayClient(config)
            configured = getattr(config, "task_agent_model", None)
            if not self._pinned and configured and configured != "auto":
                self._pinned = configured
            self._fallback = client._text_model()

            def transport(payload, timeout):
                return json.loads(
                    client._request(
                        "/chat/completions",
                        json.dumps(payload).encode(),
                        "application/json",
                        timeout=timeout,
                    )
                )

            self._transport = transport
        return self._transport

    @property
    def auto(self) -> bool:
        self._setup()
        return not self._pinned

    @property
    def model(self) -> str:
        """The model the next call is expected to use (a label for records)."""
        backends = self.backends()
        if not backends:
            raise WorkerModelError("no permitted worker backend available")
        first = backends[0]
        if first != "api":
            return _cli_label(first, TIER.get())
        return self._api_model()

    def _api_model(self) -> str:
        self._setup()
        if self._pinned:
            return self._pinned
        from . import models

        return models.resolve(TIER.get()) or self._fallback or "unknown"

    def complete(
        self, system: str, user, *, timeout: float = 60, retries: int = 2
    ) -> dict:
        # No saved secret reaches a worker model, API or CLI (execution/passwords.py).
        from ..execution.passwords import redact, redact_value

        system, user = redact(system), redact_value(user)
        content = (
            user if isinstance(user, str) else json.dumps(user, ensure_ascii=False)
        )
        errors = []
        deadline = time.monotonic() + timeout
        backends = self.backends()
        for index, backend in enumerate(backends):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # Reserve time for fallback instead of granting every backend a
            # fresh full timeout. All retries share this call's deadline.
            allowance = remaining / (len(backends) - index)
            if (
                backend != "api"
                and allowance < CLI_MIN_SECONDS
                and index < len(backends) - 1
            ):
                errors.append(
                    f"{backend}: skipped, {allowance:.0f}s is too short for it"
                )
                continue
            try:
                if backend == "api":
                    value = self._api_complete(
                        system, user, timeout=allowance, retries=retries
                    )
                    self.last_used = f"api:{self._api_model()}"
                elif backend == "local":
                    value = _local_complete(system, content, allowance, self.max_tokens)
                    self.last_used = _local_label()
                elif backend == "ollama":
                    value = _ollama_complete(
                        system, content, allowance, self.max_tokens
                    )
                    self.last_used = _cli_label(backend, TIER.get())
                else:
                    value = _cli_complete(
                        backend, system, content, TIER.get(), allowance
                    )
                    self.last_used = _cli_label(backend, TIER.get())
                return value
            except WorkerModelError as exc:
                if backend == "local":
                    with _local_lock:
                        _local_cache.clear()
                elif backend == "ollama":
                    with _ollama_lock:
                        _ollama_cache.clear()
                errors.append(f"{backend}: {exc}")
                if (
                    backend not in ("local", "ollama", "api")
                    or (backend == "api" and not (self._pinned or self._injected))
                ) and (
                    _LIMIT.search(str(exc))
                    or (backend == "api" and _API_OUT.search(str(exc)))
                ):
                    # 2026-11-24: the Gateway out of credits (HTTP 402) was
                    # asked again on every call of every step while a working
                    # backend came after it, and the task failed.
                    _bench(backend, LIMIT_COOLDOWN, "quota", str(exc))
                    log.warning(
                        "worker backend %s is out of quota; skipping it for an hour",
                        backend,
                    )
                else:
                    if backend != "api":
                        _bench(backend, FAILURE_COOLDOWN, "failed", str(exc))
                    log.warning(
                        "worker backend %s failed; trying the next: %s",
                        backend,
                        str(exc)[:200],
                    )
        raise WorkerModelError("; ".join(errors) or "no worker backend available")

    def _api_complete(self, system: str, user, *, timeout: float, retries: int) -> dict:
        transport = self._setup()
        content = (
            user if isinstance(user, str) else json.dumps(user, ensure_ascii=False)
        )
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ]
        last_error = ""
        swapped = False
        attempt = 0
        deadline = time.monotonic() + timeout
        while attempt <= retries:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WorkerModelError(last_error or "worker deadline exhausted")
            model = self._api_model()
            payload = {
                "model": model,
                "max_tokens": self.max_tokens,
                "response_format": {"type": "json_object"},
                "messages": messages,
            }
            if model not in _refuses_temperature and self._temperature_ok(model):
                payload["temperature"] = 0
            try:
                raw = transport(payload, remaining)
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
                if "temperature" in payload and _NO_TEMPERATURE.search(last_error):
                    _refuses_temperature.add(model)
                    continue  # at once, without it; happens once per model
                if not self._pinned and not swapped and _UNAVAILABLE.search(last_error):
                    # Retired or renamed under us: drop it and use the next step now.
                    from . import models

                    models.report_unavailable(model)
                    swapped = True
                    continue
                failure = retry.classify(exc)
                if (
                    attempt < retries
                    and retry.should_retry(failure.kind, retry.READ)
                    and _API_RETRY.wait(attempt, failure, deadline=deadline)
                ):
                    attempt += 1
                    continue
                raise WorkerModelError(last_error) from exc
            value = parse_json_object(_content(raw))
            if value is not None:
                return value
            last_error = "reply was not a JSON object"
            messages = messages + [
                {
                    "role": "user",
                    "content": "Your previous reply was not a single valid JSON object. Reply again with only the JSON object.",
                }
            ]
            attempt += 1
        raise WorkerModelError(last_error)

    @staticmethod
    def _temperature_ok(model: str) -> bool:
        try:
            from . import models

            return models.supports_temperature(model)
        except Exception:  # noqa: BLE001
            return True


# The Gateway's own words for "out of credits" (voice/omarchy.py GatewayError
# carries the HTTP status), beyond _LIMIT.
_API_OUT = re.compile(
    r"HTTP 402\b|payment required|insufficient[_ ]funds|out of credits|no credits", re.I
)


def _api_ready(now: float) -> bool:
    """The Gateway API worker is not benched here, nor out of credits by
    core/quota.py's alert (quota:vercel in core/provider_health.py)."""
    if _cooldown.get("api", 0) > now:
        return False
    return provider_health.active("quota", "vercel") is None


def _agent(name: str):
    if name not in _agents:
        from .executors.coding_agents import ClaudeCode, Codex

        _agents[name] = {"claude": ClaudeCode, "codex": Codex}[name]()
    return _agents[name]


def _cli_ready(name: str) -> bool:
    """Installed and logged in (the coding-agent executors' own check, cached)."""
    try:
        return bool(_agent(name).detect().get("authenticated"))
    except Exception:  # noqa: BLE001
        return False


def _ollama_ready() -> bool:
    """Probe the configured model, caching both up and down for 30 seconds."""
    from ..config import load_config

    config = load_config()
    url, model = (
        getattr(config, "ollama_url", None),
        getattr(config, "ollama_model", None),
    )
    if not url or not model:
        return False
    key = (url.rstrip("/"), model)
    with _ollama_lock:
        expires, ready = _ollama_cache.get(key, (0, False))
        if time.monotonic() < expires:
            return ready
        try:
            with urllib.request.urlopen(key[0] + "/api/tags", timeout=1.5) as response:
                tags = json.loads(response.read())

            def normalized(tag):
                return tag if ":" in tag else tag + ":latest"

            ready = any(
                normalized(tag.get(field) or "") == normalized(model)
                for tag in tags.get("models", [])
                for field in ("name", "model")
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("Ollama readiness check failed: %s", exc)
            ready = False
        _ollama_cache[key] = (time.monotonic() + 30, ready)
        return ready


def _local_ready() -> bool:
    """Probe an OpenAI-compatible local model server, caching for 30 seconds."""
    from ..config import load_config

    config = load_config()
    url, model = (
        getattr(config, "local_model_url", None),
        getattr(config, "local_model", None),
    )
    if not url or not model:
        return False
    key = (url.rstrip("/"), model)
    with _local_lock:
        expires, ready = _local_cache.get(key, (0, False))
        if time.monotonic() < expires:
            return ready
        try:
            with urllib.request.urlopen(key[0] + "/v1/models", timeout=1.5) as response:
                data = json.loads(response.read())
            models = data.get("data") or data.get("models") or []
            ready = any(
                str(item.get("id") or item.get("name") or item.get("model")) == model
                for item in models
                if isinstance(item, dict)
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("Local model readiness check failed: %s", exc)
            ready = False
        _local_cache[key] = (time.monotonic() + 30, ready)
        return ready


def _local_label() -> str:
    from ..config import load_config

    return f"local:{load_config().local_model}"


def _local_complete(system: str, content: str, timeout: float, max_tokens: int) -> dict:
    """One JSON step from an OpenAI-compatible local model server."""
    from ..config import load_config

    config = load_config()
    if not config.local_model_url or not config.local_model:
        raise WorkerModelError("local model is not configured")
    messages: list[dict[str, str]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": content},
    ]
    payload: dict = {
        "model": config.local_model,
        "stream": False,
        "temperature": 0,
        "max_tokens": max_tokens,
        "messages": messages,
        "response_format": {"type": "json_object"},
    }
    deadline = time.monotonic() + timeout
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkerModelError("local model deadline exhausted")
        try:
            request = urllib.request.Request(
                config.local_model_url.rstrip("/") + "/v1/chat/completions",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=remaining) as response:
                raw = json.loads(response.read())
            if raw.get("error"):
                raise WorkerModelError(str(raw["error"]))
            choices = raw.get("choices") or []
            text = choices[0].get("message", {}).get("content", "") if choices else ""
            value = parse_json_object(text)
        except Exception as exc:  # noqa: BLE001
            raise WorkerModelError(f"local: {exc}") from exc
        if value is not None:
            return value
        messages = messages + [
            {
                "role": "user",
                "content": "Your previous reply was not a single valid JSON object. Reply again with only the JSON object.",
            }
        ]
        payload["messages"] = messages
    raise WorkerModelError("local model reply was not a JSON object")


def _ollama_complete(
    system: str, content: str, timeout: float, max_tokens: int
) -> dict:
    """One JSON step from Ollama, with one schema retry within the allowance."""
    from ..config import load_config

    config = load_config()
    if not config.ollama_url or not config.ollama_model:
        raise WorkerModelError("ollama is not configured")
    payload: dict = {
        "model": config.ollama_model,
        "stream": False,
        "format": "json",
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ],
        "options": {"temperature": 0, "num_predict": max_tokens},
    }
    if "gpt-oss" in config.ollama_model:
        payload["think"] = "low"
    deadline = time.monotonic() + timeout
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkerModelError("ollama deadline exhausted")
        try:
            request = urllib.request.Request(
                config.ollama_url.rstrip("/") + "/api/chat",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=remaining) as response:
                raw = json.loads(response.read())
            if raw.get("error"):
                raise WorkerModelError(str(raw["error"]))
            value = parse_json_object(raw.get("message", {}).get("content") or "")
        except Exception as exc:  # noqa: BLE001
            raise WorkerModelError(f"ollama: {exc}") from exc
        if value is not None:
            return value
        payload["messages"] = payload["messages"] + [
            {
                "role": "user",
                "content": "Your previous reply was not a single valid JSON object. Reply again with only the JSON object.",
            }
        ]
    raise WorkerModelError("ollama reply was not a JSON object")


def _binary(name: str) -> str:
    """The real CLI, not the mise wrapper of the same name. 2026-10-07 21:11
    to 2026-10-08 00:29: four of five tasks started with "planner
    unavailable". The executors had run the real binary since 2026-09-27
    (coding_agents.real_binary); this module still ran bare `claude` and
    `codex`, which under the service's PATH are ~/.local/bin wrappers whose
    `mise x <tool> -- <tool>` finds the wrapper again and never returns. So
    neither CLI answered a worker call in 120 s, whatever its allowance."""
    try:
        return _agent(name).detect().get("path") or name
    except Exception:  # noqa: BLE001
        return name


def _cli_label(backend: str, tier: int) -> str:
    if backend == "local":
        return _local_label()
    if backend == "ollama":
        from ..config import load_config

        return f"ollama:{load_config().ollama_model}"
    if backend == "claude":
        return f"claude-code:{CLAUDE_TIERS[min(max(tier, 0), len(CLAUDE_TIERS) - 1)]}"
    return "codex:default"


_JSON_ONLY = "\n\nReply with only the JSON object."


def _cli_complete(
    backend: str, system: str, content: str, tier: int, timeout: float
) -> dict:
    """One JSON step from a CLI agent, with one schema retry."""
    prompt = content
    deadline = time.monotonic() + timeout
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkerModelError(f"{backend} deadline exhausted")
        text = (_claude if backend == "claude" else _codex)(
            system, prompt, tier, remaining
        )
        value = parse_json_object(text)
        if value is not None:
            return value
        prompt = (
            content + "\n\nYour previous reply was not a single valid JSON object. "
            "Reply again with only the JSON object."
        )
    raise WorkerModelError(f"{backend} reply was not a JSON object: {text[:160]!r}")


def _run(
    argv: list[str], stdin: str, timeout: float, cwd: str
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            argv, input=stdin, capture_output=True, text=True, timeout=timeout, cwd=cwd
        )
    except subprocess.TimeoutExpired as exc:
        raise WorkerModelError(f"{argv[0]} timed out after {timeout:.0f}s") from exc
    except OSError as exc:
        raise WorkerModelError(f"{argv[0]} could not start: {exc}") from exc


def _claude(system: str, prompt: str, tier: int, timeout: float) -> str:
    model = CLAUDE_TIERS[min(max(tier, 0), len(CLAUDE_TIERS) - 1)]
    with tempfile.TemporaryDirectory(prefix="omarchy-worker-") as tmp:
        # --tools "": no tool at all; --safe-mode: no CLAUDE.md, hooks, skills or
        # MCP servers from this machine leak into (or act from) the worker.
        proc = _run(
            [
                _binary("claude"),
                "-p",
                "--tools",
                "",
                "--safe-mode",
                "--no-session-persistence",
                "--output-format",
                "json",
                "--model",
                model,
                "--system-prompt",
                system + _JSON_ONLY,
            ],
            prompt,
            timeout,
            tmp,
        )
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        raise WorkerModelError(
            f"claude exit {proc.returncode}: {(proc.stderr or proc.stdout)[-300:]}"
        ) from None
    if out.get("is_error") or proc.returncode:
        raise WorkerModelError(
            f"claude: {str(out.get('result') or out.get('subtype') or proc.stderr)[:300]}"
        )
    return str(out.get("result") or "")


def _codex(system: str, prompt: str, tier: int, timeout: float) -> str:
    with tempfile.TemporaryDirectory(prefix="omarchy-worker-") as tmp:
        proc = _run(
            [
                _binary("codex"),
                "exec",
                "--json",
                "--sandbox",
                "read-only",
                "--skip-git-repo-check",
                "--ephemeral",
                "--color",
                "never",
                "-",
            ],
            system
            + "\n\nYou are only choosing the next step: do not run any command, read any file or "
            "use any tool yourself." + _JSON_ONLY + "\n\n" + prompt,
            timeout,
            tmp,
        )
    message, acted = "", []
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") or {}
        if item.get("type") == "agent_message":
            message = str(item.get("text") or "")
        elif item.get("type") in (
            "command_execution",
            "file_change",
            "mcp_tool_call",
            "web_search",
        ):
            acted.append(
                f"{item.get('type')}: {str(item.get('command') or item.get('changes') or '')[:120]}"
            )
        elif event.get("type") in ("error", "turn.failed"):
            raise WorkerModelError(f"codex: {json.dumps(event)[:300]}")
    if acted:
        # Its own actions bypass the harness: never use such a reply.
        log.warning(
            "codex acted on its own while choosing a step; reply discarded: %s",
            acted[:3],
        )
        raise WorkerModelError("codex ran something itself; reply discarded")
    if proc.returncode and not message:
        raise WorkerModelError(f"codex exit {proc.returncode}: {proc.stderr[-300:]}")
    return message


def _content(raw) -> str:
    choices = (raw or {}).get("choices") or []
    content = (choices[0].get("message") or {}).get("content") if choices else ""
    if isinstance(content, list):
        content = "".join(
            str(p.get("text", "")) if isinstance(p, dict) else str(p) for p in content
        )
    return str(content or "")


def parse_json_object(text: str) -> dict | None:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    try:
        value = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            value = json.loads(text[start : end + 1])
        except ValueError:
            return None
    return value if isinstance(value, dict) else None
