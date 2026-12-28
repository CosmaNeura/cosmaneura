import hashlib
import ipaddress
import secrets
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta, timezone
from typing import Annotated, Any, Literal, cast

import httpx
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Path,
    Request,
    Response,
    status,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, computed_field, model_validator
from redis.exceptions import RedisError

import app.commands.uploads.sas
import app.commands.uploads.upload_visit_audio_file
import app.jobs.extract
import app.jobs.extract_labs as extract_labs_job
import app.jobs.extract_medications as extract_medications_job
import app.jobs.fetch_drug_reference as fetch_drug_reference_job
import app.jobs.onboarding_emails as onboarding_emails_job
import app.jobs.practice_invitation_email as practice_invitation_email
import app.jobs.start_zoom_capture as start_zoom_capture_job
import app.jobs.sync_zoom_meetings as sync_zoom_meetings
import app.services.authority as authority_service
import app.services.ehr_sandbox_record_mapping as ehr_sandbox_record_mapping
import app.services.example_note_upload as example_note_upload
import app.services.first_note_checklist as first_note_checklist
import app.services.manual_visit_records as manual_visit_records
import app.services.reference_labs_gate as reference_labs_gate
import app.services.scribe_capture_notes as scribe_capture_notes
import app.services.session_prep_discovery as session_prep_discovery
import app.services.session_prep_provider_access as session_prep_provider_access
import app.services.stripe_billing as stripe_billing
import app.services.visit_prep_access as visit_prep_access
import app.services.zoom as zoom_service
import app.services.zoom_capture_authorization as zoom_capture_authorization
import app.services.zoom_capture_status as zoom_capture_status
import app.services.zoom_oauth_state as zoom_oauth_state
from app import log
from app.commands.uploads.sas import UploadType
from app.configuration import session_prep as session_prep_configuration
from app.configuration.authority import AUTHORITY_KERNEL_SETTINGS
from app.configuration.medication import held_medication_writes_enabled
from app.configuration.public_onboarding import public_onboarding_configured
from app.configuration.redis import get_redis
from app.configuration.scribe_capture import SCRIBE_CAPTURE_SETTINGS
from app.configuration.scribe_encounters import SCRIBE_ENCOUNTER_SETTINGS
from app.configuration.stripe import (
    stripe_billing_configured,
    stripe_portal_configured,
    stripe_webhook_configured,
)
from app.routes.scribe_visit_extras import router as scribe_visit_extras_api
from app.routes.visit_prep_core import visit_prep_provider_api
from app.services import lab_ranges as lab_ranges_service
from app.services.billing_header_contract import BillingHeaderSource
from app.services.biomarkers import (
    BY_KEY as BIOMARKERS_BY_KEY,
)
from app.services.biomarkers import (
    default_unit,
    normalize_biomarker,
)
from app.services.biomarkers import (
    display_name as biomarker_display_name,
)
from app.services.clerk_identity import verified_primary_email
from app.services.default_note_template import provision_default_note_template
from app.services.doctor_access import (
    DoctorAccessDecision,
    practice_members_access_in_force,
    resolve_doctor_access,
)
from app.services.drug_name import shareable_drug_name
from app.services.managed_organization_access import (
    ManagedOrganizationAccessState,
    resolve_managed_organization_access,
    uses_managed_organization_path,
)
from app.services.nutrient_depletion import DISCLAIMER as DEPLETION_DISCLAIMER
from app.services.nutrient_depletion import depletions_for
from app.services.organization_access import (
    OrganizationAccessError,
    claim_roster_access,
    doctor_has_managed_roster_assignment,
    lock_provider_practice_domain,
    lock_roster_enrollment_email,
    member_access_in_force,
    member_authorization_basis,
)
from app.services.practice_invitations import (
    ACCOUNT_IN_ANOTHER_PRACTICE,
    InspectionState,
    InvalidInvitationEmail,
    InvitationNotFound,
    InvitationWrongAccount,
    IssuedInvitation,
    PracticeInvitationError,
    accept_invitation,
    inspect_invitation,
    invitation_expired,
    issue_invitation,
    pending_invitations,
    resend_invitation,
    revoke_invitation,
)
from app.services.practice_member_access import (
    MemberAccessChange,
    MemberNotFound,
    PracticeMemberAccessError,
    restore_member_access,
    revoke_member_access,
)
from app.services.public_entitlements import (
    ActiveClinicianSeatLimitReached,
    ClinicianSeatPolicyError,
    active_clinician_seat_count,
    lock_practice_for_active_seat_mutation,
    occupies_active_clinician_seat,
    record_active_clinician_seat_quantity,
    require_active_clinician_seat_capacity,
)
from app.services.reference_links import (
    PROVIDER_RESOURCE_DIRECTORY,
    ResourceLink,
    resource_links_for,
)
from app.services.reference_toolkit_gate import reference_toolkit_enabled_for
from app.services.rxnorm import normalize_drug_name_for_confirm
from app.services.scribe_activation_events import activate_scribe_after_commit
from app.services.scribe_cancellation_access import doctor_cancellation_denial
from app.services.sovereign_record_grant import (
    RECORD_GRANT_PATTERN,
    RecordGrantConfigurationError,
    configured_record_grant_key,
)
from app.services.superadmin_capability import (
    SuperadminCapabilityKind,
    get_runtime_superadmin_capability,
)
from app.services.zoom import (
    get_zoom_integration,
    zoom_connection_state,
    zoom_revoked_redis_key,
)
from app.utils.email_domain import (
    MCD_EMAIL_DOMAIN,
    email_matches_domain,
    extract_email_domain,
    is_mcd_email,
    is_public_email_domain,
)

from activemodel.session_manager import aglobal_session, get_session
from activemodel.types import TypeIDType
from app.models.ai_visit_note import AIVisitNote
from app.models.ai_visit_transcript import AIVisitTranscript
from app.models.appointment import Appointment
from app.models.baa import (
    BAA_DOC_ID,
    BaaAcceptance,
    BaaVersion,
)
from app.models.doctor import Doctor, Terminology
from app.models.doctor_note_file import DoctorNoteFile
from app.models.doctor_note_schema import DoctorNoteSchema
from app.models.drug_reference import DrugReference
from app.models.engagement_role import EngagementRole
from app.models.intake.intake import ExternalIntakeData, Intake, IntakeSchemaQuestion
from app.models.lab_panel import LabPanel, LabPanelSource, LabPanelStatus
from app.models.lab_range_set import LabRangeSet
from app.models.lab_result import LabResult
from app.models.note_type_customization import (
    NoteTypeCustomization,
    PlanOrdering,
    PronounStyle,
    SubjectiveSource,
    default_customization,
)
from app.models.organization_access import ProviderOrganization
from app.models.patient import Patient
from app.models.patient_medication import (
    MedicationKind,
    MedicationSource,
    MedicationStatus,
    PatientMedication,
)
from app.models.practice import (
    SEAT_HOLDING_ACCESS_STATES,
    TRIAL_LENGTH,
    MemberAccessState,
    OriginChannel,
    Practice,
    PracticeAcquisitionSource,
    PracticeMember,
    PracticeRole,
    member_access_state,
)
from app.models.public_onboarding import PracticeInvitation
from app.models.scribe_capture_binding import ScribeCaptureBinding
from app.models.scribe_patient_identity import ScribePatientIdentity
from app.models.visit_audio_file import VisitAudioFile
from app.models.zoom_meeting import ZoomMeeting, ZoomMeetingStatus
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload
from sqlmodel import col, select

from ..configuration.clerk import CLERK_PRIVATE_KEY
from .admin import admin_api_app
from .billing_header import billing_header_api, note_billing_sources
from .cab_bff import router as cab_bff_router
from .dependencies.clerk import AuthenticateClerkRequest
from .dependencies.doctor import inject_doctor_record
from .dependencies.practice_gate import require_practice_in_force
from .dependencies.view_as import apply_view_as, deny_view_as_browser_activity
from .note_template_fields import note_template_fields_api
from .session_prep_review import (
    PriorNoteOverview,
    SessionPrepNoteReview,
    note_review_statuses,
    prior_notes_for_session_prep,
    session_prep_review_api,
)
from .view_as import view_as_api_app

# extract into variable for test import to easily override dependencies
authenticate_clerk_request_middleware = AuthenticateClerkRequest(CLERK_PRIVATE_KEY)

CHECKOUT_RETIREMENT_PENDING_DETAIL = (
    "The previous Checkout attempt was closed safely, but Stripe is still "
    "finalizing its incomplete subscription. No new subscription was created. "
    "Try again shortly."
)

internal_api_app = APIRouter(
    prefix="/internal/v1",
    # Keep generated client method names stable for nested routers as well.
    generate_unique_id_function=lambda route: route.name,
    # TODO unclear what the tags are used for...
    tags=["private"],
    # think of dependencies as middleware
    dependencies=[
        # NOTE this line could not be more important, look at the underlying implementation!
        Depends(aglobal_session),
        # make sure the user is auth'd via clerk to this endpoint
        Depends(authenticate_clerk_request_middleware),
        # inject a doctor record into the request state
        Depends(inject_doctor_record),
        # Apply only an explicit, environment-scoped, short-lived support
        # capability. Active targets are read-only and never change the Clerk
        # principal carried by the request.
        Depends(apply_view_as),
        # Fail closed: no PHI processing without an effective access basis.
        # This runs after view-as so it gates the selected read-only target.
        Depends(require_practice_in_force),
    ],
)

internal_api_app.include_router(admin_api_app)
internal_api_app.include_router(view_as_api_app)
internal_api_app.include_router(session_prep_review_api)
internal_api_app.include_router(billing_header_api)
internal_api_app.include_router(cab_bff_router)
internal_api_app.include_router(note_template_fields_api)
internal_api_app.include_router(scribe_visit_extras_api)
internal_api_app.include_router(visit_prep_provider_api)


class IntakeList(BaseModel, extra="forbid"):
    appointments: list[Appointment]


@internal_api_app.get("/intake")
def intake_list(request: Request) -> IntakeList:
    doctor: Doctor = request.state.doctor

    # get a list of appointments which have an intake object associated with them
    appointment_list = (
        Appointment.where(Appointment.doctor_id == doctor.id)
        # inner join filters out appointments without intake
        .join(Intake)
        # eager-load intake + patient: Appointment serializes intake_status
        # (touches self.intake) and patient_name (touches self.patient) as
        # computed fields, which lazy-fires one SELECT per row without this.
        .options(
            selectinload(cast(Any, Appointment.intake)),
            selectinload(cast(Any, Appointment.patient)),
        )
        .order_by(cast(Any, Appointment.appointment_date).asc())
        .all()
    )

    return IntakeList(appointments=cast(list[Appointment], list(appointment_list)))


NoteListStatus = Literal["not-started", "in-progress", "completed"]
NoteStatus = Literal["not-started", "in-progress", "taking-longer", "completed"]
NOTE_PROCESSING_EXPECTED_WINDOW = timedelta(minutes=15)


def _uploaded_note_status(
    uploaded_at: datetime,
    *,
    now: datetime,
) -> Literal["in-progress", "taking-longer"]:
    """Describe an admitted upload without inventing a worker failure state."""
    if uploaded_at.tzinfo is None:
        uploaded_at = uploaded_at.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return (
        "in-progress"
        if now - uploaded_at < NOTE_PROCESSING_EXPECTED_WINDOW
        else "taking-longer"
    )


class NotetakingData(BaseModel, extra="forbid"):
    appointments: list[Appointment]
    patient_names: dict[str, str] = Field(default_factory=dict)
    note_statuses: dict[str, NoteListStatus] = Field(default_factory=dict)


@internal_api_app.get("/notes")
def note_list(request: Request) -> NotetakingData:
    """
    A separate endpoint is used to pull data for an individual note, so we just need the appointment ID
    at this point.
    """

    doctor: Doctor = request.state.doctor
    appointment_list = (
        Appointment.where(Appointment.doctor_id == doctor.id)
        # eager-load intake + patient: Appointment serializes intake_status
        # (touches self.intake) and patient_name (touches self.patient) as
        # computed fields, which lazy-fires one SELECT per row without this.
        .options(
            selectinload(cast(Any, Appointment.intake)),
            selectinload(cast(Any, Appointment.patient)),
        )
        .order_by(cast(Any, Appointment.appointment_date).desc())
        .all()
    )

    appointments = cast(list[Appointment], list(appointment_list))
    appointment_ids = [appointment.id for appointment in appointments]
    note_statuses: dict[str, NoteListStatus] = {
        str(appointment_id): "not-started" for appointment_id in appointment_ids
    }
    if appointment_ids:
        # Match note_detail's current-note scope without loading note content.
        # The owner join keeps bind count constant for this unpaginated list.
        with get_session() as session:
            completed_ids = session.exec(
                select(cast(Any, AIVisitNote.appointment_id))
                .join(
                    Appointment,
                    cast(Any, Appointment.id) == AIVisitNote.appointment_id,
                )
                .where(
                    AIVisitNote.doctor_id == doctor.id,
                    Appointment.doctor_id == doctor.id,
                    cast(Any, AIVisitNote.superseded_at).is_(None),
                )
                .distinct()
            ).all()
            # A completed upload is durable server state, unlike the browser's
            # short-lived upload marker. This lets another browser or device
            # show note generation without classifying untouched scheduled
            # visits or Scribe capture drafts as active work.
            uploaded_ids = session.exec(
                select(cast(Any, VisitAudioFile.appointment_id))
                .join(
                    Appointment,
                    cast(Any, Appointment.id) == VisitAudioFile.appointment_id,
                )
                .where(
                    VisitAudioFile.doctor_id == doctor.id,
                    Appointment.doctor_id == doctor.id,
                    cast(Any, VisitAudioFile.patient_id)
                    == cast(Any, Appointment.patient_id),
                )
                .distinct()
            ).all()
        for appointment_id in completed_ids:
            # A new appointment may appear after the list read. Never introduce
            # a status key for a visit absent from this response's appointments.
            if str(appointment_id) in note_statuses:
                note_statuses[str(appointment_id)] = "completed"

        for appointment_id in uploaded_ids:
            key = str(appointment_id)
            if key in note_statuses and note_statuses[key] != "completed":
                # Preserve the deployed list contract during rolling updates.
                # The additive detail field can distinguish an older upload;
                # old clients safely ignore it, while their list still renders.
                note_statuses[key] = "in-progress"

    patient_names = {}
    if (
        SCRIBE_ENCOUNTER_SETTINGS.enabled
        and getattr(request.state, "view_as", None) is None
    ):
        with get_session() as session:
            matches = session.exec(
                select(ScribePatientIdentity, Patient)
                .join(
                    Patient,
                    col(Patient.id) == col(ScribePatientIdentity.canonical_patient_id),
                )
                .join(
                    Appointment,
                    col(Appointment.id) == col(ScribePatientIdentity.appointment_id),
                )
                .where(
                    ScribePatientIdentity.doctor_id == doctor.id,
                    Appointment.doctor_id == doctor.id,
                    Patient.doctor_id == doctor.id,
                    col(ScribePatientIdentity.source_patient_id)
                    == col(Appointment.patient_id),
                    col(ScribePatientIdentity.state).in_(["matched", "confirmed"]),
                )
            ).all()
            patient_names = {
                str(identity.appointment_id): patient.name
                for identity, patient in matches
                if str(identity.appointment_id) in note_statuses
            }
    return NotetakingData(
        appointments=appointments,
        note_statuses=note_statuses,
        patient_names=patient_names,
    )


# TODO what about doctors who have an insane patient list?
@internal_api_app.get("/patients")
def patient_list(request: Request) -> list[Patient]:
    "allows users to select an existing patient name and DOB when uploading a note"

    doctor: Doctor = request.state.doctor

    # TODO(mbianco) AM types should be fixed and the types should now display properly here...
    patient_list = (
        Patient.where(Patient.doctor_id == doctor.id)
        .order_by(cast(Any, Patient.name).asc())
        .all()
    )

    return cast(list[Patient], list(patient_list))


class CreatePatientBody(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=300)
    date_of_birth: datetime | None = None


@internal_api_app.post("/patients", name="patient_create")
def patient_create(request: Request, data: CreatePatientBody) -> Patient:
    """Create a patient owned by the signed-in doctor only."""

    deny_view_as_browser_activity(request)
    doctor: Doctor = request.state.doctor
    return manual_visit_records.create_patient(
        doctor=doctor,
        name=data.name,
        date_of_birth=data.date_of_birth,
    )


class CreateAppointmentBody(BaseModel, extra="forbid"):
    patient_id: str = Field(min_length=1, max_length=128)
    appointment_date: datetime
    appointment_name: str | None = Field(default=None, max_length=300)


@internal_api_app.post("/appointments", name="appointment_create")
def appointment_create(request: Request, data: CreateAppointmentBody) -> Appointment:
    """Create an appointment for the signed-in doctor only. Never starts a bot."""

    deny_view_as_browser_activity(request)
    doctor: Doctor = request.state.doctor
    try:
        return manual_visit_records.create_appointment(
            doctor=doctor,
            patient_id=data.patient_id,
            appointment_date=data.appointment_date,
            appointment_name=data.appointment_name,
        )
    except manual_visit_records.OwnedPatientNotFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Patient not found",
        ) from None


class NoteDetail(BaseModel, extra="forbid"):
    appointment: Appointment
    transcript: AIVisitTranscript | None
    notes: list[AIVisitNote] | None
    note_transcripts: list[AIVisitTranscript] = Field(default_factory=list)
    capture_workflow_required: bool = False
    engagement_role: EngagementRole | None = None
    billing_header_sources: dict[str, BillingHeaderSource] = Field(default_factory=dict)
    session_prep_reviews: dict[str, SessionPrepNoteReview] | None = None
    session_prep_editable_note_ids: list[str] = Field(default_factory=list)
    session_prep_prior_notes: PriorNoteOverview | None = None
    canonical_patient: Patient | None = None
    patient_identity_state: Literal["provisional", "matched", "confirmed"] | None = None
    private_note_available: bool = False
    note_status: NoteStatus = "not-started"

    @computed_field
    @property
    def patient(self) -> Patient:
        return self.canonical_patient or self.appointment.patient


@internal_api_app.get("/notes/{appointment_id}")
def note_detail(
    request: Request,
    response: Response,
    appointment_id: Annotated[TypeIDType, Path()],
) -> NoteDetail:
    response.headers["Cache-Control"] = "no-store"
    doctor: Doctor = request.state.doctor
    appointment = cast(
        Appointment | None,
        Appointment.where(
            Appointment.doctor_id == doctor.id, Appointment.id == appointment_id
        ).first(),
    )
    if appointment is None:
        # A stale link and a visit owned by another doctor have the same result.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Visit unavailable",
            headers={"Cache-Control": "no-store"},
        )

    visit_notes = cast(
        list[AIVisitNote],
        list(
            AIVisitNote.where(
                AIVisitNote.appointment_id == appointment_id,
                AIVisitNote.doctor_id == doctor.id,
                cast(Any, AIVisitNote.superseded_at).is_(None),
            ).all()
        ),
    )

    # Retained/reviewed versions can leave several transcripts on an encounter.
    # Follow each current note's actual source, including an admin-restored note;
    # neither creation time nor the restore frontier identifies that source.
    transcript_query = AIVisitTranscript.where(
        AIVisitTranscript.appointment_id == appointment.id,
        AIVisitTranscript.doctor_id == doctor.id,
        AIVisitTranscript.patient_id == appointment.patient_id,
    )
    note_transcripts: list[AIVisitTranscript] = []
    transcript: AIVisitTranscript | None = None
    if visit_notes:
        source_ids = {note.ai_transcript_id for note in visit_notes}
        note_transcripts = cast(
            list[AIVisitTranscript],
            list(
                transcript_query.where(
                    cast(Any, AIVisitTranscript.id).in_(source_ids)
                ).all()
            ),
        )
        # Keep the legacy shared field only when it describes every visible note.
        if len(source_ids) == 1 and len(note_transcripts) == 1:
            transcript = note_transcripts[0]
    else:
        # Preserve the single-transcript, pre-note view. Do not choose arbitrarily
        # between multiple unassociated versions or expose their history.
        candidates = cast(
            list[AIVisitTranscript], list(transcript_query.limit(2).all())
        )
        if len(candidates) == 1:
            transcript = candidates[0]

    # Engagement engine v2: the patient's enacted communication role, if scored.
    engagement_role = EngagementRole.get(appointment_id=appointment_id)
    # A retained capture owns note preparation even if admission was interrupted.
    # Tell the provider why a later Recall/upload transcript has no queued note;
    # background summarization must not replace an authorized capture source.
    capture_workflow_required = (
        ScribeCaptureBinding.where(
            ScribeCaptureBinding.appointment_id == appointment.id,
            ScribeCaptureBinding.doctor_id == doctor.id,
        ).first()
        is not None
    )
    uploaded_audio = cast(
        VisitAudioFile | None,
        VisitAudioFile.where(
            VisitAudioFile.appointment_id == appointment.id,
            VisitAudioFile.doctor_id == doctor.id,
            VisitAudioFile.patient_id == appointment.patient_id,
        )
        .order_by(cast(Any, VisitAudioFile.created_at).desc())
        .first(),
    )
    note_status: NoteStatus = "completed" if visit_notes else "not-started"
    if not visit_notes and uploaded_audio is not None:
        note_status = _uploaded_note_status(
            cast(datetime, uploaded_audio.created_at),
            now=datetime.now(timezone.utc),
        )
    canonical_patient = None
    identity_state = None
    if (
        SCRIBE_ENCOUNTER_SETTINGS.enabled
        and getattr(request.state, "view_as", None) is None
    ):
        with get_session() as session:
            identity = session.exec(
                select(ScribePatientIdentity).where(
                    ScribePatientIdentity.appointment_id == appointment.id,
                    ScribePatientIdentity.doctor_id == doctor.id,
                    ScribePatientIdentity.source_patient_id == appointment.patient_id,
                )
            ).one_or_none()
            # These associations change display only. Original appointment,
            # source transcript, note and immutable capture scope remain fixed.
            if identity is not None:
                canonical_patient = session.exec(
                    select(Patient).where(
                        Patient.id == identity.canonical_patient_id,
                        Patient.doctor_id == doctor.id,
                    )
                ).one_or_none()
                if canonical_patient is not None:
                    identity_state = cast(
                        Literal["provisional", "matched", "confirmed"], identity.state
                    )
    prep_reviews = (
        note_review_statuses(doctor, visit_notes)
        if getattr(request.state, "view_as", None) is None
        else None
    )
    note_detail = NoteDetail(
        appointment=appointment,
        transcript=transcript,
        # TODO should be able to handle a generator, right?
        notes=visit_notes,
        note_transcripts=note_transcripts,
        capture_workflow_required=capture_workflow_required,
        engagement_role=engagement_role,
        canonical_patient=canonical_patient,
        patient_identity_state=identity_state,
        private_note_available=(
            SCRIBE_ENCOUNTER_SETTINGS.enabled
            and AUTHORITY_KERNEL_SETTINGS.enabled
            and getattr(request.state, "view_as", None) is None
            and appointment.created_by_system == "scribe_provider_entry"
            and isinstance(
                getattr(getattr(request.state, "auth_state", None), "payload", None),
                dict,
            )
            and request.state.auth_state.payload.get("sub") == doctor.clerk_id
        ),
        note_status=note_status,
        billing_header_sources=note_billing_sources(request, visit_notes),
        session_prep_reviews=prep_reviews,
        session_prep_editable_note_ids=(
            list(prep_reviews or {})
            if uploaded_audio is not None and not capture_workflow_required
            else []
        ),
        session_prep_prior_notes=(
            prior_notes_for_session_prep(doctor, appointment.id)
            if getattr(request.state, "view_as", None) is None
            else None
        ),
    )

    return note_detail


@internal_api_app.get(
    "/scribe/capture-notes/{note_id}/source-refs", response_model=None
)
def capture_note_source_refs(
    request: Request,
    response: Response,
    note_id: Annotated[TypeIDType, Path()],
) -> JSONResponse:
    """Same prose source-ref shape as the agent reader; Clerk + note ownership."""
    response.headers["Cache-Control"] = "no-store"
    unavailable = HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Visit unavailable",
        headers={"Cache-Control": "no-store"},
    )
    if not SCRIBE_CAPTURE_SETTINGS.prose_notes_enabled:
        raise unavailable
    doctor: Doctor = request.state.doctor
    # Same ownership filter as note_detail: foreign/missing share one denial.
    note = cast(
        AIVisitNote | None,
        AIVisitNote.where(
            AIVisitNote.id == note_id, AIVisitNote.doctor_id == doctor.id
        ).first(),
    )
    if note is None:
        raise unavailable
    try:
        payload = scribe_capture_notes.read_capture_note_source_refs_for_doctor(
            doctor_id=doctor.id,
            note_id=str(note.id),
            capture_settings=SCRIBE_CAPTURE_SETTINGS,
        )
    except (
        scribe_capture_notes.CaptureNoteDisabled,
        scribe_capture_notes.CaptureNoteConflict,
    ):
        raise unavailable from None
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


class OpenSandboxRecord(BaseModel, extra="forbid"):
    """Opaque, short-lived record grant; never a vendor patient identifier."""

    record_ref: str = Field(
        min_length=80,
        max_length=4096,
        pattern=RECORD_GRANT_PATTERN,
        description=(
            "Opaque, short-lived, authenticated grant bound to the Clerk actor "
            "and current doctor/appointment/patient scope. It is not an EHR "
            "patient identifier and clients must not parse it."
        ),
    )


@internal_api_app.get(
    "/notes/{appointment_id}/ehr-labs-record",
    response_model=OpenSandboxRecord,
)
def open_sandbox_labs_record(
    request: Request,
    response: Response,
    appointment_id: Annotated[TypeIDType, Path()],
    authority_mode: Annotated[
        str | None,
        Header(alias="X-Cosmaneura-Provider-Authority"),
    ] = None,
) -> OpenSandboxRecord:
    """Resolve the authenticated doctor's current synthetic Preview record.

    The browser supplies only its open platform appointment. The opaque EHR
    reference comes exclusively from the operator-provisioned server mapping;
    names and chart content are neither accepted nor returned.
    """

    doctor: Doctor = request.state.doctor
    clerk_subject = request.state.auth_state.payload.get("sub")
    clerk_issuer = request.state.auth_state.payload.get("iss")
    if (
        not isinstance(clerk_subject, str)
        or not clerk_subject.strip()
        or not isinstance(clerk_issuer, str)
        or not clerk_issuer.strip()
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not Authenticated",
        )
    # Read-only view-as changes request.state.doctor after Clerk authentication,
    # but is never a credential-delegation path. Never mint a target doctor's
    # record grant for a different Clerk subject.
    if doctor.clerk_id != clerk_subject:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Synthetic sandbox record is unavailable.",
        )
    if authority_mode not in {None, "platform-v1"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provider authority mode is invalid.",
        )
    actor_ref = clerk_subject
    if authority_mode == "platform-v1":
        try:
            actor_ref = authority_service.provider_record_actor_ref(
                clerk_issuer=clerk_issuer,
                clerk_subject=clerk_subject,
                record_ref=str(appointment_id),
            )
        except authority_service.AuthorityRequestDeniedError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Synthetic sandbox record is unavailable.",
            ) from None
        except (authority_service.AuthorityKernelDisabledError, SQLAlchemyError):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Provider authority is unavailable.",
            ) from None
    try:
        grant_key = configured_record_grant_key()
    except RecordGrantConfigurationError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Synthetic sandbox record grants are unavailable.",
        ) from None
    record_ref = ehr_sandbox_record_mapping.issue_open_athena_preview_record_grant(
        doctor_id=doctor.id,
        appointment_id=appointment_id,
        actor_ref=actor_ref,
        key=grant_key,
    )
    if record_ref is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Synthetic sandbox record is unavailable.",
        )
    response.headers["Cache-Control"] = "no-store"
    return OpenSandboxRecord(record_ref=record_ref)


class IntakeDetailIntake(BaseModel, extra="forbid"):
    # The intake TypeID itself is the public chat bearer credential. It and the
    # derived URL are both removed during view-as; omitting only the URL would
    # still let an actor reconstruct the credential.
    id: str | None
    deleted_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None
    doctor_id: str
    appointment_id: str
    external_intake_data: dict[str, str]
    cleaned_external_intake_data: ExternalIntakeData | None
    intake_questions: list[IntakeSchemaQuestion]
    summary: str | None
    public_url: str | None


class IntakeDetail(BaseModel, extra="forbid"):
    appointment: Appointment
    intake: IntakeDetailIntake
    patient: Patient


@internal_api_app.get("/intake/{appointment_id}")
def intake_detail(
    request: Request,
    appointment_id: Annotated[TypeIDType, Path()],
) -> IntakeDetail:
    # TODO error handling for bad IDs
    doctor: Doctor = request.state.doctor

    appointment = cast(
        Appointment,
        Appointment.where(
            Appointment.doctor_id == doctor.id, Appointment.id == appointment_id
        ).one(),
    )

    assert appointment

    intake = cast(Intake, appointment.intake)

    view_as_active = request.state.view_as is not None
    intake_detail = IntakeDetail(
        appointment=appointment,
        intake=IntakeDetailIntake(
            id=None if view_as_active else str(intake.id),
            deleted_at=intake.deleted_at,
            created_at=intake.created_at,
            updated_at=intake.updated_at,
            doctor_id=str(intake.doctor_id),
            appointment_id=str(intake.appointment_id),
            external_intake_data=intake.external_intake_data,
            cleaned_external_intake_data=intake.cleaned_external_intake_data,
            intake_questions=intake.intake_questions,
            summary=intake.summary,
            public_url=None if view_as_active else str(intake.public_url),
        ),
        patient=appointment.patient,
    )

    return intake_detail


class ClinicalUploadGrantRequest(BaseModel, extra="forbid"):
    # Used only to select an allow-listed extension; the original name is never
    # stored in the grant or used as an Azure blob key.
    file_name: str = Field(min_length=1, max_length=512)
    file_size: int = Field(gt=0)


class ClinicalUploadGrant(BaseModel, extra="forbid"):
    upload_url: str
    registration_token: str
    content_type: str


def _clinical_upload_clerk_issuer(request: Request) -> str:
    issuer = request.state.auth_state.payload.get("iss")
    if not isinstance(issuer, str) or not issuer:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not Authenticated",
        )
    return issuer


@internal_api_app.post("/visit-audio-file/get-signed-url")
def generate_signed_visit_recording_upload_url(
    request: Request,
    data: ClinicalUploadGrantRequest,
) -> ClinicalUploadGrant:
    doctor: Doctor = request.state.doctor
    try:
        grant = app.commands.uploads.sas.issue_upload(
            upload_type=UploadType.VISIT,
            doctor_id=str(doctor.id),
            clerk_issuer=_clinical_upload_clerk_issuer(request),
            clerk_id=doctor.clerk_id,
            file_name=data.file_name,
            file_size=data.file_size,
        )
    except app.commands.uploads.sas.ClinicalUploadValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    return ClinicalUploadGrant(
        upload_url=grant.upload_url,
        registration_token=grant.registration_token,
        content_type=grant.content_type,
    )


# using a pydantic class for input data validation automatically converts input string json to dates
class VisitAudioUploadRequest(BaseModel, extra="forbid"):
    registration_token: str = Field(
        min_length=43,
        max_length=43,
        pattern=r"^[A-Za-z0-9_-]+$",
    )
    appointment_date: datetime
    patient_name: str
    date_of_birth: datetime


class VisitAudioUploadResponse(BaseModel):
    appointment_id: str


@internal_api_app.post("/visit-audio-file/upload-complete")
def upload_visit_audio_file(
    request: Request, data: VisitAudioUploadRequest
) -> VisitAudioUploadResponse:
    doctor: Doctor = request.state.doctor

    try:
        registered_upload = app.commands.uploads.sas.consume_upload(
            data.registration_token,
            upload_type=UploadType.VISIT,
            doctor_id=str(doctor.id),
            clerk_issuer=_clinical_upload_clerk_issuer(request),
            clerk_id=doctor.clerk_id,
        )
    except app.commands.uploads.sas.ClinicalUploadValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None

    try:
        result = app.commands.uploads.upload_visit_audio_file.perform(
            doctor=doctor,
            file_name=registered_upload.blob_key,
            appointment_date=data.appointment_date,
            patient_name=data.patient_name,
            date_of_birth=data.date_of_birth,
        )
    except Exception:
        try:
            app.commands.uploads.sas.release_upload_claim(
                data.registration_token,
                registered_upload.claim_token,
            )
        except Exception:
            log.warning(
                "clinical upload claim release failed",
                event_code="clinical_upload_claim_release_failed",
                upload_type=UploadType.VISIT.value,
            )
        raise

    try:
        completed = app.commands.uploads.sas.complete_upload(
            data.registration_token,
            registered_upload.claim_token,
        )
    except Exception:
        completed = False
    if not completed:
        # The durable registration is idempotent by its random blob key. A
        # retry after the short claim lease can safely resume and finish the
        # receipt instead of creating duplicate clinical rows.
        log.warning(
            "clinical upload receipt completion deferred",
            event_code="clinical_upload_receipt_completion_deferred",
            upload_type=UploadType.VISIT.value,
        )
    return VisitAudioUploadResponse(appointment_id=result)


class ExampleNoteUploadGrant(BaseModel, extra="forbid"):
    upload_url: str
    registration_token: str


class ExampleNoteUploadRegistration(BaseModel, extra="forbid"):
    registration_token: str = Field(
        min_length=43,
        max_length=43,
        pattern=r"^[A-Za-z0-9_-]+$",
    )
    note_type: str


@internal_api_app.post(
    "/notes/get-signed-url",
    response_model=str,
    deprecated=True,
)
def generate_signed_example_note_upload_url(
    request: Request,
) -> str:
    # Compatibility for cached pre-v2 browser bundles. Remove only after the
    # rollout window has elapsed and access logs show no remaining callers.
    return example_note_upload.issue_legacy_example_note_upload_url()


@internal_api_app.post(
    "/notes/upload-example",
    deprecated=True,
)
def upload_example_note(
    request: Request,
    file_name: str,
    note_type: str,
) -> None:
    doctor: Doctor = request.state.doctor

    try:
        registered_blob = example_note_upload.validate_legacy_example_note_upload(
            file_name,
            doctor_id=str(doctor.id),
            owner_clerk_id=doctor.clerk_id,
        )
    except example_note_upload.ExampleNoteUploadValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None

    doctor_note_file = DoctorNoteFile(
        doctor_id=doctor.id,
        azure_file_name=example_note_upload.serialize_registered_blob(registered_blob),
        note_type=note_type,
    ).save()

    app.jobs.extract.queue(doctor_note_file.id)


@internal_api_app.post("/notes/v2/get-signed-url")
def generate_signed_example_note_upload_url_v2(
    request: Request,
) -> ExampleNoteUploadGrant:
    doctor: Doctor = request.state.doctor
    grant = example_note_upload.issue_example_note_upload(str(doctor.id))
    return ExampleNoteUploadGrant(
        upload_url=grant.upload_url,
        registration_token=grant.registration_token,
    )


@internal_api_app.post("/notes/v2/upload-example")
def upload_example_note_v2(
    request: Request,
    data: ExampleNoteUploadRegistration,
) -> None:
    doctor: Doctor = request.state.doctor

    try:
        registered_blob = example_note_upload.consume_validated_example_note_upload(
            data.registration_token,
            str(doctor.id),
        )
    except example_note_upload.ExampleNoteUploadValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None

    claim_token = registered_blob.claim_token
    if claim_token is None:
        raise RuntimeError("example_note_upload_claim_missing")
    try:
        candidate_files = cast(
            list[DoctorNoteFile],
            list(DoctorNoteFile.where(DoctorNoteFile.doctor_id == doctor.id).all()),
        )
        matching_files = [
            note_file
            for note_file in candidate_files
            if example_note_upload.registered_example_note_blob_matches(
                note_file.azure_file_name,
                registered_blob,
            )
        ]
        if len(matching_files) > 1:
            raise RuntimeError("duplicate_example_note_upload_registration")
        if matching_files:
            doctor_note_file = matching_files[0]
            if doctor_note_file.note_type != data.note_type:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="The example note is already registered.",
                )
        else:
            doctor_note_file = DoctorNoteFile(
                doctor_id=doctor.id,
                azure_file_name=example_note_upload.serialize_registered_blob(
                    registered_blob
                ),
                note_type=data.note_type,
            ).save()
        app.jobs.extract.queue(doctor_note_file.id)
    except Exception:
        try:
            example_note_upload.release_example_note_upload_claim(
                data.registration_token,
                claim_token,
            )
        except Exception:
            log.warning(
                "example note upload claim release failed",
                event_code="example_note_upload_claim_release_failed",
            )
        raise

    try:
        completed = example_note_upload.complete_example_note_upload(
            data.registration_token,
            claim_token,
        )
    except Exception:
        completed = False
    if not completed:
        log.warning(
            "example note upload receipt completion deferred",
            event_code="example_note_upload_receipt_completion_deferred",
        )


class NoteTypeCustomizationData(BaseModel, extra="forbid"):
    doctor_note_schema_id: str
    subjective_source: SubjectiveSource
    pronoun_style: PronounStyle
    plan_ordering: PlanOrdering
    flag_new_medications: bool
    require_plan_reason: bool
    ros_distinct_from_subjective: bool
    custom_instructions: str | None


def _customization_data(
    schema_id: TypeIDType, row: NoteTypeCustomization | None
) -> NoteTypeCustomizationData:
    c = row or default_customization()
    return NoteTypeCustomizationData(
        doctor_note_schema_id=str(schema_id),
        subjective_source=c.subjective_source,
        pronoun_style=c.pronoun_style,
        plan_ordering=c.plan_ordering,
        flag_new_medications=c.flag_new_medications,
        require_plan_reason=c.require_plan_reason,
        ros_distinct_from_subjective=c.ros_distinct_from_subjective,
        custom_instructions=c.custom_instructions,
    )


class VisitPrepSettingsData(BaseModel, extra="forbid"):
    eligible: bool
    can_manage: bool
    can_send_email: bool
    can_send_sms: bool


class SessionPrepSettingsData(BaseModel, extra="forbid"):
    """PHI-free discovery state for the current provider context.

    This is intentionally narrower than an execution authorization.
    ``can_review_sources`` reflects the same current active-account decision
    as review execution. Session Prep read and review routes
    still re-resolve record and note ownership at request time.
    """

    eligible: bool
    can_review_sources: bool


class SettingsData(BaseModel, extra="forbid"):
    doctor_id: str
    notes_schema: list[DoctorNoteSchema]
    biography: str | None
    zoom_connected: bool
    # True until acked when Zoom returned invalid_grant on the doctor's
    # refresh token (uninstall from marketplace.zoom.us, or admin revoke).
    # The frontend uses this to fire a one-time toast; the persistent
    # reconnect banner uses zoom_had_connection instead.
    zoom_revoked: bool
    # True only when Zoom rejected the refresh token and the server marked a drop.
    # invalid_grant and intentional disconnect delete the row, so this stays
    # false and the reconnect banner stays off. Optional on the wire for
    # mixed clients; the server always supplies it.
    zoom_had_connection: bool = False
    zoom_can_disconnect: bool = False
    email: str | None
    onboarding_completed: bool
    practice_ready: bool
    "member of a practice whose BAA is in force, with attestation recorded"
    billing_recovery_required: bool
    "practice access is authorized, but its billing entitlement is not in force"
    is_admin: bool
    note_customizations: list[NoteTypeCustomizationData]
    has_natmed_subscription: bool
    terminology: Terminology
    visit_prep: VisitPrepSettingsData
    # Optional on the wire so existing generated clients and cached fixtures
    # remain compatible. The server always supplies the current projection.
    session_prep: SessionPrepSettingsData = Field(
        default_factory=lambda: SessionPrepSettingsData(
            eligible=False,
            can_review_sources=False,
        )
    )
    # Derived from practice.acquisition_source + created_at cutoff. Optional on
    # the wire for mixed clients; the server always supplies it. Existing and
    # managed practices stay false forever (no backfill).
    first_note_checklist_eligible: bool = False


def _platform_admin_capability_active(request: Request) -> bool:
    """Report capability state without treating the legacy Doctor role as authority."""

    actor = getattr(request.state, "view_as_actor", None)
    payload = getattr(getattr(request.state, "auth_state", None), "payload", None)
    issuer = payload.get("iss") if isinstance(payload, dict) else None
    subject = payload.get("sub") if isinstance(payload, dict) else None
    if (
        not isinstance(actor, Doctor)
        or not isinstance(issuer, str)
        or not isinstance(subject, str)
        or actor.clerk_id != subject
    ):
        return False
    with get_session() as session:
        return (
            get_runtime_superadmin_capability(
                session,
                issuer=issuer,
                subject=subject,
                doctor_id=actor.id,
                capability_kind=SuperadminCapabilityKind.platform_admin,
            )
            is not None
        )


@internal_api_app.get("/settings")
def settings_data(request: Request) -> SettingsData:
    doctor: Doctor = request.state.doctor
    view_as_active = getattr(request.state, "view_as", None) is not None
    access_decision = resolve_doctor_access(
        doctor, require_entitlement=False, purpose="read"
    )
    session_prep_access_decision = (
        session_prep_provider_access.resolve_session_prep_provider_access(doctor)
    )
    visit_prep_decision = visit_prep_access.resolve_visit_prep_access(
        doctor,
        view_as_active=view_as_active,
    )
    session_prep_decision = session_prep_discovery.resolve_session_prep_discovery(
        rollout_enabled=(
            session_prep_configuration.SESSION_PREP_PROVIDER_SETTINGS.enabled
        ),
        provider_access_allowed=session_prep_access_decision.allowed,
        view_as_active=view_as_active,
    )

    zoom_state = zoom_connection_state(doctor)
    try:
        zoom_revoked = bool(get_redis().get(zoom_revoked_redis_key(str(doctor.id))))
    except RedisError:
        zoom_revoked = False  # A notification outage must not block Settings.

    notes_schema = cast(
        list[DoctorNoteSchema],
        list(
            DoctorNoteSchema.where(
                (DoctorNoteSchema.doctor_id == doctor.id)
                & cast(Any, DoctorNoteSchema.deleted_at).is_(None)
            ).all()
        ),
    )

    schema_ids = [s.id for s in notes_schema]
    customization_rows = (
        NoteTypeCustomization.where(
            cast(Any, NoteTypeCustomization.doctor_note_schema_id).in_(schema_ids)
        ).all()
        if schema_ids
        else []
    )
    by_schema = {
        r.doctor_note_schema_id: r
        for r in cast(list[NoteTypeCustomization], customization_rows)
    }
    note_customizations = [
        _customization_data(s.id, by_schema.get(s.id)) for s in notes_schema
    ]

    membership = _membership_for(doctor)
    practice_for_checklist = (
        Practice.get(id=membership.practice_id) if membership is not None else None
    )

    return SettingsData(
        notes_schema=notes_schema,
        doctor_id=str(doctor.id),
        biography=doctor.biography,
        zoom_connected=zoom_state == "connected",
        zoom_revoked=zoom_revoked,
        zoom_had_connection=zoom_state == "dropped",
        zoom_can_disconnect=zoom_state != "missing",
        email=doctor.email,
        onboarding_completed=(
            doctor.onboarding_completed_at is not None
            or (
                access_decision.allowed
                and access_decision.authorization_basis == "pilot_grant"
            )
        ),
        practice_ready=_practice_ready(doctor, decision=access_decision),
        billing_recovery_required=(
            access_decision.allowed
            and doctor_cancellation_denial(doctor) is None
            and access_decision.authorization_basis != "pilot_grant"
            and not access_decision.entitlement_in_force
        ),
        # Kept as a wire-compatible name for the current frontend. This is an
        # exact runtime capability fact, never the legacy Doctor role.
        is_admin=_platform_admin_capability_active(request),
        note_customizations=note_customizations,
        has_natmed_subscription=doctor.has_natmed_subscription,
        terminology=doctor.terminology,
        visit_prep=VisitPrepSettingsData(
            eligible=visit_prep_decision.eligible,
            can_manage=visit_prep_decision.can_manage,
            can_send_email=visit_prep_decision.can_send_email,
            can_send_sms=visit_prep_decision.can_send_sms,
        ),
        session_prep=SessionPrepSettingsData(
            eligible=session_prep_decision.eligible,
            can_review_sources=session_prep_decision.can_review_sources,
        ),
        first_note_checklist_eligible=(
            first_note_checklist.practice_eligible_for_first_note_checklist(
                practice_for_checklist
            )
        ),
    )


class UpdateNoteTypeCustomization(BaseModel, extra="forbid"):
    subjective_source: SubjectiveSource = SubjectiveSource.patient_only
    pronoun_style: PronounStyle = PronounStyle.infer_from_transcript
    plan_ordering: PlanOrdering = PlanOrdering.patient_then_doctor
    flag_new_medications: bool = True
    require_plan_reason: bool = True
    ros_distinct_from_subjective: bool = True
    custom_instructions: str | None = Field(default=None, max_length=4000)


@internal_api_app.put(
    "/note-schemas/{schema_id}/customization", name="update_note_customization"
)
def update_note_customization(
    request: Request,
    schema_id: Annotated[TypeIDType, Path()],
    data: UpdateNoteTypeCustomization,
) -> NoteTypeCustomizationData:
    doctor: Doctor = request.state.doctor

    schema = DoctorNoteSchema.get(id=schema_id)
    if schema is None or schema.doctor_id != doctor.id or schema.deleted_at is not None:
        # 404 not 403 — don't leak existence of other doctors' schemas
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    row = NoteTypeCustomization.find_or_initialize_by(doctor_note_schema_id=schema.id)
    row.subjective_source = data.subjective_source
    row.pronoun_style = data.pronoun_style
    row.plan_ordering = data.plan_ordering
    row.flag_new_medications = data.flag_new_medications
    row.require_plan_reason = data.require_plan_reason
    row.ros_distinct_from_subjective = data.ros_distinct_from_subjective
    row.custom_instructions = data.custom_instructions
    row.save()

    return _customization_data(schema.id, row)


class UpdateSettingsData(BaseModel, extra="forbid"):
    biography: str | None
    # optional so existing clients that only send biography keep working
    has_natmed_subscription: bool | None = None
    # optional so clients that only update the biography keep working
    terminology: Terminology | None = None


@internal_api_app.post("/settings")
def update_settings_data(request: Request, data: UpdateSettingsData) -> None:
    doctor: Doctor = request.state.doctor
    doctor.biography = data.biography
    if data.has_natmed_subscription is not None:
        doctor.has_natmed_subscription = data.has_natmed_subscription
    if data.terminology is not None:
        doctor.terminology = data.terminology
    doctor.save()


class ZoomAuthUrlResponse(BaseModel, extra="forbid"):
    url: str


@internal_api_app.get("/zoom-auth-url", name="zoom_auth_url")
def zoom_auth_url(request: Request, response: Response) -> ZoomAuthUrlResponse:
    doctor: Doctor = request.state.doctor
    issued = zoom_oauth_state.issue_zoom_oauth_state(str(doctor.id))
    response.set_cookie(
        key=zoom_oauth_state.ZOOM_OAUTH_BINDING_COOKIE,
        value=issued.browser_binding,
        max_age=zoom_oauth_state.ZOOM_OAUTH_STATE_TTL_SECONDS,
        path=zoom_oauth_state.ZOOM_OAUTH_BINDING_COOKIE_PATH,
        secure=True,
        httponly=True,
        samesite="lax",
    )
    url = str(
        request.url_for("zoom_oauth_start").include_query_params(state=issued.state)
    )
    return ZoomAuthUrlResponse(url=url)


@internal_api_app.delete(
    "/zoom-connect", name="zoom_disconnect", status_code=status.HTTP_204_NO_CONTENT
)
def zoom_disconnect(request: Request) -> None:
    doctor: Doctor = request.state.doctor
    zoom_service.revoke_token(doctor)
    # An intentional disconnect should not surface as an unexpected revoke
    # toast next time the doctor opens the app.
    try:
        get_redis().delete(zoom_revoked_redis_key(str(doctor.id)))
    except RedisError:
        log.warning("could not clear Zoom disconnect notification")


@internal_api_app.post(
    "/zoom-revoked-ack", name="zoom_revoked_ack", status_code=status.HTTP_204_NO_CONTENT
)
def zoom_revoked_ack(request: Request) -> None:
    """Frontend calls this after showing the one-time disconnect toast."""
    doctor: Doctor = request.state.doctor
    get_redis().delete(zoom_revoked_redis_key(str(doctor.id)))


_JOIN_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

# The seat cap is a soft limit Cosmaneura lifts per customer, so neither
# audience is shown the number.
SEAT_LIMIT_JOINING_CLINICIAN_DETAIL = (
    "This practice can't add more clinicians right now. "
    "Ask the practice owner to contact Cosmaneura."
)


def _current_baa_version() -> BaaVersion:
    version = BaaVersion.get(doc_id=BAA_DOC_ID, is_current=True)
    assert version, "no current BAA version published — seed migration missing?"
    return version


def _client_ip(request: Request) -> str | None:
    """The address our ingress observed, or None when there is no valid one.

    The Azure Container Apps ingress appends the peer it accepted to
    X-Forwarded-For, so only the rightmost entry is evidence; everything to its
    left is whatever the client sent. Never fall back to an earlier entry, or
    to ``request.client`` (which proxy-header middleware may have rewritten
    from the same header), when the rightmost entry is unusable.
    """
    forwarded = [
        token.strip()
        for value in request.headers.getlist("x-forwarded-for")
        for token in value.split(",")
    ]
    if forwarded:
        candidate = forwarded[-1]
    elif request.client:
        candidate = request.client.host
    else:
        return None
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _make_join_code() -> str:
    return "".join(secrets.choice(_JOIN_ALPHABET) for _ in range(8))


def _normalize_join_code(value: str) -> str:
    return value.strip().upper().replace(" ", "").replace("-", "")


def _verified_legacy_enrollment_email(doctor: Doctor) -> str:
    """Return the live verified email only when it matches our bound identity."""

    stored_email = (doctor.email or "").strip().lower()
    live_email = verified_primary_email(doctor.clerk_id)
    if live_email is None or live_email != stored_email:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Your current verified email could not be confirmed. "
                "Sign out and sign in again, then retry or contact support."
            ),
        )
    return live_email


def _membership_for(doctor: Doctor) -> PracticeMember | None:
    return PracticeMember.get(doctor_id=doctor.id)


def _owner_membership(doctor: Doctor, detail: str) -> PracticeMember:
    member = _membership_for(doctor)
    if not member or member.role != PracticeRole.owner.value:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
    return member


def _practice_ready(
    doctor: Doctor,
    *,
    decision: DoctorAccessDecision | None = None,
) -> bool:
    effective = decision or resolve_doctor_access(
        doctor,
        require_entitlement=False,
    )
    return effective.allowed


def _practice_payload(
    practice: Practice | None,
    member: PracticeMember | None,
    *,
    include_join_code: bool = True,
) -> "PracticeStatus | None":
    if not practice or not member:
        return None
    authorization_basis = member_authorization_basis(member)
    doctor = Doctor.get(id=member.doctor_id)
    access_decision = resolve_doctor_access(doctor) if doctor is not None else None
    pilot_access_grant_active = bool(
        access_decision
        and access_decision.allowed
        and access_decision.authorization_basis == "pilot_grant"
    )
    self_attestation_available = bool(
        include_join_code
        and doctor is not None
        and doctor.deleted_at is None
        and member.attested_at is None
        and member_access_state(member, at=datetime.now(UTC))
        is MemberAccessState.active
        and practice.organization_id is None
        and not practice.negotiated_baa_required
        and member.organization_roster_approval_id is None
        and member.organization_authorized_at is None
        and practice.baa_in_force()
        and email_matches_domain(doctor.email or "", practice.email_domain)
        and not uses_managed_organization_path(doctor)
        and not doctor_has_managed_roster_assignment(doctor)
    )
    return PracticeStatus(
        legal_name=practice.legal_name,
        # Administratively reserved and organization-managed practices use the
        # exact roster + organization code flow. Solo practices do not admit
        # workforce. Never disclose any dormant legacy join code.
        join_code=(
            None
            if not include_join_code
            or practice.is_solo
            or is_public_email_domain(practice.email_domain)
            or practice.organization_id is not None
            or practice.negotiated_baa_required
            else practice.join_code
        ),
        email_domain=practice.email_domain,
        origin_channel=practice.origin_channel,
        pastoral_pack=practice.pastoral_pack,
        baa_accepted=practice.baa_in_force(),
        role=member.role,
        attested=member.attested_at is not None,
        self_attestation_available=self_attestation_available,
        attestation_practice_ref=str(practice.id)
        if self_attestation_available
        else None,
        attestation_baa_reference=(
            practice.baa_version if self_attestation_available else None
        ),
        access_authorized=authorization_basis is not None,
        authorization_basis=authorization_basis,
        access_revoked=member.access_revoked_at is not None,
        access_ends_at=member.access_ends_at,
        access_ended=member_access_state(member, at=datetime.now(timezone.utc))
        is MemberAccessState.revoked,
        pilot_access_grant_active=pilot_access_grant_active,
        trial_ends_at=practice.trial_ends_at,
        billing_exempt=practice.billing_exempt,
        billing_exempt_until=practice.billing_exempt_until,
        billing_exempt_active=practice.billing_exemption_active(),
        billing_enabled=stripe_billing_configured(),
        billing_management_enabled=stripe_portal_configured(),
        billing_portal_available=practice.stripe_customer_id is not None,
        billing_checkout_resumable=(
            stripe_webhook_configured()
            and stripe_billing.has_resumable_checkout(practice)
        ),
        billing_subscription_manageable=stripe_billing.has_nonterminal_subscription(
            practice
        ),
        billing_checkout_available_at=stripe_billing.checkout_deferred_until(practice),
        checkout_required=practice.checkout_required_at is not None,
        entitled=practice.entitled(),
        subscription_status=practice.subscription_status,
        seat_summary=(
            _billing_seat_summary(practice)
            if member.role == PracticeRole.owner.value
            else None
        ),
    )


def _billing_seat_summary(practice: Practice) -> "BillingSeatSummary | None":
    try:
        with get_session() as session:
            active = active_clinician_seat_count(session, practice.id)
    except ClinicianSeatPolicyError:
        # The status screen must still load, but a corrupt ledger is an
        # invariant violation operators have to see, not a missing summary.
        log.error(
            "active seat ledger invalid while building billing status",
            event_code="billing_seat_summary_ledger_invalid",
            practice_id=str(practice.id),
            exc_info=True,
        )
        return None
    billed = stripe_billing.confirmed_billed_quantity(practice)
    return BillingSeatSummary(
        account_kind="solo" if practice.is_solo else "practice",
        active_clinicians=active,
        billed_seats=billed,
        seat_sync_pending=bool(
            stripe_billing.has_nonterminal_subscription(practice)
            and (
                practice.stripe_quantity_sync_required
                or (billed is not None and billed != active)
            )
        ),
        unit_amount=stripe_billing.seat_summary_unit_amount(practice),
        currency=stripe_billing.EXPECTED_PRICE_CURRENCY,
        interval=stripe_billing.EXPECTED_PRICE_INTERVAL,
    )


class BillingSeatSummary(BaseModel, extra="forbid"):
    account_kind: Literal["solo", "practice"]
    active_clinicians: int
    billed_seats: int | None
    "Stripe-confirmed quantity; null while unconfirmed or without a live subscription."
    seat_sync_pending: bool
    unit_amount: int | None
    "Per-seat minor-unit price; null while the bound subscription price is unknown."
    currency: Literal["usd"]
    interval: Literal["month"]


class PracticeStatus(BaseModel, extra="forbid"):
    legal_name: str
    join_code: str | None
    email_domain: str
    origin_channel: str
    pastoral_pack: bool
    baa_accepted: bool
    role: str
    attested: bool
    self_attestation_available: bool = False
    "Advisory own-member form availability; mutation rechecks every gate."
    attestation_practice_ref: str | None = None
    attestation_baa_reference: str | None = None
    access_authorized: bool
    authorization_basis: str | None
    access_revoked: bool
    access_ends_at: datetime | None
    "Set once the practice owner revoked this member; access stops at this instant."
    access_ended: bool
    "An owner revocation has taken effect, judged by the server's clock."
    pilot_access_grant_active: bool
    trial_ends_at: datetime | None
    billing_exempt: bool
    billing_exempt_until: datetime | None
    billing_exempt_active: bool
    billing_enabled: bool
    billing_management_enabled: bool
    billing_portal_available: bool
    billing_checkout_resumable: bool
    billing_subscription_manageable: bool
    billing_checkout_available_at: datetime | None
    checkout_required: bool
    "True when create_practice stamped checkout_required_at under public onboarding."
    entitled: bool
    subscription_status: str | None
    seat_summary: BillingSeatSummary | None
    "Owner-only; workforce and join-code lookups never receive billing seats."


class PracticeLookupResult(BaseModel, extra="forbid"):
    practice: PracticeStatus | None = None
    # A bare flag, not a record: everyone who sets it holds a code for a
    # practice they are provably not workforce of, and a legal name or email
    # domain would identify that covered entity to them.
    mismatch: bool = False


@internal_api_app.get("/practice", name="practice_status")
def practice_status(request: Request) -> PracticeStatus | None:
    doctor: Doctor = request.state.doctor
    member = _membership_for(doctor)
    if not member:
        return None
    practice = Practice.get(id=member.practice_id)
    return _practice_payload(
        practice,
        member,
        include_join_code=request.state.view_as is None,
    )


class ManagedOrganizationAccessResponse(BaseModel, extra="forbid"):
    state: ManagedOrganizationAccessState
    organization_name: str | None
    email_domain: str


@internal_api_app.get(
    "/practice/organization-access",
    name="organization_access_opportunity",
)
def organization_access_opportunity(
    request: Request,
) -> ManagedOrganizationAccessResponse | None:
    """Return sanitized managed routing state without disclosing authority."""

    doctor: Doctor = request.state.doctor
    # Support view-as is intentionally unsupported for self-service enrollment.
    # The authenticated Clerk subject must be the rostered doctor.
    authenticated_subject = request.state.auth_state.payload.get("sub")
    primary_email = (
        verified_primary_email(doctor.clerk_id)
        if authenticated_subject == doctor.clerk_id
        else None
    )
    disposition = resolve_managed_organization_access(
        doctor,
        verified_primary_email=primary_email,
    )
    if disposition is None:
        return None
    return ManagedOrganizationAccessResponse(
        state=disposition.state,
        organization_name=disposition.organization_name,
        email_domain=disposition.email_domain,
    )


class ClaimOrganizationAccessBody(BaseModel, extra="forbid"):
    access_code: str = Field(min_length=4, max_length=32)


def _consume_organization_access_attempt(doctor: Doctor) -> None:
    """Bound online code guesses per authenticated account."""

    key_id = hashlib.sha256(str(doctor.id).encode("ascii")).hexdigest()
    key = f"organization-access-attempt:{key_id}"
    redis = get_redis()
    # MULTI/EXEC prevents a process/network failure from leaving an INCR key
    # without a TTL. Refreshing the TTL makes this an eight-attempt sliding
    # window and avoids a permanent lockout key.
    pipe = redis.pipeline(transaction=True)
    pipe.incr(key)
    pipe.expire(key, 15 * 60)
    attempts, _ = pipe.execute()
    attempts = int(attempts)
    if attempts > 8:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many organization access attempts. Try again later.",
        )


@internal_api_app.post(
    "/practice/organization-access/claim",
    name="claim_organization_access",
)
def claim_organization_access(
    request: Request, data: ClaimOrganizationAccessBody
) -> PracticeStatus:
    """Claim exact roster access; this is not a personal BAA attestation."""

    doctor: Doctor = request.state.doctor
    if request.state.auth_state.payload.get("sub") != doctor.clerk_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Organization access could not be verified.",
        )
    _consume_organization_access_attempt(doctor)
    primary_email = verified_primary_email(doctor.clerk_id)
    if primary_email is None or primary_email != (doctor.email or "").strip().lower():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Organization access could not be verified.",
        )
    try:
        practice, member = claim_roster_access(
            doctor,
            supplied_code=data.access_code,
        )
    except OrganizationAccessError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Organization access could not be verified.",
        ) from exc
    payload = _practice_payload(practice, member)
    assert payload
    return payload


class CreatePracticeBody(BaseModel, extra="forbid"):
    legal_name: str = Field(min_length=3, max_length=160)
    city: str | None = Field(default=None, max_length=80)
    region: str | None = Field(default=None, max_length=40)
    is_solo: bool = True
    channel: str = "direct"
    pastoral_pack: bool = False


@internal_api_app.post("/practice", name="create_practice")
def create_practice(request: Request, data: CreatePracticeBody) -> PracticeStatus:
    doctor: Doctor = request.state.doctor
    if uses_managed_organization_path(doctor):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This account uses organization-managed access. "
                "Contact your organization administrator or Cosmaneura support."
            ),
        )
    verified_email = _verified_legacy_enrollment_email(doctor)
    if uses_managed_organization_path(
        doctor,
        verified_primary_email=verified_email,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This account uses organization-managed access. "
                "Contact your organization administrator or Cosmaneura support."
            ),
        )
    existing = _membership_for(doctor)
    if existing:
        practice = Practice.get(id=existing.practice_id)
        if (
            practice is not None
            and practice.organization_id is not None
            and existing.organization_roster_approval_id is None
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "This account has organization-managed access. "
                    "Use that enrollment path."
                ),
            )
        payload = _practice_payload(practice, existing)
        assert payload
        return payload

    if doctor_has_managed_roster_assignment(doctor):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This account has organization-managed access. Use that enrollment path.",
        )

    domain = extract_email_domain(verified_email)
    if not domain:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A work email on this account is required to found a practice.",
        )

    channel = (
        data.channel
        if data.channel in {item.value for item in OriginChannel}
        else OriginChannel.direct.value
    )
    email_domain = domain
    if channel == "mcd":
        if not is_mcd_email(doctor.email):
            channel = "catholic"
        else:
            email_domain = MCD_EMAIL_DOMAIN

    if not data.is_solo and is_public_email_domain(email_domain):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Group practices require a practice-owned work email domain. "
                f"@{email_domain} can be used for a solo practice only."
            ),
        )

    normalized_email = (doctor.email or "").strip().lower()
    with get_session() as session:
        lock_roster_enrollment_email(session, normalized_email)
        lock_provider_practice_domain(session, email_domain)
        reserved_organization = session.exec(
            select(ProviderOrganization).where(
                ProviderOrganization.email_domain == email_domain
            )
        ).first()
        reserved_practice = session.exec(
            select(Practice).where(
                func.lower(Practice.email_domain) == email_domain,
                Practice.negotiated_baa_required == True,  # noqa: E712
            )
        ).first()
        if reserved_organization is not None or reserved_practice is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "This email domain uses organization-managed access. "
                    "Use that enrollment path."
                ),
            )
        locked_doctor = session.exec(
            select(Doctor).where(Doctor.id == doctor.id).with_for_update()
        ).one()
        if (locked_doctor.email or "").strip().lower() != normalized_email:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The account email changed during enrollment. Please retry.",
            )
        # Recheck Clerk after acquiring the database lock so a stale local
        # email cannot authorize practice creation during an identity change.
        _verified_legacy_enrollment_email(locked_doctor)
        existing = session.exec(
            select(PracticeMember)
            .where(PracticeMember.doctor_id == locked_doctor.id)
            .with_for_update()
        ).one_or_none()
        if existing is not None:
            session.commit()
            session.refresh(existing)
            existing_practice = Practice.get(id=existing.practice_id)
            payload = _practice_payload(existing_practice, existing)
            assert payload
            return payload
        if doctor_has_managed_roster_assignment(
            locked_doctor,
            session=session,
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "This account has organization-managed access. "
                    "Use that enrollment path."
                ),
            )

        join_code = _make_join_code()
        for _ in range(5):
            if (
                session.exec(
                    select(Practice).where(Practice.join_code == join_code)
                ).first()
                is None
            ):
                break
            join_code = _make_join_code()

        practice = Practice(
            legal_name=data.legal_name.strip(),
            npi=None,
            city=(data.city or "").strip() or None,
            region=(data.region or "").strip() or None,
            is_solo=data.is_solo,
            join_code=join_code,
            email_domain=email_domain,
            origin_channel=channel,
            # The future feature flag remains in the schema, but onboarding
            # must not imply that a not-yet-built capability is active.
            pastoral_pack=False,
            acquisition_source=PracticeAcquisitionSource.public_self_service.value,
            # Stamp only for practices founded while public onboarding is live.
            # Existing rows stay NULL forever — never backfill from created_at
            # or acquisition_source.
            checkout_required_at=(
                datetime.now(timezone.utc) if public_onboarding_configured() else None
            ),
        )
        session.add(practice)
        session.flush()
        practice = lock_practice_for_active_seat_mutation(session, practice.id)
        member = PracticeMember(
            practice_id=practice.id,
            doctor_id=locked_doctor.id,
            role=PracticeRole.owner.value,
        )
        session.add(member)
        session.commit()
        session.refresh(practice)
        session.refresh(member)
    _queue_onboarding_signup_emails(practice)
    payload = _practice_payload(practice, member)
    assert payload
    return payload


def _queue_onboarding_signup_emails(practice: Practice) -> None:
    """Welcome + 24h nudge for new self-serve practices when the flag is on."""

    try:
        onboarding_emails_job.queue_signup_emails(str(practice.id))
    except Exception:
        # Practice creation must succeed even if the broker is down.
        log.warning(
            "onboarding signup emails could not be queued",
            event_code="onboarding_signup_email_queue_failed",
            exc_info=True,
        )


class BaaDocument(BaseModel, extra="forbid"):
    doc_id: str
    version: str
    sha256: str
    html: str


@internal_api_app.get("/baa/current", name="baa_current")
def baa_current(request: Request) -> BaaDocument:
    """The canonical, hash-verified BAA text presented in the clickwrap."""
    version = _current_baa_version()
    html = version.content()
    content_sha = hashlib.sha256(html.encode("utf-8")).hexdigest()
    if content_sha != version.sha256:
        # guardrail 2 of the BAA implementation brief: fail loudly, never
        # present text that doesn't match the recorded hash
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="BAA text failed integrity verification.",
        )
    return BaaDocument(
        doc_id=version.doc_id, version=version.version, sha256=version.sha256, html=html
    )


class AcceptBaaBody(BaseModel, extra="forbid"):
    doc_id: str
    version: str
    sha256: str
    signature_name: str = Field(min_length=2, max_length=120)
    signature_title: str = Field(min_length=2, max_length=120)
    checks: list[str]


@internal_api_app.post("/practice/baa", name="accept_practice_baa")
def accept_practice_baa(request: Request, data: AcceptBaaBody) -> PracticeStatus:
    doctor: Doctor = request.state.doctor
    if uses_managed_organization_path(doctor):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This account uses an existing BAA already managed by "
                "Cosmaneura. Contact support if access is not ready."
            ),
        )
    verified_email = _verified_legacy_enrollment_email(doctor)
    if uses_managed_organization_path(
        doctor,
        verified_primary_email=verified_email,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This account uses an existing BAA already managed by "
                "Cosmaneura. Contact support if access is not ready."
            ),
        )
    if "baa" not in data.checks:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The BAA acceptance box must be checked.",
        )
    member = _membership_for(doctor)
    if not member or member.role != PracticeRole.owner.value:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the practice owner can accept the BAA.",
        )
    version = _current_baa_version()
    if (
        data.doc_id != version.doc_id
        or data.version != version.version
        or data.sha256 != version.sha256
    ):
        # Bind the execution record to the exact document the browser rendered.
        # In particular, a tab that loaded an earlier version must reload rather
        # than accidentally accepting whichever version is current at submit time.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "The BAA changed after it was displayed. Reload and review the "
                "current agreement before accepting."
            ),
        )
    # Serialize acceptance per practice. The legal execution record, its gate
    # mirror, any legacy managed-practice trial, and owner attestation commit
    # atomically. Public self-service trials start only after card collection
    # at Checkout. Retrying an execution that predates this invariant repairs
    # mirrors from the original acceptance timestamp instead of creating a
    # second record.
    with get_session() as session:
        practice = session.exec(
            select(Practice).where(Practice.id == member.practice_id).with_for_update()
        ).one()
        if practice.organization_id is not None or practice.negotiated_baa_required:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "This practice uses its organization's existing BAA; "
                    "personal clickwrap acceptance is unavailable."
                ),
            )
        locked_member = session.exec(
            select(PracticeMember).where(PracticeMember.id == member.id)
        ).one()
        acceptance = session.exec(
            select(BaaAcceptance).where(
                BaaAcceptance.practice_id == practice.id,
                BaaAcceptance.baa_version_id == version.id,
            )
        ).one_or_none()
        if acceptance is None:
            accepted_at = datetime.now(timezone.utc)
            acceptance = BaaAcceptance(
                practice_id=practice.id,
                baa_version_id=version.id,
                covered_entity_legal_name=practice.legal_name,
                accepted_by_doctor_id=doctor.id,
                accepted_by_name=data.signature_name.strip(),
                accepted_by_title=data.signature_title.strip(),
                accepted_by_email=doctor.email or "",
                accepted_at_utc=accepted_at,
                ip_address=_client_ip(request),
                user_agent=(request.headers.get("user-agent") or "")[:512] or None,
                content_sha256=version.sha256,
            )
            session.add(acceptance)
        else:
            accepted_at = acceptance.accepted_at_utc

        practice.baa_version = f"{version.doc_id} v{version.version}"
        practice.baa_accepted_at = accepted_at
        practice.baa_accepted_by_doctor_id = acceptance.accepted_by_doctor_id
        practice.baa_signature_name = acceptance.accepted_by_name
        practice.baa_signature_title = acceptance.accepted_by_title
        if (
            practice.acquisition_source
            != PracticeAcquisitionSource.public_self_service.value
            and practice.trial_ends_at is None
        ):
            practice.trial_ends_at = accepted_at + TRIAL_LENGTH

        locked_member.attested_at = locked_member.attested_at or accepted_at
        locked_member.attestation_name = (
            locked_member.attestation_name or acceptance.accepted_by_name
        )
        session.add(practice)
        session.add(locked_member)
        session.commit()
        session.refresh(practice)
        session.refresh(locked_member)
        member = locked_member
    payload = _practice_payload(practice, member)
    assert payload
    return payload


class BaaAcceptanceRecord(BaseModel, extra="forbid"):
    doc_id: str
    version: str
    accepted_by_name: str
    accepted_by_title: str
    accepted_by_email: str
    accepted_at_utc: datetime
    content_sha256: str


@internal_api_app.get("/practice/baa/acceptances", name="practice_baa_acceptances")
def practice_baa_acceptances(request: Request) -> list[BaaAcceptanceRecord]:
    """The practice's BAA acceptance history, for the settings page."""
    doctor: Doctor = request.state.doctor
    member = _membership_for(doctor)
    if not member:
        return []
    practice = Practice.get(id=member.practice_id)
    if practice is not None and practice.organization_id is not None:
        if not member_access_in_force(member):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Organization access must be claimed before viewing records.",
            )
    records = cast(
        list[BaaAcceptance],
        BaaAcceptance.where(BaaAcceptance.practice_id == member.practice_id)
        .order_by(cast(Any, BaaAcceptance.accepted_at_utc).desc())
        .all(),
    )
    versions = {v.id: v for v in BaaVersion.all()}
    return [
        BaaAcceptanceRecord(
            doc_id=versions[r.baa_version_id].doc_id,
            version=versions[r.baa_version_id].version,
            accepted_by_name=r.accepted_by_name,
            accepted_by_title=r.accepted_by_title,
            accepted_by_email=r.accepted_by_email,
            accepted_at_utc=r.accepted_at_utc,
            content_sha256=r.content_sha256,
        )
        for r in records
    ]


class PracticeRosterMember(BaseModel, extra="forbid"):
    member_id: str
    display_name: str | None
    "Name recorded at attestation; null for roster-authorized members who never attested."
    role: Literal["owner", "workforce"]
    is_self: bool
    seat_active: bool
    "Holds a clinician seat, which an owner-revoked member keeps until access_ends_at."
    revoked: bool
    "Access was permanently revoked by support, as distinct from an owner revocation."
    access_in_force: bool
    "Passes the same effective-access decision that gates protected routes."
    access_ends_at: datetime | None
    "When an owner revocation ends, or ended, this member's access; null otherwise."
    joined_at: datetime


class PracticeRosterInvitation(BaseModel, extra="forbid"):
    invitation_id: str
    invitee_email: str | None
    "Null under support view-as."
    issued_at: datetime
    expires_at: datetime
    expired: bool


class PracticeRoster(BaseModel, extra="forbid"):
    members: list[PracticeRosterMember]
    invitations: list[PracticeRosterInvitation]
    "Unanswered invitations. They occupy no seat and are not billed."
    occupied_seats: int
    "The billed clinician seat count."


def _roster_member(
    row: PracticeMember, *, is_self: bool, seat_active: bool, access_in_force: bool
) -> PracticeRosterMember:
    assert row.created_at is not None
    return PracticeRosterMember(
        member_id=str(row.id),
        display_name=row.attestation_name,
        role=cast(Literal["owner", "workforce"], row.role),
        is_self=is_self,
        seat_active=seat_active,
        revoked=row.access_revoked_at is not None,
        access_in_force=access_in_force,
        access_ends_at=row.access_ends_at,
        joined_at=row.created_at,
    )


def _roster_invitation(
    invitation: PracticeInvitation, *, expired: bool, include_email: bool = True
) -> PracticeRosterInvitation:
    return PracticeRosterInvitation(
        invitation_id=str(invitation.id),
        invitee_email=invitation.invitee_email if include_email else None,
        issued_at=invitation.issued_at,
        expires_at=invitation.expires_at,
        expired=expired,
    )


@internal_api_app.get("/practice/members", name="practice_roster")
def practice_roster(request: Request) -> PracticeRoster:
    """The practice's members and pending invitations, for its owner.

    Members carry no contact details; an invitation carries the address the
    owner typed, except under support view-as.
    """
    doctor: Doctor = request.state.doctor
    member = _owner_membership(
        doctor, "Only the practice owner can view the practice roster."
    )
    now = datetime.now(timezone.utc)
    with get_session() as session:
        rows = session.exec(
            select(
                PracticeMember,
                Doctor,
                occupies_active_clinician_seat(now),
            )
            .join(Doctor, col(Doctor.id) == col(PracticeMember.doctor_id))
            .where(PracticeMember.practice_id == member.practice_id)
            .order_by(
                col(PracticeMember.role) != PracticeRole.owner.value,
                col(PracticeMember.created_at),
                col(PracticeMember.id),
            )
        ).all()
        practice = session.get(Practice, member.practice_id)
        assert practice is not None
        access = practice_members_access_in_force(
            practice, [(row, subject) for row, subject, _ in rows], at=now
        )
        roster = [
            _roster_member(
                row,
                is_self=row.doctor_id == doctor.id,
                seat_active=seat_active,
                access_in_force=access_in_force,
            )
            for (row, _, seat_active), access_in_force in zip(rows, access, strict=True)
        ]
        include_email = request.state.view_as is None
        invitations = [
            _roster_invitation(invitation, expired=expired, include_email=include_email)
            for invitation, expired in pending_invitations(session, practice.id, now)
        ]
        occupied_seats = active_clinician_seat_count(session, practice.id, at=now)
    return PracticeRoster(
        members=roster, invitations=invitations, occupied_seats=occupied_seats
    )


# Seat-cap wording for the owner; the soft cap is lifted on request.
SEAT_LIMIT_OWNER_DETAIL = "To add more clinicians, contact us at info@cosmaneura.com."

_MEMBER_ACCESS_OWNER_ONLY = "Only the practice owner can revoke or restore clinicians."


def _change_member_access(
    request: Request,
    member_id: TypeIDType,
    change: Callable[..., MemberAccessChange],
) -> PracticeRosterMember:
    doctor: Doctor = request.state.doctor
    owner = _owner_membership(doctor, _MEMBER_ACCESS_OWNER_ONLY)
    try:
        with get_session() as session:
            result = change(session, owner_member=owner, member_id=member_id)
    except ActiveClinicianSeatLimitReached:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=SEAT_LIMIT_OWNER_DETAIL
        ) from None
    except PracticeMemberAccessError as exc:
        raise HTTPException(
            status_code=(
                status.HTTP_404_NOT_FOUND
                if isinstance(exc, MemberNotFound)
                else status.HTTP_409_CONFLICT
            ),
            detail=str(exc),
        ) from None
    [access_in_force] = practice_members_access_in_force(
        result.practice, [(result.member, result.doctor)], at=result.decided_at
    )
    return _roster_member(
        result.member,
        is_self=result.member.doctor_id == doctor.id,
        seat_active=member_access_state(result.member, at=result.decided_at)
        in SEAT_HOLDING_ACCESS_STATES,
        access_in_force=access_in_force,
    )


@internal_api_app.post(
    "/practice/members/{member_id}/revoke", name="revoke_practice_member"
)
def revoke_practice_member(
    request: Request, member_id: Annotated[TypeIDType, Path()]
) -> PracticeRosterMember:
    """End a clinician's access at midnight US Eastern tonight; reversible."""
    return _change_member_access(request, member_id, revoke_member_access)


@internal_api_app.post(
    "/practice/members/{member_id}/restore", name="restore_practice_member"
)
def restore_practice_member(
    request: Request, member_id: Annotated[TypeIDType, Path()]
) -> PracticeRosterMember:
    """Undo a revocation; after its cut-off the clinician takes a seat again."""
    return _change_member_access(request, member_id, restore_member_access)


class CreatePracticeInvitationBody(BaseModel, extra="forbid"):
    email: str = Field(min_length=3, max_length=320)


class PracticeInvitationIssued(BaseModel, extra="forbid"):
    invitation: PracticeRosterInvitation
    invite_url: str
    "Carries the token in the URL fragment so it stays out of logs and Referer."
    email_queued: bool


class PracticeInvitationTokenBody(BaseModel, extra="forbid"):
    token: str = Field(min_length=16, max_length=128)


class AcceptPracticeInvitationBody(BaseModel, extra="forbid"):
    token: str = Field(min_length=16, max_length=128)
    attestation_name: str = Field(min_length=2, max_length=120)
    checks: list[str]


class PracticeInvitationInspection(BaseModel, extra="forbid"):
    state: InspectionState
    legal_name: str | None
    "Only for the account the invitation was addressed to."
    baa_accepted: bool


_WORKFORCE_ATTESTATION_CHECKS = {"workforce", "not-party", "direction", "phi"}


def _invitation_http_error(
    exc: PracticeInvitationError | ActiveClinicianSeatLimitReached,
    *,
    seat_limit_detail: str,
) -> HTTPException:
    if isinstance(exc, ActiveClinicianSeatLimitReached):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=seat_limit_detail
        )
    if isinstance(exc, InvitationNotFound):
        code = status.HTTP_404_NOT_FOUND
    elif isinstance(exc, InvitationWrongAccount):
        code = status.HTTP_403_FORBIDDEN
    elif isinstance(exc, InvalidInvitationEmail):
        code = status.HTTP_400_BAD_REQUEST
    else:
        code = status.HTTP_409_CONFLICT
    return HTTPException(status_code=code, detail=str(exc))


def _consume_practice_invitation_attempt(practice_id: Any) -> None:
    """Bound how many invitations one practice can send per hour."""

    key_id = hashlib.sha256(str(practice_id).encode("ascii")).hexdigest()
    key = f"practice-invitation-attempt:{key_id}"
    redis = get_redis()
    pipe = redis.pipeline(transaction=True)
    pipe.incr(key)
    pipe.expire(key, 60 * 60)
    attempts, _ = pipe.execute()
    if int(attempts) > 20:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many invitations sent. Try again later.",
        )


def _first_resend_with_key(invitation_id: Any, idempotency_key: str) -> bool:
    """Whether this key has not already re-sent this unchanged invitation.

    Re-sending a live invitation writes no row, so the key is remembered here
    to keep a retried request from emailing the invitee twice.
    """

    key_id = hashlib.sha256(
        f"{invitation_id}:{idempotency_key}".encode("utf-8")
    ).hexdigest()
    return bool(
        get_redis().set(
            f"practice-invitation-resend:{key_id}", "1", nx=True, ex=24 * 60 * 60
        )
    )


def _invitation_web_origin(request: Request) -> str:
    return _validated_web_origin(
        request, detail="Invitations require a recognized web origin."
    )


def _queue_invitation_email(invitation: PracticeInvitation) -> bool:
    if not practice_invitation_email.email_enabled():
        return False
    try:
        practice_invitation_email.queue(str(invitation.id))
    except Exception:
        # The invitation is committed and the owner still gets the link, so a
        # broker outage must not turn this into a failed request.
        log.warning(
            "practice invitation email could not be queued",
            event_code="practice_invitation_email_queue_failed",
            exc_info=True,
        )
        return False
    return True


def _issued_invitation_payload(
    origin: str, issued: IssuedInvitation, now: datetime, *, email_queued: bool
) -> PracticeInvitationIssued:
    return PracticeInvitationIssued(
        invitation=_roster_invitation(
            issued.invitation,
            expired=invitation_expired(issued.invitation, now),
        ),
        invite_url=f"{origin}/invite#t={issued.token}",
        email_queued=email_queued,
    )


_INVITATION_OWNER_ONLY = "Only the practice owner can invite clinicians."


@internal_api_app.post(
    "/practice/invitations",
    name="create_practice_invitation",
    status_code=status.HTTP_201_CREATED,
)
def create_practice_invitation(
    request: Request,
    data: CreatePracticeInvitationBody,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=8, max_length=255)
    ],
) -> PracticeInvitationIssued:
    doctor: Doctor = request.state.doctor
    owner = _owner_membership(doctor, _INVITATION_OWNER_ONLY)
    origin = _invitation_web_origin(request)
    _consume_practice_invitation_attempt(owner.practice_id)
    try:
        with get_session() as session:
            issued = issue_invitation(
                session,
                owner_member=owner,
                email=data.email,
                idempotency_key=idempotency_key,
            )
    except (PracticeInvitationError, ActiveClinicianSeatLimitReached) as exc:
        raise _invitation_http_error(
            exc, seat_limit_detail=SEAT_LIMIT_OWNER_DETAIL
        ) from None
    # A replayed request already queued its email.
    email_queued = issued.created and _queue_invitation_email(issued.invitation)
    return _issued_invitation_payload(
        origin, issued, datetime.now(timezone.utc), email_queued=email_queued
    )


@internal_api_app.post(
    "/practice/invitations/{invitation_id}/revoke",
    name="revoke_practice_invitation",
    status_code=status.HTTP_204_NO_CONTENT,
)
def revoke_practice_invitation(
    request: Request,
    invitation_id: Annotated[TypeIDType, Path()],
) -> None:
    doctor: Doctor = request.state.doctor
    owner = _owner_membership(doctor, _INVITATION_OWNER_ONLY)
    try:
        with get_session() as session:
            revoke_invitation(
                session,
                owner_member=owner,
                invitation_id=invitation_id,
            )
    except PracticeInvitationError as exc:
        raise _invitation_http_error(
            exc, seat_limit_detail=SEAT_LIMIT_OWNER_DETAIL
        ) from None


@internal_api_app.post(
    "/practice/invitations/{invitation_id}/resend",
    name="resend_practice_invitation",
)
def resend_practice_invitation(
    request: Request,
    invitation_id: Annotated[TypeIDType, Path()],
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=8, max_length=255)
    ],
) -> PracticeInvitationIssued:
    doctor: Doctor = request.state.doctor
    owner = _owner_membership(doctor, _INVITATION_OWNER_ONLY)
    origin = _invitation_web_origin(request)
    _consume_practice_invitation_attempt(owner.practice_id)
    try:
        with get_session() as session:
            issued = resend_invitation(
                session,
                owner_member=owner,
                invitation_id=invitation_id,
                idempotency_key=idempotency_key,
            )
    except (PracticeInvitationError, ActiveClinicianSeatLimitReached) as exc:
        raise _invitation_http_error(
            exc, seat_limit_detail=SEAT_LIMIT_OWNER_DETAIL
        ) from None
    email_due = issued.created or (
        not issued.replayed and _first_resend_with_key(invitation_id, idempotency_key)
    )
    return _issued_invitation_payload(
        origin,
        issued,
        datetime.now(timezone.utc),
        email_queued=email_due and _queue_invitation_email(issued.invitation),
    )


def _refuse_borrowed_identity(request: Request, doctor: Doctor) -> None:
    if request.state.auth_state.payload.get("sub") != doctor.clerk_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This invitation could not be verified.",
        )


def _invitee_verified_email(request: Request, doctor: Doctor) -> str:
    """The invitee's live verified email, refusing any borrowed identity."""

    _refuse_borrowed_identity(request, doctor)
    if uses_managed_organization_path(doctor):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This account uses organization-managed access. "
                "Contact your organization administrator or Cosmaneura support."
            ),
        )
    verified_email = _verified_legacy_enrollment_email(doctor)
    if uses_managed_organization_path(doctor, verified_primary_email=verified_email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This account uses organization-managed access. "
                "Contact your organization administrator or Cosmaneura support."
            ),
        )
    return verified_email


@internal_api_app.post(
    "/practice/invitations/inspect",
    name="inspect_practice_invitation",
)
def inspect_practice_invitation(
    request: Request, data: PracticeInvitationTokenBody
) -> PracticeInvitationInspection:
    doctor: Doctor = request.state.doctor
    _refuse_borrowed_identity(request, doctor)
    # Answered rather than refused, so the invite page can drop the link
    # instead of sending this account back to it.
    if uses_managed_organization_path(doctor):
        return PracticeInvitationInspection(
            state="managed_account", legal_name=None, baa_accepted=False
        )
    verified_email = _verified_legacy_enrollment_email(doctor)
    _consume_legacy_join_attempt(doctor)
    try:
        with get_session() as session:
            inspection = inspect_invitation(
                session,
                token=data.token,
                doctor=doctor,
                verified_email=verified_email,
                now=datetime.now(timezone.utc),
            )
    except PracticeInvitationError as exc:
        raise _invitation_http_error(
            exc, seat_limit_detail=SEAT_LIMIT_JOINING_CLINICIAN_DETAIL
        ) from None
    return PracticeInvitationInspection(
        state=inspection.state,
        legal_name=inspection.legal_name,
        baa_accepted=inspection.baa_accepted,
    )


@internal_api_app.post(
    "/practice/invitations/accept",
    name="accept_practice_invitation",
)
def accept_practice_invitation(
    request: Request, data: AcceptPracticeInvitationBody
) -> PracticeStatus:
    doctor: Doctor = request.state.doctor
    verified_email = _invitee_verified_email(request, doctor)
    if not _WORKFORCE_ATTESTATION_CHECKS.issubset(set(data.checks)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="All workforce acknowledgements are required.",
        )
    _consume_legacy_join_attempt(doctor)
    try:
        with get_session() as session:
            practice, member = accept_invitation(
                session,
                token=data.token,
                doctor=doctor,
                verified_email=verified_email,
                attestation_name=data.attestation_name,
                reverify_email=_verified_legacy_enrollment_email,
            )
    except (PracticeInvitationError, ActiveClinicianSeatLimitReached) as exc:
        raise _invitation_http_error(
            exc, seat_limit_detail=SEAT_LIMIT_JOINING_CLINICIAN_DETAIL
        ) from None
    payload = _practice_payload(practice, member)
    assert payload
    return payload


class JoinCodeBody(BaseModel, extra="forbid"):
    join_code: str = Field(min_length=4, max_length=16)


def _consume_legacy_join_attempt(doctor: Doctor) -> None:
    """Bound legacy reusable-code guesses per authenticated account."""

    key_id = hashlib.sha256(str(doctor.id).encode("ascii")).hexdigest()
    key = f"practice-join-attempt:{key_id}"
    redis = get_redis()
    pipe = redis.pipeline(transaction=True)
    pipe.incr(key)
    pipe.expire(key, 15 * 60)
    attempts, _ = pipe.execute()
    if int(attempts) > 10:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many practice join attempts. Try again later.",
        )


def _refuse_join_code_of_another_practice(
    own_practice: Practice | None, supplied_code: str
) -> None:
    # Compared against the member's own code rather than looked up, so an
    # unknown code and another practice's code give the same answer.
    if (
        own_practice is None
        or _normalize_join_code(supplied_code) != own_practice.join_code
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=ACCOUNT_IN_ANOTHER_PRACTICE,
        )


@internal_api_app.post("/practice/lookup", name="lookup_practice")
def lookup_practice(request: Request, data: JoinCodeBody) -> PracticeLookupResult:
    doctor: Doctor = request.state.doctor
    _consume_legacy_join_attempt(doctor)
    if uses_managed_organization_path(
        doctor,
    ) or doctor_has_managed_roster_assignment(doctor):
        return PracticeLookupResult()
    verified_email = _verified_legacy_enrollment_email(doctor)
    if uses_managed_organization_path(
        doctor,
        verified_primary_email=verified_email,
    ) or doctor_has_managed_roster_assignment(doctor):
        return PracticeLookupResult()
    if existing := _membership_for(doctor):
        _refuse_join_code_of_another_practice(
            Practice.get(id=existing.practice_id), data.join_code
        )
    code = _normalize_join_code(data.join_code)
    practice = Practice.get(join_code=code)
    if (
        not practice
        or practice.is_solo
        or is_public_email_domain(practice.email_domain)
        or practice.organization_id is not None
        or practice.negotiated_baa_required
    ):
        return PracticeLookupResult()
    if not email_matches_domain(verified_email, practice.email_domain):
        # Deliberately distinguishable from an unknown code, unlike the
        # matching branch in `join_practice`, which answers every non-joinable
        # case with one 404. The client has to route this caller to the solo
        # path and say why, and it cannot do that from an empty result. The
        # cost is confirming to a code-holder that their code is real; it is
        # not the practice's identity, which is what this branch used to leak.
        return PracticeLookupResult(mismatch=True)
    return PracticeLookupResult(
        practice=PracticeStatus(
            legal_name=practice.legal_name,
            join_code=practice.join_code,
            email_domain=practice.email_domain,
            origin_channel=practice.origin_channel,
            pastoral_pack=practice.pastoral_pack,
            baa_accepted=practice.baa_in_force(),
            role=PracticeRole.workforce.value,
            attested=False,
            access_authorized=False,
            authorization_basis=None,
            access_revoked=False,
            access_ends_at=None,
            access_ended=False,
            pilot_access_grant_active=False,
            trial_ends_at=practice.trial_ends_at,
            billing_exempt=practice.billing_exempt,
            billing_exempt_until=practice.billing_exempt_until,
            billing_exempt_active=practice.billing_exemption_active(),
            billing_enabled=stripe_billing_configured(),
            billing_management_enabled=stripe_portal_configured(),
            billing_portal_available=practice.stripe_customer_id is not None,
            billing_checkout_resumable=(
                stripe_webhook_configured()
                and stripe_billing.has_resumable_checkout(practice)
            ),
            billing_subscription_manageable=(
                stripe_billing.has_nonterminal_subscription(practice)
            ),
            billing_checkout_available_at=stripe_billing.checkout_deferred_until(
                practice
            ),
            checkout_required=practice.checkout_required_at is not None,
            entitled=practice.entitled(),
            subscription_status=practice.subscription_status,
            seat_summary=None,
        )
    )


class JoinPracticeBody(BaseModel, extra="forbid"):
    join_code: str = Field(min_length=4, max_length=16)
    attestation_name: str = Field(min_length=2, max_length=120)
    checks: list[str]


class CurrentPracticeAttestationBody(BaseModel, extra="forbid"):
    practice_ref: str = Field(min_length=35, max_length=35)
    baa_reference: str = Field(min_length=1, max_length=120)
    attestation_name: str = Field(min_length=2, max_length=120)
    checks: list[str] = Field(max_length=4)


def _attest_current_practice_member(
    request: Request,
    data: JoinPracticeBody | CurrentPracticeAttestationBody,
    practice: Practice,
    member: PracticeMember,
) -> PracticeStatus:
    """Record real acknowledgements without changing memberships, seats, or grants."""

    doctor: Doctor = request.state.doctor
    if getattr(request.state, "view_as", None) is not None:
        raise HTTPException(status_code=403, detail="Use your own account to attest.")
    name = data.attestation_name.strip()
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Your full name is required.")
    if not {"workforce", "not-party", "direction", "phi"}.issubset(set(data.checks)):
        raise HTTPException(
            status_code=400, detail="All workforce acknowledgements are required."
        )
    # Snapshot request ownership before fresh locked reads replace ORM values.
    doctor_id, subject, email = doctor.id, doctor.clerk_id, doctor.email
    practice_id, member_id = practice.id, member.id
    recorded = False
    with get_session() as session:
        locked_practice = lock_practice_for_active_seat_mutation(session, practice_id)
        lock_roster_enrollment_email(session, (email or "").strip().lower())
        locked_doctor = session.exec(
            select(Doctor)
            .where(Doctor.id == doctor_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one()
        if (
            locked_doctor.deleted_at is not None
            or locked_doctor.clerk_id != subject
            or locked_doctor.email != email
        ):
            raise HTTPException(status_code=409, detail="The account changed. Retry.")
        verified_email = _verified_legacy_enrollment_email(locked_doctor)
        if uses_managed_organization_path(
            locked_doctor, verified_primary_email=verified_email
        ) or doctor_has_managed_roster_assignment(locked_doctor, session=session):
            raise HTTPException(
                status_code=409, detail="Use organization-managed enrollment."
            )
        locked_member = session.exec(
            select(PracticeMember)
            .where(PracticeMember.doctor_id == doctor_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one_or_none()
        if (
            locked_member is None
            or locked_member.id != member_id
            or locked_member.practice_id != locked_practice.id
        ):
            raise HTTPException(status_code=409, detail=ACCOUNT_IN_ANOTHER_PRACTICE)
        if isinstance(data, JoinPracticeBody):
            _refuse_join_code_of_another_practice(locked_practice, data.join_code)
        elif (
            data.practice_ref != str(locked_practice.id)
            or data.baa_reference != locked_practice.baa_version
        ):
            raise HTTPException(
                status_code=409,
                detail="The practice agreement changed. Review it again.",
            )
        if (
            locked_practice.organization_id is not None
            or locked_practice.negotiated_baa_required
            or locked_member.organization_roster_approval_id is not None
            or locked_member.organization_authorized_at is not None
        ):
            raise HTTPException(
                status_code=409, detail="Use organization-managed enrollment."
            )
        if (
            member_access_state(locked_member, at=datetime.now(UTC))
            != MemberAccessState.active
        ):
            raise HTTPException(status_code=403, detail="Practice access is inactive.")
        if not email_matches_domain(verified_email, locked_practice.email_domain):
            raise HTTPException(status_code=403, detail="Your work email must match.")
        if not locked_practice.baa_in_force():
            raise HTTPException(
                status_code=409,
                detail="This practice has not accepted the Cosmaneura Inc BAA yet.",
            )
        if locked_member.attested_at is None:
            locked_member.attested_at = datetime.now(UTC)
            locked_member.attestation_name = name
            session.add(locked_member)
            recorded = True
        session.commit()
        session.refresh(locked_member)
        payload = _practice_payload(locked_practice, locked_member)
        assert payload
    if recorded:
        activate_scribe_after_commit(trigger="membership", doctor_ref=doctor_id)
    return payload


@internal_api_app.post("/practice/attestation", name="attest_current_practice_member")
def attest_current_practice_member(
    request: Request, data: CurrentPracticeAttestationBody
) -> PracticeStatus:
    doctor: Doctor = request.state.doctor
    member = _membership_for(doctor)
    practice = Practice.get(id=member.practice_id) if member is not None else None
    if practice is None or member is None:
        raise HTTPException(
            status_code=409, detail="Current practice membership is required."
        )
    return _attest_current_practice_member(request, data, practice, member)


@internal_api_app.post("/practice/join", name="join_practice")
def join_practice(request: Request, data: JoinPracticeBody) -> PracticeStatus:
    doctor: Doctor = request.state.doctor
    if uses_managed_organization_path(doctor):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This account uses organization-managed access. "
                "Contact your organization administrator or Cosmaneura support."
            ),
        )
    verified_email = _verified_legacy_enrollment_email(doctor)
    if uses_managed_organization_path(
        doctor,
        verified_primary_email=verified_email,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This account uses organization-managed access. "
                "Contact your organization administrator or Cosmaneura support."
            ),
        )
    required = {"workforce", "not-party", "direction", "phi"}
    if not required.issubset(set(data.checks)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="All workforce acknowledgements are required.",
        )
    _consume_legacy_join_attempt(doctor)
    existing = _membership_for(doctor)
    if existing:
        practice = Practice.get(id=existing.practice_id)
        if practice and (
            practice.negotiated_baa_required
            or (
                practice.organization_id is not None
                and existing.organization_roster_approval_id is None
            )
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "This practice uses organization-managed enrollment. "
                    "Use that enrollment path."
                ),
            )
        _refuse_join_code_of_another_practice(practice, data.join_code)
        if existing.attested_at is None:
            assert practice
            return _attest_current_practice_member(request, data, practice, existing)
        payload = _practice_payload(practice, existing)
        assert payload
        return payload
    if doctor_has_managed_roster_assignment(doctor):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This account has organization-managed access. Use that enrollment path.",
        )
    code = _normalize_join_code(data.join_code)
    requested_practice = Practice.get(join_code=code)
    if requested_practice is not None and (
        requested_practice.is_solo
        or is_public_email_domain(requested_practice.email_domain)
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No practice matches that join code.",
        )
    practice = requested_practice
    if (
        not practice
        or practice.is_solo
        or is_public_email_domain(practice.email_domain)
        or practice.organization_id is not None
        or practice.negotiated_baa_required
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No practice matches that join code.",
        )
    with get_session() as session:
        # Serialize against organization conversion. A lookup that began while
        # this was a standalone practice must not complete a legacy join after
        # the practice becomes roster-managed.
        locked_practice = lock_practice_for_active_seat_mutation(session, practice.id)
        normalized_email = (doctor.email or "").strip().lower()
        lock_roster_enrollment_email(session, normalized_email)
        locked_doctor = session.exec(
            select(Doctor).where(Doctor.id == doctor.id).with_for_update()
        ).one()
        if (locked_doctor.email or "").strip().lower() != normalized_email:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The account email changed during enrollment. Please retry.",
            )
        # Clerk is the live identity authority. Recheck it while the practice
        # and doctor rows are locked before creating a membership.
        locked_verified_email = _verified_legacy_enrollment_email(locked_doctor)
        if doctor_has_managed_roster_assignment(
            locked_doctor,
            session=session,
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "This account has organization-managed access. "
                    "Use that enrollment path."
                ),
            )
        existing = session.exec(
            select(PracticeMember)
            .where(PracticeMember.doctor_id == locked_doctor.id)
            .with_for_update()
        ).one_or_none()
        if existing is not None:
            if existing.practice_id != locked_practice.id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=ACCOUNT_IN_ANOTHER_PRACTICE,
                )
            if existing.attested_at is None:
                return _attest_current_practice_member(
                    request, data, locked_practice, existing
                )
            session.commit()
            session.refresh(existing)
            payload = _practice_payload(locked_practice, existing)
            assert payload
            return payload
        if (
            locked_practice.is_solo
            or is_public_email_domain(locked_practice.email_domain)
            or locked_practice.organization_id is not None
            or locked_practice.negotiated_baa_required
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No practice matches that join code.",
            )
        if not email_matches_domain(
            locked_verified_email, locked_practice.email_domain
        ):
            # Byte-identical to the unknown-code response above: a caller who
            # is not workforce must not be able to tell a real practice from a
            # code that matches nothing.
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No practice matches that join code.",
            )
        if not locked_practice.baa_in_force():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This practice has not accepted the Cosmaneura Inc BAA yet.",
            )
        try:
            require_active_clinician_seat_capacity(session, locked_practice)
        except ActiveClinicianSeatLimitReached:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=SEAT_LIMIT_JOINING_CLINICIAN_DETAIL,
            ) from None
        member = PracticeMember(
            practice_id=locked_practice.id,
            doctor_id=locked_doctor.id,
            role=PracticeRole.workforce.value,
            attested_at=datetime.now(timezone.utc),
            attestation_name=data.attestation_name.strip(),
        )
        session.add(member)
        record_active_clinician_seat_quantity(session, locked_practice)
        session.commit()
        session.refresh(locked_practice)
        session.refresh(member)
        practice = locked_practice
    activate_scribe_after_commit(trigger="membership", doctor_ref=doctor.id)
    payload = _practice_payload(practice, member)
    assert payload
    return payload


@internal_api_app.post(
    "/onboarding/complete", name="complete_onboarding", status_code=status.HTTP_200_OK
)
def complete_onboarding(request: Request) -> None:
    doctor: Doctor = request.state.doctor
    decision = resolve_doctor_access(doctor, require_entitlement=False)
    if (
        not decision.allowed
        and decision.denial_reason == "practice_membership_required"
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Name or join a practice and accept the BAA before using Cosmas.",
        )
    if not decision.allowed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The Cosmaneura Inc BAA must be in force before Cosmas will process PHI.",
        )
    member = _membership_for(doctor)
    practice = Practice.get(id=member.practice_id) if member else None
    if (
        practice is not None
        and practice.checkout_required_at is not None
        and not practice.entitled()
    ):
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="Checkout is required before Cosmas can finish onboarding.",
        )
    doctor_ref = doctor.id
    doctor.onboarding_completed_at = datetime.now(timezone.utc)
    with get_session() as session:
        session.add(doctor)
        provision_default_note_template(session, doctor_ref)
        session.commit()
        session.refresh(doctor)
    activate_scribe_after_commit(trigger="onboarding", doctor_ref=doctor_ref)


class BillingCheckoutBody(BaseModel, extra="forbid"):
    success_path: str = Field(default="/settings", max_length=200)
    cancel_path: str = Field(default="/settings", max_length=200)


class BillingPortalBody(BaseModel, extra="forbid"):
    return_path: str = Field(default="/settings", max_length=200)


class BillingSessionUrl(BaseModel, extra="forbid"):
    url: str


def _owner_practice_for_billing(doctor: Doctor) -> Practice:
    member = _owner_membership(doctor, "Only the practice owner can manage billing.")
    practice = Practice.get(id=member.practice_id)
    assert practice
    return practice


def _validated_web_origin(
    request: Request,
    *,
    detail: str = "Billing requires a recognized web origin.",
) -> str:
    """Stripe redirect targets always point back at one of our own origins;
    the client only ever chooses the path."""
    from .middleware import allowed_hosts

    allowed = allowed_hosts(True)
    origin = request.headers.get("origin")
    if origin and origin in allowed:
        return origin
    referer = request.headers.get("referer") or ""
    for candidate in allowed:
        if referer == candidate or referer.startswith(f"{candidate}/"):
            return candidate
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _safe_redirect_path(path: str) -> str:
    if not path.startswith("/") or path.startswith("//"):
        return "/settings"
    return path


@internal_api_app.post("/practice/billing/checkout", name="create_billing_checkout")
def create_billing_checkout(
    request: Request, data: BillingCheckoutBody
) -> BillingSessionUrl:
    """Start a Stripe Checkout subscription for the practice.

    Exempt only from the entitlement portion of the practice gate: a practice
    whose trial lapsed must still be able to pay, while BAA and attestation
    requirements remain in force.
    """
    doctor: Doctor = request.state.doctor
    practice = _owner_practice_for_billing(doctor)

    access_decision = resolve_doctor_access(doctor)
    if access_decision.allowed and access_decision.authorization_basis == "pilot_grant":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Legacy pilot access does not require a new subscription. "
                "Use the billing portal to manage an existing subscription."
            ),
        )

    if practice.organization_id is not None and practice.billing_exemption_active():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Billing for this practice is managed by its organization.",
        )

    resumable = stripe_billing.has_resumable_checkout(practice)
    if not stripe_billing_configured() and not (
        resumable and stripe_webhook_configured()
    ):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Billing is not configured in this environment.",
        )
    try:
        stripe_billing.refresh_subscription_state(practice)
    except stripe_billing.StripeCoreBindingInvalid as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "The billing account requires reconciliation before Checkout "
                "can continue."
            ),
        ) from exc
    except stripe_billing.StripeStateConflict as exc:
        log.warning(
            "stripe subscription changed repeatedly before checkout",
            practice_id=str(practice.id),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The current Stripe subscription is changing. Try again shortly.",
        ) from exc
    except (httpx.HTTPError, stripe_billing.StripeStateInvalid) as exc:
        log.warning(
            "stripe subscription refresh failed before checkout",
            practice_id=str(practice.id),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The current Stripe subscription could not be verified.",
        ) from exc
    resumable = stripe_billing.has_resumable_checkout(practice)
    if stripe_billing.has_nonterminal_subscription(practice) and not resumable:
        if practice.subscription_status == "incomplete":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=CHECKOUT_RETIREMENT_PENDING_DETAIL,
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This practice already has a Stripe subscription. Use the billing "
                "portal to update payment or resume service."
            ),
        )
    # Entitled practices without the create-time marker keep today's access and
    # must not be pushed into Checkout. Lapsed (not entitled) practices may
    # still open Checkout to return, with or without the marker. Resuming an
    # already-open session is always allowed.
    if practice.entitled() and practice.checkout_required_at is None and not resumable:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This practice does not require Checkout. Existing access is unchanged."
            ),
        )

    origin = _validated_web_origin(request)
    try:
        url = stripe_billing.create_checkout_session(
            practice,
            customer_email=doctor.email,
            success_url=f"{origin}{_safe_redirect_path(data.success_path)}",
            cancel_url=f"{origin}{_safe_redirect_path(data.cancel_path)}",
        )
    except stripe_billing.StripeNotConfigured as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Billing is not configured in this environment.",
        ) from exc
    except stripe_billing.StripeCheckoutAlreadyCompleted as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "The previous Checkout completed and its subscription was recovered. "
                "Use the billing portal to manage it."
            ),
        ) from exc
    except stripe_billing.StripeCheckoutRetirementPending as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=CHECKOUT_RETIREMENT_PENDING_DETAIL,
        ) from exc
    except (
        stripe_billing.StripeCheckoutReconciliationRequired,
        stripe_billing.StripeCoreBindingInvalid,
        stripe_billing.StripeTrialClockReconciliationRequired,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "The billing account requires reconciliation before Checkout "
                "can continue."
            ),
        ) from exc
    except stripe_billing.StripeManagedBilling as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Billing for this practice is managed by its organization.",
        ) from exc
    except stripe_billing.StripeStateConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The current Stripe subscription is changing. Try again shortly.",
        ) from exc
    except stripe_billing.StripeStateInvalid as exc:
        log.error(
            "stripe checkout state validation failed",
            practice_id=str(practice.id),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Stripe returned an invalid billing state.",
        ) from exc
    except httpx.HTTPError as exc:
        log.warning(
            "stripe checkout session creation failed",
            practice_id=str(practice.id),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Stripe rejected the checkout request. Try again shortly.",
        ) from exc
    return BillingSessionUrl(url=url)


@internal_api_app.post("/practice/billing/portal", name="create_billing_portal")
def create_billing_portal(
    request: Request, data: BillingPortalBody
) -> BillingSessionUrl:
    """Open the Stripe customer portal (card changes, invoices, cancellation).

    Also entitlement-exempt: a lapsed practice manages its billing from here.
    """
    doctor: Doctor = request.state.doctor
    practice = _owner_practice_for_billing(doctor)

    # Acquisition can be paused without stranding existing customers.
    if not stripe_portal_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Billing is not configured in this environment.",
        )
    if not practice.stripe_customer_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No billing account exists for this practice yet.",
        )

    origin = _validated_web_origin(request)
    try:
        url = stripe_billing.create_portal_session(
            practice,
            return_url=f"{origin}{_safe_redirect_path(data.return_path)}",
        )
    except stripe_billing.StripeNotConfigured as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Billing is not configured in this environment.",
        ) from exc
    except stripe_billing.StripePortalConfigurationInvalid as exc:
        log.error(
            "stripe portal configuration validation failed",
            practice_id=str(practice.id),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Billing is not configured in this environment.",
        ) from exc
    except stripe_billing.StripeStateInvalid as exc:
        log.error(
            "stripe portal state validation failed",
            practice_id=str(practice.id),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Stripe returned an invalid billing state.",
        ) from exc
    except httpx.HTTPError as exc:
        log.warning(
            "stripe portal session creation failed",
            practice_id=str(practice.id),
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Stripe rejected the billing portal request. Try again shortly.",
        ) from exc
    return BillingSessionUrl(url=url)


class ZoomMeetingResponse(BaseModel, extra="forbid"):
    id: str
    zoom_meeting_id: str
    topic: str
    start_time: datetime
    duration: int
    # A Zoom join URL is an external bearer capability, not passive schedule
    # metadata. Never expose it while support is viewing another account.
    join_url: str | None
    status: ZoomMeetingStatus
    appointment_id: str | None
    capture_authorized: bool
    capture_status: zoom_capture_status.CaptureStatus | None = None


class ScheduleResponse(BaseModel, extra="forbid"):
    zoom_connected: bool
    capture_available: bool
    meetings: list[ZoomMeetingResponse]


@internal_api_app.get("/schedule", name="schedule_list")
def schedule_list(request: Request) -> ScheduleResponse:
    doctor: Doctor = request.state.doctor

    zoom_integration = get_zoom_integration(doctor)
    if not zoom_integration:
        return ScheduleResponse(
            zoom_connected=False,
            capture_available=False,
            meetings=[],
        )

    # A support view may inspect the already-synchronized schedule, but it
    # must not trigger provider-side reconciliation or any write-like work.
    if request.state.view_as is None:
        sync_zoom_meetings.queue(str(doctor.id))

    now = datetime.now(timezone.utc)
    past_cutoff = now - timedelta(days=30)
    future_cutoff = now + timedelta(days=90)

    meetings = (
        ZoomMeeting.where(
            cast(Any, ZoomMeeting.doctor_id) == doctor.id,
            cast(Any, ZoomMeeting.status) != ZoomMeetingStatus.cancelled,
            cast(Any, ZoomMeeting.start_time) >= past_cutoff,
            cast(Any, ZoomMeeting.start_time) <= future_cutoff,
        )
        .order_by(cast(Any, ZoomMeeting.start_time).asc())
        .all()
    )

    return ScheduleResponse(
        zoom_connected=True,
        capture_available=(
            request.state.view_as is None
            and zoom_capture_authorization.capture_available_for_doctor(doctor)
        ),
        meetings=[
            ZoomMeetingResponse(
                id=str(m.id),
                zoom_meeting_id=m.zoom_meeting_id,
                topic=m.topic,
                start_time=m.start_time,
                duration=m.duration,
                join_url=m.join_url if request.state.view_as is None else None,
                status=m.status,
                appointment_id=str(m.appointment_id) if m.appointment_id else None,
                capture_authorized=zoom_capture_authorization.capture_is_authorized(m),
                capture_status=zoom_capture_status.for_meeting(m),
            )
            for m in cast(list[ZoomMeeting], list(meetings))
        ],
    )


class AuthorizeZoomCaptureRequest(BaseModel, extra="forbid"):
    appointment_id: str = Field(min_length=1, max_length=128)


class ZoomCaptureAuthorizationResponse(BaseModel, extra="forbid"):
    appointment_id: str
    state: Literal["pending", "armed"]


@internal_api_app.post(
    "/schedule/{zoom_meeting_id}/authorize-capture",
    name="authorize_zoom_capture",
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "Meeting unavailable"},
        status.HTTP_409_CONFLICT: {"description": "Capture cannot be authorized"},
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "Authorization service unavailable"
        },
    },
)
def authorize_zoom_capture(
    request: Request,
    zoom_meeting_id: Annotated[str, Path()],
    data: AuthorizeZoomCaptureRequest,
) -> ZoomCaptureAuthorizationResponse:
    """Bind a provider-selected appointment and arm this meeting's bot once."""

    deny_view_as_browser_activity(request)
    doctor: Doctor = request.state.doctor
    try:
        result = zoom_capture_authorization.authorize_capture_for_appointment(
            doctor_id=doctor.id,
            zoom_meeting_id=zoom_meeting_id,
            appointment_id=data.appointment_id,
        )
    except zoom_capture_authorization.ZoomCaptureAuthorizationNotFound:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meeting not found",
        ) from None
    except zoom_capture_authorization.ZoomCaptureAuthorizationConflict:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This meeting cannot be enabled for capture.",
        ) from None
    except RedisError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Meeting bot authorization is temporarily unavailable.",
        ) from None

    if result.armed:
        from app.services import zoom_webhooks

        try:
            zoom_webhooks.arm_join_watchdog(
                zoom_meeting_id, result.occurrence_digest, result.meeting_record_id
            )
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Capture monitoring is temporarily unavailable.",
            ) from None
        start_zoom_capture_job.queue(result.meeting_record_id)

    return ZoomCaptureAuthorizationResponse(
        appointment_id=result.appointment_id,
        state="armed" if result.armed else "pending",
    )


@internal_api_app.delete(
    "/schedule/{zoom_meeting_id}",
    name="cancel_meeting",
    status_code=status.HTTP_204_NO_CONTENT,
)
def cancel_meeting(request: Request, zoom_meeting_id: Annotated[str, Path()]) -> None:
    doctor: Doctor = request.state.doctor

    meeting = ZoomMeeting.get(doctor_id=doctor.id, zoom_meeting_id=zoom_meeting_id)
    if not meeting:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Meeting not found"
        )

    zoom_service.delete_meeting(doctor, zoom_meeting_id)

    meeting.status = ZoomMeetingStatus.cancelled
    meeting.save()


class MedicationData(BaseModel, extra="forbid"):
    id: str
    name: str
    # display_name is what a provider should be shown; normalized_name is the
    # lowercased match key and is not meant for display
    display_name: str | None
    normalized_name: str | None
    rxnorm_cui: str | None
    kind: MedicationKind
    status: MedicationStatus
    source: MedicationSource
    dosage: str | None
    confirmed: bool
    appointment_id: str | None = None
    source_appointment_date: datetime | None = None
    confirmed_at: datetime | None = None
    list_updated_at: datetime | None = None


def _medication_data(row: PatientMedication) -> MedicationData:
    # Extraction rows are patient-wide; only expose provenance from an
    # appointment still owned by this row's doctor and patient. This metadata
    # describes the source visit, not a confirmed or reviewed medication state.
    source = (
        Appointment.get(
            id=row.appointment_id,
            doctor_id=row.doctor_id,
            patient_id=row.patient_id,
        )
        if row.appointment_id is not None
        else None
    )
    return MedicationData(
        id=str(row.id),
        name=row.name,
        display_name=row.display_name,
        normalized_name=row.normalized_name,
        rxnorm_cui=row.rxnorm_cui,
        kind=row.kind,
        status=row.status,
        source=row.source,
        dosage=row.dosage,
        confirmed=row.confirmed,
        confirmed_at=row.confirmed_at,
        list_updated_at=row.updated_at,
        appointment_id=str(source.id) if source is not None else None,
        source_appointment_date=source.appointment_date if source is not None else None,
    )


def _reference_patient_or_404(doctor: Doctor, patient_id: str) -> Patient:
    if not reference_toolkit_enabled_for(doctor.email):
        # 404 not 403 — don't advertise the gated feature's existence
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    patient = Patient.get(id=patient_id, doctor_id=doctor.id)
    if patient is None:
        # 404 not 403 — don't leak existence of other doctors' patients
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return patient


def _owned_medication_or_404(doctor: Doctor, medication_id: str) -> PatientMedication:
    if not reference_toolkit_enabled_for(doctor.email):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    # The request-wide session holds this owner-scoped lock through save/delete.
    # Refresh a cached identity before checking representation compatibility so
    # an old active snapshot cannot overwrite a concurrently committed hold.
    with get_session() as session:
        row = session.exec(
            select(PatientMedication)
            .where(
                PatientMedication.id == medication_id,
                PatientMedication.doctor_id == doctor.id,
                col(PatientMedication.deleted_at).is_(None),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return row


MEDICATION_READER_HEADER = "X-Cosmaneura-Medication-Reader"
MEDICATION_READER_CAPABILITY = "held-v1"


def _require_new_medication_hold(new_status: MedicationStatus | None) -> None:
    if new_status == MedicationStatus.held and not held_medication_writes_enabled():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "HELD_MEDICATION_WRITES_DISABLED",
                "message": "New medication holds are not available.",
            },
        )


def _require_medication_reader(
    request: Request, statuses: Iterable[MedicationStatus | None]
) -> None:
    """A representation declaration, never a substitute for owner/access checks."""
    if (
        request.headers.get(MEDICATION_READER_HEADER) != MEDICATION_READER_CAPABILITY
        and MedicationStatus.held in statuses
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "MEDICATION_READER_UPGRADE_REQUIRED",
                "message": "This medication list requires an updated reader.",
            },
        )


@internal_api_app.get("/patients/{patient_id}/medications", name="medication_list")
def medication_list(
    request: Request, patient_id: Annotated[str, Path()]
) -> list[MedicationData]:
    doctor: Doctor = request.state.doctor
    patient = _reference_patient_or_404(doctor, patient_id)

    rows = (
        PatientMedication.where(
            (PatientMedication.doctor_id == doctor.id)
            & (PatientMedication.patient_id == patient.id)
            & cast(Any, PatientMedication.deleted_at).is_(None)
        )
        .order_by(cast(Any, PatientMedication.created_at).desc())
        .all()
    )

    owned_rows = cast(list[PatientMedication], list(rows))
    _require_medication_reader(request, (row.status for row in owned_rows))
    return [_medication_data(r) for r in owned_rows]


class CreateMedication(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=300)
    kind: MedicationKind = MedicationKind.unknown
    status: MedicationStatus = MedicationStatus.active
    dosage: str | None = Field(default=None, max_length=300)


@internal_api_app.post("/patients/{patient_id}/medications", name="medication_create")
def medication_create(
    request: Request, patient_id: Annotated[str, Path()], data: CreateMedication
) -> MedicationData:
    doctor: Doctor = request.state.doctor
    patient = _reference_patient_or_404(doctor, patient_id)
    _require_medication_reader(request, (data.status,))
    _require_new_medication_hold(data.status)

    row = PatientMedication(
        doctor_id=doctor.id,
        patient_id=patient.id,
        name=data.name.strip(),
        # manual entry never consults RxNorm, so the provider's own wording is
        # the most authoritative name we have
        display_name=data.name.strip(),
        normalized_name=data.name.strip().lower(),
        kind=data.kind,
        status=data.status,
        source=MedicationSource.manual,
        dosage=data.dosage,
        # manually entered rows are confirmed by definition
        confirmed=True,
        confirmed_at=datetime.now(timezone.utc),
    ).save()

    return _medication_data(row)


class UpdateMedication(BaseModel, extra="forbid"):
    name: str | None = Field(default=None, min_length=1, max_length=300)
    kind: MedicationKind | None = None
    status: MedicationStatus | None = None
    dosage: str | None = Field(default=None, max_length=300)
    confirmed: bool | None = None


@internal_api_app.patch("/medications/{medication_id}", name="medication_update")
def medication_update(
    request: Request,
    medication_id: Annotated[str, Path()],
    data: UpdateMedication,
) -> MedicationData:
    doctor: Doctor = request.state.doctor
    row = _owned_medication_or_404(doctor, medication_id)
    _require_medication_reader(request, (row.status, data.status))
    if row.status != MedicationStatus.held:
        _require_new_medication_hold(data.status)

    if data.name is not None:
        row.name = data.name.strip()
        row.display_name = data.name.strip()
        row.normalized_name = data.name.strip().lower()
        # name changed by hand; drop the stale RxNorm mapping and its canonical
        row.rxnorm_cui = None
    if data.kind is not None:
        row.kind = data.kind
    if data.status is not None:
        row.status = data.status
    if data.dosage is not None:
        row.dosage = data.dosage
    if data.confirmed is not None and data.confirmed and not row.confirmed:
        row.confirmed = True
        row.confirmed_at = datetime.now(timezone.utc)
        if (
            row.source == MedicationSource.transcript
            and data.name is None
            and row.rxnorm_cui is None
        ):
            # Extraction defers RxNorm to this point: only a provider-confirmed
            # name may go to RxNav, which is not BAA-covered. Cap the wait so a
            # slow public endpoint cannot stall the confirm click.
            rxnorm_cui, canonical = normalize_drug_name_for_confirm(row.name)
            if rxnorm_cui is not None:
                row.rxnorm_cui = rxnorm_cui
                # match on a key derived from the shown name so 'vitamin D'
                # and 'vitamin d' never split a patient's list
                display = canonical or row.display_name or row.name
                row.display_name = display
                row.normalized_name = display.strip().lower()
    elif data.confirmed is not None and not data.confirmed:
        row.confirmed = False
        row.confirmed_at = None

    row.save()
    return _medication_data(row)


@internal_api_app.delete(
    "/medications/{medication_id}",
    name="medication_delete",
    status_code=status.HTTP_204_NO_CONTENT,
)
def medication_delete(request: Request, medication_id: Annotated[str, Path()]) -> None:
    doctor: Doctor = request.state.doctor
    row = _owned_medication_or_404(doctor, medication_id)
    _require_medication_reader(request, (row.status,))
    row.delete()


class ExtractMedications(BaseModel, extra="forbid"):
    appointment_id: str


@internal_api_app.post(
    "/patients/{patient_id}/medications/extract", name="medication_extract"
)
def medication_extract(
    request: Request,
    patient_id: Annotated[str, Path()],
    data: ExtractMedications,
) -> None:
    "re-run extraction on demand for a patient's appointment transcript"
    doctor: Doctor = request.state.doctor
    patient = _reference_patient_or_404(doctor, patient_id)

    transcript = AIVisitTranscript.get(
        appointment_id=data.appointment_id,
        doctor_id=doctor.id,
        patient_id=patient.id,
    )
    if transcript is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    extract_medications_job.queue(transcript_id=transcript.id)


class MedicationResources(BaseModel, extra="forbid"):
    medication: MedicationData
    links: list[ResourceLink]


class PatientResourcePanel(BaseModel, extra="forbid"):
    has_natmed_subscription: bool
    held_medication_writes_enabled: bool
    directory: list[ResourceLink]
    medications: list[MedicationResources]


@internal_api_app.get(
    "/patients/{patient_id}/reference-resources", name="patient_reference_resources"
)
def patient_reference_resources(
    request: Request, patient_id: Annotated[str, Path()]
) -> PatientResourcePanel:
    "reference deep links for a patient's confirmed medications, plus the resource directory"
    doctor: Doctor = request.state.doctor
    patient = _reference_patient_or_404(doctor, patient_id)

    confirmed = cast(
        list[PatientMedication],
        list(
            PatientMedication.where(
                (PatientMedication.doctor_id == doctor.id)
                & (PatientMedication.patient_id == patient.id)
                & (PatientMedication.confirmed == True)  # noqa: E712
                & cast(Any, PatientMedication.deleted_at).is_(None)
            )
            .order_by(cast(Any, PatientMedication.created_at).desc())
            .all()
        ),
    )

    _require_medication_reader(request, (row.status for row in confirmed))
    medications = [
        MedicationResources(
            medication=_medication_data(row),
            links=resource_links_for(
                row.normalized_name or row.name,
                row.kind,
                has_natmed_subscription=doctor.has_natmed_subscription,
            ),
        )
        for row in confirmed
    ]

    return PatientResourcePanel(
        has_natmed_subscription=doctor.has_natmed_subscription,
        held_medication_writes_enabled=held_medication_writes_enabled(),
        directory=PROVIDER_RESOURCE_DIRECTORY,
        medications=medications,
    )


class DrugReferenceSection(BaseModel, extra="forbid"):
    key: str
    label: str
    text: str
    # True when `text` is a prefix of the real section. Surfaced so a clinician
    # is never shown partial safety text that looks complete.
    truncated: bool = False
    # DailyMed page carrying the full label, for when it is.
    source_url: str | None = None


class MedicationDrugReference(BaseModel, extra="forbid"):
    medication_id: str
    name: str
    status: str  # "ready" | "pending" | "none"
    sections: list[DrugReferenceSection]


class DrugReferencePanel(BaseModel, extra="forbid"):
    source: str
    medications: list[MedicationDrugReference]


@internal_api_app.get(
    "/patients/{patient_id}/medications/drug-reference",
    name="medication_drug_reference",
)
def medication_drug_reference(
    request: Request, patient_id: Annotated[str, Path()]
) -> DrugReferencePanel:
    "cached openFDA label sections for the patient's confirmed drugs (not supplements)"
    doctor: Doctor = request.state.doctor
    patient = _reference_patient_or_404(doctor, patient_id)

    confirmed_drugs = cast(
        list[PatientMedication],
        list(
            PatientMedication.where(
                (PatientMedication.doctor_id == doctor.id)
                & (PatientMedication.patient_id == patient.id)
                & (PatientMedication.confirmed == True)  # noqa: E712
                & (PatientMedication.kind != MedicationKind.supplement)
                & cast(Any, PatientMedication.deleted_at).is_(None)
            )
            .order_by(cast(Any, PatientMedication.created_at).desc())
            .all()
        ),
    )

    _require_medication_reader(request, (row.status for row in confirmed_drugs))
    entries: list[MedicationDrugReference] = []
    for med in confirmed_drugs:
        # Gate before any cache miss queues work: unshareable names must never
        # ride the broker, and whitespace-collapsed keys must match the job.
        gated = shareable_drug_name(med.normalized_name or med.name)
        if gated is None:
            entries.append(
                MedicationDrugReference(
                    medication_id=str(med.id),
                    name=med.name,
                    status="none",
                    sections=[],
                )
            )
            continue

        key = gated.lower()
        cached = DrugReference.get(normalized_name=key)

        if cached is None:
            # first time we've seen this drug — fetch in the background
            fetch_drug_reference_job.queue(key)
            status_str = "pending"
            sections = []
        elif cached.found:
            status_str = "ready"
            sections = [DrugReferenceSection(**s) for s in cached.sections]
        else:
            status_str = "none"
            sections = []

        entries.append(
            MedicationDrugReference(
                medication_id=str(med.id),
                name=med.name,
                status=status_str,
                sections=sections,
            )
        )

    return DrugReferencePanel(
        source="openFDA (U.S. FDA, public domain)", medications=entries
    )


class NutrientDepletionCitation(BaseModel, extra="forbid"):
    reference: str
    url: str


class NutrientDepletionEntry(BaseModel, extra="forbid"):
    nutrient: str
    evidence: str
    mechanism: str
    citation: NutrientDepletionCitation


class MedicationDepletions(BaseModel, extra="forbid"):
    medication_id: str
    name: str
    depletions: list[NutrientDepletionEntry]


class NutrientDepletionPanel(BaseModel, extra="forbid"):
    disclaimer: str
    medications: list[MedicationDepletions]


@internal_api_app.get(
    "/patients/{patient_id}/medications/nutrient-depletions",
    name="medication_nutrient_depletions",
)
def medication_nutrient_depletions(
    request: Request, patient_id: Annotated[str, Path()]
) -> NutrientDepletionPanel:
    "curated, citation-backed nutrient depletions for the patient's confirmed drugs"
    doctor: Doctor = request.state.doctor
    patient = _reference_patient_or_404(doctor, patient_id)

    confirmed_drugs = cast(
        list[PatientMedication],
        list(
            PatientMedication.where(
                (PatientMedication.doctor_id == doctor.id)
                & (PatientMedication.patient_id == patient.id)
                & (PatientMedication.confirmed == True)  # noqa: E712
                & (PatientMedication.kind != MedicationKind.supplement)
                & cast(Any, PatientMedication.deleted_at).is_(None)
            )
            .order_by(cast(Any, PatientMedication.created_at).desc())
            .all()
        ),
    )

    _require_medication_reader(request, (row.status for row in confirmed_drugs))
    medications: list[MedicationDepletions] = []
    for med in confirmed_drugs:
        found = depletions_for(med.normalized_name or med.name)
        if not found:
            continue
        medications.append(
            MedicationDepletions(
                medication_id=str(med.id),
                name=med.name,
                depletions=[
                    NutrientDepletionEntry(
                        nutrient=d.nutrient,
                        evidence=d.evidence,
                        mechanism=d.mechanism,
                        citation=NutrientDepletionCitation(
                            reference=d.citation.reference, url=d.citation.url
                        ),
                    )
                    for d in found
                ],
            )
        )

    return NutrientDepletionPanel(
        disclaimer=DEPLETION_DISCLAIMER, medications=medications
    )


def _require_reference_labs(request: Request) -> None:
    # Check the release latch before resolving any provider email or lab data.
    if not reference_labs_gate.REFERENCE_LABS_ENABLED:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    if not reference_labs_gate.reference_labs_enabled_for(request.state.doctor.email):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


class LabResultData(BaseModel, extra="forbid"):
    id: str
    biomarker: str
    raw_name: str
    value: float
    unit: str | None


class LabPanelData(BaseModel, extra="forbid"):
    id: str
    source: LabPanelSource
    status: LabPanelStatus
    collected_on: str | None
    created_at: datetime | None
    results: list[LabResultData]


def _lab_result_data(row: LabResult) -> LabResultData:
    return LabResultData(
        id=str(row.id),
        biomarker=row.biomarker,
        raw_name=row.raw_name,
        value=row.value,
        unit=row.unit,
    )


def _lab_panel_data(panel: LabPanel, results: list[LabResult]) -> LabPanelData:
    return LabPanelData(
        id=str(panel.id),
        source=panel.source,
        status=panel.status,
        collected_on=panel.collected_on.isoformat() if panel.collected_on else None,
        created_at=panel.created_at,
        results=[_lab_result_data(r) for r in results],
    )


@internal_api_app.get(
    "/patients/{patient_id}/lab-panels",
    name="lab_panel_list",
    dependencies=[Depends(_require_reference_labs)],
)
def lab_panel_list(
    request: Request, patient_id: Annotated[str, Path()]
) -> list[LabPanelData]:
    doctor: Doctor = request.state.doctor
    patient = _reference_patient_or_404(doctor, patient_id)

    panels = cast(
        list[LabPanel],
        list(
            LabPanel.where(
                (LabPanel.doctor_id == doctor.id)
                & (LabPanel.patient_id == patient.id)
                & cast(Any, LabPanel.deleted_at).is_(None)
            )
            .order_by(cast(Any, LabPanel.created_at).desc())
            .all()
        ),
    )

    out: list[LabPanelData] = []
    for panel in panels:
        results = cast(
            list[LabResult],
            list(LabResult.where(LabResult.lab_panel_id == panel.id).all()),
        )
        out.append(_lab_panel_data(panel, results))
    return out


class ManualLabResult(BaseModel, extra="forbid"):
    name: str = Field(min_length=1, max_length=200)
    value: float
    unit: str | None = Field(default=None, max_length=40)


class CreateLabPanel(BaseModel, extra="forbid"):
    collected_on: str | None = None
    results: list[ManualLabResult] = Field(min_length=1)


@internal_api_app.post(
    "/patients/{patient_id}/lab-panels",
    name="lab_panel_create",
    dependencies=[Depends(_require_reference_labs)],
)
def lab_panel_create(
    request: Request, patient_id: Annotated[str, Path()], data: CreateLabPanel
) -> LabPanelData:
    doctor: Doctor = request.state.doctor
    patient = _reference_patient_or_404(doctor, patient_id)

    collected = None
    if data.collected_on:
        try:
            collected = datetime.fromisoformat(data.collected_on).date()
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="collected_on must be an ISO date",
            )

    panel = LabPanel(
        doctor_id=doctor.id,
        patient_id=patient.id,
        source=LabPanelSource.manual,
        status=LabPanelStatus.completed,
        collected_on=collected,
    ).save()

    results: list[LabResult] = []
    for item in data.results:
        key = normalize_biomarker(item.name)
        results.append(
            LabResult(
                lab_panel_id=panel.id,
                doctor_id=doctor.id,
                patient_id=patient.id,
                biomarker=key or item.name.strip().lower(),
                raw_name=item.name.strip(),
                value=item.value,
                unit=item.unit or (default_unit(key) if key else None),
            ).save()
        )

    return _lab_panel_data(panel, results)


@internal_api_app.post(
    "/lab-panels/get-signed-url", dependencies=[Depends(_require_reference_labs)]
)
def generate_signed_lab_upload_url(
    request: Request,
    data: ClinicalUploadGrantRequest,
) -> ClinicalUploadGrant:
    doctor: Doctor = request.state.doctor
    try:
        grant = app.commands.uploads.sas.issue_upload(
            upload_type=UploadType.LAB,
            doctor_id=str(doctor.id),
            clerk_issuer=_clinical_upload_clerk_issuer(request),
            clerk_id=doctor.clerk_id,
            file_name=data.file_name,
            file_size=data.file_size,
        )
    except app.commands.uploads.sas.ClinicalUploadValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    return ClinicalUploadGrant(
        upload_url=grant.upload_url,
        registration_token=grant.registration_token,
        content_type=grant.content_type,
    )


class LabUploadComplete(BaseModel, extra="forbid"):
    registration_token: str = Field(
        min_length=43,
        max_length=43,
        pattern=r"^[A-Za-z0-9_-]+$",
    )
    collected_on: str | None = None


@internal_api_app.post(
    "/patients/{patient_id}/lab-panels/upload-complete",
    name="lab_panel_upload_complete",
    dependencies=[Depends(_require_reference_labs)],
)
def lab_panel_upload_complete(
    request: Request, patient_id: Annotated[str, Path()], data: LabUploadComplete
) -> LabPanelData:
    doctor: Doctor = request.state.doctor
    patient = _reference_patient_or_404(doctor, patient_id)

    collected = None
    if data.collected_on:
        try:
            collected = datetime.fromisoformat(data.collected_on).date()
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="collected_on must be an ISO date",
            )

    try:
        registered_upload = app.commands.uploads.sas.consume_upload(
            data.registration_token,
            upload_type=UploadType.LAB,
            doctor_id=str(doctor.id),
            clerk_issuer=_clinical_upload_clerk_issuer(request),
            clerk_id=doctor.clerk_id,
        )
    except app.commands.uploads.sas.ClinicalUploadValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None

    try:
        existing_panel = LabPanel.get(
            doctor_id=doctor.id,
            azure_file_name=registered_upload.blob_key,
        )
        if existing_panel is not None:
            if existing_panel.patient_id != patient.id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="The upload is already registered.",
                )
            panel = existing_panel
            results = cast(
                list[LabResult],
                list(LabResult.where(LabResult.lab_panel_id == panel.id).all()),
            )
            if panel.status == LabPanelStatus.pending:
                extract_labs_job.queue(panel.id)
        else:
            panel = LabPanel(
                doctor_id=doctor.id,
                patient_id=patient.id,
                source=LabPanelSource.upload,
                status=LabPanelStatus.pending,
                azure_file_name=registered_upload.blob_key,
                collected_on=collected,
            ).save()
            results = []
            extract_labs_job.queue(panel.id)
    except Exception:
        try:
            app.commands.uploads.sas.release_upload_claim(
                data.registration_token,
                registered_upload.claim_token,
            )
        except Exception:
            log.warning(
                "clinical upload claim release failed",
                event_code="clinical_upload_claim_release_failed",
                upload_type=UploadType.LAB.value,
            )
        raise

    try:
        completed = app.commands.uploads.sas.complete_upload(
            data.registration_token,
            registered_upload.claim_token,
        )
    except Exception:
        completed = False
    if not completed:
        log.warning(
            "clinical upload receipt completion deferred",
            event_code="clinical_upload_receipt_completion_deferred",
            upload_type=UploadType.LAB.value,
        )

    return _lab_panel_data(panel, results)


@internal_api_app.delete(
    "/lab-panels/{lab_panel_id}",
    name="lab_panel_delete",
    dependencies=[Depends(_require_reference_labs)],
    status_code=status.HTTP_204_NO_CONTENT,
)
def lab_panel_delete(request: Request, lab_panel_id: Annotated[str, Path()]) -> None:
    doctor: Doctor = request.state.doctor
    if not reference_toolkit_enabled_for(doctor.email):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    panel = LabPanel.get(id=lab_panel_id, doctor_id=doctor.id)
    if panel is None or panel.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    # soft delete (the mixin's soft_delete() is an unimplemented stub): set the
    # tombstone and save. Leaves child LabResult rows intact; the list query
    # filters on deleted_at.
    panel.deleted_at = datetime.now(timezone.utc)
    panel.save()


def _effective_range(
    doctor_id, biomarker: str
) -> tuple[lab_ranges_service.RangeSpec | None, LabRangeSet | None]:
    "provider override if present, else platform default"
    override = LabRangeSet.get(doctor_id=doctor_id, biomarker=biomarker)
    if override is not None:
        spec = lab_ranges_service.RangeSpec(
            unit=override.unit or (default_unit(biomarker) or ""),
            standard_low=override.standard_low,
            standard_high=override.standard_high,
            optimal_low=override.optimal_low,
            optimal_high=override.optimal_high,
        )
        return spec, override
    return lab_ranges_service.default_range(biomarker), None


class LabEvaluationEntry(BaseModel, extra="forbid"):
    biomarker: str
    display_name: str
    value: float
    unit: str | None
    collected_on: str | None
    classification: str
    standard_low: float | None
    standard_high: float | None
    optimal_low: float | None
    optimal_high: float | None
    source_url: str | None


class LabEvaluationPanel(BaseModel, extra="forbid"):
    entries: list[LabEvaluationEntry]


@internal_api_app.get(
    "/patients/{patient_id}/lab-evaluations",
    name="lab_evaluations",
    dependencies=[Depends(_require_reference_labs)],
)
def lab_evaluations(
    request: Request, patient_id: Annotated[str, Path()]
) -> LabEvaluationPanel:
    "latest value per biomarker, classified against the effective dual range"
    doctor: Doctor = request.state.doctor
    patient = _reference_patient_or_404(doctor, patient_id)

    # most recent result per biomarker: walk panels newest-first (by specimen
    # date when known, else by row creation), keep the first seen per marker
    panels = cast(
        list[LabPanel],
        list(
            LabPanel.where(
                (LabPanel.doctor_id == doctor.id)
                & (LabPanel.patient_id == patient.id)
                & cast(Any, LabPanel.deleted_at).is_(None)
            )
            .order_by(
                cast(Any, LabPanel.collected_on).desc().nullslast(),
                cast(Any, LabPanel.created_at).desc(),
            )
            .all()
        ),
    )

    seen: set[str] = set()
    entries: list[LabEvaluationEntry] = []
    for panel in panels:
        results = cast(
            list[LabResult],
            list(LabResult.where(LabResult.lab_panel_id == panel.id).all()),
        )
        for result in results:
            if result.biomarker in seen:
                continue
            seen.add(result.biomarker)

            spec, override = _effective_range(doctor.id, result.biomarker)
            classification, display_range = lab_ranges_service.evaluate(
                result.value,
                spec,
                result_unit=result.unit,
                biomarker_key=result.biomarker,
            )
            # UI treats unknown labels as no_range for styling, but still shows
            # standard/optimal bounds unless classification is exactly no_range.
            # Map unit_mismatch → no_range so a mismatched unit never paints
            # "optimal" or shows bounds in the wrong unit.
            if classification == lab_ranges_service.UNIT_MISMATCH:
                classification = lab_ranges_service.NO_RANGE

            entries.append(
                LabEvaluationEntry(
                    biomarker=result.biomarker,
                    display_name=biomarker_display_name(result.biomarker),
                    value=result.value,
                    unit=result.unit,
                    collected_on=(
                        panel.collected_on.isoformat() if panel.collected_on else None
                    ),
                    classification=classification,
                    standard_low=display_range.standard_low if display_range else None,
                    standard_high=display_range.standard_high
                    if display_range
                    else None,
                    optimal_low=display_range.optimal_low if display_range else None,
                    optimal_high=display_range.optimal_high if display_range else None,
                    source_url=override.source_url if override else None,
                )
            )

    return LabEvaluationPanel(entries=entries)


class LabRangeData(BaseModel, extra="forbid"):
    biomarker: str
    display_name: str
    unit: str | None
    standard_low: float | None
    standard_high: float | None
    optimal_low: float | None
    optimal_high: float | None
    source_url: str | None
    is_override: bool


def _lab_range_data(biomarker: str, doctor_id) -> LabRangeData:
    spec, override = _effective_range(doctor_id, biomarker)
    return LabRangeData(
        biomarker=biomarker,
        display_name=biomarker_display_name(biomarker),
        unit=(override.unit if override else None) or default_unit(biomarker),
        standard_low=spec.standard_low if spec else None,
        standard_high=spec.standard_high if spec else None,
        optimal_low=spec.optimal_low if spec else None,
        optimal_high=spec.optimal_high if spec else None,
        source_url=override.source_url if override else None,
        is_override=override is not None,
    )


@internal_api_app.get(
    "/lab-ranges",
    name="lab_range_list",
    dependencies=[Depends(_require_reference_labs)],
)
def lab_range_list(request: Request) -> list[LabRangeData]:
    "effective ranges (defaults merged with this doctor's overrides) for all biomarkers"
    doctor: Doctor = request.state.doctor
    if not reference_toolkit_enabled_for(doctor.email):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return [_lab_range_data(key, doctor.id) for key in BIOMARKERS_BY_KEY]


class UpdateLabRange(BaseModel, extra="forbid"):
    unit: str | None = Field(default=None, max_length=40)
    standard_low: float | None = None
    standard_high: float | None = None
    optimal_low: float | None = None
    optimal_high: float | None = None
    source_url: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _bounds_must_be_coherent(self):
        """Reject range sets that would silently mislabel every result.

        classify() treats a value as out of range when it is below `low` OR
        above `high`. If a provider transposes two numbers so that low > high,
        both tests pass for every value and *every* lab that provider views is
        flagged abnormal — with no error anywhere to explain it.
        """

        for label, low, high in (
            ("standard", self.standard_low, self.standard_high),
            ("optimal", self.optimal_low, self.optimal_high),
        ):
            if low is not None and high is not None and low > high:
                raise ValueError(
                    f"{label}_low must be less than or equal to {label}_high"
                )

        for name, value in (
            ("standard_low", self.standard_low),
            ("standard_high", self.standard_high),
            ("optimal_low", self.optimal_low),
            ("optimal_high", self.optimal_high),
        ):
            if value is not None and value < 0:
                raise ValueError(f"{name} cannot be negative")

        return self


@internal_api_app.put(
    "/lab-ranges/{biomarker}",
    name="lab_range_upsert",
    dependencies=[Depends(_require_reference_labs)],
)
def lab_range_upsert(
    request: Request, biomarker: Annotated[str, Path()], data: UpdateLabRange
) -> LabRangeData:
    doctor: Doctor = request.state.doctor
    if not reference_toolkit_enabled_for(doctor.email):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    if biomarker not in BIOMARKERS_BY_KEY:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    row = LabRangeSet.find_or_initialize_by(doctor_id=doctor.id, biomarker=biomarker)
    row.unit = data.unit
    row.standard_low = data.standard_low
    row.standard_high = data.standard_high
    row.optimal_low = data.optimal_low
    row.optimal_high = data.optimal_high
    row.source_url = data.source_url
    row.save()

    return _lab_range_data(biomarker, doctor.id)


@internal_api_app.delete(
    "/lab-ranges/{biomarker}",
    name="lab_range_reset",
    dependencies=[Depends(_require_reference_labs)],
    status_code=status.HTTP_204_NO_CONTENT,
)
def lab_range_reset(request: Request, biomarker: Annotated[str, Path()]) -> None:
    "remove the provider override, reverting to the platform default"
    doctor: Doctor = request.state.doctor
    if not reference_toolkit_enabled_for(doctor.email):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    row = LabRangeSet.get(doctor_id=doctor.id, biomarker=biomarker)
    if row is not None:
        row.delete()
