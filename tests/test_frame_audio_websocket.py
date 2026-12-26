"""The PCM WebSocket consumes a participant lease, never room membership."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import bind_document_audio, document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
from pathlib import Path
import struct
import tempfile
import types
import unittest
from unittest.mock import patch
import wave

from aiohttp import WSMsgType

from .permanent_media_support import attach_runtime, make_memory_audio_leg
from .test_frame_audio_port import PCM, frames, owners, pcm
from .voip_phase1_support import _load_audio_ws_runtime_module, _load_intercom_module, rtp, sdp

wire = _load_intercom_module("core.media.audio_ws")
terminal = _load_intercom_module("pbx.call.causes").TerminalReason


class Bus:
    def __init__(self):
        self.listeners = []

    def async_listen(self, _event_type, listener):
        self.listeners.append(listener)
        return lambda: self.listeners.remove(listener)


class WebSocket:
    """Only the network edge is controlled; registry, leg, port and worker are real."""

    def __init__(self, *, fail_control=False):
        self.messages = asyncio.Queue()
        self.output = asyncio.Queue()
        self.controls = []
        self.ready = asyncio.Event()
        self.closed = False
        self.fail_control = fail_control

    async def send_json(self, payload):
        if self.fail_control:
            raise ConnectionError("browser left before READY")
        self.controls.append(payload)
        self.ready.set()

    async def send_bytes(self, data):
        await self.output.put(bytes(data))

    def force_close(self):
        self.closed = True
        self.messages.put_nowait(types.SimpleNamespace(type=WSMsgType.CLOSED, data=None))

    async def close(self, **_kwargs):
        self.force_close()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.messages.get()

    def send_microphone(self, value):
        self.messages.put_nowait(types.SimpleNamespace(type=WSMsgType.BINARY,
            data=wire.encode_audio_frame(pcm(value))))


class FrameAudioWebSocketTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.view = _load_audio_ws_runtime_module()
        self.hass = types.SimpleNamespace(store={"call_id": "room-member", "state": "in_call"}, bus=Bus())
        self.registry = _load_intercom_module('pbx.runtime.registry').CallRegistry()
        self.registry.activate()
        self.runtime = attach_runtime(self.hass, self.registry)
        endpoints = _load_intercom_module("pbx.account.phone_endpoint")
        self.runtime.endpoints.register(endpoints.PhoneEndpoint(
            endpoint_id="phone", name="Browser", kind=endpoints.EndpointKind.BROWSER))
        self.registry.bind_endpoint_registry(self.runtime.endpoints)
        self.enterContext(patch.object(self.view, "require_runtime_data", return_value=self.runtime))
        self.call, self.participant, self.port, self.session = self.create_call()
        self.received = asyncio.Queue()
        self.attachment = self.port.prepare_consumer("room",
            on_pcm=lambda data, _fmt: self.received.put_nowait(data)).commit()
        self.tasks = []

    def create_call(self):
        call = self.registry.upsert("room-member", state="in_call", owner="conference")
        assert self.registry.claim_endpoint(call.call_id, "phone")
        assert self.registry.observe_leg(call.call_id, "browser:phone", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            state="in_call", endpoint_id="phone")
        participant = find_document_participant(call, "phone")
        participant.media_client_id = "document"
        call.bind_media_owner("phone", "document")
        port = bind_document_audio(participant, frames.FrameAudioPort(input_format=PCM, output_format=PCM))
        session = self.view.DocumentAudioSession(call_id=call.call_id, call_token=call.token,
            frame_audio=port,
            document_id="document", participant_id=participant.leg_id)
        return call, participant, port, session

    async def start_document(self, *, session=None, owner=None, ws=None):
        ws = ws or WebSocket()
        owner = owner or owners.MediaWebSocketOwner(client_id="document", websocket=ws)
        task = asyncio.create_task(self.view._run_frame_audio_session(self.hass, ws,
            session or self.session, endpoint_id="phone", document_owner=owner))
        self.tasks.append(task)
        await asyncio.wait_for(ws.ready.wait(), 1)
        self.assertFalse(task.done())
        port = (session or self.session).frame_audio
        self.assertTrue(port.document.current)
        self.assertIs(port.document.owner, owner)
        self.assertIn("phone", self.call.endpoint_claims)
        return ws, owner, task

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.registry.shutdown()
        self.assertEqual(self.hass.bus.listeners, [])

    async def test_exact_document_guard_uses_the_leg_index_and_rechecks_ownership(self):
        class IndexedLegs(dict):
            def values(self):
                raise AssertionError("A known participation must not scan unrelated legs")

        indexed = types.SimpleNamespace(legs=IndexedLegs(self.call.legs))
        def resolve():
            return find_document_participant(indexed, "phone", leg_id=self.session.participant_id,
                                             media_client_id=self.session.document_id)

        self.assertIs(resolve(), self.participant)
        self.participant.media_client_id = "other"
        self.assertIsNone(resolve())
        self.participant.media_client_id = self.session.document_id
        indexed.legs.clear()
        self.assertIsNone(resolve())

    async def test_real_worker_moves_both_pcm_directions_then_disconnect_preserves_call(self):
        self.hass.store["last_sip_event"] = "ACK"
        publications = []
        views = self.runtime.services.get("web_phone_views")
        views.publish.side_effect = lambda *, endpoint_id: publications.append((endpoint_id, dict(self.hass.store)))
        journal = []
        self.addCleanup(self.registry.subscribe_committed(journal.append))
        ws, _owner, task = await self.start_document()
        self.assertEqual(ws.controls[0]["tx_format"], PCM.wire_token())
        self.assertEqual(ws.controls[0]["rx_format"], PCM.wire_token())
        self.assertEqual(ws.controls[0]["selected_tx_rtp_format"], "")
        self.assertEqual(ws.controls[0]["audio_direction"], "sendrecv")
        ws.send_microphone(101)
        self.assertEqual(await asyncio.wait_for(self.received.get(), 1), pcm(101))
        self.port.send_pcm(pcm(202), PCM)
        self.assertEqual(wire.decode_audio_frame(await asyncio.wait_for(ws.output.get(), 1)), pcm(202))
        ws.force_close()
        await asyncio.wait_for(task, 1)
        self.assertTrue(self.call.live)
        self.assertTrue(self.attachment.current)
        self.assertIs(document_audio_port(self.participant), self.port)
        self.assertFalse(self.port.closed)
        self.assertIsNone(self.port.document)
        self.assertEqual((self.hass.store["ws_rx"], self.hass.store["ws_tx"]), (1, 1))
        self.assertEqual(self.hass.store["last_media_event"], "browser_audio_detached")
        self.assertEqual(self.hass.store["last_sip_event"], "ACK")
        self.assertEqual(publications, [("phone", self.hass.store)])
        self.assertEqual(journal, [])

    async def test_revoked_document_cannot_receive_an_already_queued_frame(self):
        ws, _owner, task = await self.start_document()
        # Queue PCM for the old document and revoke its grant before the
        # waiting output task can run. The same call and port remain live.
        self.assertEqual(self.port.send_pcm(pcm(202), PCM), 1)
        self.participant.media_client_id = "replacement"
        await asyncio.wait_for(task, 1)
        self.assertTrue(ws.output.empty())
        self.assertTrue(self.attachment.current)
        self.assertTrue(self.call.live)
        self.assertIsNone(self.port.document)

    async def test_late_old_websocket_cannot_inject_or_release_reconnected_document(self):
        first, _owner, old_task = await self.start_document()
        old_lease = self.port.document
        second, _owner, new_task = await self.start_document()
        current_lease = self.port.document
        first.send_microphone(9000)
        await asyncio.wait_for(old_task, 1)
        self.assertFalse(old_lease.current)
        self.assertIsNot(old_lease, current_lease)
        self.assertIs(self.port.document, current_lease)
        self.assertTrue(current_lease.current)
        self.assertFalse(old_lease.release())
        self.assertTrue(self.received.empty())
        second.send_microphone(303)
        self.assertEqual(await asyncio.wait_for(self.received.get(), 1), pcm(303))
        self.assertTrue(self.attachment.current)
        self.assertFalse(new_task.done())
        self.assertNotIn("ws_rx", self.hass.store)
        second.force_close()
        await asyncio.wait_for(new_task, 1)
        self.assertEqual(self.hass.store["ws_rx"], 1)

    async def test_owner_revocation_wakes_worker_without_terminating_membership(self):
        ws, owner, task = await self.start_document()
        # The token event itself is sufficient, independently of socket I/O.
        owner.handoff_requested.set()
        await asyncio.wait_for(task, 1)
        self.assertTrue(ws.closed)
        self.assertIsNone(self.port.document)
        self.assertTrue(self.call.live)
        self.assertTrue(self.attachment.current)

    async def test_terminal_leg_wakes_websocket_and_stale_generation_cannot_attach_to_next_call(self):
        ws = WebSocket()
        owner = owners.MediaWebSocketOwner(client_id="document", websocket=ws)
        owner_map, owner_lock, owner_key = await owners.async_claim_call_media_owner(
            self.runtime.media, self.registry, self.call.call_id, "phone", owner, channel="audio", timeout=1)
        self.addAsyncCleanup(owners.async_release_media_owner, owner_map, owner_lock, owner_key, owner)
        ws, _owner, task = await self.start_document(owner=owner, ws=ws)
        ws.send_microphone(700)
        self.assertEqual(await asyncio.wait_for(self.received.get(), 1), pcm(700))
        old_session = self.session
        self.hass.store.update(call_id="", state="idle", last_terminal_call_id=self.call.call_id,
            last_sip_event="BYE", last_sip_reason="Normal clearing")
        terminal_snapshot = dict(self.hass.store)
        await self.registry.terminate_call_wait(self.call.call_id, reason=terminal.LOCAL_HANGUP)
        await asyncio.wait_for(task, 1)
        self.assertTrue(ws.closed)
        self.assertTrue(self.port.closed)
        self.assertEqual({key: self.hass.store[key] for key in terminal_snapshot}, terminal_snapshot)
        self.assertEqual(self.hass.store["ws_rx"], 1)
        self.assertNotIn("last_media_event", self.hass.store)
        next_call, _participant, next_port, _session = self.create_call()
        self.assertNotEqual(next_call.token, old_session.call_token)
        stale = WebSocket()
        await self.view._run_frame_audio_session(self.hass, stale, old_session, endpoint_id="phone",
            document_owner=owners.MediaWebSocketOwner(client_id="document", websocket=stale))
        self.assertTrue(stale.closed)
        self.assertIsNone(next_port.document)
        self.assertTrue(next_call.live)

    async def test_failed_initial_control_releases_lease_without_detaching_mixer(self):
        ws = WebSocket(fail_control=True)
        with self.assertRaisesRegex(ConnectionError, "before READY"):
            await self.view._run_frame_audio_session(self.hass, ws, self.session, endpoint_id="phone",
                document_owner=owners.MediaWebSocketOwner(client_id="document", websocket=ws))
        self.assertIsNone(self.port.document)
        self.assertTrue(self.call.live)
        self.assertTrue(self.attachment.current)
        self.assertEqual(self.hass.bus.listeners, [])

    def audio_contract(self, fmt):
        relay = _load_intercom_module("drivers.sip.sip_rtp_bridge")
        return relay.peer_audio_contract(relay.RtpPeer("127.0.0.1", 42004, fmt.payload_type,
            fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt), call_id="wire-peer")

    async def connect_rtp(self, fmt):
        leg = make_memory_audio_leg(self.audio_contract(fmt))
        self.addAsyncCleanup(leg.close)
        pair = _load_intercom_module("pbx.bridge.pcm_connection").PcmDuplexConnection(
            self.call, self.port, leg)
        self.addAsyncCleanup(pair.stop)
        await pair.prepare()
        pair.commit()
        return leg, pair

    async def test_browser_burst_is_bounded_and_underrun_decays_on_the_rtp_wire(self):
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        leg, pair = await self.connect_rtp(fmt)
        ws, _owner, worker = await self.start_document()
        for level in range(1000, 1032):
            ws.send_microphone(level)
        async with asyncio.timeout(2):
            while pair.snapshot()["right"].get("tx_playout_late_discard", 0) < 22:
                await asyncio.sleep(.001)
            while len(leg.transport.sent) < 14:
                await asyncio.sleep(.005)
        packets = [rtp.parse_packet(raw) for raw, _addr in leg.transport.sent]
        samples = [struct.unpack("!320h", packet.payload) for packet in packets]
        nonzero = [frame for frame in samples if any(frame)]
        self.assertEqual([frame[0] for frame in nonzero[:10]], list(range(1022, 1032)))
        self.assertEqual(nonzero[9], (1031,) * 320)
        self.assertGreater(nonzero[10][0], 0)
        self.assertEqual(nonzero[10][-1], 0)
        self.assertEqual(samples[-1], (0,) * 320)
        self.assertEqual(pair.snapshot()["right"]["tx_playout_peak"], 10)
        self.assertTrue(all((b.timestamp - a.timestamp) % 2**32 == 320
            for a, b in zip(packets, packets[1:])))
        ws.force_close()
        await worker

    async def test_accepted_rtp_revision_preserves_document_capture_and_uses_the_new_clock(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(self.view, "debug_capture_path", return_value=directory))
        self.enterContext(patch.object(self.view, "media_capture_enabled", return_value=True))
        self.hass.async_add_executor_job = lambda func: asyncio.get_running_loop().run_in_executor(None, func)
        pcm_format = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        leg, _pair = await self.connect_rtp(pcm_format)
        ws, _owner, worker = await self.start_document()
        sender, encoder, receiver = leg.sender, leg.encoder, leg.receiver
        ws.send_microphone(1200)
        async with asyncio.timeout(2):
            while not any(rtp.parse_packet(raw).payload == struct.pack("!320h", *([1200] * 320))
                          for raw, _addr in leg.transport.sent):
                await asyncio.sleep(.005)
        # G.722 decodes 16 kHz PCM but advances its RTP clock at 8 kHz.
        revised = sdp.RtpPcmFormat(9, "G722", 8000, 1, 20)
        leg.prepare_media_update(self.audio_contract(revised)).commit()
        boundary = len(leg.transport.sent)
        ws.send_microphone(-1100)
        async with asyncio.timeout(2):
            while len(leg.transport.sent) < boundary + 6:
                await asyncio.sleep(.005)
        packets = [rtp.parse_packet(raw) for raw, _addr in leg.transport.sent[boundary:]]
        self.assertTrue(all(packet.payload_type == 9 and packet.ssrc == sender.ssrc for packet in packets))
        self.assertTrue(all((b.timestamp - a.timestamp) % 2**32 == 160
            for a, b in zip(packets, packets[1:])))
        self.assertIs(leg.sender, sender)
        self.assertIsNot(leg.encoder, encoder)
        self.assertIsNot(leg.receiver, receiver)
        self.assertEqual([control["tx_format"] for control in ws.controls], [PCM.wire_token()])
        ws.force_close()
        await worker
        await asyncio.gather(*tuple(self.runtime.media.debug_capture_tasks))
        path, = directory.glob("*_ha_ws_browser_to_rtp.wav")
        with wave.open(str(path), "rb") as captured:
            self.assertEqual(captured.getframerate(), PCM.sample_rate)
            self.assertEqual(captured.readframes(captured.getnframes()), pcm(1200) + pcm(-1100))
