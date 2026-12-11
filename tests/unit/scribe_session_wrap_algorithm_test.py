"""Session-audio wrapping must be ML-KEM-1024, not RSA-OAEP-256.

Production capture publishes one wrapping key and accepts one wrapped data key.
Those contracts are sized and typed for a 3072-bit RSA modulus and an
RSA-OAEP-256 ciphertext (512 unpadded base64url characters, 384 bytes). A
later break of that RSA key would recover retained visit audio.

FIPS 203 Table 2 sizes the ML-KEM-1024 encapsulation key and ciphertext at
1568 bytes (k=4, du=11, dv=5: 384*k+32 and 32*(du*k+dv)). These tests are the
required wire contract for that parameter set. They fail while the live
protocol still accepts a classical RSA wrap.
"""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.services import scribe_capture_gateway as gateway
from app.services import scribe_capture_protocol as protocol
from app.services.scribe_capture_admission import AdmittedCaptureScope
from app.services.scribe_recording_window_contract import RecordingWindowBinding
from app.services.scribe_workflow import SessionCreate

# FIPS 203, ML-KEM-1024: ek length 384*k+32, ciphertext length 32*(du*k+dv).
_ML_KEM_K = 4
_ML_KEM_DU = 11
_ML_KEM_DV = 5
_ML_KEM_EK_BYTES = 384 * _ML_KEM_K + 32
_ML_KEM_CT_BYTES = 32 * (_ML_KEM_DU * _ML_KEM_K + _ML_KEM_DV)
_KEY_VERSION = "synthetic-session-wrap"
_PIN = Path(__file__).resolve().parents[2] / "infra" / "production_live_settings.tf"
_WRAP_ALGORITHM = "COSMANEURA_SCRIBE_AUDIO_WRAP_ALGORITHM"
_WRAP_KEY_ID = "COSMANEURA_SCRIBE_AUDIO_ENCRYPTION_KEY_ID"
_RETIRED_RSA_KEY_NAME = "session-audio-wrapping"


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _ml_kem_public_jwk() -> dict[str, object]:
    return {
        "kty": "ML-KEM",
        "alg": "ML-KEM-1024",
        "ek": _b64url(b"\x61" * _ML_KEM_EK_BYTES),
        "ext": True,
        "key_ops": ["wrapKey"],
    }


def _ml_kem_key() -> dict[str, object]:
    return {
        "key_version": _KEY_VERSION,
        "algorithm": "ML-KEM-1024",
        "public_jwk": _ml_kem_public_jwk(),
    }


def _ml_kem_wrapped_dek() -> str:
    return _b64url(b"\x62" * _ML_KEM_CT_BYTES)


def _rsa_key() -> dict[str, object]:
    return {
        "key_version": _KEY_VERSION,
        "algorithm": "RSA-OAEP-256",
        "public_jwk": {
            "kty": "RSA",
            "n": "a" * 512,
            "e": "AQAB",
            "alg": "RSA-OAEP-256",
            "ext": True,
            "key_ops": ["wrapKey"],
        },
    }


def _rsa_wrapped_dek() -> str:
    return "b" * 512


class _Receipt:
    def __init__(self, payload: dict[str, object]) -> None:
        self._payload = payload

    def model_dump(self, **_kwargs: object) -> dict[str, object]:
        return self._payload


def _scope() -> AdmittedCaptureScope:
    return AdmittedCaptureScope(
        operation_ref="synthetic-admission",
        tenant_id=uuid4(),
        session_id=uuid4(),
        session_request=SessionCreate(
            appointment_id="appointment-synthetic",
            practitioner_id="doctor-synthetic",
            patient_id="patient-synthetic",
            consent_record_id=uuid4(),
            modality="in_person",
        ),
    )


def _bind_operation(wrapped_dek: str) -> dict[str, object]:
    return {
        "kind": "bind_key",
        "payload": {"key_version": _KEY_VERSION, "wrapped_dek": wrapped_dek},
    }


def _window_operation(wrapped_dek: str) -> dict[str, object]:
    return {
        "kind": "prepare_recording_window",
        "payload": {
            "schema_version": "1.0",
            "binding": {"key_version": _KEY_VERSION, "wrapped_dek": wrapped_dek},
            "bind_idempotency_key": "bind-window-key",
            "lease_idempotency_key": "lease-window-key",
            "reserve_idempotency_key": "reserve-window-key",
            "channel": "microphone",
            "reservation_count": 1,
        },
    }


def _hcl_string(source: str, name: str) -> str:
    match = re.search(
        rf'(?m)^\s*{re.escape(name)}\s*=\s*"((?:\\.|[^"\\])*)"',
        source,
    )
    assert match is not None, name
    return json.loads(f'"{match.group(1)}"')


def _pinned_wrap_environments() -> list[dict[str, str]]:
    source = _PIN.read_text(encoding="utf-8")
    assert re.search(
        r"production_live_scribe_native_production_rollout\s*=\s*\{"
        r"[^}]*capture_enabled\s*=\s*true",
        source,
        flags=re.S,
    )
    environments = []
    for name in (
        "api_configuration_json",
        "speech_configuration_json",
        "translation_configuration_json",
    ):
        environment = json.loads(_hcl_string(source, name))["environment"]
        assert _WRAP_KEY_ID in environment
        environments.append(environment)
    assert environments[0]["COSMANEURA_SCRIBE_CAPTURE_PROTOCOL_ENABLED"] == "true"
    assert environments[0]["COSMANEURA_SCRIBE_STORAGE_CONTAINER_NAME"] == "audio"
    return environments


def _key_name(key_id: str) -> str:
    marker = "/keys/"
    assert marker in key_id
    return key_id.split(marker, 1)[1].split("/", 1)[0]


def test_published_session_key_is_ml_kem_1024() -> None:
    """The encryption-key read, its JSON parser, and both preparation receipts."""
    parsed = protocol.EncryptionKey.model_validate(_ml_kem_key())
    assert parsed.algorithm == "ML-KEM-1024"
    assert parsed.public_jwk.kty == "ML-KEM"
    assert parsed.public_jwk.alg == "ML-KEM-1024"
    assert (
        protocol.EncryptionKey.model_validate_json(json.dumps(_ml_kem_key())) == parsed
    )

    published = gateway.validate_receipt(
        protocol.ReadOperation(kind="encryption_key"),
        _Receipt(_ml_kem_key()),
        _scope(),
        upload_origins=(),
    )
    assert published == parsed

    scope = _scope()
    preparation = protocol.NativeRecordingPreparation.model_validate(
        {
            "context": {
                "workspace_id": str(uuid4()),
                "tenant_id": str(scope.tenant_id),
                "session_id": str(scope.session_id),
                "status": "capturing",
            },
            "encryption_key": _ml_kem_key(),
        }
    )
    assert preparation.encryption_key == parsed

    with pytest.raises(ValidationError) as caught:
        protocol.PreparationMetadata.model_validate(
            {
                "review": {},
                "encryption_key": _ml_kem_key(),
                "capabilities": {},
            }
        )
    assert not any(
        error["loc"][:1] == ("encryption_key",) for error in caught.value.errors()
    )


def test_rsa_oaep_256_session_key_is_not_published() -> None:
    with pytest.raises(ValidationError):
        protocol.EncryptionKey.model_validate(_rsa_key())
    with pytest.raises(gateway.CaptureReceiptInvalid):
        gateway.validate_receipt(
            protocol.ReadOperation(kind="encryption_key"),
            _Receipt(_rsa_key()),
            _scope(),
            upload_origins=(),
        )


def test_bind_and_recording_window_accept_ml_kem_encapsulation() -> None:
    wrapped = _ml_kem_wrapped_dek()
    payload = protocol.KeyPayload.model_validate(
        {"key_version": _KEY_VERSION, "wrapped_dek": wrapped}
    )
    binding = RecordingWindowBinding.model_validate(
        {"key_version": _KEY_VERSION, "wrapped_dek": wrapped}
    )
    # The recording-window receiver rebuilds the bind payload from this binding.
    assert protocol.KeyPayload.model_validate(binding.model_dump()) == payload
    assert protocol.OPERATION_ADAPTER.validate_python(
        _bind_operation(wrapped)
    ).payload == (payload)
    window = protocol.OPERATION_ADAPTER.validate_python(_window_operation(wrapped))
    assert window.payload.binding.wrapped_dek == wrapped


def test_rsa_oaep_256_wrapped_data_key_is_rejected() -> None:
    wrapped = _rsa_wrapped_dek()
    with pytest.raises(ValidationError):
        protocol.KeyPayload.model_validate(
            {"key_version": _KEY_VERSION, "wrapped_dek": wrapped}
        )
    with pytest.raises(ValidationError):
        RecordingWindowBinding.model_validate(
            {"key_version": _KEY_VERSION, "wrapped_dek": wrapped}
        )
    with pytest.raises(ValidationError):
        protocol.OPERATION_ADAPTER.validate_python(_bind_operation(wrapped))
    with pytest.raises(ValidationError):
        protocol.OPERATION_ADAPTER.validate_python(_window_operation(wrapped))


def test_production_pin_wraps_session_audio_with_ml_kem_1024() -> None:
    for environment in _pinned_wrap_environments():
        assert environment[_WRAP_ALGORITHM] == "ML-KEM-1024"
        assert _key_name(environment[_WRAP_KEY_ID]) != _RETIRED_RSA_KEY_NAME
