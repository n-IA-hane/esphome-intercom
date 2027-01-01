"""Automation callers can branch on the final destination's actual answer."""

import asyncio
from functools import partial
import re
import socket
from types import SimpleNamespace

import pytest
from homeassistant.const import MATCH_ALL
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script, async_validate_actions_config

from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.drivers.sip import trunk_media
from custom_components.voip_stack.ha.composition.routing.call_forwarder import bind_forward_admission
from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
from custom_components.voip_stack.ha.runtime.entry import sip_trunk
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

from .native_document_test_inputs import register_documents
from .test_automation_destinations_ha import finish, speak
from .test_automation_originate_ha import assert_call_resources_released, dial, lab as lab, register_shared_phone, tts_fixture
from .test_contact_book_directory_ha import book_lab as book_lab
from .test_media_stun import _Server, _response
from .test_mobile_forwarding_ha import link
from .test_trunk_calls_ha import trunks as trunks
from .test_trunk_local_port_wire_ha import provider as provider
from .test_voicemail_ha import mailbox_lab as mailbox_lab, record_message as record_message

pytestmark = pytest.mark.ha


@pytest.mark.parametrize(("code", "status"), [(480, "unreachable"), (486, "busy"), (603, "declined")])
async def test_received_final_status_is_optional_data(lab, monkeypatch, code, status):
    phone = lab.phones[0]

    def reject():
        phone.transport.sendto(sip.build_uas_response(
            phone.last_request, code, "Do not copy peer diagnostics"), phone.remote)

    monkeypatch.setattr(phone, "answer", reject)
    with pytest.raises(ServiceValidationError):
        await dial(lab, Context())
    assert_call_resources_released(lab)
    result = await dial(lab, Context(), return_result=True)
    assert result["status"] == status
    assert result["reason"] == {480: "unavailable", 486: "busy", 603: "declined"}[code]
    assert result["sip_status"] == code
    assert result["call_id"] == phone.invites[-1].header("Call-ID")
    assert result["generation"] > 0
    assert result["answered_by"] == result["answer_type"] == ""
    assert "diagnostics" not in str(result)
    assert_call_resources_released(lab)


async def test_result_after_ringing_timeout_and_late_answer(lab):
    phone = lab.phones[0]
    phone.auto_answer = False
    phone.answer_on_cancel = True
    result = await asyncio.wait_for(dial(lab, Context(), return_result=True), 5)
    assert result["status"] == "no_answer"
    assert result["answered_by"] == ""
    assert not result.get("sip_status")
    assert phone.bye.is_set()
    assert_call_resources_released(lab)


async def test_no_sip_progress_is_unreachable(lab, monkeypatch):
    from custom_components.voip_stack.drivers.sip import sip_client_invite
    from custom_components.voip_stack.ha.composition import automation_dial

    phone = lab.phones[0]
    phone.auto_answer = False
    monkeypatch.setattr(phone, "respond", lambda *_: None)
    # Keep the transaction alive past the response deadline to drain late answers.
    monkeypatch.setattr(sip_client_invite, "SIP_TIMER_B", 0.5)
    monkeypatch.setattr(automation_dial, "async_dial_outbound_leg",
                        partial(automation_dial.async_dial_outbound_leg, invite_timeout=0.25))
    result = await asyncio.wait_for(dial(lab, Context(), return_result=True), 5)
    assert phone.invites
    assert result["status"] == "unreachable"
    assert result["reason"] == "transport_unreachable"
    assert "sip_status" not in result
    assert_call_resources_released(lab)


async def test_no_active_phone_does_not_claim_a_session(lab):
    await register_shared_phone(lab, 0, network=True, expires=0)
    recompute_account_availability(lab.hass)
    assert lab.runtime.endpoints.require("bedroom0").availability == "offline"
    assert not lab.runtime.browser_documents.counts
    result = await dial(lab, Context(), return_result=True)
    assert result["status"] == "unreachable"
    assert "call_id" not in result and "generation" not in result
    assert result["answered_by"] == ""
    assert not result.get("sip_status")
    assert not lab.phones[0].invites
    assert_call_resources_released(lab)


async def test_ha_script_uses_failed_response_to_try_another_phone(lab):
    lab.phones[0].final_status = 486
    data = {"source_automation": "Wakeup-Caller", "return_result": True}
    sequence = [
        {"action": "voip_stack.call", "data": {**data, "destination": "bedroom0"},
            "response_variable": "first"},
        {"if": "{{ first.status == 'busy' and first.sip_status == 486 }}", "then": [
            {"action": "voip_stack.call", "data": {**data, "destination": "bedroom1"},
                "response_variable": "second"},
            {"condition": "template", "value_template":
                "{{ second.status == 'answered' and second.answered_by == 'bedroom1' }}"},
            {"action": "voip_stack.hangup", "data": {
                "call_id": "{{ second.call_id }}", "expected_generation": "{{ second.generation }}"}},
        ]},
    ]
    config = await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(sequence))
    await Script(lab.hass, config, "Try next phone", "automation").async_run(context=Context())
    await lab.hass.async_block_till_done()
    assert all(len(phone.invites) == 1 for phone in lab.phones)
    assert lab.phones[1].bye.is_set()
    assert_call_resources_released(lab)


@pytest.mark.parametrize("options", [{}, {"return_result": False}])
async def test_current_answer_preserves_control_and_default_shape(lab, options):
    context = Context()
    ordinary = await dial(lab, context, **options)
    assert set(ordinary) == {"call_id", "generation"}
    await finish(lab, context, ordinary)
    context = Context()
    result = await dial(lab, context, return_result=True)
    assert (result["status"], result["answer_type"], result["answered_by"]) == (
        "answered", "extension", "bedroom0")
    assert result["reason"] == "" and "sip_status" not in result
    assert result["generation"] == lab.calls.get_session(result["call_id"]).generation
    competing = await dial(lab, Context(), return_result=True)
    assert competing["status"] == "busy"
    assert "call_id" not in competing and "generation" not in competing
    await finish(lab, context, result)


async def test_result_reports_the_group_member_who_answered(lab):
    lab.roster.append(RosterEntry("Team", name="Team", metadata={"group_type": "ring",
        "members": ["bedroom0", "bedroom1"], "ring_policy": {"step_timeout": 2}}))
    lab.runtime.directory.replace(lab.roster)
    lab.phones[0].auto_answer = False
    context = Context()
    result = await dial(lab, context, destination="Team", return_result=True)
    assert (result["status"], result["answer_type"], result["answered_by"]) == (
        "answered", "extension", "bedroom1")
    await finish(lab, context, result)


@pytest.mark.parametrize("target", ["voicemail.kitchen", "bedroom0"])
async def test_voicemail_is_only_identified_when_the_pbx_owns_the_mailbox(mailbox_lab, target):
    context = Context()
    mailbox_lab.runtime.endpoints.update("bedroom0", availability="offline", policy=PhonePolicy.from_data({
        "unavailable": {"kind": "voicemail", "target": "kitchen"},
    }))
    result = await dial(mailbox_lab, context, destination=target, return_result=True)
    assert (result["status"], result["answer_type"], result["answered_by"]) == (
        "answered", "voicemail", "Kitchen")
    await finish(mailbox_lab, context, result)


@pytest.mark.parametrize("with_browser", [False, True])
async def test_unanswered_announcement_deposits_speech_in_the_same_accounts_mailbox(
        mailbox_lab, monkeypatch, received_voice, hass_admin_user, with_browser):
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from custom_components.voip_stack.ha.media.mailbox import get_archive

    lab = mailbox_lab
    entry = config_entry(lab.hass)
    owner = phone_subentry_by_endpoint_id(entry, "bedroom0")
    lab.hass.config_entries.async_update_subentry(entry, owner, data={
        **owner.data, "voicemail": {"enabled": True, "max_seconds": 10},
    })
    if with_browser:
        source = next(row for row in lab.roster if row.id == "Wakeup-Caller")
        await register_documents(lab, (lab.runtime.endpoints.require("bedroom0"),),
                                 hass_admin_user, ("desk-document",))
        lab.roster.append(source)
        lab.runtime.directory.replace(lab.roster)
    lab.runtime.endpoints.update("bedroom0", policy=PhonePolicy.from_data({
        "no_answer": {"kind": "voicemail", "target": "bedroom0"}, "ringing_timeout": 1,
    }))
    phone = lab.phones[0]
    phone.auto_answer = False
    context = Context()
    stream = tts_fixture(monkeypatch, lab)
    result = await asyncio.wait_for(dial(lab, context, return_result=True), 5)
    assert (result["status"], result["answer_type"], result["answered_by"]) == (
        "answered", "voicemail", "bedroom0")
    if not with_browser:
        assert result["call_id"] == phone.invites[0].header("Call-ID")
    assert result["generation"] == lab.calls.get_session(result["call_id"]).generation
    assert any(request.method == "CANCEL" for request in phone.requests)
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    assert not lab.runtime.endpoints.require("bedroom0").active_call_id
    await speak(lab, context, result)
    await finish(lab, context, result)
    archive = await get_archive(lab.hass)
    message, = archive.list("bedroom0")
    assert stream.pcm in received_voice(archive, message["id"], "bedroom0")
    assert phone.audio.empty()


async def test_trunk_answer_does_not_claim_a_person_picked_up(trunks):
    context = Context()
    result = await dial(trunks, context, destination="External", trunk_id="work", return_result=True)
    assert (result["status"], result["answer_type"]) == ("answered", "trunk")
    assert result["answered_by"] == ""
    assert "12345" not in str(result)
    await finish(trunks, context, result)


async def test_unavailable_selected_trunk_cannot_fall_back_to_another_line(trunks):
    await sip_trunk(trunks.hass, "work").stop()
    assert sip_trunk(trunks.hass, "home").ready
    result = await dial(trunks, Context(), destination="External", trunk_id="work", return_result=True)
    assert result["status"] == "unreachable"
    assert "sip_status" not in result
    assert not any(phone.invites for phone in trunks.phones)
    assert_call_resources_released(trunks)


async def test_external_group_winner_is_not_a_local_account(trunks):
    trunks.roster.append(RosterEntry("Team", name="Team", metadata={"group_type": "ring",
        "members": ["bedroom1", "External"], "ring_policy": {"step_timeout": 2}}))
    trunks.runtime.directory.replace(trunks.roster)
    trunks.phones[1].auto_answer = False
    context = Context()
    result = await dial(trunks, context, destination="Team", return_result=True)
    try:
        assert sip.parse_sip_uri(trunks.phones[0].invites[-1].uri).user == "12345"
        assert (result["status"], result["answer_type"], result["answered_by"]) == (
            "answered", "trunk", "")
    finally:
        await finish(trunks, context, result)


@pytest.mark.parametrize("slot", ["always", "unavailable", "no_answer"])
@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_mobile_diversion_omits_the_private_number(trunks, book_lab, slot):
    lab = book_lab
    _, person = link(lab)
    # A linked mobile is a literal number, even when a local alias matches it.
    host, port = lab.phones[1].transport.get_extra_info("sockname")
    lab.roster.append(RosterEntry("+393331234567", sip_uri=f"sip:alias@{host}:{port}"))
    lab.runtime.directory.replace(lab.roster)
    lab.runtime.forwarding = bind_forward_admission(SimpleNamespace(
        hass=lab.hass, config=lab.runtime.transport_config, local_ip="127.0.0.1",
    ), lab.calls)
    lab.runtime.endpoints.update("bedroom1", availability="offline" if slot == "unavailable" else "available",
        policy=PhonePolicy.from_data({
            slot: {"kind": "mobile", "target": person.numbers[1].number_id}, "ringing_timeout": 1,
        }))
    lab.phones[1].auto_answer = False
    context = Context()
    published = []
    lab.hass.bus.async_listen(MATCH_ALL, lambda event: published.append((event.event_type, repr(event.data))))
    result = await asyncio.wait_for(dial(lab, context, destination="bedroom1", return_result=True), 6)
    assert (result["status"], result["answer_type"]) == ("answered", "mobile")
    assert result["answered_by"] == ""
    assert "3331234567" not in str(result)
    await lab.hass.async_block_till_done()
    assert lab.calls.get_session(result["call_id"]).callee == "Sample"
    assert not [name for name, data in published if "3331234567" in data]
    assert len(lab.phones[1].invites) == int(slot == "no_answer")
    assert sip.parse_sip_uri(lab.phones[0].invites[-1].uri).user == "+393331234567"
    await finish(lab, context, result)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("condition", "rule", "explicit"), [
    ("offline", "unavailable", False), ("dnd", "busy", False),
    ("ringing", "no_answer", True), (486, "busy", False), (480, "unavailable", True),
])
async def test_mobile_announcement_uses_the_selected_line_and_its_stun_socket(
        trunks, book_lab, provider, monkeypatch, condition, rule, explicit):
    lab = book_lab
    _, person = link(lab, "bedroom0")
    lab.runtime.endpoints.update("bedroom0", availability="offline" if condition == "offline" else "available",
        dnd=condition == "dnd", policy=PhonePolicy.from_data({
            rule: {"kind": "mobile", "target": person.numbers[1].number_id},
            "ringing_timeout": 1, "outbound_trunk_id": "home" if explicit else "work",
        }))
    phone = lab.phones[0]
    phone.auto_answer = isinstance(condition, int)
    if phone.auto_answer:
        def reject():
            phone.transport.sendto(sip.build_uas_response(
                phone.last_request, condition, "Peer diagnostic"), phone.remote)
        monkeypatch.setattr(phone, "answer", reject)
    context = Context()
    tts_fixture(monkeypatch, lab)
    mappings = {}

    def reply(server, data, source):
        mapped = mappings.setdefault(source[1], 18011 + 12 * len(mappings))
        server.transport.sendto(_response(data, port=mapped), source)

    stun = _Server(reply)
    transport, _ = await lab.hass.loop.create_datagram_endpoint(lambda: stun, local_addr=("127.0.0.1", 0))
    try:
        monkeypatch.setattr(trunk_media, "needs_media_discovery", lambda host: True)
        work = sip_trunk(lab.hass, "work")
        for line in (work, sip_trunk(lab.hass, "home")):
            monkeypatch.setattr(line, "media_stun_urls", lambda: (stun.uri,))
        options = {"trunk_id": "work"} if explicit else {}
        result = await asyncio.wait_for(dial(lab, context, return_result=True, **options), 5)
        assert (result["status"], result["answer_type"]) == ("answered", "mobile")
        invite, = provider.invites
        assert provider.remote[1] == work.config.fixed_sip_port
        assert sip.parse_sip_uri(invite.uri).user == "+393331234567"
        assert len(phone.invites) == int(condition not in ("offline", "dnd"))
        await speak(lab, context, result)
        await finish(lab, context, result)
        history = lab.calls.event_context(result["call_id"]).route_history
        if phone.invites:
            assert history[0]["reason"] == rule and history[1]["destination"] == "mobile"
        assert "3331234567" not in repr(history)
        assert phone.audio.empty() and provider.bye.is_set()
        offered = int(re.search(rb"m=audio (\d+)", invite.body)[1])
        voiced = bytearray()
        async with asyncio.timeout(2):
            while len(voiced) < 1920:
                raw, sender = await lab.hass.loop.sock_recvfrom(provider.rtp_socket, 4096)
                assert mappings[sender[1]] == offered
                payload = rtp.parse_packet(raw).payload
                if any(payload):
                    voiced.extend(payload)
        assert voiced == b"\x01\x80" * 960
        for port in (sender[1], sender[1] + 1):
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as released:
                released.bind(("0.0.0.0", port))
    finally:
        transport.close()


@pytest.mark.parametrize("final", [None, 486, 603])
async def test_trunk_failure_carries_its_own_status(trunks, final):
    phone = trunks.phones[1]
    phone.auto_answer = final is not None
    if final:
        phone.final_status = final
    result = await asyncio.wait_for(dial(trunks, Context(), destination="External",
        answer_timeout=0.25, trunk_id="work", return_result=True), 4)
    assert result["status"] == {None: "no_answer", 486: "busy", 603: "declined"}[final]
    assert result.get("sip_status") == final
    assert result["answered_by"] == result["answer_type"] == ""
    assert_call_resources_released(trunks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("offline", [True, False])
async def test_external_diversion_respects_the_account_limit_and_number_exception(trunks, provider, offline):
    from custom_components.voip_stack.pbx.plan.trunk_policy import (
        EXTERNAL_CALL_ALLOWED_NUMBERS, EXTERNAL_CALL_BLOCKED_ENDPOINTS,
    )

    lab = trunks
    lab.phones[0].final_status = 486
    rule = "unavailable" if offline else "busy"
    lab.runtime.endpoints.update("bedroom0", availability="offline" if offline else "available",
        policy=PhonePolicy.from_data({rule: {"kind": "contact", "target": "External"}}))
    lab.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = ["bedroom0"]
    result = await dial(lab, Context(), return_result=True)
    assert result["reason"] == "forbidden" and not provider.invites
    assert_call_resources_released(lab)

    lab.runtime.transport_config[EXTERNAL_CALL_ALLOWED_NUMBERS] = {"bedroom0": ["12345"]}
    context = Context()
    result = await dial(lab, context, return_result=True)
    assert result["status"] == "answered"
    invite, = provider.invites
    assert sip.parse_sip_uri(invite.uri).user == "12345"
    await finish(lab, context, result)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_unanswered_mobile_fallback_is_not_an_answer(trunks, book_lab):
    lab = book_lab
    _, person = link(lab)
    lab.runtime.forwarding = bind_forward_admission(SimpleNamespace(
        hass=lab.hass, config=lab.runtime.transport_config, local_ip="127.0.0.1",
    ), lab.calls)
    lab.runtime.endpoints.update("bedroom1", policy=PhonePolicy.from_data({
        "unavailable": {"kind": "mobile", "target": person.numbers[1].number_id},
    }), availability="offline")
    lab.phones[0].auto_answer = False
    result = await asyncio.wait_for(dial(lab, Context(), destination="bedroom1",
        answer_timeout=0.25, return_result=True), 4)
    assert result["status"] == "no_answer"
    assert result["answered_by"] == ""
    assert "3331234567" not in str(result)
    assert_call_resources_released(lab)


async def test_result_option_rejects_configuration_errors_and_other_callers(lab, hass_admin_user):
    user = await lab.hass.auth.async_create_user("Caller", group_ids=[GROUP_ID_USER])
    assert not user.is_admin
    with pytest.raises(Unauthorized):
        await dial(lab, Context(user_id=user.id), return_result=True)
    with pytest.raises(ServiceValidationError):
        await dial(lab, Context(), return_result=True, source_automation="missing")
    with pytest.raises(ServiceValidationError):
        await dial(lab, Context(), return_result=True, send_video=True)
    with pytest.raises(ServiceValidationError):
        await dial(lab, Context(), return_result=True, trunk_id="missing")
    with pytest.raises(ServiceValidationError) as error:
        await lab.hass.services.async_call("voip_stack", "call", {
            "device_id": "device-bedroom0", "destination": "bedroom1", "return_result": True,
        }, blocking=True, return_response=True)
    assert error.value.translation_key == "call_result_requires_automation"
    assert not any(phone.invites for phone in lab.phones)
    assert_call_resources_released(lab)


async def incoming_call(lab, target="bedroom1", hops=1, *, record_message=None):
    import socket
    from custom_components.voip_stack.ha.configuration.const import SIP_CALL_ENDED_EVENT
    from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
    from .test_peer_trunk_ingress_ha import bind_peer, peer_client

    bind_peer(lab)
    caller = peer_client("UDP", caller="5550100")
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    ended = []
    off = lab.hass.bus.async_listen(SIP_CALL_ENDED_EVENT, ended.append)
    audio = None
    try:
        if record_message:
            audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            audio.bind(("127.0.0.7", 0))
            caller.local_rtp_port = audio.getsockname()[1]
        state = await caller.invite(target=target, remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4)
        if state == "ringing":
            state = await caller.wait_for_final(timeout=4)
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        if state == "in_call":
            if record_message:
                await record_message(caller, audio)
            await caller.terminate()
        if session is not None:
            await asyncio.wait_for(session.terminated.wait(), 4)
            assert session.event_context.route_hops == hops
        await lab.hass.async_block_till_done()
        event, = [e.data for e in ended if e.data["call_id"] == call_id]
        assert_call_resources_released(lab)
        return state, event["route_history"]
    finally:
        off()
        if audio:
            audio.close()
        if caller.dialog is not None:
            await caller.terminate()
        await caller.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_incoming_voicemail_diversion_keeps_the_unanswered_phone(trunks, mailbox_lab, monkeypatch):
    lab = mailbox_lab
    tts_fixture(monkeypatch, lab)
    lab.phones[1].auto_answer = False
    lab.runtime.endpoints.update("bedroom1", policy=PhonePolicy.from_data({
        "no_answer": {"kind": "voicemail", "target": "kitchen"}, "ringing_timeout": 1,
    }))
    state, history = await incoming_call(lab)
    assert state == "in_call"
    assert len(lab.phones[1].invites) == 1
    assert history == [
        {"action": "attempt", "source": "phone", "destination": "bedroom1", "reason": "no_answer"},
        {"action": "forward", "source": "automation", "destination": "voicemail.kitchen"},
    ]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("mailbox", "options"), [
    ("kitchen", {"on_failure": "resume"}), ("kitchen", {"on_failure": "terminate"}),
    ("bedroom1", {}), ("bedroom1", {"on_failure": "resume"}), ("bedroom1", {"on_failure": "terminate"}),
    ("bedroom1", {"ringing_timeout": 1}), ("bedroom1", {"on_failure": "resume", "ringing_timeout": 1}),
])
async def test_automation_forward_reaches_the_mailbox_of_an_unanswered_phone(
    trunks, mailbox_lab, monkeypatch, mailbox, options, record_message, received_voice,
):
    """The retained automation is restored before the account's no-answer rule runs."""
    import struct
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from custom_components.voip_stack.ha.media.mailbox import get_archive
    from .test_native_route_precedence_ha import attach

    lab = mailbox_lab
    tts_fixture(monkeypatch, lab)
    lab.phones[1].auto_answer = False
    entry = config_entry(lab.hass)
    owner = phone_subentry_by_endpoint_id(entry, "bedroom1")
    lab.hass.config_entries.async_update_subentry(entry, owner, data={
        **owner.data, "voicemail": {"enabled": True, "max_seconds": 10},
    })
    archive = await get_archive(lab.hass)
    lab.runtime.endpoints.update("bedroom1", policy=PhonePolicy.from_data({
        "no_answer": {"kind": "voicemail", "target": mailbox}, "ringing_timeout": 1,
    }))
    lab.roster.append(RosterEntry("On call", extension="999", metadata={
        "virtual_endpoint": "automation", "automation_timeout": 10}))
    lab.runtime.directory.replace(lab.roster)
    run = await attach(lab, {"destination": "On call"}, [{"action": "voip_stack.forward", "data": {
        "destination": "bedroom1", **options}}], trigger_name="voip_stack.call_received")
    try:
        state, history = await incoming_call(lab, "999", hops=2, record_message=record_message)
        assert state == "in_call"
        assert len(lab.phones[1].invites) == 1
        assert [row["destination"] for row in history if row["action"] == "forward"][-1] == f"voicemail.{mailbox}"
        assert {"action": "attempt", "source": "phone", "destination": "bedroom1", "reason": "no_answer"} in history
        message, = archive.list(mailbox)
        assert struct.pack("<h", 1540) * 160 in received_voice(archive, message["id"], mailbox)
        assert not archive.list("kitchen" if mailbox == "bedroom1" else "bedroom1")
    finally:
        run.detach()


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("code", "reason", "mobile"), [
    (None, "no_answer", 200), (486, "busy", 200), (480, "unavailable", 200), (486, "busy", 603),
])
async def test_incoming_mobile_diversion_keeps_the_failed_attempt_private(
        trunks, book_lab, monkeypatch, code, reason, mobile):
    lab = book_lab
    _, person = link(lab)
    lab.phones[0].final_status = mobile
    target = lab.phones[1]
    target.auto_answer = code is not None
    if code:
        def reject():
            target.transport.sendto(sip.build_uas_response(
                target.last_request, code, "Peer diagnostic"), target.remote)
        monkeypatch.setattr(target, "answer", reject)
    lab.runtime.endpoints.update("bedroom1", policy=PhonePolicy.from_data({
        reason: {"kind": "mobile", "target": person.numbers[1].number_id}, "ringing_timeout": 1,
    }))
    state, history = await incoming_call(lab)
    assert state == ("in_call" if mobile == 200 else "declined")
    assert len(target.invites) == 1
    assert sip.parse_sip_uri(lab.phones[0].invites[-1].uri).user == "+393331234567"
    assert "3331234567" not in str(history)
    expected = [
        {"action": "attempt", "source": "phone", "destination": "bedroom1", "reason": reason},
        {"action": "forward", "source": "automation", "destination": "mobile"},
    ]
    if mobile == 603:
        expected.append({"action": "attempt", "source": "phone", "destination": "mobile", "reason": "declined"})
    assert history == expected
