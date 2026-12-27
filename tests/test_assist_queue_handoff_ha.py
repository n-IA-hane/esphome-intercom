"""One receptionist call passes from an approved queue to its configured HA exit."""

import asyncio
import socket
import struct
import wave
from dataclasses import replace

import pytest
from homeassistant.core import callback
from homeassistant.helpers import llm
from homeassistant.helpers.script import Script
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack import trigger
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT, EVENT_VOICEMAIL_RECEIVED
from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
from custom_components.voip_stack.ha.media.mailbox import get_archive
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.assist import receptionist
from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools

from .test_assist_profiles_ha import (
    call_context, conversations as conversations, provider as provider,
    queue_lab as queue_lab, lab as lab, trunks as trunks, wait_for_bridge, wait_until,
)
from .test_automation_originate_ha import assert_call_resources_released
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_voicemail_ha import mailbox_lab as mailbox_lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("ingress", ["extension", "trunk"])
@pytest.mark.parametrize("outcome", ["control", "answered", "join_empty", "no_agents", "timeout"])
async def test_receptionist_queue_handoff_to_native_automation(conversations, ingress, outcome):
    await exercise_handoff(conversations, ingress, outcome, "bedroom1")


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_exit_can_ring_a_local_group_outside_the_assistant_list(conversations):
    await exercise_handoff(conversations, "extension", "no_agents", "Sales")


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("ingress", ["extension", "trunk"])
async def test_receptionist_queue_exit_automation_deposits_caller_audio(conversations, mailbox_lab, ingress):
    await exercise_mailbox(conversations, mailbox_lab, ingress, group_first=False)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("ingress", ["extension", "trunk"])
@pytest.mark.parametrize("authorized", [True, False])
async def test_unanswered_group_restores_automation_deadline_and_checks_mailbox_permission(
    conversations, mailbox_lab, ingress, authorized,
):
    await exercise_mailbox(conversations, mailbox_lab, ingress, group_first=True, authorized=authorized)


async def exercise_mailbox(lab, mailbox_lab, ingress, *, group_first, authorized=False):
    assert mailbox_lab.hass is lab.hass
    row = phone_subentry_by_endpoint_id(lab.entry, "bedroom1")
    lab.hass.config_entries.async_update_subentry(lab.entry, row, data={
        **row.data, "extension": "3000", "voicemail": {"enabled": True, "max_seconds": 5}})
    lab.runtime.endpoints.update("bedroom1", extension="3000")
    if group_first:
        from custom_components.voip_stack.ha.configuration.contact_rules import contact_from_data

        index = next(i for i, item in enumerate(lab.roster) if item.id == "Wakeup-Caller")
        lab.roster[index] = contact_from_data({"type": "automation", "name": "Wakeup-Caller",
            "timeout": 1, "fallback_destination": "voicemail+3000"})
        lab.runtime.directory.replace(lab.roster)
        for phone in lab.phones:
            phone.auto_answer = False
    saved = asyncio.Queue()
    recording = asyncio.Event()

    @callback
    def started(event):
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    @callback
    def received(event):
        saved.put_nowait(event.data)

    async def leave_message(caller, audio):
        await asyncio.wait_for(recording.wait(), 4)
        assert not lab.manager.waiting and not lab.manager.reservations
        if not group_first:
            assert not any(phone.invites for phone in lab.phones)
        dialog = caller.dialog
        fmt = dialog.send_format
        assert fmt.encoding == "L16"
        payload = struct.pack("!h", 1540) * (fmt.audio_format.nominal_frame_bytes // 2)
        for i in range(16):
            packet = rtp.RtpPacket(fmt.payload_type, i, i * fmt.rtp_timestamp_step, 955, payload)
            audio.sendto(rtp.build_packet(packet), (dialog.remote_rtp_host, dialog.remote_rtp_port))
            await asyncio.sleep(float(fmt.frame_ms) / 1000)

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, started)
    remove = lab.hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, received)
    try:
        if group_first:
            await exercise_handoff(lab, ingress, "timeout", "Sales", leave_message,
                group_first=True, approved_mailbox=row.subentry_id if authorized else "")
            assert all(phone.invites and any(r.method == "CANCEL" for r in phone.requests)
                       for phone in lab.phones)
            if not authorized:
                assert not recording.is_set() and saved.empty()
                return
        else:
            await exercise_handoff(lab, ingress, "join_empty", "voicemail+3000", leave_message)
        notice = await asyncio.wait_for(saved.get(), 4)
        assert notice["mailbox_id"] == "bedroom1"
        archive = await get_archive(lab.hass)
        assert archive.counts("bedroom1") == (1, 0)
        with wave.open(str(archive.segment_path(notice["message_id"], "bedroom1")), "rb") as wav:
            assert struct.pack("<h", 1540) * 160 in wav.readframes(wav.getnframes())
        assert saved.empty()
    finally:
        unsubscribe()
        remove()


async def exercise_handoff(lab, ingress, outcome, destination, leave_message=None, *,
                           group_first=False, approved_mailbox=""):
    target = "Wakeup-Caller"
    available = outcome in {"control", "answered"}
    profile = lab.entry.subentries[lab.public.identity]
    permissions = {"queue:" + lab.identity}
    settings = {**profile.data, "destinations": ["queue:" + lab.identity]}
    if approved_mailbox:
        settings["tools"] = ["transfer", "voicemail"]
        settings["destinations"].append("phone:" + approved_mailbox)
        permissions.update({"phone:" + approved_mailbox, "voicemail:" + approved_mailbox})
    lab.hass.config_entries.async_update_subentry(lab.entry, profile, data=settings)
    lab.manager.definitions[lab.identity] = replace(
        lab.manager.definitions[lab.identity], members=("bedroom0",))
    lab.manager.agent_states[lab.identity] = {
        "bedroom0": "available" if available else "logged_out"}
    lab.manager.policies[lab.identity] = replace(
        lab.manager.policy(lab.identity), fallback="" if outcome == "control" else target,
        join_when="logged_in" if outcome == "join_empty" else "always",
        stay_when="online" if outcome == "no_agents" else "always",
        no_agent_wait=.1, max_wait=.25 if outcome == "timeout" else 4)
    if ingress == "trunk":
        bind_peer(lab)
        caller = peer_client("UDP", caller="source")
        audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        audio.bind(("127.0.0.7", 0))
        caller.local_rtp_port = audio.getsockname()[1]
        caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
            lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
        caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    else:
        caller, audio = await lab.caller()

    native = trigger.VoipCallTrigger(lab.hass, TriggerConfig(
        "voip_stack.call_received", options={"destination": target}))
    forward = {"destination": destination, "on_failure": "terminate"}
    if group_first:
        forward.update(on_failure="resume", ringing_timeout=1)
    script = Script(lab.hass, [{"action": "voip_stack.forward", "data": forward}],
        "Queue fallback", "automation")
    snapshots, tasks = [], []

    def capture(payload, _description, context):
        snapshots.append(payload["call"])
        task = lab.hass.async_create_task(script.async_run({"trigger": payload}, context))
        tasks.append(task)
        return task

    detach = await native.async_attach_runner(capture)
    try:
        result = await caller.invite(target="404", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        origin = session.routing_origin
        assert origin.ingress == ingress
        assert origin.inbound_trunk_id == ("remote" if ingress == "trunk" else "")
        assert origin.original_caller_account_username == ("source" if ingress == "extension" else "")
        assert session.routing_permissions.allowed_routes == frozenset(permissions)
        conversation = session.control.application.conversation
        context = call_context(conversation.context)
        api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
        transfer = next(tool for tool in api.tools if tool.action == "transfer")

        async def send(destination):
            return await transfer.async_call(lab.hass, llm.ToolInput(
                transfer.name, {"destination": destination}), context)

        assert target not in api.api_prompt
        denied = {target, destination}
        if not approved_mailbox:
            assert "bedroom1" not in api.api_prompt
            denied.add("bedroom1")
        for forbidden in sorted(denied):
            assert await send(forbidden) == {"error": "destination_not_allowed"}
        assert not snapshots and not any(phone.invites for phone in lab.phones)
        response = await send("401")
        assert response.get("status") in {"connected", "entered"}, response
        assert conversation.detached
        assert not current_call_tools(lab.hass, context.context, telephone_only=True)
        assert await send("401") == {"error": "call_context_expired"}
        if not available:
            await wait_until(lambda: bool(tasks))
            await asyncio.wait_for(asyncio.gather(*tasks), 3)
            event, = snapshots
            assert (event["call_id"], event["generation"]) == (call_id, session.generation)
            assert event["queue_id"] == lab.identity
            assert event["queue_exit_reason"] == "queue_" + outcome
            assert event["ingress"] == ingress
            assert event.get("inbound_trunk_id", "") == origin.inbound_trunk_id
            assert event.get("original_caller_account_username", "") == origin.original_caller_account_username
        if group_first and not approved_mailbox:
            # The HA action can select Sales. Its idle fallback must still pass
            # the receptionist's permissions after that action has finished.
            from custom_components.voip_stack.pbx.call.causes import TerminalReason

            await asyncio.wait_for(session.terminated.wait(), 5)
            assert session.termination_intent.reason is TerminalReason.ROUTE_FAILED
        elif leave_message is not None:
            await leave_message(caller, audio)
            assert lab.calls.get_session(call_id) is session
        else:
            assert await wait_for_bridge(lab, call_id) is session
            expected = [1, 1] if destination == "Sales" else [1, 0] if available else [0, 1]
            assert [len(phone.invites) for phone in lab.phones] == expected
        assert session.routing_origin == origin
        assert session.routing_permissions.external_participant is (ingress == "trunk")
        assert len(snapshots) == int(not available)
        assert await send(target) == {"error": "call_context_expired"}
        if session.live:
            await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
        assert not lab.manager.waiting and not lab.manager.reservations
        assert_call_resources_released(lab)
    finally:
        detach()
        await caller.close()
        if ingress == "trunk":
            audio.close()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_action_cannot_select_an_outside_line_or_read_a_mailbox(conversations):
    from custom_components.voip_stack.ha.assist.transfer_policy import require_allowed_route
    from custom_components.voip_stack.pbx.call.origin import CallPermissions
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection, DestinationSource
    from custom_components.voip_stack.pbx.plan.directory import MailboxDestination, MailboxMode
    from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
    from custom_components.voip_stack.pbx.plan.router import resolve_ha_router

    lab = conversations
    permissions = CallPermissions(external_participant=True, allowed_routes=frozenset({"queue:" + lab.identity}))
    choice = DestinationSelection("bedroom1", DestinationSource.QUEUE_AUTOMATION, queue_id=lab.identity)
    destination = resolve_ha_router("bedroom1", lab.roster, trunk_ready=False)
    require_allowed_route(lab.runtime, replace(destination, selection=choice), permissions)
    for rejected in (replace(destination, selection=replace(choice, queue_id="wrong")),
                     replace(destination, selection=DestinationSelection.collected("205")),
                     replace(destination, action=RouteAction.TRUNK, selection=choice),
                     replace(destination, action=RouteAction.DIRECT, selection=choice),
                     replace(destination, action=RouteAction.ASSIST, selection=choice)):
        with pytest.raises(PlanAdmissionError):
            require_allowed_route(lab.runtime, rejected, permissions)
    for mode in MailboxMode:
        row = RosterEntry("mail", mailbox=MailboxDestination(mode, "bedroom1"))
        route = RouteDecision(RouteAction.VOICEMAIL, target="mail", entry=row, selection=replace(choice, destination="mail"))
        if mode is MailboxMode.DEPOSIT:
            require_allowed_route(lab.runtime, route, permissions)
        else:
            with pytest.raises(PlanAdmissionError):
                require_allowed_route(lab.runtime, route, permissions)
