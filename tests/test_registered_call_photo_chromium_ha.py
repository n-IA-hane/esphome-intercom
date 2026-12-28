"""The SIP account card and dashboard display only the current party's photo in Chromium."""

import asyncio

from aiohttp import web
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.sip_transfer import parse_sipfrag_status
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id
from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.ha.contacts.photo_http import ContactPhotoView
from custom_components.voip_stack.ha.contacts.photos import PhotoStore
from custom_components.voip_stack.ha.contacts.store import ContactStore
from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from tests.support.native_authenticated_browser import NativeCard, native_browser_server
from tests.test_automation_originate_ha import (
    PHONE_CAPABILITIES, PHONE_PASSWORD, register_client_capabilities, register_shared_phone,
)
from tests.test_browser_logical_availability_ha import resources
from tests.test_contact_photo_http_ha import png
from tests.test_native_browser_authorization_chromium_ha import (
    lab as lab, native_local_accounts as native_local_accounts, until,
)
from tests.test_peer_trunk_ingress_ha import peer_client

pytestmark = [pytest.mark.ha, pytest.mark.browser_real]

MAGENTA = (255, 0, 255)
CYAN = (0, 255, 255)
ORANGE = (255, 128, 0)


@pytest.fixture
async def photo_cards(
    native_local_accounts, hass_client_no_auth, hass_admin_user, hass_access_token, tmp_path, caplog,
):
    caplog.set_level("WARNING", logger="aiohttp.access")
    caplog.set_level("WARNING", logger="homeassistant.components.websocket_api.http.connection")
    lab = native_local_accounts
    entry, hass = config_entry(lab.hass), lab.hass
    hass.config.config_dir = str(tmp_path)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    # The monitor only grants a photo when its viewer has HA read access to
    # the peer's own entity. Keep the two real Digest registrations of the lab.
    for name in ("bedroom0", "bedroom1"):
        endpoints = lab.runtime.endpoints
        device = async_ensure_endpoint_device(hass, entry, endpoints.require(name), endpoints)
        event = er.async_get(hass).async_get_or_create("event", "voip_stack", name + "-call",
            config_entry=entry, device_id=device.id, suggested_object_id=name + "_call")
        endpoints.update(name, entity_ids=(event.entity_id,))
        assert sip_registrar(hass).registered_contacts(name)
    store = lab.runtime.contacts = ContactStore(hass, entry.entry_id)
    await store.async_load()
    photos = lab.runtime.contact_photos = PhotoStore(hass, entry.entry_id)
    store.set_fallback_photos({
        ("sip_account", name): await photos.async_store(png(color))
        for name, color in (("bedroom0", MAGENTA), ("bedroom1", CYAN))
    })
    assert await async_setup_component(hass, "http", {})
    hass.http.register_view(ContactPhotoView())
    lab.fetches = []

    async def caller_image(request):
        source = request.match_info["source"]
        lab.fetches.append(source)
        if source == "missing":
            raise web.HTTPNotFound()
        return web.Response(body=png(ORANGE), content_type="image/png")

    hass.http.app.router.add_get("/demo/{source}.png", caller_image)
    client = await native_browser_server(lab, hass_client_no_auth)
    lab.icon_origin = str(client.make_url("/demo/"))
    hass.config.allowlist_external_urls.add(lab.icon_origin)
    owner = lab.runtime.endpoints.require("Reception")
    card = NativeCard()
    try:
        await card.start_native(client, tmp_path / "cards", hass_admin_user, hass_access_token,
                                device_id=owner.ha_device_id)
        await until(lambda: lab.runtime.browser_documents.count(owner.endpoint_id) == 1)
        yield lab, card
    finally:
        await card.close()
        await store.async_flush()
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def verify(card, tmp_path, state, direction, expected, label):
    def matches(image):
        if expected is None:
            return image is None
        return image and image["visible"] and image["complete"] and min(image["width"], image["height"]) > 24 and (
            "rgb" in image and all(abs(a - b) <= 3 for a, b in zip(image["rgb"], expected, strict=True)))

    for _ in range(60):
        report = await card.command("photo-state")
        if (report.get("state") == state and report.get("direction") == direction and report["settled"]
                and report.get("peer") and report["peer"] == report.get("dashboardPeer")
                and matches(report["standalone"]) and matches(report["dashboard"])):
            break
        await asyncio.sleep(.035)
    await card.command("screenshot", path=str(tmp_path / f"{label}.png"))
    assert report.get("state") == state and report.get("direction") == direction and report["settled"], report
    assert report.get("peer") and report["peer"] == report.get("dashboardPeer"), report
    assert report["supplied"] is (expected is not None), report
    assert matches(report["standalone"]) and matches(report["dashboard"]), report
    assert report["dashboardFallback"] is (expected is None)
    return report["peer"]


async def cleared(lab, card):
    await until(lambda: not lab.calls.sessions and resources(lab)["call_scoped_quiescent"])
    async with asyncio.timeout(4):
        while True:
            row = await card.command("photo-state")
            if (row.get("state") == "idle" and not row.get("peer") and not row.get("dashboardPeer")
                    and row["standalone"] is None and row["dashboard"] is None):
                return
            await asyncio.sleep(.035)


async def test_registered_peer_outgoing_photo(photo_cards, tmp_path, monkeypatch):
    from tests.test_bridge_connected_identity_wire_ha import _identity_phone
    lab, card = photo_cards
    desk = lab.phones[0]
    _identity_phone(monkeypatch, desk, "bedroom0")
    desk.auto_answer = False
    await card.command("dial", destination="bedroom0")
    await asyncio.wait_for(desk.invited.wait(), 4)
    await card.command("add-card", state="remote_ringing", dashboard=True, stacked=True)
    await verify(card, tmp_path, "remote_ringing", "outgoing", MAGENTA, "outgoing")
    desk.answer()
    await verify(card, tmp_path, "in_call", "outgoing", MAGENTA, "connected")
    offer = desk.last_request
    port = desk.transport.get_extra_info("sockname")[1]
    update = sip.build_request("UPDATE", sip.name_addr_uri(offer.header("Contact")), [
        ("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch={sip.make_branch()};rport"),
        ("From", sip.format_name_addr("sip:205@127.0.0.1", "Operator") + ";tag=bedroom"),
        ("To", offer.header("From")), ("Call-ID", offer.header("Call-ID")),
        ("CSeq", "41 UPDATE"), ("Supported", "from-change")])
    desk.transport.sendto(update, desk.remote)
    await until(lambda: any(message.status_code == 200 and message.header("CSeq") == "41 UPDATE"
                            for message in desk.requests))
    assert await verify(card, tmp_path, "in_call", "outgoing", None, "replaced") == "Operator"
    desk.remote_hangup(cseq=42)
    await cleared(lab, card)


@pytest.mark.parametrize("case", ["registered", "absent", "missing", "present", "hidden"])
async def test_registered_peer_incoming_photo(photo_cards, tmp_path, case):
    lab, card = photo_cards
    await register_shared_phone(lab, 1, network=True, expires=0)
    if case == "absent":
        lab.runtime.contacts.set_fallback_photos({})
    if case == "hidden":
        lab.runtime.contacts.set_destination_visibility(viewer_id(config_entry(lab.hass), "bedroom1"), "hidden")
    caller = peer_client("UDP", caller="bedroom1", username="bedroom1", password=PHONE_PASSWORD)
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    if case in {"missing", "present", "hidden"}:
        caller.caller_icon = lab.icon_origin + case + ".png"
    try:
        await register_client_capabilities(lab, 1, caller, PHONE_CAPABILITIES)
        assert await caller.invite(target="Reception", remote_host="127.0.0.1",
                                   remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4) == "ringing"
        await card.command("add-card", state="ringing", dashboard=True, stacked=True)
        expected = {"absent": None, "hidden": None, "present": ORANGE}.get(case, CYAN)
        await verify(card, tmp_path, "ringing", "incoming", expected, "ringing")
        await card.command("answer", standalone=True)
        assert await caller.wait_for_final(timeout=6) == "in_call"
        await verify(card, tmp_path, "in_call", "incoming", expected, "answered")
        assert lab.fetches == ([case] if case in {"missing", "present"} else [])
        await caller.terminate()
        await cleared(lab, card)
    finally:
        await caller.close()


async def test_registered_peer_transfers_to_a_different_picture(photo_cards, tmp_path):
    lab, card = photo_cards
    desk, next_phone = lab.phones
    desk.auto_answer = False
    await card.command("dial", destination="bedroom0")
    await asyncio.wait_for(desk.invited.wait(), 4)
    await card.command("add-card", state="remote_ringing", dashboard=True, stacked=True)
    desk.answer()
    assert await verify(card, tmp_path, "in_call", "outgoing", MAGENTA, "original") == "bedroom0"
    session, = lab.calls.sessions.values()
    offer = desk.last_request
    port = desk.transport.get_extra_info("sockname")[1]
    target = sip.SipUri("bedroom1", "127.0.0.1", lab.runtime.transport_config["sip_port"])
    refer = sip.build_request("REFER", sip.name_addr_uri(offer.header("Contact")), [
        ("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch={sip.make_branch()};rport"),
        ("From", offer.header("To") + ";tag=bedroom"), ("To", offer.header("From")),
        ("Call-ID", offer.header("Call-ID")), ("CSeq", "42 REFER"),
        ("Refer-To", f"<{target}>"), ("Contact", f"<sip:bedroom0@127.0.0.1:{port}>")])
    desk.transport.sendto(refer, desk.remote)
    index = 0
    accepted = complete = False
    async with asyncio.timeout(5):
        while not complete:
            for message in desk.requests[index:]:
                index += 1
                if message.is_response and message.header("CSeq") == "42 REFER" and message.status_code >= 200:
                    assert message.status_code in {200, 202}
                    accepted = True
                    desk.remote_hangup(cseq=43)
                elif message.method == "NOTIFY":
                    desk.respond(message, desk.remote, 200)
                    if message.header("Subscription-State").startswith("terminated"):
                        assert parse_sipfrag_status(message.body) == 200
                        complete = True
            await asyncio.sleep(.01)
    assert accepted and next_phone.answered.is_set()
    assert lab.calls.get_session(session.call_id) is session
    assert await verify(card, tmp_path, "in_call", "outgoing", CYAN, "transferred") == "bedroom1"
    next_phone.remote_hangup()
    await cleared(lab, card)
