"""A document socket boundary using the production grant, port and READY path."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace

from aiohttp import WSMsgType
from homeassistant.core import Context

from custom_components.voip_stack.ha.web import audio_ws_view
from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_playback
from custom_components.voip_stack.ha.web.websocket_owner import (
    MediaWebSocketOwner, async_claim_call_media_owner, async_release_media_owner,
)


class DocumentSocket:
    """Only the network boundary is simulated; READY and ownership are real."""

    def __init__(self):
        self.incoming, self.audio = asyncio.Queue(), asyncio.Queue()
        self.contracts = []
        self.closed = False

    async def send_json(self, value):
        self.contracts.append(value)

    async def send_bytes(self, value):
        self.audio.put_nowait(decode_audio_frame(value))

    async def close(self, **_kwargs):
        self.force_close()

    def force_close(self):
        if not self.closed:
            self.closed = True
            self.incoming.put_nowait(SimpleNamespace(type=WSMsgType.CLOSED, data=""))

    def ready(self):
        self.incoming.put_nowait(SimpleNamespace(type=WSMsgType.TEXT,
            data='{"type":"audio_ready"}'))

    send_ready = ready

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.closed:
            raise StopAsyncIteration
        return await self.incoming.get()


def document_context(runtime, endpoint_id, document_id):
    record = next(row for row in runtime.browser_documents.documents_for(endpoint_id)
        if row.document_id == document_id)
    return Context(user_id=record.user_id)


@dataclass
class DocumentMedia:
    socket: DocumentSocket
    media: object
    owner: MediaWebSocketOwner
    worker: asyncio.Task

    async def receive_signal(self):
        """Ignore legitimate clock silence when proving a peer packet arrived."""
        async with asyncio.timeout(2):
            while True:
                pcm = await self.socket.audio.get()
                if any(pcm):
                    return pcm


@asynccontextmanager
async def connected_document(lab, endpoint_id, document_id, *, command=None, call_id="", boundary=None, ready=True):
    async with asyncio.timeout(3):
        while (media := audio_ws_view._active_softphone_media_session(lab.hass,
                endpoint_id, document_id=document_id, call_id=call_id)) is None:
            if command is not None and command.done():
                await command
            await asyncio.sleep(0)
    context = document_context(lab.runtime, endpoint_id, document_id)
    browser = boundary if boundary is not None else DocumentSocket()
    owner = MediaWebSocketOwner(websocket=browser, user_id=context.user_id, client_id=document_id)
    owner_map, owner_lock, owner_key = await async_claim_call_media_owner(
        lab.runtime.media, lab.calls, media.call_id, endpoint_id, owner,
        channel="audio", timeout=1)
    playback = browser_media_playback(lab.calls, media.call_id, endpoint_id,
        document_id=document_id)
    assert playback is not None, "The command must publish its READY descriptor first"
    playback.attach(browser)
    async def serve():
        try:
            await audio_ws_view._run_audio_session(lab.hass, browser, media,
                endpoint_id=endpoint_id, playback=playback, document_owner=owner)
        finally:
            # The production HTTP request releases its owner when its socket
            # exits, even while the surrounding call or test remains alive.
            playback.detach(browser)
            await async_release_media_owner(owner_map, owner_lock, owner_key, owner)

    worker = asyncio.create_task(serve())
    try:
        if ready:
            browser.send_ready()
        yield DocumentMedia(browser, media, owner, worker)
    finally:
        browser.force_close()
        await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), 2)
