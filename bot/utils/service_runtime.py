"""Shared runtime state for the split Render-web / Raspberry-Pi-bot deployment.

The heartbeat is intentionally stored separately from status_history: only the
bot process publishes it, while the web process reads it. A stale heartbeat is
always treated as offline.
"""
import datetime
import os

from utils.db import get_db

HEARTBEAT_ID = "ticket_bot"
DEFAULT_HEARTBEAT_MAX_AGE_SECONDS = 120
_ALLOWED_HEARTBEAT_FIELDS = {
    "online",
    "latency_ms",
    "ready_since",
    "uptime_seconds",
    "guild_count",
    "guild_id",
    "sleeping",
    "api_blocked",
    "api_block_until",
    "state",
    "last_error",
}


def get_service_role():
    """Return the configured process role; local development remains combined."""
    role = (os.getenv("SERVICE_ROLE") or "all").strip().lower()
    if role not in {"all", "web", "bot"}:
        raise ValueError("SERVICE_ROLE must be one of: all, web, bot")
    return role


def serves_web():
    return get_service_role() in {"all", "web"}


def runs_bot():
    return get_service_role() in {"all", "bot"}


def get_shared_db():
    """Require Atlas for split services; never silently use local JSON as a bridge."""
    db = get_db()
    if db is None:
        raise RuntimeError(
            "MongoDB is required for split-service mode but is unavailable. "
            "Check MONGODB_URI and the database connection."
        )
    return db


def publish_bot_heartbeat(snapshot):
    """Publish the latest bot runtime snapshot from the bot process only."""
    if get_service_role() == "web":
        raise RuntimeError("The web service is not allowed to publish bot heartbeats.")
    if not isinstance(snapshot, dict):
        raise TypeError("Heartbeat snapshot must be a dictionary.")

    fields = {key: value for key, value in snapshot.items()
              if key in _ALLOWED_HEARTBEAT_FIELDS}
    fields["updated_at"] = datetime.datetime.now(datetime.timezone.utc)
    get_shared_db().bot_runtime_status.update_one(
        {"_id": HEARTBEAT_ID},
        {"$set": fields},
        upsert=True,
    )
    return fields


def read_bot_heartbeat(max_age_seconds=DEFAULT_HEARTBEAT_MAX_AGE_SECONDS, now=None):
    """Return a safe status snapshot; absent, malformed, or stale data is offline."""
    if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, (int, float)) or max_age_seconds <= 0:
        raise ValueError("max_age_seconds must be a positive number.")

    document = get_shared_db().bot_runtime_status.find_one({"_id": HEARTBEAT_ID})
    current = now or datetime.datetime.now(datetime.timezone.utc)
    if not document:
        return {"online": False, "stale": True, "updated_at": None}

    updated_at = document.get("updated_at")
    if not isinstance(updated_at, datetime.datetime):
        return {"online": False, "stale": True, "updated_at": None}
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=datetime.timezone.utc)
    age = max(0.0, (current - updated_at).total_seconds())
    stale = age > max_age_seconds

    result = {key: document.get(key) for key in _ALLOWED_HEARTBEAT_FIELDS if key in document}
    result.update({
        "online": bool(document.get("online")) and not stale,
        "stale": stale,
        "updated_at": updated_at.isoformat(),
        "heartbeat_age_seconds": round(age, 1),
    })
    return result



def enqueue_remote_status_notification(event_id, event_type, title, message, details=None):
    """Queue a Render lifecycle notice for the Pi bot without touching status_history."""
    event_id = str(event_id).strip()[:120]
    if not event_id:
        raise ValueError("event_id is required.")
    event = {
        "_id": event_id,
        "id": event_id,
        "type": str(event_type)[:40],
        "title": str(title)[:180],
        "message": str(message)[:1500],
        "details": str(details or "")[:1000],
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "delivered_at": None,
    }
    collection = get_shared_db().bot_runtime_notifications
    collection.update_one({"_id": event_id}, {"$setOnInsert": event}, upsert=True)
    return collection.find_one({"_id": event_id}) or event


def get_remote_pending_notifications(limit=20):
    """Return undelivered notifications queued by the web service."""
    safe_limit = max(1, min(int(limit), 100))
    events = get_shared_db().bot_runtime_notifications.find(
        {"delivered_at": None}
    ).sort("timestamp", 1).limit(safe_limit)
    result = []
    for event in events:
        event.pop("_id", None)
        event["_remote_queue"] = True
        result.append(event)
    return result


def mark_remote_notification_delivered(event_id):
    """Mark one web-originated notification delivered by the Pi worker."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    result = get_shared_db().bot_runtime_notifications.update_one(
        {"_id": str(event_id), "delivered_at": None},
        {"$set": {"delivered_at": now}},
    )
    return bool(result.modified_count)


def has_remote_render_event(event_id):
    return get_shared_db().bot_runtime_render_events.find_one(
        {"_id": str(event_id)}
    ) is not None


def mark_remote_render_event(event_id):
    event_id = str(event_id).strip()[:120]
    if not event_id:
        raise ValueError("event_id is required.")
    get_shared_db().bot_runtime_render_events.update_one(
        {"_id": event_id},
        {"$setOnInsert": {
            "created_at": datetime.datetime.now(datetime.timezone.utc),
        }},
        upsert=True,
    )
    return True
