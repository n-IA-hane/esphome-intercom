"""Photos on the originating SIP leg, observed on an authenticated UDP phone."""
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.contacts import photo_http
from custom_components.voip_stack.ha.directory import call_photo
from custom_components.voip_stack.ha.sip.signaling import send_final_response
from .test_automation_originate_ha import (
    PHONE_CAPABILITIES, PHONE_PASSWORD, lab as lab, register_client_capabilities,
)
from .test_peer_trunk_ingress_ha import peer_client
from .test_contact_book_directory_ha import book_lab as book_lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("registered,managed,visible,revoke", [
    (True, True, True, False), (False, True, True, False), (True, False, True, False),
    (True, True, False, False), (True, True, True, True),
    (True, False, True, True), (True, False, False, False), (False, False, True, False),
])
async def test_connected_picture_on_the_calling_registration(lab, monkeypatch, registered, managed, visible, revoke):
    caller = peer_client("UDP", caller="bedroom1", username="bedroom1", password=PHONE_PASSWORD)
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    observed = []
    picture = "http://127.0.0.1:8123/api/vsip/" + "B" * 43 + "/" + "9" * 40 + ".png"

    jpeg = "http://127.0.0.1:8123/api/voip_stack/contact_photo/" + "B" * 43 + "/" + "9" * 40 + ".jpg"

    def photo(hass, entry, identity, *, viewer):
        if (identity, viewer) == ("bedroom1", "bedroom0"):
            # The incoming INVITE also looks up the original caller.
            return ""
        assert (identity, viewer) == ("bedroom0", "bedroom1")
        return "9" * 40 if visible else ""

    monkeypatch.setattr(call_photo, "account_photo_id", photo)
    monkeypatch.setattr(photo_http, "phone_photo_url", lambda h, r, pid, *, png: (picture if png else jpeg) if pid else "")
    monkeypatch.setattr(lab.runtime, "physical_phones", SimpleNamespace(
        contact_presentation=lambda lease: {"picture_header:X-Picture"} if managed and lease.account_username == "bedroom1" else set()))

    def capture(raw, address):
        msg = sip.parse_message(raw)
        if msg.method == "UPDATE" or msg.header("CSeq").endswith(" INVITE"):
            observed.append((msg.status_code or msg.method, msg.header("X-Picture"), msg.header("Call-Info")))
        receive(raw, address)

    try:
        if registered:
            await register_client_capabilities(lab, 1, caller, PHONE_CAPABILITIES)
        receive = caller.protocol.datagram_received
        caller.protocol.datagram_received = capture
        lab.phones[0].auto_answer = False
        state = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        assert state == "ringing"
        handset = managed
        if revoke and managed:
            managed = False
        elif revoke:
            from custom_components.voip_stack.ha.runtime.entry import sip_registrar
            assert sip_registrar(lab.hass).remove_flow("127.0.0.7", caller.local_sip_port, "UDP")
        assert send_final_response(lab.hass, caller.dialog_ids.call_id, 183, "Session Progress")
        lab.phones[0].answer()
        assert await caller.wait_for_final(timeout=3) == "in_call"
        await caller.terminate()
        assert {180, 183, 200, "UPDATE"} <= {status for status, _, _ in observed}
        for status, image, icon in observed:
            shown = registered and visible and (status == 180 or (not revoke and status in {183, 200, "UPDATE"}))
            assert image == (picture if shown and handset else ""), observed
            assert icon == (f"<{jpeg}>;purpose=icon" if shown and not handset else ""), observed
    finally:
        await caller.close()


@pytest.mark.parametrize("case", ["managed", "standard", "hidden", "revoke"])
async def test_connected_name_only_for_a_visible_internal_account_and_capable_calling_phone(book_lab, monkeypatch, case):
    from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id

    lab = book_lab
    caller = peer_client("UDP", caller="bedroom1", username="bedroom1", password=PHONE_PASSWORD)
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    enabled = case != "standard"
    monkeypatch.setattr(lab.runtime, "physical_phones", SimpleNamespace(
        contact_presentation=lambda lease: {"connected_pai"} if enabled and lease.account_username == "bedroom1" else set()))
    lab.runtime.endpoints.update("bedroom0", name="Service desk")
    if case == "hidden":
        lab.store.set_destination_visibility(viewer_id(lab.entry, "bedroom0"), "hidden")
    observed = {}
    try:
        await register_client_capabilities(lab, 1, caller, PHONE_CAPABILITIES)
        receive = caller.protocol.datagram_received

        def capture(raw, address):
            msg = sip.parse_message(raw)
            if msg.header("CSeq").endswith(" INVITE") and msg.status_code in {180, 183, 200}:
                observed[msg.status_code] = msg.header("P-Asserted-Identity")
            receive(raw, address)

        caller.protocol.datagram_received = capture
        lab.phones[0].auto_answer = False
        state = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        assert state == "ringing"
        if case == "revoke":
            enabled = False
        assert send_final_response(lab.hass, caller.dialog_ids.call_id, 183, "Session Progress")
        lab.phones[0].answer()
        assert await caller.wait_for_final(timeout=3) == "in_call"
        await caller.terminate()
        assert set(observed) == {180, 183, 200}
        for status, header in observed.items():
            if case == "managed" or (case == "revoke" and status == 180):
                assert sip.name_addr_display_name(header) == "Service desk"
                assert sip.parse_sip_uri(header).user == "bedroom0"
            else:
                assert not header
    finally:
        await caller.close()
