"""Native HA, SIP and RTP checks for queue gates, levels and prompts."""

import asyncio
from dataclasses import replace
import struct

import pytest

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from .test_announcement_media_ha import media_file as media_file
from .test_queue_call_ha import (
    dial_queue, lab as lab, queue_lab as queue_lab, trunks as trunks, wait_for_bridge, wait_until,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("ingress", ["extension", "trunk"])
@pytest.mark.parametrize("exit_reason", ["join_empty", "no_agents", "timeout", "key"])
@pytest.mark.parametrize("via_menu", [False, True])
async def test_same_automation_contact_gets_the_exact_queue_exit_and_authenticated_origin(
    queue_lab, ingress, exit_reason, via_menu,
):
    """Both ingress types use the same From text, queue and exit destination."""
    from homeassistant.helpers.trigger import TriggerConfig
    from homeassistant.helpers.script import Script
    from homeassistant.helpers import device_registry as dr
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack import trigger
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from .test_peer_trunk_ingress_ha import bind_peer, peer_client

    lab = queue_lab
    target = "Wakeup-Caller"
    entry = config_entry(lab.hass)
    phone = ConfigSubentry(subentry_type="phone", title="Entrance", unique_id="phone:source",
        data={"kind": "sip_account", "name": "Entrance", "username": "source", "extension": "601"})
    lab.hass.config_entries.async_add_subentry(entry, phone)
    device = dr.async_get(lab.hass).async_get_or_create(config_entry_id=entry.entry_id,
        config_subentry_id=phone.subentry_id, identifiers={("voip_stack", "phone_endpoint:source")})
    lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "logged_out")
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity), fallback=target,
        join_when="logged_in" if exit_reason == "join_empty" else "always",
        stay_when="online" if exit_reason == "no_agents" else "always", no_agent_wait=0.1,
        max_wait=.25 if exit_reason == "timeout" else 4, exit_key="9" if exit_reason == "key" else "")
    if ingress == "trunk":
        bind_peer(lab)
        caller = peer_client("UDP", caller="source")
        # Both registered fixture providers already use 127.0.0.1. Bind the
        # independent PBX to its own address on the loopback interface.
        caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
            lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
        caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    else:
        caller, _audio = await lab.caller()

    native = trigger.VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received", options={
        "destination": target, "ingress": ingress, "queue_exit_reason": "queue_" + exit_reason}))
    snapshots, tasks = [], []
    selections = []
    account_filter = {"destination": target, "original_caller_account": device.id}
    await trigger.VoipCallTrigger.async_validate_config(lab.hass, {"options": account_filter})
    local = trigger.VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received", options=account_filter))

    def observe(payload, _description, _context):
        selections.append(payload["call"])
        return lab.hass.async_create_task(asyncio.sleep(0))

    detach_local = await local.async_attach_runner(observe)
    detach_menu = None
    if via_menu:
        lab.roster.append(RosterEntry("Entry menu", extension="501",
            metadata={"virtual_endpoint": "automation", "automation_timeout": 30}))
        lab.runtime.directory.replace(lab.roster)
        menu = trigger.VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.call_received",
            options={"destination": "Entry menu"}))
        menu_script = Script(lab.hass, [{"action": "voip_stack.forward",
            "data": {"destination": "401", "on_failure": "terminate"}}], "Entry menu", "automation")

        def direct(payload, _description, context):
            assert not payload["call"].get("queue_exit_reason")
            task = lab.hass.async_create_task(menu_script.async_run({"trigger": payload}, context))
            tasks.append(task)
            return task

        detach_menu = await menu.async_attach_runner(direct)
    script = Script(lab.hass, [{"action": "voip_stack.wait_for_dtmf", "data": {"timeout": 3, "max_digits": 1}}],
                    "Queue exit", "automation", script_mode="parallel")

    from homeassistant.helpers.condition import ConditionConfig
    from custom_components.voip_stack.condition import CallOriginCondition, QueueExitReasonCondition

    original = CallOriginCondition(lab.hass, ConditionConfig(
        options={"ingress": "extension", "original_caller_account": device.id}))
    line = CallOriginCondition(lab.hass, ConditionConfig(options={"ingress": "trunk", "trunk": "remote"}))
    reason = QueueExitReasonCondition(lab.hass, ConditionConfig(options={"queue_exit_reason": "queue_" + exit_reason}))
    checks = []

    def capture(payload, _description, context):
        checks.append((original._async_check(), line._async_check(), reason._async_check()))
        snapshots.append(payload["call"])
        task = lab.hass.async_create_task(script.async_run({"trigger": payload}, context))
        tasks.append(task)
        return task

    detach = await native.async_attach_runner(capture)
    try:
        result = await caller.invite(target="501" if via_menu else "401", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        if exit_reason == "key":
            assert await caller.send_dtmf_info("8")
            assert not snapshots
            assert await caller.send_dtmf_info("9")
        await wait_until(lambda: bool(snapshots))
        event, = snapshots
        assert checks == [(ingress == "extension", ingress == "trunk", True)]
        assert (event["call_id"], event["generation"]) == (call_id, session.generation)
        assert event["queue_id"] == lab.identity and event["queue_exit_reason"] == "queue_" + exit_reason
        assert event["ingress"] == ingress
        if ingress == "extension":
            assert event["original_caller_account_username"] == "source"
            assert not event.get("inbound_trunk_id")
            assert [row["call_id"] for row in selections] == [call_id]
        else:
            assert event["inbound_trunk_id"] == "remote"
            assert not event.get("original_caller_account_username")
            assert not selections
        assert not lab.manager.waiting and not lab.manager.reservations
        assert not any(phone.invites for phone in lab.phones)
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        detach()
        detach_local()
        if detach_menu is not None:
            detach_menu()
        await caller.close()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("change", ["login", "grace", "pause", "logout"])
async def test_independent_join_and_stay_rules_on_one_ticket(queue_lab, change):
    lab = queue_lab
    initial = "logged_out" if change in {"login", "grace"} else "paused"
    lab.manager.agent_states[lab.identity] = {"bedroom0": initial, "bedroom1": "logged_out"}
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity),
        join_when="logged_in", join_wait=.35, stay_when="logged_in" if change == "logout" else "online",
        fallback_join_empty="bedroom1", fallback_no_agents="bedroom1", no_agent_wait=.1)
    client, _audio = await dial_queue(lab)
    call_id = client.dialog_ids.call_id
    await wait_until(lambda: bool(lab.manager.waiting))
    ticket, = lab.manager.waiting[lab.identity]
    if change in {"login", "logout"}:
        lab.manager.set_agent_state(lab.identity, "bedroom0", "available" if change == "login" else "logged_out")
    await wait_for_bridge(lab, call_id)
    assert ticket.closed and not lab.manager.waiting and not lab.manager.reservations
    if change == "login":
        assert ticket.adopted_agent == "bedroom0"
    else:
        assert ticket.exit.cause == ("queue_join_empty" if change == "grace" else "queue_no_agents")
        assert not lab.phones[0].invites and len(lab.phones[1].invites) == 1
    await client.terminate()
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_exit_key_cancels_the_reserved_sip_offer_before_forwarding(queue_lab):
    lab = queue_lab
    lab.phones[0].auto_answer = False
    lab.manager.agent_states[lab.identity]["bedroom1"] = "logged_out"
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity), max_wait=12,
        ring_timeout=0, exit_key="#", fallback_key="bedroom1")
    caller, _audio = await dial_queue(lab)
    call_id = caller.dialog_ids.call_id
    try:
        await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
        ticket, = lab.manager.waiting[lab.identity]
        assert lab.manager.reservations.get("bedroom0") is ticket
        assert await caller.send_dtmf_info("#")
        await asyncio.wait_for(lab.phones[1].invited.wait(), 2)
        await wait_for_bridge(lab, call_id)
        assert not lab.manager.reservations and not lab.manager.waiting
        assert ticket.exit.cause == "queue_key" and ticket.exit.disposition == "forwarded"
        assert len(lab.phones[0].invites) == len(lab.phones[1].invites) == 1
        assert lab.calls.get_session(call_id).dtmf_input.active is None
    finally:
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_opens_next_level_while_first_rings_without_an_offer_timeout(queue_lab):
    from custom_components.voip_stack.apps.queue.policy import AgentLevel

    lab = queue_lab
    lab.phones[0].auto_answer = False
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity),
        max_wait=12, ring_timeout=0, escalate_after=.5,
        agent_levels=(AgentLevel("bedroom1", 2),))
    caller, _audio = await dial_queue(lab)
    try:
        await asyncio.wait_for(lab.phones[0].invited.wait(), 1)
        ticket, = lab.manager.waiting[lab.identity]
        assert ticket.open_level == 1 and not lab.phones[1].invites
        await asyncio.wait_for(lab.phones[1].invited.wait(), 2)
        await wait_for_bridge(lab, caller.dialog_ids.call_id)
        assert ticket.open_level == 2 and ticket.adopted_agent == "bedroom1"
        assert not lab.manager.reservations and not lab.manager.waiting
    finally:
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("enabled", [False, True])
async def test_queue_waiting_tone_on_caller_rtp_stops_when_agent_answers(queue_lab, enabled):
    lab = queue_lab
    phone = lab.phones[0]
    phone.auto_answer = False
    lab.manager.agent_states[lab.identity]["bedroom1"] = "logged_out"
    policy = lab.manager.policy(lab.identity)
    assert policy.waiting_tone is False
    lab.manager.policies[lab.identity] = replace(policy, ring_timeout=0, waiting_tone=enabled)
    caller, audio = await dial_queue(lab)
    session = lab.calls.get_session(caller.dialog_ids.call_id)
    try:
        await asyncio.wait_for(phone.invited.wait(), 2)
        playback = session.control.application.media.output_playback
        lease = playback.active
        assert (lease is not None) is enabled
        frames = []
        async with asyncio.timeout(2):
            while len(frames) < 11:
                packet = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
                if enabled and not frames and not any(packet.payload):
                    continue
                frames.append(struct.unpack(">320h", packet.payload))
        if enabled:
            samples = [sample for frame in frames[:7] for sample in frame]
            assert 1800 <= max(map(abs, samples)) <= 2100
            assert samples[0] == samples[-1] == 0
            assert 91 <= sum(a <= 0 < b for a, b in zip(samples, samples[1:])) <= 94
        else:
            assert not any(any(frame) for frame in frames[:7])
        assert not any(any(frame) for frame in frames[7:])
        phone.answer()
        await wait_for_bridge(lab, session.call_id)
        assert playback.active is None
        if lease is not None:
            assert lease.task.done()
    finally:
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_audio_reads_the_current_position_without_opening_a_level(queue_lab, monkeypatch):
    from types import SimpleNamespace
    from custom_components.voip_stack.apps.queue.coordinator import QueueExit
    from custom_components.voip_stack.apps.queue.policy import AgentLevel
    from custom_components.voip_stack.ha.composition.queue.queue_services import QueueServices
    from tests.support.virtual_clock import VirtualClock

    manager, identity = queue_lab.manager, queue_lab.identity
    clock = VirtualClock()
    monkeypatch.setattr(manager, "clock", clock.time)
    manager.policies[identity] = replace(manager.policy(identity), waiting_tone=True,
        agent_levels=(AgentLevel("bedroom1", 2),), escalate_after=3, join_when="online")
    first = manager.enqueue(identity, "first", 1)
    second = manager.enqueue(identity, "second", 1, source_endpoint_id="source")
    session = SimpleNamespace(state_runtime=SimpleNamespace(clock=clock))
    services = QueueServices(None, queue_lab.hass, session, manager, second, None, None)
    stream = services.audio(services.snapshot())
    try:
        assert manager.next_escalation(second) == second.enqueued + 3
        clock.advance(4)
        with monkeypatch.context() as audio:
            audio.setattr(manager, "has_matching_agents", lambda *a, **kw: pytest.fail("Audio checked agents"))
            assert await anext(stream)
        assert manager.next_escalation(second) is None
        assert second.open_level == 0
        assert services.position() == 2
        second.changed.clear()
        manager.record_exit(first, QueueExit("timeout"))
        assert second.changed.is_set()
        assert services.position() == 1
        clock.advance(.5)
        assert first.wait_seconds(clock.time()) == 4
        manager.finish(first)
        assert services.position() == 1
        assert manager.claim_turn(second) == ("bedroom0", "bedroom1")
        assert second.open_level == 2
    finally:
        await stream.aclose()
        if not first.closed:
            manager.finish(first)
        manager.finish(second)
    assert services.position() == 0


async def test_queue_waiting_tone_yields_to_music_and_due_prompts(monkeypatch):
    from custom_components.voip_stack.apps.queue.policy import QueuePolicy, QueuePrompt
    from custom_components.voip_stack.ha.composition.queue import prompts
    from tests.support.virtual_clock import VirtualClock

    clock = VirtualClock()
    policy = QueuePolicy(max_wait=60, no_agent_wait=10, retry_delay=1, wrap_up=0,
                         waiting_tone=True, announcement_interval=10,
                         announcements=(QueuePrompt("position", media="position.wav", position=1),))
    async def recording(_self, name, *, repeat=False):
        assert repeat == (name == "music.wav")
        yield name.encode()

    monkeypatch.setattr(prompts.AutomationServices, "audio", recording)
    music = prompts.waiting_audio(None, replace(policy, hold_media="music.wav"), "Sales", lambda: 1, clock, 0)
    try:
        assert await anext(music) == b"music.wav"
        assert await anext(music) == b"music.wav"
    finally:
        await music.aclose()

    position = 1
    stream = prompts.waiting_audio(None, policy, "Sales", lambda: position, clock, 0)
    try:
        tone = await anext(stream)
        assert len(tone) == 7 * 640
        for expected in (b"position.wav", tone):
            pending = asyncio.create_task(anext(stream))
            await asyncio.sleep(0)
            assert [timer.when for timer in clock.pending] == [clock.time() + 10]
            clock.advance(10)
            assert await asyncio.wait_for(pending, 1) == expected
            position = 2
        pending = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        assert len(clock.pending) == 1
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        assert not clock.pending
    finally:
        await stream.aclose()


async def test_hold_music_continues_for_a_caller_who_hears_no_announcement(monkeypatch):
    """An announcement for the first caller never restarts the recording, for them or for the others."""
    from custom_components.voip_stack.apps.queue.policy import QueuePolicy, QueuePrompt
    from custom_components.voip_stack.ha.composition.queue import prompts
    from tests.support.virtual_clock import VirtualClock

    clock, opened = VirtualClock(), []
    policy = QueuePolicy(max_wait=60, no_agent_wait=10, retry_delay=1, wrap_up=0,
                         hold_media="music.wav", announcement_interval=5,
                         announcements=(QueuePrompt("position", media="position.wav", position=1),))

    async def recording(_self, name, *, repeat=False):
        opened.append(name)
        if name == "position.wav":
            yield b"first"
            return
        for block in range(1, 1000):
            yield block

    monkeypatch.setattr(prompts.AutomationServices, "audio", recording)
    position = 2
    stream = prompts.waiting_audio(None, policy, "Sales", lambda: position, clock, 0)

    async def seconds(count):
        heard = []
        for _ in range(count):
            clock.advance(1)
            heard.append(await anext(stream))
        return heard

    try:
        assert await seconds(12) == list(range(1, 13))
        position = 1
        # Due every five seconds: the prompt plays at 15, then block 15 follows.
        assert await seconds(8) == [13, 14, b"first", 15, 16, 17, 18, 19]
        assert opened == ["music.wav", "position.wav"]
        position = 0
        with pytest.raises(StopAsyncIteration):
            await seconds(9)
    finally:
        await stream.aclose()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_welcome_position_and_periodic_prompt_share_the_rtp_attachment(queue_lab, monkeypatch, media_file):
    from homeassistant.components import tts
    from custom_components.voip_stack.apps.queue.policy import QueuePrompt

    lab = queue_lab
    messages = []
    recording, _pcm = media_file
    samples = {"Place 1 in Reception": 7400, "Stay with us": 4700, "Goodbye": 2500}

    class Voice:
        def async_set_message(self, message):
            self.message = message
            messages.append(message)

        async def async_stream_result(self):
            yield struct.pack("<h", samples[self.message]) * 1600

    monkeypatch.setattr(tts, "async_create_stream", lambda *_args, **_kwargs: Voice())
    lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "logged_out")
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity), stay_when="always",
        exit_key="0", announcement_tts="tts.test", announcement_interval=1, max_wait=10,
        announcements=(QueuePrompt("welcome", media=recording), QueuePrompt("position", "Place {position} in {queue}"),
                       QueuePrompt("periodic", "Stay with us"), QueuePrompt("key", "Goodbye")))
    caller, audio = await dial_queue(lab)
    session = lab.calls.get_session(caller.dialog_ids.call_id)
    try:
        # The independent loopback peer receives actual L16 wire samples.
        async with asyncio.timeout(4):
            observed = set()
            while not {"recording", "position", "periodic"}.issubset(observed):
                data = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096)).payload
                if data == struct.pack(">h", 7400) * 320:
                    observed.add("position")
                if data == struct.pack(">h", 4700) * 320:
                    observed.add("periodic")
                if len(set(data)) > 40 and len(data) == 640:
                    observed.add("recording")
        assert messages == ["Place 1 in Reception", "Stay with us"]
        assert await caller.send_dtmf_info("0")
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert messages[-1] == "Goodbye"
        assert not lab.manager.waiting and not lab.manager.reservations
        assert session.dtmf_input.active is None
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if session.live:
            await caller.terminate()
            await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_failed_queue_speech_does_not_prevent_delivery_or_leak_media(queue_lab, monkeypatch):
    from homeassistant.components import tts
    from custom_components.voip_stack.apps.queue.policy import QueuePrompt

    def broken(*args, **kwargs):
        raise RuntimeError("The test provider is unavailable")

    monkeypatch.setattr(tts, "async_create_stream", broken)
    lab = queue_lab
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity), announcement_tts="tts.test",
        announcements=(QueuePrompt("welcome", "Hello"),))
    caller, _audio = await dial_queue(lab)
    await wait_for_bridge(lab, caller.dialog_ids.call_id)
    await caller.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert not lab.manager.waiting and not lab.manager.reservations and not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("blocked", ["join_empty", "disabled", "full"])
@pytest.mark.parametrize("forward", [False, True])
async def test_optional_refusal_prompt_finishes_before_the_next_destination(queue_lab, monkeypatch, blocked, forward):
    from homeassistant.components import tts
    from custom_components.voip_stack.apps.queue.policy import QueuePrompt

    lab = queue_lab
    messages = []
    emitted = asyncio.Event()

    class Voice:
        def async_set_message(self, message):
            messages.append(message)

        async def async_stream_result(self):
            assert not lab.phones[1].invites
            yield b"\x80\x01" * 1600
            emitted.set()

    monkeypatch.setattr(tts, "async_create_stream", lambda *_args, **_kwargs: Voice())
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity),
        enabled=blocked != "disabled", max_waiting=1, join_when="logged_in" if blocked == "join_empty" else "always",
        fallback="bedroom1" if forward else "", announcement_tts="tts.test",
        announcements=(QueuePrompt(blocked, "Unable to join {queue}"),))
    if blocked == "join_empty":
        lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "logged_out")
    waiting = lab.manager.enqueue(lab.identity, "other-caller", 1) if blocked == "full" else None
    caller, _audio = await dial_queue(lab)
    call_id = caller.dialog_ids.call_id
    try:
        await asyncio.wait_for(emitted.wait(), 2)
        assert messages == ["Unable to join Reception"]
        if forward:
            await wait_for_bridge(lab, call_id)
            assert len(lab.phones[1].invites) == 1
        else:
            await wait_until(lambda: not lab.calls.sessions)
            assert not lab.phones[1].invites
        assert not lab.phones[0].invites
        assert [row["reason"] for row in lab.queue_events
                if row["event_type"] == "exited" and row["call_id"] == call_id] == ["queue_" + blocked]
    finally:
        if waiting is not None:
            lab.manager.finish(waiting)
        if lab.calls.get_session(call_id) is not None:
            await caller.terminate()
            await wait_until(lambda: not lab.calls.sessions)
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_last_operator_logout_obeys_grace_during_an_unlimited_ringing_offer(queue_lab):
    lab = queue_lab
    lab.phones[0].auto_answer = False
    lab.manager.agent_states[lab.identity]["bedroom1"] = "logged_out"
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity), max_wait=0, ring_timeout=0,
        stay_when="logged_in", no_agent_wait=.3, fallback_no_agents="bedroom1")
    caller, _audio = await dial_queue(lab)
    call_id = caller.dialog_ids.call_id
    try:
        await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
        ticket, = lab.manager.waiting[lab.identity]
        lab.manager.set_agent_state(lab.identity, "bedroom0", "logged_out")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(lab.phones[1].invited.wait(), .08)
        lab.manager.set_agent_state(lab.identity, "bedroom0", "available")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(lab.phones[1].invited.wait(), .4)
        assert not ticket.closed and len(lab.phones[0].invites) == 1
        lab.manager.set_agent_state(lab.identity, "bedroom0", "logged_out")
        await asyncio.wait_for(lab.phones[1].invited.wait(), 2)
        await wait_for_bridge(lab, call_id)
        assert ticket.exit.cause == "queue_no_agents" and ticket.exit.disposition == "forwarded"
        assert not lab.manager.reservations and not lab.manager.waiting
    finally:
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("greeting,alone,total,returns,cause", [
    (1.0, .3, 1.2, False, "queue_no_agents"),  # Used to wait for the total instead.
    (3.0, .3, 1.0, False, "queue_no_agents"),  # The total cuts the greeting, the absence ran out first.
    (.6, 5.0, 1.0, False, "queue_timeout"),
    (1.0, .3, 9.0, True, "answered"),
])
async def test_time_without_operators_also_counts_during_the_greeting(
    queue_lab, monkeypatch, greeting, alone, total, returns, cause
):
    from homeassistant.components import tts
    from custom_components.voip_stack.apps.queue.policy import QueuePrompt

    lab = queue_lab
    started, heard = asyncio.Event(), []

    class Voice:
        def async_set_message(self, message):
            assert message == "Welcome"

        async def async_stream_result(self):
            started.set()
            for _ in range(int(greeting * 50)):
                heard.append(lab.hass.loop.time())
                yield b"\x80\x01" * 320

    monkeypatch.setattr(tts, "async_create_stream", lambda *_args, **_kwargs: Voice())
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity), join_when="always",
        stay_when="logged_in", no_agent_wait=alone, max_wait=total, announcement_tts="tts.test",
        fallback_no_agents="bedroom1", fallback_timeout="bedroom1", announcements=(QueuePrompt("welcome", "Welcome"),))
    lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "logged_out")
    caller, _audio = await dial_queue(lab)
    call_id = caller.dialog_ids.call_id
    try:
        await asyncio.wait_for(started.wait(), 2)
        ticket, = lab.manager.waiting[lab.identity]
        began = lab.hass.loop.time()
        if returns:
            await asyncio.sleep(greeting / 2)
            lab.manager.set_agent_state(lab.identity, "bedroom0", "available")
        await wait_for_bridge(lab, call_id)
        elapsed = lab.hass.loop.time() - began
        phone = lab.phones[0 if returns else 1]
        assert len(phone.invites) == 1 and sum(len(p.invites) for p in lab.phones) == 1
        if returns:
            assert ticket.adopted_agent == "bedroom0"
        else:
            assert ticket.exit.cause == cause
        # The greeting is heard to the end, unless the total wait runs out.
        assert min(greeting, total) - .15 <= elapsed <= min(greeting if cause != "queue_timeout" else total, total) + .6
    finally:
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_announced_join_rejection_cannot_route_back_into_the_same_queue(queue_lab, monkeypatch):
    from homeassistant.components import tts
    from custom_components.voip_stack.apps.queue.policy import QueuePrompt

    lab = queue_lab
    messages = []

    class Voice:
        def async_set_message(self, message):
            messages.append(message)

        async def async_stream_result(self):
            yield b"\x80\x01" * 1600

    monkeypatch.setattr(tts, "async_create_stream", lambda *_args, **_kwargs: Voice())
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity), join_when="logged_in",
        fallback_join_empty="Reception", announcement_tts="tts.test",
        announcements=(QueuePrompt("join_empty", "Closed"),))
    lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "logged_out")
    caller, _audio = await dial_queue(lab)
    session = lab.calls.get_session(caller.dialog_ids.call_id)
    try:
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert messages == ["Closed"]
        assert not lab.manager.waiting and not lab.manager.reservations
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if session.live:
            await caller.terminate()
            await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_key_interrupts_the_welcome_after_entry_and_never_rings_an_operator(queue_lab, monkeypatch):
    from homeassistant.components import tts
    from custom_components.voip_stack.apps.queue.policy import QueuePrompt

    lab = queue_lab
    started, closed = asyncio.Event(), asyncio.Event()

    class Voice:
        def async_set_message(self, message):
            assert message == "Welcome"

        async def async_stream_result(self):
            try:
                started.set()
                while True:
                    yield b"\x80\x01" * 320
            finally:
                closed.set()

    monkeypatch.setattr(tts, "async_create_stream", lambda *_args, **_kwargs: Voice())
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity), join_when="logged_in",
        join_wait=3, exit_key="0", fallback_key="bedroom1", announcement_tts="tts.test",
        announcements=(QueuePrompt("welcome", "Welcome"),))
    lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "logged_out")
    caller, _audio = await dial_queue(lab)
    call_id = caller.dialog_ids.call_id
    try:
        assert not started.is_set()
        lab.manager.set_agent_state(lab.identity, "bedroom0", "available")
        await asyncio.wait_for(started.wait(), 2)
        assert await caller.send_dtmf_info("0")
        await wait_for_bridge(lab, call_id)
        assert closed.is_set() and not lab.phones[0].invites
        assert len(lab.phones[1].invites) == 1
        assert lab.calls.get_session(call_id).dtmf_input.active is None
        assert not lab.manager.waiting and not lab.manager.reservations
    finally:
        await caller.terminate()
        await wait_until(lambda: not lab.calls.sessions)
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_empty_queues_never_recycle_the_same_admission(queue_lab):
    from custom_components.voip_stack.apps.queue.coordinator import QueueDefinition

    lab = queue_lab
    other = "a18dccc507f54aba9d7918228c93cc61"
    lab.manager.definitions[other] = QueueDefinition(other, "Support", ("bedroom0",), "402")
    for identity, target in ((lab.identity, "Support"), (other, "Reception")):
        lab.manager.agent_states[identity] = dict.fromkeys(lab.manager.definitions[identity].members, "logged_out")
        lab.manager.policies[identity] = replace(lab.manager.policy(lab.identity),
            no_agent_wait=.1, fallback_no_agents=target)
    lab.roster.extend(row for row in lab.manager.roster_entries() if row.id == "queue:" + other)
    lab.runtime.directory.replace(lab.roster)
    caller, _audio = await dial_queue(lab)
    session = lab.calls.get_session(caller.dialog_ids.call_id)
    try:
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert [row["queue_id"] for row in lab.queue_events if row["event_type"] == "entered"] == [lab.identity, other]
        assert not lab.manager.waiting and not lab.manager.reservations and not lab.manager.staged_admissions
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if session.live:
            await caller.terminate()
            await wait_until(lambda: not lab.calls.sessions)
