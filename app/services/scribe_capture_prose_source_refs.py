"""Prose Plan/Objective/History with per-sentence transcript source refs.

Default-off path for native-capture notes. Validated sentence refs are stored
separately from the draft receipt so older Scribe apps keep a closed key set.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal, Mapping

from app.services.scribe_capture_history_grounding import normalized as _normalized
from app.services.scribe_capture_plan_grounding import PlanSource, prospective_fields

REVIEW_REQUIRED = "Review required: confirm this section against the transcript."
CONTRACT_START = "\n<prose_source_refs_contract>\n"
CONTRACT_END = "\n</prose_source_refs_contract>\n"
KEY = "prose_source_sentences"
SectionName = Literal["plan", "objective", "history"]
SentenceStatus = Literal["supported", "quote_fallback", "review_required"]

_OBJECTIVE = re.compile(r"\bobjective\b")
_HISTORY = re.compile(
    r"\b(?:history|histories|ros|pmh|psh|medications?|medicines?|"
    r"allergies|immunizations?)\b|\b(?:family|social) hx\b|"
    r"\breview of systems\b|\bsystems review\b"
)
_EXCLUDED = re.compile(
    r"\b(?:subjective|assessment|attestation|signature|coding|provider|payer|"
    r"patient|date|dob|mrn|consent)\b"
)
_NEGATION = re.compile(
    r"\b(?:no|not|never|denies|denied|deny|without|negative(?:\s+for)?|"
    r"none|neither|nor)\b",
    re.I,
)
_DOSE_OR_TIME = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|g|ml|units?|iu|tabs?|caps?|puffs?|"
    r"%|mmhg|bpm|kg|lbs?|cm|mm)?\b|"
    r"\b(?:once|twice|thrice|\d+\s*times?)\s+(?:a\s+|per\s+|daily|day|week|"
    r"night|morning|evening|bedtime|bid|tid|qid|qhs|prn|q\d+h)\b|"
    r"\b(?:bid|tid|qid|qhs|prn|qod|qd)\b|"
    r"\b\d{1,2}:\d{2}\s*(?:am|pm)?\b|"
    r"\b\d+\s*(?:day|days|week|weeks|month|months|hour|hours|minute|minutes|"
    r"yr|years?)\b",
    re.I,
)
_SPEAKER_PATIENT = re.compile(
    r"\b(?:the\s+)?patient\s+(?:reports?|states?|says?|denies|denied|"
    r"describes?|notes?|endorses?|plans?|will)\b|"
    r"\b(?:they|he|she)\s+(?:reports?|states?|says?|denies|denied|"
    r"describes?|notes?|endorses?|plans?)\b|"
    r"\bpatient[- ]reported\b",
    re.I,
)
_SPEAKER_CLINICIAN = re.compile(
    r"\b(?:the\s+)?(?:clinician|doctor|provider|physician)\s+"
    r"(?:states?|plans?|will|recommends?|advises?|instructs?)\b|"
    r"\b(?:we|i)\s+will\b",
    re.I,
)
_WORD = re.compile(r"[a-z0-9]+(?:'[a-z]+)?", re.I)


class ProseSourceRefsInvalid(ValueError):
    """Value-free failure: invalid prose refs must not reach saved fields."""


@dataclass(frozen=True, repr=False)
class ProseTurn:
    turn_id: str
    speaker: str
    text: str


@dataclass(frozen=True, repr=False)
class ProseSentence:
    text: str
    turn_ids: tuple[str, ...]
    status: SentenceStatus


@dataclass(frozen=True, repr=False)
class ProseSection:
    section: SectionName
    sentences: tuple[ProseSentence, ...]


@dataclass(frozen=True, repr=False)
class ProseSourceRefsDocument:
    version: Literal[1]
    note_id: str
    sections: tuple[ProseSection, ...]
    turns: tuple[ProseTurn, ...]

    def response(self) -> dict[str, Any]:
        return {
            "version": 1,
            "note_id": self.note_id,
            "sections": [
                {
                    "section": section.section,
                    "sentences": [
                        {
                            "text": sentence.text,
                            "turn_ids": list(sentence.turn_ids),
                            "status": sentence.status,
                        }
                        for sentence in section.sentences
                    ],
                }
                for section in self.sections
            ],
            "turns": [
                {
                    "turn_id": turn.turn_id,
                    "speaker": turn.speaker,
                    "text": turn.text,
                }
                for turn in self.turns
            ],
        }


def turn_id_for_index(index: int) -> str:
    return f"t{index}"


def turns_from_sources(sources: tuple[PlanSource, ...]) -> tuple[ProseTurn, ...]:
    turns: list[ProseTurn] = []
    for index, source in enumerate(sources, 1):
        if source.kind != "transcript":
            continue
        speaker = source.attribution.removeprefix("Transcript — ")
        turns.append(
            ProseTurn(
                turn_id=turn_id_for_index(index), speaker=speaker, text=source.text
            )
        )
    return tuple(turns)


def section_fields(
    fields: Mapping[str, str] | tuple[str, ...],
    plan_fields: tuple[str, ...],
) -> dict[SectionName, tuple[str, ...]]:
    names = tuple(fields) if not isinstance(fields, tuple) else fields
    plan = tuple(heading for heading in names if heading in plan_fields)
    objective = tuple(
        heading
        for heading in names
        if heading not in plan_fields
        and _OBJECTIVE.search(_normalized(heading))
        and not _EXCLUDED.search(_normalized(heading))
    )
    history = tuple(
        heading
        for heading in names
        if heading not in plan_fields
        and heading not in objective
        and _HISTORY.search(_normalized(heading))
        and not _EXCLUDED.search(_normalized(heading))
    )
    return {"plan": plan, "objective": objective, "history": history}


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _tokens(text: str) -> set[str]:
    return {match.group(0) for match in _WORD.finditer(_fold(text))}


def _dose_time_tokens(text: str) -> set[str]:
    return {
        _fold(match.group(0)).replace(" ", "") for match in _DOSE_OR_TIME.finditer(text)
    }


def _negated(text: str) -> bool:
    return bool(_NEGATION.search(text))


def _speaker_ok(sentence: str, cited: tuple[ProseTurn, ...]) -> bool:
    roles = {turn.speaker for turn in cited}
    if _SPEAKER_PATIENT.search(sentence):
        return "Patient" in roles
    if _SPEAKER_CLINICIAN.search(sentence):
        return bool(roles & {"Clinician", "Doctor"})
    return True


def _negation_ok(sentence: str, cited: tuple[ProseTurn, ...]) -> bool:
    sentence_negated = _negated(sentence)
    # Content words excluding negation markers used for topic overlap.
    topic = _tokens(sentence) - {
        "no",
        "not",
        "never",
        "denies",
        "denied",
        "deny",
        "without",
        "negative",
        "for",
        "none",
        "neither",
        "nor",
        "the",
        "a",
        "an",
        "and",
        "or",
        "to",
        "of",
        "in",
        "on",
        "at",
        "is",
        "was",
        "were",
        "be",
        "been",
        "patient",
        "clinician",
        "doctor",
        "reports",
        "states",
        "says",
    }
    if not topic:
        return True
    supporting = []
    for turn in cited:
        overlap = topic & _tokens(turn.text)
        if overlap:
            supporting.append(turn)
    if not supporting:
        return False
    if sentence_negated:
        return any(_negated(turn.text) for turn in supporting)
    # Affirmative claim must not rest only on negated turns for the same topic.
    return any(not _negated(turn.text) for turn in supporting)


def _dose_time_ok(sentence: str, cited: tuple[ProseTurn, ...]) -> bool:
    required = _dose_time_tokens(sentence)
    if not required:
        return True
    available = set()
    for turn in cited:
        available |= _dose_time_tokens(turn.text)
    return required <= available


def sentence_supported(text: str, cited: tuple[ProseTurn, ...]) -> bool:
    if not text.strip() or not cited:
        return False
    return (
        _speaker_ok(text, cited)
        and _negation_ok(text, cited)
        and _dose_time_ok(text, cited)
    )


def validate_sentence(
    text: str, turn_ids: list[str] | tuple[str, ...], turns: Mapping[str, ProseTurn]
) -> ProseSentence:
    """Keep a sentence only when every ref exists and jointly supports it."""
    ordered: list[str] = []
    cited: list[ProseTurn] = []
    for turn_id in turn_ids:
        if not isinstance(turn_id, str) or turn_id in ordered or turn_id not in turns:
            continue
        ordered.append(turn_id)
        cited.append(turns[turn_id])
    cleaned = text.strip()
    if cleaned and ordered and sentence_supported(cleaned, tuple(cited)):
        return ProseSentence(cleaned, tuple(ordered), "supported")
    if ordered:
        quote = " ".join(turns[turn_id].text.strip() for turn_id in ordered).strip()
        if quote:
            return ProseSentence(quote, tuple(ordered), "quote_fallback")
    return ProseSentence(REVIEW_REQUIRED, (), "review_required")


def validate_section(
    section: SectionName,
    sentences: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    turns: Mapping[str, ProseTurn],
) -> ProseSection:
    validated: list[ProseSentence] = []
    for row in sentences:
        if not isinstance(row, dict):
            continue
        text = row.get("text")
        turn_ids = row.get("turn_ids")
        if not isinstance(text, str) or not isinstance(turn_ids, list):
            continue
        if any(not isinstance(item, str) for item in turn_ids):
            continue
        validated.append(validate_sentence(text, turn_ids, turns))
    if not validated:
        validated.append(ProseSentence(REVIEW_REQUIRED, (), "review_required"))
    return ProseSection(section, tuple(validated))


def section_text(section: ProseSection) -> str:
    return "\n".join(sentence.text for sentence in section.sentences).strip() or (
        REVIEW_REQUIRED
    )


@dataclass(frozen=True, repr=False)
class ProseNotesGrounding:
    """Model emits prose sentences with turn refs; server validates before publish."""

    fields_by_section: dict[SectionName, tuple[str, ...]]
    turns: tuple[ProseTurn, ...]

    @classmethod
    def for_capture(
        cls,
        field_names: tuple[str, ...],
        sources: tuple[PlanSource, ...],
        *,
        schema_fields: Mapping[str, str] | None = None,
    ) -> ProseNotesGrounding:
        plan = prospective_fields(
            dict(schema_fields)
            if schema_fields is not None
            else {name: "" for name in field_names}
        )
        return cls(section_fields(field_names, plan), turns_from_sources(sources))

    @property
    def grounded_fields(self) -> tuple[str, ...]:
        return tuple(
            heading
            for section in ("plan", "objective", "history")
            for heading in self.fields_by_section[section]
        )

    def prompt(self) -> str:
        if not self.grounded_fields:
            return ""
        catalog = [
            {
                "turn_id": turn.turn_id,
                "speaker": turn.speaker,
                "text": turn.text,
            }
            for turn in self.turns
        ]
        return (
            "\nProse source-reference contract: for Plan, Objective and History "
            "fields only, write clinical prose sentences. Return property "
            f"{KEY} as an object whose keys are exactly these field names: "
            + json.dumps(list(self.grounded_fields))
            + ". Each value is an array of objects with text (one sentence) and "
            "turn_ids (array of turn_id strings from the catalog). Every factual "
            "claim in a sentence must be supported by the cited turns, including "
            "speaker role, negation (no/denies), doses and timing. Do not invent "
            "facts. Other note fields keep their ordinary narrative strings. Do "
            "not put turn indexes into narrative prose.\n"
            + CONTRACT_START
            + json.dumps(
                {
                    "fields": self.grounded_fields,
                    "sections": self.fields_by_section,
                    "turns": catalog,
                },
                ensure_ascii=False,
            )
            + CONTRACT_END
        )

    def schema_fragment(self) -> dict[str, Any]:
        sentence = {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "turn_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": len(self.turns) or 1,
                },
            },
            "required": ["text", "turn_ids"],
            "additionalProperties": False,
        }
        return {
            "type": "object",
            "properties": {
                name: {"type": "array", "items": sentence, "maxItems": 40}
                for name in self.grounded_fields
            },
            "required": list(self.grounded_fields),
            "additionalProperties": False,
        }

    def resolve(
        self,
        raw: str,
        *,
        field_names: tuple[str, ...],
        max_bytes: int,
        note_id: str | None = None,
    ) -> tuple[dict[str, str], ProseSourceRefsDocument]:
        if not self.grounded_fields:
            empty = ProseSourceRefsDocument(
                version=1,
                note_id=note_id or "",
                sections=(),
                turns=self.turns,
            )
            return {}, empty

        def closed(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ProseSourceRefsInvalid
                value[key] = item
            return value

        try:
            if len(raw.encode("utf-8")) > max_bytes:
                raise ProseSourceRefsInvalid
            result = json.loads(raw, object_pairs_hook=closed)
            if not isinstance(result, dict) or set(result) != {"fields", KEY}:
                raise ProseSourceRefsInvalid
            prose = result[KEY]
            fields = result["fields"]
            if not isinstance(prose, dict) or set(prose) != set(self.grounded_fields):
                raise ProseSourceRefsInvalid
            if (
                not isinstance(fields, dict)
                or set(fields) != set(field_names)
                or any(not isinstance(value, str) for value in fields.values())
            ):
                raise ProseSourceRefsInvalid
            # Competing prose in owned fields is rejected, never salvaged.
            for heading in self.grounded_fields:
                if fields.get(heading) != "":
                    raise ProseSourceRefsInvalid
            turn_map = {turn.turn_id: turn for turn in self.turns}
            note = {key: fields[key] for key in field_names}
            sections: list[ProseSection] = []
            for section_name in ("plan", "objective", "history"):
                headings = self.fields_by_section[section_name]
                if not headings:
                    continue
                # One API section per category; merge field sentences in schema order.
                merged_rows: list[dict[str, Any]] = []
                for heading in headings:
                    rows = prose[heading]
                    if not isinstance(rows, list):
                        raise ProseSourceRefsInvalid
                    merged_rows.extend(rows)
                section = validate_section(section_name, merged_rows, turn_map)
                sections.append(section)
                text = section_text(section)
                for heading in headings:
                    note[heading] = text
            document = ProseSourceRefsDocument(
                version=1,
                note_id=note_id or "",
                sections=tuple(sections),
                turns=self.turns,
            )
            return note, document
        except (ValueError, TypeError, RecursionError):
            raise ProseSourceRefsInvalid from None


def attach_note_id(
    document: ProseSourceRefsDocument, note_id: str
) -> ProseSourceRefsDocument:
    return ProseSourceRefsDocument(
        version=1,
        note_id=note_id,
        sections=document.sections,
        turns=document.turns,
    )
