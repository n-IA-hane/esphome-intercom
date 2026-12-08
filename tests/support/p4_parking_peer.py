"""Loopback P4 signaling profile with real, independently generated and decoded L16 RTP."""

import asyncio
from collections import deque
import math
import socket
import struct

from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol


class P4ParkingPeer:
    def __init__(self, account, sip_port):
        self.account, self.sip_port = account, sip_port
        self.audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.audio.bind(("127.0.0.2", 0))
        self.audio.setblocking(False)
        self.received = deque(maxlen=400)
        self.tasks = []
        self.client = SipCallClient(local_ip="127.0.0.2", local_name="Waveshare P4 Touch",
            local_uri_user=account.username, username=account.username, password=account.password,
            local_sip_port=0, local_rtp_port=self.audio.getsockname()[1],
            supported_send_formats=[AudioFormat(16000, frame_ms=20), AudioFormat(48000, frame_ms=10)],
            supported_recv_formats=[AudioFormat(48000, frame_ms=10), AudioFormat(16000, frame_ms=20)],
            supported_send_rtp_formats=(sdp.RtpPcmFormat(96, "L16", 48000, 1, 10),
                                        sdp.RtpPcmFormat(97, "L16", 16000, 1, 20)),
            supported_recv_rtp_formats=(sdp.RtpPcmFormat(96, "L16", 48000, 1, 10, max_frame_ms=20),
                                        sdp.RtpPcmFormat(97, "L16", 16000, 1, 20, max_frame_ms=20)))

    async def start(self):
        client = self.client
        client.transport, client.protocol = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.2", 0))
        client.local_sip_port = client.transport.get_extra_info("sockname")[1]
        uri = f"sip:127.0.0.1:{self.sip_port}"

        async def register(cseq, authorization=None):
            user = self.account.username
            headers = [
                ("Via", f"SIP/2.0/UDP 127.0.0.2:{client.local_sip_port};branch=z9hG4bK-park-p4-{cseq};rport"),
                ("From", f"<sip:{user}@127.0.0.1>;tag=park-p4"), ("To", f"<sip:{user}@127.0.0.1>"),
                ("Call-ID", "p4-park-software-registration"), ("CSeq", f"{cseq} REGISTER"),
                ("Contact", f"<sip:{user}@127.0.0.2:{client.local_sip_port}>"), ("Expires", "120"),
            ]
            if authorization:
                headers.append(("Authorization", authorization))
            client.transport.sendto(sip.build_request("REGISTER", uri, headers), ("127.0.0.1", self.sip_port))
            async with asyncio.timeout(3):
                while True:
                    data, _peer = await client.queue.get()
                    message = sip.parse_message(data)
                    if message.is_response and message.header("CSeq") == f"{cseq} REGISTER":
                        return message

        challenge = await register(1)
        assert challenge.status_code == 401
        auth = build_digest_authorization(challenge_header=challenge.header("WWW-Authenticate"),
            username=self.account.username, password=self.account.password, method="REGISTER", uri=uri)
        assert (await register(2, auth)).status_code == 200

    def start_media(self):
        self.tasks = [asyncio.create_task(self._send()), asyncio.create_task(self._receive()),
                      asyncio.create_task(self.client.wait_for_dialog_termination())]

    async def _send(self):
        loop = asyncio.get_running_loop()
        seq = timestamp = 0
        while self.client.dialog is not None:
            dialog = self.client.dialog
            fmt = dialog.send_format
            assert fmt.encoding == "L16" and fmt.channels == 1
            count = round(fmt.sample_rate * fmt.frame_ms / 1000)
            samples = [round(7800 * math.sin(2 * math.pi * 450 * (timestamp + n) / fmt.sample_rate))
                       for n in range(count)]
            packet = rtp.build_packet(rtp.RtpPacket(fmt.payload_type, seq, timestamp,
                0x50440001, struct.pack(f"!{count}h", *samples)))
            await loop.sock_sendto(self.audio, packet, (dialog.remote_rtp_host, dialog.remote_rtp_port))
            seq, timestamp = (seq + 1) & 65535, (timestamp + count) & 0xFFFFFFFF
            await asyncio.sleep(fmt.frame_ms / 1000)

    async def _receive(self):
        loop = asyncio.get_running_loop()
        while True:
            data = await loop.sock_recv(self.audio, 8192)
            packet = rtp.parse_packet(data)
            dialog = self.client.dialog
            if dialog is not None and packet.payload_type == dialog.recv_format.payload_type:
                assert dialog.recv_format.encoding == "L16"
                self.received.append((packet.timestamp, packet.ssrc, packet.payload))

    def decoded_rx(self):
        import numpy as np
        packets = tuple(self.received)
        return np.frombuffer(b"".join(payload for _ts, _ssrc, payload in packets),
            dtype=">i2").astype("<i2").tobytes()

    def receive_clock(self):
        packets = tuple(self.received)[-12:]
        fmt = self.client.dialog.recv_format
        samples = round(fmt.sample_rate * fmt.frame_ms / 1000)
        ssrcs = {ssrc for _timestamp, ssrc, _audio in packets}
        deltas = [(following[0] - previous[0]) & 0xFFFFFFFF
                  for previous, following in zip(packets, packets[1:])]
        assert len(packets) == 12 and len(ssrcs) == 1
        assert {len(audio) // 2 for _timestamp, _ssrc, audio in packets} == {samples}
        assert deltas.count(samples) >= 8 and all(delta >= samples and delta % samples == 0 for delta in deltas)
        return {"ssrc": next(iter(ssrcs)), "samples_per_packet": samples, "timestamp_deltas": deltas}

    async def close(self):
        for task in self.tasks:
            task.cancel()
        results = await asyncio.gather(*self.tasks, return_exceptions=True)
        try:
            await self.client.close()
        finally:
            self.audio.close()
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                raise result
