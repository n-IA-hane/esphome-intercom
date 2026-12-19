"""A completed keypad choice, not its first digit, selects the native IVR route."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack.ha.automation import automation_call
from custom_components.voip_stack import trigger
from custom_components.voip_stack.ha.configuration.const import DOMAIN, SIP_DTMF_EVENT
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.drivers.sip.sip_client import SipDatagramQueueProtocol

from .sip_peer_sockets import bind_media_pair
from .test_automation_originate_ha import assert_call_resources_released, lab as lab, tts_fixture
from .test_peer_trunk_ingress_ha import bind_peer, peer_client

pytestmark = pytest.mark.ha


async def _until(predicate, *, timeout=3):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.005)


def _branch(name, *actions):
    # This response variable observes the result only. Both menu selection and
    # collected forwarding use the production native condition/action binding.
    return [{"event": "ivr_pause_routing_result", "event_data": {
        "branch": name, "result": "{{ selection }}"}}, *actions]


@asynccontextmanager
async def _menu_call(lab, *, extension="222", timeout=3, gap=.35, reject_branch=False, prompt=None):
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.ha.configuration.phone_config import (
        phone_subentry_by_endpoint_id,
        sync_registry_from_entry,
    )

    entry = lab.hass.config_entries.async_entries(DOMAIN)[0]
    for endpoint_id, name, number in (("bedroom0", "Kitchen", "100"),
                                      ("bedroom1", "Study", extension)):
        phone = phone_subentry_by_endpoint_id(entry, endpoint_id)
        assert phone is not None
        lab.hass.config_entries.async_update_subentry(entry, phone,
            data={**phone.data, "name": name, "extension": number})
    sync_registry_from_entry(lab.hass, entry)
    registrar = _integration_services(lab.hass).get("registrar")
    applications = [row for row in lab.roster
                    if row.metadata.get("virtual_endpoint") == "automation"]
    lab.roster[:] = [*compose_directory_entries(lab.hass, [], registrar.registered_roster_entries()),
                    *applications]
    lab.runtime.directory.replace(lab.roster)
    # An independently authenticated incoming PBX peer leaves both local
    # destination phones available and exercises the normal trunk IVR ingress.
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"]["trunk_inbound_default_target"] = "Wakeup-Caller"

    actions = [
        {"action": "voip_stack.wait_for_dtmf", "response_variable": "selection", "data": {
            "timeout": timeout, "inter_digit_timeout": gap,
            "max_digits": 32, "terminator": "", **(prompt or {})}},
        {"choose": [
            {"conditions": [{"condition": "voip_stack.is_dtmf_result", "options": {
                "status": "completed", "digits": "1"}}],
             "sequence": _branch("kitchen", {"action": "voip_stack.forward", "data": {
                 "destination": "Kitchen", "on_failure": "terminate"}})},
            {"conditions": [{"condition": "voip_stack.is_dtmf_result", "options": {
                "status": "completed", "digits": ""}}],
             "sequence": _branch("no_input", {"action": "voip_stack.hangup"})},
        ], "default": _branch("extension", {"action": "voip_stack.forward", "data": {
            "use_collected_digits": True, "on_failure": "terminate"}})},
    ]
    if reject_branch:
        # The digit matches but a second condition blocks the route.
        actions[1]["choose"][0]["conditions"].append({"condition": "template", "value_template": "{{ false }}"})
        actions[1]["default"] = _branch("fallback", {"action": "voip_stack.forward", "data": {
            "destination": "Study", "on_failure": "terminate"}})
    actions = await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(actions))
    script = Script(lab.hass, actions, "Pause completes the IVR choice", DOMAIN)
    runs, outcomes, received_digits = [], [], []

    def run_action(variables, _description, context):
        task = lab.hass.async_create_task(script.async_run(variables, context=context))
        runs.append(task)
        return task

    subject = trigger.VoipCallTrigger(lab.hass, TriggerConfig(
        "voip_stack.call_received", options={"destination": "Wakeup-Caller", "ingress": "trunk"}))
    detach_trigger = await subject.async_attach_runner(run_action)
    detach_result = lab.hass.bus.async_listen("ivr_pause_routing_result",
        lambda event: outcomes.append(dict(event.data)))
    caller = peer_client("UDP")
    rtp_socket, rtcp_socket = bind_media_pair()
    caller.local_rtp_port = rtp_socket.getsockname()[1]
    caller.audio_rtp_socket = rtp_socket
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]

    def record_digit(event):
        if event.data.get("call_id") == caller.dialog_ids.call_id:
            received_digits.append(event.data["digit"])

    detach_digits = lab.hass.bus.async_listen(SIP_DTMF_EVENT, record_digit)
    previous_listeners = lab.hass.bus.async_listeners().get(SIP_DTMF_EVENT, 0)
    try:
        progress = await caller.invite(target="450", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if progress == "ringing":
            progress = await caller.wait_for_final(timeout=3)
        assert progress == "in_call", (progress, caller.last_sip_status_code)
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert session is not None and session.owner == "automation"
        application = automation_call.automation_call(lab.hass, session.call_id)
        assert application is not None
        await _until(lambda: session.dtmf_input.active is not None
            and session.dtmf_input.active.current)
        acquisition = session.dtmf_input.active
        assert acquisition.application is application
        assert lab.hass.bus.async_listeners().get(SIP_DTMF_EVENT, 0) == previous_listeners
        yield SimpleNamespace(caller=caller, session=session, token=session.token,
            runs=runs, outcomes=outcomes, received_digits=received_digits,
            acquisition=acquisition, previous_listeners=previous_listeners)
    finally:
        detach_trigger()
        detach_result()
        detach_digits()
        for task in runs:
            if not task.done():
                task.cancel()
        await asyncio.gather(*runs, return_exceptions=True)
        for session in tuple(lab.calls.sessions.values()):
            barrier = lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
            if barrier is not None:
                await barrier
        await caller.close()
        rtp_socket.close()
        rtcp_socket.close()


async def _send_complete_choice(lab, menu, digits, *, interval):
    for index, digit in enumerate(digits, 1):
        assert await menu.caller.send_dtmf_info(digit)
        await _until(lambda: len(menu.received_digits) == index)
        assert menu.received_digits == list(digits[:index])
        assert not menu.outcomes and not any(phone.invites for phone in lab.phones), (
            "A partial choice must not select a menu branch or dial a destination")
        if index < len(digits):
            await asyncio.sleep(interval)
            assert not menu.outcomes and not any(phone.invites for phone in lab.phones), (
                "Every new digit must renew the pause before selection")


async def _assert_destination(lab, menu, *, digits, index):
    await _until(lambda: bool(menu.outcomes))
    assert menu.outcomes == [{"branch": "kitchen" if digits == "1" else "extension",
                              "result": {"status": "timeout", "digits": digits}}]
    await asyncio.wait_for(lab.phones[index].answered.wait(), 3)
    await asyncio.gather(*menu.runs)
    forwarding = lab.calls.task_for(menu.session.call_id, "forward")
    if forwarding is not None:
        await asyncio.wait_for(asyncio.shield(forwarding), 3)
    assert len(menu.runs) == 1
    assert len(lab.phones[index].invites) == 1
    address = lab.phones[index].transport.get_extra_info("sockname")
    assert lab.phones[index].invites[0].uri == f"sip:bedroom{index}@{address[0]}:{address[1]}"
    assert not lab.phones[1 - index].invites
    assert lab.calls.get_session(menu.session.call_id) is menu.session
    assert menu.session.token == menu.token and menu.session.live
    assert not menu.acquisition.current and menu.session.dtmf_input.active is None
    assert lab.hass.bus.async_listeners().get(SIP_DTMF_EVENT, 0) == menu.previous_listeners
    await menu.caller.terminate()
    await asyncio.wait_for(menu.session.terminated.wait(), 3)
    assert_call_resources_released(lab)


async def test_key_during_prompt_routes_the_complete_choice_on_the_same_trunk_call(lab, monkeypatch):
    speech = tts_fixture(monkeypatch, lab, block=True)
    async with _menu_call(lab, prompt={"message": "Wake up", "tts_entity_id": "tts.test"}) as menu:
        await asyncio.wait_for(speech.started.wait(), 1)
        await _send_complete_choice(lab, menu, "222", interval=.1)
        assert speech.cancelled.is_set() and len(speech.calls) == 1
        await _assert_destination(lab, menu, digits="222", index=1)


@pytest.mark.parametrize("digits", ["1", "222", "111"])
async def test_native_menu_waits_for_pause_before_exact_choice_or_complete_extension(lab, digits):
    """No end key: 1 selects Kitchen, while 222 and the prefix 111 dial intact."""
    async with _menu_call(lab, extension=digits if digits != "1" else "222") as menu:
        # Two gaps total .4 s, longer than the initial .35 s deadline. A
        # non-renewed timer would consume 11 or 22 before the third digit.
        await _send_complete_choice(lab, menu, digits, interval=.2)
        await asyncio.sleep(.1)
        assert not menu.outcomes and not any(phone.invites for phone in lab.phones)
        await _assert_destination(lab, menu, digits=digits, index=0 if digits == "1" else 1)


async def test_original_total_timeout_completes_the_full_prefix_without_waiting_for_a_long_gap(lab):
    """Continued typing renews the digit gap, but never extends the total wait."""
    async with _menu_call(lab, extension="111", timeout=.65, gap=2) as menu:
        await _send_complete_choice(lab, menu, "111", interval=.12)
        # The renewed inter-digit timer cannot expire within this window.
        # Only the original total timeout can complete this native action.
        await _until(lambda: bool(menu.outcomes), timeout=1)
        await _assert_destination(lab, menu, digits="111", index=1)


async def test_no_input_takes_the_completed_empty_branch_without_forwarding(lab):
    async with _menu_call(lab, timeout=.6, gap=.2) as menu:
        await _until(lambda: bool(menu.outcomes))
        assert menu.outcomes == [{"branch": "no_input", "result": {"status": "timeout", "digits": ""}}]
        await asyncio.wait_for(menu.session.terminated.wait(), 3)
        await asyncio.gather(*menu.runs)
        assert not menu.received_digits
        assert not any(phone.invites for phone in lab.phones)
        assert not menu.acquisition.current and menu.session.dtmf_input.active is None
        assert lab.hass.bus.async_listeners().get(SIP_DTMF_EVENT, 0) == menu.previous_listeners
        assert_call_resources_released(lab)


@pytest.mark.parametrize("sensitive", [False, True])
async def test_info_follows_accepted_menu_choice_without_wire_or_private_details(lab, caplog, sensitive):
    import logging

    entry = lab.hass.config_entries.async_entries(DOMAIN)[0]
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "show_sensitive_data": sensitive})
    with caplog.at_level(logging.INFO):
        async with _menu_call(lab) as menu:
            await _send_complete_choice(lab, menu, "1", interval=.1)
            await _assert_destination(lab, menu, digits="1", index=0)
    lines = [r.getMessage() for r in caplog.records if r.name == "voip_stack"
             and r.getMessage().startswith("[001]")]
    digit = ' pressed "1"' if sensitive else ""
    assert lines[:5] == [
        '[001] Incoming: 101 -> Trunk "remote" (450) -> IVR "Wakeup-Caller"',
        '[001] Waiting for DTMF: 101',
        f'[001] DTMF: 101{digit} -> Kitchen',
        '[001] Ringing: 101 -> Kitchen',
        '[001] Connected: 101 <-> Kitchen',
    ]
    assert len([line for line in lines if "Ended:" in line]) == 1
    assert all("call_id=" not in line and "Timeout" not in line for line in lines)


async def test_failed_choose_condition_keeps_default_route_separate_from_digit(lab, caplog):
    import logging

    with caplog.at_level(logging.INFO):
        async with _menu_call(lab, reject_branch=True) as menu:
            await _send_complete_choice(lab, menu, "1", interval=.1)
            await asyncio.wait_for(lab.phones[1].answered.wait(), 3)
            assert menu.outcomes[0]["branch"] == "fallback"
            await menu.caller.terminate()
            await asyncio.wait_for(menu.session.terminated.wait(), 3)
    assert "[001] DTMF received: 101" in caplog.messages
    assert "[001] Forwarding: 101 -> Study" in caplog.messages
    assert "[001] DTMF: 101 -> Study" not in caplog.messages


async def test_keypad_extension_is_named_instead_of_copying_input_to_activity(lab, caplog):
    import logging

    with caplog.at_level(logging.INFO):
        async with _menu_call(lab) as menu:
            await _send_complete_choice(lab, menu, "222", interval=.2)
            await _assert_destination(lab, menu, digits="222", index=1)
    assert "[001] DTMF: 101 -> Study" in caplog.messages
    assert "[001] DTMF: 101 -> 222" not in caplog.messages
