"""A withdrawn incoming pickup cannot release its successor's phone claim."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from custom_components.voip_stack import local_softphone_runtime as local
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from .test_local_source_runtime import local_source_lab as local_source_lab


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("successor", ["none", "browser", "control", "reclaimed"])
async def test_delayed_pickup_rollback_preserves_a_reused_account_claim(
    local_source_lab, monkeypatch, request, successor,
):
    """The media rollback is paused; the real local redirect wins meanwhile."""
    from custom_components.voip_stack import media_connections
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.incoming_pickup import prepare_incoming_pickup

    lab = local_source_lab
    lab.runtime.endpoints.register(PhoneEndpoint(
        endpoint_id="picker", name="picker", kind=EndpointKind.BROWSER,
        device_id="device-picker", availability="available",
        capabilities=frozenset({"audio", "dtmf"}),
    ))
    original = local.start_local_softphone_call(
        lab.hass, "caller", "callee", caller_owner_id="caller-document",
    )
    session = lab.calls.get_session(original.call_id)
    original_control = session.control
    rollback_started, finish_rollback = asyncio.Event(), asyncio.Event()
    request.addfinalizer(finish_rollback.set)

    async def controlled_prepare(_hass, _session, _source, _incoming, *, local_source, application):
        # This controlled media boundary isolates the ownership race. The
        # production transaction, participants, claims, redirect and PCM ports
        # are real; it is not a SIP/Chromium interoperability witness.
        assert application is None and local_source is not None

        async def rollback():
            rollback_started.set()
            await finish_rollback.wait()

        return SimpleNamespace(
            relay=SimpleNamespace(),
            source_media_descriptor=dict(local_source.media),
            answer_sdp=lambda host: sdp.build_answer_directional(
                host, host, 12340, _incoming.send_format, _incoming.recv_format),
            rollback=rollback,
        ), False

    monkeypatch.setattr(media_connections, "prepare_pickup_connection", controlled_prepare)
    offered = local.PendingLocalSource(lab.hass, original, "127.0.0.1", 15060).invite
    incoming = replace(offered, identified_source_endpoint_id="picker",
        call_id="withdrawn-picker-wire", caller="picker")
    result = await prepare_incoming_pickup(lab.hass, session, incoming, "127.0.0.1")
    assert result.status == 200
    assert session.endpoint_claims["picker"] == "destination"
    pending = asyncio.create_task(result.rollback())
    await rollback_started.wait()
    if successor == "browser":
        lab.bridge.redirect_ringing(session.call_id, "picker")
        lease = lab.bridge.answer(session.call_id, "picker", "picker-document").media_lease
        assert session.control is original_control
        assert session.endpoint_claims == {"caller": "source", "picker": "destination"}
        current = lab.bridge.connection_for(session.call_id)
        picker_leg = current.callee_leg
    elif successor == "control":
        from custom_components.voip_stack.endpoint_session import SessionHandoff

        # A successor route can reserve its account before publishing its leg.
        with SessionHandoff(lab.calls, session):
            lab.calls.transition(session.call_id, owner="router", state="connecting",
                callee="picker", dest_endpoint_id="picker")
        assert session.control is not original_control
    elif successor == "reclaimed":
        # A release/reacquire is a new reservation even under the same control.
        lab.calls.release_endpoint_claim(session.call_id, "picker")
        lab.calls.claim_endpoint(session.call_id, "picker", role="destination")
        assert session.control is original_control
    finish_rollback.set()
    await pending
    assert lab.calls.resource_for(session.call_id, "pickup") is None
    if successor == "browser":
        assert session.endpoint_claims == {"caller": "source", "picker": "destination"}
        assert lab.runtime.endpoints.require("picker").active_call_id == session.call_id
        assert session.legs[picker_leg.leg_id] is picker_leg
        assert picker_leg.state == "in_call"
        assert lab.bridge.connection_for(session.call_id) is current
        caller = lab.bridge.acquire_media(session.call_id, "caller", "caller-document")
        pcm = b"\x3c\x00" * 480
        lab.bridge.send_audio(session.call_id, "caller", caller.token, pcm)
        assert lab.bridge.receive_audio_nowait(session.call_id, "picker", lease.token) == pcm
        lab.bridge.send_audio(session.call_id, "picker", lease.token, pcm)
        assert lab.bridge.receive_audio_nowait(session.call_id, "caller", caller.token) == pcm
    elif successor == "none":
        assert session.endpoint_claims == {"caller": "source", "callee": "destination"}
        assert not lab.runtime.endpoints.require("picker").active_call_id
        assert lab.bridge.get_call(session.call_id).callee_endpoint_id == "callee"
    else:
        assert session.endpoint_claims["picker"] == "destination"
        assert lab.runtime.endpoints.require("picker").active_call_id == session.call_id
