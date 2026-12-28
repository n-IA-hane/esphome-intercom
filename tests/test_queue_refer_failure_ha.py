"""A final SIP error ends one REFER branch while other account clients can still ring."""

import asyncio
from dataclasses import replace

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.sip_transfer import SipReferTarget, parse_sipfrag_status
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
from custom_components.voip_stack.ha.presentation.phone_state import phone_state
from custom_components.voip_stack.ha.runtime.entry import sip_trunks
from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings

from .test_automation_originate_ha import assert_call_resources_released
from .test_ha_bindings_ha import dashboard
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_for_bridge, wait_until
from .test_queue_sip_refer_ha import _incoming_call, _register, _response, _send
from .test_trunk_local_port_wire_ha import provider as provider
from .test_udp_outbound_flow_ha import document_contact, wire_lab as wire_lab

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [{"audio_codecs": ["PCMA"]}], indirect=True)]
RING_TIMEOUT = 1


@pytest.fixture(autouse=True)
def ephemeral_trunk_ports(monkeypatch):
    """Keep local test calls away from the standard PBX and provider ports."""
    from . import test_trunk_local_port_wire_ha as trunk_lab
    available = trunk_lab._free_port
    monkeypatch.setattr(trunk_lab, "_free_port", lambda _preferred: available(0))


@pytest.fixture
async def recipient(queue_lab, wire_lab, monkeypatch, hass_admin_user, browser):
    state, wire = queue_lab, wire_lab
    await _register(state, wire, monkeypatch)
    phone = state.runtime.endpoints.require("418")
    state.runtime.endpoints.update("418", policy=replace(phone.policy, ringing_timeout=RING_TIMEOUT))
    bindings = HaCardBindings(state.hass, config_entry(state.hass), state.runtime,
        lambda ids: recompute_account_availability(state.hass, ids))
    monkeypatch.setattr(state.runtime, "ha_bindings", bindings)
    try:
        await bindings.async_start()
        dashboard(state.hass, {"views": [{"cards": [{
            "type": "custom:voip-stack-dashboard-card", "endpoint_id": "418",
        }]}]})
        await bindings.async_reload()
        assert bindings.has_binding("418")
        if browser == "popup":
            await bindings.async_set_popup_binding(hass_admin_user.id, "recipient-browser", "418", True)
        assert bindings.has_popup_binding("418") is (browser == "popup")
        if browser == "document":
            async with document_contact(state, phone, hass_admin_user, "recipient-browser"):
                yield
        else:
            yield
    finally:
        await bindings.async_close()


@pytest.mark.parametrize("browser", ["saved", "document", "popup"])
async def test_transfer_after_ringing_404_waits_only_for_reachable_browser(
    queue_lab, wire_lab, provider, recipient, browser, monkeypatch,
):
    state, wire = queue_lab, wire_lab
    assert state.runtime.browser_documents.count("418") == int(browser == "document")
    before = state.runtime.directory.snapshot()
    trunk = sip_trunks(state.hass)["home"]
    async with _incoming_call(provider, trunk.config.fixed_sip_port) as caller:
        original = await wait_for_bridge(state, caller.dialog_ids.call_id)
        assert original.metadata["dest_endpoint_id"] == "400"
        await wait_until(lambda: any(r.method == "ACK" for r in wire.b.requests))
        invite, remote = await wire.a.receive("INVITE")
        answer = sip.parse_message(wire.a.last_invite_response)
        hold = sdp.rewrite_sdp_origin(answer.body, 0, 1).replace("a=sendrecv", "a=sendonly")
        _send(wire.a, remote, answer, "INVITE", 42, body=hold.encode())
        assert (await _response(wire.a, invite.header("Call-ID"), "42 INVITE")).status_code == 200
        _send(wire.a, remote, answer, "ACK", 42)
        await wait_until(lambda: phone_state(state.hass, "400")["state"] == "held")

        rejected = []
        dispatch = wire.b.datagram_received

        def receive(raw, address):
            message = sip.parse_message(raw)
            if message.method != "INVITE":
                dispatch(raw, address)
                return
            rejected.append(message.header("Call-ID"))
            for code, phrase in ((180, "Ringing"), (404, "Not Found")):
                wire.b.transport.sendto(sip.build_uas_response(
                    message, code, phrase, to_tag="transfer-phone"), address)

        monkeypatch.setattr(wire.b, "datagram_received", receive)
        target = SipReferTarget(str(sip.SipUri("418", *wire.listener)))
        start = state.hass.loop.time()
        _send(wire.a, remote, answer, "REFER", 43, extra=(("Refer-To", target.as_header()),))
        accepted = await _response(wire.a, invite.header("Call-ID"), "43 REFER")
        assert accepted.status_code in {200, 202}
        await wait_until(lambda: any(r.method == "ACK" and r.header("Call-ID") in rejected for r in wire.b.requests))
        if browser != "saved":
            offer, = original.artifacts.dial_attempt.offers.pending.values()
            assert offer.leg.endpoint_id == "418" and offer.leg.popup_pending is (browser == "popup")
            assert not offer.response.done()
        async with asyncio.timeout(RING_TIMEOUT + 3):
            while True:
                msg, _ = await wire.a.messages.get()
                if (msg.method == "NOTIFY" and msg.header("Event").split(";")[0] == "refer"
                        and msg.header("Subscription-State").startswith("terminated")):
                    break
        elapsed = state.hass.loop.time() - start
        assert len(rejected) == 1
        assert msg.header("Call-ID") == invite.header("Call-ID")
        assert parse_sipfrag_status(msg.body) == (481 if browser == "saved" else 503), (elapsed, msg.body)
        assert (elapsed < RING_TIMEOUT) is (browser == "saved")
        assert original.live and "400" in original.endpoint_claims
    await wait_until(lambda: not state.calls.sessions)
    assert_call_resources_released(state)
    assert state.runtime.directory.snapshot() == before
    assert not state.manager.waiting and not state.manager.reservations
    assert not state.runtime.rtp_port_pool.snapshot().used_ports
