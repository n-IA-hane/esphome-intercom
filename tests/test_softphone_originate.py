"""Outbound media offers use the common SIP candidate builder.

HA origination/Plan entry contracts live in test_browser_origination_plan_ha;
these cases preserve the full codec and camera policy matrix at its real owner.
"""

import asyncio

import pytest

from .browser_outbound_test_inputs import browser_outbound as browser_outbound
from .voip_phase1_support import sdp, sip_client
from custom_components.voip_stack.pbx.plan.peer_media_profile import legacy_pcm_compatibility


@pytest.mark.parametrize(
    ('profile', 'camera', 'global_video', 'source_video', 'kind', 'peer_video', 'camera_allowed', 'expected'),
    [
        ('dahua', False, True, True, '', True, True, 'recvonly_mode0'),
        ('dahua', False, True, True, 'sip_account', True, True, 'recvonly_mode0'),
        ('dahua', True, True, True, '', True, True, 'sendrecv_mode1'),
        ('', False, True, True, '', True, True, 'recvonly_mode1'),
        ('', True, True, True, '', True, True, 'sendrecv_mode1'),
        ('dahua', False, False, True, '', True, True, 'audio_only'),
        ('dahua', False, True, False, '', True, True, 'audio_only'),
        ('dahua', False, True, True, 'sip_account', False, True, 'audio_only'),
        ('', True, True, True, 'esphome', False, True, 'audio_only'),
        ('', True, True, True, 'esphome', True, True, 'sendrecv_mode1'),
        # Diagnostic device kind cannot override an explicit peer profile.
        ('dahua', False, True, True, 'esphome', True, True, 'recvonly_mode0'),
        ('dahua', False, True, True, '', True, False, 'recvonly_mode0'),
        ('', True, True, True, '', True, False, 'recvonly_mode1'),
    ],
)
@pytest.mark.parametrize("video_codec", ["h264", "jpeg"])
@pytest.mark.asyncio
async def test_outgoing_peer_video_offer_respects_camera_and_capabilities(
    browser_outbound, profile, camera, global_video, source_video,
    kind, peer_video, camera_allowed, expected, video_codec,
):
    metadata = {"sip_profile": profile, "sip_video_codec": video_codec if peer_video else "",
        "registered": True, "capabilities": ["audio", "dtmf"] + (["video"] if peer_video else [])}
    if kind:
        metadata.update(endpoint_kind=kind, endpoint_id="destination")
    captured = browser_outbound.capture(metadata=metadata, kind=kind, peer_video=peer_video,
        camera=camera, global_video=global_video, source_video=source_video,
        camera_allowed=camera_allowed)
    await asyncio.sleep(0)
    if expected == "audio_only":
        assert captured["video_formats"] == ()
        assert captured["local_video_rtp_port"] == 0
        assert browser_outbound.video_allocations == []
    else:
        fmt, = captured["video_formats"]
        assert captured["local_video_rtp_port"] == 40002
        assert len(browser_outbound.video_allocations) == 1
        source_id, destination_id, _stream = browser_outbound.video_allocations[0]
        assert source_id == "source-call" and destination_id == captured["call_id"]
        assert fmt.encoding == video_codec.upper()
        assert captured["video_direction"] == ("sendrecv" if expected == "sendrecv_mode1" else "recvonly")
        if video_codec == "jpeg":
            assert fmt.payload_type == 26
        elif expected == "recvonly_mode0":
            assert fmt.packetization_mode == 0
            assert fmt.profile_level_id == "42001f"
            assert not fmt.level_asymmetry_allowed
        else:
            assert fmt.packetization_mode == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("via_trunk", [False, True])
@pytest.mark.parametrize("audio_choice,expect_pcm", [("auto", False), ("standard", False), ("pcm", True)])
async def test_static_dahua_contact_builds_full_offer_for_direct_and_trunk(
    browser_outbound, via_trunk, audio_choice, expect_pcm,
):
    if via_trunk:
        browser_outbound.runtime.trunk_config["trunk_audio_codecs"] = ["OPUS", "G722", "PCMA", "PCMU", "PCM"]
    captured = browser_outbound.capture(metadata={"sip_profile": "dahua", "dahua_audio": audio_choice},
        via_trunk=via_trunk)
    await asyncio.sleep(0)
    assert captured["include_dahua_pcm"] is expect_pcm
    assert captured["supported_send_rtp_formats"] and captured["supported_recv_rtp_formats"]
    assert any(fmt.sample_rate == 16000 and fmt.frame_ms == 20 for fmt in captured["supported_send_formats"])
    assert captured["peer_user_agent"] == ""
    client = sip_client.SipCallClient(**captured)
    try:
        client._prepare_initial_offer(delayed_offer=False, audio_direction="sendrecv")
        offer = client._local_sdp_body
    finally:
        await client.close()
    audio = sdp.offered_pcm_formats(offer, optional_mappings=legacy_pcm_compatibility(True).optional_mappings)
    assert any(fmt.encoding == "PCMU" for fmt in audio)
    assert any(fmt.encoding == "PCMA" for fmt in audio)
    # This trunk allows legacy PCM but excludes L16/L24. The direct explicit
    # PCM profile retains its full native catalog, including standard L16.
    assert any(fmt.encoding == "L16" and fmt.sample_rate == 16000 for fmt in audio) is (expect_pcm and not via_trunk)
    assert any(fmt.encoding == "PCM" for fmt in audio) is expect_pcm
    assert "a=ptime:20\r\n" in offer
    assert sdp.parse_video_sdp(offer)["direction"] == "recvonly"
    assert "packetization-mode=0" in offer
    assert "profile-level-id=42001f" in offer


@pytest.mark.asyncio
async def test_default_trunk_filter_keeps_declared_dahua_pcm_geometry(browser_outbound):
    from custom_components.voip_stack.core.codec_policy import DEFAULT_AUDIO_CODECS

    captured = browser_outbound.capture(metadata={"sip_profile": "dahua", "dahua_audio": "pcm"},
        via_trunk=True)
    assert captured["codec_policy"].audio == DEFAULT_AUDIO_CODECS
    client = sip_client.SipCallClient(**captured)
    try:
        client._prepare_initial_offer(delayed_offer=False, audio_direction="sendrecv")
        audio = sdp.offered_pcm_formats(client._local_sdp_body,
            optional_mappings=legacy_pcm_compatibility(True).optional_mappings)
    finally:
        await client.close()
    assert any(fmt.encoding == "L16" and fmt.sample_rate == 16000 for fmt in audio)
    assert {"PCMA", "PCMU", "PCM"} <= {fmt.encoding for fmt in audio}


@pytest.mark.asyncio
@pytest.mark.parametrize("allow_video", [True, False])
async def test_trunk_video_reception_is_independent_from_camera_capture(browser_outbound, allow_video):
    captured = browser_outbound.capture(via_trunk=True, trunk_video=allow_video)
    await asyncio.sleep(0)
    assert bool(captured["video_formats"]) is allow_video
    assert captured["local_video_rtp_port"] == (40002 if allow_video else 0)
    assert captured["video_direction"] == ("recvonly" if allow_video else "inactive")
    assert captured["include_dahua_pcm"] is False
    assert captured["supported_send_rtp_formats"] and captured["supported_recv_rtp_formats"]
    assert any(fmt.sample_rate == 16000 and fmt.frame_ms == 20 for fmt in captured["supported_send_formats"])
    if not allow_video:
        assert browser_outbound.video_allocations == []
