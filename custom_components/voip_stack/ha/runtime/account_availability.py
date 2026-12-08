"""Project enabled accounts with SIP, live documents or durable popup receivers."""

from dataclasses import replace

from ...pbx.account.phone_endpoint import EndpointAvailability


def project_account_availability(runtime, configured, selected=None):
    registrar = runtime.services.get("registrar") if runtime.sip is not None else None
    for endpoint in runtime.endpoints.endpoints:
        if not endpoint.supports_ha_client or (selected is not None and endpoint.endpoint_id not in selected):
            continue
        data = configured.get(endpoint.endpoint_id)
        account = registrar.accounts.get(endpoint.username.casefold()) if registrar is not None else None
        disabled = ((data is not None and not bool(data.get("enabled", True)))
                    or (data is None and endpoint.availability is EndpointAvailability.UNAVAILABLE)
                    or (account is not None and not account.enabled))
        if disabled:
            availability = EndpointAvailability.UNAVAILABLE
        elif ((registrar is not None and registrar.registered_contacts(endpoint.username))
              or runtime.browser_documents.count(endpoint.endpoint_id)
              or (runtime.ha_bindings is not None
                  and runtime.ha_bindings.has_popup_binding(endpoint.endpoint_id))):
            availability = EndpointAvailability.AVAILABLE
        else:
            availability = EndpointAvailability.OFFLINE
        if endpoint.availability is not availability:
            runtime.endpoints.upsert(replace(endpoint, availability=availability))
