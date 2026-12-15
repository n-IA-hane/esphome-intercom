"""Account receive paths from SIP contacts, live documents and saved HA receivers."""

from homeassistant.core import callback

from ...pbx.account.phone_endpoint import EndpointAvailability
from ..runtime.account_availability import has_saved_receiver, project_account_availability
from ..runtime.entry import runtime_data


def _has_binding(runtime, endpoint_id):
    bindings = runtime.ha_bindings if runtime is not None else None
    return bool(bindings is not None and bindings.has_binding(str(endpoint_id)))


def account_has_ha_binding(hass, endpoint_id):
    """Read configured HA associations from their single entry-owned tracker."""
    return _has_binding(runtime_data(hass), endpoint_id)


def account_ha_route(runtime, endpoint) -> tuple[bool, bool]:
    """Return saved association and HA route eligibility for one account.

    A live document adds a route only for its lease. A saved dashboard keeps
    its declared route while closed. Admission still requires a receiver.
    """
    bound = endpoint.kind.is_legacy_browser or _has_binding(runtime, endpoint.endpoint_id)
    return bound, bound or (endpoint.availability is not EndpointAvailability.UNAVAILABLE
                            and runtime.browser_documents.count(endpoint.endpoint_id) > 0)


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
