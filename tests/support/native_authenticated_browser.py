"""Real HA HTTP authentication and a real Chromium card in an isolated lab.

Unlike ``shared_codec_browser.Card``, this helper neither supplies ``hass_user``
nor proxies websocket commands or signs paths itself. Chromium authenticates
directly with HA and uses HA's signed URLs through the native HTTP middleware.
Only the fixture page and the synthetic microphone source are test assets.
"""

import asyncio
import os
from pathlib import Path
import wave

from aiohttp import web
from homeassistant.setup import async_setup_component

from custom_components.voip_stack.ha.web.audio_ws_view import async_register_audio_ws_view
from custom_components.voip_stack.frontend import JSModuleRegistration
from custom_components.voip_stack.ha.web.video_ws_view import async_register_video_ws_view
from custom_components.voip_stack.ha.web.websocket_api import async_register_websocket_api

from .shared_codec_browser import Card
from .shared_codec_peer import tone_pcm


async def native_browser_server(lab, hass_client_no_auth):
    """Start the actual HA application on an ephemeral loopback HTTP port."""
    assert await async_setup_component(lab.hass, "websocket_api", {})
    assert await async_setup_component(lab.hass, "auth", {})
    from homeassistant.components.config import device_registry, entity_registry

    device_registry.async_setup(lab.hass)
    entity_registry.async_setup(lab.hass)
    async_register_websocket_api(lab.hass)
    async_register_audio_ws_view(lab.hass)
    async_register_video_ws_view(lab.hass)
    await JSModuleRegistration(lab.hass)._async_register_path()

    async def index(request):
        return web.Response(
            text='<html><body style="background:#142234;color:white"><main id="card"></main></body></html>',
            content_type="text/html",
        )

    lab.hass.http.app.router.add_get("/native-browser-test/", index)
    return await hass_client_no_auth()


class NativeCard(Card):
    """Reuse the browser command transport with native HA token authentication."""

    async def start_native(self, client, directory, identity, access_token, *,
                           device_id="browser-casa", microphone_hz=650, unprocessed_microphone=False,
                           microphone_seconds=2):
        browser_python = os.environ.get("VOIP_BROWSER_PYTHON")
        if not browser_python:
            raise RuntimeError("Set VOIP_BROWSER_PYTHON to the Playwright interpreter")
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory
        wav = directory / f"microphone-{microphone_hz:g}.wav"
        with wave.open(str(wav), "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(48000)
            writer.writeframes(tone_pcm(48000, microphone_hz, seconds=microphone_seconds))
        # The short-lived test token is passed out of band and never written in
        # a process argument, browser trace, screenshot or evidence report.
        environment = {**os.environ, "VOIP_TEST_NATIVE_HA_ACCESS_TOKEN": access_token,
                       "VOIP_TEST_NATIVE_HA_IS_ADMIN": "1" if identity.is_admin else "0"}
        driver = Path(__file__).with_name(
            "audio_main_stall_chromium.py" if unprocessed_microphone else "shared_codec_chromium.py"
        )
        self.process = await asyncio.create_subprocess_exec(
            browser_python,
            str(driver),
            str(client.make_url("/native-browser-test/")),
            str(wav), str(directory), identity.id, device_id,
            env=environment,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            limit=4 * 1024 * 1024,
            stderr=(directory / "driver.log").open("wb"),
        )
        await self.reply()
        return self
