"""Read native group declarations and publish their account and firmware views."""

from ...pbx.account.membership import (
    CONF_ESPHOME_PHONE_MEMBERSHIPS, GROUP_MEMBERSHIP_VERSION, MEMBERSHIP_FIELDS,
    membership_names,
)

from .group_records import group_membership_index


def legacy_phone_memberships(hass, entry, kind):
    """Read upgrade input until ordered group membership has been migrated."""
    from .managed_phones import ManagedPhone, managed_records
    from .account_records import phone_endpoint_id, phone_subentries

    field = MEMBERSHIP_FIELDS[kind]

    seen = set()
    for phone in phone_subentries(entry):
        endpoint_id = phone_endpoint_id(phone)
        if endpoint_id:
            seen.add(endpoint_id)
            yield endpoint_id, membership_names(field, phone.data.get(field))
    for phone in managed_records(entry).values():
        if phone.endpoint_id in seen:
            continue
        seen.add(phone.endpoint_id)
        if phone.active:
            yield phone.endpoint_id, membership_names(field, getattr(phone, field))
    # Only the migration reader consumes pre-subentry account records. Native
    # account ownership wins even if a retained raw record still names this ESP.
    native_hardware = {phone.data.get("device_id") for phone in phone_subentries(entry)}
    for hardware, raw in entry.data.get("managed_esphome_phones", {}).items():
        if hardware in native_hardware or not isinstance(raw, dict):
            continue
        try:
            phone = ManagedPhone(**{key: value for key, value in raw.items() if key in ManagedPhone.__dataclass_fields__})
            if phone.device_id != hardware or phone.endpoint_id in seen:
                continue
            seen.add(phone.endpoint_id)
            yield phone.endpoint_id, membership_names(field, getattr(phone, field))
        except (ValueError, TypeError):
            continue
    for endpoint_id, record in entry.data.get(CONF_ESPHOME_PHONE_MEMBERSHIPS, {}).items():
        if endpoint_id not in seen:
            seen.add(endpoint_id)
            yield endpoint_id, membership_names(field, record.get(field))
    from ..runtime.entry import runtime_data

    runtime = runtime_data(hass)
    if runtime is not None:
        for endpoint in runtime.endpoints:
            if endpoint.endpoint_id not in seen:
                yield endpoint.endpoint_id, membership_names(field, getattr(endpoint, field))


def iter_phone_memberships(hass, entry, kind):
    """Project each phone's declarations from the one ordered group member list."""
    if entry.data.get(GROUP_MEMBERSHIP_VERSION) != 1:
        yield from legacy_phone_memberships(hass, entry, kind)
        return
    from .group_records import group_records
    from .account_records import phone_subentries, phone_endpoint_id
    from ..runtime.entry import runtime_data

    identities = dict.fromkeys(phone_endpoint_id(row) for row in phone_subentries(entry))
    runtime = runtime_data(hass)
    if runtime is not None:
        identities.update(dict.fromkeys(endpoint.endpoint_id for endpoint in runtime.endpoints.endpoints))
    memberships = {identity: [] for identity in identities}
    for record in group_records(entry, kind).values():
        for identity in record.get("members", ()):
            memberships.setdefault(identity, []).append(record["name"])
    yield from ((identity, tuple(names)) for identity, names in memberships.items())


def iter_phone_queue_memberships(hass, entry):
    yield from iter_phone_memberships(hass, entry, "queue")


def sync_group_membership_projection(hass, entry):
    """Update existing account views and schedule their firmware projection."""
    from ..runtime.entry import runtime_data
    runtime = runtime_data(hass)
    if runtime is None:
        return
    endpoints = tuple(runtime.endpoints.endpoints)
    memberships = group_membership_index(entry, (endpoint.endpoint_id for endpoint in endpoints))
    for endpoint in endpoints:
        fields = memberships.get(endpoint.endpoint_id)
        if fields is None:
            continue
        queues, ring_group = tuple(fields.queues), ", ".join(fields.ring_groups)
        if endpoint.queues != queues or endpoint.ring_group != ring_group:
            runtime.endpoints.update(endpoint.endpoint_id, queues=queues, ring_group=ring_group)
        store = runtime.softphones.get(endpoint.endpoint_id)
        if store is not None:
            store["queues"] = list(queues)
            store.setdefault("groups", {})["ring_group"] = ring_group
    controller = runtime.phone_provisioning
    if controller is not None:
        controller.schedule()
