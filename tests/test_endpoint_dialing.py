"""Behavioral tests for the canonical outbound SIP leg builder."""

from custom_components.voip_stack.pbx.plan.roster import RosterEntry as ContactEntry
from custom_components.voip_stack.drivers.sip import peer_capabilities
from custom_components.voip_stack.pbx.call.phases import LegKind

from types import SimpleNamespace
from functools import partial
from unittest.mock import Mock

import homeassistant.exceptions as ha_exceptions
import pytest

ha_exceptions.ConfigEntryError = getattr(
    ha_exceptions,
    "ConfigEntryError",
    RuntimeError,
)

from custom_components.voip_stack.ha.composition.routing import endpoint_dialing  # noqa: E402
from custom_components.voip_stack.ha.composition.routing import endpoint_routing  # noqa: E402
from custom_components.voip_stack.pbx.plan.peer import Peer  # noqa: E402
from custom_components.voip_stack.core.sdp import RtpPcmFormat  # noqa: E402


pytestmark = pytest.mark.ha


def binding_capabilities(*, maximum=20, known=True):
    from custom_components.voip_stack.core import sdp

    body = ("v=0\r\no=- 1 1 IN IP4 192.0.2.2\r\ns=Contact capabilities\r\n"
        "c=IN IP4 192.0.2.2\r\nt=0 0\r\nm=audio 0 RTP/AVP 96 97 110\r\n"
        "a=rtpmap:96 L16/48000/1\r\na=rtpmap:97 L16/16000/1\r\n"
        "a=rtpmap:110 OPUS/48000/2\r\na=ptime:10\r\n"
        f"a=maxptime:{maximum}\r\na=sendrecv\r\n")
    return ContactEntry("contact", metadata={"sip_capabilities_known": known, **sdp.options_capabilities(body)})


def test_standard_rtp_profile_never_reuses_payload_for_different_formats():
    profile = peer_capabilities.sip_target_rtp_audio_profile(binding_capabilities())
    by_payload = {}
    for item in (*profile.send_rtp_formats, *profile.recv_rtp_formats):
        wire = (item.encoding, item.sample_rate, item.channels)
        assert by_payload.setdefault(item.payload_type, wire) == wire
    assert {wire[1] for wire in by_payload.values()} >= {16000, 48000}


def test_contact_receiver_ceiling_does_not_invent_fixed_transmit_quanta():
    from custom_components.voip_stack.core.audio_capabilities import HA_AUDIO_CAPABILITIES

    profile = peer_capabilities.sip_target_rtp_audio_profile(binding_capabilities())
    assert not profile.evidence.send_geometry_complete
    assert not profile.evidence.receive_geometry_complete
    assert all(not item.times.fixed for item in profile.evidence.sends)
    assert {fmt.encoding for fmt in profile.send_rtp_formats} >= {"L16", "OPUS", "PCMU", "PCMA"}
    assert {fmt.sample_rate for fmt in profile.recv_rtp_formats} >= {16000, 48000}
    assert all(item.times.maximum_ms == 20 for item in profile.evidence.receives)
    assert all(HA_AUDIO_CAPABILITIES.supports_rtp(fmt) for fmt in profile.send_rtp_formats)


@pytest.mark.parametrize("known", [False, True])
def test_contact_geometry_alone_does_not_narrow_the_engine_offer(known):
    profile = peer_capabilities.sip_target_rtp_audio_profile(binding_capabilities(known=known))
    encodings = {fmt.encoding for fmt in profile.send_rtp_formats}
    assert {"PCMA", "PCMU"} <= encodings
    assert any(fmt.audio_format.sample_rate == 48000 for fmt in profile.send_rtp_formats)
    assert any(fmt.audio_format.sample_rate == 16000 for fmt in profile.recv_rtp_formats)
    assert ("L16" in encodings) is known


def test_invalid_backend_shape_is_not_promoted_from_discovery():
    profile = peer_capabilities.sip_target_rtp_audio_profile(ContactEntry("contact", metadata={
        "sip_capabilities_known": True,
        "sip_audio_tx_formats": ["PCMA/48000/2/10"],
        "sip_audio_rx_formats": ["PCMU/48000/2/10"],
    }))
    for formats in (profile.send_rtp_formats, profile.recv_rtp_formats):
        assert all((fmt.sample_rate, fmt.channels) == (8000, 1)
                   for fmt in formats if fmt.encoding in {"PCMA", "PCMU"})


def test_empty_discovery_keeps_engine_preferences_and_truthful_alternatives():
    profile = peer_capabilities.sip_target_rtp_audio_profile(None)
    assert profile.send_rtp_formats[0].sample_rate == 48000
    assert {fmt.audio_format.sample_rate for fmt in profile.recv_rtp_formats} >= {16000, 48000}


def test_account_username_remains_the_route_when_an_extension_is_also_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialer, _created, _reused = _dialer(monkeypatch)

    uri, peer, entry = dialer.sip_uri_for_member(
        "Waveshare P4 Touch",
        [
            Peer(
                name="Waveshare P4 Touch",
                host="192.0.2.57",
                endpoint_kind="sip_account",
                sip_port=5060,
                extension="1000",
                sip_uri_user="Waveshare P4 Touch",
            )
        ],
        [],
    )

    assert str(uri) == "sip:Waveshare%20P4%20Touch@192.0.2.57:5060;transport=tcp"
    assert peer is not None
    assert entry is None


def test_registered_account_keeps_its_authenticated_sip_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialer, _created, _reused = _dialer(monkeypatch)

    uri, _peer, _entry = dialer.sip_uri_for_member(
        "Studio",
        [
            Peer(
                name="Studio",
                host="192.0.2.80",
                endpoint_kind="sip_account",
                extension="428",
                sip_uri_user="studio-phone",
            )
        ],
        [],
    )

    assert str(uri) == "sip:studio-phone@192.0.2.80:5060;transport=tcp"


def test_peer_uri_preserves_tls_and_ipv6_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialer, _created, _reused = _dialer(monkeypatch)

    uri, _peer, _entry = dialer.sip_uri_for_member(
        "Secure",
        [
            Peer(
                name="Secure",
                host="2001:db8::80",
                endpoint_kind="sip_account",
                sip_uri_user="secure-phone",
                sip_port=5061,
                device={"sip_transport": "tls"},
            )
        ],
        [],
    )

    assert str(uri) == "sips:secure-phone@[2001:db8::80]:5061;transport=tls"


def _dialer(
    monkeypatch: pytest.MonkeyPatch,
    client_error: BaseException | None = None,
):
    created: dict = {}

    def build_client(**kwargs):
        created.update(kwargs)
        if client_error is not None:
            raise client_error
        return SimpleNamespace(dialog_ids=SimpleNamespace(call_id="outbound-1"))

    monkeypatch.setattr(endpoint_dialing, "SipCallClient", build_client)
    reused = Mock(return_value=True)
    resolver = Mock(spec=endpoint_routing.EndpointRouteResolver)
    resolver.route.side_effect = partial(endpoint_routing.resolve_ha_router, trunk_ready=False)
    resolver.hass = SimpleNamespace()
    resolver.local_ip, resolver.sip_port = "127.0.0.1", 5060
    monkeypatch.setattr(endpoint_dialing, "logical_endpoint_for_member", lambda *_args: None)
    dialer = endpoint_dialing.EndpointDialer(
        hass=SimpleNamespace(),
        local_ip="127.0.0.1",
        config={"sip_port": 5060, "sip_video": False, "audio_rtcp_min_interval": 5},
        route_resolver=resolver,
        sip_uri_transport=lambda _uri: "TCP",
        enable_reused_tcp_connection=reused,
    )
    return dialer, created, reused


@pytest.mark.parametrize("peer_host,source_host,peer_port,source_port", [
    ("192.0.2.9", "192.0.2.9", 5062, 5062),
    ("192.0.2.9", "192.0.2.9", 0, 5060),
    ("2001:db8::9", "2001:0db8:0:0:0:0:0:9", 5062, 5062),
])
def test_discovered_peer_cannot_be_dialed_back_on_its_source_socket(
        monkeypatch, peer_host, source_host, peer_port, source_port):
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError

    dialer, created, reused = _dialer(monkeypatch)
    reservation = SimpleNamespace(ports=(12000, 12002), release=Mock(), bind_audio_sockets=Mock())
    peer = Peer(name="Door", host=peer_host, sip_port=peer_port)
    with pytest.raises(PlanAdmissionError) as refused:
        dialer.prepare_outbound_leg(member="Door", peers=[peer], roster_entries=[],
            local_name="Anonymous caller", invite=SimpleNamespace(
                source_host=source_host, source_port=source_port), port_reservation=reservation)
    assert refused.value.cause is TerminalReason.BUSY
    assert created == {}
    reused.assert_not_called()
    reservation.bind_audio_sockets.assert_not_called()
    reservation.release.assert_not_called()


@pytest.mark.parametrize("peer,override", [
    (Peer(name="Door", host="192.0.2.9", sip_port=5062), ""),
    (Peer(name="Door", host="192.0.2.9", sip_port=5060), "sip:door@192.0.2.9:5062"),
    (None, "sip:external@192.0.2.9:5060"),
])
def test_source_host_does_not_exclude_a_different_contact_or_generic_uri(monkeypatch, peer, override):
    dialer, created, _reused = _dialer(monkeypatch)
    reservation = SimpleNamespace(ports=(12000, 12002), release=Mock(), bind_audio_sockets=Mock())
    offer = dialer.prepare_outbound_leg(member="Door", peers=[peer] if peer else [], roster_entries=[],
        local_name="Caller", uri_override=override, port_reservation=reservation,
        invite=SimpleNamespace(caller="Caller", routing_caller="source", received_via_trunk=False,
            source_host="192.0.2.9", source_port=5060, video_format=None, max_forwards=None,
            send_format=RtpPcmFormat(96, "L16", 16000, 1, 20),
            recv_format=RtpPcmFormat(96, "L16", 16000, 1, 20)))
    assert offer is not None
    assert offer.uri.host == "192.0.2.9"
    assert offer.uri.port == (5062 if peer else 5060)
    assert created["local_rtp_port"] == 12002
    reservation.bind_audio_sockets.assert_called_once_with(ports=(12002,))
    reservation.release.assert_not_called()


def test_trunk_policy_uses_external_ports_and_common_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialer, created, reused = _dialer(monkeypatch)
    trunk = SimpleNamespace(config=SimpleNamespace(video_codecs=None))
    bind_trunk = Mock(return_value=True)
    monkeypatch.setattr(endpoint_dialing, "sip_trunk", lambda _hass: trunk)
    monkeypatch.setattr(endpoint_dialing, "reuse_registered_trunk_flow", bind_trunk)
    reservation = SimpleNamespace(ports=(12000, 12002), release=Mock(), bind_audio_sockets=Mock())
    policy = endpoint_dialing.OutboundLegPolicy(
        local_uri_user="426",
        auth_username="auth-426",
        username="426",
        password="secret",
        outbound_proxy="sip:proxy.example.test",
        reuse_registered_flow=False,
        use_trunk_flow=True,
        allow_video=False,
    )

    leg = dialer.prepare_outbound_leg(
        member="100",
        peers=[],
        roster_entries=[],
        local_name="Caller",
        local_rtp_port_index=1,
        uri_override="sip:100@example.test;transport=tcp",
        invite=SimpleNamespace(caller="Caller", routing_caller="source", received_via_trunk=False,
            video_format=None, max_forwards=None,
            send_format=RtpPcmFormat(96, "L16", 16000, 1, 20),
            recv_format=RtpPcmFormat(96, "L16", 16000, 1, 20)),
        port_reservation=reservation,
        policy=policy,
    )

    assert leg is not None
    assert leg.ports is reservation
    reservation.bind_audio_sockets.assert_called_once_with(ports=(12002,))
    bind_trunk.assert_called_once_with(trunk, leg.client)
    assert created["local_rtp_port"] == 12002
    assert created["local_uri_user"] == "426"
    assert created["auth_username"] == "auth-426"
    assert created["username"] == "426"
    assert created["password"] == "secret"
    assert created["outbound_proxy"] == "sip:proxy.example.test"
    assert created["include_common_codecs"] is False
    assert created["generic_video_relay"] is False
    reused.assert_not_called()
    reservation.release.assert_not_called()


def test_audio_only_trunk_does_not_reserve_video_for_incoming_video(monkeypatch):
    dialer, created, _reused = _dialer(monkeypatch)
    dialer.config["sip_video"] = True
    trunk = SimpleNamespace(config=SimpleNamespace(video_codecs=()))
    monkeypatch.setattr(endpoint_dialing, "sip_trunk", lambda _hass: trunk)
    monkeypatch.setattr(endpoint_dialing, "reuse_registered_trunk_flow", lambda *_args: True)
    monkeypatch.setattr(endpoint_dialing, "peer_video_codec", lambda *_args: "H264")
    def unexpected_reservation(*_args, **_kwargs):
        pytest.fail("Audio-only trunk prepared video media")
    monkeypatch.setattr(endpoint_dialing, "prepare_pending_video_connection", unexpected_reservation)
    leg = dialer.prepare_outbound_leg(
        member="100", peers=[], roster_entries=[], local_name="Caller",
        local_rtp_port_index=1, uri_override="sip:100@example.test",
        invite=SimpleNamespace(caller="Caller", routing_caller="source", received_via_trunk=False,
            video_format=object(), max_forwards=None,
            send_format=RtpPcmFormat(96, "L16", 16000, 1, 20),
            recv_format=RtpPcmFormat(96, "L16", 16000, 1, 20)),
        port_reservation=SimpleNamespace(ports=(12000, 12002), release=Mock(), bind_audio_sockets=Mock()),
        policy=endpoint_dialing.OutboundLegPolicy(use_trunk_flow=True),
    )
    assert leg is not None
    assert leg.video_relay is None
    assert created["local_video_rtp_port"] == 0
    assert created["video_formats"] == ()


@pytest.mark.parametrize("trusted,explicit,expected", [
    (True, "", "sips:source@pbx-a.example:5061;transport=tls"),
    (True, "sip:account@provider.example", "sip:account@provider.example"),
    (False, "", ""),
    (False, "sip:account@provider.example", "sip:account@provider.example"),
])
def test_forwarded_trunk_preserves_caller_domain_with_explicit_identity_precedence(
    monkeypatch, trusted, explicit, expected,
):
    from custom_components.voip_stack.core import sip

    dialer, created, _reused = _dialer(monkeypatch)
    leg = dialer.prepare_outbound_leg(
        member="100", peers=[], roster_entries=[], local_name="Remote caller",
        local_rtp_port_index=1, uri_override="sip:100@pbx-b.example",
        invite=SimpleNamespace(
            routing_caller="source", video_format=None, max_forwards=None,
            received_via_trunk=trusted,
            caller_uri=sip.parse_sip_uri("sips:source@pbx-a.example:5061;transport=tls"),
            send_format=RtpPcmFormat(96, "L16", 16000, 1, 20),
            recv_format=RtpPcmFormat(96, "L16", 16000, 1, 20),
        ),
        port_reservation=SimpleNamespace(
            ports=(12000, 12002), release=Mock(), bind_audio_sockets=Mock(),
        ),
        policy=endpoint_dialing.OutboundLegPolicy(local_identity_uri=explicit),
    )
    assert leg is not None
    assert created["local_identity_uri"] == expected


@pytest.mark.parametrize("endpoint_kind", ["esphome", "sip_account"])
def test_endpoint_kind_uses_the_same_engine_media_plan(monkeypatch, endpoint_kind):
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

    dialer, created, _reused = _dialer(monkeypatch)
    reservation = SimpleNamespace(ports=(12000, 12002), release=Mock(), bind_audio_sockets=Mock())
    peer = Peer(name="Phone", host="192.0.2.20", endpoint_kind=endpoint_kind,
        sip_uri_user="phone", device={"tx_formats": ["16000:s16le:1:20"], "rx_formats": ["48000:s16le:1:10"]})
    leg = dialer.prepare_outbound_leg(member="Phone", peers=[peer], roster_entries=[],
        local_name="Caller", local_rtp_port_index=0, port_reservation=reservation)
    assert leg is not None
    expected = peer_capabilities.sip_target_rtp_audio_profile(None)
    assert created["supported_send_rtp_formats"] == expected.send_rtp_formats
    assert created["supported_recv_rtp_formats"] == expected.recv_rtp_formats
    client = SipCallClient(**created)
    client._prepare_initial_offer(delayed_offer=False, audio_direction="sendrecv")
    body = client._local_sdp_body
    assert "x-voip-stack" not in body
    assert {fmt.audio_format.sample_rate for fmt in sdp.offered_pcm_formats(body)} >= {16000, 48000}


@pytest.mark.parametrize("disabled", ["", "global", "account", "route", "codecs"])
def test_audio_only_counterpart_does_not_replace_target_video_admission(monkeypatch, disabled):
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.core.codec_policy import CodecPolicy
    from custom_components.voip_stack.ha.configuration import config as configuration
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    dialer, created, _ = _dialer(monkeypatch)
    dialer.config[endpoint_dialing.CONF_SIP_VIDEO] = disabled != "global"
    monkeypatch.setattr(configuration, "trunk_config", lambda *_args, **_kwargs:
        {"trunk_video_codecs": []} if disabled == "codecs" else {})
    entry = RosterEntry("video-peer", sip_uri="sip:video-peer@192.0.2.31",
        metadata={"sip_video_codec": "" if disabled == "account" else "h264"})
    leg = dialer.prepare_outbound_leg(member=entry.id, peers=[], roster_entries=[entry],
        local_name="Audio caller", port_reservation=SimpleNamespace(
            ports=(12000, 12002), release=Mock(), bind_audio_sockets=Mock()),
        invite=SimpleNamespace(video_format=None, max_forwards=None,
            caller="Audio caller", routing_caller="audio-source", received_via_trunk=False,
            send_format=RtpPcmFormat(96, "L16", 16000, 1, 20),
            recv_format=RtpPcmFormat(96, "L16", 16000, 1, 20)),
        policy=endpoint_dialing.OutboundLegPolicy(allow_video=disabled != "route",
            use_trunk_flow=disabled == "codecs"))
    assert leg is not None
    client = SipCallClient(**created)
    assert bool(client.admitted_video_formats) is (not disabled)
    assert all(fmt.encoding == "H264" for fmt in client.admitted_video_formats)
    assert not client.video_offer_formats and not client.video_receive_allowed
    assert not client.video_formats and client.local_video_rtp_port == 0
    client._prepare_initial_offer(delayed_offer=False, audio_direction="sendrecv")
    assert sdp.parse_video_sdp(client._local_sdp_body) is None
    # A later policy restriction can only narrow the captured capability.
    client.set_codec_policy(CodecPolicy(video=()))
    assert not client.admitted_video_formats and not client.video_offer_formats


def test_failed_external_leg_keeps_caller_owned_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dialer, _created, _reused = _dialer(
        monkeypatch,
        client_error=RuntimeError("client construction failed"),
    )
    reservation = SimpleNamespace(ports=(12000, 12002), release=Mock(), bind_audio_sockets=Mock())

    with pytest.raises(RuntimeError, match="client construction failed"):
        dialer.prepare_outbound_leg(
            member="100",
            peers=[],
            roster_entries=[],
            local_name="Caller",
            local_rtp_port_index=1,
            uri_override="sip:100@example.test;transport=tcp",
            port_reservation=reservation,
        )

    reservation.release.assert_not_called()


def test_unregistered_sip_peer_offers_installed_automatic_baseline(monkeypatch):
    """Registration must not decide codec support for an otherwise unknown SIP peer."""
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.core.codec_capabilities import codec_available
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

    assert codec_available("OPUS") and codec_available("G722")
    dialer, created, _ = _dialer(monkeypatch)
    peer = Peer(name="Manual SIP", host="192.0.2.60", endpoint_kind="sip_account")
    leg = dialer.prepare_outbound_leg(
        member=peer.name, peers=[peer], roster_entries=[], local_name="Caller",
        local_rtp_port_index=0,
        port_reservation=SimpleNamespace(ports=(12000, 12002), release=Mock(), bind_audio_sockets=Mock()),
    )
    assert leg is not None
    assert created["include_common_codecs"] is False
    client = SipCallClient(**created)
    client._prepare_initial_offer(delayed_offer=False, audio_direction="sendrecv")
    offer = client._local_sdp_body
    formats = sdp.offered_pcm_formats(offer)
    assert any(f.encoding == "OPUS" for f in formats)
    assert {f.encoding for f in formats} == {"OPUS", "G722", "PCMA", "PCMU"}
    assert sdp.parse_sdp(offer)["ptime"] == 20
    assert "x-voip-stack" not in offer


@pytest.mark.parametrize("kind", ["esphome", "sip_account", "browser", "assist"])
@pytest.mark.parametrize("tx", [None, ["16000:s16le:1:10"]])
def test_device_diagnostics_do_not_narrow_a_sip_contact_offer(kind, tx):
    plain = peer_capabilities.sip_target_rtp_audio_profile(None)
    diagnostics = ContactEntry("contact", metadata={"endpoint_kind": kind, "tx_formats": tx,
        "sip_audio_tx_formats": ["OPUS/48000/2/20"]})
    assert peer_capabilities.sip_target_rtp_audio_profile(diagnostics) == plain


@pytest.mark.parametrize("conference", [False, True])
@pytest.mark.parametrize("use_trunk,uri", [
    (True, "sip:441234567890@provider.example"),
    (False, "sip:441234567890@provider.example"),
    (False, "sip:441234567890@198.51.100.8"),
])
def test_restricted_group_member_is_rejected_before_allocating_media(monkeypatch, use_trunk, uri, conference):
    from custom_components.voip_stack.ha.runtime import entry as runtime_data
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    dialer, created, reused = _dialer(monkeypatch)
    dialer.config["external_call_blocked_endpoints"] = ["sip:restricted"]
    calls = CallRegistry(allow_dark_sessions=True)
    session = calls.upsert("call", state="in_call", owner="bridge", source_endpoint_id="sip:restricted")
    from custom_components.voip_stack.ha.runtime.services import RuntimeServices
    services = RuntimeServices()
    services.attach("trunk", SimpleNamespace(active_registrar_target=("198.51.100.8", 5060)))
    access_runtime = SimpleNamespace(
        transport_config=dialer.config,
        trunk_config={"trunk_server": "provider.example"},
        sip=calls, services=services,
    )
    monkeypatch.setattr(runtime_data, "require_runtime_data", lambda _: access_runtime)
    monkeypatch.setattr(endpoint_dialing, "sip_trunk", lambda _: SimpleNamespace(active_registrar_target=("198.51.100.8", 5060)))
    allocate = Mock(side_effect=AssertionError("must not allocate forbidden leg"))
    monkeypatch.setattr(endpoint_dialing, "reserve_rtp_ports", allocate)
    leg = dialer.prepare_outbound_leg(
        member="External", peers=[], roster_entries=[], local_name="HA",
        local_rtp_port_index=0, uri_override=uri,
        invite=None if conference else SimpleNamespace(call_id="call"),
        source_call_id="call" if conference else "",
        policy=endpoint_dialing.OutboundLegPolicy(use_trunk_flow=use_trunk),
    )
    assert leg is None
    assert not created
    allocate.assert_not_called()
    reused.assert_not_called()
    assert calls.sessions == {session.call_id: session}
    assert not session.legs and not session.tasks


async def test_conference_retains_initiator_access_for_outbound_members(monkeypatch, hass):
    from custom_components.voip_stack.ha.composition import conference_ringing
    from custom_components.voip_stack.apps.conference.room import ConferenceLeg
    from custom_components.voip_stack.ha.composition.conference import ConferenceRoom, conference_manager
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from custom_components.voip_stack.ha.runtime.entry import call_runtime_artifacts as call_registry
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from pytest_homeassistant.common import MockConfigEntry

    dialer, created, reused = _dialer(monkeypatch)
    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config({}))
    entry.add_to_hass(hass)
    dialer.hass = hass
    dialer.config["external_call_blocked_endpoints"] = ["sip:restricted"]
    endpoints = EndpointRegistry()
    registry = CallRegistry()
    registry.activate()
    entry.runtime_data = VoipStackRuntime(
        dialer.config, {}, {"trunk_server": "provider.example"},
        endpoints, PhoneAdapterRegistry(hass, endpoints), sip=registry,
    )
    try:
        from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
        assert compose_call_runtime(hass, entry.runtime_data) is registry
        assert call_registry(hass) is registry
        session = registry.upsert(
            "owner", state="in_call", owner="bridge", caller="Restricted", callee="Room",
            route_kind="conference", source_endpoint_id="sip:restricted",
        )
        token = session.token
        manager = conference_manager(hass, local_ip=dialer.local_ip)
        room = ConferenceRoom(hass, name="Room", local_ip=dialer.local_ip)
        # Supply the existing membership without starting audio for a permission test.
        from .permanent_media_support import make_memory_audio_leg
        from custom_components.voip_stack.core.media.audio_contract import LocalAudioContract
        from custom_components.voip_stack.core.sdp import RtpPcmFormat
        fmt = RtpPcmFormat(0, "PCMU", 8000, 1, 20)
        media = make_memory_audio_leg(LocalAudioContract(session.call_id, "192.0.2.30", 40000, fmt, fmt))
        registry.add_leg(session.call_id, session.call_id, kind=LegKind.SIP, role="caller", state="in_call")
        registry.attach_leg_media(session.call_id, session.call_id, "audio", media)
        membership = ConferenceLeg(call_id=session.call_id, caller="Restricted", role="owner",
            media=media, control=session.control)
        room.legs[session.call_id] = membership
        manager.rooms[room.name] = room
        allocate = Mock(side_effect=AssertionError("conference must not allocate forbidden member"))
        monkeypatch.setattr(endpoint_dialing, "reserve_rtp_ports", allocate)
        observed_children = []

        def prepare_member(**kwargs):
            child = registry.get_session(kwargs["source_call_id"])
            assert child is not None and child is not session
            assert child.relations.source_call_id == session.call_id
            assert child.routing_origin is session.routing_origin
            assert "sip:restricted" in child.routing_permissions.endpoint_ids
            observed_children.append(child)
            return dialer.prepare_outbound_leg(**kwargs)

        prepare = Mock(side_effect=prepare_member)
        runtime = conference_ringing.ConferenceRingRuntime(
            hass=dialer.hass, config=dialer.config, local_ip=dialer.local_ip,
            browser_legs_for_member=lambda *_: (),
            prepare_outbound_leg=prepare,
        )
        await conference_ringing.async_ring_conference_members(
            runtime, room_name="Room", caller="Restricted", source_host="192.0.2.30",
            entry=RosterEntry(id="Room", metadata={"ring_members": ["External"]}), peers=[],
            roster_entries=[RosterEntry(id="External", sip_uri="sip:441234567890@provider.example")],
            owner_call_id=session.call_id,
        )
        prepare.assert_called_once()
        assert prepare.call_args.kwargs["member"] == "External"
        assert prepare.call_args.kwargs["source_call_id"] == observed_children[0].call_id
        assert observed_children[0].terminated.is_set()
        assert not created
        allocate.assert_not_called()
        reused.assert_not_called()
        assert registry.sessions == {session.call_id: session}
        assert session.owns(token)
        assert session.metadata["source_endpoint_id"] == "sip:restricted"
        assert manager.rooms[room.name] is room
        assert room.legs == {session.call_id: membership}
    finally:
        await registry.shutdown()
        endpoints.close()


def test_direct_ipv6_route_excludes_the_local_listener(monkeypatch):
    dialer, created, reused = _dialer(monkeypatch)
    dialer.config["sip_ipv6_address"] = "2001:db8::1"
    peer = Peer(name="Door", host="2001:0db8:0:0:0:0:0:1", sip_port=5060)
    assert dialer.prepare_outbound_leg(member="Door", peers=[peer], roster_entries=[],
                                       local_name="Caller") is None
    assert not created
    reused.assert_not_called()
