# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read native group declarations and publish their account and firmware views."""

from ...pbx.account.membership import (
    CONF_ESPHOME_PHONE_MEMBERSHIPS, GROUP_MEMBERSHIP_VERSION,
    membership_names,
)

from .group_records import CONFERENCE_MEMBERSHIP_VERSION, GROUP_MEMBERSHIP_FIELDS, group_membership_index


def legacy_phone_memberships(hass, entry, kind):
    """Read upgrade input until ordered group membership has been migrated."""
    from .managed_phones import ManagedPhone, managed_records
    from .account_records import phone_endpoint_id, phone_subentries

    field = GROUP_MEMBERSHIP_FIELDS[kind]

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
    version = CONFERENCE_MEMBERSHIP_VERSION if kind == "conference" else GROUP_MEMBERSHIP_VERSION
    if entry.data.get(version) != 1:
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
    from .group_records import group_records

    endpoints = tuple(runtime.endpoints.endpoints)
    records = group_records(entry)
    memberships = group_membership_index(entry, (endpoint.endpoint_id for endpoint in endpoints), records=records)
    for endpoint in endpoints:
        fields = memberships.get(endpoint.endpoint_id)
        if fields is None:
            continue
        queues, ring_group = tuple(fields.queues), ", ".join(fields.ring_groups)
        update = {"queues": queues, "ring_group": ring_group}
        if entry.data.get(CONFERENCE_MEMBERSHIP_VERSION) == 1:
            from .group_records import conference_membership_text
            update["conference_group"] = conference_membership_text(endpoint.conference_group, fields.conference_groups)
        if any(getattr(endpoint, key) != value for key, value in update.items()):
            runtime.endpoints.update(endpoint.endpoint_id, **update)
        store = runtime.browser_phone_states.get(endpoint.endpoint_id)
        if store is not None:
            store["queues"] = list(queues)
            store.setdefault("groups", {})["ring_group"] = ring_group
            if "conference_group" in update:
                store["groups"]["conference_group"] = update["conference_group"]
    if entry.data.get(CONFERENCE_MEMBERSHIP_VERSION) == 1:
        sync_conference_membership_csv(hass, entry, records)
    controller = runtime.phone_provisioning
    if controller is not None:
        controller.schedule()


def sync_conference_membership_csv(hass, entry, records):
    """Persist compatible CSV projections from the one native conference owner."""
    from .group_records import conference_membership_text

    names = {}
    for record in records.values():
        if record["kind"] != "conference":
            continue
        for identity in record["members"]:
            names.setdefault(identity, []).append(record["name"])
    update_conference_csv(hass, entry, lambda identity, previous:
        conference_membership_text(previous, names.get(identity, ())))


def update_conference_csv(hass, entry, update):
    """Write one compatible field in accounts, native contacts and old contact lists."""
    from .account_records import phone_subentries, phone_endpoint_id
    from .contact_config import contact_subentries
    from .const import CONF_PHONEBOOK_CONTACTS

    for row in phone_subentries(entry):
        value = update(phone_endpoint_id(row), row.data.get("conference_group", ""))
        if value != row.data.get("conference_group", ""):
            hass.config_entries.async_update_subentry(entry, row, data={**row.data, "conference_group": value})

    def contact_data(data):
        metadata = dict(data.get("metadata") or {})
        identity = str(data.get("id") or data.get("name") or "")
        value = update(identity, metadata.get("conference_group", ""))
        if value != metadata.get("conference_group", ""):
            metadata["conference_group"] = value
            return {**data, "metadata": metadata}
        return data

    for row in contact_subentries(entry):
        data = contact_data(row.data)
        if data != row.data:
            hass.config_entries.async_update_subentry(entry, row, data=data)
    contacts = entry.data.get(CONF_PHONEBOOK_CONTACTS)
    if isinstance(contacts, list):
        updated = [contact_data(data) if isinstance(data, dict) else data for data in contacts]
        if updated != contacts:
            hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_PHONEBOOK_CONTACTS: updated})
