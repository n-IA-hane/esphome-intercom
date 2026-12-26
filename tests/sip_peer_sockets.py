"""Own both ports advertised by the independent UDP SIP test peers."""

from contextlib import ExitStack
import errno
import secrets
import socket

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
