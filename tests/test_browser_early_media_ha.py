"""A real 183/SDP connects the document's permanent PCM port before answer."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
from dataclasses import replace
import time

import pytest

from custom_components.voip_stack.ha.web import audio_ws_view
from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.web.media_call_lifetime import listen_for_media_call_end
from custom_components.voip_stack.pbx.bridge.early_media import selected_early_media
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
from tests.native_document_test_inputs import begin_call, drain_tasks, register_documents, until
from tests.test_automation_originate_ha import lab as lab, assert_call_resources_released
from tests.test_trunk_calls_ha import trunks as trunks
from tests.test_sip_phone_transfers_ha import registered_phones as registered_phones

pytestmark = pytest.mark.ha


async def test_progress_alone_does_not_ring_the_calling_document(lab, monkeypatch, hass_admin_user):
    source = PhoneEndpoint(endpoint_id="progress", name="Progress", username="Progress",
        device_id="progress-device", kind="browser", availability="available")
    document_id = "progress-owner"
    context = await register_documents(lab, (source,), hass_admin_user, (document_id,))
    phone = lab.phones[0]
    phone.auto_answer = False
    respond = phone.respond

    def defer_alerting(request, address, status, body=b""):
        if status != 180:
            respond(request, address, status, body)

    monkeypatch.setattr(phone, "respond", defer_alerting)
    tasks = []
    session = None
    try:
        session, _document, _command = await begin_call(lab, source, "bedroom0", document_id, context, tasks)
        await asyncio.wait_for(phone.invited.wait(), 2)

        def snapshot():
            return _account_state(lab.hass, source.endpoint_id)

        for code, reason in ((181, "Call Is Being Forwarded"), (182, "Queued"), (183, "Session Progress")):
            phone.transport.sendto(sip.build_uas_response(
                phone.last_request, code, reason, to_tag="bedroom"), phone.remote)
            await until(lambda: snapshot()["sip_status_code"] == code)
            state = snapshot()
            assert state["state"] == "connecting"
            assert not state["ringback"] and not state["early_media"] and not state["early_audio"]
            assert state["call_id"] == session.call_id and state["generation"] == session.generation
        respond(phone.last_request, phone.remote, 180)
        await until(lambda: snapshot()["ringback"])
        state = snapshot()
        assert state["sip_status_code"] == 180 and state["state"] == "remote_ringing"
        assert not session.answer_committed and state["connected_elapsed"] == 0
    finally:
        if session is not None:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": source.device_id, "call_id": session.call_id,
            }, blocking=True, context=context)
            await lab.hass.async_block_till_done()
        await drain_tasks(tasks)
    assert_call_resources_released(lab)


@pytest.mark.parametrize("final_answer,alerted", [(False, True), (True, True), (True, False)])
async def test_browser_183_keeps_media_owner_and_releases(
    lab, monkeypatch, hass_admin_user, final_answer, alerted,
):
    source = PhoneEndpoint(
        endpoint_id="browser-early", name="Early", username="Early",
        device_id="browser-early-device", kind="browser", availability="available",
    )
    document_id = "browser-early-document"
    context = await register_documents(lab, (source,), hass_admin_user, (document_id,))
    phone = lab.phones[0]
    original = phone.respond

    def provisional(request, address, status, body=b""):
        if status == 180 and not alerted:
            return
        if status == 200 and body:
            headers = [(name, request.header(name))
                for name in ("Via", "From", "Call-ID", "CSeq")]
            headers += [
                ("To", request.header("To") + ";tag=bedroom"),
                ("Content-Type", "application/sdp"),
                ("Contact", f'<sip:bedroom@127.0.0.1:{phone.transport.get_extra_info("sockname")[1]}>'),
            ]
            phone.transport.sendto(
                sip.build_response(183, "Session Progress", headers, body), address
            )
        else:
            original(request, address, status, body)

    monkeypatch.setattr(phone, "respond", provisional)
    tasks = []
    call_id = ""
    remove_listener = None
    ended = None
    try:
        session, document, command = await begin_call(
            lab, source, "bedroom0", document_id, context, tasks
        )
        call_id = session.call_id
        async with asyncio.timeout(2):
            while selected_early_media(session) is None:
                await asyncio.sleep(.005)
        selection = selected_early_media(session)
        source_leg = find_document_participant(session, source.endpoint_id, media_client_id=document_id)
        sip_leg = selection.destination_driver.leg
        client = sip_leg.dialog
        assert selection.source_driver is source_leg.driver
        assert client.dialog is None, "183 must remain an early SIP dialog"
        state = _account_state(lab.hass, source.endpoint_id)
        expected = "remote_ringing" if alerted else "connecting"
        assert state["state"] == expected and not session.answer_committed
        assert state["sip_status_code"] == 183
        assert state["ringback"] is alerted
        assert not state["early_audio"]
        assert state.get("early_media") is True, state
        assert state["can_attach_media"] is True
        assert state["connected_elapsed"] == 0.0
        # RouteLaunch acknowledges Dial admission; only the committed Call
        # answers. The public service may already have returned at 183.
        assert not session.committed_state.answer_committed
        assert source_leg.state == expected

        # A stale rendered view must not select or revoke the real participant.
        lab.runtime.browser_phone_states[source.endpoint_id].update(
            call_id="stale-rendered-call", state="idle", early_media=False
        )
        media = audio_ws_view._active_softphone_media_session(
            lab.hass, source.endpoint_id, document_id=document_id, call_id=call_id
        )
        assert media is not None, "The committed 183 must preserve document media admission"
        assert media.frame_audio is document_audio_port(source_leg) is document.media.frame_audio
        assert lab.runtime.rtp_port_pool.snapshot().used_ports == {sip_leg.media.audio.local_port}
        frame_audio = media.frame_audio
        document_lease = frame_audio.document
        assert document_lease.current and document_lease.owner is document.owner
        assert frame_audio.attachment.current
        assert document.socket.contracts[0]["media_transport"] == "websocket"
        audio_leg = sip_leg.media.audio
        assert audio_leg is client.audio_media
        assert audio_leg.remote_port == phone.rtp_socket.getsockname()[1]
        transport = audio_leg.stream
        identity = (
            transport.rtp_socket.fileno(), transport.rtcp_socket.fileno(),
            transport.rtp_transport, transport.rtcp_transport, audio_leg.sender,
        )
        ended, remove_listener = listen_for_media_call_end(
            lab.hass, call_id, source.endpoint_id, token=session.token,
            document_id=document_id, leg_id=source_leg.leg_id,
        )
        assert not ended.is_set(), "Ringing with negotiated SDP must preserve media lifetime"
        candidate = next(dialog for dialog in client.early_dialogs.values() if dialog is not None)
        other = replace(candidate, remote_tag="other-fork", remote_rtp_port=9)
        client.early_dialogs[other.remote_tag] = other
        assert await client.on_provisional_media(other) is None
        assert selected_early_media(session) is selection
        assert audio_leg.remote_port == phone.rtp_socket.getsockname()[1]
        assert frame_audio.document is document_lease and document_lease.current
        assert client.dialog is None
        if final_answer:
            prior_generation = audio_leg.media_generation
            monkeypatch.setattr(phone, "respond", original)
            phone.direction = "sendonly"
            phone.answer()
            await asyncio.wait_for(asyncio.shield(command), 2)
            async with asyncio.timeout(2):
                while not session.answer_committed:
                    await asyncio.sleep(.005)
            assert client.dialog is not None and not ended.is_set()
            assert _account_state(lab.hass, source.endpoint_id)["early_media"] is False
            answered_state = _account_state(lab.hass, source.endpoint_id)
            assert answered_state["state"] == "in_call" and session.answer_committed
            assert not answered_state["ringback"] and not answered_state["early_audio"]
            event_context = lab.calls.event_context(call_id)
            assert answered_state["connected_elapsed"] == pytest.approx(
                time.monotonic() - event_context.connected_at, abs=0.1
            )
            assert session.legs[sip_leg.leg_id] is sip_leg
            assert sip_leg.media.audio is client.audio_media is audio_leg
            assert (
                transport.rtp_socket.fileno(), transport.rtcp_socket.fileno(),
                transport.rtp_transport, transport.rtcp_transport, audio_leg.sender,
            ) == identity
            assert audio_leg.contract.local_audio_direction == "recvonly"
            assert audio_leg.media_generation == prior_generation + 1
            assert document_audio_port(source_leg) is frame_audio
            assert frame_audio.document is document_lease and document_lease.current
            assert document_lease.owner is document.owner and not document.worker.done()
            # The native frame transport does not publish PBX state transitions
            # or borrow the SIP direction; the committed Call and SIP contract do.
            assert len(document.socket.contracts) == 1
            assert document.socket.contracts[0]["audio_direction"] == frame_audio.document_direction
    finally:
        if call_id:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": source.device_id, "call_id": call_id,
            }, blocking=True, context=context)
            await lab.hass.async_block_till_done()
        await drain_tasks(tasks)
        if remove_listener is not None:
            remove_listener()
    assert ended is not None and ended.is_set()
    assert any(request.method == "CANCEL" for request in phone.requests) is (not final_answer)
    assert sum(request.method == "BYE" for request in phone.requests) == int(final_answer)
    assert len({request.header("Call-ID") for request in phone.requests if request.method == "INVITE"}) == 1
    assert frame_audio.closed and frame_audio.document is None
    assert document.socket.closed and document.worker.done()
    assert_call_resources_released(lab)
