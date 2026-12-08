"""Real SIP codecs and native frame ports feed the same accepted-media owner.

Sockets are never started here. The signaling boundary stores exact accepted
descriptions; network interoperation remains the separately executed HA lane.
"""

from custom_components.voip_stack.drivers.sip.calls import SipClientBinding
from custom_components.voip_stack.drivers.ws.frame_ports import bind_document_audio, bind_document_video, document_audio_port


import asyncio
from dataclasses import replace

import pytest

from custom_components.voip_stack.drivers.sip.audio_media_leg import AudioMediaLeg
from custom_components.voip_stack.ha.presentation.call_presentation import accepted_media_view
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.sdp import RtpPcmFormat, RtpVideoFormat
from custom_components.voip_stack.drivers.ws.hold import adopt_document_media
from custom_components.voip_stack.drivers.sip.hold import PreparedSipHold
from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
from custom_components.voip_stack.drivers.ws.frame_video_port import FrameVideoPort
from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated
from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_client_types import SipDialog
from custom_components.voip_stack.drivers.sip.sip_participation_driver import SipLegDriver
from custom_components.voip_stack.drivers.ws.web_participation_driver import WebLegDriver

pytestmark = pytest.mark.ha


def dialog():
    fmt = RtpPcmFormat(8, "PCMA", 8000, 1, 20)
    return SipDialog(target="peer", remote_host="127.0.0.1", remote_sip_port=5060,
        remote_rtp_host="127.0.0.1", remote_rtp_port=41000, local_rtp_port=42000,
        call_id="sip-wire", local_uri="sip:local@example.invalid",
        remote_uri="sip:peer@example.invalid", send_format=fmt, recv_format=fmt)


def sip_participant(registry, session):
    from tests.permanent_media_support import sip_leg_ports
    contract = dialog()
    signal = SipCallClient(local_ip="127.0.0.1", local_name="hold-peer",
        local_sip_port=0, local_rtp_port=contract.local_rtp_port)
    signal.dialog = contract
    registry.observe_leg(session.call_id, contract.call_id, kind=LegKind.SIP, role="callee",
        state="in_call", bind_signaling=SipClientBinding(signal), sip_call_id=contract.call_id, endpoint_id="sip-peer")
    leg = session.legs[contract.call_id]
    driver = leg.bind_driver(SipLegDriver(sip_leg_ports(registry), registry, session, leg,
        local_ip=lambda: "127.0.0.1", incoming_invite=lambda _wire: None))
    stream = MediaStream(contract.local_rtp_port)
    audio = AudioMediaLeg(contract, stream)
    registry.attach_leg_media(session.call_id, leg.leg_id, "audio", audio)
    return driver, signal, audio


@pytest.mark.asyncio
async def test_complete_accepted_audio_survives_optional_failure_and_late_discard():
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("public-call", state="in_call", owner="bridge")
    driver, signal, audio = sip_participant(registry, session)
    port, sender, media = audio.stream, audio.sender, driver.leg.media
    old_contract = audio.contract
    old_receipt = driver.leg.accepted_media_receipt
    fmt = RtpPcmFormat(0, "PCMU", 8000, 1, 10)
    actual = replace(signal.dialog, send_format=fmt, recv_format=fmt,
        remote_rtp_port=41100, remote_audio_rtcp_port=41101,
        local_audio_direction="recvonly", remote_audio_direction="sendonly",
        send_dtmf_payload_type=101, dtmf_payload_type=101,
        dtmf_events=frozenset({1, 2, 3}), audio_rtcp_allowed=False)
    preparation = PreparedSipHold(driver, audio, actual)
    try:
        preparation.commit()
        assert driver.leg.accepted_media_receipt is old_receipt
        signal.dialog = actual
        preparation.commit_accepted(actual)
        receipt = driver.leg.accepted_media_receipt
        assert receipt.current and receipt is not old_receipt
        assert receipt.accepted.remotely_held and not receipt.accepted.locally_held
        assert audio.contract == audio_contract_from_negotiated(actual)
        assert audio.contract is not old_contract
        # A failed optional consumer and its stale discard cannot roll back
        # the accepted codec/ptime, target, DTMF, directions or RTCP policy.
        preparation.discard()
        await preparation.retire()
        assert audio.contract == audio_contract_from_negotiated(actual)
        assert audio.stream is port and audio.sender is sender and driver.leg.media is media
        assert audio.remote_port == 41100 and audio.contract.send_format.frame_ms == 10
        assert audio.contract.dtmf_payload_type == 101 and not audio.contract.audio_rtcp_allowed
        assert receipt.current and not port.closed
    finally:
        preparation.discard()
        await registry.shutdown()


@pytest.mark.asyncio
async def test_accepted_replacement_quiesces_old_reorder_before_deferred_codec_drain():
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("public-call", state="in_call", owner="bridge")
    driver, signal, audio = sip_participant(registry, session)
    previous = audio.receiver
    observed, deferred = [], []
    previous.add_pcm_observer(lambda pcm, fmt: observed.append((pcm, fmt)))
    previous.set_reorder_callback(deferred.extend)

    def packet(sequence, *, payload_type=8):
        return rtp.RtpPacket(payload_type=payload_type, sequence=sequence,
            timestamp=sequence * 160, ssrc=7, marker=False, payload=b"\xd5" * 160)

    assert previous.decode_rtp(packet(0))
    assert previous.decode_rtp(packet(2)) == []
    deadline = previous.pending_reorder_deadline
    assert deadline is not None and len(observed) == 1
    fmt = RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    actual = replace(signal.dialog, send_format=fmt, recv_format=fmt)
    preparation = PreparedSipHold(driver, audio, actual)
    try:
        preparation.commit()
        assert audio.receiver is not previous
        assert previous.pending_reorder_deadline is None
        assert not previous.has_pending_media
        assert previous.flush_pending(deadline + 1) == []
        assert not deferred and len(observed) == 1
        # The successor retains the same recording subscription. Its own
        # actual packets still reach that subscription before owner drain.
        assert audio.receiver.decode_rtp(packet(3, payload_type=0))
        assert len(observed) == 2
        signal.dialog = actual
        preparation.commit_accepted(actual)
        await preparation.retire()
        assert not deferred and len(observed) == 2
    finally:
        preparation.discard()
        await registry.shutdown()


@pytest.mark.asyncio
async def test_actual_answer_mismatch_cannot_publish_incomplete_facts():
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("public-call", state="in_call", owner="bridge")
    driver, signal, audio = sip_participant(registry, session)
    previous = driver.leg.accepted_media_receipt
    proposed = replace(signal.dialog, remote_rtp_port=41100)
    preparation = PreparedSipHold(driver, audio, proposed)
    try:
        preparation.commit()
        with pytest.raises(RuntimeError, match="complete accepted answer"):
            preparation.commit_accepted(replace(proposed, remote_rtp_port=41200))
        assert driver.leg.accepted_media_receipt is previous
        assert audio.contract == audio_contract_from_negotiated(proposed)
    finally:
        preparation.discard()
        await registry.shutdown()


@pytest.mark.asyncio
async def test_live_dialog_direction_cannot_change_committed_endpoint_hold():
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("public-call", state="in_call", owner="bridge")
    sip_driver, signal, audio = sip_participant(registry, session)
    registry.observe_leg(session.call_id, "browser:document", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
        state="in_call", endpoint_id="document")
    browser = session.legs["browser:document"]
    assert browser.kind is LegKind.BROWSER
    frames = FrameAudioPort(input_format=AudioFormat(48000, "s16le", 1, 10),
        output_format=AudioFormat(48000, "s16le", 1, 20))
    bind_document_audio(browser, frames)
    web_driver = browser.bind_driver(WebLegDriver(None, registry, session, browser))
    registry.attach_leg_media(session.call_id, browser.leg_id, "audio", frames)
    adopt_document_media(web_driver)
    try:
        before = session.committed_state
        signal.dialog = replace(signal.dialog,
            remote_audio_direction="sendonly", local_audio_direction="recvonly")
        assert not accepted_media_view(session, sip_driver.leg).held
        assert accepted_media_view(session, browser).audio_direction == "sendrecv"
        assert session.committed_state is before
        accepted = PreparedSipHold(sip_driver, audio, signal.dialog)
        accepted.commit()
        accepted.commit_accepted(signal.dialog)
        assert accepted_media_view(session, sip_driver.leg).held
        assert accepted_media_view(session, browser).audio_direction == "recvonly"
        assert not accepted_media_view(session, browser).held
        assert browser.accepted_media.audio.remote == "sendrecv"
        await accepted.retire()
        await asyncio.sleep(0)
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_document_camera_direction_is_independent_of_accepted_sip_audio_hold():
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("public-call", state="in_call", owner="bridge")
    sip_driver, signal, audio = sip_participant(registry, session)
    registry.observe_leg(session.call_id, "browser:document", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
        state="in_call", endpoint_id="document")
    browser = session.legs["browser:document"]
    bind_document_audio(browser, FrameAudioPort(input_format=AudioFormat(48000, "s16le", 1, 10),
        output_format=AudioFormat(48000, "s16le", 1, 20)))
    frames = bind_document_video(browser, FrameVideoPort())
    web_driver = browser.bind_driver(WebLegDriver(None, registry, session, browser))
    registry.attach_leg_media(session.call_id, browser.leg_id, "audio", document_audio_port(browser))
    video = RtpVideoFormat(103, encoding="H264", packetization_mode=1)
    registry.attach_leg_media(session.call_id, sip_driver.leg_id, "video", MediaStream(42102))
    actual = replace(signal.dialog, local_audio_direction="recvonly",
        remote_audio_direction="sendonly", video_format=video,
        local_video_format=video, local_video_direction="sendrecv",
        remote_video_rtp_port=41102, local_video_rtp_port=42102)
    hold = PreparedSipHold(sip_driver, audio, actual)
    try:
        hold.commit()
        signal.dialog = actual
        hold.commit_accepted(actual)
        with SessionHandoff(registry, session):
            frames.configure("recvonly")
            adopt_document_media(web_driver)
        view = accepted_media_view(session, browser)
        assert view.audio_direction == "recvonly" and not view.held
        assert view.video_direction == "recvonly" and view.receives_video
        assert accepted_media_view(session, sip_driver.leg).video_direction == "sendrecv"
        frames.configure("sendonly")
        assert accepted_media_view(session, browser).video_direction == "recvonly"
        adopt_document_media(web_driver)
        view = accepted_media_view(session, browser)
        assert view.video_direction == "sendonly" and not view.receives_video
        assert view.audio_direction == "recvonly"
        await hold.retire()
    finally:
        hold.discard()
        await registry.shutdown()
