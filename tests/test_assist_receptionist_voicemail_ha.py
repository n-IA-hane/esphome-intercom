"""Deposit a telephone caller's audio only in a selected, enabled mailbox."""

import asyncio
from dataclasses import replace
import socket
import struct

import pytest
from homeassistant.core import callback
from homeassistant.helpers import llm

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.assist import receptionist
from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT, EVENT_VOICEMAIL_RECEIVED
from custom_components.voip_stack.ha.media.mailbox import get_archive
from custom_components.voip_stack.pbx.account.phone_policy import PhoneDestination, PhonePolicy

from .test_assist_profiles_ha import (
    call_context, dial, conversations as conversations, provider as provider,
    queue_lab as queue_lab, lab as lab, trunks as trunks, wait_until,
)
from .test_automation_originate_ha import assert_call_resources_released
from .test_peer_trunk_ingress_ha import bind_peer, peer_client
from .test_voicemail_ha import mailbox_lab as mailbox_lab

pytestmark = pytest.mark.ha


def configure_recipient(lab, *, personal, controls):
    name, extension = ("Taylor", "205") if personal else ("General mailbox", "3000")
    policy = (PhonePolicy(ringing_timeout=.4) if personal else
              PhonePolicy(always=PhoneDestination("voicemail", "bedroom1")))
    row = phone_subentry_by_endpoint_id(lab.entry, "bedroom1")
    lab.hass.config_entries.async_update_subentry(lab.entry, row, title=name, data={
        **row.data, "name": name, "extension": extension, "call_policy": policy.as_data(),
        "voicemail": {"enabled": True, "max_seconds": 5}})
    lab.runtime.endpoints.update("bedroom1", name=name, extension=extension, policy=policy)
    lab.roster[:] = [replace(item, name=name, extension=extension) if item.id == "bedroom1" else item
                     for item in lab.roster]
    lab.runtime.directory.replace(lab.roster)
    profile = lab.entry.subentries[lab.public.identity]
    key = "phone:" + row.subentry_id
    lab.hass.config_entries.async_update_subentry(lab.entry, profile, data={
        **profile.data, "tools": controls, "destinations": [key]})
    return row, key


async def send_caller_audio(caller, audio):
    dialog = caller.dialog
    fmt = dialog.send_format
    assert fmt.encoding == "L16"
    payload = struct.pack("!h", 1670) * (fmt.audio_format.nominal_frame_bytes // 2)
    for index in range(16):
        packet = rtp.RtpPacket(fmt.payload_type, index, index * fmt.rtp_timestamp_step, 955, payload)
        audio.sendto(rtp.build_packet(packet), (dialog.remote_rtp_host, dialog.remote_rtp_port))
        await asyncio.sleep(float(fmt.frame_ms) / 1000)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("ingress", ["extension", "trunk"])
@pytest.mark.parametrize("target", ["3000", "General mailbox", "Taylor", "disabled", "voicemail_only"])
async def test_receptionist_can_only_deposit_in_selected_mailboxes(conversations, mailbox_lab, ingress, target, received_voice, monkeypatch):
    lab = conversations
    assert mailbox_lab.hass is lab.hass
    controls = ["voicemail"] if target == "voicemail_only" else ["status", "transfer", "voicemail"]
    row, key = configure_recipient(lab, personal=target == "Taylor", controls=controls)
    if target == "General mailbox":
        from custom_components.voip_stack.ha.assist.assist_pipeline import AssistConversation

        async def greeting(self, conversation_id, text, turn, *, speak_only=False):
            assert speak_only and text == "May I take a message?"

        monkeypatch.setattr(AssistConversation, "_text_turn", greeting)
        assistant = lab.entry.subentries[lab.public.identity]
        lab.hass.config_entries.async_update_subentry(lab.entry, assistant, data={
            **assistant.data, "advanced_call_context": False, "greeting": "May I take a message?"})
    recording, saved = asyncio.Event(), asyncio.Queue()

    @callback
    def started(event):
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    @callback
    def deposited(event):
        saved.put_nowait(event.data)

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

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, started)
    remove = lab.hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, deposited)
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
        expected = {"voicemail:" + row.subentry_id}
        if "transfer" in controls:
            expected.add(key)
        assert session.routing_permissions.allowed_routes == frozenset(expected)
        conversation = session.control.application.conversation
        context = call_context(conversation.context)
        api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
        assert "Local time" in api.api_prompt
        if target == "General mailbox":
            assert "May I take a message?" in api.api_prompt
        tools = {tool.action: tool for tool in api.tools}

        async def invoke(action, **arguments):
            tool = tools[action]
            return (await tool.async_call(lab.hass, llm.ToolInput(tool.name, arguments), context)).data

        assert set(tools) == set(controls)
        with pytest.raises(Exception):
            tools["voicemail"].parameters({"target": "3000", "call_id": "unrelated"})
        for denied in ("kitchen", "bedroom0", "401", "Wakeup-Caller", "*97", "*98", "*603000",
                       "mailbox+3000", "voicemail+3000", "sip:3000@example.invalid", "+390001"):
            assert await invoke("voicemail", target=denied) == {"error": "destination_not_allowed"}
        if "transfer" in tools:
            for denied in ("*97", "*98", "mailbox+3000", "voicemail+3000"):
                assert await invoke("transfer", destination=denied) == {"error": "destination_not_allowed"}
        assert not recording.is_set() and not any(phone.invites for phone in lab.phones)
        assert not conversation.detached
        if target == "disabled":
            lab.hass.config_entries.async_update_subentry(lab.entry, row, data={
                **row.data, "voicemail": {"enabled": False}})
            assert await invoke("voicemail", target="3000") == {"error": "voicemail_unavailable"}
            assert session.control.application.conversation is conversation and not conversation.detached
            assert not recording.is_set() and not any(phone.invites for phone in lab.phones)
        else:
            if target == "Taylor":
                phone = lab.phones[1]
                phone.auto_answer = False
                attempt = await asyncio.wait_for(invoke("transfer", destination="205"), 4)
                assert attempt == {"status": "not_answered", "resumed": True}
                assert len(phone.invites) == 1 and any(request.method == "CANCEL" for request in phone.requests)
                assert session.control.application.conversation is conversation and not conversation.detached
                assert not recording.is_set()
            choice = "3000" if target == "voicemail_only" else target
            response = await invoke("voicemail", target=choice)
            assert response.get("status") in {"connected", "entered"}, response
            await asyncio.wait_for(recording.wait(), 4)
            assert conversation.detached
            assert session.control.application.policy.skip_greeting is (target == "General mailbox")
            assert not current_call_tools(lab.hass, context.context, telephone_only=True)
            assert await invoke("voicemail", target=choice) == {"error": "call_context_expired"}
            if "transfer" in tools:
                assert await invoke("transfer", destination="205") == {"error": "call_context_expired"}
            assert lab.calls.get_session(call_id) is session and session.routing_origin == origin
            assert session.routing_permissions.external_participant is (ingress == "trunk")
            assert [len(phone.invites) for phone in lab.phones] == [0, int(target == "Taylor")]
            await send_caller_audio(caller, audio)
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
        archive = await get_archive(lab.hass)
        if target != "disabled":
            notice = await asyncio.wait_for(saved.get(), 4)
            assert notice["mailbox_id"] == "bedroom1"
            assert struct.pack("<h", 1670) * 160 in received_voice(archive, notice["message_id"], "bedroom1")
        assert archive.counts("bedroom1") == (int(target != "disabled"), 0)
        assert archive.counts("kitchen") == (0, 0)
        assert saved.empty()
        assert await invoke("voicemail", target="3000") == {"error": "call_context_expired"}
        assert_call_resources_released(lab)
    finally:
        unsubscribe()
        remove()
        await caller.close()
        if ingress == "trunk":
            audio.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_transfer_permission_alone_cannot_deposit_after_no_answer(conversations, mailbox_lab):
    lab = conversations
    assert mailbox_lab.hass is lab.hass
    configure_recipient(lab, personal=True, controls=["status", "transfer"])
    caller, result = await dial(lab, "404")
    try:
        assert result == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        conversation = session.control.application.conversation
        context = call_context(conversation.context)
        api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
        assert "voicemail" not in {tool.action for tool in api.tools}
        transfer = next(tool for tool in api.tools if tool.action == "transfer")
        phone = lab.phones[1]
        phone.auto_answer = False
        result = (await asyncio.wait_for(transfer.async_call(
            lab.hass, llm.ToolInput(transfer.name, {"destination": "205"}), context), 4)).data
        assert result == {"status": "not_answered", "resumed": True}
        assert len(phone.invites) == 1 and any(request.method == "CANCEL" for request in phone.requests)
        for target in ("voicemail+205", "*60205", "mailbox+205"):
            assert (await transfer.async_call(lab.hass, llm.ToolInput(transfer.name, {"destination": target}),
                                             context)).data == {"error": "destination_not_allowed"}
        assert session.control.application.conversation is conversation and not conversation.detached
        assert (await get_archive(lab.hass)).counts("bedroom1") == (0, 0)
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
        assert_call_resources_released(lab)
    finally:
        await caller.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("method", ["native", "llm"])
async def test_internal_assist_deposits_audio_without_ringing_or_playing_a_mailbox(
    conversations, mailbox_lab, received_voice, method, tmp_path, monkeypatch,
):
    from homeassistant.components.conversation.agent_manager import async_converse
    from custom_components.voip_stack.llm import async_get_tools
    from .test_assist_spoken_commands_ha import setup_language

    lab = conversations
    assert mailbox_lab.hass is lab.hass
    configure_recipient(lab, personal=True, controls=[])
    await setup_language(lab.hass, monkeypatch, tmp_path, "unused")
    caller, audio = await lab.caller()
    recording = asyncio.Event()
    saved = asyncio.Queue()

    @callback
    def started(event):
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    @callback
    def deposited(event):
        saved.put_nowait(event.data)

    remove = lab.hass.bus.async_listen(CALL_EVENT, started)
    unsubscribe = lab.hass.bus.async_listen(EVENT_VOICEMAIL_RECEIVED, deposited)
    try:
        result = await caller.invite(target="403", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        context = session.control.application.conversation.context
        if method == "native":
            result = await async_converse(lab.hass, "Mi guardi se Taylor è disponibile per essere chiamato",
                                          None, context, language="it")
            assert "registrato" in result.response.speech["plain"]["speech"]
            assert not any(phone.invites for phone in lab.phones)
            result = await async_converse(lab.hass, "Mi passi la segreteria di Taylor",
                                          None, context, language="it")
            assert "segreteria" in result.response.speech["plain"]["speech"]
        else:
            llm_context = call_context(context)
            api = async_get_tools(lab.hass, llm_context, llm.LLM_API_ASSIST)
            message = next(tool for tool in api.tools if tool.name == "voip_stack__VoipLeaveMessage")
            for invalid in ("mailbox", "mailbox+205", "*98", "voicemail+205"):
                error = (await message.async_call(lab.hass, llm.ToolInput(message.name, {"target": invalid}), llm_context)).data
                assert error.get("error")
            result = (await message.async_call(lab.hass, llm.ToolInput(message.name, {"target": "205"}), llm_context)).data
            assert result["status"] in {"connected", "entered"}
        await asyncio.wait_for(recording.wait(), 4)
        assert not any(phone.invites for phone in lab.phones)
        await send_caller_audio(caller, audio)
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
        entry = await asyncio.wait_for(saved.get(), 4)
        assert entry["mailbox_id"] == "bedroom1"
        archive = await get_archive(lab.hass)
        assert struct.pack("<h", 1670) * 160 in received_voice(archive, entry["message_id"], "bedroom1")
        assert archive.counts("bedroom1") == (1, 0)
        assert_call_resources_released(lab)
    finally:
        remove()
        unsubscribe()
        await caller.close()
