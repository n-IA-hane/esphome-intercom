"""Real per-leg resources for isolated media tests, without a PBX session.

Each fixture owns its two bound UDP descriptors until explicit leg teardown.
The production relay never receives socket ownership or mutable peer state.
"""

import asyncio
import socket
from types import SimpleNamespace

from .voip_phase1_support import _load_intercom_module

audio_module = _load_intercom_module("audio_media_leg")
media_module = _load_intercom_module("media_leg")
relay_module = _load_intercom_module("sip_rtp_bridge")
rtp = _load_intercom_module("rtp")


def attach_runtime(hass, registry):
    """Use the real entry runtime and port pool in isolated socket tests."""
    endpoints = getattr(registry, "_endpoint_registry", None)
    if endpoints is None:
        endpoints = _load_intercom_module("endpoint_registry").EndpointRegistry()
    runtime = _load_intercom_module("runtime_data").VoipStackRuntime(
        transport_config={}, assist_config={}, trunk_config={},
        endpoints=endpoints,
        phones=None, sip=registry,
    )
    entry = SimpleNamespace(runtime_data=runtime)
    hass.config_entries = SimpleNamespace(async_entries=lambda _domain: (entry,))
    return runtime


def make_audio_leg(peer, port=0, *, rtp_socket=None):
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
    stream = media_module.MediaStream(selected, rtp_socket=sockets[0], rtcp_socket=sockets[1])
    sender = rtp.AudioRtpSenderState.create(ssrc=peer.ssrc)
    sender.sequence, sender.timestamp = peer.sequence, peer.timestamp
    sender.use_clock_rate(peer.clock_rate or peer.outbound_rtp_format.rtp_clock_rate)
    leg = audio_module.AudioMediaLeg(relay_module.peer_audio_contract(peer,
        call_id=f"fixture-{selected}"), stream, sender=sender)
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
        stream = media_module.MediaStream(port)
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


def make_memory_audio_leg(contract, port=42000):
    """Use the production codec/admission owner with recorded datagrams."""
    stream = media_module.MediaStream(port)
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
    legs = [audio_module.acquire_audio_leg(hass,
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
    from custom_components.voip_stack.media_signaling import prepare_audio_strategy

    await relay.prepare()
    for side, prepared in zip(("left", "right"), relay.prepared_attachments, strict=True):
        client, strategy = strategies[side]
        if client is None:
            prepared.attachment.signaling = strategy
        else:
            prepare_audio_strategy(hass, client, prepared, strategy)
    relay.commit()


def registered_relay(relay, dialogs, *, call_id="logical-source", clients=None):
    """Give an isolated relay real CallLegs and a real registry for offers."""
    from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime

    hass = SimpleNamespace(data={}, loop=asyncio.get_running_loop(),
        async_create_task=lambda coro, *a, **k: asyncio.create_task(coro))
    registry = SipEndpointRuntime(allow_dark_sessions=True)
    attach_runtime(hass, registry)
    session = registry.upsert(call_id, owner="sip_bridge", state="in_call")
    clients = clients or tuple(SimpleNamespace(dialog=dialog,
        dialog_ids=SimpleNamespace(call_id=dialog.call_id), on_connected_identity=None)
        for dialog in dialogs)
    for side, dialog, client in zip(("left", "right"), dialogs, clients, strict=True):
        registry.add_leg(call_id, dialog.call_id, role="caller" if side == "left" else "callee", state="in_call")
        if client is not None:
            registry.observe_leg(call_id, dialog.call_id,
                role="caller" if side == "left" else "callee", state="in_call", dialog=client)
        registry.attach_leg_media(call_id, dialog.call_id, "audio", getattr(relay, side + "_media"))
        if relay.video_relay is not None:
            registry.attach_leg_media(call_id, dialog.call_id, "video", getattr(relay.video_relay, side + "_stream"))
    registry.attach_relay(call_id, relay)
    return SimpleNamespace(hass=hass, registry=registry, session=session, clients=clients)
