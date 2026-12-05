"""Executable source-termination guard for inbound trunk routing."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.voip_stack.ha.composition import endpoint_runtime
from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite
from custom_components.voip_stack.drivers.sip.sip_ingress import classify_trunk_invite


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("incoming_transport", ["TCP", "UDP"])
@pytest.mark.parametrize("trunk_transport", ["TCP", "UDP"])
async def test_inbound_bridge_constructs_client_with_trunk_transport(
    hass, monkeypatch, incoming_transport, trunk_transport,
) -> None:
    """Issue #108: an ESP's signaling transport cannot select the trunk leg."""
    from custom_components.voip_stack.ha.composition.routing import endpoint_dialing
    from .plan_test_inputs import plan_runtime, close_plan
    from custom_components.voip_stack.ha.sip.signaling import uri_transport

    class ClientObserved(Exception):
        pass

    captured = {}

    def client(**kwargs):
        ports.bind_audio_sockets.assert_called_once_with(ports=(44002,))
        captured.update(kwargs)
        raise ClientObserved

    ports = SimpleNamespace(ports=(44000, 44002), bind_audio_sockets=Mock())
    monkeypatch.setattr(endpoint_dialing, "SipCallClient", client)
    lab = plan_runtime(hass)
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
    resolver = SimpleNamespace(logical_endpoint=lambda *_: None,
        is_local_listener_uri=lambda _: False,
        route=lambda *_: RouteDecision(RouteAction.DIRECT, sip_uri="sip:12345@192.0.2.30"))
    dialer = endpoint_dialing.EndpointDialer(hass, "192.0.2.10",
        {**lab.runtime.transport_config, "sip_port": 15060, "audio_rtcp_min_interval": 0},
        resolver, uri_transport, lambda *_args, **_kwargs: False)
    audio = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
    invite = SipInvite(
        call_id="esp-trunk-108", caller="ESP", target="12345",
        request_uri=sip.parse_sip_uri("sip:12345@192.0.2.10"),
        caller_uri=sip.parse_sip_uri("sip:ESP@192.0.2.20"),
        source_host="192.0.2.20", source_port=5060,
        cseq="1 INVITE", remote_sdp=b"", send_format=audio, recv_format=audio,
        remote_rtp_host="192.0.2.20", remote_rtp_port=40000,
        signaling_transport=incoming_transport,
    )
    with pytest.raises(ClientObserved):
        dialer.prepare_outbound_leg(member="12345", peers=[], roster_entries=[], local_name="ESP",
            uri_override=f"sip:12345@192.0.2.30:5060;transport={trunk_transport.lower()}",
            invite=invite, port_reservation=ports,
            policy=endpoint_dialing.OutboundLegPolicy(reuse_registered_flow=False))
    assert captured["signaling_transport"].upper() == trunk_transport
    assert captured["local_rtp_port"] == 44002
    await close_plan(lab)


@dataclass(frozen=True)
class _TestInvite:
    received_via_trunk: bool
    source_host: str
    source_port: int
    signaling_transport: str


def _invite(*, received_via_trunk: bool = False) -> _TestInvite:
    return _TestInvite(
        received_via_trunk=received_via_trunk,
        source_host="198.51.100.20",
        source_port=49152,
        signaling_transport="UDP",
    )


def test_registered_trunk_classifies_trusted_main_listener_invite() -> None:
    trunk = SimpleNamespace(
        registered=True,
        accepts_inbound_source=Mock(return_value=True),
    )

    classified = classify_trunk_invite(
        _invite(), enabled=True, trunk=trunk
    )

    assert classified.received_via_trunk
    trunk.accepts_inbound_source.assert_called_once_with(
        "198.51.100.20", 49152, "UDP"
    )


def test_untrusted_or_unregistered_invite_is_not_classified_as_trunk() -> None:
    untrusted = SimpleNamespace(
        registered=True,
        accepts_inbound_source=Mock(return_value=False),
    )
    unregistered = SimpleNamespace(
        registered=False,
        accepts_inbound_source=Mock(return_value=True),
    )

    assert not classify_trunk_invite(
        _invite(), enabled=True, trunk=untrusted
    ).received_via_trunk
    assert not classify_trunk_invite(
        _invite(received_via_trunk=True), enabled=True, trunk=unregistered
    ).received_via_trunk
    unregistered.accepts_inbound_source.assert_not_called()














def test_static_trunk_classifies_only_explicitly_allowed_sources():
    from custom_components.voip_stack.drivers.sip.sip_trunk import SipTrunkClient, SipTrunkConfig

    trunk = SipTrunkClient(
        config=SipTrunkConfig(options_interval=30, enabled=True, transport="udp", server="198.51.100.20",
                             port=5060, domain="", username="", auth_username="",
                             password="", expires=300, register=False,
                             allowed_ips=("198.51.100.20",)),
        local_ip="192.0.2.1", local_sip_port=5060,
    )
    assert not trunk.registered
    assert classify_trunk_invite(_invite(), enabled=True, trunk=trunk).received_via_trunk
    from dataclasses import replace
    stranger = replace(_invite(), source_host="198.51.100.21")
    assert not classify_trunk_invite(stranger, enabled=True, trunk=trunk).received_via_trunk
    assert not classify_trunk_invite(_invite(), enabled=False, trunk=trunk).received_via_trunk
