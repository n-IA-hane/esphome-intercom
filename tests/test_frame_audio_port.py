"""Permanent PCM ports obey the same exact attachment and leg lifetime rules."""

import asyncio
import struct
import unittest
from unittest.mock import patch

from .voip_phase1_support import _load_intercom_module, audio_format

frames = _load_intercom_module("drivers.ws.frame_audio_port")
media = _load_intercom_module("pbx.bridge.media_leg")
owners = _load_intercom_module("ha.web.websocket_owner")
PCM = audio_format.AudioFormat(16000, audio_format.PcmFormat.S16LE, 1, 20)


def pcm(value, fmt=PCM):
    return struct.pack("<h", value) * fmt.nominal_frame_samples * fmt.channels


def document(port, *, current=lambda: True, owner=None):
    owner = owner or owners.MediaWebSocketOwner(client_id="document")
    return port.acquire_document(owner, is_current=current)


class FrameAudioPortTest(unittest.IsolatedAsyncioTestCase):
    async def test_keypad_uses_exact_lease_and_committed_consumer_across_rollback(self):
        # A keypad does not require the document to transmit microphone PCM.
        port = frames.FrameAudioPort(input_format=PCM, output_format=PCM, direction="sendonly")
        heard, rejected = [], []
        previous = port.prepare_consumer("application", on_pcm=lambda *_args: None,
            on_dtmf=heard.append).commit()
        first = document(port)
        self.assertTrue(first.send_dtmf("5", duration_ms=240))
        self.assertFalse(first.send(pcm(99)))
        report = heard[0]
        self.assertEqual((report.digit, report.duration_ms, report.transport, report.first),
            ("5", 240, "browser", True))
        self.assertFalse(hasattr(report, "ssrc") or hasattr(report, "timestamp"))
        connection = media.MediaConnection(port.prepare_consumer("rejected", on_pcm=lambda *_args: None,
            on_dtmf=rejected.append))
        with patch.object(port, "flush_pending", side_effect=ValueError("rejected publication")):
            with self.assertRaisesRegex(ValueError, "rejected publication"):
                connection.commit()
        self.assertTrue(previous.current)
        second = document(port)
        self.assertFalse(first.send_dtmf("6", duration_ms=180))
        self.assertTrue(second.send_dtmf("A", duration_ms=320))
        self.assertEqual([(item.digit, item.duration_ms) for item in heard], [("5", 240), ("A", 320)])
        self.assertEqual(rejected, [])
        with self.assertRaises(ValueError):
            second.send_dtmf("X")
        with self.assertRaises(ValueError):
            second.send_dtmf("1", duration_ms="bad")
        await port.close()
        self.assertFalse(second.send_dtmf("7"))
        self.assertEqual(len(heard), 2)

    async def test_reconnect_keeps_transport_and_consumer_but_revokes_exact_document(self):
        port = frames.FrameAudioPort(input_format=PCM, output_format=PCM)
        received, discontinuities = [], []
        attachment = port.prepare_consumer("room", on_pcm=lambda data, fmt: received.append((data, fmt)),
            on_discontinuity=lambda: discontinuities.append(True)).commit()
        first = document(port)
        self.assertTrue(first.send(pcm(100)))
        port.send_pcm(pcm(200), PCM)
        second = document(port)
        self.assertFalse(first.current)
        self.assertTrue(first.released.is_set())
        with self.assertRaises(media.StaleMediaConnection):
            await first.receive()
        self.assertFalse(first.send(pcm(9000)))
        self.assertFalse(first.release())
        self.assertIs(port.document, second)
        self.assertTrue(attachment.current)
        self.assertTrue(second.frames.empty())
        self.assertTrue(second.send(pcm(300)))
        port.send_pcm(pcm(400), PCM)
        self.assertEqual(await second.receive(), pcm(400))
        self.assertEqual(received, [(pcm(100), PCM), (pcm(300), PCM)])
        self.assertGreaterEqual(len(discontinuities), 2)
        self.assertTrue(second.release())
        self.assertFalse(port.closed)
        self.assertTrue(attachment.current)
        await port.close()

    async def test_revocation_and_call_generation_reject_frames_before_teardown(self):
        port = frames.FrameAudioPort(input_format=PCM, output_format=PCM)
        accepted = []
        port.prepare_consumer("room", on_pcm=lambda data, _fmt: accepted.append(data)).commit()
        generation = 1
        owner = owners.MediaWebSocketOwner(client_id="document")
        lease = document(port, current=lambda: generation == 1, owner=owner)
        self.assertTrue(lease.send(pcm(1)))
        generation = 2
        self.assertFalse(lease.send(pcm(2)))
        self.assertEqual(port.send_pcm(pcm(3), PCM), 0)
        with self.assertRaises(media.StaleMediaConnection):
            document(port, current=lambda: False)
        self.assertIs(port.document, lease)
        generation = 1
        owner.revoke()
        self.assertFalse(lease.send(pcm(4)))
        self.assertEqual(port.send_pcm(pcm(5), PCM), 0)
        self.assertEqual(accepted, [pcm(1)])
        await port.close()
        self.assertTrue(lease.released.is_set())

    async def test_direction_gates_both_edges_without_destroying_consumer(self):
        for direction, receive, send in (
            ("sendrecv", True, True), ("sendonly", False, True),
            ("recvonly", True, False), ("inactive", False, False),
        ):
            with self.subTest(direction=direction):
                port = frames.FrameAudioPort(input_format=PCM, output_format=PCM, direction=direction)
                accepted = []
                attachment = port.prepare_consumer("room", on_pcm=lambda data, _fmt: accepted.append(data)).commit()
                lease = document(port)
                self.assertEqual(lease.send(pcm(11)), receive)
                self.assertEqual(port.send_pcm(pcm(22), PCM), int(send))
                self.assertEqual(accepted, [pcm(11)] if receive else [])
                self.assertEqual(port.rx_suppressed, int(not receive))
                self.assertEqual(port.tx_suppressed, int(not send))
                if send:
                    self.assertEqual(await lease.receive(), pcm(22))
                else:
                    self.assertTrue(lease.frames.empty())
                self.assertTrue(attachment.current)
                await port.close()

    async def test_packet_quanta_are_converted_at_the_port_and_reconnect_drops_partial_audio(self):
        ten = audio_format.AudioFormat(16000, audio_format.PcmFormat.S16LE, 1, 10)
        port = frames.FrameAudioPort(input_format=ten, output_format=ten)
        received = []
        port.prepare_consumer("room", on_pcm=lambda data, _fmt: received.append(data), pcm_format=PCM).commit()
        first = document(port)
        self.assertTrue(first.send(pcm(1, ten)))
        self.assertEqual(received, [])
        second = document(port)
        self.assertTrue(second.send(pcm(2, ten)))
        self.assertTrue(second.send(pcm(3, ten)))
        self.assertEqual(received, [pcm(2, ten) + pcm(3, ten)])
        self.assertEqual(port.send_pcm(pcm(4, ten) + pcm(5, ten), PCM), 2)
        self.assertEqual(await second.receive(), pcm(4, ten))
        self.assertEqual(await second.receive(), pcm(5, ten))
        for bad in (b"", bytes(ten.nominal_frame_bytes - 1), bytes(ten.nominal_frame_bytes + 1)):
            with self.assertRaises(ValueError):
                second.send(bad)
        await port.close()

    async def test_slow_document_keeps_bounded_latest_audio_and_close_wakes_receiver(self):
        port = frames.FrameAudioPort(input_format=PCM, output_format=PCM)
        lease = document(port)
        for value in range(20):
            port.send_pcm(pcm(value), PCM)
        self.assertEqual(port.dropped_frames, 12)
        self.assertEqual([await lease.receive() for _ in range(8)], [pcm(value) for value in range(12, 20)])
        waiting = asyncio.create_task(lease.receive())
        await asyncio.sleep(0)
        await port.close()
        with self.assertRaises(media.StaleMediaConnection):
            await waiting
        self.assertTrue(port.closed)
        self.assertTrue(port.quiesced)
        self.assertFalse(lease.send(pcm(30)))
        with self.assertRaises(media.StaleMediaConnection):
            port.prepare_consumer("late", on_pcm=lambda *_args: None)

    async def test_common_connection_rollback_preserves_previous_pcm_owner_and_newer_commit(self):
        left = frames.FrameAudioPort(input_format=PCM, output_format=PCM)
        right = frames.FrameAudioPort(input_format=PCM, output_format=PCM)
        heard = []
        old = left.prepare_consumer("previous", on_pcm=lambda data, _fmt: heard.append(data)).commit()
        lease = document(left)
        connection = media.MediaConnection(
            left.prepare_consumer("new", on_pcm=lambda *_args: None),
            right.prepare_consumer("new", on_pcm=lambda *_args: None),
        )
        left.send_pcm(pcm(10), PCM)

        def fail_flush():
            left.send_pcm(pcm(99), PCM)
            raise RuntimeError("flush failed")

        with patch.object(right, "flush_pending", side_effect=fail_flush):
            with self.assertRaisesRegex(RuntimeError, "flush failed"):
                connection.commit()
        self.assertTrue(old.current)
        self.assertIsNone(right.attachment)
        left.send_pcm(pcm(11), PCM)
        self.assertEqual(await lease.receive(), pcm(10))
        self.assertEqual(await lease.receive(), pcm(11))
        self.assertEqual(left.dropped_frames, 1)
        self.assertTrue(lease.send(pcm(71)))
        self.assertEqual(heard, [pcm(71)])
        obsolete = media.MediaConnection(left.prepare_consumer("obsolete", on_pcm=lambda *_args: None))
        obsolete.commit()
        left.send_pcm(pcm(12), PCM)
        successor = left.prepare_consumer("successor", on_pcm=lambda *_args: None).commit()
        self.assertFalse(obsolete.rollback())
        self.assertFalse(old.detach())
        self.assertTrue(successor.current)
        left.send_pcm(pcm(13), PCM)
        self.assertEqual(await lease.receive(), pcm(13))
        self.assertEqual(left.dropped_frames, 2)
        self.assertFalse(left.closed)
        await asyncio.gather(left.close(), right.close())
