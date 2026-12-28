"""Call pictures between independently registered SIP user agents, including responses."""

import asyncio
from contextlib import asynccontextmanager
import io
import re
import shutil

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from homeassistant.components.http import ApiConfig, KEY_HASS
from homeassistant.config_entries import ConfigEntryState
from PIL import Image
import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.sip_capture import SipCapture
from custom_components.voip_stack.ha.configuration.account_records import phone_endpoint_id, sip_account_subentries
from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.ha.contacts.photo_http import ContactPhotoView
from custom_components.voip_stack.ha.contacts.photo_sources import ContactPhotoSources
from custom_components.voip_stack.ha.contacts.photos import PhotoStore
from custom_components.voip_stack.ha.contacts.store import ContactStore

from .test_contact_photo_http_ha import png
from .test_queue_baresip_ha import isolated_baresip_output as isolated_baresip_output
from .test_sip_capabilities_ha import wait_until
from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import lab as lab, trunks as trunks

pytestmark = [pytest.mark.ha, pytest.mark.skipif(shutil.which("baresip") is None, reason="baresip unavailable")]


@asynccontextmanager
async def directory_with_photos(lab, tmp_path):
    hass, runtime = lab.hass, lab.runtime
    entry = config_entry(hass)
    previous = entry.state
    entry.mock_state(hass, ConfigEntryState.LOADED)
    hass.config.config_dir = str(tmp_path)
    www = tmp_path / "www"
    www.mkdir(exist_ok=True)
    for row in sip_account_subentries(entry):
        name = phone_endpoint_id(row)
        if name not in ("transfer_a", "transfer_b"):
            continue
        (www / f"{name}.png").write_bytes(png("red" if name.endswith("_a") else "blue"))
        person = f"person.{name}"
        hass.states.async_set(person, "home", {"entity_picture": f"/local/{name}.png"})
        hass.config_entries.async_update_subentry(entry, row, data={**row.data, "person": person})
    runtime.contacts = ContactStore(hass, entry.entry_id)
    await runtime.contacts.async_load()
    runtime.contact_photos = PhotoStore(hass, entry.entry_id)
    sources = ContactPhotoSources(hass, entry, runtime,
        lambda: ((phone_endpoint_id(row), row.data) for row in sip_account_subentries(entry)))
    app = web.Application()
    app[KEY_HASS] = hass
    view = ContactPhotoView()
    async def photo(request):
        return await view.get(request, **request.match_info)
    app.router.add_get(view.url, photo)
    async with TestServer(app) as server:
        hass.config.api = ApiConfig("127.0.0.1", "127.0.0.1", server.port, False)
        runtime.transport_config["advertise_host"] = "127.0.0.1"
        sources.attach()
        try:
            await sources.wait()
            assert sources.sip_person_photo("transfer_a") and sources.sip_person_photo("transfer_b")
            yield server
        finally:
            await sources.close()
            entry.mock_state(hass, previous)


async def check_photo(client, server, message, expected):
    """An independent HTTP reader uses the exact wire URL, never a photo store lookup."""
    assert not message.header("Caller-Image")
    header = message.header("Call-Info")
    if expected is None:
        assert not header
        return
    match = re.fullmatch(r"<([^>]+)>;purpose=icon", header)
    assert match, f"Missing icon on {message.method or message.status_code}"
    url = match.group(1)
    assert url.startswith(str(server.make_url("/")))
    async with client.get(url, allow_redirects=False) as response:
        assert response.status == 200 and response.content_type == "image/jpeg"
        with Image.open(io.BytesIO(await response.read())) as image:
            assert image.size == (256, 256)
            assert image.getpixel((0, 0)) == pytest.approx(expected, abs=3)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [
    {"manual": ("transfer_a", "transfer_b", "transfer_c"), "sip_transport": t} for t in ("UDP", "TCP")
], indirect=True, ids=["udp", "tcp"])
async def test_registered_sip_call_pictures_in_both_directions(
    isolated_baresip_output, registered_phones, trunks, tmp_path, monkeypatch, request
):
    capture = SipCapture()
    observed = []
    record = capture.record

    def observe(data, local, remote, tcp, outgoing):
        if outgoing:
            msg = sip.parse_message(data)
            if msg.method == "INVITE" or msg.header("CSeq").endswith(" INVITE"):
                observed.append((msg, tcp))
        record(data, local, remote, tcp, outgoing)

    monkeypatch.setattr(capture, "record", observe)
    colors = [(255, 0, 0), (0, 0, 255), None]
    async with directory_with_photos(trunks, tmp_path) as server, ClientSession() as client:
        capture.start(duration=60)
        try:
            for origin, target in ((0, 1), (1, 0), (2, 0), (1, 2)):
                observed.clear()
                caller, callee = registered_phones[origin], registered_phones[target]
                number = ("transfer_a", "transfer_b", "transfer_c")[target]
                await asyncio.to_thread(caller.command, f"/dial {number}")
                await wait_until(lambda: any(m.status_code == 180 for m, _ in observed))
                invite, outgoing_tcp = next((m, tcp) for m, tcp in observed if m.method == "INVITE")
                ringing, incoming_tcp = next((m, tcp) for m, tcp in observed if m.status_code == 180)
                tcp = request.node.callspec.params["registered_phones"]["sip_transport"] == "TCP"
                assert incoming_tcp == outgoing_tcp == tcp
                await check_photo(client, server, invite, colors[origin])
                await check_photo(client, server, ringing, colors[target])
                await asyncio.to_thread(callee.command, "/accept")
                await wait_until(lambda: any(m.status_code == 200 for m, _ in observed))
                accepted = next(m for m, _ in observed if m.status_code == 200)
                await check_photo(client, server, accepted, colors[target])
                session, = trunks.calls.sessions.values()
                await wait_until(lambda: session.state == "in_call" and session.owner == "bridge")
                relay = trunks.calls.resource_for(session.call_id, "relay")
                await wait_until(lambda: relay.left_tx_packets >= 8 and relay.right_tx_packets >= 8)
                await asyncio.to_thread(caller.command if target else callee.command, "/hangupall")
                await wait_until(lambda: not trunks.calls.sessions)
                assert not trunks.calls.relays_snapshot()
                assert not trunks.calls.endpoint_claims_snapshot()
                assert not trunks.runtime.rtp_port_pool.snapshot().used_ports
        finally:
            capture.stop()
            capture.clear()
