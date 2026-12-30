"""A managed caller sees the listed mobile's HA person on the public trunk leg."""

from dataclasses import replace
from io import BytesIO
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from homeassistant.components import network
from homeassistant.components.http import ApiConfig, KEY_HASS
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.helpers.storage import Store
from PIL import Image
import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.sip_contacts import ContactLease
from custom_components.voip_stack.ha.configuration.account_records import phone_endpoint_id, sip_account_subentries
from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id
from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
from custom_components.voip_stack.ha.configuration.store import sip_accounts
from custom_components.voip_stack.ha.contacts.photo_http import ContactPhotoView
from custom_components.voip_stack.ha.contacts.photo_sources import ContactPhotoSources
from custom_components.voip_stack.ha.contacts.photos import PhotoStore
from custom_components.voip_stack.ha.device import phone_sync
from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from custom_components.voip_stack.ha.runtime.phone_profiles import async_register_phone_profiles
from custom_components.voip_stack.pbx.contacts.model import AccountLink, Contact, ContactNumber

from .support.sip_invite_auth import send_authenticated_invite
from .test_automation_originate_ha import assert_call_resources_released
from .test_contact_book_directory_ha import book_lab as book_lab, remote
from .test_contact_photo_http_ha import png
from .test_phone_profile_cache import supplemental_bundle
from .test_physical_phone_runtime_ha import (
    add, cached_profile, hass_config_dir as hass_config_dir, hass_storage as hass_storage, phone,
)
from .test_sip_capabilities_ha import wait_until
from .test_trunk_calls_ha import lab as lab, trunks as trunks
from .test_udp_outbound_flow_ha import PASSWORD, WirePhone, register_phone

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [{"audio_codecs": ["PCMA"]}], indirect=True)]

HOST = "127.0.0.2"
NUMBER = "3205550100"
NAME = "Avery Example"
FEATURES = frozenset({"connected_pai", "caller_image_png_96"})


@pytest.fixture
async def called_directory(trunks, book_lab, tmp_path):
    hass, entry, runtime = trunks.hass, book_lab.entry, trunks.runtime
    previous = entry.state
    entry.mock_state(hass, ConfigEntryState.LOADED)
    hass.config.config_dir = str(tmp_path)
    for extension, name in (("400", "Reception"), ("418", NAME)):
        row = ConfigSubentry(subentry_type="phone", title=name, unique_id=f"phone:sip:{extension}",
            data={"kind": "sip_account", "name": name, "username": extension, "password": PASSWORD,
                  "extension": extension, "username_source": "user", "enabled": True})
        hass.config_entries.async_add_subentry(entry, row)
    sync_registry_from_entry(hass, entry)
    sip_registrar(hass).update_accounts(sip_accounts(hass))

    (tmp_path / "www").mkdir(exist_ok=True)
    (tmp_path / "www" / "portrait.png").write_bytes(png("blue"))
    hass.states.async_set("person.avery", "home", {"entity_picture": "/local/portrait.png"})
    book_lab.store.update_settings(home_region="IT")
    linked = AccountLink(entry.entry_id, viewer_id(entry, "sip:418"))
    contact = Contact("avery", "manual", NAME, share_override="share", account_links=(linked,),
                      numbers=(ContactNumber("+39" + NUMBER, label="cell"),))
    book_lab.store.upsert_manual([contact], person="person.avery")
    # A synced card with the same mobile must not displace the local person.
    book_lab.store.replace_partition(book_lab.source_id, [
        remote(book_lab.source_id, "copy", "Other name", "+39" + NUMBER, share_override="share")])
    assert sum(any(n.raw == "+39" + NUMBER for n in c.numbers)
               for c in runtime.directory.contact_book.shared()) == 2
    runtime.contact_photos = PhotoStore(hass, entry.entry_id)
    sources = ContactPhotoSources(hass, entry, runtime,
        lambda: ((phone_endpoint_id(item), item.data) for item in sip_account_subentries(entry)))
    app = web.Application()
    app[KEY_HASS] = hass
    view = ContactPhotoView()

    async def photo(request):
        return await view.get(request, **request.match_info)

    app.router.add_get(view.extra_urls[0], photo)
    async with TestServer(app) as server, ClientSession() as client:
        hass.config.api = ApiConfig("127.0.0.1", "127.0.0.1", server.port, False)

        async def fetch(url):
            assert url.startswith(str(server.make_url("/api/vsip/")))
            async with client.get(url, allow_redirects=False) as response:
                assert response.status == 200 and response.content_type == "image/png"
                with Image.open(BytesIO(await response.read())) as photo:
                    assert photo.size == (96, 96)
                    assert photo.convert("RGB").getpixel((48, 48)) == pytest.approx((0, 0, 255), abs=3)

        hass.config_entries.async_update_entry(entry, data={**entry.data,
            "phone_provisioning": {"enabled": True, "base_url": str(server.make_url("/"))}})
        sources.attach()
        try:
            await sources.wait()
            assert sources.origin(("manual", contact.id)) == "person"
            assert not book_lab.store.manual_contact(contact.id).photo
            assert runtime.directory.caller_display_name(NUMBER) == NAME
            yield fetch
        finally:
            await sources.close()
            entry.mock_state(hass, previous)


@pytest.fixture(params=["local", "public"])
async def managed_caller(called_directory, book_lab, monkeypatch, request):
    hass, entry, runtime = book_lab.hass, book_lab.entry, book_lab.runtime
    # Model the isolated address pair as a private LAN. Production excludes loopback.
    monkeypatch.setattr(phone_sync, "private_address", lambda host: host == HOST)
    monkeypatch.setattr(network, "async_get_adapters", AsyncMock(return_value=[{"enabled": True,
        "ipv4": [{"address": "127.0.0.1", "network_prefix": 24}]}]))
    template = "<phone>{{ lines[0].username }}</phone>"
    public = request.param == "public"
    if not public:
        bundle = supplemental_bundle(template=template)
        remove = async_register_phone_profiles(hass, "test_phones", lambda: bundle,
            presentation={"demo/desk": FEATURES})
    manager = runtime.physical_phones = PhysicalPhoneProvisioner(hass, entry)
    manager.store = Store(hass, 1, f"voip_stack.physical_phones.{entry.entry_id}", atomic_writes=True)
    transport, caller = await hass.loop.create_datagram_endpoint(WirePhone, local_addr=(HOST, 0))
    caller.contact = caller
    listener = ("127.0.0.1", runtime.transport_config["sip_port"])
    try:
        lines = [{"slot": "1", "endpoint_id": "sip:400"}]
        if public:
            data = phone(catalog_commit="a"*40, host=HOST, lines=lines)
            profile, templates = cached_profile()
            profile["id"] = data["profile_id"]
            profile["capabilities"]["connected_pai"] = True
            templates["templates/config.jinja2"] = template
            manager.catalog.async_profile = AsyncMock(return_value=(profile, templates))
        else:
            data = phone(profile_id="demo/desk", catalog_origin="test_phones", host=HOST,
                         catalog_revision=bundle[0]["catalog_revision"], lines=lines)
        add(book_lab, data)
        await manager.async_prepare(data)
        delivered = await manager.async_file(data["phone_id"], data["provisioning_token"], data["mac"] + ".cfg",
                                             peer_host=HOST, local_file=True)
        assert delivered and b"<phone>400</phone>" in delivered
        wire = SimpleNamespace(lab=book_lab, registrar=sip_registrar(hass), listener=listener, a=caller)
        binding = await register_phone(wire, username="400", outbound=False)
        lease = ContactLease("400", binding.contact_uri, binding.capability_generation)
        assert manager.contact_presentation(lease) == ({"connected_pai"} if public else FEATURES)
        assert not manager.contact_presentation(replace(lease, generation="old"))
        yield caller, listener, public
    finally:
        transport.close()
        await manager.async_close()
        runtime.physical_phones = None
        if not public:
            remove()


def pcma(host, port):
    return (f"v=0\r\no=- 1 1 IN IP4 {host}\r\ns=Phone\r\nc=IN IP4 {host}\r\nt=0 0\r\n"
            f"m=audio {port} RTP/AVP 8\r\na=rtpmap:8 PCMA/8000\r\na=ptime:20\r\na=sendrecv\r\n").encode()


@pytest.mark.parametrize("dialed", [NUMBER, "+39" + NUMBER, "0039" + NUMBER])
async def test_public_mobile_uses_linked_person_in_early_media_and_answer(
    trunks, called_directory, managed_caller, monkeypatch, dialed,
):
    caller, listener, public = managed_caller
    book = trunks.runtime.directory.contact_book
    lookup = Mock(wraps=book.listed_number)
    monkeypatch.setattr(book, "listed_number", lookup)
    provider = trunks.phones[0]
    provider.auto_answer = False
    respond = provider.respond
    early = pcma("127.0.0.1", provider.rtp_socket.getsockname()[1])

    def respond_with_early_media(request, address, status, body=b""):
        if status != 180:
            return respond(request, address, status, body)
        host, port = provider.transport.get_extra_info("sockname")
        headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        headers.extend([("To", request.header("To") + ";tag=bedroom"),
                        ("Content-Type", "application/sdp"), ("Contact", f"<sip:bedroom@{host}:{port}>")])
        provider.transport.sendto(sip.build_response(183, "Session Progress", headers, early), address)

    monkeypatch.setattr(provider, "respond", respond_with_early_media)
    ids = sip.SipDialogIds(call_id=sip.make_call_id("mobile"), local_tag=sip.make_tag())
    target = str(sip.SipUri(dialed, *listener))
    local = str(sip.SipUri("400", *caller.address))
    headers = sip.dialog_headers(request_uri=target, local_uri=local, remote_uri=target,
        contact_uri=local, dialog=ids, method="INVITE", content_type="application/sdp")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as media:
        media.bind((HOST, 0))
        invite = sip.build_request("INVITE", target, headers, pcma(*media.getsockname()))
        request = await send_authenticated_invite(caller.transport, listener, invite, caller.receive, "400", PASSWORD)
        progress, _ = await caller.receive(status=183)
        assert sip.parse_sip_uri(provider.last_request.uri).user == dialed
        assert not provider.last_request.header("Caller-Image")
        assert NAME not in provider.last_request.header("P-Asserted-Identity")
        assert progress.body and b"PCMA/8000" in progress.body
        sequence = sip.parse_cseq(request.header("CSeq")).number
        prack_uri = sip.name_addr_uri(progress.header("Contact"))
        confirmed = replace(ids, cseq=sequence + 1, branch=sip.make_branch(),
                            remote_tag=sip.extract_tag(progress.header("To")))
        prack = sip.dialog_headers(request_uri=prack_uri, local_uri=local, remote_uri=target,
            contact_uri=local, dialog=confirmed, method="PRACK")
        prack.append(("RAck", f"{progress.header('RSeq')} {sequence} INVITE"))
        caller.transport.sendto(sip.build_request("PRACK", prack_uri, prack), listener)
        accepted, _ = await caller.receive(status=200)
        assert accepted.header("CSeq") == f"{sequence + 1} PRACK"
        if image := progress.header("Caller-Image"):
            await called_directory(image)
        provider.respond(provider.last_request, provider.remote, 200, early)
        answer, _ = await caller.receive(status=200)
        assert answer.header("CSeq") == f"{sequence} INVITE"

        def send(method, cseq):
            dialog = [("Via", request.header("Via").replace(sip.parse_via(request.header("Via")).branch,
                                                            sip.make_branch())),
                      ("From", request.header("From")), ("To", answer.header("To")),
                      ("Call-ID", ids.call_id), ("CSeq", f"{cseq} {method}")]
            caller.transport.sendto(sip.build_request(method, sip.name_addr_uri(answer.header("Contact")), dialog), listener)

        send("ACK", sequence)
        try:
            update, sender = await caller.receive("UPDATE")
            caller.respond(update, sender)
            for reply in (progress, answer):
                assert sip.name_addr_display_name(reply.header("To")) == NAME
                assert sip.name_addr_display_name(reply.header("P-Asserted-Identity")) == NAME
                assert sip.parse_sip_uri(reply.header("P-Asserted-Identity")).user == dialed
                if public:
                    assert not reply.header("Caller-Image")
                    assert sip.call_info_icon(reply).endswith(".jpg")
                else:
                    assert not reply.header("Call-Info")
                    assert reply.header("Caller-Image")
            if not public:
                await called_directory(answer.header("Caller-Image"))
            assert sip.name_addr_display_name(update.header("From")) == NAME
            assert update.header("Caller-Image") == answer.header("Caller-Image")
            assert lookup.call_count == 1
        finally:
            send("BYE", sequence + 2)
            await caller.receive(status=200)
            await wait_until(lambda: not trunks.calls.sessions)
            assert_call_resources_released(trunks)
