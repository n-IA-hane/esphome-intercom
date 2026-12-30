"""One authenticated intercom keeps its SIP dialog through a queue and an unanswered team."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
import struct
import subprocess
from unittest.mock import Mock

from homeassistant.helpers import llm
import pytest

from custom_components.voip_stack.apps.automation import Automation
from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.ha.assist import receptionist
from custom_components.voip_stack.ha.assist.assist_application import AssistCall
from custom_components.voip_stack.ha.configuration.contact_rules import contact_from_data

from .test_assist_profiles_ha import (
    call_context, conversations as conversations, provider as provider,
    lab as lab, queue_lab as queue_lab, trunks as trunks,
)
from .test_automation_originate_ha import assert_call_resources_released
from .test_native_route_precedence_ha import attach
from .test_queue_call_ha import dial_queue, wait_until

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


@asynccontextmanager
async def intercom_call(lab, *, outcome="no_agents", hold_queue=False):
    """Run three independent call_received scripts using the registered HA forward action."""
    route = [
        ("Entrance", "Reception", {"on_failure": "terminate"}),
        ("Queue exit", "Duty desk", {"on_failure": "terminate"}),
        ("Duty desk", "Sales", {"on_failure": "resume", "ringing_timeout": 1}),
    ]
    for index, (name, _, _) in enumerate(route):
        lab.roster.append(contact_from_data({
            "type": "automation", "name": name, "extension": str(710 + index),
            "timeout": 1 if name == "Duty desk" else 10,
            "fallback_destination": lab.public.name if name == "Duty desk" else "",
        }))
    lab.runtime.directory.replace(lab.roster)
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity),
        join_when="always", stay_when="online", no_agent_wait=10 if hold_queue else .1,
        max_wait=10 if hold_queue else 1, ring_timeout=3,
        fallback_timeout="Queue exit", fallback_no_agents="Queue exit")
    lab.manager.agent_states[lab.identity] = {
        "bedroom0": "available" if outcome == "timeout" else "logged_out", "bedroom1": "logged_out"}
    for phone in lab.phones:
        phone.auto_answer = False
    runs = []
    caller, audio = await lab.caller()
    try:
        for name, target, settings in route:
            runs.append(await attach(lab, {"destination": name}, [{
                "action": "voip_stack.forward", "data": {"destination": target, **settings},
            }], trigger_name="voip_stack.call_received"))
        result = await caller.invite(target="710", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=4)
        assert result == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert session.routing_origin.ingress == "extension"
        assert session.routing_origin.original_caller_account_username == "source"
        yield caller, session, runs, audio
    finally:
        for run in runs:
            run.detach()
        if lab.calls.get_session(caller.dialog_ids.call_id) is not None:
            await caller.terminate()
        await asyncio.gather(*(task for run in runs for task in run.tasks), return_exceptions=True)


async def finish_call(lab, caller, session):
    await caller.terminate()
    await asyncio.wait_for(session.terminated.wait(), 3)
    assert not lab.calls.sessions
    assert not lab.manager.waiting and not lab.manager.reservations
    assert_call_resources_released(lab)


@pytest.mark.parametrize("outcome", ["no_agents", "timeout"])
async def test_intercom_queue_exit_forwards_through_second_contact_to_receptionist(conversations, outcome):
    lab = conversations
    async with intercom_call(lab, outcome=outcome) as (caller, session, runs, _audio):
        call_id = caller.dialog_ids.call_id
        tags = caller.dialog_ids.local_tag, caller.dialog_ids.remote_tag
        source_leg = session.legs[call_id]
        for run in runs:
            await asyncio.wait_for(run.started.wait(), 4)
            await asyncio.wait_for(asyncio.gather(*run.tasks), 3)
            event, = run.snapshots
            assert (event["call_id"], event["generation"]) == (call_id, session.generation)
        exit_event, = runs[1].snapshots
        assert exit_event["queue_id"] == lab.identity
        assert exit_event["queue_exit_reason"] == "queue_" + outcome
        async with asyncio.timeout(5):
            while not lab.conversations and session.live:
                await asyncio.sleep(.01)
        task = lab.calls.task_for(call_id, "forward")
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), 3)
        assert session.live
        assert lab.calls.get_session(call_id) is session and session.legs[call_id] is source_leg
        assert caller.dialog_ids.call_id == call_id and tags == (caller.dialog_ids.local_tag, caller.dialog_ids.remote_tag)
        assert [len(phone.invites) for phone in lab.phones] == [1 + (outcome == "timeout"), 1]
        for phone in lab.phones:
            assert all(any(request.method == "CANCEL" and request.header("Call-ID") == invite.header("Call-ID")
                           for request in phone.requests) for invite in phone.invites)
        assert not lab.manager.waiting and not lab.manager.reservations
        assert lab.calls.resource_for(call_id, "queue") is None
        app = session.control.application
        assert isinstance(app, AssistCall) and app.profile == lab.public and app.commit_receipt.current
        (conversation, _), = lab.conversations.values()
        assert conversation is app.conversation and not conversation.detached
        assert app.media.application is app and app.media is lab.calls.resource_for(call_id, "relay")
        context = call_context(conversation.context)
        api = await llm.async_get_api(lab.hass, receptionist.API_ID, context)
        status = next(tool for tool in api.tools if tool.action == "status")
        result = await api.async_call_tool(llm.ToolInput(status.name, {}))
        assert isinstance(result, llm.ToolResult) and result.data["state"] == "in_call"
        assert await caller.send_dtmf_info("7")
        assert (session.owner, session.route_kind, session.callee) == ("assist", "assist", lab.public.name)
        assert lab.calls.resource_for(call_id, "automation") is None
        await finish_call(lab, caller, session)


@pytest.mark.parametrize("stage", ["queue", "ringing", "fallback"])
async def test_intercom_hangup_never_starts_a_late_receptionist(conversations, stage, monkeypatch):
    lab = conversations
    async with intercom_call(lab, hold_queue=stage == "queue") as (caller, session, runs, _audio):
        if stage == "queue":
            await wait_until(lambda: bool(lab.manager.waiting))
            assert not runs[1].started.is_set() and not runs[2].started.is_set()
        else:
            await asyncio.wait_for(asyncio.gather(*(phone.invited.wait() for phone in lab.phones)), 3)
            assert runs[2].started.is_set()
            if stage == "fallback":
                # The contact can resume and expire in the same event-loop turn.
                # Hang up precisely at the handoff, even with a zero idle timeout.
                handoff = asyncio.Event()
                forward = Automation.forward

                async def before_receptionist(policy, destination, **kwargs):
                    if destination == lab.public.name:
                        handoff.set()
                        await session.termination_started.wait()
                    return await forward(policy, destination, **kwargs)

                monkeypatch.setattr(Automation, "forward", before_receptionist)
                await asyncio.wait_for(handoff.wait(), 2)
            else:
                assert not any(r.method == "CANCEL" for phone in lab.phones for r in phone.requests)
        await finish_call(lab, caller, session)
        assert not lab.conversations
        if stage != "queue":
            assert all(any(r.method == "CANCEL" for r in phone.requests) for phone in lab.phones)


async def test_failed_receptionist_start_restores_queue_media_and_permissions(conversations, monkeypatch):
    lab = conversations
    lab.manager.agent_states[lab.identity] = dict.fromkeys(("bedroom0", "bedroom1"), "paused")
    lab.manager.policies[lab.identity] = replace(lab.manager.policy(lab.identity), no_agent_wait=10, max_wait=10)
    caller, _audio = await dial_queue(lab)
    session = lab.calls.get_session(caller.dialog_ids.call_id)
    previous = session.control.application
    media = previous.media
    before = (session.control, session.owner, session.route_kind, session.callee, session.routing_permissions)

    async def forward():
        task = await lab.runtime.forwarding.forward(call_id=session.call_id,
            destination=lab.public.name, on_failure="resume")
        return await asyncio.wait_for(asyncio.shield(task), 3)

    fail_consumer = Mock(side_effect=RuntimeError("Injected Assist consumer startup failure"))
    with monkeypatch.context() as failure:
        failure.setattr(type(media), "start_consumer", fail_consumer)
        assert (await forward()).status == "failed_resumed"
    fail_consumer.assert_called_once()
    assert (session.control, session.owner, session.route_kind, session.callee, session.routing_permissions) == before
    assert session.control.application is previous and previous.commit_receipt.current
    assert media.application is previous and previous.media is media and not media.closed.is_set()
    assert lab.calls.resource_for(session.call_id, "assist_application") is None
    assert not previous.ticket.closed and not lab.conversations
    assert (await forward()).status == "connected"
    assert previous.ticket.closed and lab.calls.resource_for(session.call_id, "queue") is None
    assert isinstance(session.control.application, AssistCall)
    assert session.control.application.media is media and media.application is session.control.application
    await finish_call(lab, caller, session)


async def test_intercom_rtp_reaches_the_receptionist_and_returns_on_the_original_port(
    conversations, provider, monkeypatch, tmp_path, hass_storage,
):
    """Keep the native HA speech gate and pipeline. Only the external providers are offline fixtures."""
    from homeassistant.components import assist_pipeline, stt, tts
    from homeassistant.components.assist_pipeline.pipeline import (
        STORAGE_KEY, STORAGE_VERSION, STORAGE_VERSION_MINOR, async_get_pipeline,
    )
    from custom_components.voip_stack.ha.assist.assist_pipeline import AssistConversation
    from .test_assist_repeat_calls_ha import Reply, Speech

    lab = conversations
    lab.hass.config.config_dir = str(tmp_path)
    pipeline = {**vars(provider.pipeline), "name": "Reception", "tts_voice": None,
                "wake_word_id": None, "wake_word_entity": None}
    hass_storage[STORAGE_KEY] = {"version": STORAGE_VERSION, "minor_version": STORAGE_VERSION_MINOR,
        "data": {"preferred_item": "reception", "items": [pipeline]}}
    monkeypatch.setattr(assist_pipeline, "async_get_pipeline", async_get_pipeline)
    assert await assist_pipeline.async_setup(lab.hass, {})
    monkeypatch.setattr(AssistConversation, "_run_audio_turn", lab.audio_turn)

    class ReceptionReply(Reply):
        def async_set_message(self, message):
            assert message == "Welcome"

    recognizer = Speech()
    recognizer.entity_id = "stt.fixture"
    monkeypatch.setattr(recognizer, "supported_languages", ["it"])
    monkeypatch.setattr(recognizer, "async_write_ha_state", lambda: None)
    monkeypatch.setattr(stt, "async_get_speech_to_text_engine", lambda hass, engine: recognizer)
    monkeypatch.setattr(tts, "async_create_stream", lambda **kwargs: ReceptionReply())
    monkeypatch.setattr(tts, "async_get_stream", lambda hass, token: ReceptionReply())
    voice = await asyncio.to_thread(subprocess.check_output, [
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(Path(__file__).parents[1] / "assets/sounds/available.flac"),
        "-f", "s16be", "-ac", "1", "-ar", "16000", "pipe:1",
    ])
    async with intercom_call(lab) as (caller, session, _runs, audio):
        dialog = caller.dialog
        fmt = dialog.send_format
        target = dialog.remote_rtp_host, dialog.remote_rtp_port
        assert fmt.encoding == "L16" and fmt.rtp_clock_rate == 16000
        async with asyncio.timeout(5):
            while not (isinstance(app := session.control.application, AssistCall) and app.media._accepting_input):
                await asyncio.sleep(.01)
        size = fmt.audio_format.nominal_frame_bytes
        for sequence, start in enumerate(range(0, len(voice), size)):
            packet = rtp.RtpPacket(fmt.payload_type, sequence, sequence * fmt.rtp_timestamp_step,
                8532, voice[start:start + size].ljust(size, b"\0"))
            await lab.hass.loop.sock_sendto(audio, rtp.build_packet(packet), target)
            await asyncio.sleep(float(fmt.frame_ms) / 1000)
            if provider.agent.inputs:
                break
        await wait_until(lambda: bool(provider.agent.inputs))
        (request, api), = provider.agent.inputs
        assert request.text == "Hello" and api.llm_context.context is app.conversation.context
        assert app.media.counters["speech_gate_opens"] == app.media.counters["pipeline_runs"] == 1
        async with asyncio.timeout(3):
            while True:
                raw, sender = await lab.hass.loop.sock_recvfrom(audio, 4096)
                if sender == target and struct.pack("!h", 4161) * 80 in rtp.parse_packet(raw).payload:
                    break
        await finish_call(lab, caller, session)
