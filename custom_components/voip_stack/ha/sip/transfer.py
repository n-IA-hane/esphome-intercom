# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose one incoming REFER from the active entry's signaling and route owners."""

from __future__ import annotations

from functools import partial

from ...core.sip_transfer import SipTransferResult
from ...drivers.sip.transfer import SipTransferPorts, async_transfer_target as transfer
from .trunk_access import call_external_call_denied, is_any_trunk_uri
from ..directory.directory_runtime import routing_snapshot
from .endpoints import inbound_signaling_endpoints


def transfer_ports(runtime, *, directory_reader=routing_snapshot) -> SipTransferPorts:
    """Bind the entry's signaling owners and permission readers for this REFER."""
    listener = runtime.services.get("udp_listener")
    return SipTransferPorts(
        servers=inbound_signaling_endpoints(runtime.services, runtime.trunk_configs),
        listener_address=((str(listener.local_ip), int(runtime.transport_config.get("sip_port", 5060)))
                          if listener is not None else None),
        routing=runtime.blind_transfer_route,
        restricted=lambda identity, number: bool(call_external_call_denied(runtime, identity, number=number)),
        is_trunk_uri=partial(is_any_trunk_uri, runtime),
        directory=partial(directory_reader, runtime),
    )


async def async_transfer_target(runtime, call_id, target, *, directory_reader=routing_snapshot, source_client=None):
    """Submit a REFER against the Call and the entry's current directory."""
    if runtime.sip is None:
        return SipTransferResult(False, 481, "call_not_found")
    ports = transfer_ports(runtime, directory_reader=directory_reader)
    return await transfer(runtime.sip, ports, call_id, target, source_client=source_client)
