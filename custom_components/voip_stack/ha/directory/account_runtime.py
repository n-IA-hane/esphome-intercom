# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Account receive paths from SIP contacts, live documents and saved HA receivers."""

from homeassistant.core import callback

from ..configuration.account_availability import has_saved_receiver, project_account_availability
from ..runtime.entry import runtime_data


def account_has_ha_binding(hass, endpoint_id):
    """Read configured HA associations from their single entry-owned tracker."""
    runtime = runtime_data(hass)
    bindings = getattr(runtime, "ha_bindings", None) if runtime is not None else None
    return bool(bindings is not None and bindings.has_binding(str(endpoint_id)))


def account_has_ha_receiver(hass, endpoint_id):
    """Live pages and enabled receivers can receive an HA call."""
    runtime = runtime_data(hass)
    return bool(runtime is not None and (
        runtime.browser_documents.count(str(endpoint_id))
        or has_saved_receiver(runtime, str(endpoint_id))))


@callback
def recompute_account_availability(hass, endpoint_id=None):
    """Re-read unexpired contacts; callbacks are only projection signals."""
    from ..configuration.account_records import phone_subentries
    runtime = runtime_data(hass)
    if runtime is None:
        return
    if endpoint_id is None:
        selected = None
    elif isinstance(endpoint_id, str):
        selected = {endpoint_id}
    else:
        selected = set(endpoint_id)
    entry = next((entry for entry in hass.config_entries.async_entries("voip_stack")
                  if getattr(entry, "runtime_data", None) is runtime), None)
    if entry is None:
        return
    project_account_availability(hass, entry, phone_subentries(entry), selected)


def watch_account_presence(hass, entry):
    """Watch only people whose accounts follow presence, including shared contacts."""
    from homeassistant.helpers.event import async_track_state_change_event
    from ..configuration.account_records import account_identity, phone_endpoint_id, sip_account_subentries

    runtime = entry.runtime_data
    tracked = {}
    unsubscribe = None

    @callback
    def refresh(identities):
        if not identities or runtime_data(hass) is not runtime:
            return
        before = {key: runtime.endpoints.get(key) for key in identities}
        recompute_account_availability(hass, identities)
        if runtime.phonebook and any(runtime.endpoints.get(key) != old for key, old in before.items()):
            runtime.phonebook.request_refresh()

    @callback
    def changed(event):
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if old is None or new is None or old.state != new.state:
            refresh(tracked.get(event.data["entity_id"], ()))

    @callback
    def close():
        nonlocal unsubscribe
        if unsubscribe:
            unsubscribe()
            unsubscribe = None

    @callback
    def bind():
        nonlocal tracked, unsubscribe
        current = {}
        for row in sip_account_subentries(entry):
            if row.data.get("follow_presence") and (person := account_identity(entry, row)):
                current.setdefault(person, set()).add(phone_endpoint_id(row))
        if current == tracked:
            return
        affected = set().union(*tracked.values(), *current.values())
        close()
        tracked = current
        if current:
            unsubscribe = async_track_state_change_event(hass, list(current), changed)
        refresh(affected)

    async def updated(_hass, _entry):
        if runtime_data(hass) is runtime:
            bind()

    entry.async_on_unload(close)
    entry.async_on_unload(entry.add_update_listener(updated))
    entry.async_on_unload(runtime.contacts.subscribe(bind))
    bind()
