# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Conservative persisted configuration equality for the entry update owner."""

from hashlib import sha256
import json


def camera_only_storage_change(previous, current) -> bool:
    """Keep every normalized stored value and JSON type except camera intent."""
    if type(current.get("send_video")) is not bool:
        return False
    try:
        values = [json.dumps({key: value for key, value in data.items() if key != "send_video"},
            sort_keys=True, separators=(",", ":"), allow_nan=False) for data in (previous, current)]
    except (TypeError, ValueError):
        return False
    return values[0] == values[1]


def entry_configuration_signature(entry) -> str | None:
    """Include every saved field except camera intent and HA bookkeeping."""
    serialize = getattr(entry, "as_dict", None)
    if not callable(serialize):
        return None
    value = serialize()
    for key in ("created_at", "modified_at"):
        value.pop(key, None)
    children = []
    for raw in value.get("subentries", ()):
        child = {**raw, "data": dict(raw["data"])}
        for key in ("created_at", "modified_at"):
            child.pop(key, None)
        if child.get("subentry_type") == "phone" and child["data"].get("kind") in {"browser", "sip_account"}:
            child["data"].pop("send_video", None)
        children.append(child)
    value["subentries"] = sorted(children, key=lambda child: child["subentry_id"])
    try:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError):
        # An unknown storage value never grants the selective update path.
        return None
    return sha256(encoded).hexdigest()
