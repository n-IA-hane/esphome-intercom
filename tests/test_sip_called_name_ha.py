"""Called-party presentation on the registered caller's actual SIP dialog."""

import socket

from homeassistant.components.http import ApiConfig
import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id
from custom_components.voip_stack.ha.contacts.photos import PhotoStore
from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber
from .support.sip_invite_auth import send_authenticated_invite
from .test_automation_originate_ha import PHONE_PASSWORD, assert_call_resources_released, register_shared_phone
from .test_contact_book_directory_ha import book_lab as book_lab
from .test_contact_photo_http_ha import png
from .test_sip_capabilities_ha import wait_until
from .test_trunk_calls_ha import lab as lab, trunks as trunks
from .test_udp_outbound_flow_ha import WirePhone

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]
NUMBER = "0212345678"
NAME = 'Caffè "Primo" \\ Roma'


@pytest.mark.parametrize("case", [
    "shared", "personal", "hidden", "private", "other", "ambiguous", "unregistered",
    "progress", "named", "numeric", "bare", "privacy", "large", "picture", "asserted", "asserted_progress", "asserted_large",
])
async def test_registered_caller_gets_only_the_listed_number_on_its_own_trunk_call(
    trunks, book_lab, case, monkeypatch, tmp_path,
):
    runtime = trunks
    store = book_lab.store
    store.update_settings(home_region="IT")
    viewer = viewer_id(book_lab.entry, "bedroom0" if case == "other" else "bedroom1")
    assert viewer
    numbers = (ContactNumber("+390612345678", preferred=True),
               ContactNumber("+39" + NUMBER, private=case == "private"))
    runtime.hass.config.config_dir = str(tmp_path)
    runtime.hass.config.api = ApiConfig("127.0.0.1", "127.0.0.1", 8123, False)
    runtime.runtime.transport_config["advertise_host"] = "127.0.0.1"
    runtime.runtime.contact_photos = PhotoStore(runtime.hass, book_lab.entry.entry_id)
    pid = await runtime.runtime.contact_photos.async_store(png("blue"))
    contact = Contact("shop", "manual", NAME, numbers=numbers, photo=pid,
        share_override="hide" if case == "hidden" else "share",
        visible_to=(viewer,) if case in {"personal", "other"} else ())
    store.upsert_manual([contact])
    if case == "ambiguous":
        store.upsert_manual([Contact("second", "manual", "Other", numbers=numbers)])
    if case != "ambiguous":
        assert runtime.runtime.directory.caller_display_name(NUMBER) == NAME
    listener = ("127.0.0.1", runtime.runtime.transport_config["sip_port"])
    transport, caller = await runtime.hass.loop.create_datagram_endpoint(WirePhone, local_addr=("127.0.0.2", 0))
    caller.contact = caller
    media = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    media.bind(("127.0.0.2", 0))
    provider = runtime.phones[0]
    provider.auto_answer = False
    if case in {"progress", "asserted_progress"}:
        respond = provider.respond

        def progress_response(request, address, status, body=b""):
            if status == 180:
                provider.transport.sendto(sip.build_uas_response(
                    request, 183, "Session Progress", to_tag="bedroom"), address)
            else:
                respond(request, address, status, body)

        monkeypatch.setattr(provider, "respond", progress_response)
    if case in {"large", "asserted_large"}:
        from custom_components.voip_stack.drivers.sip import sip_listener
        monkeypatch.setattr(sip_listener, "SIP_UDP_SAFE_REQUEST_BYTES", 350)
    if case == "picture" or case.startswith("asserted") or case in {"privacy","hidden","private","ambiguous","unregistered"}:
        from types import SimpleNamespace
        features = {"caller_image_png_96"} if case == "picture" else {"connected_pai"}
        monkeypatch.setattr(runtime.runtime, "physical_phones", SimpleNamespace(
            contact_presentation=lambda _: features))
    ids = sip.SipDialogIds(call_id=sip.make_call_id("directory"), local_tag=sip.make_tag())
    target = str(sip.SipUri(NUMBER, *listener))
    local = str(sip.SipUri("bedroom1", *caller.address))
    address = f"<{target};user=phone>;x-line=2" if case != "bare" else f"<{target}>;x-line=2"
    to = f"{target};x-line=2" if case == "bare" else address
    if case in {"named", "numeric"}:
        to = ('"My own label" ' if case == "named" else f'"{NUMBER}" ') + address
    try:
        if case != "unregistered":
            await register_shared_phone(runtime, 1, network=True, peer=caller)
        headers = sip.dialog_headers(request_uri=target, local_uri=local, remote_uri=target,
            contact_uri=local, dialog=ids, method="INVITE", content_type="application/sdp")
        headers = [(key, to if key == "To" else value) for key, value in headers]
        if case == "privacy":
            headers.append(("Privacy", "id"))
        offer = ("v=0\r\no=- 2 1 IN IP4 127.0.0.2\r\ns=Caller\r\nc=IN IP4 127.0.0.2\r\nt=0 0\r\n"
            f"m=audio {media.getsockname()[1]} RTP/AVP 96\r\na=rtpmap:96 L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n").encode()
        request = await send_authenticated_invite(transport, listener, sip.build_request("INVITE", target, headers, offer),
            caller.receive, "bedroom1", PHONE_PASSWORD)
        progress, _ = await caller.receive(status=183 if case in {"progress", "asserted_progress"} else 180)
        assert sip.parse_sip_uri(provider.last_request.uri).user == NUMBER
        assert not provider.last_request.header("P-Asserted-Identity")
        provider.answer()
        answer, _ = await caller.receive(status=200)
        tag = sip.extract_tag(answer.header("To"))
        sequence = sip.parse_cseq(request.header("CSeq")).number

        def send(method, cseq):
            dialog = [("Via", request.header("Via").replace(sip.parse_via(request.header("Via")).branch,
                                                            sip.make_branch())),
                      ("From", request.header("From")), ("To", answer.header("To")),
                      ("Call-ID", ids.call_id), ("CSeq", f"{cseq} {method}")]
            transport.sendto(sip.build_request(method, sip.name_addr_uri(answer.header("Contact")), dialog), listener)

        send("ACK", sequence)
        update, sender = await caller.receive("UPDATE")
        caller.respond(update, sender)
        send("BYE", sequence + 1)
        await caller.receive(status=200)
        await wait_until(lambda: not runtime.calls.sessions)
        assert_call_resources_released(runtime)
        expected = NAME if case in {"shared", "personal", "progress", "numeric", "bare", "picture", "asserted", "asserted_progress"} else ""
        if case == "named":
            expected = "My own label"
        for reply in (progress, answer):
            assert tag and sip.extract_tag(reply.header("To")) == tag
            assert reply.header("To").endswith(f"{address};tag={tag}")
            assert sip.name_addr_display_name(reply.header("To")) == expected
            asserted = reply.header_values("P-Asserted-Identity")
            if case in {"asserted", "asserted_progress"}:
                assert len(asserted) == 1
                assert sip.name_addr_display_name(asserted[0]) == NAME
                assert sip.parse_sip_uri(asserted[0]).user == NUMBER
                assert not sip.extract_tag(asserted[0])
            else:
                assert not asserted
            if case == "picture":
                assert reply.header("Caller-Image").endswith(f"/{pid}.png")
                assert not reply.header("Call-Info")
            else:
                assert not reply.header("Caller-Image")
                if expected == NAME:
                    assert sip.call_info_icon(reply).endswith(f"/{pid}.jpg")
                else:
                    assert not reply.header("Call-Info")
        assert sip.name_addr_display_name(update.header("From")) == (expected or NUMBER)
    finally:
        transport.close()
        media.close()
