"""Permanent media indexing participates in the same outer publication journal."""

import asyncio
from custom_components.voip_stack.drivers.sip.calls import SipClientBinding
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.support.module_loader import load_voip_stack_module


registry_module = load_voip_stack_module("pbx.runtime.registry")
session_module = load_voip_stack_module("pbx.call.session")
audio_module = load_voip_stack_module("drivers.ws.frame_audio_port")
video_module = load_voip_stack_module("drivers.ws.frame_video_port")
AudioFormat = load_voip_stack_module("core.audio_format").AudioFormat


pytestmark = pytest.mark.unit


def audio_port():
    return audio_module.FrameAudioPort(input_format=AudioFormat(48000, "s16le", 1, 10),
                                      output_format=AudioFormat(16000, "s16le", 1, 20))


def sip_audio_input(wire_id):
    from tests.accepted_sip_test_inputs import accepted_sip_client, AudioMediaLeg, MediaStream

    client = accepted_sip_client(wire_id)
    return client, AudioMediaLeg(client.dialog, MediaStream(client.dialog.local_rtp_port))


def failed_projection(_session):
    raise ValueError("projection failed after media ownership changed")


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_participation", [False, True])
async def test_failed_attachment_retires_exact_index_without_closing_borrowed_port(existing_participation):
    registry = registry_module.CallRegistry()
    registry.activate()
    session = registry.upsert("source", state="ringing")
    leg_id = "browser:document"
    leg = (registry.add_leg(session.call_id, leg_id, kind=LegKind.BROWSER, role="ha_softphone", state="ringing")
           if existing_participation else None)
    previous_resources = tuple(session.resources)
    port = audio_port()
    registry.capture_view_facts = failed_projection

    with pytest.raises(ValueError, match="projection failed"):
        registry.attach_leg_media(session.call_id, leg_id, "audio", port)

    assert registry.get_leg_media(session.call_id, leg_id) is None
    assert not registry.media_legs and not registry._pending_media_legs
    assert tuple(session.resources) == previous_resources
    assert leg is None or leg.media is None
    assert not port.closed and not port.quiesced
    registry.capture_view_facts = None
    await port.close()
    await registry.shutdown()


@pytest.mark.asyncio
async def test_outer_publication_failure_detaches_new_owner_before_same_identity_is_reused():
    registry = registry_module.CallRegistry()
    registry.activate()
    session = registry.upsert("source", state="ringing")
    leg_id = "browser:document"
    port = audio_port()

    with pytest.raises(ValueError, match="projection failed"):
        with session_module.SessionHandoff(registry, session):
            registry.add_leg(session.call_id, leg_id, kind=LegKind.BROWSER, role="ha_softphone", state="ringing")
            owner = registry.attach_leg_media(session.call_id, leg_id, "audio", port)
            assert owner.audio is port
            registry.capture_view_facts = failed_projection

    assert leg_id not in session.legs
    assert not registry.media_legs and not registry._pending_media_legs
    assert owner.audio is None
    registry.capture_view_facts = None
    replacement = audio_port()
    registry.add_leg(session.call_id, leg_id, kind=LegKind.BROWSER, role="ha_softphone", state="ringing")
    replacement_owner = registry.attach_leg_media(session.call_id, leg_id, "audio", replacement)
    assert replacement_owner is not owner
    await owner.close()
    await port.close()
    assert registry.get_leg_media(session.call_id, leg_id) is replacement_owner
    assert replacement_owner.audio is replacement and not replacement.closed
    await registry.shutdown()
    assert replacement.closed


@pytest.mark.asyncio
async def test_failed_optional_stream_attachment_preserves_live_audio_owner():
    registry = registry_module.CallRegistry()
    registry.activate()
    session = registry.upsert("source", state="in_call")
    leg = registry.add_leg(session.call_id, "browser:document", kind=LegKind.BROWSER, role="ha_softphone", state="in_call")
    audio, video = audio_port(), video_module.FrameVideoPort()
    owner = registry.attach_leg_media(session.call_id, leg.leg_id, "audio", audio)
    registry.capture_view_facts = failed_projection

    with pytest.raises(ValueError, match="projection failed"):
        registry.attach_leg_media(session.call_id, leg.leg_id, "video", video)

    assert leg.media is owner
    assert registry.get_leg_media(session.call_id, leg.leg_id) is owner
    assert owner.audio is audio and owner.video is None
    assert not audio.closed and not audio.quiesced
    await video.close()
    registry.capture_view_facts = None
    await registry.shutdown()
    assert audio.closed


@pytest.mark.asyncio
async def test_outer_rollback_restores_prepared_media_reservation_before_leg_publication():
    registry = registry_module.CallRegistry()
    registry.activate()
    session = registry.upsert("source", state="ringing")
    leg_id = "browser:document"
    port = audio_port()
    owner = registry.attach_leg_media(session.call_id, leg_id, "audio", port)
    reservation = next(item for item in session.resources if item.value is owner)
    pending = dict(registry._pending_media_legs)

    with pytest.raises(ValueError, match="projection failed"):
        with session_module.SessionHandoff(registry, session):
            registry.add_leg(session.call_id, leg_id, kind=LegKind.BROWSER, role="ha_softphone", state="ringing")
            assert not registry._pending_media_legs
            assert reservation not in session.resources
            registry.capture_view_facts = failed_projection

    assert leg_id not in session.legs
    assert registry._pending_media_legs == pending
    assert sum(item is reservation for item in session.resources) == 1
    assert registry.get_leg_media(session.call_id, leg_id) is owner
    assert owner.audio is port and not port.closed
    registry.capture_view_facts = None
    await registry.shutdown()
    assert port.closed


@pytest.mark.asyncio
async def test_sip_driver_restores_its_exact_client_reference_when_outer_publication_fails():
    from tests.permanent_media_support import sip_leg_ports
    driver_module = load_voip_stack_module("drivers.sip.sip_participation_driver")
    registry = registry_module.CallRegistry()
    registry.activate()
    session = registry.upsert("source", state="ringing")
    client, port = sip_audio_input("peer")
    registry.observe_leg(session.call_id, "peer", kind=LegKind.SIP, role="callee", state="ringing", bind_signaling=SipClientBinding(client))
    leg = session.legs["peer"]
    driver = leg.bind_driver(driver_module.SipLegDriver(sip_leg_ports(registry), registry, session, leg,
        local_ip=lambda: "127.0.0.1", incoming_invite=lambda _identity: None))

    def reject(_session):
        assert client.audio_media is port
        assert driver.answered  # Peer accepted before the common bridge publication.
        raise ValueError("projection failed after driver binding")

    registry.capture_view_facts = reject
    with pytest.raises(ValueError, match="after driver binding"):
        registry.attach_leg_media(session.call_id, leg.leg_id, "audio", port)
    assert client.audio_media is None
    assert leg.media is None and not registry.media_legs
    assert not port.closed
    registry.capture_view_facts = None
    await port.close()
    await registry.shutdown()


@pytest.mark.asyncio
async def test_media_prepared_before_sip_participation_binds_to_the_same_permanent_driver():
    from tests.permanent_media_support import sip_leg_ports
    driver_module = load_voip_stack_module("drivers.sip.sip_participation_driver")
    registry = registry_module.CallRegistry()
    registry.activate()
    session = registry.upsert("source", state="ringing")
    client, port = sip_audio_input("peer")
    media = registry.attach_leg_media(session.call_id, "peer", "audio", port)
    registry.leg_driver_factory = lambda owner, leg: driver_module.SipLegDriver(
        sip_leg_ports(registry), registry, owner, leg, local_ip=lambda: "127.0.0.1", incoming_invite=lambda _identity: None)
    registry.observe_leg(session.call_id, "peer", kind=LegKind.SIP, role="callee", state="ringing", bind_signaling=SipClientBinding(client))
    leg = session.legs["peer"]
    assert leg.media is media and client.audio_media is port
    driver = leg.driver
    registry.observe_leg(session.call_id, "peer", kind=LegKind.SIP, role="callee", state="in_call")
    assert leg.driver is driver and client.audio_media is port
    assert not registry._pending_media_legs
    await registry.shutdown()
    assert port.closed


def test_connected_identity_is_published_only_after_outer_commit_for_a_current_attachment():
    transactions = load_voip_stack_module("core.transactions")
    signaling = load_voip_stack_module("drivers.sip.dialog_signaling")
    published = []
    strategy = signaling.MediaStrategy(publish_identity=lambda: published.append("connected"))
    attachment = SimpleNamespace(current=True, signaling=strategy)
    prepared = SimpleNamespace(attachment=attachment)
    with pytest.raises(ValueError, match="outer rejected"):
        with transactions.MutationJournal():
            signaling.publish_connection_identity((prepared, prepared))
            assert published == []
            raise ValueError("outer rejected")
    assert published == []
    with transactions.MutationJournal():
        signaling.publish_connection_identity((prepared, prepared))
        assert published == []
    assert published == ["connected"]
    with transactions.MutationJournal():
        signaling.publish_connection_identity((prepared,))
        attachment.current = False
    assert published == ["connected"]


@pytest.mark.asyncio
async def test_retirement_unindexes_exact_owner_and_rollback_preserves_it_before_reuse():
    leg_ownership = load_voip_stack_module("pbx.call.participation")
    registry = registry_module.CallRegistry()
    registry.activate()
    session = registry.upsert("source", state="in_call")
    leg_id = "browser:document"
    leg = registry.add_leg(session.call_id, leg_id, kind=LegKind.BROWSER, role="ha_softphone", state="in_call")
    port = audio_port()
    media = registry.attach_leg_media(session.call_id, leg_id, "audio", port)
    retirement = object()

    with pytest.raises(ValueError, match="projection failed"):
        with session_module.SessionHandoff(registry, session):
            leg_ownership.commit_leg_retirement(registry, session, leg, retirement,
                name="retired:document", closer=leg.close)
            assert registry.get_leg_media(session.call_id, leg_id) is None
            assert not port.closed
            registry.capture_view_facts = failed_projection
    assert session.legs[leg_id] is leg
    assert registry.get_leg_media(session.call_id, leg_id) is media
    assert not port.closed and not media.closed
    registry.capture_view_facts = None

    with session_module.SessionHandoff(registry, session):
        leg_ownership.commit_leg_retirement(registry, session, leg, retirement,
            name="retired:document", closer=leg.close)
    successor = registry.add_leg(session.call_id, leg_id, kind=LegKind.BROWSER, role="ha_softphone", state="in_call")
    next_port = audio_port()
    next_media = registry.attach_leg_media(session.call_id, leg_id, "audio", next_port)
    assert next_media is not media and successor is not leg
    await leg.close("forwarded")
    assert registry.get_leg_media(session.call_id, leg_id) is next_media
    assert next_media.audio is next_port and not next_port.closed
    await registry.shutdown()
    assert port.closed and next_port.closed
