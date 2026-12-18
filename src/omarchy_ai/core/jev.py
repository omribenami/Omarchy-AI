"""Typed, validated Jev evaluations for background work (heartbeat, skills).

Jev (TypeSafe, through Vercel AI Gateway /v4/ai/evaluation-model) answers
typed questions about a text state. It never generates text. Gateway's wire
format, confirmed against the live endpoint on 2026-09-22 and different from
TypeSafe's native api.typesafe.ai/v1/systemone:

- question types are exactly "choice" | "score" | "boolean" ("noul" -> 400)
- boolean  -> {"type": "boolean", "probability": p}
- choice   -> {"type": "choice", "choice": k, "probabilities": {k: p, ...}}
- score    -> {"type": "score", "score": s, "probabilities": {"0": p, ...}}
- confidence arrives separately: providerMetadata.typesafe.confidence.<id>
- probabilities are rounded to 2 decimals

TypeSafe's guidance (docs.typesafe.ai/model-jaggedness/jev-1.13) shapes the
callers: keep arithmetic, dates and counting in code, send only the state a
question needs, ask one literal judgment per question, and treat state as
data that may be adversarial (terminal output, file contents).
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import urllib.request

from . import provider_health, retry

log = logging.getLogger(__name__)


class JevError(RuntimeError):
    pass


_TRANSIENT = re.compile(r"HTTP (429|500|502|503|504|529)\b|timed out|temporarily unavailable", re.I)
# A transient failure is retried by core/retry.py's policy: ~0.6 s, then ~1.2 s.
_RETRY = retry.Policy(base=0.6, factor=2.0)
_ROUNDING = 0.01 + 1e-9  # one step of Gateway's 2-decimal rounding


def choice(instructions, criteria: dict) -> dict:
    if not 1 <= len(criteria) <= 255:
        raise ValueError("A Jev choice needs 1-255 options")
    return {"type": "choice", "instructions": instructions, "criteria": criteria}


def boolean(instructions) -> dict:
    return {"type": "boolean", "instructions": instructions}


def score(instructions, levels: list) -> dict:
    if not 2 <= len(levels) <= 10:
        raise ValueError("A Jev score needs 2-10 levels")
    return {"type": "score", "instructions": instructions, "criteria": list(levels)}


def _p(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 <= value <= 1:
        raise JevError("Missing or invalid Jev probability")
    return float(value)


def _distribution(raw, expected) -> dict:
    if not isinstance(raw, dict) or set(raw) != set(expected):
        raise JevError("Jev returned an incomplete distribution")
    values = {k: _p(v) for k, v in raw.items()}
    # 2-decimal rounding across up to 255 options can drift further than a
    # handful of options would; 0.02 matches desktop_jev for small sets.
    if abs(sum(values.values()) - 1) > max(.02, .005 * len(values)):
        raise JevError("Jev distribution does not sum to 1")
    return values


def parse(response: dict, questions: dict) -> dict:
    """Validate every answer against the question actually asked."""
    answers = response.get("answers") if isinstance(response, dict) else None
    if not isinstance(answers, dict):
        raise JevError("Jev response has no answers")
    # Under the answering provider's name ("typesafe" for Jev).
    confidence = next((meta["confidence"] for meta in (response.get("providerMetadata") or {}).values()
                       if isinstance(meta, dict) and isinstance(meta.get("confidence"), dict)), {})
    result = {}
    for name, question in questions.items():
        answer = answers.get(name)
        if not isinstance(answer, dict) or answer.get("type") != question["type"]:
            raise JevError(f"Jev answer for {name!r} is missing or mistyped")
        if question["type"] == "boolean":
            result[name] = {"p": _p(answer.get("probability"))}
            continue
        if question["type"] == "choice":
            probabilities = _distribution(answer.get("probabilities"), question["criteria"])
            selected = answer.get("choice")
            # Recorded 5 times between 2026-09-27 and 2026-10-08 (4 tasks lost
            # their controller, one tool call ran unreviewed); 44 probes on
            # 2026-10-09 did not reproduce it. The probabilities arrive
            # rounded to 2 decimals, so they cannot rank two options one
            # step apart: that much is accepted. A wider gap is still
            # rejected, and now logged, because no rejected answer was ever
            # recorded and the size of the gap in those 5 cases is unknown.
            if selected not in probabilities or max(probabilities.values()) - probabilities[selected] > _ROUNDING:
                log.warning("Jev choice for %r rejected: choice=%r probabilities=%s", name, selected,
                            answer.get("probabilities"))
                raise JevError(f"Jev choice for {name!r} is not its most probable option")
            parsed = {"choice": selected, "p": probabilities[selected], "probabilities": probabilities}
        else:
            levels = [str(i) for i in range(len(question["criteria"]))]
            probabilities = _distribution(answer.get("probabilities"), levels)
            value = answer.get("score")
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= len(levels) - 1:
                raise JevError(f"Jev score for {name!r} is out of range")
            parsed = {"score": float(value), "probabilities": probabilities}
        # Kept as absent rather than invented when Gateway omits it.
        parsed["confidence"] = _p(confidence[name]) if name in confidence else None
        result[name] = parsed
    return result


_DOWN = re.compile(_TRANSIENT.pattern + r"|Gateway is unavailable", re.I)


class _Breaker:
    """Real session 2026-09-28 08:34-08:38 (phone): Gateway returned 503s and
    timeouts on every call, and each user turn waited ~6.8s on the fast path
    plus ~3s on the switchboard before Gemini could act -- she seemed deaf.
    After THRESHOLD consecutive gateway-down failures, fail_fast callers skip
    Jev for COOLDOWN seconds; the first call after that is the probe."""
    THRESHOLD = 3
    COOLDOWN = 30.0

    def __init__(self):
        self._lock = threading.Lock()
        self._failures = 0
        self._until = 0.0

    def open_for(self) -> float:
        with self._lock:
            return max(0.0, self._until - time.monotonic())

    def failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.THRESHOLD and self._until <= time.monotonic():
                self._until = time.monotonic() + self.COOLDOWN
                log.warning("Gateway circuit open for %.0fs after %d failures", self.COOLDOWN, self._failures)
                provider_health.record(HEALTH_KIND, "gateway", "open", time.time() + self.COOLDOWN,
                                       f"{self._failures} consecutive failures")

    def success(self) -> None:
        with self._lock:
            if self._failures >= self.THRESHOLD:
                log.info("Gateway circuit closed")
                provider_health.clear(HEALTH_KIND, "gateway")
            self._failures, self._until = 0, 0.0

    def restore(self, until: float) -> None:
        """After a restart: open until the wall-clock `until`; the first
        call after that is the probe, as in one process."""
        with self._lock:
            self._failures = max(self._failures, self.THRESHOLD)
            self._until = max(self._until, provider_health.to_monotonic(until))


HEALTH_KIND = "breaker"


def _restore_breaker(entries) -> None:
    for e in entries:
        if e["provider"] == "gateway":
            BREAKER.restore(e["until"])


BREAKER = _Breaker()
provider_health.register(HEALTH_KIND, _restore_breaker)


class Jev:
    """evaluate_response(state: str, questions: dict, timeout=...) -> raw dict."""

    def __init__(self, evaluate_response=None):
        self._evaluate = evaluate_response

    def _client(self):
        if self._evaluate is None:
            from ..config import load_config
            from ..voice.omarchy import GatewayClient
            self._evaluate = GatewayClient(load_config()).evaluate_response
        return self._evaluate

    @staticmethod
    def _local_evaluate(state: str, questions: dict, timeout: float) -> dict:
        """Use the configured local model when the Gateway/Jev is down."""
        from ..config import load_config

        config = load_config()
        url = getattr(config, "local_model_url", None)
        model = getattr(config, "local_model", None)
        if not url or not model:
            raise JevError("Jev unavailable and no local model fallback is configured")
        instructions = (
            "Answer the typed evaluation questions. Return only one JSON object "
            "with an answers object. For each boolean question use "
            "{type: boolean, probability: number}; for choice use "
            "{type: choice, choice: exact option key, probabilities: object}; "
            "for score use {type: score, score: number, probabilities: object}. "
            "Use only the supplied state as evidence.\nQuestions: "
            + json.dumps(questions, ensure_ascii=False)
        )
        payload = {
            "model": model,
            "stream": False,
            "temperature": 0,
            "messages": [{"role": "system", "content": instructions},
                         {"role": "user", "content": state}],
            "response_format": {"type": "json_object"},
        }
        request = urllib.request.Request(
            url.rstrip("/") + "/v1/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = json.loads(response.read())
            content = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content", "")
            answer = json.loads(content)
            if not isinstance(answer, dict):
                raise ValueError("local Jev reply was not an object")
            return answer
        except Exception as exc:  # noqa: BLE001
            raise JevError(f"local Jev fallback failed: {exc}") from exc

    def ask(self, state, questions: dict, *, timeout: float = 8, retries: int = 2,
            fail_fast: bool = False) -> dict:
        """`retries` bounds transient-error retries; interactive callers use
        fewer so a flaky Gateway falls back fast instead of adding seconds.
        `fail_fast` callers (voice) skip the call entirely while the shared
        breaker is open; every call still feeds the breaker."""
        gateway_open = fail_fast and (left := BREAKER.open_for()) > 0
        text = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)
        if gateway_open:
            log.warning("Jev Gateway circuit is open; using the local model fallback")
            return parse(self._local_evaluate(text, questions, timeout), questions)
        for attempt in range(retries + 1):
            try:
                response = self._client()(text, questions, timeout=timeout)
                break
            except JevError as exc:
                log.warning("Jev Gateway unavailable; trying local model fallback: %s", exc)
                return parse(self._local_evaluate(text, questions, timeout), questions)
            except Exception as exc:
                # TypeSafe asks for backoff on 429/529; Gateway also returned
                # a transient 503 in a real heartbeat run (2026-09-22).
                failure = retry.classify(exc)
                if attempt < retries and retry.should_retry(failure.kind, retry.READ) and \
                        _RETRY.wait(attempt, failure):
                    continue
                if _DOWN.search(str(exc)):
                    BREAKER.failure()
                raise JevError(str(exc)) from exc
        BREAKER.success()
        from . import usage

        usage.jev(response)
        return parse(response, questions)
