"""A withdrawn incoming pickup cannot release its successor's phone claim."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import socket

import pytest

from custom_components.voip_stack.ha.sip import pickup as incoming_pickup
from custom_components.voip_stack.pbx.bridge import pickup_connection as pickup_owner
from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite
from .native_document_test_inputs import (
    answer_call, begin_call, drain_tasks, exchange_pcm, register_documents, until,
)
from .test_automation_originate_ha import lab as lab


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("successor", ["none", "browser", "control", "reclaimed"])
async def test_delayed_pickup_rollback_preserves_a_reused_account_claim(
    lab, monkeypatch, hass_admin_user, successor,
):
    """Pause real prepared media cleanup while another owner uses its account."""
    phones = tuple(PhoneEndpoint(name, name, kind=EndpointKind.BROWSER,
        device_id=f"device-{name}", availability="available", capabilities=frozenset({"audio"}))
        for name in ("caller", "callee", "picker"))
    context = await register_documents(lab, phones, hass_admin_user,
        ("caller-document", "callee-document", "picker-document"))
    rollback_started, finish_rollback = asyncio.Event(), asyncio.Event()
    native_prepare, preparations, tasks = pickup_owner.prepare_participant_connection, [], []

    async def controlled_prepare(*args, **kwargs):
        prepared = await native_prepare(*args, **kwargs)
        preparations.append(prepared)
        native_rollback = prepared.rollback

        async def rollback():
            rollback_started.set()
            await finish_rollback.wait()
            await native_rollback()

        prepared.rollback = rollback
        return prepared

    monkeypatch.setattr(pickup_owner, "prepare_participant_connection", controlled_prepare)
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer.setblocking(False)
    try:
        session, caller_audio, command = await begin_call(lab, phones[0], "callee",
            "caller-document", context, tasks, receive_video=False)
        await until(lambda: lab.runtime.browser_phone_states.get("callee", {}).get("state") == "ringing",
            command=command)
        await command
        original_control, original_claims = session.control, dict(session.endpoint_claims)
        source = find_document_participant(session, "caller")
        source_identity = source, source.driver, document_audio_port(source)
        audio = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        port = peer.getsockname()[1]
        incoming = SipInvite(source_host="127.0.0.1", source_port=5060,
            request_uri=sip.SipUri("callee", "127.0.0.1", 5060),
            caller_uri=sip.SipUri("picker", "127.0.0.1", 5060), target="callee", caller="picker",
            call_id="withdrawn-picker-wire", cseq="1 INVITE",
            remote_sdp=sdp.build_answer_directional("127.0.0.1", "127.0.0.1", port, audio, audio,
                recv_formats=(audio,), send_formats=(audio,)).encode(),
            send_format=audio, recv_format=audio, recv_formats=(audio,), send_formats=(audio,),
            remote_rtp_host="127.0.0.1", remote_rtp_port=port,
            identified_source_endpoint_id="picker")
        result = await incoming_pickup.prepare_incoming_pickup(lab.hass, session, incoming,
            "127.0.0.1", target_endpoint=phones[1])
        assert result.status == 200
        assert len(preparations) == 1 and not preparations[0].committed
        assert preparations[0].destination_driver.leg.media is not None
        assert session.endpoint_claims["picker"] == "destination"
        withdrawn_claim = next(item for item in session.resources
            if item.name == "endpoint_claim:picker")
        pending = asyncio.create_task(result.rollback())
        tasks.append(pending)
        await asyncio.wait_for(rollback_started.wait(), 2)
        assert "picker" not in session.endpoint_claims
        assert all(item is not withdrawn_claim for item in session.resources)
        if successor == "browser":
            route = await lab.runtime.forwarding.forward(call_id=session.call_id,
                destination="picker", on_failure="terminate")
            tasks.append(route)
            await until(lambda: lab.runtime.browser_phone_states.get("picker", {}).get("state") == "ringing",
                command=route)
            picker_audio = await answer_call(lab, session, phones[2], "picker-document", context, tasks,
                accept_video=False)
            outcome = await route
            assert outcome.status == "connected"
            current = lab.calls.resource_for(session.call_id, "relay")
            picker_leg = find_document_participant(session, "picker")
            current_control, current_claims = session.control, dict(session.endpoint_claims)
            assert set(current_claims) == {"caller", "picker"}
        elif successor == "control":
            # A successor route can adopt the reservation before publishing its leg.
            with SessionHandoff(lab.calls, session):
                session.install_conversation_control("successor")
                lab.calls.claim_endpoint(session.call_id, "picker", role="destination")
                lab.calls.transition(session.call_id, state="connecting", callee="picker",
                    dest_endpoint_id="picker")
            current_control = session.control
            assert current_control is not original_control
        elif successor == "reclaimed":
            # The same control acquires a distinct reservation after withdrawal.
            lab.calls.claim_endpoint(session.call_id, "picker", role="destination")
            assert session.control is original_control
        if successor in {"control", "reclaimed"}:
            adopted_claim = next(item for item in session.resources
                if item.name == "endpoint_claim:picker")
            assert adopted_claim is not withdrawn_claim
        finish_rollback.set()
        await asyncio.wait_for(asyncio.shield(pending), 3)
        assert lab.calls.resource_for(session.call_id, "pickup") is None
        assert "withdrawn-picker-wire" not in session.legs
        assert "withdrawn-picker-wire" not in lab.calls.leg_index
        assert session.legs[source.leg_id] is source
        assert (source, source.driver, document_audio_port(source)) == source_identity
        source.driver.require_current()
        if successor == "browser":
            assert session.control is current_control
            assert session.endpoint_claims == current_claims
            assert lab.runtime.endpoints.require("picker").active_call_id == session.call_id
            assert session.legs[picker_leg.leg_id] is picker_leg and picker_leg.state == "in_call"
            assert lab.calls.resource_for(session.call_id, "relay") is current
            await exchange_pcm(caller_audio.socket, picker_audio.socket, 60)
            await exchange_pcm(picker_audio.socket, caller_audio.socket, 90)
        elif successor == "none":
            assert session.control is original_control
            assert session.endpoint_claims == original_claims
            assert not lab.runtime.endpoints.require("picker").active_call_id
            assert lab.runtime.browser_phone_states["callee"]["state"] == "ringing"
        else:
            if successor == "control":
                assert session.control is current_control
            assert session.endpoint_claims["picker"] == "destination"
            assert any(item is adopted_claim for item in session.resources)
            assert lab.runtime.endpoints.require("picker").active_call_id == session.call_id
    finally:
        finish_rollback.set()
        await drain_tasks(tasks)
        peer.close()
