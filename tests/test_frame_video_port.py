"""Encoded frame attachments preserve document grants and audio independence."""

import asyncio
import struct
import unittest

from .support.module_loader import load_voip_stack_module

video = load_voip_stack_module("drivers.ws.frame_video_port")
media = load_voip_stack_module("pbx.bridge.media_leg")
transactions = load_voip_stack_module("core.transactions")
owners = load_voip_stack_module("ha.web.websocket_owner")


def frame(payload=b"picture", *, key=True, timestamp=9000):
    return struct.pack("!BBI", 1, int(key), timestamp) + payload


def document(port, identity="document", *, current=lambda: True):
    owner = owners.MediaWebSocketOwner(client_id=identity)
    return port.acquire_document(owner, is_current=current)


class FrameVideoPortTest(unittest.IsolatedAsyncioTestCase):
    async def test_reconnect_replaces_only_exact_document_while_consumer_survives(self):
        port = video.FrameVideoPort()
        seen = []
        attachment = port.prepare_consumer("current-call", lambda data, _: seen.append(data)).commit()
        port.configure("sendrecv")
        old = document(port)
        self.assertTrue(old.send(frame(b"old")))
        port.emit(frame(b"queued"))
        current = document(port)
        self.assertTrue(old.released.is_set())
        self.assertFalse(old.send(frame(b"stale")))
        self.assertFalse(old.release())
        self.assertTrue(attachment.current)
        self.assertIs(port.document, current)
        self.assertTrue(current.frames.empty())
        self.assertTrue(current.send(frame(b"current")))
        self.assertEqual(seen, [frame(b"old"), frame(b"current")])
        self.assertTrue(port.emit(frame(b"live")))
        self.assertEqual(await current.receive(), frame(b"live"))
        await port.close()

    async def test_same_attachment_contract_handles_independent_directional_codecs(self):
        left, right = video.FrameVideoPort(), video.FrameVideoPort()
        left_doc, right_doc = document(left, "left"), document(right, "right")
        vp8, h264 = video.FrameVideoFormat("VP8"), video.FrameVideoFormat("H264")
        relation = video.FrameVideoConnection(left, right,
            left_direction="sendrecv", right_direction="sendrecv", is_current=lambda: True,
            left_to_right=vp8, right_to_left=h264)
        await relation.prepare()
        relation.commit()
        self.assertEqual((left.input_format, left.output_format), (vp8, h264))
        self.assertEqual((right.input_format, right.output_format), (h264, vp8))
        self.assertNotIn("payload_type", left.input_format.payload())
        self.assertTrue(left_doc.send(frame(b"vp8")))
        self.assertEqual(await right_doc.receive(), frame(b"vp8"))
        self.assertTrue(right_doc.send(frame(b"h264")))
        self.assertEqual(await left_doc.receive(), frame(b"h264"))
        relation.set_directions("recvonly", "sendonly")
        self.assertFalse(left_doc.send(frame(b"forbidden-camera")))
        self.assertTrue(right_doc.send(frame(b"still-receive")))
        self.assertEqual(await left_doc.receive(), frame(b"still-receive"))
        await relation.stop()
        await left.close()
        await right.close()

    async def test_slow_decoder_drops_prediction_chain_until_next_keyframe(self):
        port = video.FrameVideoPort()
        controls = []
        port.prepare_consumer("peer", lambda *_: None,
            lambda message, _: controls.append(message)).commit()
        port.configure("recvonly")
        lease = document(port)
        for index in range(3):
            self.assertTrue(port.emit(frame(bytes([index]), key=index == 0)))
        self.assertFalse(port.emit(frame(b"lost-delta", key=False)))
        self.assertTrue(lease.frames.empty())
        self.assertIn("request_key_frame", controls)
        self.assertFalse(port.emit(frame(b"still-delta", key=False)))
        self.assertTrue(port.emit(frame(b"fresh-key")))
        self.assertEqual(await lease.receive(), frame(b"fresh-key"))
        self.assertLessEqual(lease.frames.queued_bytes, lease.frames.max_bytes)
        await port.close()

    async def test_outer_publication_failure_restores_old_consumer_and_formats(self):
        left, right = video.FrameVideoPort(), video.FrameVideoPort()
        first = video.FrameVideoConnection(left, right, left_direction="sendrecv",
            right_direction="sendrecv", is_current=lambda: True)
        await first.prepare()
        first.commit()
        old_attachments = tuple(first._connection.attachments)
        left_doc, right_doc = document(left, "left"), document(right, "right")
        replacement = video.FrameVideoConnection(left, right, left_direction="sendonly",
            right_direction="recvonly", is_current=lambda: True,
            left_to_right=video.FrameVideoFormat("H264"))
        await replacement.prepare()
        with self.assertRaisesRegex(RuntimeError, "projection failed"):
            with transactions.MutationJournal():
                replacement.commit()
                self.assertTrue(replacement.connected)
                raise RuntimeError("projection failed")
        self.assertTrue(first.connected)
        self.assertFalse(replacement.connected)
        self.assertEqual((left.direction, right.direction), ("sendrecv", "sendrecv"))
        self.assertEqual(left.input_format.encoding, "VP8")
        self.assertTrue(all(attachment.current for attachment in old_attachments))
        await replacement.stop()
        self.assertTrue(first.connected)
        left_doc.send(frame(b"rollback-kept-peer"))
        self.assertEqual(await right_doc.receive(), frame(b"rollback-kept-peer"))
        await first.stop()
        await left.close()
        await right.close()

    async def test_late_retirement_cannot_disable_successor_or_its_document(self):
        left, right = video.FrameVideoPort(), video.FrameVideoPort()
        first = video.FrameVideoConnection(left, right, left_direction="sendrecv",
            right_direction="sendrecv", is_current=lambda: True)
        await first.prepare()
        first.commit()
        second = video.FrameVideoConnection(left, right, left_direction="recvonly",
            right_direction="sendonly", is_current=lambda: True)
        await second.prepare()
        second.commit()
        lease = document(left)
        await first.stop()
        self.assertTrue(second.connected)
        self.assertEqual(left.direction, "recvonly")
        self.assertTrue(lease.current)
        await second.stop()
        await left.close()
        await right.close()

    async def test_revoked_audio_receipt_and_malformed_frames_cannot_publish_video(self):
        current = True
        left, right = video.FrameVideoPort(), video.FrameVideoPort()
        relation = video.FrameVideoConnection(left, right, left_direction="sendrecv",
            right_direction="sendrecv", is_current=lambda: current)
        await relation.prepare()
        current = False
        with self.assertRaises(media.StaleMediaConnection):
            relation.commit()
        self.assertIsNone(left.attachment)
        port = video.FrameVideoPort()
        port.configure("sendrecv")
        lease = document(port)
        for malformed in (b"", struct.pack("!BBI", 2, 0, 0) + b"bad",
                          struct.pack("!BBI", 1, 2, 0) + b"bad", b"x" * (1024 * 1024 + 7)):
            with self.assertRaises(ValueError):
                lease.send(malformed)
        await port.close()
        await relation.rollback()
        await left.close()
        await right.close()
