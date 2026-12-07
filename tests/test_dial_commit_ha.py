"""Dial adoption revokes competitors only inside a successful publication."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import socket
from dataclasses import replace

import pytest

from custom_components.voip_stack.ha.sip import pickup as incoming_pickup
from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
from custom_components.voip_stack.pbx.call.phases import LegPhase
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite
from .native_document_test_inputs import (
    answer_call, begin_call, drain_tasks, exchange_pcm, register_documents, until,
)
from .test_automation_originate_ha import lab as lab


pytestmark = pytest.mark.ha


async def test_failed_pickup_publication_restores_the_original_dial_authority(
    lab, monkeypatch, hass_admin_user,
):
    phones = tuple(PhoneEndpoint(name, name, kind=EndpointKind.BROWSER,
        device_id=f"device-{name}", availability="available", capabilities=frozenset({"audio"}))
        for name in ("caller", "callee", "picker"))
    context = await register_documents(lab, phones, hass_admin_user,
        ("caller-document", "callee-document", "picker-document"))
    peer, tasks = socket.socket(socket.AF_INET, socket.SOCK_DGRAM), []
    peer.bind(("127.0.0.1", 0))
    peer.setblocking(False)
    result = None
    try:
        session, caller_audio, command = await begin_call(lab, phones[0], "callee",
            "caller-document", context, tasks, receive_video=False)
        await until(lambda: lab.runtime.browser_phone_states.get("callee", {}).get("state") == "ringing",
            command=command)
        await command
        gate = session.artifacts.dial_attempt
        source, target = find_document_participant(session, "caller"), find_document_participant(session, "callee")
        control, claims, legs = session.control, dict(session.endpoint_claims), dict(session.legs)
        source_owner = source.driver, source.media, document_audio_port(source)
        target_owner = target.driver, target.media, target.phase
        attachment, grants = document_audio_port(source).attachment, session.controllers.document_grants
        activities, sequence = session.call_activities, session.event_context.sequence
        audio = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        port = peer.getsockname()[1]
        incoming = SipInvite(source_host="127.0.0.1", source_port=5060,
            request_uri=sip.SipUri("callee", "127.0.0.1", 5060),
            caller_uri=sip.SipUri("picker", "127.0.0.1", 5060), target="callee", caller="picker",
            call_id="failed-pickup-wire", cseq="1 INVITE",
            remote_sdp=sdp.build_answer_directional("127.0.0.1", "127.0.0.1", port, audio, audio,
                recv_formats=(audio,), send_formats=(audio,)).encode(),
            send_format=audio, recv_format=audio, recv_formats=(audio,), send_formats=(audio,),
            remote_rtp_host="127.0.0.1", remote_rtp_port=port,
            identified_source_endpoint_id="picker")
        result = await incoming_pickup.prepare_incoming_pickup(lab.hass, session, incoming,
            "127.0.0.1", target_endpoint=phones[1])
        assert result.status == 200 and result.answer_sdp
        candidate = gate.current
        assert candidate.selected.result() and candidate.adoption is None
        before_commit = session.committed_state
        assert next(leg for leg in before_commit.legs if leg.leg_id == incoming.call_id).accepted_media is None
        visited = []

        def fail_after_adoption(_connection):
            receipt = candidate.adoption
            visited.append(receipt)
            assert receipt is not None and gate.adoptions[id(receipt.payload)] is receipt
            assert target.phase is LegPhase.CLOSING and not target.driver.current()
            assert "callee" not in session.endpoint_claims
            assert source.driver.current() and receipt.leg.driver.current()
            assert target._close_task is None, "The original transport closed before publication"
            assert not gate.adoption.done() and not candidate.committed.done()
            raise RuntimeError("Injected publication failure after Dial adoption")

        with monkeypatch.context() as fault:
            fault.setattr(MediaConnection, "flush", fail_after_adoption)
            with pytest.raises(RuntimeError, match="publication failure after Dial adoption"):
                await result.commit()
        assert len(visited) == 1
        assert candidate.adoption is None and candidate.payload is None
        assert not gate.adoption.done() and not gate.adoptions
        assert gate.accepting and gate.operation.current
        assert session.control is control and session.artifacts.dial_attempt is gate
        assert source.driver is source_owner[0] and source.media is source_owner[1]
        assert document_audio_port(source) is source_owner[2]
        assert document_audio_port(source).attachment is attachment
        assert target.driver is target_owner[0] and target.media is target_owner[1]
        assert target.phase is target_owner[2] and target.driver.current()
        assert target._close_task is None
        assert session.controllers.document_grants == grants
        # A successful SIP final answer records the accepted physical contract
        # before bridge publication is attempted. Only that fact may survive.
        after_failure = session.committed_state
        picker = next(leg for leg in after_failure.legs if leg.leg_id == incoming.call_id)
        assert picker.accepted_media == session.legs[incoming.call_id].accepted_media
        assert picker.accepted_media is not None
        assert after_failure.sequence == before_commit.sequence + 1
        assert replace(after_failure, legs=tuple(
            replace(leg, accepted_media=None) if leg is picker else leg
            for leg in after_failure.legs)) == before_commit
        assert lab.runtime.browser_phone_states["callee"]["state"] == "ringing"
        await result.rollback()
        assert session.endpoint_claims == claims
        assert session.legs == legs
        assert session.call_activities[:len(activities)] == activities
        assert session.event_context.sequence >= sequence
        assert "picker" not in session.endpoint_claims
        assert not lab.runtime.endpoints.require("picker").active_call_id

        callee_audio = await answer_call(lab, session, phones[1], "callee-document", context, tasks,
            accept_video=False)
        assert session.control is not control
        assert find_document_participant(session, "caller") is source
        assert find_document_participant(session, "callee") is target
        await exchange_pcm(caller_audio.socket, callee_audio.socket, 60)
        await exchange_pcm(callee_audio.socket, caller_audio.socket, 90)
    finally:
        if result is not None:
            await result.rollback()
        await drain_tasks(tasks)
        peer.close()
