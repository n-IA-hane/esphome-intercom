"""The outbound owner drains captured resources before releasing their ports."""

import asyncio
from dataclasses import dataclass

import pytest

from custom_components.voip_stack.drivers.sip.outbound_attempts import (
    OutboundLeg,
    async_close_outbound_leg,
)


@dataclass(frozen=True)
class DialogIdentity:
    call_id: str


class GatedClient:
    """A signaling boundary with an externally controlled final response."""

    def __init__(self) -> None:
        self.dialog_ids = DialogIdentity("retained-cleanup-owner")
        self.terminating = asyncio.Event()
        self.final_response = asyncio.Event()
        self.terminate_count = 0
        self.close_count = 0

    async def terminate(self) -> None:
        self.terminate_count += 1
        self.terminating.set()
        await self.final_response.wait()

    async def close(self) -> None:
        self.close_count += 1


class ObservedReservation:
    """Observe release at the public resource boundary, without PBX policy."""

    def __init__(self, client: GatedClient) -> None:
        self.client = client
        self.release_count = 0
        self.closed_at_release = 0

    def release(self) -> None:
        self.release_count += 1
        self.closed_at_release = self.client.close_count


@pytest.mark.asyncio
async def test_signaling_drains_before_exact_captured_ports_and_repeated_waiters() -> None:
    client = GatedClient()
    ports = ObservedReservation(client)
    candidate = OutboundLeg("Desk", object(), client, ports)
    first = asyncio.create_task(async_close_outbound_leg(candidate, bye_or_cancel=True))
    await client.terminating.wait()
    successor_client = GatedClient()
    successor_ports = ObservedReservation(successor_client)
    candidate.client = successor_client
    candidate.ports = successor_ports
    second = asyncio.create_task(async_close_outbound_leg(candidate, bye_or_cancel=True))
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)
    assert client.terminate_count == 1
    assert client.close_count == ports.release_count == 0
    assert successor_client.terminate_count == successor_ports.release_count == 0
    client.final_response.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    await async_close_outbound_leg(candidate, bye_or_cancel=True)
    assert client.terminate_count == client.close_count == ports.release_count == 1
    assert ports.closed_at_release == 1
    assert successor_client.terminate_count == successor_client.close_count == 0
    assert successor_ports.release_count == 0
