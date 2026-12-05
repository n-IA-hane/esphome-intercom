"""A new passthrough receiver decodes without waiting for the source GOP."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


import asyncio
from copy import copy as copy
from dataclasses import replace
from fractions import Fraction
from unittest.mock import Mock
import json
import re
import socket
import struct

import pytest

from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO
from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.codec_policy import CodecPolicy
from custom_components.voip_stack.ha.composition.parking import ParkingCall, get_parking_lot
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.ha.configuration.store import config_entry

from .test_automation_originate_ha import lab as lab, register_shared_phone
from .test_parking_audio_pickup_ha import invite, media_socket, wait_for
from .test_trunk_calls_ha import sip_test_account
from .test_parking_video_lifecycle_ha import av_transaction_owner as av_transaction_owner

pytestmark = pytest.mark.ha


def video_pair(host):
    for _ in range(32):
        video = media_socket(host)
        control = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            control.bind((host, video.getsockname()[1] + 1))
        except OSError:
            video.close()
            control.close()
            continue
        control.setblocking(False)
        return video, control
    raise RuntimeError("No adjacent test RTP/RTCP pair available")


class SlowGopSource:
    """Independent H264 sender: PLI alone requests an extra IDR within its GOP."""

    def __init__(self, client, video, control):
        self.av = pytest.importorskip("av")
        import numpy as np

        self.client, self.video, self.control = client, video, control
        self.encoder = self.av.CodecContext.create("libx264", "w")
        self.encoder.width, self.encoder.height = 64, 48
        self.encoder.pix_fmt = "yuv420p"
        self.encoder.time_base, self.encoder.framerate = Fraction(1, 10), Fraction(10, 1)
        self.encoder.gop_size, self.encoder.max_b_frames = 60, 0
        self.encoder.thread_count = 1
        self.encoder.options = {"preset": "ultrafast", "tune": "zerolatency", "profile": "baseline",
            "level": "3.1", "forced-idr": "1", "x264-params": "repeat-headers=1:scenecut=0"}
        self.encoder.open()
        self.image = np.full((48, 64, 3), (40, 170, 220), dtype=np.uint8)
        self.frames, self.feedback, self.sequence = 0, [], 100
        self.ssrc, self.force_idr = 0x13572468, False
        self.tasks = []

    async def start(self):
        self.tasks = [asyncio.create_task(self.send()), asyncio.create_task(self.receive_feedback())]

    async def send(self):
        loop = asyncio.get_running_loop()
        while True:
            frame = self.av.VideoFrame.from_ndarray(self.image, format="rgb24")
            frame.pts, frame.time_base = self.frames, Fraction(1, 10)
            if self.force_idr:
                frame.pict_type = self.av.video.frame.PictureType.I
                self.force_idr = False
            encoded = b"".join(bytes(packet) for packet in self.encoder.encode(frame))
            dialog = self.client.dialog
            if dialog is not None and dialog.local_video_direction in {"sendonly", "sendrecv"}:
                nals = [value for value in re.split(b"\x00\x00\x00\x01|\x00\x00\x01", encoded) if value]
                for index, nal in enumerate(nals):
                    chunks = [nal] if len(nal) <= 1100 else [
                        bytes([(nal[0] & 0xE0) | 28, (nal[0] & 31)
                              | (0x80 if pos == 0 else 0) | (0x40 if pos + 1098 >= len(nal) - 1 else 0)])
                        + nal[1 + pos:1 + pos + 1098]
                        for pos in range(0, len(nal) - 1, 1098)
                    ]
                    for part, payload in enumerate(chunks):
                        marker = index == len(nals) - 1 and part == len(chunks) - 1
                        raw = struct.pack("!BBHII", 0x80, dialog.video_format.payload_type | (0x80 if marker else 0),
                            self.sequence & 0xFFFF, self.frames * 9000, self.ssrc) + payload
                        self.sequence += 1
                        await loop.sock_sendto(self.video, raw,
                            (dialog.remote_video_rtp_host, dialog.remote_video_rtp_port))
            self.frames += 1
            await asyncio.sleep(.1)

    async def receive_feedback(self):
        loop = asyncio.get_running_loop()
        while True:
            raw, _address = await loop.sock_recvfrom(self.control, 4096)
            offset = 0
            while offset + 4 <= len(raw):
                first, kind, words = struct.unpack_from("!BBH", raw, offset)
                size = (words + 1) * 4
                if size < 4 or offset + size > len(raw):
                    break
                if first >> 6 == 2 and kind == 206 and first & 31 == 1 and size == 12:
                    target = struct.unpack_from("!I", raw, offset + 8)[0]
                    assert target == self.ssrc
                    self.feedback.append(asyncio.get_running_loop().time())
                    self.force_idr = True
                offset += size

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


class H264Receiver:
    """Independent RTP depacketization and real libavcodec decoding."""

    def __init__(self, sock):
        av = pytest.importorskip("av")
        self.av, self.sock = av, sock
        self.decoder = av.CodecContext.create("h264", "r")
        self.decoder.thread_count = 1
        self.frames, self.errors, self.fragment, self.access_unit = [], [], bytearray(), bytearray()
        self.task = None

    async def start(self):
        self.task = asyncio.create_task(self.receive())

    async def receive(self):
        loop = asyncio.get_running_loop()
        while True:
            raw = await loop.sock_recv(self.sock, 65535)
            if len(raw) < 12 or raw[0] >> 6 != 2:
                continue
            offset = 12 + 4 * (raw[0] & 15)
            if raw[0] & 16:
                offset += 4 + 4 * int.from_bytes(raw[offset + 2:offset + 4], "big")
            payload = raw[offset:len(raw) - raw[-1] if raw[0] & 32 else len(raw)]
            if not payload:
                continue
            kind = payload[0] & 31
            if 1 <= kind <= 23:
                self.access_unit += b"\x00\x00\x00\x01" + payload
            elif kind == 28 and len(payload) > 2:
                if payload[1] & 128:
                    self.fragment = bytearray([(payload[0] & 224) | (payload[1] & 31)])
                self.fragment += payload[2:]
                if payload[1] & 64:
                    self.access_unit += b"\x00\x00\x00\x01" + self.fragment
                    self.fragment.clear()
            if raw[1] & 128 and self.access_unit:
                data = bytes(self.access_unit)
                self.access_unit.clear()
                try:
                    for frame in self.decoder.decode(self.av.Packet(data)):
                        self.frames.append((loop.time(), frame.to_ndarray(format="rgb24")))
                except self.av.error.InvalidDataError as error:
                    self.errors.append(str(error))

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


async def test_video_pickup_requests_recovery_for_new_passthrough_receiver(lab, monkeypatch, tmp_path):
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries

    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    lab.runtime.transport_config[CONF_SIP_VIDEO] = True
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    assert lab.calls is not None and lab.calls.active
    for index in range(2):
        await register_shared_phone(lab, index, network=True)
    registrar = _integration_services(lab.hass).get("registrar")
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    source_audio, picker_audio = media_socket("127.0.0.2"), media_socket("127.0.0.1")
    source_video, source_control = video_pair("127.0.0.2")
    operator_video, operator_control = video_pair("127.0.0.1")
    picker_video, picker_control = video_pair("127.0.0.1")
    fmt = sdp.RtpVideoFormat(payload_type=103, encoding="H264", profile_level_id="42e01f",
        packetization_mode=1, rtcp_feedback=("nack pli",))
    operator = lab.phones[0]

    def answer_video():
        request = operator.last_request
        audio = next(value for value in sdp.offered_pcm_formats(request.body)
                     if value.encoding == "L16" and value.sample_rate == 16000)
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Independent H264 receiver\r\n"
            "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {operator.rtp_socket.getsockname()[1]} RTP/AVP {audio.payload_type}\r\n"
            f"a=rtpmap:{audio.payload_type} L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n"
            f"m=video {operator_video.getsockname()[1]} RTP/AVP 103\r\na=rtpmap:103 H264/90000\r\n"
            "a=fmtp:103 profile-level-id=42e01f;packetization-mode=1;level-asymmetry-allowed=1\r\n"
            f"a=rtcp:{operator_control.getsockname()[1]}\r\na=rtcp-fb:103 nack pli\r\na=sendrecv\r\n")
        operator.respond(request, operator.remote, 200, body.encode())

    monkeypatch.setattr(operator, "answer", answer_video)
    accounts = [sip_test_account(lab, name) for name in ("bedroom1", "bedroom0")]
    common = {"local_sip_port": 0, "supported_formats": [AudioFormat(16000, frame_ms=20)],
              "codec_policy": CodecPolicy(audio=("L16",)), "video_formats": (fmt,)}
    source = SipCallClient(local_ip="127.0.0.2", local_name="Slow GOP source",
        username=accounts[0].username, password=accounts[0].password,
        local_rtp_port=source_audio.getsockname()[1], local_video_rtp_port=source_video.getsockname()[1], **common)
    picker = SipCallClient(local_ip="127.0.0.1", local_name="New H264 receiver",
        username=accounts[1].username, password=accounts[1].password,
        local_rtp_port=picker_audio.getsockname()[1], local_video_rtp_port=picker_video.getsockname()[1], **common)

    async def accept_update(_previous, _updated, _method):
        async def commit():
            return None
        return commit

    source.on_media_update = accept_update
    producer = SlowGopSource(source, source_video, source_control)
    original_receiver, new_receiver = H264Receiver(operator_video), H264Receiver(picker_video)
    watcher = None
    evidence = {}
    try:
        assert await invite(source, lab, "bedroom0") == "in_call"
        assert source.dialog.video_format is not None
        watcher = asyncio.create_task(source.wait_for_dialog_termination())
        call_id = source.dialog_ids.call_id
        await original_receiver.start()
        await producer.start()
        await wait_for(lambda: len(original_receiver.frames) >= 3)
        assert producer.frames < 20  # The next periodic IDR is several seconds away.
        await lab.hass.services.async_call("voip_stack", "park", {"device_id": "device-bedroom0"},
            blocking=True, return_response=True)
        parked = get_parking_lot(lab.hass).calls["701"]
        assert parked.session is lab.calls.get_session(call_id)
        assert parked.application is parked.session.control.application and parked.application.commit_receipt.current
        assert lab.calls.resource_for(call_id, "relay") is parked.application.media
        held = parked.application.media.video_hold
        assert held.current
        source_stream = held.stream
        await new_receiver.start()
        started = asyncio.get_running_loop().time()
        assert await invite(picker, lab, "701") == "in_call"
        accepted = asyncio.get_running_loop().time()
        await wait_for(lambda: not get_parking_lot(lab.hass).calls)
        video = lab.calls.resource_for(call_id, "relay").video_relay
        assert video.left_stream is source_stream and not video.transcoding
        async with asyncio.timeout(1.5):
            while not new_receiver.frames:
                await asyncio.sleep(.01)
        first, image = new_receiver.frames[0]
        assert image.shape == (48, 64, 3) and float(image.mean()) > 80
        assert producer.feedback and len(producer.feedback) <= 3
        evidence.update(invite_to_frame_ms=1000 * (first - started), accepted_to_frame_ms=1000 * (first - accepted),
            feedback_requests=len(producer.feedback), natural_gop_frames=60, decoded_shape=list(image.shape))
        await picker.terminate()
        await wait_for(lambda: not lab.calls.sessions)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        evidence.update(producer_frames=producer.frames, producer_feedback=producer.feedback,
            producer_errors=[repr(task.exception()) for task in producer.tasks
                             if task.done() and not task.cancelled() and task.exception() is not None],
            source_dialog=str(source.dialog), receiver_errors=original_receiver.errors,
            original_decoded=len(original_receiver.frames), new_decoded=len(new_receiver.frames),
            new_receiver_errors=new_receiver.errors)
        (tmp_path / "recovery.json").write_text(json.dumps(evidence, indent=2) + "\n")
        if picker.dialog is not None:
            await picker.terminate()
        elif source.dialog is not None:
            await source.terminate()
        await wait_for(lambda: not lab.calls.sessions)
        await producer.close()
        await original_receiver.close()
        await new_receiver.close()
        await picker.close()
        await source.close()
        if watcher is not None:
            await asyncio.gather(watcher, return_exceptions=True)
        for sock in (source_audio, picker_audio, source_video, source_control, operator_video,
                     operator_control, picker_video, picker_control):
            sock.close()
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)


@pytest.mark.parametrize("mode", ["picked_up", "forwarded", "uncommitted", "audio", "jpeg", "no_feedback", "held", "inactive", "cancelled", "parking", "replaced"])
async def test_connection_recovery_obeys_committed_media_contract(av_transaction_owner, monkeypatch, mode):
    from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay
    state = av_transaction_owner
    previous = state.video
    fmt = sdp.RtpVideoFormat(payload_type=103, encoding='H264', direction='sendonly', rtcp_feedback=('nack pli',))
    left = replace(previous.left, video_format=fmt, local_video_format=fmt)
    right = replace(previous.right, video_format=replace(fmt, direction='recvonly'),
        local_video_format=replace(fmt, direction='recvonly'))
    if mode == 'jpeg':
        left = replace(left, local_video_format=replace(fmt, encoding='JPEG'))
    elif mode == 'no_feedback':
        left = replace(left, local_video_format=replace(fmt, rtcp_feedback=()))
    elif mode == 'held':
        right = replace(right, connection_held=True)
    elif mode == 'inactive':
        left = replace(left, video_format=replace(fmt, direction='inactive'))
    video = SipVideoRtpRelay(left=left, right=right,
        left_stream=previous.left_stream, right_stream=previous.right_stream)
    request = Mock(wraps=video.request_keyframe)
    monkeypatch.setattr(video, 'request_keyframe', request)
    opposite_state = video.right.receive_state
    try:
        await video.prepare()
        assert request.call_count == 0
        if mode not in {'uncommitted', 'audio', 'cancelled', 'parking', 'replaced'}:
            video.commit()
            state.relay.video_relay = video
        elif mode == 'cancelled':
            await video.stop()
        elif mode == 'replaced':
            replacement = previous.left_stream.prepare_consumer(object(), lambda *_args: None).commit()
            from custom_components.voip_stack.pbx.bridge.media_leg import StaleMediaConnection
            with pytest.raises(StaleMediaConnection):
                video.commit()
            assert replacement.current
        expected = mode in {'picked_up', 'forwarded'}
        assert set(video._keyframe_requests) == ({'left'} if expected else set())
        assert request.call_count == (1 if expected or mode == 'no_feedback' else 0)
        assert video.right.receive_state is opposite_state and video.right.rx_ssrc is None
        # Closing either old application is inert: only the current connection
        # commit can request recovery on a physical media leg.
        from custom_components.voip_stack.apps.parking import Parking, ParkingSettings
        from custom_components.voip_stack.ha.composition.application_host import bind_application_policy
        from custom_components.voip_stack.ha.services.parking_services import ParkingServices

        from custom_components.voip_stack.ha.composition.local_application import attach_local_application
        from custom_components.voip_stack.pbx.call.session import SessionHandoff

        original_control = state.original.control
        with pytest.raises(RuntimeError, match='withdraw parked attachment'):
            with SessionHandoff(state.owner, state.original):
                slot = state.lot.reserve(state.original, slot='701')
                call = attach_local_application(ParkingCall, state.hass, state.original, None,
                    RosterEntry('park.701'), '127.0.0.1', lot=state.lot, parked=slot,
                    settings=ParkingSettings(timeout=0))
                bind_application_policy(call, lambda capability: Parking(capability,
                    ParkingServices(call.hass, call.lot, call.parked, call.settings, call.return_call), call.settings))
                receipt = call.commit_receipt
                assert receipt.current and state.original.control.application is call
                raise RuntimeError('withdraw parked attachment')
        assert not receipt.current and state.original.control is original_control
        successor = state.lot.reserve(state.original, slot='701')
        before = request.call_count
        await call.close('picked_up')
        await call.close('forwarded')
        assert request.call_count == before and state.original.live
        assert state.lot.calls['701'] is successor
        state.lot.release(successor)
    finally:
        await video.stop()
        await previous.stop()


async def test_connection_recovery_error_cannot_drop_committed_rtp(av_transaction_owner, monkeypatch):
    from custom_components.voip_stack.drivers.sip import sip_video_relay
    from custom_components.voip_stack.core import rtp
    state = av_transaction_owner
    video = state.video
    fmt = sdp.RtpVideoFormat(payload_type=103, encoding='H264', direction='sendonly', rtcp_feedback=('nack pli',))
    video.left = replace(video.left, video_format=fmt, rx_ssrc=123)
    video.right = replace(video.right, video_format=replace(fmt, direction='recvonly'))
    control = Mock()
    control.sendto.side_effect = OSError('RTCP transport closed')
    output = Mock()
    video._transports = {('left', True): control, ('right', False): output}
    clock = Mock(return_value=10.0)
    monkeypatch.setattr(sip_video_relay, 'monotonic', clock)
    video.request_connection_keyframes()
    assert control.sendto.call_count == 1
    for sequence, now in enumerate((10.0, 10.6, 11.2, 11.8), start=1):
        clock.return_value = now
        raw = rtp.build_packet(rtp.RtpPacket(103, sequence, sequence * 9000, 123, b'\x65\x88\x84'))
        video.handle_rtp('left', raw, (video.left.host, video.left.port))
        assert output.sendto.call_count == sequence
    assert control.sendto.call_count == 3
    assert video.rtcp_forwarded == 0 and video.dropped == 0 and video.forwarded == 4
    assert state.original.live and state.original.owner == 'bridge'
    assert state.owner.resource_for(state.original.call_id, 'relay') is state.relay
