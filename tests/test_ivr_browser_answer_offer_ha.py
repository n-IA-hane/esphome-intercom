"""An answered IVR source can offer a distinct browser participation."""

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack.ha.composition.routing import call_forwarder
from custom_components.voip_stack.ha.automation.automation_call import bind_automation_policy
from custom_components.voip_stack.ha.composition.application_route import ApplicationRoute
from custom_components.voip_stack.ha.composition.forward_runtime import ForwardRuntime
from custom_components.voip_stack.ha.composition.routing.endpoint_dialing import EndpointDialer
from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
from custom_components.voip_stack.ha.services.service_handlers import _handle_sip_answer_service
from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.sip.signaling import uri_transport, enable_reused_tcp_connection
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from tests.browser_document_test_inputs import connect_browser
from tests.native_document_test_inputs import DocumentBoundary, ready_audio, until
from tests.test_automation_call import application as application
from tests.test_browser_application_rollback_ha import prepare_forward, audio_identity
from tests.test_browser_logical_availability_ha import open_browser_ws

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("completion", ["answer", "rollback_before_ready"])
async def test_answered_application_exposes_only_its_current_browser_dial_offer(
    application, monkeypatch, hass_admin_user, hass_ws_client, tmp_path, completion,
):
    app, registry, _peer, _released = application
    runtime = require_runtime_data(app.hass)
    # The application fixture omits outgoing I/O. Supply the maintained native
    # document/SIP adapters before it answers, without replacing Dial behavior.
    resolver = EndpointRouteResolver(app.hass, "127.0.0.1", 5060)
    dialer = EndpointDialer(app.hass, "127.0.0.1", runtime.transport_config,
        resolver, uri_transport, enable_reused_tcp_connection)
    runtime.application_route = ApplicationRoute(call_forwarder.bind_forward_admission(
        ForwardRuntime(app.hass, runtime.transport_config, "127.0.0.1", resolver,
            dialer.browser_legs_for_member, dialer.prepare_outbound_leg, runtime.plan), registry))
    bind_automation_policy(app, 30)
    app, registry, _playback, target, _events, unsubscribe, runtime = await prepare_forward(application)
    session, control = app.session, app.session.control
    original_audio = audio_identity(app.media.audio_leg)
    document_id = "answer-offer-document"
    for contact in runtime.browser_documents.documents_for(target.endpoint_id):
        runtime.browser_documents.withdraw(contact)
    entity = er.async_get(app.hass).async_get_or_create("event", "voip_stack", "ivr-target-call",
        config_entry=config_entry(app.hass), suggested_object_id="ivr_target_call")
    er.async_get(app.hass).async_get_or_create("event", "voip_stack", "voip_stack_call_event",
        config_entry=config_entry(app.hass), suggested_object_id="voip_stack_call")
    runtime.endpoints.update(target.endpoint_id, entity_ids=(entity.entity_id,))
    connect_browser(runtime, target.endpoint_id, document_id=document_id, user_id=hass_admin_user.id)
    assert runtime.browser_documents.count(target.endpoint_id) == 1
    recompute_account_availability(app.hass, (target.endpoint_id,))
    roster = [RosterEntry(target.endpoint_id, name=target.name, ha_bridge=True,
        metadata={"endpoint_id": target.endpoint_id, "endpoint_type": "browser", "local_ha": True})]
    # This fixture supplies the directory input, not a routing or answer result.
    monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_args: roster)
    runtime.directory = PhoneDirectory(roster)
    tasks, boundary, evidence = [], DocumentBoundary(), {}
    lab = SimpleNamespace(hass=app.hass, runtime=runtime, calls=registry)
    websocket = None
    try:
        assert session.answer_committed and session.control.application is app
        # A stale application presentation cannot manufacture a media offer.
        runtime.softphones[target.endpoint_id] = {"call_id": session.call_id,
            "state": "ringing", "direction": "incoming"}
        unoffered = _ha_softphone_state(app.hass, target.endpoint_id)
        assert not unoffered["can_answer"] and not unoffered["can_attach_media"]
        evidence["application_without_target_offer"] = unoffered
        websocket = await open_browser_ws(lab, hass_ws_client)
        await websocket.send_json({"id": 1, "type": "voip_stack/subscribe_ha_softphone_state",
            "endpoint_id": target.endpoint_id, "media_client_id": document_id})
        pushes = []
        evidence["subscription_pushes"] = pushes
        async with asyncio.timeout(3):
            while True:
                message = await websocket.receive_json()
                if message.get("type") == "event":
                    pushes.append(message["event"])
                elif message.get("id") == 1:
                    assert message["success"], message
                    break
        forward = await app.policy.call.forward(target.endpoint_id, ringing_timeout=10)
        await until(lambda: session.artifacts.dial_attempt is not None
            and bool(session.artifacts.dial_attempt.offers.pending), command=forward)
        dial = session.artifacts.dial_attempt
        pending = [offer for offer in dial.offers.pending.values()
            if offer.leg.endpoint_id == target.endpoint_id]
        target_legs = [leg for leg in session.legs.values() if leg.endpoint_id == target.endpoint_id]
        assert pending and any(leg.state == "ringing" for leg in target_legs)
        state = _ha_softphone_state(app.hass, target.endpoint_id)
        async with asyncio.timeout(3):
            while not any(push.get("state") == "ringing" and push.get("can_answer") for push in pushes):
                message = await websocket.receive_json()
                if message.get("type") == "event":
                    pushes.append(message["event"])
        first_offer = next(push for push in pushes if push.get("state") == "ringing" and push.get("can_answer"))
        evidence["first_offer_push"] = first_offer
        evidence.update(public_before=state, source_state=str(session.state),
            target_leg_states=[str(leg.state) for leg in target_legs],
            source_control_retained=session.control is control,
            source_audio_retained=audio_identity(app.media.audio_leg) == original_audio)
        model = Path(__file__).parents[1] / "custom_components/voip_stack/frontend/voip-stack-card-model.js"
        model_url = "data:text/javascript;base64," + base64.b64encode(model.read_bytes()).decode()
        node = await asyncio.create_subprocess_exec("node", "--input-type=module", "-e",
            "import {phoneCallPresentation} from " + json.dumps(model_url)
            + ";let input='';for await(const chunk of process.stdin)input+=chunk;"
            + "console.log(JSON.stringify(phoneCallPresentation(JSON.parse(input))));",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        stdout, _ = await node.communicate(json.dumps(state).encode())
        assert node.returncode == 0
        evidence["production_card_model"] = json.loads(stdout)
        call = ServiceCall(app.hass, "voip_stack", "answer", {
            "device_id": target.device_id, "call_id": session.call_id,
            "expected_generation": session.generation,
            "dial_id": dial.operation.operation_id, "media_client_id": document_id,
            "accept_video": False, "send_video": False,
        }, context=Context(user_id=hass_admin_user.id))
        answer = asyncio.create_task(_handle_sip_answer_service(call))
        tasks.append(answer)
        await ready_audio(lab, target.endpoint_id, document_id, tasks,
            call_id=session.call_id, command=answer, boundary=boundary, ready=False)
        assert session.control is control and session.control.application is app
        assert audio_identity(app.media.audio_leg) == original_audio
        evidence["normal_answer_waits_for_document_ready"] = not answer.done()
        if completion == "answer":
            boundary.send_ready()
            await asyncio.wait_for(answer, 3)
            result = await asyncio.wait_for(asyncio.shield(forward), 3)
            assert result.status == "connected" and session.control is not control
            evidence["normal_answer_completed"] = True
            evidence["application_replaced_only_at_bridge_commit"] = True
        else:
            boundary.force_close()
            outcome, = await asyncio.wait_for(asyncio.gather(answer, return_exceptions=True), 3)
            assert isinstance(outcome, Exception)
            result = await asyncio.wait_for(asyncio.shield(forward), 3)
            assert result.status == "failed_resumed"
            assert session.control is control and session.control.application is app
            assert audio_identity(app.media.audio_leg) == original_audio
            evidence["rollback_preserves_source_control_and_audio"] = True
        evidence["public_after"] = _ha_softphone_state(app.hass, target.endpoint_id)
        if completion == "rollback_before_ready":
            assert not evidence["public_after"]["can_answer"]
            assert not evidence["public_after"]["can_attach_media"]
        assert state["state"] == "ringing" and state["direction"] == "incoming"
        assert state["can_answer"], "The current Dial offer must be visible to its intended browser"
        assert evidence["production_card_model"]["incoming"]
        assert first_offer["dial_id"] == state["dial_id"] > 0, (
            "The first answerable push must already identify its current Dial", first_offer["dial_id"], state["dial_id"])
    finally:
        evidence["forward_outcome"] = repr(forward.result()) if "forward" in locals() and forward.done() and not forward.cancelled() else "pending"
        (tmp_path / "ANSWERED-IVR-BROWSER-OFFER.json").write_text(json.dumps(evidence, indent=2) + "\n")
        boundary.force_close()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if websocket is not None:
            await websocket.close()
        unsubscribe()
