"""A silent registered phone cannot delay the automation's next destination."""

import asyncio
from dataclasses import replace

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip import sip_client_invite
from custom_components.voip_stack.drivers.sip.sip_registration_policy import SIP_INVITE_TIMEOUT
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .test_automation_originate_ha import assert_call_resources_released
from .test_conference_media_transition_ha import duplex
from .test_native_route_precedence_ha import attach
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_until

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


@pytest.mark.parametrize("reply", [
    "ringing", "trying", "answer", "crossed", "expired", "hangup", "new_call", "same_budget", "direct",
])
async def test_unstaffed_queue_continues_to_mailbox_while_silent_invite_retires(
    queue_lab, monkeypatch, tmp_path, reply,
):
    lab, hass = queue_lab, queue_lab.hass
    entry = config_entry(hass)
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    mailbox = phone_subentry_by_endpoint_id(entry, "bedroom0")
    hass.config_entries.async_update_subentry(entry, mailbox, data={
        **mailbox.data, "voicemail": {"enabled": True, "max_seconds": 10}})
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"]["trunk_inbound_default_target"] = "Reception"
    lab.runtime.transport_config[SIP_INVITE_TIMEOUT] = 1
    if reply == "expired":
        monkeypatch.setattr(sip_client_invite, "SIP_TIMER_B", 3)
    if reply == "direct":
        lab.roster.append(await lab.phones[1].static_entry(lab, "direct", user="direct"))
    else:
        lab.runtime.endpoints.update("bedroom1", extension="409")
        for index, row in enumerate(lab.roster):
            if row.metadata.get("endpoint_id") == "bedroom1":
                lab.roster[index] = replace(row, extension="409")
    lab.roster.append(RosterEntry("On call", extension="999", metadata={
        "virtual_endpoint": "automation", "automation_timeout": 6, "fallback_destination": "voicemail+bedroom0"}))
    lab.runtime.directory.replace(lab.roster)
    lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "logged_out")
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity),
        join_when="logged_in", fallback_join_empty="On call")
    action = await attach(lab, {"destination": "On call"}, [
        {"action": "voip_stack.forward", "data": {
            "destination": "direct" if reply == "direct" else "409",
            "ringing_timeout": 1 if reply == "same_budget" else 12}},
    ], trigger_name="voip_stack.call_received")
    phone = lab.phones[1]
    phone.auto_answer = False
    respond = phone.respond

    def silent(request, address, status, body=b""):
        if status != 180:
            respond(request, address, status, body)

    monkeypatch.setattr(phone, "respond", silent)
    caller = peer_client("UDP")
    caller.transport, caller.protocol = await hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]

    async def dial():
        state = await caller.invite(target="450", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=8)
        return await caller.wait_for_final(timeout=8) if state == "ringing" else state

    dialing = asyncio.create_task(dial())
    successor = None
    reader = None
    try:
        await asyncio.wait_for(phone.invited.wait(), 2)
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert session.routing_origin.inbound_trunk_id == "remote"
        original, remote = phone.last_request, phone.remote
        wire_id = original.header("Call-ID")
        leg = session.legs[wire_id]
        client = leg.dialog
        started = client.invite_sent_at
        reader = client._invite_task
        assert client.awaiting_initial_response
        async with asyncio.timeout(3.5):
            assert await asyncio.shield(dialing) == "in_call"
        # Spend the one-second INVITE budget, never another idle contact
        # timeout once the owning execution has finished.
        assert .9 < hass.loop.time() - started < 3.5
        assert session.live and session.owner == "voicemail"
        assert lab.calls.resource_for(session.call_id, "voicemail").policy.mailbox_id == "bedroom0"
        assert not any(item.method == "CANCEL" for item in phone.requests)
        assert wire_id not in session.legs and not leg.closed
        assert client._invite_task is reader and not reader.done()
        observed = await asyncio.wait_for(client.wait_for_final(), 0.5)
        assert observed == "timeout" or (reply == "same_budget" and observed == "cancelled")
        assert client.local_rtp_port in lab.runtime.rtp_port_pool.snapshot().used_ports
        assert not lab.runtime.endpoints.require("bedroom1").active_call_id
        if reply == "hangup":
            await caller.terminate()
            await asyncio.wait_for(session.termination_started.wait(), 1)
            assert not session.terminated.is_set()
        if reply == "new_call":
            phone.auto_answer = True
            monkeypatch.setattr(phone, "respond", respond)
            successor, audio = await lab.caller()
            result = await successor.invite(target="bedroom1", remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=2)
            assert (await successor.wait_for_final(timeout=2) if result == "ringing" else result) == "in_call"
            assert phone.last_request.header("Call-ID") != wire_id
            respond(original, remote, 486)
            expected = ["ACK"]
        elif reply in {"answer", "hangup"}:
            phone.answer()
            expected = ["ACK", "BYE"]
        elif reply == "expired":
            expected = []
        else:
            phone.answer_on_cancel = reply == "crossed"
            if reply == "trying":
                phone.transport.sendto(sip.build_uas_response(original, 100, "Trying"), remote)
            else:
                respond(original, remote, 180)
            expected = ["CANCEL", "ACK"] + (["BYE"] if phone.answer_on_cancel else [])
        await wait_until(lambda: leg.closed)
        assert [item.method for item in phone.requests
                if item.header("Call-ID") == wire_id and item.method != "INVITE"] == expected
        assert reader.done() and client.dialog is None
        assert client.local_rtp_port not in lab.runtime.rtp_port_pool.snapshot().used_ports
        if reply != "hangup":
            assert session.live and session.owner == "voicemail"
        if successor is not None:
            assert lab.runtime.endpoints.require("bedroom1").active_call_id == successor.dialog_ids.call_id
            await duplex(lab, successor, audio, phone, phase=0)
    finally:
        action.detach()
        if reader is not None and not reader.done():
            respond(original, remote, 486)
        if successor is not None:
            await successor.terminate()
        await caller.terminate()
        await caller.close()
        await asyncio.gather(dialing, *action.tasks, return_exceptions=True)
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)
