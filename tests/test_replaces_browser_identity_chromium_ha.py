"""A native authenticated Chromium document adopts C2 into retained C1."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_for


import asyncio
from array import array
import json
import math
import struct
import sys

import pytest
from homeassistant.exceptions import Unauthorized
from pytest_homeassistant.common import MockUser

from custom_components.voip_stack.ha.web.authorization import async_require_media_controller
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.ha.sip.replaces import prepare_replacement_grant
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.sip_transfer import SipReferTarget
from custom_components.voip_stack.core.sip_stun import is_stun_message
from tests.support.native_authenticated_browser import NativeCard, native_browser_server
from tests.support.shared_codec_peer import measure_tone
from tests.test_automation_originate_ha import PHONE_PASSWORD, assert_call_resources_released, lab as lab
from tests.test_local_redirect_ha import _source
from tests.test_native_browser_authorization_chromium_ha import (
    media_stats, native_local_accounts as native_local_accounts,
)
from tests.test_replaces_identity_ha import client_for, connect, reference, until
from tests.test_shared_account_codec_media_ha import measure_browser

pytestmark = [pytest.mark.ha, pytest.mark.browser_real]


def duplex_ready(state, call_id):
    card = state["card"]
    if (not card["audioReady"] or card["callId"] != call_id
            or card["localMediaCallId"] != call_id or len(state["active_media"]) != 1):
        return False
    socket_id = state["active_media"][0]
    if state["calls"].get(socket_id) != call_id:
        return False
    streams = {stream["direction"]: stream["bytes"] for stream in state["streams"]
        if stream["request_id"] == socket_id}
    tx, rx = (parse_audio_format_token(token) for token in state["formats"][socket_id])
    return (card["stats"].get("sent", 0) >= 40 and card["stats"].get("received", 0) >= 40
        and streams.get("tx", 0) >= 40 * tx.nominal_frame_bytes
        and streams.get("rx", 0) >= 40 * rx.nominal_frame_bytes)


async def send_tone(lab, client, audio, frequency, *, ssrc):
    sequence, timestamp = 0, 0
    while client.dialog is not None:
        dialog = client.dialog
        fmt = dialog.send_format
        assert fmt.encoding == "L16" and fmt.sample_rate == 16000 and fmt.channels == 1
        samples = [round(6000 * math.sin(2 * math.pi * frequency * (timestamp + index) / 16000))
                   for index in range(320)]
        packet = rtp.RtpPacket(fmt.payload_type, sequence, timestamp, ssrc, struct.pack("!320h", *samples))
        await lab.hass.loop.sock_sendto(audio, rtp.build_packet(packet),
            (dialog.remote_rtp_host, dialog.remote_rtp_port))
        sequence, timestamp = rtp.next_sequence(sequence), rtp.next_timestamp(timestamp, 320)
        await asyncio.sleep(.02)


async def received_tone(lab, client, audio, frequency):
    payloads = []
    async with asyncio.timeout(6):
        while len(payloads) < 40:
            raw = await lab.hass.loop.sock_recv(audio, 4096)
            if is_stun_message(raw):
                continue
            packet = rtp.parse_packet(raw)
            if packet.payload_type == client.dialog.recv_format.payload_type:
                payloads.append(packet.payload)
    samples = array("h")
    samples.frombytes(b"".join(payloads))
    if sys.byteorder == "little":
        samples.byteswap()
    return measure_tone(samples.tobytes(), 16000, frequency)


async def test_real_card_adopts_original_call_after_replaces_with_duplex_media(
    native_local_accounts, hass_client_no_auth, hass_admin_user, hass_access_token, tmp_path, caplog,
):
    caplog.set_level("WARNING", logger="aiohttp.access")
    caplog.set_level("WARNING", logger="homeassistant.components.websocket_api.http.connection")
    lab = native_local_accounts
    http = await native_browser_server(lab, hass_client_no_auth)
    endpoint = lab.runtime.endpoints.require("Office")
    card, spectator = NativeCard(), NativeCard()
    original_peer, original_audio = await _source(lab)
    consultation_peer, consultation_audio = await client_for(lab, "bedroom0", PHONE_PASSWORD)
    replacement_peer, replacement_audio = await client_for(lab, "local-origin", "fixture-source-password")
    observers, pumps = [], []
    finished_refer = asyncio.Event()
    evidence = {"witness": "native HA auth + Chromium + authenticated UDP Replaces + actual RTP",
        "refer_grant": "controlled existing grant", "physical_device": False,
        "sip_in_browser": False, "ready_bypassed": False}
    try:
        await card.start_native(http, tmp_path / "browser", hass_admin_user, hass_access_token,
            device_id=endpoint.ha_device_id, microphone_hz=650)
        await spectator.start_native(http, tmp_path / "spectator", hass_admin_user, hass_access_token,
            device_id=endpoint.ha_device_id, microphone_hz=850)
        observers.append(await connect(lab, original_peer, "bedroom0"))
        original = lab.calls.get_session(original_peer.dialog_ids.call_id)
        token = original.token
        # A legacy call-wide operator belongs to C1's previous source. The
        # answered Office participant has a different native HA user on C2.
        original_user = MockUser(name="Original call operator").add_to_hass(lab.hass)
        # Current routing may populate endpoint_id. Seed the unscoped ingress
        # through its typed owner; metadata is a read-only projection.
        original.update_participants(endpoint_id="")
        assert not original.metadata.get("endpoint_id")
        assert original.metadata["source_endpoint_id"] == "local-origin"
        lab.calls.bind_controller(original.call_id, user_id=original_user.id)
        consultation_task = asyncio.create_task(connect(lab, consultation_peer, "Office"))
        await card.command("wait-answer")
        await card.command("answer")
        observers.append(await consultation_task)
        consultation = lab.calls.get_session(consultation_peer.dialog_ids.call_id)
        pumps.append(asyncio.create_task(send_tone(lab, consultation_peer, consultation_audio, 450, ssrc=0x451)))
        before = await media_stats(card, lambda state: duplex_ready(state, consultation.call_id))
        document_id = before["card"]["mediaClientId"]
        assert document_id
        browser_leg = find_document_participant(consultation, endpoint.endpoint_id, media_client_id=document_id)
        assert browser_leg is not None and browser_leg.driver.current()
        browser_identity = (browser_leg.driver, browser_leg.media, document_audio_port(browser_leg))
        document_grant = consultation.controllers.document_grant_for(browser_leg.leg_id)
        assert document_grant is not None and document_grant.leg is browser_leg
        assert document_grant.document_id == document_id
        evidence["before"] = measure_browser(before, consultation.call_id, "rx", 450)
        key, _previous = reference(lab, consultation)
        referrer = sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(original.call_id))
        grant = prepare_replacement_grant(lab.runtime, original.call_id,
            SipReferTarget("sip:Office@127.0.0.1", key), referrer)
        transaction = asyncio.create_task(finished_refer.wait())
        observers.append(transaction)
        referrer._incoming_refer_task = transaction
        observers.append(await connect(lab, replacement_peer, "Office", key))
        pumps.append(asyncio.create_task(send_tone(lab, replacement_peer, replacement_audio, 550, ssrc=0x551)))
        await until(lambda: consultation.absorbed_into_call_id == original.call_id)
        finished_refer.set()
        await asyncio.wait_for(consultation.terminated.wait(), 4)
        after = await media_stats(card, lambda state: duplex_ready(state, original.call_id))
        assert lab.calls.get_session(original.call_id) is original and original.owns(token)
        assert set(lab.calls.sessions) == {original.call_id}
        assert find_document_participant(original, endpoint.endpoint_id,
            media_client_id=document_id, leg_id=browser_leg.leg_id) is browser_leg
        assert after["active_media"] != before["active_media"]
        assert (browser_leg.driver, browser_leg.media, document_audio_port(browser_leg)) == browser_identity
        assert browser_leg.driver.session is original and browser_leg.driver.current()
        assert original.controllers.document_grant_for(browser_leg.leg_id) is document_grant
        assert original.absorbed_call_ids == (consultation.call_id,)
        assert lab.calls.control_session(consultation.call_id) is None
        assert not grant.current()
        assert after["card"]["localMediaCallId"] == original.call_id
        assert after["card"]["mediaClientId"] == document_id
        assert after["media_connections"] == 2 and not after["errors"]
        assert original.controllers.user_id == original_user.id
        assert document_grant.user_id == hass_admin_user.id
        media_scope = {"endpoint_id": endpoint.endpoint_id,
            "media_client_id": document_id, "leg_id": browser_leg.leg_id,
            "document_scoped": True}
        assert await async_require_media_controller(lab.hass, lab.calls, original.call_id,
            hass_admin_user, **media_scope) == hass_admin_user.id
        with pytest.raises(Unauthorized):
            await async_require_media_controller(lab.hass, lab.calls, original.call_id,
                original_user, **media_scope)
        assert original.controllers.document_grant_for(browser_leg.leg_id) is document_grant
        watching = await spectator.command("stats")
        assert watching["card"]["mediaClientId"] != document_id
        assert watching["media_connections"] == 0 and not watching["card"]["localMediaCallId"]
        evidence.update(original_call_id=original.call_id, consultation_call_id=consultation.call_id,
            replacement_wire_call_id=replacement_peer.dialog_ids.call_id,
            browser_rx=measure_browser(after, original.call_id, "rx", 550),
            browser_tx=measure_browser(after, original.call_id, "tx", 650),
            sip_rx=await received_tone(lab, replacement_peer, replacement_audio, 650),
            native_auth=after["native_auth"], media_connections=after["media_connections"],
            call_controller_preserved=True, document_controller_preserved=True,
            call_controller_cannot_take_document_media=True)
        assert f"Office|{consultation.call_id}" not in lab.runtime.media.owners_for("audio")
        assert f"Office|{original.call_id}" in lab.runtime.media.owners_for("audio")
        stale = await card.command("control", command={"type": "call_service", "domain": "voip_stack",
            "service": "hangup", "service_data": {"device_id": endpoint.ha_device_id,
                                                       "call_id": consultation.call_id}})
        assert not stale["success"] and original.live
        # A camera addition is sent on the replacement UAS, although the
        # logical ID still names the now-retired first dialog. This audio-only
        # peer accepts the re-INVITE with m=video 0; the call must keep playing.
        from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
        from custom_components.voip_stack.ha.services.browser_video_intent import async_apply_send_video_intent
        lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
        lab.runtime.endpoints.update(endpoint.endpoint_id, capabilities=endpoint.capabilities | {"video"})
        lab.runtime.browser_phone_states[endpoint.endpoint_id]["send_video"] = True
        before_offer = replacement_peer.dialog
        source_audio = original.legs[replacement_peer.dialog_ids.call_id].media.audio
        source_transport = source_audio.stream.rtp_transport
        assert not await async_apply_send_video_intent(lab.hass, endpoint.endpoint_id, True)
        assert replacement_peer.dialog is not before_offer and replacement_peer.dialog is not None
        assert replacement_peer.dialog.call_id == replacement_peer.dialog_ids.call_id
        assert original.live and source_audio.stream.rtp_transport is source_transport
        assert lab.runtime.browser_phone_states[endpoint.endpoint_id]["video_failure_reason"] == "video_rejected"
        following = await media_stats(card, lambda state: duplex_ready(state, original.call_id)
            and state["active_media"] == after["active_media"]
            and state["card"]["stats"].get("received", 0) >= after["card"]["stats"]["received"] + 40)
        evidence["audio_after_video_refusal"] = measure_browser(following, original.call_id, "rx", 550)
        evidence["camera_offer_wire_call_id"] = replacement_peer.dialog.call_id
        await card.command("hangup")
        await asyncio.wait_for(original.terminated.wait(), 4)
        await until(lambda: not lab.runtime.media.owners_for("audio"))
        assert_call_resources_released(lab)
        evidence["quiescent"] = True
    finally:
        finished_refer.set()
        for task in pumps:
            task.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        for peer in (original_peer, consultation_peer, replacement_peer):
            await peer.close()
        for task in observers:
            if not task.done():
                task.cancel()
        await asyncio.gather(*observers, return_exceptions=True)
        await card.close()
        await spectator.close()
        for audio in (original_audio, consultation_audio, replacement_audio):
            audio.close()
        (tmp_path / "REPLACES_RETAINED_C1.json").write_text(json.dumps(evidence, indent=2))
