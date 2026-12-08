"""The receiving SIP phone can park its existing browser caller."""

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.drivers.sip import calls as sip_calls


import asyncio
import struct
from types import SimpleNamespace

from aiohttp import WSMsgType
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.audio_format import AudioFormat, parse_audio_format_token
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.composition.parking import get_parking_lot
from custom_components.voip_stack.pbx.park import ParkingError
from custom_components.voip_stack.pbx.call.origin import CallPermissions
from custom_components.voip_stack.ha.configuration.store import config_entry
from .test_automation_originate_ha import lab as lab, assert_call_resources_released
from .test_browser_retained_refer_ha import browser_call, wait_for
from .test_retained_browser_video_handoff_ha import attach_recipient_audio
from .test_voicemail_ha import custom_integrations as custom_integrations

pytestmark = pytest.mark.ha


async def assert_duplex(lab, browser, active, phone, *, sequence=100):
    """Independent UDP payloads and the production browser worker in both directions."""
    for queue in (browser.audio, phone.audio):
        while not queue.empty():
            queue.get_nowait()
    frame = next(item for item in reversed(browser.json) if "tx_format" in item)
    browser_format = parse_audio_format_token(frame["tx_format"])
    native = lab.calls.get_leg_media(active.call_id, lab.calls.bridge_link_for(active.call_id)).audio
    wire = native.contract.recv_format
    assert wire.encoding == "L16"
    capture = audio_ws.encode_audio_frame(struct.pack(f"<{browser_format.nominal_frame_samples}h",
        *([3911] * browser_format.nominal_frame_samples)))
    for index in range(16):
        for _ in range(round(wire.frame_ms / browser_format.frame_ms)):
            browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=capture))
        samples = wire.audio_format.nominal_frame_samples
        packet = rtp.RtpPacket(wire.payload_type, sequence + index, (sequence + index) * samples,
            517, struct.pack(f">{samples}h", *([7711] * samples)))
        await lab.hass.loop.sock_sendto(phone.rtp_socket, rtp.build_packet(packet),
            ("127.0.0.1", native.local_port))
        await asyncio.sleep(wire.frame_ms / 1000)
    received = []
    async with asyncio.timeout(2):
        while not any(abs(value - 7711) <= 2 for value in received):
            pcm = audio_ws.decode_audio_frame(await browser.audio.get())
            received.extend(struct.unpack(f"<{len(pcm) // 2}h", pcm))
    received = []
    async with asyncio.timeout(2):
        while not any(abs(value - 3911) <= 2 for value in received):
            raw, _time = await phone.audio.get()
            packet = rtp.parse_packet(raw)
            received.extend(struct.unpack(f">{len(packet.payload) // 2}h", packet.payload))


async def assert_application_audio(application, browser):
    while not browser.audio.empty():
        browser.audio.get_nowait()
    async def frames():
        for _ in range(8):
            yield struct.pack("<960h", *([6123] * 960))
    await application.media.play_pcm_stream(frames(), source_format=AudioFormat(48000, frame_ms=20))
    received = []
    async with asyncio.timeout(2):
        while not any(abs(value - 6123) <= 2 for value in received):
            pcm = audio_ws.decode_audio_frame(await browser.audio.get())
            received.extend(struct.unpack(f"<{len(pcm) // 2}h", pcm))


@pytest.mark.parametrize("fail_reservation", [False, True], ids=["pickup", "rollback"])
async def test_receiving_native_phone_parks_direct_browser_source(lab, monkeypatch, fail_reservation):
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    session = await browser_call(lab, monkeypatch)
    token = session.token
    retained = find_document_participant(session, "retained")
    native = lab.runtime.endpoints.require("bedroom0")
    native_leg = sip_calls.client_leg_for(lab.calls,
        sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(token.call_id)), call_id=token.call_id)
    assert native_leg.kind is LegKind.SIP and native_leg.role == "callee"
    state = SimpleNamespace(lab=lab, call_id=token.call_id, tasks=[])
    active, browser = await attach_recipient_audio(state, lab.runtime.endpoints.require("retained"),
        client_id="retained-owner")
    worker = state.tasks[-1]
    frames, document = active.frame_audio, active.frame_audio.document
    grant = session.controllers.document_grant_for(retained.leg_id)
    try:
        await assert_duplex(lab, browser, active, lab.phones[0])
        original_control, original_audio = session.control, native_leg.media.audio
        lot = get_parking_lot(lab.hass)
        async def park():
            return await lab.hass.services.async_call("voip_stack", "park", {
                "device_id": native.ha_device_id, "call_id": token.call_id,
                "expected_generation": token.generation}, blocking=True, return_response=True)
        if fail_reservation:
            def unavailable(*_args, **_kwargs):
                raise ParkingError("reservation unavailable at commit")
            with monkeypatch.context() as patch:
                patch.setattr(type(lot), "reserve", unavailable)
                with pytest.raises(ServiceValidationError, match="reservation unavailable at commit"):
                    await park()
            assert session.control is original_control and not lot.calls
            assert native_leg.media.audio is original_audio and not original_audio.closed
            assert frames.document is document and document.current
            assert lab.runtime.endpoints.require("bedroom0").active_call_id == token.call_id
            assert not lab.phones[0].bye.is_set()
            await assert_duplex(lab, browser, active, lab.phones[0], sequence=200)
        else:
            parked = await park()
            await wait_for(lab.phones[0].bye.is_set)
            assert lot.calls[parked["slot"]].session is session
            assert not lab.runtime.endpoints.require("bedroom0").active_call_id
            assert "bedroom0" not in session.endpoint_claims
            assert session.control is not original_control
            assert {"retained", "bedroom0"} <= set(CallPermissions.for_session(session).endpoint_ids)
            await assert_application_audio(session.control.application, browser)
            assert not worker.done()
            await lab.hass.services.async_call("voip_stack", "pickup", {
                "device_id": lab.runtime.endpoints.require("bedroom1").ha_device_id,
                "slot": parked["slot"], "call_id": token.call_id,
                "expected_generation": token.generation}, blocking=True, return_response=True)
            await wait_for(lambda: not lot.calls and session.state == "in_call")
            await assert_duplex(lab, browser, active, lab.phones[1], sequence=300)
            assert not worker.done()
        assert session.live and session.token == token
        assert find_document_participant(session, "retained") is retained
        assert lab.runtime.endpoints.require("retained").active_call_id == token.call_id
        assert active.frame_audio is frames and frames.document is document and document.current
        assert session.controllers.document_grant_for(retained.leg_id) is grant
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-retained", "call_id": token.call_id}, blocking=True)
        await asyncio.wait_for(worker, 2)
        await wait_for(lambda: not lab.calls.sessions)
        assert_call_resources_released(lab)
    finally:
        browser.force_close()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize("successor", [False, True], ids=["same-control", "new-control"])
async def test_failed_pickup_cannot_restore_revoked_parking_control(lab, monkeypatch, successor):
    """The outer pickup rollback also respects a completed control handoff."""
    from homeassistant.core import ServiceCall
    from custom_components.voip_stack.ha.services.pickup_receiver import pickup_receiver
    from custom_components.voip_stack.pbx.call.control import CallControl
    from custom_components.voip_stack.pbx.call.session import SessionHandoff
    from custom_components.voip_stack.pbx.dial.pickup_admission import PickupAdmission
    from custom_components.voip_stack.pbx.dial.pickup_recovery import RetainedPickupApplication, restore_failed_pickup
    from custom_components.voip_stack.pbx.park import pickup_reservation

    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    session = await browser_call(lab, monkeypatch)
    token = session.token
    state = SimpleNamespace(lab=lab, call_id=token.call_id, tasks=[])
    active, browser = await attach_recipient_audio(state, lab.runtime.endpoints.require("retained"),
        client_id="retained-owner")
    worker = state.tasks[-1]
    frames, document = active.frame_audio, active.frame_audio.document
    claim = None
    try:
        await assert_duplex(lab, browser, active, lab.phones[0])
        parked = await lab.hass.services.async_call("voip_stack", "park", {
            "device_id": lab.runtime.endpoints.require("bedroom0").ha_device_id,
            "call_id": token.call_id, "expected_generation": token.generation},
            blocking=True, return_response=True)
        await wait_for(lab.phones[0].bye.is_set)
        lot = get_parking_lot(lab.hass)
        application = session.control.application
        previous_control = session.control
        claim = lot.claim(parked["slot"], "failed-pickup")
        picker = lab.runtime.endpoints.require("bedroom1")
        command = ServiceCall(lab.hass, "voip_stack", "pickup",
            {"device_id": picker.ha_device_id, "slot": parked["slot"]})
        admission = PickupAdmission.for_receiver(session, pickup_receiver(command, picker),
            reservation=pickup_reservation(claim))
        media = application.media
        retained = RetainedPickupApplication(application.commit_receipt,
            application.contact.display_name, lambda: not media.closed.is_set(), application.resume)
        previous_participants, previous_membership = tuple(session.legs.values()), session.participants
        with SessionHandoff(lab.calls, session):
            # Both attempts change the projected destination. Only the current
            # parking receipt may restore its callee and resume its audio.
            next_control = CallControl(session, "next-operation") if successor else previous_control
            if successor:
                next_control.application = application
            assert lab.calls.transition(token.call_id, control=next_control,
                state="in_call", callee="Successor destination" if successor else picker.name,
                expected_control=previous_control, expected_generation=token.generation) is session
        current_control = session.control
        current_metadata = dict(session.metadata)
        current_revision = session.revision
        current_callee = session.callee
        await restore_failed_pickup(session, admission, retained, previous_participants, previous_membership)
        assert session.control is current_control
        if successor:
            assert session.metadata == current_metadata
            assert session.revision == current_revision
            assert session.callee == current_callee
        else:
            assert session.callee == retained.callee and session.callee != current_callee
        assert session.live and session.token == token
        assert lab.calls.resource_for(token.call_id, "parking") is application
        assert lab.calls.resource_for(token.call_id, "relay") is media
        assert claim.current and not media.closed.is_set()
        assert active.frame_audio is frames and frames.document is document and document.current
        await assert_application_audio(application, browser)
        assert not worker.done()
    finally:
        if claim is not None:
            claim.rollback()
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-retained", "call_id": token.call_id}, blocking=True)
        browser.force_close()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
