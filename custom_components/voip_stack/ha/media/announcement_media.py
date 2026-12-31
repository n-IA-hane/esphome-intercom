# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve HA media and stream decoded PCM into the existing call media owner."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from collections.abc import AsyncGenerator, Mapping
from urllib.parse import urlsplit

from aiohttp import ClientTimeout
from homeassistant.core import HomeAssistant

from ...core.audio_format import LOCAL_PCM_FORMAT
from ...core.task_cleanup import async_wait_for_cleanup, async_wait_for_owned_task
from ..runtime.media_references import audio_reference

_STREAM_TIMEOUT = ClientTimeout(total=None, sock_connect=30, sock_read=60)


def tts_audio_output() -> dict[str, str | int]:
    """Request the native mono PCM format consumed by application outputs."""
    from homeassistant.components import tts

    return {
        tts.ATTR_PREFERRED_FORMAT: LOCAL_PCM_FORMAT.pcm_format.value,
        tts.ATTR_PREFERRED_SAMPLE_RATE: LOCAL_PCM_FORMAT.sample_rate,
        tts.ATTR_PREFERRED_SAMPLE_CHANNELS: LOCAL_PCM_FORMAT.channels,
        tts.ATTR_PREFERRED_SAMPLE_BYTES: LOCAL_PCM_FORMAT.container_bytes_per_sample,
    }


def speech_stream(hass: HomeAssistant, message: str, entity_id: str, language: str | None = None,
                  options: Mapping[str, object] | None = None) -> AsyncGenerator[bytes]:
    """Render speech on the application's native PCM output."""
    from homeassistant.components import tts
    stream = tts.async_create_stream(hass, entity_id, language, {**(options or {}), **tts_audio_output()})
    stream.async_set_message(message)
    return stream.async_stream_result()


@asynccontextmanager
async def _media_input(hass: HomeAssistant, media_id: str):
    from homeassistant.components import media_source
    from homeassistant.components.media_player import async_process_play_media_url
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    media_id = audio_reference(hass, media_id)
    path = None
    url = media_id
    if media_source.is_media_source_id(media_id):
        item = await media_source.async_resolve_media(hass, media_id, None)
        if not item.mime_type.startswith("audio/"):
            raise HomeAssistantError("Select an audio file")
        path, url = item.path, item.url
    if path is not None:
        # Only HA's resolver can supply a local path. Arbitrary filesystem paths
        # and file:// inputs are not accepted by the public action.
        opening = hass.async_add_executor_job(path.open, "rb")
        try:
            handle = await async_wait_for_owned_task(opening)
        except asyncio.CancelledError:
            # Executor work cannot be cancelled once it has started. Reclaim
            # the handle even if the call ends while the file is opening.
            async def close_opening() -> None:
                handle = await opening
                await hass.async_add_executor_job(handle.close)

            await async_wait_for_cleanup(hass.async_create_task(close_opening(), "voip-announcement-discard-input"))
            raise
        try:
            # Pass the authorized file descriptor to FFmpeg. It can seek for
            # repeating audio without loading a recording into Python memory.
            yield handle, None
        finally:
            await async_wait_for_cleanup(hass.async_add_executor_job(handle.close))
        return
    url = async_process_play_media_url(hass, url)
    if urlsplit(url).scheme not in {"http", "https"}:
        raise HomeAssistantError("Use an HA media source or an HTTP(S) audio URL")
    # A radio station can play for as long as the caller waits. The client's
    # own five minute total would cut it, so only a stalled server ends it.
    async with async_get_clientsession(hass).get(url, timeout=_STREAM_TIMEOUT) as response:
        response.raise_for_status()
        yield None, response.content


async def async_audio_stream(hass: HomeAssistant, media_id: str, *, repeat: bool = False) -> AsyncGenerator[bytes]:
    """Decode a local descriptor or an HA-owned download into bounded mono PCM."""
    from homeassistant.components import ffmpeg
    from homeassistant.exceptions import HomeAssistantError

    async with _media_input(hass, media_id) as (handle, response):
        # Only the authorized descriptor may be read. A playlist may never
        # cause the decoder to open a second file or make network requests.
        source = ("-stream_loop", "-1", "-protocol_whitelist", "fd", "-i", "fd:") if (
            handle is not None and repeat) else ("-protocol_whitelist", "pipe", "-i", "pipe:0")
        process = await asyncio.create_subprocess_exec(
            ffmpeg.get_ffmpeg_manager(hass).binary,
            "-hide_banner", "-loglevel", "error", "-nostdin", *source,
            "-map", "0:a:0", "-vn", "-sn", "-dn",
            "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1",
            stdin=handle if handle is not None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )

        async def feed():
            try:
                async for chunk in response.iter_chunked(16384):
                    process.stdin.write(chunk)
                    await process.stdin.drain()
            finally:
                process.stdin.close()

        writer = hass.async_create_task(feed(), "voip-announcement-input") if response is not None else None
        produced = False
        try:
            while chunk := await process.stdout.read(4096):
                produced = True
                yield chunk
            if writer is not None:
                await writer
            if await process.wait() != 0 or not produced:
                raise HomeAssistantError("Media could not be decoded as audio")
        finally:
            async def cleanup():
                if writer is not None:
                    writer.cancel()
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                if writer is not None:
                    await asyncio.gather(writer, return_exceptions=True)
                # A paused stdout pipe can keep wait() pending after the child exits.
                # Drain bounded chunks before reaping; no playback consumer remains.
                while await process.stdout.read(4096):
                    pass
                await process.wait()

            await async_wait_for_cleanup(hass.async_create_task(cleanup(), "voip-announcement-cleanup"))
