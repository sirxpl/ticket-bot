"""Storage for /dm title presets, saved inputs and the send log.

The dashboard (web service) writes presets and the bot reads them, so both
share MongoDB. Without MONGODB_URI everything falls back to a local JSON file.
"""
import datetime
import os
import threading
import uuid

from utils import storage
from utils.dashboard_settings import _database, _read_json, _write_json

DM_FILE = os.path.join(storage.DATA_DIR, "dm.json")
MAX_PRESETS = 25  # Discord's dropdown limit
MAX_SAVED = 25
MAX_MESSAGE = 2000
DEFAULT_PRESETS = [{
    "id": "default",
    "title": "CRYOBLOOM - MESSAGE FROM PROGRAM ADMINISTRATION",
    "group": "Program",
    "description": "official messages from program administration",
}]
_lock = threading.RLock()


def _get(key, default):
    db = _database(storage)
    if db is not None:
        doc = db.dm_data.find_one({"_id": key})
        return doc["items"] if doc else default
    return _read_json(DM_FILE, {}).get(key, default)


def _put(key, items):
    db = _database(storage)
    if db is not None:
        db.dm_data.replace_one({"_id": key}, {"_id": key, "items": items}, upsert=True)
        return
    data = _read_json(DM_FILE, {})
    data[key] = items
    _write_json(DM_FILE, data)


def get_presets():
    return list(_get("presets", DEFAULT_PRESETS))


def add_preset(title, group, description):
    title, group, description = (str(v or "").strip() for v in (title, group, description))
    if not title or len(title) > 100:
        raise ValueError("Enter a title of up to 100 characters.")
    if len(group) > 30 or len(description) > 60:
        raise ValueError("Use up to 30 characters for the group and 60 for the description.")
    with _lock:
        presets = get_presets()
        if len(presets) >= MAX_PRESETS:
            raise ValueError("The dropdown holds 25 titles. Remove one first.")
        if any(p["title"].casefold() == title.casefold() for p in presets):
            raise ValueError("That title already exists.")
        presets.append({"id": uuid.uuid4().hex, "title": title,
                        "group": group, "description": description})
        _put("presets", presets)


def remove_preset(preset_id):
    with _lock:
        presets = get_presets()
        kept = [p for p in presets if p["id"] != preset_id]
        if len(kept) == len(presets):
            return False
        _put("presets", kept)
        return True


def get_saved(admin_id):
    return list(_get(f"saved:{admin_id}", []))


def add_saved(admin_id, preset_id, message):
    with _lock:
        items = get_saved(admin_id)
        if any(i["preset_id"] == preset_id and i["message"] == message for i in items):
            return
        if len(items) >= MAX_SAVED:
            raise ValueError("You have 25 saved inputs. Delete one first.")
        items.append({"id": uuid.uuid4().hex, "preset_id": preset_id, "message": message})
        _put(f"saved:{admin_id}", items)


def delete_saved(admin_id, saved_id):
    with _lock:
        _put(f"saved:{admin_id}", [i for i in get_saved(admin_id) if i["id"] != saved_id])


def log_send(**entry):
    """Keep the full message out of the shared ticket history."""
    entry["timestamp"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    with _lock:
        db = _database(storage)
        if db is not None:
            db.dm_log.insert_one(entry)
        else:
            _put("log", (_get("log", []) + [entry])[-500:])
