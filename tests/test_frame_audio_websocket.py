"""The PCM WebSocket consumes a participant lease, never room membership."""

import asyncio
import types
import unittest
from unittest.mock import patch

from aiohttp import WSMsgType

from .permanent_media_support import attach_runtime
from .test_frame_audio_port import PCM, frames, owners, pcm
from .voip_phase1_support import _load_audio_ws_runtime_module, _load_intercom_module

wire = _load_intercom_module("audio_ws")
terminal = _load_intercom_module("fsm").TerminalReason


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
        self.registry = _load_intercom_module("pbx_runtime").SipEndpointRuntime()
        self.registry.activate()
        self.runtime = attach_runtime(self.hass, self.registry)
        endpoints = _load_intercom_module("phone_endpoint")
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
        assert self.registry.observe_leg(call.call_id, "browser:phone", role="ha_softphone",
            state="in_call", endpoint_id="phone")
        participant = call.browser_participant("phone")
        port = participant.frame_transport = frames.FrameAudioPort(input_format=PCM, output_format=PCM)
        session = self.view._SoftphoneMediaSession(call_id=call.call_id, call_token=call.token,
            local_rtp_port=0, remote_rtp_host="", remote_rtp_port=0,
            send_format=PCM, recv_format=PCM, frame_audio=port)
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

    async def test_real_worker_moves_both_pcm_directions_then_disconnect_preserves_call(self):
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
        self.assertIs(self.participant.frame_transport, self.port)
        self.assertFalse(self.port.closed)
        self.assertIsNone(self.port.document)
        self.assertEqual((self.hass.store["ws_rx"], self.hass.store["ws_tx"]), (1, 1))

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
        ws, _owner, task = await self.start_document()
        old_session = self.session
        await self.registry.terminate_call_wait(self.call.call_id, reason=terminal.LOCAL_HANGUP)
        await asyncio.wait_for(task, 1)
        self.assertTrue(ws.closed)
        self.assertTrue(self.port.closed)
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
