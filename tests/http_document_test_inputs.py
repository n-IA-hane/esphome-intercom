"""Open the production HTTP audio view after its real document grant exists."""

import asyncio
from dataclasses import dataclass
import json
from urllib.parse import urlencode

from aiohttp import ClientWebSocketResponse, WSMsgType

from custom_components.voip_stack.ha.web import audio_ws_view
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_playback


@dataclass(frozen=True)
class HttpDocumentMedia:
    """Observed HTTP socket and its exact permanent document media descriptor."""

    socket: ClientWebSocketResponse
    media: audio_ws_view.DocumentAudioSession
    contract: dict


async def wait_document_media(lab, endpoint_id, document_id, *, command=None, call_id=""):
    """Wait for the descriptor published by the command's actual PBX owner."""
    async with asyncio.timeout(3):
        while True:
            media = audio_ws_view._active_softphone_media_session(
                lab.hass, endpoint_id, document_id=document_id, call_id=call_id
            )
            if media is not None:
                return media
            if command is not None and command.done():
                await command
            await asyncio.sleep(0)


async def open_document_audio(
    lab, http, endpoint_id, document_id, *, command=None, call_id="", media=None,
):
    """Use authenticated HTTP, the admitted grant and the production READY worker."""
    if media is None:
        media = await wait_document_media(
            lab, endpoint_id, document_id, command=command, call_id=call_id
        )
    query = urlencode({
        "endpoint_id": endpoint_id,
        "call_id": media.call_id,
        "client_id": document_id,
    })
    websocket = await http.ws_connect("/api/voip_stack/ws?" + query)
    try:
        async with asyncio.timeout(3):
            while True:
                message = await websocket.receive()
                assert message.type not in {
                    WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR
                }, message
                if message.type == WSMsgType.TEXT:
                    contract = json.loads(message.data)
                    if "rx_format" in contract:
                        break
        playback = browser_media_playback(
            lab.calls, media.call_id, endpoint_id, document_id=document_id
        )
        assert playback is not None, "The command must publish its READY owner first"
        await websocket.send_json({"type": "audio_ready"})
        await asyncio.wait_for(playback.wait_ready(fail_on_detach=True), 3)
        return HttpDocumentMedia(websocket, media, contract)
    except BaseException:
        await websocket.close()
        raise
