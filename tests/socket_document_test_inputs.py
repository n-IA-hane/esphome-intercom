"""Connect an isolated protocol test to a real document grant and frame port."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass

from .voip_phase1_support import _load_audio_ws_runtime_module, _load_intercom_module


class SocketBrowser:
    """Control the WebSocket edge while exercising real document and RTP owners."""

    def __init__(self):
        self.json = []
        self.audio = asyncio.Queue()
        self.messages = asyncio.Queue()
        self.ready = asyncio.Event()

    async def send_json(self, value):
        self.json.append(value)
        self.ready.set()

    async def send_bytes(self, value):
        await self.audio.put(bytes(value))

    def force_close(self):
        pass

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.messages.get()
        if message is None:
            raise StopAsyncIteration
        return message


def socket_call_runtime(hass):
    """Create the socket witness's single Call, media stream and RTP port owner."""
    from .permanent_media_support import attach_runtime
    from .support.module_loader import load_voip_stack_module

    registry = _load_intercom_module('pbx.runtime.registry').CallRegistry()
    registry.activate()
    endpoints = _load_intercom_module("pbx.account.endpoint_registry").EndpointRegistry()
    endpoint = _load_intercom_module("pbx.account.phone_endpoint").PhoneEndpoint(
        endpoint_id="default", name="Browser", kind="browser")
    endpoints.register(endpoint)
    registry.bind_endpoint_registry(endpoints)
    runtime = attach_runtime(hass, registry)
    load_voip_stack_module("ha.composition.driver_composition").compose_leg_drivers(hass, runtime)
    return runtime


def owned_sip_client_runtime(hass, client, *, runtime=None):
    """Admit the actual dialog into its runtime's permanent SIP driver."""
    runtime = runtime if runtime is not None else socket_call_runtime(hass)
    registry = runtime.sip
    call_id = client.dialog.call_id
    registry.upsert(call_id, state="in_call", owner='browser_phone',
        endpoint_id="default", source_endpoint_id="default")
    registry.claim_endpoint(call_id, "default", role="source")
    registry.observe_leg(call_id, "browser:default", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
        endpoint_id="default", state="in_call")
    _load_intercom_module("drivers.sip.calls").attach_sip_client(registry, call_id, call_id, client, state="in_call")
    return runtime


@dataclass(frozen=True, slots=True)
class SocketDocument:
    source: object
    owner: object
    media: object
    connection: object
    worker: asyncio.Task
    receipt: object = None


@asynccontextmanager
async def connected_socket_document(hass, runtime, call, remote_audio, browser, *, endpoint_id,
                                    document_id, peer_driver=None, before_ready=None):
    """HA's socket edge is controlled; ownership, READY and PCM are production code."""
    from .browser_document_test_inputs import connect_browser

    view = _load_audio_ws_runtime_module()
    account = runtime.endpoints.require(endpoint_id)
    contact = connect_browser(runtime, endpoint_id, document_id=document_id, user_id="socket-fixture-user")
    connection = worker = playback = preparing = prepared = None
    claim = None
    try:
        source = _load_intercom_module("ha.media.document").create_browser_application_source(
            hass, call, account, document_id)
        if peer_driver is None:
            # A codec-only peer supplies a physical port, not a SIP dialog.
            connection = _load_intercom_module("pbx.bridge.pcm_connection").PcmDuplexConnection(
                call, source.audio_leg, remote_audio)
            await connection.prepare()
            connection.commit()
        else:
            connect = _load_intercom_module("pbx.bridge.connection").prepare_participant_connection
            preparing = asyncio.create_task(connect(call, source.leg.driver, peer_driver))
        media = view._active_softphone_media_session(hass, endpoint_id, document_id=document_id,
            call_id=call.call_id)
        assert media is not None and media.frame_audio is document_audio_port(source.leg)
        grant = call.controllers.document_grant_for(source.leg.leg_id)
        assert grant.user_id == contact.user_id and grant.document_id == document_id
        owners = _load_intercom_module("ha.web.websocket_owner")
        owner = owners.MediaWebSocketOwner(websocket=browser, user_id=contact.user_id, client_id=document_id)
        claim = await owners.async_claim_call_media_owner(runtime.media, runtime.sip, call.call_id,
            endpoint_id, owner, channel="audio", timeout=1)
        playback = source.playback
        playback.attach(browser)
        worker = asyncio.create_task(view._run_audio_session(hass, browser, media,
            endpoint_id=endpoint_id, playback=playback, document_owner=owner))
        await asyncio.wait_for(browser.ready.wait(), 1)
        if before_ready is not None:
            await before_ready()
        from aiohttp import WSMsgType
        from types import SimpleNamespace
        browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.TEXT, data='{"type":"audio_ready"}'))
        await asyncio.wait_for(playback.wait_ready(fail_on_detach=True), 1)
        assert source.audio_leg.document.owner is owner and source.audio_leg.document.current
        if preparing is not None:
            prepared = await asyncio.wait_for(preparing, 1)
            connection = prepared.commit()
            await prepared.complete()
            assert prepared.receipt.current and connection.right_media is remote_audio
        yield SocketDocument(source, owner, media, connection, worker,
            prepared.receipt if prepared is not None else None)
    finally:
        try:
            if worker is not None:
                browser.messages.put_nowait(None)
                await asyncio.wait_for(worker, 2)
        finally:
            try:
                if playback is not None:
                    playback.detach(browser)
                if claim is not None:
                    owner_map, owner_lock, owner_key = claim
                    await owners.async_release_media_owner(owner_map, owner_lock, owner_key, owner)
                if preparing is not None and not preparing.done():
                    preparing.cancel()
                    await asyncio.gather(preparing, return_exceptions=True)
                if prepared is not None and not prepared.committed:
                    await prepared.rollback()
                if connection is not None and peer_driver is None:
                    await connection.stop()
            finally:
                runtime.browser_documents.withdraw(contact)
