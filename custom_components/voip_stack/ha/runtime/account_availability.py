# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Project account availability from SIP, live documents and enabled HA receivers."""

from dataclasses import replace

from ...pbx.account.phone_endpoint import EndpointAvailability


def has_saved_receiver(runtime, endpoint_id):
    bindings = runtime.ha_bindings
    return bool(bindings and getattr(bindings, "has_receiver_binding", bindings.has_popup_binding)(endpoint_id))


def project_account_availability(hass, entry, subentries, selected=None):
    """Keep SIP registrations intact when an account follows the Home zone."""
    from ..configuration.account_records import account_identity, phone_endpoint_id

    runtime = entry.runtime_data
    configured = {phone_endpoint_id(row): row for row in subentries}
    registrar = runtime.services.get("registrar") if runtime.sip is not None else None
    for endpoint in runtime.endpoints.endpoints:
        if not endpoint.supports_ha_client or (selected is not None and endpoint.endpoint_id not in selected):
            continue
        row = configured.get(endpoint.endpoint_id)
        data = row.data if row is not None else None
        account = registrar.accounts.get(endpoint.username.casefold()) if registrar is not None else None
        disabled = ((data is not None and not bool(data.get("enabled", True)))
                    or (data is None and endpoint.availability is EndpointAvailability.UNAVAILABLE)
                    or (account is not None and not account.enabled))
        away = False
        if not disabled and data and data.get("follow_presence"):
            person = account_identity(entry, row)
            state = hass.states.get(person) if person else None
            away = bool(state and state.state not in ("", "home", "unknown", "unavailable"))
        if disabled:
            availability = EndpointAvailability.UNAVAILABLE
        elif away:
            availability = EndpointAvailability.OFFLINE
        elif ((registrar is not None and registrar.registered_contacts(endpoint.username))
              or runtime.browser_documents.count(endpoint.endpoint_id)
              or has_saved_receiver(runtime, endpoint.endpoint_id)):
            availability = EndpointAvailability.AVAILABLE
        else:
            availability = EndpointAvailability.OFFLINE
        if endpoint.availability is not availability or endpoint.presence_away != away:
            runtime.endpoints.upsert(replace(endpoint, availability=availability, presence_away=away))
