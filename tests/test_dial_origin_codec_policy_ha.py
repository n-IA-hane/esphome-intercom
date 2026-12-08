"""Routing origin facts do not override automatic media or trunk allowlists.

Configuration, routing, Call ownership, SIP client construction and media-format
selection are production collaborators. Only RTP reservation binding is an
in-memory boundary; no INVITE, socket, PCM or interoperability claim is made.
"""

from __future__ import annotations

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from dataclasses import FrozenInstanceError, dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.config_entries import ConfigSubentry
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.core.codec_policy import BASELINE_AUDIO_CODECS, DEFAULT_AUDIO_CODECS, available_audio_codecs
from custom_components.voip_stack.ha.composition.routing.endpoint_dialing import EndpointDialer, OutboundLegPolicy
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
from custom_components.voip_stack.ha.composition.routing.forward_group import ForwardGroup
from custom_components.voip_stack.ha.composition.routing.forward_operation import ForwardOperation
from custom_components.voip_stack.pbx.dial.forward_plan import ForwardPlan
from custom_components.voip_stack.ha.composition.forward_runtime import (
    ForwardRuntime,
    ForwardSource,
)
from custom_components.voip_stack.core.media.application_source import ApplicationCallSource
from custom_components.voip_stack.drivers.sip.outbound_attempts import async_close_outbound_leg
from custom_components.voip_stack.pbx.call.origin import CallOrigin, CallPermissions
from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.dial.route_abort import RouteAbortContext
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from tests.support.reference_driver import PortDriver


pytestmark = pytest.mark.ha
AUTO_AUDIO = set(BASELINE_AUDIO_CODECS) & set(available_audio_codecs())


@dataclass
class SocketBoundary:
    """A bound address and exact close count; lease ownership remains production."""

    port: int
    closes: int = 0

    def getsockname(self) -> tuple[str, int]:
        return "127.0.0.1", self.port

    def close(self) -> None:
        self.closes += 1


@pytest.fixture
async def codec_lab(hass, monkeypatch):
    from custom_components.voip_stack.core.media import sockets as media_sockets

    sockets = []

    def bind_socket(port):
        value = SocketBoundary(port)
        sockets.append(value)
        return value

    monkeypatch.setattr(media_sockets, "bind_sip_audio_socket", bind_socket)
    entry = MockConfigEntry(
        domain="voip_stack",
        data={"audio_codecs": ["PCMU"], "video_codecs": ["JPEG"]},
    )
    entry.add_to_hass(hass)
    endpoints = EndpointRegistry()
    for identity in ("origin", "destination", "second"):
        endpoints.register(PhoneEndpoint(
            identity, identity.title(), "sip_account", username=identity,
            availability="available",
        ))
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="phone", title=identity.title(),
            unique_id=f"phone:{identity}",
            data={"kind": "sip_account", "username": identity},
        ))
    registry = CallRegistry()
    registry.activate()
    registry.bind_endpoint_registry(endpoints)
    config = {"sip_port": 5060, "sip_video": False, "audio_rtcp_min_interval": 0}
    entry.runtime_data = VoipStackRuntime(
        config, {}, {}, endpoints, PhoneAdapterRegistry(hass, endpoints), sip=registry,
        trunk_configs={"line": {}}, default_trunk_id="line",
    )
    resolver = EndpointRouteResolver(hass, "127.0.0.1", 5060)
    dialer = EndpointDialer(
        hass, "127.0.0.1", config, resolver,
        sip_uri_transport=lambda _uri: "UDP",
        enable_reused_tcp_connection=lambda *_args, **_kwargs: False,
    )
    try:
        yield SimpleNamespace(
            hass=hass, entry=entry, endpoints=endpoints, registry=registry,
            dialer=dialer, resolver=resolver, sockets=sockets, reservations=[],
        )
    finally:
        await registry.shutdown()
        endpoints.close()


def configure_account(lab, identity, *, audio=None, video=None):
    subentry = next(
        item for item in lab.entry.subentries.values()
        if item.unique_id == f"phone:{identity}"
    )
    data = dict(subentry.data)
    if audio is not None:
        data["audio_codecs"] = audio
    if video is not None:
        data["video_codecs"] = video
    lab.hass.config_entries.async_update_subentry(lab.entry, subentry, data=data)


def target(identity="destination"):
    return RosterEntry(
        identity, name=identity.title(), sip_uri=f"sip:{identity}@192.0.2.60",
        metadata={"endpoint_id": identity},
    )


def reserve(lab):
    port = 12000 + 4 * len(lab.reservations)
    reservation = lab.entry.runtime_data.rtp_port_pool.admit((port, port + 2))
    lab.reservations.append(reservation)
    return reservation


@pytest.mark.parametrize(
    "source_audio,destination_audio,trunk_audio,use_trunk,expected",
    [(None, None, None, False, None),
     (["PCMA"], None, None, False, None),
     (["L24"], None, None, False, None),
     (["PCMA"], ["L16"], None, False, None),
     (["PCMA"], ["L24"], ["L16"], True, ("L16",)),
     (["PCMA"], ["L24"], None, True, DEFAULT_AUDIO_CODECS)],
)
async def test_common_builder_ignores_retired_account_preferences_and_preserves_trunk_filter(
    codec_lab, source_audio, destination_audio, trunk_audio, use_trunk, expected,
):
    lab = codec_lab
    configure_account(lab, "origin", audio=source_audio)
    configure_account(lab, "destination", audio=destination_audio)
    if trunk_audio is not None:
        lab.entry.runtime_data.trunk_configs["line"] = {
            "trunk_audio_codecs": trunk_audio,
        }
    destination = target()
    reservation = reserve(lab)
    offer = lab.dialer.prepare_outbound_leg(
        member=destination.id, peers=[], roster_entries=[destination],
        local_name="origin", port_reservation=reservation,
        policy=OutboundLegPolicy(
            local_uri_user="origin", reuse_registered_flow=False,
            use_trunk_flow=use_trunk, trunk_id="line" if use_trunk else "",
            allow_video=False,
        ),
    )
    assert offer is not None
    try:
        assert offer.endpoint_id == "destination"
        assert offer.client.local_name == "origin"
        assert offer.client.codec_policy.audio == expected
        assert offer.client.codec_policy.video is None
        encodings = {"L16"} if trunk_audio == ["L16"] else AUTO_AUDIO
        assert {item.encoding for item in offer.client.supported_send_rtp_formats} == encodings
        assert {item.encoding for item in offer.client.supported_recv_rtp_formats} == encodings
        assert offer.ports is reservation
        assert [item.port for item in lab.sockets] == [12000, 12001]
        assert all(item.closes == 0 for item in lab.sockets)
        assert lab.entry.runtime_data.rtp_port_pool.snapshot().lease_counts == {12000: 1, 12002: 1}
        assert not reservation.released
        assert offer.client.transport is None and offer.client.audio_rtp_socket is None
    finally:
        await async_close_outbound_leg(offer)
    assert reservation.released
    assert all(item.closes == 1 for item in lab.sockets)
    assert not lab.entry.runtime_data.rtp_port_pool.snapshot().used_ports
    assert not lab.entry.runtime_data.rtp_port_pool.snapshot().lease_counts


async def test_retired_account_media_fields_do_not_restrict_automatic_destinations(codec_lab):
    lab = codec_lab
    configure_account(lab, "origin", audio=["PCMA"], video=[])
    configure_account(lab, "destination", video=["H264"])
    destination = target()
    offer = lab.dialer.prepare_outbound_leg(
        member=destination.id, peers=[], roster_entries=[destination],
        local_name="Caller",
        port_reservation=reserve(lab),
        policy=OutboundLegPolicy(reuse_registered_flow=False, allow_video=False),
    )
    assert offer is not None
    try:
        assert offer.client.codec_policy.audio is None
        assert offer.client.codec_policy.video is None
        assert {item.encoding for item in offer.client.supported_send_rtp_formats} == AUTO_AUDIO
        assert offer.endpoint_id == "destination"
    finally:
        await async_close_outbound_leg(offer)


@pytest.mark.parametrize("shape", ["direct", "group"])
async def test_forward_preparation_preserves_the_exact_origin_fact(codec_lab, shape):
    lab = codec_lab
    configure_account(lab, "origin", audio=["L24"])
    registry = lab.registry
    origin = CallOrigin("extension", "ha")
    session = registry.upsert(
        "retained-call", state="ringing", owner="router", source_endpoint_id="origin",
    )
    session.set_routing(origin=origin, permissions=CallPermissions(("origin",)))
    registry.observe_leg(session.call_id, "reference:caller", kind=LegKind.SIP, role="caller",
        endpoint_id="origin", state="ringing")
    participant = session.legs["reference:caller"]
    driver = PortDriver(registry, session, participant)
    participant.bind_driver(driver)
    registry.attach_leg_media(session.call_id, participant.leg_id, "audio", driver.port)
    source_contract = ApplicationCallSource(
        session.call_id, "", 0, driver.port.input_format, driver.port.output_format,
        caller="Origin", routing_caller="origin", source_host="192.0.2.10",
    )
    source = ForwardSource(
        session, driver, SimpleNamespace(invite=source_contract), session.control,
    )
    destinations = (target(), target("second"))
    if shape == "group":
        entry = RosterEntry("Group", metadata={
            "group_type": "ring", "members": [item.id for item in destinations],
        })
        decision = RouteDecision(RouteAction.GROUP, target=entry.id, entry=entry)
    else:
        entry = destinations[0]
        decision = RouteDecision(
            RouteAction.DIRECT, target=entry.id, sip_uri=entry.sip_uri, entry=entry,
        )
    prepared = []

    def prepare(**kwargs):
        assert "origin" not in kwargs
        reservation = reserve(lab)
        offer = lab.dialer.prepare_outbound_leg(port_reservation=reservation, **kwargs)
        prepared.append(offer)
        return offer

    runtime = ForwardRuntime(
        lab.hass, lab.dialer.config, lab.dialer.local_ip, lab.resolver,
        lambda *_args: (), prepare,
    )
    plan = ForwardPlan(
        entry.id, decision, (), destinations, None, False, False, None, "resume",
    )
    operation = ForwardOperation(
        runtime, registry, source, plan, session.artifacts,
        RouteAbortContext(registry, session.call_id),
    )
    try:
        group = ForwardGroup(operation)
        await group.prepare()
        assert len(prepared) == (2 if shape == "group" else 1)
        assert group.candidates.attempts == prepared
        assert [offer.endpoint_id for offer in prepared] == (
            ["destination", "second"] if shape == "group" else ["destination"]
        )
        assert all(offer.client.codec_policy.audio is None for offer in prepared)
        assert all({item.encoding for item in offer.client.supported_send_rtp_formats} == AUTO_AUDIO
                   for offer in prepared)
        assert session.routing_origin is origin
        assert session.legs[participant.leg_id] is participant and participant.driver is driver
        assert driver.port.input_format.sample_rate == 16000
        assert not driver.port.closed
        child = registry.upsert(
            "continued-call", state="connecting", source_call_id=session.call_id,
        )
        assert child.routing_origin is origin
        assert "origin" in child.routing_permissions.endpoint_ids
        if shape == "direct":
            assert "destination" in child.routing_permissions.endpoint_ids
    finally:
        for offer in prepared:
            if offer is not None:
                await async_close_outbound_leg(offer)
    assert all(reservation.released for reservation in lab.reservations)
    assert all(item.closes == 1 for item in lab.sockets)
    assert not lab.entry.runtime_data.rtp_port_pool.snapshot().used_ports
    assert not lab.entry.runtime_data.rtp_port_pool.snapshot().lease_counts


@pytest.mark.parametrize("admitted", [False, True], ids=["absent-origin", "admitted-origin"])
async def test_pickup_candidate_keeps_existing_dial_origin_without_codec_authority(codec_lab, monkeypatch, admitted):
    from homeassistant.core import ServiceCall
    from custom_components.voip_stack.ha.directory import peer_snapshot
    from custom_components.voip_stack.ha.directory import entries as directory_entries
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.pbx.call.media_capabilities import SourceMediaCapabilities
    from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
    from custom_components.voip_stack.pbx.dial.dial_fork import LegCloseMode
    from custom_components.voip_stack.pbx.dial.pickup_admission import PickupAdmission
    from custom_components.voip_stack.pbx.dial.pickup_offers import PickupOfferPreparation
    from custom_components.voip_stack.ha.services.pickup_receiver import pickup_receiver

    lab = codec_lab
    configure_account(lab, "origin", audio=["L24"])
    origin = CallOrigin("extension", "ha") if admitted else CallOrigin()
    session = lab.registry.upsert(
        "existing-dial", state="ringing", owner="router",
        caller="Origin", source_endpoint_id="origin",
    )
    session.set_routing(origin=origin, permissions=CallPermissions(("origin",)))
    native_format = AudioFormat(48000, "s16le", 1, 20)
    source = ApplicationCallSource(
        session.call_id, "", 0, native_format, native_format,
        caller="Origin", routing_caller="origin", source_host="192.0.2.10",
    )
    owner = DialAttempt(session, offers=DocumentOffers(current=lambda _offer: False), invite=source,
        source_capabilities=SourceMediaCapabilities((native_format,), (native_format,)))
    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(directory_entries, "registered_roster_entries", lambda _hass: [target()])
    observed_origins = []

    def prepare(**kwargs):
        observed_origins.append(kwargs.get("origin"))
        return lab.dialer.prepare_outbound_leg(port_reservation=reserve(lab), **kwargs)

    lab.entry.runtime_data.services.adopt(
        "endpoint_dialer", SimpleNamespace(prepare_outbound_leg=prepare),
    )
    endpoint = lab.endpoints.get("destination")
    call = ServiceCall(lab.hass, "voip_stack", "pickup", {})
    receiver = pickup_receiver(call, endpoint)
    admission = PickupAdmission.for_receiver(session, receiver)
    admission.install(lab.registry, session, close=lambda _reason: None)
    operation = PickupOfferPreparation(session, owner, admission)
    prepared_offer = await receiver.prepare(operation)
    candidate, offer = prepared_offer.candidate, prepared_offer.payload
    try:
        assert offer.client.codec_policy.audio is None
        assert observed_origins == [None]
        assert offer.endpoint_id == endpoint.endpoint_id == "destination"
        assert owner.attempts == [offer]
        assert session.artifacts.dial_attempt is owner and owner.accepting
        assert session.routing_origin is origin
        assert session.participants.source_endpoint_id == "origin"
        assert source.send_format is source.recv_format is native_format
        assert native_format.sample_rate == 48000
        assert session.endpoint_claims[endpoint.endpoint_id] == "group_candidate"
        assert not owner.adoption.done()
    finally:
        await candidate.close(LegCloseMode.CLOSE)
        admission.release(lab.registry, session)
    assert owner.attempts == []
    assert endpoint.endpoint_id not in session.endpoint_claims
    assert session.artifacts.dial_attempt is owner and owner.accepting
    assert session.routing_origin is origin
    assert all(reservation.released for reservation in lab.reservations)
    assert all(item.closes == 1 for item in lab.sockets)
    assert not lab.entry.runtime_data.rtp_port_pool.snapshot().used_ports
    assert not lab.entry.runtime_data.rtp_port_pool.snapshot().lease_counts


def test_routing_origin_is_typed_and_has_no_codec_preference_field():
    origin = CallOrigin("extension", "ha", "line")
    with pytest.raises(FrozenInstanceError):
        origin.inbound_trunk_id = "replacement"
    with pytest.raises(TypeError, match="Routing origin fields must be strings"):
        CallOrigin(ingress={"endpoint_id": "origin"})
    assert "codec_account_id" not in CallOrigin.__dataclass_fields__
    assert not hasattr(origin, "codec_account_id")
    assert origin.as_metadata() == {"ingress": "extension", "origin": "ha", "inbound_trunk_id": "line"}
