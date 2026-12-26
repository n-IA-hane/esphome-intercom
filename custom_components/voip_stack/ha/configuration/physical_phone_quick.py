"""Project one account's visible quick contacts onto confirmed phone positions."""

from __future__ import annotations

from dataclasses import dataclass, field
import re

from .account_records import is_sip_account, phone_endpoint_id
from .profile_keys import resolve_phone_keys
from .destination_visibility import viewer_id


def following(phone):
    selection = phone.get("quick_keys") or {}
    return selection if selection.get("mode") == "follow" else None


def position_order(slot):
    """Use physical page order even when vendor identifiers are not sequential."""
    index = int(slot["slot"])
    return int(slot.get("page", 1)), int(slot.get("position", index)), index


def key_positions(phone, profile, *, automatic):
    """Only opt in to sparse, individually clearable positions on the pinned model."""
    caps = profile["capabilities"]
    if caps.get("sparse_keys") is False:
        return {}
    if automatic:
        # The public v1 retirement contract specifies sparse writes. A local
        # integration must declare the equivalent guarantee for its templates.
        sparse = caps.get("sparse_keys", not phone.get("catalog_origin") and
                          caps.get("retirement_qualification") in {"vendor_documented", "source_documented_candidate"})
        if caps.get("clear_keys") is not True or sparse is not True:
            return {}
    return {str(slot["slot"]): slot for slot in sorted(caps.get("key_slots", ()), key=position_order)
            if not slot.get("reserved") and (not automatic or slot.get("clearable", True) is True)
            and {"speed_dial", "blf"}.intersection(slot.get("functions", ()))}


def bound_owner(entry, phone, selection):
    """A replacement login or a newly assigned line never inherits a private layout."""
    owner = entry.subentries.get(selection["account"])
    return (owner is not None and is_sip_account(owner)
            and any(row["slot"] == selection["line"] and row["endpoint_id"] == phone_endpoint_id(owner)
                    for row in phone["lines"]))


def validate_quick_keys(entry, phone, profile, *, previous=None):
    selection = phone.get("quick_keys")
    if not selection:
        return
    if not bound_owner(entry, phone, selection):
        owner = entry.subentries.get(selection["account"])
        if owner and is_sip_account(owner):
            # A line can move, but its account owns the layout and LDAP binding.
            matches = [row["slot"] for row in phone["lines"] if row["endpoint_id"] == phone_endpoint_id(owner)]
            if len(matches) == 1:
                phone["quick_keys"] = selection = {**selection, "line": matches[0]}
            elif (not matches and previous and following(previous) == selection
                  and bound_owner(entry, previous, selection)):
                # A direct replacement keeps only the slots already approved for
                # automatic keys. Resolve the incoming account's own visible list.
                replacement = next((row["endpoint_id"] for row in phone["lines"]
                                    if row["slot"] == selection["line"]), "")
                if account := viewer_id(entry, replacement):
                    phone["quick_keys"] = selection = {**selection, "account": account}
    if not bound_owner(entry, phone, selection):
        if not following(phone) and any(key["slot"] in selection["slots"] for key in phone["keys"]):
            raise ValueError("phone_line_has_keys")
        phone.pop("quick_keys")
        return
    if following(phone):
        slots = set(selection["slots"])
        if not slots or not slots.issubset(key_positions(phone, profile, automatic=True)):
            raise ValueError("phone_clear_keys_unsupported")
        if any(key["slot"] in slots for key in phone["keys"]):
            raise ValueError("phone_quick_reserved")


@dataclass(slots=True)
class KeyLayout:
    """One view for the confirmation dialog and the existing profile renderer."""

    keys: list[dict] = field(default_factory=list)
    resolved: list[dict] = field(default_factory=list)
    overflow: list[dict] = field(default_factory=list)
    conflicts: int = 0


def _destination(runtime, item):
    """Accept only the selected account or an unambiguous directory destination."""
    if identity := item.get("endpoint_id"):
        # Only a registered directory account carries a monitorable identity.
        endpoint = runtime.endpoints.get(identity)
        if endpoint is not None:
            return endpoint.endpoint_id, True
        raise ValueError("invalid_phone_key_target")
    number = item.get("number") if item["kind"] == "contact" else ""
    target = number or item.get("extension") or item["id"]
    if not target or runtime.endpoints.resolve(target) is not None:
        raise ValueError("invalid_phone_key_target")
    directory = runtime.directory
    row = directory.resolve(target) if directory is not None else None
    if row is not None:
        if row.id != item["id"] or not row.enabled:
            raise ValueError("invalid_phone_key_target")
        if not number:
            return row.reference.endpoint_id or row.id, False
    if number and re.fullmatch(r"[+0-9]{1,64}", number):
        return number, False
    raise ValueError("invalid_phone_key_target")


def project_keys(runtime, phone, profile, selection, items, *, sip_lines=()):
    """Fill confirmed positions in account order, preserving manual keys and commands."""
    available = key_positions(phone, profile, automatic=selection["mode"] == "follow")
    confirmed = set(selection["slots"])
    slots = [slot for slot in available if slot in confirmed]
    used = {key.get("target") for key in phone["keys"] if key["function"] in {"blf", "speed_dial"}}
    result = KeyLayout()
    from collections import Counter
    counts = Counter(item.get("id") for item in items)
    cursor = 0
    for index, item in enumerate(items):
        if cursor == len(slots):
            result.overflow = items[index:]
            break
        try:
            target, internal = _destination(runtime, item)
        except ValueError:
            result.conflicts += 1
            continue
        if target in used:
            result.conflicts += 1
            continue
        for position in range(cursor, len(slots)):
            slot = slots[position]
            cap = available[slot]
            function = "blf" if internal and "blf" in cap["functions"] else "speed_dial"
            if function not in cap["functions"]:
                continue
            name = " ".join((item.get("name") or item.get("label") or target).split())
            if item.get("number") and counts[item["id"]] > 1:
                name = f"{item['number'][-4:]} {name}"
            label = name.encode()[:int(cap.get("max_label_bytes", 31))].decode(errors="ignore").rstrip()
            key = dict(slot=slot, line=selection["line"], function=function, target=target, label=label)
            try:
                # The profile owner also checks URI escaping and complete pickup targets.
                resolved, = resolve_phone_keys(runtime, {**phone, "keys": [key]}, profile, sip_lines=sip_lines)
            except ValueError:
                continue
            result.keys.append(key)
            result.resolved.append(resolved)
            used.add(target)
            cursor = position + 1
            break
        else:
            result.conflicts += 1
    return result


def account_layout(hass, entry, phone, profile, selection, *, sip_lines=()):
    from .quick_contacts import quick_view

    owner = entry.subentries.get(selection["account"])
    if not bound_owner(entry, phone, selection) or not owner.data.get("enabled", True):
        raise ValueError("phone_quick_unavailable")
    directory = entry.runtime_data.directory
    if directory is None or directory.closed or directory.contact_book is None:
        raise ValueError("phone_quick_unavailable")
    view = quick_view(hass, selection["account"])
    if not view or not view["revision"]:
        raise ValueError("phone_quick_unavailable")
    return project_keys(entry.runtime_data, phone, profile, selection, view["items"], sip_lines=sip_lines)


def available_actions(phone, profile):
    """Offer only operations the current projection can complete."""
    if following(phone):
        return ["follow", "personalize", "stop"]
    selection = phone.get("quick_keys") or {}
    occupied = {row["slot"] for row in phone["keys"]}
    slots = key_positions(phone, profile, automatic=True)
    if selection.get("mode") == "personal" and slots:
        return ["restore"]
    if slots.keys() - occupied:
        return ["follow"]
    return ["copy"] if key_positions(phone, profile, automatic=False).keys() - occupied else []


def preview_keys(hass, entry, phone, profile, action, line, account):
    """Construct a private candidate. Only confirmation can acquire new slots."""
    previous = phone.get("quick_keys") or {}
    if action not in available_actions(phone, profile):
        raise ValueError("invalid_phone_configuration")
    manual = phone["keys"]
    if action == "restore":
        manual = [key for key in manual if key["slot"] not in previous["slots"]]
    occupied = {row["slot"] for row in manual}
    if action in {"personalize", "stop"}:
        selection = previous
    else:
        slots = key_positions(phone, profile, automatic=action != "copy")
        selection = {"line": line, "account": account, "mode": "copy" if action == "copy" else "follow",
                     "slots": [slot for slot in slots if slot not in occupied]}
    if not selection["slots"] or not bound_owner(entry, phone, selection):
        raise ValueError("phone_quick_changed")
    proposed = {**phone, "keys": manual, "quick_keys": selection}
    if action == "stop":
        keep_directory = len(phone["lines"]) > 1 and "ldap" in profile["capabilities"].get("functions", ())
        binding = {**selection, "mode": "directory", "slots": []} if keep_directory else None
        return {**proposed, "quick_keys": binding}, selection, KeyLayout()
    layout = account_layout(hass, entry, proposed, profile, selection)
    if action in {"personalize", "copy"}:
        # Remember only the origins of converted keys. A later manual addition
        # on a previously empty button must not be replaced on restoration.
        proposed["keys"] = [*manual, *layout.keys]
        selection = {**selection, "slots": [key["slot"] for key in layout.keys]}
        proposed["quick_keys"] = ({**selection, "mode": "personal" if action == "personalize" else "copy"}
                                   if selection["slots"] else None)
    return proposed, selection, layout
