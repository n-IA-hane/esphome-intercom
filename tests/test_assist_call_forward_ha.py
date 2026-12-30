"""Assist forwards its real SIP call, retaining its consumer on no answer."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import struct
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.ha.assist import assist_pipeline as assist_runtime
from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from .test_queue_call_ha import queue_lab as queue_lab, lab as lab, trunks as trunks, wait_for_bridge
from .test_sip_capabilities_ha import wait_until

pytestmark = pytest.mark.ha


async def enter_assist(lab, monkeypatch, *, extension="403"):
    started = asyncio.Event()
    async def consume(conversation, _conversation_id):
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(assist_runtime.AssistConversation, "_run_audio_turn", consume)
    lab.runtime.assist_config.update(assist_name="Assistant", assist_pipeline="preferred")
    lab.roster.append(RosterEntry("Assistant", extension=extension, metadata={"virtual_endpoint": "assist_pipeline"}))
    client, audio = await lab.caller()
    result = await client.invite(target=extension, remote_host="127.0.0.1", remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
    if result == "ringing":
        result = await client.wait_for_final(timeout=3)
    assert result == "in_call"
    await asyncio.wait_for(started.wait(), 2)
    return client, audio


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_assist_noanswer_retains_same_consumer_context_media_and_call(queue_lab, monkeypatch):
    lab = queue_lab
    client, _audio = await enter_assist(lab, monkeypatch)
    registry = lab.calls
    call_id = client.dialog_ids.call_id
    session = registry.get_session(call_id)
    application = registry.resource_for(call_id, "assist_application")
    media, conversation = application.media, application.conversation
    consumer, context = media._consumer_task, conversation.context
    lab.phones[0].auto_answer = False
    entry = RosterEntry("attempt", name="Reception", ha_bridge=True,
                        metadata={"group_type": "ring", "members": ["bedroom0"], "step_timeout": 15})
    from custom_components.voip_stack.pbx.dial.forward_plan import ForwardRequest
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
    await lab.runtime.forwarding.admit(ForwardRequest(call_id=call_id, selection=DestinationSelection("Reception"),
        on_failure="resume", expected_state="", expected_sequence=0, initial_selection=False,
        trunk_id="", precondition=None, control_endpoint_id="",
        resolved_decision=RouteDecision(RouteAction.GROUP, target="Reception", entry=entry),
        ring_timeout=0.2, queue_offer=None))
    task = registry.task_for(call_id, "forward")
    if task is not None:
        await asyncio.shield(task)
    assert session.live and session.owner == "assist"
    assert registry.resource_for(call_id, "assist_application") is application
    assert application.media is media and application.conversation is conversation
    assert conversation.context is context and not conversation.detached
    assert media._consumer_task is consumer and not consumer.done() and not media.closed.is_set()
    assert any(request.method == "CANCEL" for request in lab.phones[0].requests)
    await client.terminate()
    await wait_until(lambda: registry.get_session(call_id) is None)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_assist_successful_forward_retires_only_old_consumer_and_commits_bridge(queue_lab, monkeypatch):
    from .support.answered_ringback import check_sip_progress

    lab = queue_lab
    lab.hass.config.country = "IT"
    client, audio = await enter_assist(lab, monkeypatch)
    registry, call_id = lab.calls, client.dialog_ids.call_id
    application = registry.resource_for(call_id, "assist_application")
    media, consumer = application.media, application.media._consumer_task
    context = application.conversation.context
    from homeassistant.helpers.llm import LLMContext, ToolInput
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
    lab.runtime.directory = PhoneDirectory(lab.roster)
    llm_context = LLMContext(platform="conversation", context=context, language="en", assistant="conversation", device_id=None)
    transfer = next(tool for tool in current_call_tools(lab.hass, context) if tool.action == "transfer")
    result = (await transfer.async_call(lab.hass, ToolInput(transfer.name, {"destination": "bedroom0"}), llm_context)).data
    assert result == {"status": "connected"}
    session = registry.get_session(call_id)
    assert session.live and session.control.application is None
    assert registry.resource_for(call_id, "relay").connected
    assert session.metadata["dest_endpoint_id"] == "bedroom0"
    assert registry.resource_for(call_id, "assist_application") is None
    assert consumer.done() and media.closed.is_set()
    assert application.conversation.context is context and application.conversation.detached
    assert registry.resource_for(call_id, "relay") is not media
    assert len(lab.phones[0].invites) == 1
    await check_sip_progress(lab.phones[0], audio)
    dialog = client.dialog
    sample_count = dialog.send_format.audio_format.nominal_frame_bytes // 2
    for index in range(5):
        raw = rtp.build_packet(rtp.RtpPacket(dialog.send_format.payload_type, index,
            index * dialog.send_format.rtp_timestamp_step, 889, struct.pack(f"!{sample_count}h", *([3210] * sample_count))))
        audio.sendto(raw, (dialog.remote_rtp_host, dialog.remote_rtp_port))
        await asyncio.sleep(float(dialog.send_format.frame_ms) / 1000)
    async with asyncio.timeout(2):
        while True:
            raw, _ = await lab.phones[0].audio.get()
            payload = rtp.parse_packet(raw).payload
            if any(payload):
                assert set(struct.unpack(f"!{len(payload) // 2}h", payload)) == {3210}
                break
    target_offer = sdp.parse_sdp(lab.phones[0].invites[0].body)
    for index in range(5):
        packet = rtp.RtpPacket(lab.phones[0].payload_type, index, index * 160, 890, struct.pack("!160h", *([-1230] * 160)))
        lab.phones[0].rtp_socket.sendto(rtp.build_packet(packet), (target_offer["connection_ip"], target_offer["media_port"]))
        await asyncio.sleep(0.01)
    async with asyncio.timeout(2):
        while True:
            raw = await lab.hass.loop.sock_recv(audio, 4096)
            payload = rtp.parse_packet(raw).payload
            if any(payload):
                assert set(struct.unpack(f"!{len(payload) // 2}h", payload)) == {-1230}
                break
    await client.terminate()
    await wait_until(lambda: registry.get_session(call_id) is None)
    assert not lab.phones[1].invites


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_assist_transfer_tool_reports_busy_and_keeps_trusted_conversation(queue_lab, monkeypatch):
    from homeassistant.helpers.llm import LLMContext, ToolInput
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
    lab = queue_lab
    client, _audio = await enter_assist(lab, monkeypatch)
    application = lab.calls.resource_for(client.dialog_ids.call_id, "assist_application")
    media, context = application.media, application.conversation.context
    lab.runtime.directory = PhoneDirectory(lab.roster)
    lab.phones[0].final_status = 486
    transfer = next(tool for tool in current_call_tools(lab.hass, context) if tool.action == "transfer")
    llm_context = LLMContext(platform="conversation", context=context, language="en", assistant="conversation", device_id=None)
    result = (await transfer.async_call(lab.hass, ToolInput(transfer.name, {"destination": "bedroom0"}), llm_context)).data
    assert result == {"status": "not_answered", "resumed": True}
    assert application.session.live and application.session.owner == "assist"
    assert application.media is media and not media.closed.is_set()
    assert application.conversation.context is context and not application.conversation.detached
    await client.terminate()
    await wait_until(lambda: lab.calls.get_session(client.dialog_ids.call_id) is None)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_assist_resume_tool_cancels_ringing_and_restores_same_conversation(queue_lab, monkeypatch):
    from homeassistant.helpers.llm import LLMContext, ToolInput
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    lab = queue_lab
    client, _audio = await enter_assist(lab, monkeypatch)
    call_id = client.dialog_ids.call_id
    application = lab.calls.resource_for(call_id, "assist_application")
    media, context, consumer = application.media, application.conversation.context, application.media._consumer_task
    lab.phones[0].auto_answer = False
    await lab.runtime.forwarding.forward(call_id=call_id, destination="bedroom0", on_failure="resume")
    await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
    resume = next(tool for tool in current_call_tools(lab.hass, context) if tool.action == "resume")
    llm_context = LLMContext(platform="conversation", context=context, language="en", assistant="conversation", device_id=None)
    assert (await resume.async_call(lab.hass, ToolInput(resume.name, {}), llm_context)).data == {"status": "resumed"}
    assert application.session.owner == "assist" and application.media is media
    assert application.conversation.context is context and not application.conversation.detached
    assert media._consumer_task is consumer and not consumer.done()
    assert any(request.method == "CANCEL" for request in lab.phones[0].requests)
    await client.terminate()
    await wait_until(lambda: lab.calls.get_session(call_id) is None)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_assist_transfer_tool_can_enter_queue_and_keep_the_original_call(queue_lab, monkeypatch):
    from homeassistant.helpers.llm import LLMContext, ToolInput
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
    lab = queue_lab
    client, _audio = await enter_assist(lab, monkeypatch)
    call_id = client.dialog_ids.call_id
    application = lab.calls.resource_for(call_id, "assist_application")
    media, context = application.media, application.conversation.context
    lab.runtime.directory = PhoneDirectory(lab.roster)
    lab.manager.agent_states[lab.identity]["bedroom1"] = "paused"
    transfer = next(tool for tool in current_call_tools(lab.hass, context) if tool.action == "transfer")
    llm_context = LLMContext(platform="conversation", context=context, language="en", assistant="conversation", device_id=None)
    result = (await transfer.async_call(lab.hass, ToolInput(transfer.name, {"destination": "Reception"}), llm_context)).data
    assert result["status"] == "connected"
    await wait_for_bridge(lab, call_id)
    assert lab.calls.get_session(call_id).metadata["dest_endpoint_id"] == "bedroom0"
    assert application.conversation.detached and media.closed.is_set()
    assert not lab.manager.waiting and not lab.manager.reservations
    assert len(lab.phones[0].invites) == 1
    await client.terminate()
    await wait_until(lambda: lab.calls.get_session(call_id) is None)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_assist_browser_decline_reports_failure_and_keeps_live_source(queue_lab, monkeypatch, hass_admin_user):
    from homeassistant.helpers.llm import LLMContext, ToolInput
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    from .native_document_test_inputs import register_documents
    lab = queue_lab
    browser = PhoneEndpoint("browser-target", "Browser", username="browser", device_id="browser-target-device",
        kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio"}))
    user_context = await register_documents(lab, (browser,), hass_admin_user, ("target-client",))
    client, _audio = await enter_assist(lab, monkeypatch)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    application = lab.calls.resource_for(session.call_id, "assist_application")
    media, context, consumer = application.media, application.conversation.context, application.media._consumer_task
    lab.runtime.directory.replace(lab.roster)
    transfer = next(tool for tool in current_call_tools(lab.hass, context) if tool.action == "transfer")
    llm_context = LLMContext(platform="conversation", context=context, language="en", assistant="conversation", device_id=None)
    task = asyncio.create_task(transfer.async_call(lab.hass, ToolInput(transfer.name, {"destination": "Browser"}), llm_context))
    try:
        await wait_until(lambda: find_document_participant(session, browser.endpoint_id) is not None)
        assert not task.done() and application.media is media and not media.closed.is_set()
        await lab.hass.services.async_call("voip_stack", "decline", {"device_id": browser.device_id,
            "call_id": session.call_id, "media_client_id": "target-client",
            "expected_generation": session.generation,
            "dial_id": session.artifacts.dial_attempt.operation.operation_id}, blocking=True, context=user_context)
        assert (await asyncio.wait_for(task, 2)).data == {"status": "not_answered", "resumed": True}
        assert session.live and session.control.application is application
        assert application.media is media and application.conversation.context is context
        assert media._consumer_task is consumer and not consumer.done()
    finally:
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 2)
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("fail_first", [False, True])
@pytest.mark.parametrize("through_group", [False, True])
async def test_assist_browser_ready_commits_duplex_audio_and_failed_bind_can_retry(
    queue_lab, monkeypatch, hass_admin_user, fail_first, through_group,
):
    from aiohttp import WSMsgType
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers.llm import LLMContext, ToolInput
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    from custom_components.voip_stack.core.media.audio_ws import encode_audio_frame, decode_audio_frame
    from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
    from custom_components.voip_stack.pbx.bridge.pcm_connection import PcmDuplexConnection
    from .native_document_test_inputs import ready_audio, register_documents, drain_tasks
    lab = queue_lab
    endpoint = PhoneEndpoint("browser-target", "Browser", username="browser", device_id="browser-target-device",
        kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio"}))
    user_context = await register_documents(lab, (endpoint,), hass_admin_user, ("target-client",))
    if through_group:
        lab.roster.append(RosterEntry("Browser group", ha_bridge=True,
            metadata={"group_type": "ring", "members": [endpoint.username], "step_timeout": 15}))
    client, audio = await enter_assist(lab, monkeypatch)
    session = lab.calls.get_session(client.dialog_ids.call_id)
    app = lab.calls.resource_for(session.call_id, "assist_application")
    media, context, consumer = app.media, app.conversation.context, app.media._consumer_task
    audio_owner = media.audio_leg
    original_stream = audio_owner.stream
    original_sockets = original_stream.rtp_socket, original_stream.rtcp_socket
    lab.runtime.directory.replace(lab.roster)
    llm_context = LLMContext(platform="conversation", context=context, language="en", assistant="conversation", device_id=None)
    tasks = []
    try:
        for attempt in range(2 if fail_first else 1):
            transfer = next(tool for tool in current_call_tools(lab.hass, context) if tool.action == "transfer")
            task = asyncio.create_task(transfer.async_call(lab.hass, ToolInput(transfer.name,
                {"destination": "Browser group" if through_group else "Browser"}), llm_context))
            tasks.append(task)
            await wait_until(lambda: find_document_participant(session, endpoint.endpoint_id) is not None or task.done())
            assert find_document_participant(session, endpoint.endpoint_id) is not None, task.result()
            assert app.media is media and not media.closed.is_set() and not consumer.done()
            answer = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": endpoint.device_id, "call_id": session.call_id,
                "media_client_id": "target-client", "accept_video": False}, blocking=True, context=user_context))
            tasks.append(answer)
            document = await ready_audio(lab, endpoint.endpoint_id, "target-client", tasks,
                call_id=session.call_id, command=answer, ready=False)
            browser = document.socket
            assert not answer.done() and not task.done(), "Descriptor/welcome cannot substitute for READY"
            assert app.media is media and not media.closed.is_set()
            inject_failure = fail_first and attempt == 0
            failures = []
            with monkeypatch.context() as fault:
                if inject_failure:
                    flush = MediaConnection.flush
                    def fail_connection(connection):
                        flush(connection)
                        if any(isinstance(item.owner, PcmDuplexConnection) for item in connection.attachments):
                            failures.append(True)
                            raise RuntimeError("Injected browser consumer publication failure")
                    fault.setattr(MediaConnection, "flush", fail_connection)
                browser.send_ready()
                if inject_failure:
                    with pytest.raises((ServiceValidationError, RuntimeError)):
                        await asyncio.wait_for(answer, 2)
                    assert (await asyncio.wait_for(task, 2)).data == {"status": "not_answered", "resumed": True}
                else:
                    await asyncio.wait_for(answer, 2)
                    assert (await asyncio.wait_for(task, 2)).data == {"status": "connected"}
            if inject_failure:
                assert failures and session.control.application is app
                assert app.media is media and not media.closed.is_set() and media._attachment.current
                assert app.conversation.context is context and media._consumer_task is consumer and not consumer.done()
                assert media.audio_leg is audio_owner and audio_owner.stream is original_stream
                assert (original_stream.rtp_socket, original_stream.rtcp_socket) == original_sockets
                await asyncio.wait_for(document.owner.released.wait(), 2)
                continue
            assert session.control.application is None and media.closed.is_set() and consumer.done()
            assert app.conversation.detached
            connection = lab.calls.resource_for(session.call_id, "relay")
            recipient = find_document_participant(session, endpoint.endpoint_id)
            assert connection.connected and connection.left_media is audio_owner
            assert connection.right_media is document_audio_port(recipient)
            assert document_audio_port(recipient).document.current and not document.owner.released.is_set()
            assert (original_stream.rtp_socket, original_stream.rtcp_socket) == original_sockets
            fmt = client.dialog.send_format
            samples = fmt.audio_format.nominal_frame_bytes // 2
            for index in range(8):
                packet = rtp.RtpPacket(fmt.payload_type, index, index * fmt.rtp_timestamp_step, 992,
                    struct.pack(f"!{samples}h", *([2310] * samples)))
                audio.sendto(rtp.build_packet(packet), (client.dialog.remote_rtp_host, client.dialog.remote_rtp_port))
                await asyncio.sleep(float(fmt.frame_ms) / 1000)
            receive = parse_audio_format_token(browser.contracts[-1]["rx_format"])
            async with asyncio.timeout(2):
                while True:
                    pcm = decode_audio_frame(await browser.frames.get())
                    if any(pcm):
                        assert len(pcm) == receive.nominal_frame_bytes
                        assert all(abs(value - 2310) <= 1 for value in struct.unpack(f"<{len(pcm)//2}h", pcm)[-64:])
                        break
            capture = parse_audio_format_token(browser.contracts[-1]["tx_format"])
            # The SIP peer can still have packets from the previous ringing
            # attempt queued. Inspect a complete settled PCM quantum from the
            # newly attached document, including resampler rounding.
            while True:
                try:
                    audio.recv(4096)
                except BlockingIOError:
                    break
            async def send_document():
                while True:
                    browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                        data=encode_audio_frame(struct.pack(f"<{capture.nominal_frame_samples}h",
                            *([-1230] * capture.nominal_frame_samples)))))
                    await asyncio.sleep(capture.frame_ms / 1000)
            sender = asyncio.create_task(send_document())
            tasks.append(sender)
            try:
                async with asyncio.timeout(2):
                    while True:
                        packet = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
                        values = struct.unpack(f"!{len(packet.payload)//2}h", packet.payload)
                        if values and all(abs(value + 1230) <= 2 for value in values):
                            break
            finally:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
        await client.terminate()
        await asyncio.wait_for(session.terminated.wait(), 2)
        await drain_tasks(tasks)
        assert not lab.calls.sessions and not lab.runtime.media.owners_for("audio")
    finally:
        await client.terminate()
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_browser_assist_to_browser_keeps_the_original_socket_and_duplex_audio(
    queue_lab, monkeypatch, hass_admin_user,
):
    from homeassistant.helpers.llm import LLMContext, ToolInput
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    from .native_document_test_inputs import (register_documents, begin_call, answer_call,
        exchange_pcm, drain_tasks)
    lab = queue_lab
    phones = tuple(PhoneEndpoint(identity, identity, device_id="device-" + identity,
        kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio"}))
        for identity in ("source-browser", "waiting-browser", "target-browser"))
    user_context = await register_documents(lab, phones, hass_admin_user,
        ("source-client", "waiting-client", "target-client"))
    started = asyncio.Event()
    async def consume(_conversation, _conversation_id):
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(assist_runtime.AssistConversation, "_run_audio_turn", consume)
    lab.runtime.assist_config.update(assist_name="Assistant", assist_pipeline="preferred")
    lab.roster.append(RosterEntry("Assistant", extension="403", metadata={"virtual_endpoint": "assist_pipeline"}))
    lab.runtime.directory.replace(lab.roster)
    tasks, session = [], None
    try:
        session, source, initial = await begin_call(lab, phones[0], phones[1].name,
            "source-client", user_context, tasks, receive_video=False)
        await wait_until(lambda: find_document_participant(session, phones[1].endpoint_id) is not None)
        await answer_call(lab, session, phones[1], "waiting-client", user_context, tasks, accept_video=False)
        await initial
        source_leg = find_document_participant(session, phones[0].endpoint_id)
        original = source_leg, source_leg.driver, document_audio_port(source_leg), document_audio_port(source_leg).document
        grant = session.controllers.document_grant_for(source_leg.leg_id)
        route = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="Assistant",
            control_endpoint_id=phones[1].endpoint_id, on_failure="resume")
        assert (await asyncio.wait_for(asyncio.shield(route), 2)).committed_for(session)
        await asyncio.wait_for(started.wait(), 2)
        application = lab.calls.resource_for(session.call_id, "assist_application")
        media, context = application.media, application.conversation.context
        consumer = media._consumer_task
        assert media.audio_leg is original[2] and original[3].current
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports, "Document applications need no RTP loopback"
        llm_context = LLMContext(platform="conversation", context=context, language="en", assistant="conversation", device_id=None)
        for decline in (True, False):
            transfer = next(tool for tool in current_call_tools(lab.hass, context) if tool.action == "transfer")
            task = asyncio.create_task(transfer.async_call(lab.hass, ToolInput(transfer.name,
                {"destination": phones[2].name}), llm_context))
            tasks.append(task)
            await wait_until(lambda: find_document_participant(session, phones[2].endpoint_id) is not None)
            assert application.media is media and media.audio_leg is original[2] and original[3].current
            if decline:
                await lab.hass.services.async_call("voip_stack", "decline", {
                    "device_id": phones[2].device_id, "call_id": session.call_id,
                    "media_client_id": "target-client", "expected_generation": session.generation,
                    "dial_id": session.artifacts.dial_attempt.operation.operation_id}, blocking=True, context=user_context)
                assert (await task).data == {"status": "not_answered", "resumed": True}
                assert session.control.application is application and not application.conversation.detached
                assert application.conversation.context is context and media._consumer_task is consumer and not consumer.done()
            else:
                target = await answer_call(lab, session, phones[2], "target-client",
                    user_context, tasks, accept_video=False)
                assert (await task).data == {"status": "connected"}
        assert find_document_participant(session, phones[0].endpoint_id) is source_leg
        assert (source_leg, source_leg.driver, document_audio_port(source_leg), document_audio_port(source_leg).document) == original
        assert session.controllers.document_grant_for(source_leg.leg_id) is grant
        assert original[3].current and not source.owner.released.is_set()
        await exchange_pcm(source.socket, target.socket, 2310)
        await exchange_pcm(target.socket, source.socket, -1230)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        await lab.calls.terminate_call_wait(session.call_id,
            intent=legacy_intent_for(lab.calls.terminate_call_wait, "local_hangup"))
        await drain_tasks(tasks)
        assert not lab.calls.sessions and not lab.runtime.media.owners_for("audio")
    finally:
        if session is not None and session.live:
            await lab.calls.terminate_call_wait(session.call_id,
                intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_cleanup"))
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("sentence", ["chiama Marco", "chiama interno 205"])
async def test_authenticated_sip_call_to_assist_controls_only_caller_and_transfers_by_voice(
    queue_lab, monkeypatch, tmp_path, sentence
):
    """Use HA sentence recognition and a real authenticated loopback SIP source."""
    from dataclasses import replace
    from pathlib import Path
    from homeassistant.components.conversation.agent_manager import async_converse
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.setup import async_setup_component
    from custom_components.voip_stack.ha.assist.assist_intents import async_register_assist_intents
    from custom_components.voip_stack.ha.configuration.entry import config_entry
    from custom_components.voip_stack.ha.services.service_handlers import _handle_set_dnd_service

    lab = queue_lab
    hass = lab.hass
    hass.config.config_dir = str(tmp_path)
    path = Path("custom_sentences/it/voip_stack.yaml")
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_text((Path(__file__).parents[1] / "examples/home-assistant" / path).read_text())
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "conversation", {})
    async_register_assist_intents(hass)
    hass.services.async_register("voip_stack", "set_dnd", _handle_set_dnd_service)
    hass.config_entries.async_add_subentry(config_entry(hass), ConfigSubentry(
        subentry_type="phone", title="Source", unique_id="phone:source",
        data={"kind": "sip_account", "name": "Source", "username": "source", "extension": "601"}))
    lab.runtime.endpoints.update("source", device_id="device-source")
    lab.runtime.endpoints.update("bedroom0", name="Marco", extension="205")
    lab.roster[:] = [replace(row, name="Marco", extension="205") if row.id == "bedroom0" else row
                     for row in lab.roster]
    lab.runtime.directory.replace(lab.roster)
    client, _audio = await enter_assist(lab, monkeypatch, extension="1000")
    call_id = client.dialog_ids.call_id
    app = lab.calls.resource_for(call_id, "assist_application")
    context = app.conversation.context
    try:
        for text, value in (("attiva non disturbare", True), ("disattiva non disturbare", False)):
            response = await async_converse(hass, text, None, context, language="it")
            assert response.response.as_dict()["response_type"] == "action_done", response.response.as_dict()
            assert lab.runtime.endpoints.get("source").dnd is value
            assert not lab.runtime.endpoints.get("bedroom0").dnd
        response = await async_converse(hass, "Marco è presente", None, context, language="it")
        assert "registrato" in response.response.speech["plain"]["speech"]
        response = await async_converse(hass, sentence, None, context, language="it")
        assert response.response.as_dict()["response_type"] == "action_done", response.response.as_dict()
        await wait_for_bridge(lab, call_id)
        assert len(lab.phones[0].invites) == 1 and not lab.phones[1].invites
        assert app.conversation.detached
    finally:
        await client.terminate()
        await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("answer", [True, False])
async def test_assist_waits_for_the_last_group_destination(queue_lab, monkeypatch, answer):
    """The first refusal must not report a successful transfer or start a new turn."""
    from homeassistant.helpers.llm import ToolInput
    from custom_components.voip_stack.ha.assist.assist_call_tools import current_call_tools
    from .test_assist_profiles_ha import call_context

    lab = queue_lab
    lab.roster.append(RosterEntry("Dispatch", extension="1700", ha_bridge=True, metadata={
        "group_type": "ring", "members": ["bedroom0"], "step_timeout": 1, "ring_timeout": 1,
        "fallback_destination": "bedroom1"}))
    lab.runtime.directory.replace(lab.roster)
    lab.phones[0].final_status = 486
    lab.phones[1].auto_answer = False
    client, _ = await enter_assist(lab, monkeypatch)
    session = lab.calls.get_session(client.dialog.call_id)
    app = session.control.application
    context = app.conversation.context
    transfer = next(t for t in current_call_tools(lab.hass, context) if t.action == "transfer")
    task = asyncio.create_task(transfer.async_call(lab.hass,
        ToolInput(transfer.name, {"destination": "Dispatch"}), call_context(context)))
    try:
        await asyncio.wait_for(lab.phones[1].invited.wait(), 3)
        assert not task.done()
        lab.phones[1].final_status = 200 if answer else 486
        lab.phones[1].answer()
        result = await asyncio.wait_for(task, 3)
        assert result.data == ({"status": "connected"} if answer else {"status": "not_answered", "resumed": True})
        assert session.live
        assert (session.control.application is app) == (not answer)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await client.terminate()
        await wait_until(lambda: not lab.calls.sessions)
