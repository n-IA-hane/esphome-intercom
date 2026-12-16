# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authenticate a receiving surface and bind its technical pickup adapter."""

from __future__ import annotations

from functools import partial

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
from custom_components.voip_stack.pbx.dial.pickup_offers import PickupReceiver
from custom_components.voip_stack.pbx.call.route_selection import RouteChoice
from custom_components.voip_stack.pbx.account.phone_endpoint import (
    EndpointAvailability,
    PhoneEndpoint,
    ha_client_endpoint,
)
from custom_components.voip_stack.ha.media import pickup_offers
from .browser_commands import bind_service_call_controller
from custom_components.voip_stack.pbx.plan.ringing_policy import resolve_ringing_timeout
from custom_components.voip_stack.ha.runtime.entry import require_runtime_data


def pickup_receiver(
    call: ServiceCall,
    endpoint: PhoneEndpoint,
) -> PickupReceiver[BrowserLeg] | PickupReceiver[OutboundLeg]:
    """Translate HA context, configuration and one driver into admitted inputs."""
    runtime = require_runtime_data(call.hass)
    document_id = str(call.data.get("media_client_id") or "").strip()
    if document_id:
        selected = ha_client_endpoint(endpoint)
        if selected is None:
            raise ServiceValidationError(
                "The selected account cannot receive this call in Home Assistant"
            )
        endpoint = selected
    timeout = resolve_ringing_timeout(
        runtime.transport_config,
        account=endpoint,
        override=call.data.get("answer_timeout"),
    )
    if endpoint.kind.is_legacy_browser:
        user_id = call.context.user_id or ""
        if not user_id or not any(
            document.document_id == document_id and document.user_id == user_id
            for document in runtime.browser_documents.documents_for(
                endpoint.endpoint_id
            )
        ):
            raise ServiceValidationError(
                "The pickup document belongs to another HA session"
            )
        choice = RouteChoice(
            action="answer_ha",
            endpoint_id=endpoint.endpoint_id,
            media_client_id=document_id,
            send_video=bool(call.data.get("send_video", False)),
            accept_video=bool(call.data.get("accept_video", True)),
        )
        return PickupReceiver(
            endpoint.endpoint_id,
            endpoint.username,
            bool(endpoint.active_call_id or endpoint.dnd),
            True,
            timeout,
            partial(
                pickup_offers.prepare_browser_pickup_offer,
                bind_controller=partial(bind_service_call_controller, call=call, endpoint_id=endpoint.endpoint_id),
                endpoint=endpoint,
                runtime=runtime,
            ),
            route_timeout=call.data.get("answer_timeout"),
            document_choice=choice,
            document_user_id=user_id,
        )
    return PickupReceiver(
        endpoint.endpoint_id,
        endpoint.username,
        bool(endpoint.active_call_id or endpoint.dnd),
        endpoint.availability is EndpointAvailability.AVAILABLE,
        timeout,
        partial(
            pickup_offers.prepare_sip_pickup_offer,
            hass=call.hass,
            endpoint=endpoint,
            runtime=runtime,
        ),
        route_timeout=call.data.get("answer_timeout"),
    )
