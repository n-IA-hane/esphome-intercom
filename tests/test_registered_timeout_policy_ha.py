"""Use the on-call automation and actual registered contacts to distinguish expired calls."""

import asyncio
from dataclasses import replace

from homeassistant.setup import async_setup_component
import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.sip_registration_policy import SIP_INVITE_TIMEOUT
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
from custom_components.voip_stack.ha.directory.entries import assemble_directory_entries
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS

from .sip_peer_sockets import bind_media_pair
from .test_automation_originate_ha import Phone, register_shared_phone
from .test_on_call_recipe_ha import (
    CUSTOMER, MOBILE, bind_peer, book_lab as book_lab, custom_integration_path as custom_integration_path,
    lab as lab, link, peer_client, queue_lab as queue_lab, recipe, trunks as trunks, wait_until,
)

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


def _reply(phone, status, monkeypatch):
    respond = phone.respond
    phone.auto_answer = False

    def reply(request, address, code, body=b""):
        if code != 180:
            return respond(request, address, code, body)
        if status in (100, 183, 408, 504):
            headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
            headers.append(("To", request.header("To") + ("" if status == 100 else ";tag=bedroom")))
            phrase = {100: "Trying", 183: "Session Progress",
                      408: "Request Timeout", 504: "Server Time-out"}[status]
            phone.transport.sendto(sip.build_response(status, phrase, headers), address)
        elif status:
            respond(request, address, status)
    monkeypatch.setattr(phone, "respond", reply)
    return respond


@pytest.fixture
async def contacts(trunks, replies):
    """Register every client before configuring the test queue."""
    desk = trunks.phones[1]
    if len(replies) == 1:
        yield [desk]
        return
    rtp, rtcp = bind_media_pair()
    with rtp, rtcp:
        extra = Phone(rtp)
        transport, _ = await trunks.hass.loop.create_datagram_endpoint(lambda: extra, local_addr=("127.0.0.1", 0))
        try:
            await register_shared_phone(trunks, 1, network=True, peer=extra, contact_user="second")
            yield [desk, extra]
        finally:
            transport.close()


@pytest.mark.parametrize(("replies", "mobile_when", "expected"), [
    pytest.param((0,), "unavailable", "mobile", id="silent"),
    pytest.param((100,), "unavailable", "mobile", id="trying-only"),
    pytest.param((180,), "unavailable", "mailbox", id="ringing"),
    pytest.param((183,), "unavailable", "mailbox", id="progress"),
    pytest.param((180,), "no_answer", "mobile", id="rang-unanswered"),
    pytest.param((183,), "no_answer", "mobile", id="progress-unanswered"),
    pytest.param((486,), "busy", "mobile", id="busy"),
    pytest.param((408,), "no_answer", "mobile", id="explicit-408"),
    pytest.param((504,), "no_answer", "mobile", id="explicit-504"),
    pytest.param((0, 100), "unavailable", "mobile", id="both-unreachable"),
    pytest.param((0, 180), "unavailable", "mailbox", id="one-rang"),
    pytest.param((0, 486), "busy", "mobile", id="one-busy"),
    pytest.param((0,), "unavailable", "blocked", id="outgoing-blocked"),
    pytest.param((0,), "unavailable", "blocked_terminate", id="outgoing-blocked-terminate"),
    pytest.param((0,), "unavailable", "cancelled", id="caller-cancel"),
    pytest.param((0,), "unavailable", "wire-timeout", id="initial-transaction-silent"),
    pytest.param((100,), "unavailable", "wire-timeout", id="initial-transaction-trying"),
    pytest.param((0,), "unavailable", "preflight", id="no-answer-mailbox-does-not-preempt"),
])
async def test_empty_queue_automation_respects_progress_of_registered_contacts(
    trunks, contacts, book_lab, queue_lab, custom_integration_path, tmp_path, monkeypatch, replies, mobile_when, expected,
):
    lab, hass = queue_lab, queue_lab.hass
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    hass.config.config_dir = str(tmp_path)
    mailbox = phone_subentry_by_endpoint_id(book_lab.entry, "bedroom0")
    hass.config_entries.async_update_subentry(book_lab.entry, mailbox, data={
        **mailbox.data, "voicemail": {"enabled": True, "max_seconds": 10}})
    _, owner = link(book_lab)
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"]["trunk_did_exceptions"] = [
        {"number": "00990044", "destination": "Reception"}]
    config = recipe()
    if expected in ("blocked", "blocked_terminate"):
        lab.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = ["bedroom1"]
        if expected == "blocked_terminate":
            config["actions"][0]["data"]["on_failure"] = "terminate"
        else:
            # The account cannot place an external call. The original
            # automation can still use its own local mailbox.
            expected = "mailbox"
    if expected == "wire-timeout":
        lab.runtime.transport_config[SIP_INVITE_TIMEOUT] = 1
        config["actions"][0]["data"]["ringing_timeout"] = 5
        expected = "mobile"
    lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "logged_out")
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity),
        join_when="logged_in", fallback_join_empty="On call")
    lab.roster.append(RosterEntry("On call", extension="999", metadata={
        "virtual_endpoint": "automation", "automation_timeout": 1, "fallback_destination": "voicemail+bedroom0"}))
    provider = lab.phones[0]
    caller = peer_client("UDP", caller=CUSTOMER)
    replies_sent = []
    try:
        registrar = sip_registrar(hass)
        assert len(registrar.registered_contacts("bedroom1")) == len(replies)
        entries = assemble_directory_entries(hass, [], registrar.registered_roster_entries())
        contact = next(row for row in entries if row.reference.endpoint_id == "bedroom1")
        for i, row in enumerate(lab.roster):
            if row.metadata.get("endpoint_id") == "bedroom1":
                lab.roster[i] = replace(contact, extension="409")
        lab.runtime.directory.replace(lab.roster)
        rules = {mobile_when: {"kind": "mobile", "target": owner.numbers[1].number_id}}
        if expected == "preflight":
            rules["no_answer"] = {"kind": "voicemail", "target": "bedroom0"}
            expected = "mobile"
        lab.runtime.endpoints.update("bedroom1", extension="409", policy=PhonePolicy.from_data(rules))
        for phone, status in zip(contacts, replies, strict=True):
            replies_sent.append(_reply(phone, status, monkeypatch))
        hass.states.async_set("calendar.on_call", "on", {"message": "409"})
        assert await async_setup_component(hass, "automation", {"automation": [config]})
        await hass.async_block_till_done()
        caller.transport, caller.protocol = await hass.loop.create_datagram_endpoint(
            lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
        caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
        dialing = asyncio.create_task(caller.invite(target="00990044", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=6))
        try:
            await wait_until(lambda: all(peer.invites for peer in contacts))
            if expected == "cancelled":
                caller.request_cancel()
            state = await dialing
            if state in ("ringing", "progress"):
                state = await caller.wait_for_final(timeout=6)
            if expected == "cancelled":
                assert state == "cancelled"
            elif expected == "blocked_terminate":
                assert state == "sip_480"
            else:
                assert state == "in_call"
                voicemail = lab.calls.resource_for(caller.dialog_ids.call_id, "voicemail")
                assert (voicemail is not None) == (expected == "mailbox")
            assert [sip.parse_sip_uri(request.uri).user for request in provider.invites] == (
                [MOBILE] if expected == "mobile" else [])
            assert all(len({offer.header("Call-ID") for offer in peer.invites}) == 1 for peer in contacts)
        finally:
            # A silent contact stays silent until the routing decision is independently observed.
            for peer, status, respond in zip(contacts, replies, replies_sent, strict=True):
                if not status and peer.last_request is not None:
                    respond(peer.last_request, peer.remote, 180)
            if not dialing.done():
                dialing.cancel()
                await asyncio.gather(dialing, return_exceptions=True)
            await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        await caller.close()
