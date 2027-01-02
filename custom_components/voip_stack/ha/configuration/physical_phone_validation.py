# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Shared inventory validation, independent of native configuration forms."""

from dataclasses import replace
from types import SimpleNamespace

from .phone_config import endpoint_from_data, endpoint_from_subentry
from .account_records import phone_endpoint_id, phone_subentries
from ...pbx.account.phone_endpoint import EndpointKind
from ...pbx.plan.directory import DirectoryService
from .profile_keys import resolve_phone_keys
from .physical_phone_quick import validate_quick_keys
from .physical_phone import (PHYSICAL_LINE_TRANSPORTS, account_physical_bindings, normalize_physical_phone,
    physical_phone_data, physical_phone_records, physical_phone_subentries, provisioning_enabled, sync_capability,
    validate_sync_capability)


def physical_slot(value):
    text = str(value or "")
    if not text.isascii() or not text.isdigit() or int(text) < 1:
        raise ValueError("invalid_phone_bindings")
    return str(int(text))


def physical_binding_snapshot(row):
    """Positions and assignments are meaningful only on this device and profile revision."""
    data = row.data
    return (data.get("mac"), data.get("profile_id"), data.get("catalog_commit"),
            data.get("catalog_origin"), data.get("catalog_revision"), data["lines"], data.get("keys"),
            data.get("quick_keys"))


def managed_keys_lose_owner(phone, profile, lines):
    """Only a managed single-account desk retires keys with its account."""
    return bool(phone.get("keys") and phone.get("lines") and sync_capability(phone, profile)
                and all(line["endpoint_id"] != phone["lines"][0]["endpoint_id"] for line in lines))


def physical_validation_runtime(hass, entry, account_drafts=None):
    """Overlay uncommitted accounts before building one immutable routing view."""
    from ...pbx.account.endpoint_registry import EndpointRegistry
    from .group_config import group_members, group_records
    from .store import manual_contact_dicts
    from ...pbx.plan.phone_directory import PhoneDirectory
    from ...pbx.plan.directory_aliases import contact_key_reference, service_directory_reference
    from ...pbx.plan.roster import parse_roster_json

    runtime = getattr(entry, "runtime_data", None)
    actual = getattr(runtime, "endpoints", None)
    records = {phone_endpoint_id(item): item for item in phone_subentries(entry)}
    # Most key edits have no pending account changes. Preserve native device
    # lookups and avoid a second index when the active registry is current.
    endpoints = actual
    if account_drafts or actual is None or any(
        actual.subentry_ids.get(ref) != item.subentry_id or (live := actual.get(ref)) is None
        or (live.username, live.name, live.extension, live.kind.value) != tuple(
            item.data.get(key, "") for key in ("username", "name", "extension", "kind"))
        for ref, item in records.items()
    ):
        proposed = {ref: endpoint_from_subentry(entry, item) for ref, item in records.items()}
        for identity, data in (account_drafts or {}).items():
            proposed[identity] = endpoint_from_data(entry, data, fallback_endpoint_id=identity)
        configured = EndpointRegistry()
        for endpoint in proposed.values():
            configured.register(endpoint)
        visible = [*configured.endpoints, *(endpoint for endpoint in getattr(actual, "endpoints", ())
                                          if endpoint.endpoint_id not in proposed)]
        endpoints = SimpleNamespace(endpoints=tuple(visible), resolve=lambda ref: configured.resolve(ref)
            or (actual.resolve(ref) if actual is not None else None))
    queues = getattr(runtime, "queues", None)
    if queues is None:
        queue_rows = {identity: SimpleNamespace(**{
                **record, "queue_id": identity, "members": frozenset(group_members(hass, entry, record))})
                for identity, record in group_records(entry, "queue").items()}
        queues = SimpleNamespace(resolve=lambda ref: queue_rows.get(str(ref)))
    directory = getattr(runtime, "directory", None)
    rows = {row.reference.endpoint_id or row.id: row for row in directory.snapshot()
            if contact_key_reference(row) is None and (row.service is None or row.service.kind is not DirectoryService.AUTOMATION)} if directory else {}
    for contact in parse_roster_json(manual_contact_dicts(entry)):
        reference = (service_directory_reference(contact) if contact.addressing.service_label else
                     contact_key_reference(contact) or contact.reference.endpoint_id or contact.id)
        rows[reference] = replace(contact, reference=replace(contact.reference, endpoint_id=reference))
    return SimpleNamespace(endpoints=endpoints, queues=queues, directory=PhoneDirectory(rows.values()))


def validate_physical_inventory(hass, entry, draft, profile, *, previous=None,
                                current_subentry_id=None, account_drafts=None):
    """Validate an entire future inventory record without writing any owner."""
    previous = previous or {}
    data = {**previous, **normalize_physical_phone(draft, previous=previous)}
    if "quick_keys" in draft:
        if draft["quick_keys"]:
            data["quick_keys"] = draft["quick_keys"]
        else:
            data.pop("quick_keys", None)
    if any(item.data.get("mac") == data["mac"] and item.subentry_id != current_subentry_id
           for item in physical_phone_subentries(entry)):
        raise ValueError("phone_mac_exists")
    caps = profile["capabilities"]
    validate_sync_capability(data, profile)
    validate_quick_keys(entry, data, profile, previous=previous)
    runtime = physical_validation_runtime(hass, entry, account_drafts)
    live = getattr(getattr(entry, "runtime_data", None), "endpoints", None)
    for line in data["lines"]:
        if int(line["slot"]) > int(caps["max_lines"]):
            raise ValueError("phone_line_unsupported")
        endpoint = runtime.endpoints.resolve(line["endpoint_id"])
        if endpoint is None or endpoint.kind is not EndpointKind.SIP_ACCOUNT:
            raise ValueError("phone_sip_account_required")
        if live is not None:
            if endpoint.endpoint_id in live.pending_removals:
                raise ValueError("phone_alias_conflict")
            if not account_drafts and runtime.endpoints is not live:
                live.validate(endpoint, replacing_endpoint_id=endpoint.endpoint_id)
        if str(line.get("transport") or "udp").lower() not in PHYSICAL_LINE_TRANSPORTS:
            raise ValueError("invalid_phone_transport")
    for key in data["keys"]:
        function, target = key["function"], key.get("target", "")
        if function in {"queue_login", "queue_pause"}:
            queue = runtime.queues.resolve(target)
            if queue is not None:
                key["target"] = queue.queue_id
        elif function in {"speed_dial", "blf"}:
            if str(target).casefold().startswith("contact:"):
                from ...pbx.plan.directory_aliases import contact_key_reference
                contact = runtime.directory.key_contact(target)
                if function != "speed_dial" or contact is None:
                    raise ValueError("invalid_phone_key_target")
                key["target"] = contact_key_reference(contact)
            else:
                endpoint = runtime.endpoints.resolve(target)
                if endpoint is not None:
                    key["target"] = endpoint.endpoint_id
                elif function == "speed_dial":
                    destination = runtime.directory.resolve(target)
                    if destination is not None and destination.enabled:
                        key["target"] = destination.reference.endpoint_id or destination.id
    if data["keys"] and managed_keys_lose_owner(previous, profile, data["lines"]):
        # A change in the line picker also submits the old key defaults.
        # Moving or relabelling a key does not reassign its destination.
        previous_targets = {(key["function"], key.get("target", "")) for key in previous["keys"]}
        if any((key["function"], key["target"]) in previous_targets for key in data["keys"]):
            raise ValueError("phone_line_has_keys")
    resolve_phone_keys(runtime, data, profile)
    from .physical_phone import validate_slot_removal
    owner = getattr(getattr(entry, "runtime_data", None), "physical_phones", None)
    validator = getattr(owner, "validate_inventory_change", None)
    if validator is not None:
        validator(data, profile)
    else:
        validate_slot_removal(previous, data, profile)
    return data


async def async_prepare_account_bindings(hass, entry, endpoint_id, rows, account_data=None):
    """Validate every affected inventory draft before the account editor writes."""
    from aiohttp import ClientError
    from ..runtime.entry import phone_profile_catalog
    from ..runtime.phone_profile_catalog import profile_selector

    if not isinstance(rows, list) or len(rows) > 512:
        raise ValueError("invalid_phone_bindings")
    if not provisioning_enabled(entry):
        if rows == account_physical_bindings(entry, endpoint_id):
            return ()
        raise ValueError("phone_provisioning_disabled")
    records, selected, seen = physical_phone_records(entry), {}, set()
    for row in rows:
        if not isinstance(row, dict) or set(row) - {"phone_id", "slot", "transport"}:
            raise ValueError("invalid_phone_bindings")
        identity, slot = str(row.get("phone_id") or ""), physical_slot(row.get("slot"))
        transport = str(row.get("transport") or "udp").lower()
        if identity not in records:
            raise ValueError("phone_not_found")
        if transport not in PHYSICAL_LINE_TRANSPORTS or (identity, slot) in seen:
            raise ValueError("invalid_phone_bindings")
        seen.add((identity, slot))
        selected.setdefault(identity, []).append({"slot": slot, "endpoint_id": endpoint_id, "transport": transport})
    owner = getattr(getattr(entry, "runtime_data", None), "physical_phones", None)
    catalog = getattr(owner, "catalog", None) or phone_profile_catalog(hass)
    prepared = []
    for subentry in physical_phone_subentries(entry):
        phone = physical_phone_data(subentry)
        if phone["phone_id"] not in selected and not any(line["endpoint_id"] == endpoint_id for line in phone["lines"]):
            continue
        retained = [dict(line) for line in phone["lines"] if line["endpoint_id"] != endpoint_id]
        additions = selected.get(phone["phone_id"], [])
        if {line["slot"] for line in retained} & {line["slot"] for line in additions}:
            raise ValueError("phone_line_occupied")
        lines = sorted([*retained, *additions], key=lambda line: int(line["slot"]))
        unchanged = lines == sorted(phone["lines"], key=lambda line: int(line["slot"]))
        try:
            profile, _templates = await catalog.async_profile(phone["profile_id"], **profile_selector(phone))
        except ValueError:
            if phone.get("catalog_origin") and unchanged:
                continue
            raise
        except (ClientError, OSError) as error:
            if unchanged:
                continue
            raise ValueError("phone_profile_not_ready") from error
        keys = [] if not lines and managed_keys_lose_owner(phone, profile, lines) else phone["keys"]
        slots = {line["slot"] for line in lines}
        if any(key["line"] not in slots for key in keys):
            raise ValueError("phone_line_has_keys")
        proposed = validate_physical_inventory(hass, entry, {**phone, "lines": lines, "keys": keys}, profile,
            previous=phone, current_subentry_id=subentry.subentry_id,
            account_drafts={endpoint_id: dict(account_data)} if account_data is not None else {})
        prepared.append((subentry, proposed))
    return tuple(prepared)
