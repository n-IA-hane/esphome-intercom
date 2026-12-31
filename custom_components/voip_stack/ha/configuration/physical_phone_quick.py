"""Project one account's visible quick contacts onto confirmed phone positions."""

from __future__ import annotations

from collections import Counter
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
            elif (not matches and previous and (followed := following(previous))
                  and followed["account"] == selection["account"] and bound_owner(entry, previous, followed)):
                # A direct replacement keeps only the slots already approved for
                # automatic keys. Resolve the incoming account's own visible list.
                replacement = next((row["endpoint_id"] for row in phone["lines"]
                                    if row["slot"] == selection["line"]), "")
                if account := viewer_id(entry, replacement):
                    # What this phone left out belonged to the former account's list.
                    selection = {key: value for key, value in selection.items() if key != "without"}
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


@dataclass(slots=True)
class KeyLayout:
    """One view for the confirmation dialog and the existing profile renderer."""

    keys: list[dict] = field(default_factory=list)
    items: list[dict] = field(default_factory=list)
    resolved: list[dict] = field(default_factory=list)
    overflow: list[dict] = field(default_factory=list)
    removed: list[dict] = field(default_factory=list)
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


def reached(runtime, key):
    """Whom a key calls. A contact and its main number are the same destination."""
    target = str(key.get("target") or "") if key["function"] in {"blf", "speed_dial"} else ""
    if target.casefold().startswith("contact:") and runtime.directory is not None:
        row = runtime.directory.key_contact(target)
        return row.number or target if row is not None else target
    endpoint = runtime.endpoints.resolve(target) if target else None
    return endpoint.endpoint_id if endpoint is not None else target


def project_keys(runtime, phone, profile, selection, items, *, sip_lines=()):
    """Fill confirmed positions in account order. A key of the phone keeps its own position."""
    available = key_positions(phone, profile, automatic=selection["mode"] == "follow")
    confirmed = set(selection["slots"]).difference(key["slot"] for key in phone["keys"])
    slots = [slot for slot in available if slot in confirmed]
    used = {reached(runtime, key) for key in phone["keys"]}
    without = set(selection.get("without", ()))
    counts = Counter(item.get("id") for item in items)
    result = KeyLayout()
    cursor = 0
    for item in items:
        left_out = item.get("key") in without
        if cursor == len(slots) and not left_out:
            result.overflow.append(item)
            continue
        try:
            target, internal = _destination(runtime, item)
        except ValueError:
            result.conflicts += not left_out
            continue
        if left_out:
            # A key of the phone can still reach it.
            if target not in used:
                result.removed.append(item)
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
            result.items.append(item)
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


def favorites_action(phone, profile):
    """Follow the account, copy its favorites once where keys cannot be cleared, or neither."""
    if following(phone):
        return "follow"
    occupied = {row["slot"] for row in phone["keys"]}
    for action, automatic in (("follow", True), ("copy", False)):
        if key_positions(phone, profile, automatic=automatic).keys() - occupied:
            return action
    return ""


def favorite_destinations(hass, entry, account):
    """Whom the account's favorites call, including the ones a phone leaves out."""
    from .quick_contacts import quick_view

    found = {}
    for item in quick_view(hass, account)["items"]:
        try:
            found[_destination(entry.runtime_data, item)[0]] = item["key"]
        except ValueError:
            continue
    return found


def released_keys(previous, phone, profile):
    """A position whose own key was removed belongs to the favorites again."""
    kept = {key["slot"] for key in phone["keys"]}
    freed = {key["slot"] for key in previous["keys"]} - kept
    slots = set(phone["quick_keys"]["slots"])
    return [slot for slot in key_positions(phone, profile, automatic=True) if slot in slots or slot in freed]


def preview_keys(hass, entry, phone, profile, action, line, account):
    """Construct a private candidate. Only confirmation can acquire new slots."""
    if action != "stop" and (following(phone) or action != favorites_action(phone, profile)):
        raise ValueError("invalid_phone_configuration")
    if action == "stop":
        selection = phone["quick_keys"]
    else:
        occupied = {row["slot"] for row in phone["keys"]}
        slots = key_positions(phone, profile, automatic=action == "follow")
        selection = {"line": line, "account": account, "mode": action,
                     "slots": [slot for slot in slots if slot not in occupied]}
    if not selection["slots"] or not bound_owner(entry, phone, selection):
        raise ValueError("phone_quick_changed")
    proposed = {**phone, "quick_keys": selection}
    if action == "stop":
        keep_directory = len(phone["lines"]) > 1 and "ldap" in profile["capabilities"].get("functions", ())
        binding = {"mode": "directory", "line": selection["line"], "account": selection["account"],
                   "slots": []} if keep_directory else None
        return {**proposed, "quick_keys": binding}, selection, KeyLayout()
    layout = account_layout(hass, entry, proposed, profile, selection)
    if action == "copy":
        # Remember only the origins of copied keys: they leave with their account.
        proposed["keys"] = [*phone["keys"], *layout.keys]
        slots = [key["slot"] for key in layout.keys]
        proposed["quick_keys"] = {**selection, "slots": slots} if slots else None
    return proposed, selection, layout
