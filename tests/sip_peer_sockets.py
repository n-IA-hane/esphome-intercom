"""Own both ports advertised by the independent UDP SIP test peers."""

import socket

from custom_components.voip_stack.core.media.sockets import bind_sip_video_sockets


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
