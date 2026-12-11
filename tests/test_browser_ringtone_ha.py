"""HA Media Source requests made by the account ringtone selector."""

from urllib.parse import urlsplit
import wave

import pytest
from homeassistant.setup import async_setup_component

pytestmark = pytest.mark.ha


async def test_local_ringtone_browser_and_signed_playback_url(hass, tmp_path, hass_ws_client):
    directory = tmp_path / "Sounds"
    directory.mkdir()
    with wave.open(str(directory / "Door bell.wav"), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(3200))
    hass.config.media_dirs = {"local": str(tmp_path)}
    assert await async_setup_component(hass, "media_source", {})
    client = await hass_ws_client(hass)
    try:
        async def browse(number, folder):
            await client.send_json({"id": number, "type": "media_source/browse_media", "media_content_id": folder})
            return (await client.receive_json())["result"]["children"]

        root = await browse(1, "media-source://media_source")
        folder = next(row for row in root if row["title"] == "Sounds")
        assert folder["can_expand"]
        sound, = await browse(2, folder["media_content_id"])
        assert sound["can_play"] and sound["media_content_type"].startswith("audio/")
        await client.send_json({"id": 3, "type": "media_source/resolve_media",
                                "media_content_id": sound["media_content_id"]})
        result = (await client.receive_json())["result"]
        assert result["mime_type"].startswith("audio/")
        url = urlsplit(result["url"])
        assert not url.netloc and url.path.startswith("/media/") and bool(url.query)
    finally:
        await client.close()
