"""A completed incoming pickup cannot cancel its successor route."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack import local_softphone_runtime as local
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from .test_local_source_runtime import local_source_lab as local_source_lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("replace_route", [False, True], ids=["captured", "successor"])
async def test_pickup_finalize_drains_captured_forward_without_cancelling_successor(
    local_source_lab, monkeypatch, replace_route,
):
    """The finalize callback must retire its captured route after replacement."""
    from custom_components.voip_stack.incoming_pickup import prepare_incoming_pickup

    lab = local_source_lab
    # Keep the transaction and media owners real; supply only the SIP dialog
    # adapter normally populated by the listener before it invokes commit.
    from custom_components.voip_stack import incoming_pickup
    listener = SimpleNamespace(dialog_key=lambda _wire: object(), async_send_bye=AsyncMock())
    monkeypatch.setattr(incoming_pickup, "sip_endpoint_manager", lambda _hass: listener)
    lab.runtime.endpoints.register(PhoneEndpoint(
        endpoint_id="picker", name="picker", kind=EndpointKind.BROWSER,
        device_id="device-picker", availability="available",
        capabilities=frozenset({"audio", "dtmf"}),
    ))
    original = local.start_local_softphone_call(
        lab.hass, "caller", "callee", caller_owner_id="caller-document",
    )
    session = lab.calls.get_session(original.call_id)
    predecessor_drained = asyncio.Event()

    async def predecessor_route():
        try:
            await asyncio.Event().wait()
        finally:
            predecessor_drained.set()

    predecessor = session.create_task(predecessor_route(), name="forward")
    successor = None
    try:
        await asyncio.sleep(0)
        offered = local.PendingLocalSource(lab.hass, original, "127.0.0.1", 15060).invite
        incoming = replace(offered, identified_source_endpoint_id="picker",
            call_id="replacement-picker-wire", caller="picker")
        result = await prepare_incoming_pickup(lab.hass, session, incoming, "127.0.0.1")
        assert result.status == 200
        await result.commit()
        assert session.state == "in_call"

        # SIP applies finalize in a separately scheduled task after commit.
        # A newly admitted route can replace the named task in that window.
        if replace_route:
            session.release_task(predecessor)
            successor = session.create_task(asyncio.Event().wait(), name="forward")
        await result.finalize()
        await asyncio.sleep(0)
        assert lab.calls.task_for(session.call_id, "forward") is successor
        if successor is not None:
            assert not successor.done(), "The previous pickup cancelled its successor route"
        await asyncio.wait_for(predecessor_drained.wait(), 1)
        drain = lab.calls.task_for(session.call_id, "pickup-retired-forward")
        if drain is not None:
            await asyncio.wait_for(asyncio.shield(drain), 1)
        assert predecessor.done()
        assert lab.calls.resource_for(session.call_id,
            f"retired_destination:forward:{incoming.call_id}") is None
    finally:
        for task in (predecessor, successor):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (predecessor, successor)
            if task is not None), return_exceptions=True)
