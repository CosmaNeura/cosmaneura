"""Tests for the single-use OBF callback that Recall hits when a bot joins."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from typing import cast

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from redis.exceptions import ResponseError

from app.configuration.redis import get_redis
from app.routes.recall_callbacks import obf_token_redis_key

from app.models.doctor_video_integration import (
    DoctorVideoIntegration,
    VideoProvider,
)

from tests.factories import DoctorFactory, save_practice_member
from tests.routes.utils import provision_practice_in_force


@pytest.fixture
def fresh_redis():
    """Each test gets a clean slate for the obf_url_token namespace."""
    redis = get_redis()

    def _drop_token_keys() -> None:
        keys = cast(list, redis.keys("recall:obf_url_token:*") or [])
        for k in keys:
            redis.delete(k)

    _drop_token_keys()
    yield redis
    _drop_token_keys()


@pytest.fixture
def doctor_with_zoom():
    doctor = DoctorFactory.build().save()
    provision_practice_in_force(doctor)
    DoctorVideoIntegration(
        doctor_id=doctor.id,
        provider=VideoProvider.zoom,
        provider_user_id="zoom-user-123",
        access_token="tok",
        refresh_token="rtok",
        token_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    ).save()
    return doctor


def test_returns_plain_text_obf_for_valid_token(
    client: TestClient,
    fresh_redis,
    doctor_with_zoom,
) -> None:
    token = "test-token-abc"
    fresh_redis.set(
        obf_token_redis_key(token),
        json.dumps([str(doctor_with_zoom.id), "fresh-obf-value"]),
    )

    response = client.get(f"/external/v1/recall/obf/{token}")

    assert response.status_code == status.HTTP_200_OK
    # Recall's contract: plain-text body holding the raw OBF.
    assert response.headers["content-type"].startswith("text/plain")
    assert response.text == "fresh-obf-value"
    assert fresh_redis.get(obf_token_redis_key(token)) is None

    replay = client.get(f"/external/v1/recall/obf/{token}")
    assert replay.status_code == status.HTTP_404_NOT_FOUND


def test_unknown_token_returns_404(client: TestClient, fresh_redis) -> None:
    response = client.get("/external/v1/recall/obf/no-such-token")
    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize("expired", [True, False], ids=["expired-obf", "legacy-zak"])
def test_unusable_callback_bearer_returns_404(
    client: TestClient, fresh_redis, doctor_with_zoom, expired: bool
) -> None:
    bearer = "synthetic-callback-bearer"
    doctor_id = str(doctor_with_zoom.id)
    if expired:
        key = obf_token_redis_key(bearer)
        fresh_redis.set(key, json.dumps([doctor_id, "synthetic-obf"]))
        fresh_redis.pexpireat(key, 1)
    else:
        key = f"recall:zak_url_token:{bearer}"
        fresh_redis.set(key, doctor_id, ex=60)

    try:
        response = client.get(f"/external/v1/recall/obf/{bearer}")
        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "synthetic-obf" not in response.text
    finally:
        fresh_redis.delete(key)


def test_doctor_without_zoom_integration_returns_404(
    client: TestClient,
    fresh_redis,
) -> None:
    doctor = DoctorFactory.build().save()
    token = "token-no-integration"
    provision_practice_in_force(doctor)
    fresh_redis.set(
        obf_token_redis_key(token), json.dumps([str(doctor.id), "mock-obf"])
    )

    response = client.get(f"/external/v1/recall/obf/{token}")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert fresh_redis.get(obf_token_redis_key(token)) is None


def test_revoked_doctor_access_does_not_receive_obf(
    client: TestClient,
    fresh_redis,
    doctor_with_zoom,
) -> None:
    from app.models.practice import PracticeMember

    member = PracticeMember.get(doctor_id=doctor_with_zoom.id)
    assert member is not None
    member.access_revoked_at = datetime.now(timezone.utc)
    member.access_revoked_by_ref = "test-suite"
    member.access_revocation_reason = "Test offboarding"
    member.access_records_retain_until = datetime.now(timezone.utc) + timedelta(
        days=365 * 8
    )
    save_practice_member(member)

    token = "token-revoked-doctor"
    fresh_redis.set(
        obf_token_redis_key(token),
        json.dumps([str(doctor_with_zoom.id), "mock-obf"]),
    )

    response = client.get(f"/external/v1/recall/obf/{token}")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert fresh_redis.get(obf_token_redis_key(token)) is None


def test_atomic_consume_falls_back_to_lua_for_legacy_redis() -> None:
    from app.routes import recall_callbacks

    class LegacyRedis:
        def __init__(self) -> None:
            self.eval_args = None

        def getdel(self, key: str):
            raise ResponseError("unknown command")

        def eval(self, script: str, key_count: int, key: str):
            self.eval_args = (script, key_count, key)
            return b"doctor-internal-id"

    redis = LegacyRedis()
    result = recall_callbacks._consume_obf_token(redis, "opaque-bearer")

    assert result == b"doctor-internal-id"
    assert redis.eval_args == (
        recall_callbacks._ATOMIC_GET_DELETE,
        1,
        obf_token_redis_key("opaque-bearer"),
    )


def test_atomic_consume_has_one_concurrent_winner(fresh_redis) -> None:
    from app.routes import recall_callbacks

    token = "concurrent-opaque-bearer"
    key = obf_token_redis_key(token)
    fresh_redis.set(key, "doctor-internal-id")
    barrier = Barrier(2)

    def consume() -> bytes | str | None:
        barrier.wait()
        return recall_callbacks._consume_obf_token(get_redis(), token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: consume(), range(2)))

    assert sum(result is not None for result in results) == 1
    assert fresh_redis.get(key) is None
