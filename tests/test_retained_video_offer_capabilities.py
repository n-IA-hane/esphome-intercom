"""Actual candidate codec planning over retained and native source capabilities.

No signaling socket, media worker or transcoder is started. The real SIP driver
supplies its public capabilities; only acquisition I/O and the final outgoing
client constructor are controlled. Native document inputs describe encoded
frames and do not inherit a retained peer's transcoding offer contract.
"""

from dataclasses import replace

from custom_components.voip_stack.core.codec_capabilities import codec_available
from custom_components.voip_stack.core.codec_policy import BASELINE_AUDIO_CODECS

from custom_components.voip_stack.pbx.call.phases import LegKind

import pytest

from .browser_outbound_test_inputs import browser_outbound as browser_outbound
from .voip_phase1_support import _load_intercom_module


async def retained_capabilities(builder, monkeypatch, *, send=None, receive=None):
    """Acquire real driver capabilities with controlled HA lookup and media I/O."""
    drivers = _load_intercom_module("drivers.sip.sip_participation_driver")
    connections = _load_intercom_module("ha.media.media_connections")
    negotiation = _load_intercom_module("ha.media.connection_negotiation")
    runtime_data = _load_intercom_module("ha.runtime.entry")
    registry = builder.runtime.sip
    session = registry.upsert("retained-source", state="in_call")
    leg = registry.add_leg(
        session.call_id,
        "retained-source-leg",
        kind=LegKind.SIP, role="caller",
        endpoint_id="retained-source-account",
        state="in_call",
    )
    jpeg = _load_intercom_module("core.sdp").RtpVideoFormat(
        payload_type=26,
        encoding="JPEG",
    )
    sdp = _load_intercom_module("core.sdp")
    uri = _load_intercom_module("core.sip").SipUri
    fmt = sdp.RtpPcmFormat(112, "L16", 16000, 1, 10)
    contract = _load_intercom_module("drivers.sip.sip_server_state").SipInvite(
        source_host="192.0.2.20", source_port=5060,
        request_uri=uri("pbx", "192.0.2.10"), caller_uri=uri("source", "192.0.2.20"),
        target="pbx", caller="source", call_id=leg.leg_id, cseq="1 INVITE", remote_sdp=b"",
        send_format=fmt, recv_format=fmt, send_formats=(fmt,), recv_formats=(fmt,),
        remote_rtp_host="192.0.2.20", remote_rtp_port=42000,
        video_format=send or jpeg, local_video_format=receive or send or jpeg,
        remote_video_rtp_host="192.0.2.20", remote_video_rtp_port=42002,
        initial_response_sent=True,
    )
    stream = _load_intercom_module("drivers.sip.media_stream").MediaStream(41000)
    audio = _load_intercom_module("drivers.sip.audio_media_leg").AudioMediaLeg(contract, stream)
    registry.attach_leg_media(session.call_id, leg.leg_id, "audio", audio)

    def current_runtime(hass):
        assert hass is builder.hass
        return builder.runtime

    monkeypatch.setattr(runtime_data, "require_runtime_data", current_runtime)
    monkeypatch.setattr(negotiation, "require_runtime_data", current_runtime)
    monkeypatch.setattr(connections, "require_runtime_data", current_runtime)
    driver = drivers.SipLegDriver(
        _load_intercom_module("ha.composition.driver_composition").compose_sip_leg_ports(builder.hass),
        registry,
        session,
        leg,
        local_ip=lambda: "127.0.0.1",
        incoming_invite=lambda _identity: contract,
    )
    leg.bind_driver(driver)
    try:
        source = await driver.acquire_source()
        assert source.audio_leg is audio and source.invite is contract
        assert leg.driver is driver and driver.current()
        assert leg.accepted_media_receipt.current
        return driver.media_capabilities
    finally:
        await audio.close()


def document_capabilities(builder, *, full):
    """Supply native encoded-frame formats without an RTP transport or dialog."""
    audio = builder.formats.AudioFormat(48000, "s16le", 1, 10)
    encodings = ("JPEG", "H264", "VP8") if full else ("JPEG",)
    formats = tuple(builder.video.FrameVideoFormat(name) for name in encodings)
    return builder.media.SourceMediaCapabilities(
        (audio,), (audio,), formats, formats,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["retained-sip", "document-jpeg", "document-native"])
@pytest.mark.parametrize("transcoding", [False, True], ids=["conversion-off", "conversion-on"])
@pytest.mark.parametrize("target", [None, "H264"], ids=["unknown-target", "h264-target"])
async def test_outgoing_video_offer_preserves_the_source_technical_contract(
    browser_outbound, monkeypatch, source, transcoding, target,
):
    builder = browser_outbound
    if source == "retained-sip":
        capabilities = await retained_capabilities(builder, monkeypatch)
    else:
        capabilities = document_capabilities(builder, full=source == "document-native")
    monkeypatch.setattr(builder, "source_capabilities", lambda **_arguments: capabilities)
    builder.runtime.transport_config[builder.config.CONF_VIDEO_TRANSCODING] = transcoding
    metadata = {} if target is None else {"sip_video_codec": target.lower()}
    captured = builder.capture(metadata=metadata, camera=True)
    offered = captured["video_formats"]
    names = {row.encoding for row in offered}
    if source == "retained-sip":
        expected = {"JPEG"}
        if transcoding:
            expected = {"H264"} if target == "H264" else {"JPEG", "H264"}
    elif source == "document-native":
        expected = {"H264"} if target == "H264" else {"JPEG", "H264", "VP8"}
    else:
        expected = set() if target == "H264" else {"JPEG"}
    assert names == expected
    assert captured["video_direction"] == ("sendrecv" if expected else "inactive")
    assert bool(captured["local_video_rtp_port"]) is bool(expected)
    assert all(row.direction == "sendrecv" for row in offered)
    for row in offered:
        if row.encoding == "H264":
            assert row.packetization_mode == 1
            if source == "document-native" and target is None:
                assert row.profile_level_id == {103: "42801f", 105: "42c028"}[row.payload_type]
            else:
                assert row.profile_level_id == "42c01f"
    assert captured["supported_send_rtp_formats"]
    assert captured["supported_recv_rtp_formats"]
    # This destination has no Contact audio evidence or configured PCM override.
    # Its automatic compressed baseline remains independent of source video.
    expected_audio = tuple(name for name in BASELINE_AUDIO_CODECS
                           if codec_available(name) and codec_available(name, receive=True))
    assert tuple(dict.fromkeys(row.encoding for row in captured["supported_send_rtp_formats"])) == expected_audio
    assert tuple(dict.fromkeys(row.encoding for row in captured["supported_recv_rtp_formats"])) == expected_audio
    # Video policy cannot rewrite or remove the independently valid audio plan.
    audio_only = builder.capture(metadata=metadata, camera=True, global_video=False)
    assert audio_only["video_formats"] == ()
    assert audio_only["local_video_rtp_port"] == 0
    assert audio_only["supported_send_rtp_formats"] == captured["supported_send_rtp_formats"]
    assert audio_only["supported_recv_rtp_formats"] == captured["supported_recv_rtp_formats"]


@pytest.mark.asyncio
async def test_retained_video_offer_preserves_directional_encoded_parameters(
    browser_outbound, monkeypatch,
):
    builder = browser_outbound
    sdp = _load_intercom_module("core.sdp")
    send = sdp.RtpVideoFormat(
        payload_type=111,
        encoding="H264",
        profile_level_id="42801e",
        packetization_mode=0,
        transport_profile="RTP/AVPF",
        rtcp_feedback=("nack pli",),
        max_framerate=7.5,
    )
    receive = replace(
        send,
        payload_type=112,
        profile_level_id="428015",
        sprop_parameter_sets="Z0IAH5WoFAFuQA==,aM4G4g==",
        max_framerate=10,
    )
    capabilities = await retained_capabilities(
        builder, monkeypatch, send=send, receive=receive,
    )
    monkeypatch.setattr(builder, "source_capabilities", lambda **_arguments: capabilities)
    builder.runtime.transport_config[builder.config.CONF_VIDEO_TRANSCODING] = False
    captured = builder.capture(camera=True)
    assert captured["video_formats"] == (replace(receive, max_framerate=7.5),)
    assert captured["video_direction"] == "sendrecv"
    assert send.max_framerate == 7.5
    assert receive.max_framerate == 10
    denied = builder.capture(camera=True, via_trunk=True, trunk_video=False)
    assert denied["video_formats"] == ()
    assert denied["local_video_rtp_port"] == 0
    assert denied["supported_send_rtp_formats"]
    assert denied["supported_recv_rtp_formats"]
