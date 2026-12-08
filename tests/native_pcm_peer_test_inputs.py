"""Connect a registered document to an independent RTP peer at a supplied contract.

The fixture supplies accepted SIP facts, not a signaling exchange. The Call,
drivers, two audio ports, READY, connection commit, RTP and teardown are real.
"""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass

from custom_components.voip_stack.ha.media.document import create_browser_application_source
from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.drivers.sip.sip_client import SipDialog

from .accepted_sip_test_inputs import accepted_sip_participant
from .document_media_test_inputs import connected_document
from .native_document_test_inputs import DocumentBoundary, register_documents


@dataclass(frozen=True, slots=True)
class NativePcmPeer:
    session: object
    source: object
    sip: object
    document: object
    connection: object
    receipt: object


@asynccontextmanager
async def connected_pcm_peer(lab, user, peer, *, call_id, send, receive,
                             receive_formats=(), send_events=None, ready_timeout=1):
    endpoint = lab.runtime.endpoints.by_username("bedroom0")
    destination = lab.runtime.endpoints.by_username("bedroom1")
    document_id = f"document-{call_id}"
    await register_documents(lab, (endpoint,), user, (document_id,))
    async with registered_pcm_peer(lab, endpoint, destination, document_id, peer,
            call_id=call_id, send=send, receive=receive, receive_formats=receive_formats,
            send_events=send_events, ready_timeout=ready_timeout) as graph:
        yield graph


@asynccontextmanager
async def registered_pcm_peer(lab, endpoint, destination, document_id, peer, *, call_id,
                              send, receive, receive_formats=(), send_events=None, ready_timeout=1):
    """Use the current contact; the caller owns its subscription and directory."""
    assert any(row.document_id == document_id for row in
        lab.runtime.browser_documents.documents_for(endpoint.endpoint_id))
    session = lab.calls.upsert(call_id, state="connecting", owner='browser_phone',
        caller=endpoint.name, callee=destination.name, source_endpoint_id=endpoint.endpoint_id)
    preparation = reservation = candidate = None
    try:
        assert lab.calls.claim_endpoint(call_id, endpoint.endpoint_id, role="source")
        source = create_browser_application_source(lab.hass, session, endpoint, document_id)
        reservation = reserve_rtp_ports(lab.hass, count=1)
        host, port = peer.getsockname()
        dialog = SipDialog(target=f"sip:peer@{host}", remote_host=host, remote_sip_port=5060,
            local_uri="sip:pbx@127.0.0.1", remote_uri=f"sip:peer@{host}",
            remote_rtp_host=host, remote_rtp_port=port, local_rtp_port=reservation.ports[0],
            call_id=f"wire-{call_id}", remote_tag="peer-tag", send_format=send,
            recv_format=receive, recv_formats=receive_formats or (receive,), send_formats=(send,),
            send_dtmf_formats=(send_events,) if send_events else (),
            send_dtmf_payload_type=send_events.payload_type if send_events else None,
            send_dtmf_clock_rate=send_events.sample_rate if send_events else None,
            send_dtmf_events=send_events.events if send_events else None)
        sip = accepted_sip_participant(lab.calls, session, endpoint_id=destination.endpoint_id,
            dialog=dialog, reservation=reservation)
        candidate = asyncio.create_task(prepare_participant_connection(
            session, source.leg.driver, sip.driver))
        boundary = DocumentBoundary()
        async with connected_document(lab, endpoint.endpoint_id, document_id,
                call_id=call_id, boundary=boundary, command=candidate) as document:
            preparation = await asyncio.wait_for(candidate, ready_timeout)
            connection = preparation.commit()
            await preparation.complete()
            receipt = preparation.receipt
            assert receipt.current and connection.connected
            assert document.media.frame_audio is document_audio_port(source.leg)
            assert connection.left_media is source.audio_leg and connection.right_media is sip.audio
            assert source.audio_leg.document.current
            yield NativePcmPeer(session, source, sip, document, connection, receipt)
    finally:
        if candidate is not None and not candidate.done():
            candidate.cancel()
            await asyncio.gather(candidate, return_exceptions=True)
        if preparation is not None and not preparation.committed:
            await preparation.rollback()
        try:
            await lab.calls.terminate_call_wait(call_id,
                intent=TerminationIntent(TerminalReason.LOCAL_HANGUP))
        finally:
            if reservation is not None:
                reservation.release()
