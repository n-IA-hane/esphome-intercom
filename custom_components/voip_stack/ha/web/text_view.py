# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Private read-only text for the native Media browser's image dialog."""

from __future__ import annotations

from base64 import b64encode
from html import escape
import re
import textwrap

from homeassistant.components import websocket_api
from homeassistant.components.media_player import MediaClass
from homeassistant.components.media_source import BrowseMediaSource, PlayMedia, Unresolvable
from homeassistant.util import dt as dt_util

from .. import DOMAIN
from ..configuration.entry import config_entry
from ..runtime.entry import runtime_data
from .authorization import websocket_can_control_endpoint
from ..media.messages import history, owner_id


def permitted(hass, endpoint):
    connection = websocket_api.current_connection.get()
    return connection is not None and websocket_can_control_endpoint(hass, connection, endpoint)


async def messages_for(hass, endpoint):
    """Reject missing or replaced identities before and after the storage read."""
    runtime = runtime_data(hass)
    entry = config_entry(hass)
    key = owner_id(entry, endpoint)
    if not key or runtime is None or not permitted(hass, endpoint):
        return {}
    rows = await history(hass, runtime, entry).for_owner(key)
    if (runtime_data(hass) is not runtime or runtime.endpoints.get(endpoint.endpoint_id) is not endpoint
            or owner_id(entry, endpoint) != key or not permitted(hass, endpoint)):
        return {}
    return rows


def transcript(message):
    result = message.get("transcription") or {}
    return result.get("text", "").strip() if result.get("status") == "complete" else ""


def text_item(parent, identity, when, peer):
    stamp = dt_util.as_local(dt_util.utc_from_timestamp(when)).strftime("%Y-%m-%d %H:%M:%S")
    return BrowseMediaSource(
        domain=DOMAIN, identifier=f"{parent}/{identity}",
        title=f"{stamp} · {peer}" if peer else stamp,
        media_class=MediaClass.IMAGE, can_play=True, can_expand=False,
        media_content_type="image/svg+xml",
    )


def _preview(text):
    # HA's browser supports images but no text viewer. Return a self-contained
    # document to this connection only. Never put message text in the catalog.
    safe = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]", "", text)
    lines = [line for p in safe.splitlines() for line in (textwrap.wrap(p, 46) or [""])]
    height = 48 + 32 * len(lines)
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="720" height="{height}" viewBox="0 0 720 {height}">',
        '<rect width="100%" height="100%" fill="#fafafa" rx="14"/>',
        '<g fill="#191c20" font-family="monospace" font-size="23">',
    ]
    for index, line in enumerate(lines):
        svg.append(f'<text x="26" y="{48 + 32 * index}">{escape(line)}</text>')
    svg.append("</g></svg>")
    return "data:image/svg+xml;base64," + b64encode("".join(svg).encode()).decode("ascii")


async def resolve_text(item, accounts, archive):
    account, sep, path = (item.identifier or "").partition("/")
    section = "transcripts" if path.startswith("transcripts/") else path.rpartition("/")[0]
    identity = path.removeprefix(section + "/")
    endpoint = accounts.get(account)
    if (not sep or not endpoint or item.target_media_player is not None
            or not permitted(item.hass, endpoint)):
        raise Unresolvable("Message unavailable")
    text = ""
    if section == "transcripts" and archive is not None:
        from ...core.media_archive import ArchiveError

        try:
            row = archive.message(identity, endpoint.endpoint_id)
        except ArchiveError as exc:
            raise Unresolvable("Message unavailable") from exc
        if row["kind"] == "voicemail":
            text = transcript(row)
    elif section in ("messages/received", "messages/sent"):
        rows = await messages_for(item.hass, endpoint)
        folder = section.split("/")[1]
        text = next((r["text"] for r in rows.get(folder, ()) if r["id"] == identity), "")
    if not text:
        raise Unresolvable("Message unavailable")
    return PlayMedia(await item.hass.async_add_executor_job(_preview, text), "image/svg+xml")
