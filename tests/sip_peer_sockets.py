"""Own both ports advertised by the independent UDP SIP test peers."""

from contextlib import ExitStack, contextmanager
import errno
import secrets
import socket
from unittest.mock import patch

from custom_components.voip_stack.core.media.sockets import bind_sip_video_sockets


def reserve_udp_tcp_sockets(*, host="127.0.0.1", port=None):
    """Reserve one listener address on both transports before advertising it."""
    first = 31000 + secrets.randbelow(1000) if port is None else port
    for offset in range(128 if port is None else 1):
        selected = 31000 + (first - 31000 + offset) % 1000 if port is None else port
        with ExitStack() as pending:
            try:
                tcp = pending.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
                tcp.bind((host, selected))
                udp = pending.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                udp.bind((host, selected))
            except OSError as err:
                if port is not None or err.errno != errno.EADDRINUSE:
                    raise
                continue
            udp.setblocking(False)
            tcp.setblocking(False)
            pending.pop_all()
            return udp, tcp
    raise RuntimeError("No free UDP/TCP port in the SIP fixture range")


@contextmanager
def reserved_listener(loop):
    """Hand both bound sockets to asyncio without a close/rebind race between test workers."""
    udp, tcp = reserve_udp_tcp_sockets(host="0.0.0.0")
    address = udp.getsockname()
    datagram, server = loop.create_datagram_endpoint, loop.create_server

    def listen_udp(factory, *, local_addr=None, **options):
        if local_addr == address:
            return datagram(factory, sock=udp.dup(), **options)
        return datagram(factory, local_addr=local_addr, **options)

    def listen_tcp(factory, host=None, port=None, **options):
        if (host, port) == address:
            return server(factory, sock=tcp.dup(), **options)
        return server(factory, host, port, **options)

    with udp, tcp, patch.object(loop, "create_datagram_endpoint", listen_udp), patch.object(loop, "create_server", listen_tcp):
        yield address[1]


def bind_media_pair():
    """Use the standard binder and keep the implicit RTCP port unavailable to SIP."""
    for _ in range(32):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        try:
            return bind_sip_video_sockets(port)
        except OSError:
            continue
    raise RuntimeError("Could not reserve a test peer RTP/RTCP pair")
