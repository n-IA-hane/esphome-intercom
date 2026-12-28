"""Photos on the originating SIP leg, observed on an authenticated UDP phone."""
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.contacts import call_photo, photo_http
from custom_components.voip_stack.ha.sip.signaling import send_final_response
from .test_automation_originate_ha import (
    PHONE_CAPABILITIES, PHONE_PASSWORD, lab as lab, register_client_capabilities,
)
from .test_peer_trunk_ingress_ha import peer_client

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("registered,managed,visible,revoke", [
    (True, True, True, False), (False, True, True, False), (True, False, True, False),
    (True, True, False, False), (True, True, True, True),
])
async def test_connected_picture_on_the_calling_registration(lab, monkeypatch, registered, managed, visible, revoke):
    caller = peer_client("UDP", caller="bedroom1", username="bedroom1", password=PHONE_PASSWORD)
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    observed = []
    picture = "http://127.0.0.1:8123/api/vsip/" + "B" * 43 + "/" + "9" * 40 + ".png"

    def photo(hass, entry, identity, *, viewer):
        assert (identity, viewer) == ("bedroom0", "bedroom1")
        return "9" * 40 if visible else ""

    monkeypatch.setattr(call_photo, "account_photo_id", photo)
    monkeypatch.setattr(photo_http, "phone_photo_url", lambda h, r, pid, *, png: picture if png and pid else "")
    monkeypatch.setattr(lab.runtime, "physical_phones", SimpleNamespace(
        contact_presentation=lambda lease: {"caller_image_png_96"} if managed and lease.account_username == "bedroom1" else set()))

    def capture(raw, address):
        msg = sip.parse_message(raw)
        if msg.method == "UPDATE" or msg.header("CSeq").endswith(" INVITE"):
            observed.append((msg.status_code or msg.method, msg.header("Caller-Image")))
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
        if revoke:
            managed = False
        assert send_final_response(lab.hass, caller.dialog_ids.call_id, 183, "Session Progress")
        lab.phones[0].answer()
        assert await caller.wait_for_final(timeout=3) == "in_call"
        await caller.terminate()
        assert {180, 183, 200, "UPDATE"} <= {status for status, _ in observed}
        expected = picture if registered and (managed or revoke) and visible else ""
        for status, image in observed:
            shown = status == 180 or (not revoke and status in {183, 200, "UPDATE"})
            assert image == (expected if shown else ""), observed
    finally:
        await caller.close()
