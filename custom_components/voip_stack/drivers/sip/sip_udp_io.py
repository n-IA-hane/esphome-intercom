# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""UDP signaling sockets and bounded ingress for SIP clients and trunks."""

from __future__ import annotations

import asyncio
import errno
import socket
import sys

from .sip_capture import capture_io

from ...core.utilities.queue_utils import put_drop_oldest


class SipDatagramQueueProtocol(asyncio.DatagramProtocol):
    """Place datagrams in a bounded queue, dropping the oldest on overload."""

    def __init__(self, queue: asyncio.Queue[tuple[bytes, tuple[str, int]]]) -> None:
        self.queue = queue
        self.transport: asyncio.DatagramTransport | None = None
        self.dropped_packets = 0

    async def bind(
        self, family: socket.AddressFamily, *, allow_fragmentation: bool, local_port: int = 0,
    ) -> asyncio.DatagramTransport:
        """Bind the signaling socket and apply its IP policy before first use."""
        ipv6 = family == socket.AF_INET6
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: self, local_addr=("::" if ipv6 else "0.0.0.0", local_port), family=family,
        )
        if not allow_fragmentation:
            return transport
        if sys.platform == "linux":
            # Linux UAPI IPV6_MTU_DISCOVER / IP_MTU_DISCOVER. Python does
            # not always expose these constants. Zero selects PMTUDISC_DONT.
            option = 23 if ipv6 else 10
        elif ipv6:
            option = getattr(socket, "IPV6_DONTFRAG", None)
        else:
            option = getattr(socket, "IP_DONTFRAG", getattr(socket, "IP_DONTFRAGMENT", None))
        if option is not None:
            level = socket.IPPROTO_IPV6 if ipv6 else socket.IPPROTO_IP
            try:
                transport.get_extra_info("socket").setsockopt(level, option, 0)
            except OSError as err:
                if err.errno not in (errno.ENOPROTOOPT, errno.EOPNOTSUPP):
                    transport.close()
                    raise
        return transport

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr) -> None:
        capture_io(data, self.transport, addr)
        if put_drop_oldest(self.destination_queue(data), (data, addr[:2])):
            self.dropped_packets += 1

    def destination_queue(self, data: bytes):
        return self.queue
