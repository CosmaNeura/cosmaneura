"""Turn raw patient text into a normalized communication-indicator estimate.

Pure, network-free, testable pieces: ``build_prompt`` (delegates to the rubric),
``parse_response`` (robust JSON extraction), and ``normalize_indicators`` (schema,
range, and evidence-grounding validation). ``estimate_indicators`` wires them to an
LLM client.
"""

from __future__ import annotations

import json
import math
import re
from typing import Dict

from .llm_client import LLMClient
from .roles import INDICATOR_ORDER
from .rubric import (
    MAX_EVIDENCE_WORDS,
    SYSTEM_PROMPT,
    build_scoring_prompt,
    evidence_tokens,
)

# Cap per-source text length to bound cost/latency. Long transcripts are truncated
# (keeping the head, where the patient's voice/agenda is usually established).
MAX_TEXT_CHARS = 12_000

_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)


class ScoringError(RuntimeError):
    """Raised when the model response cannot be parsed into an indicator estimate."""


def build_prompt() -> str:
    return build_scoring_prompt()


def parse_response(raw: str) -> Dict[str, dict]:
    """Extract the JSON object from a raw model completion."""
    if not raw or not raw.strip():
        raise ScoringError("Empty response from model.")
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        match = _JSON_OBJ_RE.search(cleaned)
        if not match:
            raise ScoringError("No JSON object found in model response.")
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise ScoringError(f"Malformed JSON in model response: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ScoringError("Model response is not a JSON object.")
    return parsed


def _number(value, lo: float, hi: float, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScoringError(f"'{field}' is not a number.")
    v = float(value)
    if math.isnan(v) or not lo <= v <= hi:
        raise ScoringError(f"'{field}' is outside {lo}-{hi}.")
    return v


def is_grounded_quote(evidence: str, text: str) -> bool:
    """True when ``evidence`` is a short run of consecutive words from ``text``.

    Matching ignores case and punctuation so a faithful quote still counts, but every
    word must appear, in order and adjacent, in the supplied text.
    """
    quote = evidence_tokens(evidence)
    if not quote or len(quote) > MAX_EVIDENCE_WORDS:
        return False
    if len(evidence.split()) > MAX_EVIDENCE_WORDS:
        return False
    return f" {' '.join(quote)} " in f" {' '.join(evidence_tokens(text))} "


def normalize_indicators(parsed: Dict[str, dict], text: str) -> Dict[str, dict]:
    """Validate the fixed three-indicator schema against the text that was rated.

    Keys outside the schema are ignored. Every indicator needs an in-range score and
    confidence and an evidence quote drawn from ``text``; otherwise the whole estimate
    is rejected rather than stored.
    """
    if not isinstance(parsed, dict):
        raise ScoringError("Model response is not a JSON object.")
    missing = [i for i in INDICATOR_ORDER if i not in parsed]
    if missing:
        raise ScoringError(f"Model response missing indicators: {missing}")

    out: Dict[str, dict] = {}
    for ind in INDICATOR_ORDER:
        entry = parsed[ind]
        if not isinstance(entry, dict):
            raise ScoringError(f"Indicator '{ind}' is not an object.")
        evidence = entry.get("evidence")
        if not isinstance(evidence, str) or not is_grounded_quote(evidence, text):
            raise ScoringError(
                f"Indicator '{ind}' evidence is not a short quote from the text."
            )
        out[ind] = {
            "score": round(_number(entry.get("score"), 0, 100, f"{ind}.score"), 1),
            "confidence": round(
                _number(entry.get("confidence"), 0.0, 1.0, f"{ind}.confidence"), 3
            ),
            "evidence": evidence.strip(),
        }
    return out


def estimate_indicators(text: str, client: LLMClient) -> Dict[str, dict]:
    """Full pipeline: text -> model (instructions and text apart) -> validated dict."""
    text = (text or "")[:MAX_TEXT_CHARS]
    raw = client.complete(SYSTEM_PROMPT, build_prompt(), raw_text=text)
    return normalize_indicators(parse_response(raw), text)


__all__ = [
    "ScoringError",
    "MAX_TEXT_CHARS",
    "build_prompt",
    "parse_response",
    "is_grounded_quote",
    "normalize_indicators",
    "estimate_indicators",
]
