# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Account receive paths from SIP contacts, live documents and saved HA receivers."""

from homeassistant.core import callback

from ..runtime.account_availability import has_saved_receiver, project_account_availability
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
    from ..configuration.account_records import phone_endpoint_id, phone_subentries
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
    configured = {phone_endpoint_id(sub): sub.data for sub in phone_subentries(entry)}
    project_account_availability(runtime, configured, selected)
