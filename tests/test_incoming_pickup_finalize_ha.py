"""A completed incoming pickup cannot cancel its successor route."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import socket

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.ha.sip.pickup import prepare_incoming_pickup
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite
from .test_local_source_runtime import document_call, local_source_lab as local_source_lab, lab as lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("replace_route", [False, True], ids=["captured", "successor"])
async def test_pickup_finalize_drains_captured_forward_without_cancelling_successor(
    local_source_lab, replace_route,
):
    """Finalize retires its exact predecessor after a native participant commit."""
    lab = local_source_lab
    lab.runtime.endpoints.register(PhoneEndpoint("picker", "picker", kind=EndpointKind.SIP_ACCOUNT,
        username="picker", device_id="device-picker", availability="available"))
    session, _source, _document, _callee = await document_call(lab)
    retired_dial = session.artifacts.dial_attempt
    route = await lab.runtime.forwarding.forward(call_id=session.call_id,
        destination="Wakeup-Caller", on_failure="terminate")
    assert (await route).status == "started"
    application = session.control.application
    await application.answer()
    # Application acceptance revokes the old Dial immediately; its captured
    # signaling and media drain completes independently. Observe that exact
    # completion before installing the controlled predecessor route below.
    assert retired_dial is not None and not retired_dial.accepting
    async with asyncio.timeout(1):
        while not retired_dial.closed:
            await asyncio.sleep(0)
    assert session.artifacts.dial_attempt is None or session.artifacts.dial_attempt.closed
    source = find_document_participant(session, "browser")
    source_identity = source, source.driver, document_audio_port(source)
    predecessor_drained = asyncio.Event()

    async def predecessor_route():
        try:
            await asyncio.Event().wait()
        finally:
            predecessor_drained.set()

    # The previous application's route waiter is the only controlled boundary;
    # Call, driver, native media preparation and pickup commit remain real.
    predecessor = session.create_task(predecessor_route(), name="forward")
    successor = None
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer.setblocking(False)
    try:
        await asyncio.sleep(0)
        audio = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        port = peer.getsockname()[1]
        incoming = SipInvite(source_host="127.0.0.1", source_port=5060,
            request_uri=sip.SipUri("pickup", "127.0.0.1", 5060),
            caller_uri=sip.SipUri("picker", "127.0.0.1", 5060), target="pickup", caller="picker",
            call_id="replacement-picker-wire", cseq="1 INVITE",
            remote_sdp=sdp.build_answer_directional("127.0.0.1", "127.0.0.1", port, audio, audio,
                recv_formats=(audio,), send_formats=(audio,)).encode(),
            send_format=audio, recv_format=audio, recv_formats=(audio,), send_formats=(audio,),
            remote_rtp_host="127.0.0.1", remote_rtp_port=port,
            identified_source_endpoint_id="picker")
        result = await prepare_incoming_pickup(lab.hass, session, incoming, "127.0.0.1")
        assert result.status == 200
        assert not predecessor.done()
        await result.commit()
        assert session.state == "in_call"
        assert session.legs[source.leg_id] is source
        assert (source, source.driver, document_audio_port(source)) == source_identity
        source.driver.require_current()
        connected = lab.calls.resource_for(session.call_id, "relay")
        control = session.control
        picker = session.legs[incoming.call_id]
        assert picker.driver.current() and picker.driver.answered

        # SIP schedules finalize after commit. A newly admitted route can
        # replace this named task during that window, without transferring
        # the previous finalizer's right to cancel it.
        if replace_route:
            session.release_task(predecessor)
            successor = session.create_task(asyncio.Event().wait(), name="forward")
        await result.finalize()
        await asyncio.sleep(0)
        assert lab.calls.task_for(session.call_id, "forward") is successor
        if successor is not None:
            assert not successor.done(), "The previous pickup cancelled its successor route"
        await asyncio.wait_for(predecessor_drained.wait(), 1)
        await asyncio.gather(predecessor, return_exceptions=True)
        assert predecessor.done() and predecessor.cancelled()
        assert lab.calls.resource_for(session.call_id,
            f"retired_destination:forward:{incoming.call_id}") is None
        assert session.control is control and session.live
        assert session.legs[picker.leg_id] is picker
        assert lab.calls.resource_for(session.call_id, "relay") is connected
    finally:
        for task in (predecessor, successor):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (predecessor, successor)
            if task is not None), return_exceptions=True)
        peer.close()
