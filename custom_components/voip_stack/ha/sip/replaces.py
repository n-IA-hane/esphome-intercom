# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose SIP dialog matching with the authorized PBX pickup ingress."""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from ...drivers.ws.participants import find_document_participant
from .endpoints import inbound_signaling_endpoints
from ..runtime.entry import require_runtime_data
from ...drivers.sip.replaces import (
    prepare_replacement as prepare_protocol_replacement,
    prepare_replacement_grant as grant_replacement,
)
from ...drivers.sip.sip_listener import SipInvite, SipInviteResult
from .pickup import prepare_sip_pickup


def prepare_replacement_grant(runtime, call_id, target, source_client):
    """Match the REFER against the entry's active SIP listeners and Calls."""
    servers = inbound_signaling_endpoints(runtime.services, runtime.trunk_configs)
    return grant_replacement(runtime.sip, servers, call_id, target, source_client)


async def prepare_replacement(
    hass: HomeAssistant, invite: SipInvite, local_ip: str
) -> SipInviteResult:
    """Inject pickup explicitly while the SIP driver owns Replaces matching."""

    async def pickup(
        incoming: SipInvite,
        target: str,
        *,
        call_id: str,
        generation: int,
        leg_id: str,
    ) -> SipInviteResult:
        return await prepare_sip_pickup(
            hass,
            incoming,
            target,
            local_ip,
            call_id=call_id,
            generation=generation,
            leg_id=leg_id,
        )

    runtime = require_runtime_data(hass)
    servers = inbound_signaling_endpoints(runtime.services, runtime.trunk_configs)
    return await prepare_protocol_replacement(
        runtime.sip, servers, invite, local_ip, pickup=pickup,
        has_document_source=lambda session, account: find_document_participant(session, account) is not None,
    )
