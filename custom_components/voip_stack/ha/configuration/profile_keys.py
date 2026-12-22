# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve administrative handset language, line bindings and programmable key destinations."""

import re
from urllib.parse import quote

from ...core.sip import format_host_port
from ...pbx.plan.directory import QueueAgentControl, QueueAgentDestination


DIALOG_KEY_FUNCTIONS = frozenset({"blf", "queue_login", "queue_pause", "park"})


def programmable_dial_targets(runtime):
    """Offer the existing callable directory without creating another inventory."""
    from ...pbx.plan.directory_aliases import contact_key_reference

    endpoints = getattr(getattr(runtime, "endpoints", None), "endpoints", ())
    disabled = {endpoint.endpoint_id for endpoint in endpoints
                if str(getattr(endpoint, "availability", "")) == "unavailable"}
    targets = {endpoint.endpoint_id: endpoint.name for endpoint in endpoints if endpoint.endpoint_id not in disabled}
    directory = getattr(runtime, "directory", None)
    for entry in directory.snapshot() if directory is not None else ():
        reference = contact_key_reference(entry) or entry.reference.endpoint_id or entry.id
        if entry.enabled and reference not in disabled:
            targets[str(reference)] = entry.display_name
        else:
            targets.pop(str(reference), None)
    return targets


def _sip_user_targets(values, authority):
    """Preserve the same escaping and complete-target budget for every local route."""
    targets = []
    for value in values:
        if not value:
            continue
        user = quote(value, safe="+*")
        # Snom 360 re-escapes bare dial strings; a complete URI preserves the user.
        if authority and "%" in user:
            user = f"sip:{user}@{authority}"
        if user not in targets:
            targets.append(user)
    return targets


def key_event_package(function):
    """One key semantic decides whether the device owns a subscription."""
    return "dialog" if function in DIALOG_KEY_FUNCTIONS else ""


def resolve_phone_language(profile, requested):
    languages = profile.get("capabilities", {}).get("languages", {})
    value = str(requested or "").replace("_", "-").lower()
    choices = {key.replace("_", "-").lower(): (key, item) for key, item in languages.items()}
    if value in choices:
        return choices[value]
    base = value.split("-", 1)[0]
    if base in choices:
        return choices[base]
    match = next((item for key, item in choices.items() if key.split("-", 1)[0] == base), None)
    if match is None:
        raise ValueError("phone_language_unsupported")
    return match


def _key_target(runtime, key, endpoint_id, sip_authority):
    function, target = key["function"], key.get("target", "")
    contact_reference = str(target).casefold().startswith("contact:")
    if contact_reference and function != "speed_dial":
        raise ValueError("invalid_phone_key_target")
    if function in {"queue_login", "queue_pause"}:
        queue = runtime.queues.resolve(target) if runtime.queues else None
        if queue is None or endpoint_id not in queue.members:
            raise ValueError("phone_queue_membership_required")
        control = QueueAgentControl.LOGIN if function == "queue_login" else QueueAgentControl.PAUSE
        targets = (QueueAgentDestination(part, control).dial_target() for part in (queue.extension, queue.name) if part)
        return _sip_user_targets(targets, sip_authority)
    if function in {"park", "park_call"}:
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", target):
            raise ValueError("invalid_parking_target")
        return [target]
    if function in {"line", "directory"}:
        return [""]
    endpoint = None if contact_reference else runtime.endpoints.resolve(target)
    if endpoint is not None:
        # A handset key sends the SIP URI user. Names containing spaces or
        # vendor delimiters must be escaped before checking the slot byte limit.
        targets = [endpoint.extension] if endpoint.extension else []
        targets.extend(_sip_user_targets((endpoint.sip_uri_user, endpoint.name), sip_authority))
        return targets
    if function == "speed_dial":
        directory = getattr(runtime, "directory", None)
        entry = None
        if directory is not None:
            entry = directory.key_contact(target) if contact_reference else directory.resolve_reference(target)
        if entry is not None and entry.enabled:
            aliases = _sip_user_targets(directory.dial_users(entry), sip_authority)
            if aliases:
                return aliases
            raise ValueError("invalid_phone_key_target")
    if function == "speed_dial" and re.fullmatch(r"[+*#0-9]{1,64}", target):
        return [target]
    raise ValueError("invalid_phone_key_target")


def resolve_phone_keys(runtime, phone, profile, *, sip_lines=()):
    caps = profile["capabilities"]
    slots = {str(item["slot"]): item for item in caps.get("key_slots", [])}
    lines = {line["slot"]: line["endpoint_id"] for line in phone["lines"]}
    authorities = {}
    if profile.get("id") == "snom/360":
        authorities = {str(line["slot"]): format_host_port(line["server"], line["port"])
                       for line in sip_lines}
    result = []
    for key in phone["keys"]:
        cap = slots.get(key["slot"])
        if cap is None or key["function"] not in cap.get("functions", caps.get("functions", [])):
            raise ValueError("phone_key_unsupported")
        candidates = _key_target(runtime, key, lines[key["line"]], authorities.get(key["line"], ""))
        limit = int(cap.get("max_value_bytes", 31))
        directed_pickup = (key["function"] == "blf" and profile.get("vendor") == "fanvil"
                           and caps.get("separate_pickup_target") is True)
        target = next((item for item in candidates
                       if len(item.encode()) + (2 if directed_pickup else 0) <= limit), None)
        if target is None:
            raise ValueError("phone_key_target_too_long")
        queue = runtime.queues.resolve(key["target"]) if key["function"] in {"queue_login", "queue_pause"} else None
        endpoint = runtime.endpoints.resolve(key.get("target", ""))
        directory = getattr(runtime, "directory", None)
        contact = (directory.key_contact(key.get("target", ""))
                   if directory is not None and str(key.get("target", "")).casefold().startswith("contact:") else None)
        destination = (directory.resolve_reference(key.get("target", ""))
                       if directory is not None and key["function"] == "speed_dial"
                       and contact is None and endpoint is None else None)
        label = (key.get("label") or getattr(queue, "name", "") or getattr(endpoint, "name", "")
                 or (contact.display_name if contact is not None else "")
                 or (destination.display_name if destination is not None else "") or key["function"])
        label_limit = int(cap.get("max_label_bytes", 31))
        encoded_label = label.encode("utf-8")
        if len(encoded_label) > label_limit:
            if key.get("label"):
                raise ValueError("phone_key_label_too_long")
            # Only the generated display text is shortened. Drop a partial final character.
            label = encoded_label[:label_limit].decode("utf-8", errors="ignore").rstrip()
        event = key_event_package(key["function"])
        result.append({**key, "line": int(key["line"]), "label": label, "dial_target": target,
                       "subscription_target": target if event else "", "event_package": event,
                       "pickup_target": "*8" + target if directed_pickup else ""})
    return result
