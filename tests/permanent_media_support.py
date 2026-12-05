"""Real per-leg resources for isolated media tests, without a PBX session.

Each fixture owns its two bound UDP descriptors until explicit leg teardown.
The production relay never receives socket ownership or mutable peer state.
"""

import asyncio

from custom_components.voip_stack.drivers.sip.calls import SipClientBinding
from custom_components.voip_stack.pbx.call.phases import LegKind
import socket
from types import SimpleNamespace

from .voip_phase1_support import _load_intercom_module

audio_module = _load_intercom_module("drivers.sip.audio_media_leg")
media_module = _load_intercom_module("pbx.bridge.media_leg")
stream_module = _load_intercom_module("drivers.sip.media_stream")
media_ports = _load_intercom_module("ha.media.media_ports")
relay_module = _load_intercom_module("drivers.sip.sip_rtp_bridge")
rtp = _load_intercom_module("rtp")


def attach_runtime(hass, registry, *, compose_drivers=False):
    """Use the real entry runtime and port pool in isolated socket tests."""
    endpoints = getattr(registry, "_endpoint_registry", None)
    if endpoints is None:
        endpoints = _load_intercom_module("pbx.account.endpoint_registry").EndpointRegistry()
    runtime = _load_intercom_module("ha.runtime.entry").VoipStackRuntime(
        transport_config={}, assist_config={}, trunk_config={},
        endpoints=endpoints,
        phones=None, sip=registry,
    )
    entry = SimpleNamespace(runtime_data=runtime, subentries={}, data={})
    hass.config_entries = SimpleNamespace(async_entries=lambda _domain: (entry,))
    from custom_components.voip_stack.ha.sip.in_dialog import CallDigits
    from custom_components.voip_stack.ha.presentation.dtmf_events import publish_dtmf_event
    runtime.services.adopt("call_digits", CallDigits(hass, registry, publish_dtmf_event))
    from unittest.mock import Mock
    from custom_components.voip_stack.ha.web.phone_views import WebPhoneViews

    views = Mock(spec_set=WebPhoneViews)
    views.diagnostics.side_effect = lambda _endpoint_id: hass.store
    runtime.services.adopt("web_phone_views", views)
    if compose_drivers:
        from custom_components.voip_stack.ha.composition.driver_composition import compose_leg_drivers
        compose_leg_drivers(hass, runtime)
    return runtime


def sip_leg_ports(registry):
    """Connect standalone SIP leg fixtures to the normal host adapters."""
    from custom_components.voip_stack.ha.composition.driver_composition import compose_sip_leg_ports

    hass = SimpleNamespace()
    attach_runtime(hass, registry)
    return compose_sip_leg_ports(hass)


def make_audio_leg(peer, port=0, *, rtp_socket=None, contract=None):
    """Bind RTP/RTCP once and initialize the accepted peer contract."""
    while True:
        sockets = [rtp_socket or socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM)]
        try:
            if rtp_socket is None:
                sockets[0].bind(("127.0.0.1", port))
            selected = sockets[0].getsockname()[1]
            if selected == 65535:
                raise OSError("No adjacent RTCP port")
            sockets[1].bind(("127.0.0.1", selected + 1))
            break
        except OSError:
            for sock in sockets:
                sock.close()
            if port or rtp_socket is not None:
                raise
    for sock in sockets:
        sock.setblocking(False)
    stream = stream_module.MediaStream(selected, rtp_socket=sockets[0], rtcp_socket=sockets[1])
    sender = rtp.AudioRtpSenderState.create(ssrc=peer.ssrc)
    sender.sequence, sender.timestamp = peer.sequence, peer.timestamp
    sender.use_clock_rate(peer.clock_rate or peer.outbound_rtp_format.rtp_clock_rate)
    if contract is None:
        contract = relay_module.peer_audio_contract(peer, call_id=f"fixture-{selected}")
    leg = audio_module.AudioMediaLeg(contract, stream, sender=sender)
    auxiliary = rtp.AudioRtpSenderState.create(ssrc=peer.dtmf_ssrc)
    auxiliary.sequence, auxiliary.timestamp = peer.dtmf_sequence, peer.dtmf_timestamp
    auxiliary.use_clock_rate(peer.outbound_dtmf_clock_rate)
    leg._dtmf_source = auxiliary
    return leg


def make_relay(left, right, *, left_port=0, right_port=0, **options):
    return relay_module.SipRtpRelay(left_media=make_audio_leg(left, left_port),
        right_media=make_audio_leg(right, right_port), **options)


async def close_relay(relay):
    try:
        await relay.stop()
    finally:
        await asyncio.gather(relay.left_media.close(), relay.right_media.close())


class MemoryDatagramTransport:
    """Record encoded datagrams while real leg codecs and clocks run."""

    def __init__(self):
        self.sent = []
        self.closed = False
        self.close_calls = 0

    def sendto(self, raw, address):
        self.sent.append((bytes(raw), address))

    def is_closing(self):
        return self.closed

    def close(self):
        self.closed = True
        self.close_calls += 1


def make_memory_relay(left, right, *, left_port=42000, right_port=42002,
                      transports=None, **options):
    """Use permanent legs for focused packet tests without a UDP bind."""
    transports = transports or (MemoryDatagramTransport(), MemoryDatagramTransport())
    legs = []
    for peer, port, transport in zip((left, right), (left_port, right_port), transports, strict=True):
        stream = stream_module.MediaStream(port)
        stream.rtp_transport = transport
        sender = rtp.AudioRtpSenderState.create(ssrc=peer.ssrc)
        sender.sequence, sender.timestamp = peer.sequence, peer.timestamp
        sender.use_clock_rate(peer.clock_rate or peer.outbound_rtp_format.rtp_clock_rate)
        leg = audio_module.AudioMediaLeg(relay_module.peer_audio_contract(peer,
            call_id=f"fixture-{port}"), stream, sender=sender)
        auxiliary = rtp.AudioRtpSenderState.create(ssrc=peer.dtmf_ssrc)
        auxiliary.sequence, auxiliary.timestamp = peer.dtmf_sequence, peer.dtmf_timestamp
        auxiliary.use_clock_rate(peer.outbound_dtmf_clock_rate)
        leg._dtmf_source = auxiliary
        stream.prepare_consumer(leg, leg.receive_rtp, leg.receive_rtcp).commit()
        legs.append(leg)
    relay = relay_module.SipRtpRelay(left_media=legs[0], right_media=legs[1], **options)
    relay._connection = relay._prepare_connections()
    relay.commit()
    return relay


class MemoryMediaStream(stream_module.MediaStream):
    """Only binding physical sockets is replaced by the two recorded transports."""

    async def _start(self):
        self.validate_binding(require_bound=True)


def make_memory_audio_leg(contract, port=42000):
    """Use the production codec/admission owner with recorded datagrams."""
    stream = MemoryMediaStream(port)
    stream.rtp_transport = MemoryDatagramTransport()
    stream.rtcp_transport = MemoryDatagramTransport()
    leg = audio_module.AudioMediaLeg(contract, stream)
    stream.prepare_consumer(leg, leg.receive_rtp, leg.receive_rtcp).commit()
    return leg


def connect_memory_video(relay):
    """Commit real video consumer tokens around recorded UDP boundaries."""
    prepared = {}
    for side, stream in relay._streams.items():
        stream.rtp_transport = MemoryDatagramTransport()
        stream.rtcp_transport = MemoryDatagramTransport()
        relay._transports[(side, False)] = stream.rtp_transport
        relay._transports[(side, True)] = stream.rtcp_transport
        prepared[side] = stream.prepare_consumer(relay,
            lambda data, addr, side=side: relay.handle_rtp(side, data, addr),
            lambda data, addr, side=side: relay.handle_rtcp(side, data, addr))
    relay._prepared_consumers = prepared
    relay._connection = media_module.MediaConnection(*prepared.values())
    relay.commit()
    for stream in relay._streams.values():
        stream.rtp_transport.sent.clear()
        stream.rtcp_transport.sent.clear()
    return relay


def make_reserved_relay(hass, reservation, left, right, **options):
    """Promote initially reserved sockets into two independent permanent legs."""
    legs = [media_ports.acquire_audio_leg(hass,
        relay_module.peer_audio_contract(peer, call_id=f"fixture-{port}"),
        port, reservation=reservation)
        for port, peer in zip(reservation.ports, (left, right), strict=True)]
    return relay_module.SipRtpRelay(left_media=legs[0], right_media=legs[1], **options)


async def publish_relay_strategies(hass, relay, strategies):
    """Publish test strategies on real prepared consumer tokens, atomically.

    ``strategies`` maps each side to ``(client_or_none, strategy)``. CallLegs
    and their canonical media must already be registered in the real runtime.
    The dispatcher is installed once; subsequent routing changes replace only
    consumer tokens, exactly as they do at the production core boundary.
    """
    from custom_components.voip_stack.drivers.sip.dialog_signaling import ensure_leg_signaling
    from custom_components.voip_stack.ha.runtime.entry import call_runtime_artifacts

    await relay.prepare()
    for side, prepared in zip(("left", "right"), relay.prepared_attachments, strict=True):
        client, strategy = strategies[side]
        if client is not None:
            ensure_leg_signaling(call_runtime_artifacts(hass), client)
        assert not prepared.committed
        prepared.validate()
        prepared.attachment.signaling = strategy
    relay.commit()


def registered_relay(relay, dialogs, *, call_id="logical-source", clients=None, compose_drivers=False):
    """Give an isolated relay real CallLegs and a real registry for offers."""
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry

    hass = SimpleNamespace(data={}, loop=asyncio.get_running_loop(),
        async_create_task=lambda coro, *a, **k: asyncio.create_task(coro))
    registry = CallRegistry(allow_dark_sessions=True)
    attach_runtime(hass, registry, compose_drivers=compose_drivers)
    session = registry.upsert(call_id, owner="sip_bridge", state="in_call")
    if clients is None:
        from .accepted_sip_test_inputs import accepted_sip_client
        clients = tuple(accepted_sip_client(dialog.call_id, dialog=dialog) for dialog in dialogs)
    for side, dialog, client in zip(("left", "right"), dialogs, clients, strict=True):
        registry.add_leg(call_id, dialog.call_id, kind=LegKind.SIP, role="caller" if side == "left" else "callee", state="in_call")
        if client is not None:
            registry.observe_leg(call_id, dialog.call_id,
                kind=LegKind.SIP, role="caller" if side == "left" else "callee", state="in_call", bind_signaling=SipClientBinding(client))
        audio = getattr(relay, side + "_media")
        if compose_drivers:
            audio.prepare_media_update(dialog).commit()
        registry.attach_leg_media(call_id, dialog.call_id, "audio", audio)
        if relay.video_relay is not None:
            registry.attach_leg_media(call_id, dialog.call_id, "video", getattr(relay.video_relay, side + "_stream"))
    registry.attach_relay(call_id, relay)
    return SimpleNamespace(hass=hass, registry=registry, session=session, clients=clients)
