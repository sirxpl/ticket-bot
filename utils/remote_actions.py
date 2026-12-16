"""Allowlisted MongoDB request queue between the Render dashboard and Pi bot.

The web process may enqueue only explicitly supported operations. The bot process
claims jobs with an expiring lease and completes them; arbitrary function names
or executable code are never accepted from the database.
"""
import datetime
import hashlib
import json
import re
import uuid

from pymongo import ReturnDocument

from utils.service_runtime import get_service_role, get_shared_db

COLLECTION_NAME = "bot_remote_actions"
MAX_ATTEMPTS = 5
DEFAULT_LEASE_SECONDS = 45
MAX_RESULT_BYTES = 256_000
# Read-only lookups that a web request waits a few seconds for. If the Pi was
# offline when they were queued, nobody is waiting any more once it returns, so
# they are expired instead of replayed (replaying a backlog delayed fresh lookups).
EPHEMERAL_ACTIONS = ("get_member_roles", "get_guild_metadata")
EPHEMERAL_MAX_AGE_SECONDS = 60
_SNOWFLAKE = re.compile(r"^[0-9]{17,20}$")
_APPLICATION_ID = re.compile(r"^[a-f0-9]{32}$")

# The worker must implement every action in this list explicitly. Unknown
# operations are rejected at enqueue time and must never be dynamically loaded.
_ACTIONS = {
    "get_member_roles",
    "get_guild_metadata",
    "publish_trial_schedule",
    "publish_ticket_panel",
    "process_application_notice",
    "sync_native_pin_permissions",
    "deliver_points_log",
}


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _snowflake(value, field):
    value = str(value or "").strip()
    if not _SNOWFLAKE.fullmatch(value):
        raise ValueError(f"{field} must be a valid Discord ID.")
    return value


def _reject_unexpected_keys(payload, allowed, action):
    unexpected = set(payload) - set(allowed)
    if unexpected:
        names = ", ".join(sorted(str(key) for key in unexpected))
        raise ValueError(f"Unexpected field(s) for {action}: {names}.")


def validate_action(action, payload):
    """Return a normalized payload for a strictly allowlisted operation."""
    action = str(action or "").strip()
    if action not in _ACTIONS:
        raise ValueError("Unsupported remote action.")
    if not isinstance(payload, dict):
        raise ValueError("Remote action payload must be an object.")

    if action == "get_member_roles":
        _reject_unexpected_keys(payload, {"user_id"}, action)
        return {"user_id": _snowflake(payload.get("user_id"), "user_id")}

    if action == "get_guild_metadata":
        _reject_unexpected_keys(payload, set(), action)
        return {}

    if action == "publish_trial_schedule":
        _reject_unexpected_keys(payload, {"channel_id", "force"}, action)
        return {
            "channel_id": _snowflake(payload.get("channel_id"), "channel_id"),
            "force": bool(payload.get("force", True)),
        }

    if action == "publish_ticket_panel":
        _reject_unexpected_keys(payload, {"channel_id", "draft"}, action)
        channel_id = _snowflake(payload.get("channel_id"), "channel_id")
        draft = payload.get("draft")
        if not isinstance(draft, dict):
            raise ValueError("Panel draft must be an object.")
        encoded = json.dumps(draft, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 20_000:
            raise ValueError("Panel draft is too large.")
        return {"channel_id": channel_id, "draft": draft}

    if action == "process_application_notice":
        _reject_unexpected_keys(payload, {"application_id"}, action)
        application_id = str(payload.get("application_id") or "").strip().lower()
        if not _APPLICATION_ID.fullmatch(application_id):
            raise ValueError("application_id is invalid.")
        return {"application_id": application_id}

    if action == "sync_native_pin_permissions":
        _reject_unexpected_keys(payload, set(), action)
        return {}

    if action == "deliver_points_log":
        _reject_unexpected_keys(payload, {"guild_id", "operation", "details"}, action)
        guild_id = _snowflake(payload.get("guild_id"), "guild_id")
        operation = str(payload.get("operation") or "").strip()
        if operation not in {"manual_add", "manual_subtract", "manual_set", "settings_updated"}:
            raise ValueError("Unsupported Points log operation.")
        details = payload.get("details") or {}
        if not isinstance(details, dict):
            raise ValueError("Points log details must be an object.")
        encoded = json.dumps(details, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 8_000:
            raise ValueError("Points log details are too large.")
        return {"guild_id": guild_id, "operation": operation, "details": details}

    raise ValueError("Unsupported remote action.")


def enqueue_remote_action(action, payload, requested_by, idempotency_key=None):
    """Create an action request. Called only after the web route authorizes it."""
    if get_service_role() == "bot":
        raise RuntimeError("The bot worker cannot enqueue dashboard actions.")
    requested_by = _snowflake(requested_by, "requested_by")
    clean_payload = validate_action(action, payload)
    now = _now()
    key = str(idempotency_key or "").strip()[:160] or None
    job_id = (
        "job_" + hashlib.sha256(key.encode("utf-8")).hexdigest()
        if key else uuid.uuid4().hex
    )
    document = {
        "_id": job_id,
        "action": action,
        "payload": clean_payload,
        "requested_by": requested_by,
        "status": "pending",
        "attempts": 0,
        "created_at": now,
        "updated_at": now,
        "available_at": now,
        "claimed_by": None,
        "lease_expires_at": None,
        "result": None,
        "error": None,
        "idempotency_key": key,
    }
    collection = get_shared_db()[COLLECTION_NAME]
    def existing_or_conflict():
        existing = collection.find_one({"_id": job_id})
        if not existing:
            return None
        if (
            existing.get("action") != action
            or existing.get("payload") != clean_payload
            or existing.get("requested_by") != requested_by
        ):
            raise ValueError("This idempotency key was already used for a different request.")
        return existing

    if key:
        existing = existing_or_conflict()
        if existing:
            return existing
    try:
        collection.insert_one(document)
        return document
    except Exception:
        if key:
            existing = existing_or_conflict()
            if existing:
                return existing
        raise


def claim_remote_action(worker_id, lease_seconds=DEFAULT_LEASE_SECONDS):
    """Atomically claim one pending or expired job. Only the bot role may call."""
    if get_service_role() == "web":
        raise RuntimeError("The web service cannot claim Discord actions.")
    worker_id = str(worker_id or "").strip()[:100]
    if not worker_id:
        raise ValueError("worker_id is required.")
    if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or not 5 <= lease_seconds <= 300:
        raise ValueError("lease_seconds must be between 5 and 300.")
    now = _now()
    collection = get_shared_db()[COLLECTION_NAME]

    # A worker may crash during its final permitted attempt. Such a job is
    # no longer claimable, so explicitly close it once its lease expires
    # instead of leaving it stuck in "processing" forever.
    collection.update_many(
        {
            "status": "processing",
            "attempts": {"$gte": MAX_ATTEMPTS},
            "lease_expires_at": {"$lte": now},
        },
        {"$set": {
            "status": "failed",
            "error": "Worker lease expired after the maximum number of attempts.",
            "updated_at": now,
            "failed_at": now,
            "claimed_by": None,
            "lease_expires_at": None,
        }},
    )

    # Drop stale dashboard lookups so a backlog built up while the bot was off
    # can never sit in front of the lookups the dashboard is waiting on now.
    stale_before = now - datetime.timedelta(seconds=EPHEMERAL_MAX_AGE_SECONDS)
    collection.update_many(
        {
            "action": {"$in": list(EPHEMERAL_ACTIONS)},
            "created_at": {"$lt": stale_before},
            "$or": [
                {"status": "pending"},
                {"status": "processing", "lease_expires_at": {"$lte": now}},
            ],
        },
        {"$set": {
            "status": "failed",
            "error": "Expired before a worker was available.",
            "updated_at": now,
            "failed_at": now,
            "claimed_by": None,
            "lease_expires_at": None,
        }},
    )

    return collection.find_one_and_update(
        {
            "attempts": {"$lt": MAX_ATTEMPTS},
            "$or": [
                {"status": "pending", "available_at": {"$lte": now}},
                {"status": "processing", "lease_expires_at": {"$lte": now}},
            ],
        },
        {
            "$set": {
                "status": "processing",
                "claimed_by": worker_id,
                "lease_expires_at": now + datetime.timedelta(seconds=lease_seconds),
                "updated_at": now,
            },
            "$inc": {"attempts": 1},
        },
        sort=[("created_at", 1)],
        return_document=ReturnDocument.AFTER,
    )


def renew_remote_action_lease(job_id, worker_id, lease_seconds=DEFAULT_LEASE_SECONDS):
    """Extend an active lease only while the caller still owns it."""
    if get_service_role() == "web":
        raise RuntimeError("The web service cannot renew Discord action leases.")
    if (
        isinstance(lease_seconds, bool)
        or not isinstance(lease_seconds, int)
        or not 5 <= lease_seconds <= 300
    ):
        raise ValueError("lease_seconds must be between 5 and 300.")

    now = _now()
    updated = get_shared_db()[COLLECTION_NAME].update_one(
        {
            "_id": str(job_id),
            "status": "processing",
            "claimed_by": str(worker_id),
            "lease_expires_at": {"$gt": now},
        },
        {
            "$set": {
                "lease_expires_at": now + datetime.timedelta(seconds=lease_seconds),
                "updated_at": now,
            }
        },
    )
    return bool(updated.modified_count)


def complete_remote_action(job_id, worker_id, result=None):
    """Complete a job only when the caller still owns its current lease."""
    if get_service_role() == "web":
        raise RuntimeError("The web service cannot complete Discord actions.")
    encoded = json.dumps(result, ensure_ascii=False, default=str)
    if len(encoded.encode("utf-8")) > MAX_RESULT_BYTES:
        raise ValueError("Remote action result is too large.")
    now = _now()
    updated = get_shared_db()[COLLECTION_NAME].update_one(
        {"_id": str(job_id), "status": "processing", "claimed_by": str(worker_id), "lease_expires_at": {"$gt": now}},
        {"$set": {
            "status": "completed",
            "result": json.loads(encoded),
            "updated_at": now,
            "completed_at": now,
            "claimed_by": None,
            "lease_expires_at": None,
            "error": None,
        }},
    )
    return bool(updated.modified_count)


def fail_remote_action(job_id, worker_id, error, retry_delay_seconds=10):
    """Release a failed job only while the caller still owns an active lease."""
    if get_service_role() == "web":
        raise RuntimeError("The web service cannot fail Discord actions.")
    now = _now()
    collection = get_shared_db()[COLLECTION_NAME]
    owner_filter = {
        "_id": str(job_id),
        "status": "processing",
        "claimed_by": str(worker_id),
        "lease_expires_at": {"$gt": now},
    }
    message = str(error or "Remote action failed.")[:1000]

    # Separate atomic updates keep the attempt-limit decision race-safe without
    # relying on MongoDB update-pipeline support in the test database.
    exhausted = collection.update_one(
        {**owner_filter, "attempts": {"$gte": MAX_ATTEMPTS}},
        {"$set": {
            "status": "failed",
            "error": message,
            "updated_at": now,
            "failed_at": now,
            "claimed_by": None,
            "lease_expires_at": None,
        }},
    )
    if exhausted.modified_count:
        return True

    retry = collection.update_one(
        {**owner_filter, "attempts": {"$lt": MAX_ATTEMPTS}},
        {"$set": {
            "status": "pending",
            "error": message,
            "updated_at": now,
            "available_at": now + datetime.timedelta(
                seconds=max(1, min(int(retry_delay_seconds), 900))
            ),
            "claimed_by": None,
            "lease_expires_at": None,
        }},
    )
    return bool(retry.modified_count)


def get_remote_action(job_id, requested_by=None):
    """Read a job result; callers should scope by requester when user-facing."""
    query = {"_id": str(job_id)}
    if requested_by is not None:
        query["requested_by"] = _snowflake(requested_by, "requested_by")
    document = get_shared_db()[COLLECTION_NAME].find_one(query)
    if document:
        document.pop("_id", None)
    return document
