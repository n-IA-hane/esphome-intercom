"""Local video receive intent remains independent of camera transmission."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import pytest

from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
from custom_components.voip_stack.pbx.plan.peer_media_profile import resolve_peer_media_profile
from tests.test_automation_originate_ha import lab as lab
from .native_document_test_inputs import register_documents, begin_call, answer_call, drain_tasks, until

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("receive,send,caller_direction,callee_direction", [
    (False, False, "inactive", "inactive"), (True, False, "recvonly", "sendonly"),
    (False, True, "sendonly", "recvonly"), (True, True, "sendrecv", "sendrecv")])
async def test_local_answer_uses_explicit_directional_intent(lab, hass_admin_user,
        receive, send, caller_direction, callee_direction):
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    phones = tuple(PhoneEndpoint(endpoint_id=username, name=username, username=username,
        device_id="device-" + username, kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "video"}))
        for username in ("caller", "callee"))
    context = await register_documents(lab, phones, hass_admin_user, ("caller-doc", "callee-doc"))
    tasks = []
    session = None
    try:
        session, _audio, command = await begin_call(lab, phones[0], "callee", "caller-doc", context,
            tasks, send_video=send, receive_video=receive)
        await until(lambda: lab.runtime.browser_phone_states.get("callee", {}).get("state") == "ringing", command=command)
        await answer_call(lab, session, phones[1], "callee-doc", context, tasks,
            send_video=True, accept_video=True)
        await command
        await until(lambda: all(document_video_port(find_document_participant(session, phone.endpoint_id)) is not None
            for phone in phones))
        for phone, direction in zip(phones, (caller_direction, callee_direction), strict=True):
            leg = find_document_participant(session, phone.endpoint_id)
            assert leg.driver.current() and document_video_port(leg).direction == direction
        descriptor = browser_media_descriptor(lab.calls, session.call_id, "caller", document_id="caller-doc")
        assert descriptor["video_receive_authorized"] is receive
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if session is not None and session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phones[0].device_id, "call_id": session.call_id}, blocking=True, context=context)
        await drain_tasks(tasks)


def test_video_engine_does_not_add_a_stream_from_peer_capability_alone():
    peer = resolve_peer_media_profile({"sip_profile": "dahua"})
    assert sdp.plan_browser_video_offer("H264", peer_profile=peer) == ()
    receiving = sdp.plan_browser_video_offer("H264", receive=True, peer_profile=peer)
    assert receiving == sdp.plan_browser_video_offer("H264", receive=True)
    assert len(receiving) == 1 and receiving[0].packetization_mode == 1
    sending = sdp.plan_browser_video_offer("H264", camera_send=True, receive=False, peer_profile=peer)
    assert sending and all(fmt.packetization_mode == 1 for fmt in sending)


@pytest.mark.parametrize('revocation', ['removed_grant', 'replaced_grant', 'replaced_socket_owner'])
async def test_retained_video_socket_cannot_survive_revoked_document_authority(
        lab, hass_admin_user, revocation):
    import struct
    from dataclasses import replace
    from types import SimpleNamespace
    from aiohttp import WSMsgType
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_owner_key
    from custom_components.voip_stack.pbx.call.facts import CallDocumentControllerGrant
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner
    from .native_document_test_inputs import connect_pair, connect_video, DocumentBoundary

    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    phones = tuple(PhoneEndpoint(endpoint_id=name, name=name, username=name,
        device_id='device-' + name, kind=EndpointKind.BROWSER, availability='available',
        capabilities=frozenset({'audio', 'video'})) for name in ('authority-a', 'authority-b'))
    documents = ('authority-document-a', 'authority-document-b')
    context = await register_documents(lab, phones, hass_admin_user, documents)
    tasks, session, replacement_owner = [], None, None
    try:
        session, _audio = await connect_pair(lab, phones, documents, context, tasks,
            caller_send=True, callee_send=True)
        media, boundary = await connect_video(lab, session, phones[0].endpoint_id, documents[0], tasks)
        port, participant = media.port, find_document_participant(session, phones[0].endpoint_id)
        lease = port.document
        grant = session.controllers.document_grant_for(participant.leg_id)
        owners = lab.runtime.media.owners_for('video')
        key = browser_media_owner_key(lab.calls, session.call_id, participant.endpoint_id, documents[0])
        if revocation == 'removed_grant':
            grants = tuple(item for item in session.controllers.document_grants if item is not grant)
            session.set_controllers(replace(session.controllers, document_grants=grants))
        elif revocation == 'replaced_grant':
            successor = CallDocumentControllerGrant(participant, documents[0], hass_admin_user.id)
            session.set_controllers(replace(session.controllers, document_grants=tuple(
                successor if item is grant else item for item in session.controllers.document_grants)))
        else:
            replacement_owner = MediaWebSocketOwner(websocket=DocumentBoundary(),
                client_id=documents[0], user_id=hass_admin_user.id)
            owners[key] = replacement_owner
        assert not lease.current
        count = port.rx_frames
        boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
            data=struct.pack('!BBI', 1, 1, 1000000) + b'revoked-video'))
        await until(lambda: boundary.closed)
        assert port.rx_frames == count and lease.released.is_set()
        assert document_video_port(participant) is port and not port.closed
        if replacement_owner is not None:
            assert owners[key] is replacement_owner and not replacement_owner.handoff_requested.is_set()
            owners.pop(key)
    finally:
        if session is not None:
            await lab.calls.request_termination(session.call_id, TerminationIntent(TerminalReason.COMPLETED))
        await drain_tasks(tasks)
