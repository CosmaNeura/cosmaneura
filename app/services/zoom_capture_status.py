"""Project signed Recall terminal events onto an already-bound Zoom capture.

This projection never authorizes, starts, resumes, or retries recording. The
capture_started fence survives every event, including a permission denial.
"""

import json
import re
from datetime import UTC, datetime
from typing import Literal, cast

from redis.exceptions import RedisError

from app import log
from app.configuration.redis import get_redis
from app.configuration.zoom import ZOOM_DURABLE_CAPTURE_BINDINGS_ENABLED
from app.services import zoom_capture_bindings
from app.services.external_webhook_inbox import (
    PermanentWebhookError,
    RetryableWebhookError,
    provider_log_ref,
)
from app.services.zoom_capture_bindings import POSITIVE_CONSENT_STATUSES

CaptureStatus = Literal["permission_denied", "ended", "failed"]
_TERMINAL_EVENTS = frozenset(
    {"bot.recording_permission_denied", "bot.call_ended", "bot.done", "bot.fatal"}
)
_POSITIVE_CONSENT_EVENTS = frozenset(
    {"bot.recording_permission_allowed", "bot.in_call_recording"}
)
EVENTS = _TERMINAL_EVENTS | _POSITIVE_CONSENT_EVENTS
_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_TRANSIENT_DENIAL = "zoom_local_recording_request_disabled"

_PROJECT = """
if redis.call('GET', KEYS[1]) ~= ARGV[1]
 or redis.call('GET', KEYS[2]) ~= ARGV[2]
 or redis.call('GET', KEYS[3]) ~= ARGV[3]
 or redis.call('GET', KEYS[4]) ~= ARGV[4] then return 0 end
local previous = redis.call('GET', KEYS[6])
local value = cjson.decode(ARGV[5])
if previous then
 local old = cjson.decode(previous)
 -- Genuine denial stays sticky against later done/ended. Failure beats ended.
 -- Late denial must not overwrite a completed outcome.
 if old.status == 'permission_denied' then value.status = old.status
 elseif old.status == 'failed' and value.status == 'ended' then
  value.status = old.status
 elseif (old.status == 'ended' or old.status == 'failed')
  and value.status == 'permission_denied' then
  value.status = old.status
 end
 if old.updated_at > value.updated_at then value.updated_at = old.updated_at end
end
redis.call('DEL', KEYS[5])
redis.call('SET', KEYS[6], cjson.encode(value), 'EX', 86400)
return 1
"""

# Positive consent clears provisional denial only when incoming updated_at is
# strictly newer; never touches recording_active. Fail closed on missing stamps.
_CLEAR_PROVISIONAL = """
if redis.call('GET', KEYS[1]) ~= ARGV[1]
 or redis.call('GET', KEYS[2]) ~= ARGV[2]
 or redis.call('GET', KEYS[3]) ~= ARGV[3]
 or redis.call('GET', KEYS[4]) ~= ARGV[4] then return 0 end
local previous = redis.call('GET', KEYS[5])
if not previous then return 0 end
local old = cjson.decode(previous)
if old.status ~= 'permission_denied' then return 0 end
local incoming = ARGV[5]
if type(old.updated_at) ~= 'string' or type(incoming) ~= 'string'
 or incoming == '' or old.updated_at == ''
 or old.updated_at >= incoming then return 0 end
redis.call('DEL', KEYS[5])
return 1
"""


def handle_bot_terminal(payload: dict) -> None:
    """Accept only the documented signed bot status DTO and our own binding."""
    event = payload.get("event")
    data = payload.get("data")
    detail = data.get("data") if isinstance(data, dict) else None
    bot = data.get("bot") if isinstance(data, dict) else None
    bot_id = bot.get("id") if isinstance(bot, dict) else None
    if (
        not isinstance(event, str)
        or event not in EVENTS
        or not isinstance(detail, dict)
        or detail.get("code") != event.removeprefix("bot.")
        or not isinstance(bot_id, str)
        or not _IDENTIFIER.fullmatch(bot_id)
    ):
        raise PermanentWebhookError()
    try:
        updated = datetime.fromisoformat(detail["updated_at"].replace("Z", "+00:00"))
        if updated.tzinfo is None:
            raise ValueError("timezone_required")
        updated_at = updated.astimezone(UTC).isoformat(timespec="microseconds")
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
        raise PermanentWebhookError() from exc

    if event in _POSITIVE_CONSENT_EVENTS:
        status = event.removeprefix("bot.")
        assert status in POSITIVE_CONSENT_STATUSES
        _project_positive_consent(bot_id, status, updated.astimezone(UTC), updated_at)
        return

    if event == "bot.recording_permission_denied":
        if detail.get("sub_code") == _TRANSIENT_DENIAL:
            return
        status = "permission_denied"
    else:
        status = "failed" if event == "bot.fatal" else "ended"

    if ZOOM_DURABLE_CAPTURE_BINDINGS_ENABLED:
        if not zoom_capture_bindings.project_terminal(
            bot_id, status, updated.astimezone(UTC)
        ):
            raise RetryableWebhookError("bot_capture_binding_unavailable")
        log.info(
            "recall terminal capture event durably projected",
            bot_ref=provider_log_ref(bot_id),
            capture_status=status,
        )
        return

    _project_redis_terminal(bot_id, status, updated_at)


def _project_positive_consent(
    bot_id: str, status: str, updated: datetime, updated_at: str
) -> None:
    """Clear provisional denial only; never invent a terminal outcome."""
    if ZOOM_DURABLE_CAPTURE_BINDINGS_ENABLED:
        if not zoom_capture_bindings.project_terminal(bot_id, status, updated):
            raise RetryableWebhookError("bot_capture_binding_unavailable")
        log.info(
            "recall positive consent projected",
            bot_ref=provider_log_ref(bot_id),
            capture_status=status,
        )
        return

    redis = get_redis()
    binding_key = f"recall:bot:{bot_id}:zoom_capture"
    raw = cast(str | bytes | None, redis.get(binding_key))
    if not raw:
        raise RetryableWebhookError("bot_capture_binding_unavailable")
    try:
        binding = json.loads(raw)
        if (
            not isinstance(binding, dict)
            or set(binding) != {"meeting_id", "doctor_id", "occurrence"}
            or not all(
                isinstance(value, str) and _IDENTIFIER.fullmatch(value)
                for value in binding.values()
            )
        ):
            raise ValueError("invalid_binding")
    except (TypeError, ValueError) as exc:
        raise PermanentWebhookError() from exc
    prefix = f"recall:meeting:{binding['meeting_id']}"
    cleared = redis.eval(
        _CLEAR_PROVISIONAL,
        5,
        binding_key,
        prefix + ":occurrence_digest",
        prefix + ":doctor_id",
        prefix + ":bot_id",
        prefix + ":capture_terminal",
        cast(str, raw),
        binding["occurrence"],
        binding["doctor_id"],
        bot_id,
        updated_at,
    )
    log.info(
        "recall positive consent cleared provisional denial"
        if cleared
        else "recall positive consent ignored",
        bot_ref=provider_log_ref(bot_id),
        capture_status=status,
        updated_at=updated_at,
    )


def _project_redis_terminal(bot_id: str, status: str, updated_at: str) -> None:
    redis = get_redis()
    binding_key = f"recall:bot:{bot_id}:zoom_capture"
    raw = cast(str | bytes | None, redis.get(binding_key))
    if not raw:
        # A callback can precede Create Bot's response/publication. Never infer
        # the doctor, meeting or occurrence from provider-supplied metadata.
        raise RetryableWebhookError("bot_capture_binding_unavailable")
    try:
        binding = json.loads(raw)
        if (
            not isinstance(binding, dict)
            or set(binding) != {"meeting_id", "doctor_id", "occurrence"}
            or not all(
                isinstance(value, str) and _IDENTIFIER.fullmatch(value)
                for value in binding.values()
            )
        ):
            raise ValueError("invalid_binding")
    except (TypeError, ValueError) as exc:
        raise PermanentWebhookError() from exc
    prefix = f"recall:meeting:{binding['meeting_id']}"
    result = {
        "doctor_id": binding["doctor_id"],
        "occurrence": binding["occurrence"],
        "status": status,
        "updated_at": updated_at,
    }
    projected = redis.eval(
        _PROJECT,
        6,
        binding_key,
        prefix + ":occurrence_digest",
        prefix + ":doctor_id",
        prefix + ":bot_id",
        prefix + ":recording_active",
        prefix + ":capture_terminal",
        cast(str, raw),
        binding["occurrence"],
        binding["doctor_id"],
        bot_id,
        json.dumps(result),
    )
    log.info(
        "recall terminal capture event projected"
        if projected
        else "recall terminal capture event stale",
        bot_ref=provider_log_ref(bot_id),
        capture_status=status,
    )


def for_meeting(meeting) -> CaptureStatus | None:
    """Read only a result matching the schedule row's consumed authorization."""
    if not meeting.capture_authorization_consumed_at:
        return None
    if ZOOM_DURABLE_CAPTURE_BINDINGS_ENABLED:
        return cast(
            CaptureStatus | None, zoom_capture_bindings.terminal_for_meeting(meeting)
        )
    try:
        raw = cast(
            str | bytes | None,
            get_redis().get(
                f"recall:meeting:{meeting.zoom_meeting_id}:capture_terminal"
            ),
        )
        value = json.loads(raw) if raw else {}
        if (
            value.get("doctor_id") == str(meeting.doctor_id)
            and value.get("occurrence")
            == meeting.capture_authorization_occurrence_digest
            and value.get("status") in {"permission_denied", "ended", "failed"}
        ):
            return value["status"]
    except (RedisError, ValueError, TypeError, AttributeError):
        log.warning("zoom capture status unavailable")
    return None
