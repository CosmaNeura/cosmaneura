"""LLM client layer.

Two interchangeable implementations behind one tiny protocol:

* ``AnthropicLLMClient`` -- production. Calls the Anthropic Messages API with the
  rubric system prompt and returns the model's raw text (expected to be JSON).
* ``HeuristicLLMClient`` -- a deterministic, offline, lexicon-based rater that
  needs no network or API key. Used by the test suite and CI, and as a graceful
  "lite mode" fallback when no API key is configured. Its numbers are a rough
  directional signal, not a substitute for the model.

``build_default_client`` picks Anthropic when ``ANTHROPIC_API_KEY`` is present and
falls back to the heuristic client otherwise.
"""

from __future__ import annotations

import json
import math
import os
import re
from typing import Protocol, runtime_checkable

from .rubric import INDICATOR_MARKERS, MAX_EVIDENCE_WORDS, evidence_tokens

DEFAULT_MODEL = os.getenv("COSMAS_MODEL", "claude-sonnet-4-6")
# Markers can be multi-word; match on the lowercased raw text via substring.
_WORD_RE = re.compile(r"[a-z']+")


@runtime_checkable
class LLMClient(Protocol):
    """Anything that can turn (system, prompt, raw_text) into a raw JSON string.

    ``system`` and ``prompt`` are the rating instructions; ``raw_text`` is the
    untrusted patient text. Implementations must send ``raw_text`` as its own
    message and never splice it into the instructions.
    """

    name: str

    def complete(
        self, system: str, prompt: str, raw_text: str
    ) -> str:  # pragma: no cover - protocol
        ...


class AnthropicLLMClient:
    """Production client backed by the Anthropic Messages API."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ) -> None:
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(
                "The 'anthropic' package is required for AnthropicLLMClient. "
                "Install it with: pip install anthropic"
            ) from exc
        self._client = (
            anthropic.Anthropic(api_key=api_key) if api_key else anthropic.Anthropic()
        )
        self.model = model or DEFAULT_MODEL
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.name = f"anthropic:{self.model}"

    def complete(self, system: str, prompt: str, raw_text: str) -> str:
        resp = self._client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            system=f"{system}\n\n{prompt}",
            messages=[{"role": "user", "content": raw_text}],
        )
        return "".join(
            getattr(block, "text", "")
            for block in resp.content
            if getattr(block, "type", None) == "text"
        )


class HeuristicLLMClient:
    """Deterministic, offline, lexicon-based communication-indicator rater.

    Scores each indicator from the balance of high-pole vs low-pole marker
    phrases present in the text (substring match, so multi-word cues count).
    Confidence rises with the number of matched cues and the text length.
    Returns a JSON string in the exact shape the rubric requests.
    """

    name = "heuristic-offline"

    def complete(self, system: str, prompt: str, raw_text: str) -> str:
        text = (raw_text or "").lower()
        n_words = max(len(_WORD_RE.findall(text)), 1)
        length_factor = max(0.3, min(1.0, n_words / 120.0))
        result: dict[str, dict] = {}

        for indicator, poles in INDICATOR_MARKERS.items():
            high_hits = [p for p in poles["high"] if p in text]
            low_hits = [p for p in poles["low"] if p in text]
            high = len(high_hits)
            low = len(low_hits)

            signal = high - low
            score = max(5.0, min(95.0, 50.0 + 40.0 * math.tanh(signal / 3.0)))

            total_hits = high + low
            base_conf = 0.2 + 0.55 * math.tanh(total_hits / 4.0)
            confidence = round(max(0.15, min(0.85, base_conf * length_factor)), 3)

            cues = high_hits + low_hits
            evidence = _quote_around(text, cues[0]) if cues else _opening_quote(text)

            result[indicator] = {
                "score": int(round(score)),
                "confidence": confidence,
                "evidence": evidence,
            }

        return json.dumps(result)


def _quote_around(text: str, cue: str) -> str:
    """The whole words of ``text`` that contain ``cue``, as an evidence quote."""
    joined = " ".join(evidence_tokens(text))
    needle = " ".join(evidence_tokens(cue))
    start = joined.find(needle) if needle else -1
    if start < 0:
        return _opening_quote(text)
    end = joined.find(" ", start + len(needle))
    start = joined.rfind(" ", 0, start) + 1
    words = joined[start : end if end >= 0 else len(joined)].split()
    return " ".join(words[:MAX_EVIDENCE_WORDS])


def _opening_quote(text: str) -> str:
    return " ".join(evidence_tokens(text)[:MAX_EVIDENCE_WORDS])


def build_default_client() -> LLMClient:
    """Return the production client if an API key is set, else the offline client."""
    if os.getenv("ANTHROPIC_API_KEY"):
        return AnthropicLLMClient()
    return HeuristicLLMClient()


__all__ = [
    "LLMClient",
    "AnthropicLLMClient",
    "HeuristicLLMClient",
    "build_default_client",
    "DEFAULT_MODEL",
]
