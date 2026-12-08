"""Injected audio admission preserves exact owners and rejects retirement.

Real codecs, CallLegs and SIP clients run without starting a UDP transport.
"""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.core.sdp_types import RtpPcmFormat
from custom_components.voip_stack.ha.composition.driver_composition import compose_leg_drivers
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.drivers.sip.audio_acquisition import SipAudioAcquisition
from custom_components.voip_stack.drivers.sip.dialog_signaling import ensure_leg_signaling
from custom_components.voip_stack.pbx.call.phases import LegPhase
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient, SipDialog

from .permanent_media_support import attach_runtime

pytestmark = pytest.mark.ha


@pytest.fixture
async def participant():
    registry = CallRegistry(allow_dark_sessions=True)
    hass = SimpleNamespace(data={}, loop=asyncio.get_running_loop())
    runtime = attach_runtime(hass, registry)
    compose_leg_drivers(hass, runtime)
    session = registry.upsert("public-call", state="in_call", owner="bridge")
    fmt = RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    client = SipCallClient(local_ip="127.0.0.1", local_name="owner",
        local_sip_port=5060, local_rtp_port=42000, call_id="sip-wire")
    client.dialog = SipDialog(target="peer", remote_host="127.0.0.1",
        remote_sip_port=5062, remote_rtp_host="127.0.0.1", remote_rtp_port=41000,
        local_rtp_port=42000, call_id="sip-wire", local_uri="sip:owner@example.invalid",
        remote_uri="sip:peer@example.invalid", send_format=fmt, recv_format=fmt)
    sip_calls.attach_sip_client(registry, session.call_id, "sip-wire", client,
        role="caller", state="in_call")
    leg = session.legs["sip-wire"]
    acquisition = SipAudioAcquisition(runtime.media_streams, registry,
        lambda value: ensure_leg_signaling(registry, value))
    try:
        yield SimpleNamespace(registry=registry, runtime=runtime, session=session,
            leg=leg, driver=leg.driver, client=client, acquisition=acquisition)
    finally:
        await registry.shutdown()
        assert not runtime.rtp_port_pool.snapshot().used_ports
        assert not runtime.rtp_port_pool.snapshot().lease_counts


async def test_composed_driver_reuses_the_exact_stream_codecs_and_lease(participant):
    state = participant
    audio = state.driver.acquire_audio()
    identity = (audio, audio.stream, audio.receiver, audio.encoder, audio.sender,
        state.leg.media, state.leg.accepted_media_receipt)
    leases = state.runtime.rtp_port_pool.snapshot().lease_counts
    assert state.client.audio_media is audio and state.leg.media.audio is audio
    assert state.leg.accepted_media_receipt.current
    assert state.runtime.media_streams.snapshot()[42000] is audio.stream
    assert audio.stream.rtp_transport is None and audio.stream.rtcp_transport is None
    assert state.driver.acquire_audio() is audio
    assert (audio, audio.stream, audio.receiver, audio.encoder, audio.sender,
        state.leg.media, state.leg.accepted_media_receipt) == identity
    assert state.runtime.rtp_port_pool.snapshot().lease_counts == leases


@pytest.mark.parametrize("drained", [False, True], ids=["closing", "closed"])
async def test_retiring_leg_cannot_allocate_audio_before_or_after_signal_drain(participant, drained):
    state = participant
    entered, release = asyncio.Event(), asyncio.Event()
    accepted = state.client.dialog

    async def signal_barrier(_reason):
        entered.set()
        await release.wait()

    closing = asyncio.create_task(state.leg.close("test retirement", before_signaling=signal_barrier))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert state.leg.phase is LegPhase.CLOSING
        if drained:
            release.set()
            await closing
            assert state.leg.phase is LegPhase.CLOSED
        with pytest.raises(RuntimeError, match="no current signaling leg"):
            state.acquisition.acquire_client(state.client, call_id=state.session.call_id,
                contract=accepted)
        assert state.client.audio_media is None and state.leg.media is None
        assert not state.runtime.media_streams.snapshot()
        assert not state.runtime.rtp_port_pool.snapshot().used_ports
        assert not state.runtime.rtp_port_pool.snapshot().lease_counts
    finally:
        release.set()
        await closing
