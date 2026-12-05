"""Prepared relay codecs are released without retiring the live generation."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.sip import calls as sip_calls


from dataclasses import replace

import pytest

from custom_components.voip_stack.drivers.sip import audio_media_leg, sip_rtp_bridge
from custom_components.voip_stack.ha.media import bridge_media_updates as bridge_media_updates
from .permanent_media_support import make_audio_leg, make_memory_relay, close_relay
from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from . import test_automation_originate_ha as automation_fixtures
from .test_dialog_payload_lifetime_ha import dialog

lab = automation_fixtures.lab
pytestmark = pytest.mark.ha


def peer(fmt):
    return sip_rtp_bridge.RtpPeer("127.0.0.1", 40000, fmt.payload_type,
        fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt,
        inbound_rtp_formats=(fmt,), outbound_rtp_formats=(fmt,))


def retain_preparations(monkeypatch, relay, side="right"):
    states = []
    leg = getattr(relay, side + "_media")
    build = leg.prepare_media_update

    def capture(contract, **options):
        state = build(contract, **options)
        states.append(state)
        return state

    monkeypatch.setattr(leg, "prepare_media_update", capture)
    return states


def native_contexts(state):
    return [state.encoder._codec] if state.encoder._codec is not None else []


@pytest.mark.parametrize("outcome", ["discard", "stale", "opposite_changed", "commit"])
async def test_prepared_native_codec_lifetime_is_independent_of_live_audio(monkeypatch, outcome):
    original = sdp.RtpPcmFormat(110, "G726-32", 8000, 1, 20)
    linear = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    proposed = sdp.RtpPcmFormat(111, "G726-24", 8000, 1, 20)
    relay = make_memory_relay(peer(original), peer(linear))
    live_encoder = relay.left_encoder
    def observer(*_args):
        pass
    relay.left_decoder._pcm_observers[observer] = None
    states = retain_preparations(monkeypatch, relay)
    update = relay.prepare_peer_reconfiguration("right", peer(proposed))
    candidate = states[0]
    native = native_contexts(candidate)
    # Only the revised leg constructs a candidate codec. The opposite codec
    # remains live and is never rebuilt by a graph update.
    assert len(native) == 1 and all(codec._context is not None for codec in native)
    try:
        if outcome == "discard":
            update.discard()
            update.discard()
            assert relay.left_encoder is live_encoder
        elif outcome == "stale":
            relay.reconfigure_peer("right", peer(replace(linear, payload_type=97, sample_rate=8000)))
            with pytest.raises(RuntimeError, match="stale"):
                update()
        elif outcome == "opposite_changed":
            relay.reconfigure_peer("left", peer(sdp.RtpPcmFormat(112, "G726-40", 8000, 1, 20)))
            update()
            update.discard()
            assert relay.right_encoder is candidate.encoder
        else:
            update()
            update.discard()
            assert relay.right_encoder is candidate.encoder
        assert all((codec._context is not None) == (outcome in {"commit", "opposite_changed"}) for codec in native)
        assert observer in relay.left_decoder._pcm_observers
        assert relay.left_encoder._codec._context is not None
        assert relay.left_encoder.encode(bytes(relay.left_encoder.input_format.nominal_frame_bytes))
    finally:
        update.discard()
        await close_relay(relay)
    assert all(codec._context is None for codec in native)


async def test_partial_codec_construction_failure_closes_already_prepared_native_state(monkeypatch):
    original = sdp.RtpPcmFormat(110, "G726-32", 8000, 1, 20)
    linear = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    relay = make_memory_relay(peer(original), peer(linear))
    constructor = audio_media_leg.RtpPayloadEncoder
    created = []

    def capture_encoder(fmt, **options):
        encoder = constructor(fmt, **options)
        created.append(encoder)
        return encoder

    def fail_later_stage(_contract):
        raise ValueError("candidate RTCP stage failed after codec construction")

    monkeypatch.setattr(audio_media_leg, "RtpPayloadEncoder", capture_encoder)
    monkeypatch.setattr(relay.right_media, "_prepare_rtcp", fail_later_stage)
    try:
        with pytest.raises(ValueError, match="candidate RTCP"):
            relay.prepare_peer_reconfiguration("right", peer(sdp.RtpPcmFormat(111, "G726-24", 8000, 1, 20)))
        assert len(created) == 1 and created[0]._codec._context is None
        assert relay.left_encoder._codec._context is not None
        assert relay.left_encoder.encode(bytes(320))
        assert relay.right_encoder.fmt is linear
    finally:
        await close_relay(relay)


@pytest.mark.parametrize("rejection", ["rollback", "video_disabled"])
async def test_preparing_dialog_owner_settles_native_audio_on_rollback_or_optional_video_decline(lab, monkeypatch, rejection):
    linear = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    original = sdp.RtpPcmFormat(110, "G726-32", 8000, 1, 20)
    proposed = sdp.RtpPcmFormat(111, "G726-24", 8000, 1, 20)
    previous = dialog(original, original)
    candidate = dialog(proposed, proposed)
    from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay
    relay = SipRtpRelay(left_media=make_audio_leg(peer(linear)),
        right_media=make_audio_leg(peer(original), contract=audio_contract_from_negotiated(previous)))
    lab.calls.upsert(previous.call_id, state="in_call", owner="sip_bridge")
    lab.calls.attach_relay(previous.call_id, relay)
    client = SipCallClient(local_ip="127.0.0.1", local_name="HA", local_sip_port=0, local_rtp_port=0)
    client.dialog = previous
    client.dialog_ids.call_id = previous.call_id
    sip_calls.attach_sip_client(lab.calls, previous.call_id, previous.call_id, client)
    lab.calls.attach_leg_media(previous.call_id, previous.call_id, "audio", relay.right_media)
    lab.calls.add_leg(previous.call_id, "source-fixture", kind=LegKind.SIP, role="caller", state="in_call")
    lab.calls.attach_leg_media(previous.call_id, "source-fixture", "audio", relay.left_media)
    from custom_components.voip_stack.ha.media.media_signaling import prepare_bridge_audio_strategies
    relay.prepare_signaling(lambda prepared: prepare_bridge_audio_strategies(
        lab.hass, previous.call_id, prepared, "source-fixture", previous.call_id))
    await relay.start()
    states = retain_preparations(monkeypatch, relay)
    if rejection == "video_disabled":
        candidate.video_format = sdp.RtpVideoFormat(96)
    try:
        result = await client.on_media_update(previous, candidate, "INVITE")
        native = [codec for state in states for codec in native_contexts(state)]
        assert native and result is not None
        if rejection == "rollback":
            assert len(native) == 1 and result.rollback is not None
            assert native[0]._context is not None
            await result.rollback()
            await result.rollback()
            assert all(codec._context is None for codec in native)
            assert relay.right_encoder.fmt is original
        else:
            # Unavailable optional video is declined in the answer; the offered
            # viable audio still commits. The abandoned video candidate owns
            # no native context after the audio-only preparation replaces it.
            assert result.media_contract.video_format is None
            assert result.answer_video_rtp_port == 0
            await result.commit()
            assert relay.right_encoder.fmt == proposed
            assert sum(codec._context is not None for codec in native) == 1
            assert relay.right_encoder._codec in native
        assert relay.right_encoder._codec._context is not None
        assert relay.right_encoder.encode(bytes(320))
    finally:
        await client.close()
        await close_relay(relay)
    assert all(codec._context is None for codec in native)
