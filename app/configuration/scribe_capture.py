"""Separate, default-off authority gate for first-party capture integration."""

from dataclasses import dataclass, field
from urllib.parse import urlsplit

from decouple import config
from typeid import TypeID
from typeid.errors import TypeIDException


def _parse_doctor_cohort(value: str) -> frozenset[str]:
    """Canonical doctor TypeIDs for the staging Lab A/B prose cohort."""
    if not value.strip():
        return frozenset()
    parsed: set[str] = set()
    for raw_item in value.split(","):
        item = raw_item.strip()
        if not item:
            raise ValueError("prose notes doctor cohort contains an empty entry")
        type_id = TypeID.from_string(item)
        if type_id.prefix != "doctor" or str(type_id) != item:
            raise ValueError("expected a canonical doctor TypeID")
        parsed.add(item)
    return frozenset(parsed)


def _load_prose_doctor_ids() -> frozenset[str]:
    try:
        return _parse_doctor_cohort(
            config("SCRIBE_PROSE_NOTES_DOCTOR_IDS", default="", cast=str)
        )
    except (TypeIDException, ValueError):
        # Fail closed: a malformed cohort never enables prose notes.
        return frozenset()


@dataclass(frozen=True)
class ScribeCaptureSettings:
    enabled: bool = False
    upload_origins: tuple[str, ...] = ()
    notes_enabled: bool = False
    # Founder-owned, no active cohort; review by 2026-09-30.
    working_transcripts_enabled: bool = False
    # Founder-owned, no active cohort; review by 2026-09-30.
    recovery_enabled: bool = False
    # Founder-owned, no active cohort; review by 2026-09-30.
    source_envelopes_enabled: bool = False
    # Local first-party encounter context, independent of recording admission.
    prep_enabled: bool = False
    # Founder-owned, local synthetic cohort only; review by 2026-10-20.
    long_visits_enabled: bool = False
    # Receiver-first; enable only after the prepared admission endpoint is qualified.
    combined_session_preparation_enabled: bool = False
    # Default off; production stays off. Staging Lab A/B uses the doctor allow-list.
    prose_notes_enabled: bool = False
    prose_notes_doctor_ids: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        for origin in self.upload_origins:
            parsed = urlsplit(origin)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.port not in (None, 443)
                or parsed.username
                or parsed.password
                or parsed.path
                or parsed.query
                or parsed.fragment
                or any(c.isspace() for c in origin)
                or "\\" in origin
            ):
                raise ValueError("Capture uploads require exact HTTPS origins")

    def prose_notes_for(self, doctor_id: object) -> bool:
        """Server-enforced prose + source-ref path; independent of notes_enabled."""
        if not self.prose_notes_enabled:
            return False
        doctor = str(doctor_id)
        if not self.prose_notes_doctor_ids:
            return True
        return doctor in self.prose_notes_doctor_ids


SCRIBE_CAPTURE_SETTINGS = ScribeCaptureSettings(
    combined_session_preparation_enabled=config(
        "SCRIBE_COMBINED_SESSION_PREPARATION_ENABLED", default=False, cast=bool
    ),
    enabled=config("SCRIBE_CAPTURE_ENABLED", default=False, cast=bool),
    notes_enabled=config("SCRIBE_CAPTURE_NOTES_ENABLED", default=False, cast=bool),
    prep_enabled=config("SCRIBE_ENCOUNTER_PREP_ENABLED", default=False, cast=bool),
    long_visits_enabled=config(
        "SCRIBE_CAPTURE_LONG_VISITS_ENABLED", default=False, cast=bool
    ),
    working_transcripts_enabled=config(
        "SCRIBE_CAPTURE_WORKING_TRANSCRIPTS_ENABLED", default=False, cast=bool
    ),
    recovery_enabled=config(
        "SCRIBE_CAPTURE_RECOVERY_ENABLED", default=False, cast=bool
    ),
    source_envelopes_enabled=config(
        "SCRIBE_CAPTURE_SOURCE_ENABLED", default=False, cast=bool
    ),
    prose_notes_enabled=config("SCRIBE_PROSE_NOTES_ENABLED", default=False, cast=bool),
    prose_notes_doctor_ids=_load_prose_doctor_ids(),
    upload_origins=tuple(
        filter(
            None,
            config("SCRIBE_CAPTURE_UPLOAD_ORIGINS", default="", cast=str).split(","),
        )
    ),
)
