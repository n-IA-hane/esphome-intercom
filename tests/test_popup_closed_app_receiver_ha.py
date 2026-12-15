"""An enabled popup receiver survives its frontend and awaits a real document.

The explicit owner contract distinguishes a durable popup opt-in from a saved
card alone. These native HA/loopback SIP tests do not qualify Android or audio.
"""

import asyncio
import json

from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.trigger import TriggerConfig
import pytest

from custom_components.voip_stack.trigger import VoipCallTrigger
from .document_media_test_inputs import connected_document, document_context
from .test_browser_logical_availability_ha import (
    assert_no_browser_media_owner,
    browser_snapshot,
    end_call,
    open_browser_ws,
    public_phone,
    resources,
    ws_request,
)
from .test_canonical_account_calls_ha import (
    canonical_browser as canonical_browser,
    lab as lab,
    logical_browser as logical_browser,
    registered_phones as registered_phones,
    trunks as trunks,
)

pytestmark = pytest.mark.ha


@pytest.fixture
async def closed_popup_receiver(canonical_browser, hass_ws_client):
    """Save the ordinary authenticated popup choice, then close its connection."""
    lab = canonical_browser
    binding_id = "closed-popup-receiver-20261207"
    client = await open_browser_ws(lab, hass_ws_client)
    saved = None
    try:
        saved, _ = await ws_request(client, "voip_stack/set_ha_popup_binding",
            binding_id=binding_id, endpoint_id=lab.browser_endpoint_id, enabled=True)
        assert saved["enabled"] is True
        assert saved["endpoint_id"] == lab.browser_endpoint_id
    finally:
        await client.close()
    await lab.hass.async_block_till_done()
    assert lab.runtime.browser_documents.count(lab.browser_endpoint_id) == 0
    # A new authenticated connection can read the durable opt-in without
    # announcing a browser terminal or retaining the old frontend connection.
    reader = await open_browser_ws(lab, hass_ws_client)
    try:
        persisted, _ = await ws_request(reader, "voip_stack/ha_popup_binding",
            binding_id=binding_id)
        assert persisted == saved
    finally:
        await reader.close()
    try:
        yield lab
    finally:
        await lab.runtime.ha_bindings.async_set_popup_binding(
            saved["user_id"], binding_id, lab.browser_endpoint_id, False)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 8}], indirect=True)
@pytest.mark.parametrize("response", [
    "answer_after_ready", "decline_without_frontend", "caller_cancel_then_open",
    "timeout_fallback", "first_sip_registration",
])
async def test_closed_popup_receiver_holds_incoming_call_until_its_response(
    closed_popup_receiver, registered_phones, hass_ws_client, hass_admin_user,
    response, tmp_path, record_property, monkeypatch, caplog,
):
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.drivers.sip.sip_listener import SipUdpEndpoint

    lab = closed_popup_receiver
    caller, unavailable, noanswer = registered_phones
    endpoint = lab.browser_endpoint_id
    if response == "first_sip_registration":
        from .test_shared_account_fork_ha import provision_shared_account, registered_handsets
        from custom_components.voip_stack.ha.runtime.entry import sip_registrar

        provision_shared_account(lab)
        assert not sip_registrar(lab.hass).registered_contacts(lab.browser_subentry.data["username"])
    client = answer = None
    received = []
    sent_responses = []
    state_transitions = []
    original_send_response = SipUdpEndpoint._send_response_bytes

    def trace_response(listener, raw, address, status, reason):
        sent = original_send_response(listener, raw, address, status, reason)
        message = sip.parse_message(raw)
        sent_responses.append({"status": status, "sent": sent,
            "call_id": message.header("Call-ID"), "cseq": message.header("CSeq")})
        return sent

    monkeypatch.setattr(SipUdpEndpoint, "_send_response_bytes", trace_response)
    subject = VoipCallTrigger(lab.hass,
        TriggerConfig("voip_stack.call_received", options={"destination": "Casa"}))

    def observe(payload, _description, _context):
        received.append(dict(payload["call"]))
        done = lab.hass.loop.create_future()
        done.set_result(None)
        return done

    detach = await subject.async_attach_runner(observe)
    try:
        before = await public_phone(lab)
        assert lab.runtime.browser_documents.count(endpoint) == 0
        assert_no_browser_media_owner(lab)
        await asyncio.to_thread(caller.command,
            f'/dial sip:221@127.0.0.1:{lab.runtime.transport_config["sip_port"]}')
        # Observe both the intended recipient and independent fallback UAs.
        # This retains a wire-backed RED even when the current offline gate
        # diverts the call before the account can produce its ringing state.
        try:
            async with asyncio.timeout(4):
                while True:
                    ringing = await public_phone(lab)
                    if not state_transitions or ringing["state"] != state_transitions[-1]:
                        state_transitions.append(ringing["state"])
                    if (ringing["state"] == "ringing"
                            or "Incoming call" in unavailable.read()
                            or "Call established" in caller.read()):
                        break
                    await asyncio.sleep(.01)
        except TimeoutError:
            sessions = []
            for session in lab.calls.sessions.values():
                dial = session.artifacts.dial_attempt
                sessions.append({"call_id": session.call_id, "generation": session.generation,
                    "state": str(session.state), "endpoint_claims": dict(session.endpoint_claims),
                    "legs": [{"id": leg.leg_id, "endpoint_id": leg.endpoint_id,
                        "kind": str(leg.kind), "role": leg.role, "phase": str(leg.phase),
                        "state": str(leg.state), "media_client_id": leg.media_client_id,
                        "driver": type(leg.driver).__name__ if leg.driver else None}
                        for leg in session.legs.values()],
                    "dial": None if dial is None else {"accepting": dial.accepting,
                        "pending": [{"key": key, "started": offer.started,
                            "closed": offer.closed, "popup_pending": offer.leg.popup_pending,
                            "presence_record": offer.leg.presence_record is not None,
                            "response_done": offer.response.done(),
                            "participant": offer.participant.leg_id if offer.participant else None,
                            "outcome_reason": offer.outcome.reason if offer.outcome else None}
                            for key, offer in dial.offers.pending.items()]}})
            diagnostic = {"captured_before_cleanup": True, "last_public_phone": ringing,
                "state_transitions": state_transitions, "sessions": sessions,
                "sip_responses": sent_responses, "caller_console": caller.read(),
                "call_received": received, "resources": resources(lab),
                "exception_logs": [{"name": record.name, "message": record.getMessage(),
                    "exception": str(record.exc_info[1]) if record.exc_info else None}
                    for record in caplog.records if record.levelno >= 30]}
            (tmp_path / "ringing-timeout-before-cleanup.json").write_text(
                json.dumps(diagnostic, indent=2) + "\n")
            raise
        # The phone projection and native automation runner are separate HA deliveries.
        await lab.hass.async_block_till_done()
        witness = {
            "popup_references": lab.runtime.ha_bindings.references(endpoint),
            "connected_documents": lab.runtime.browser_documents.count(endpoint),
            "before_availability": before["availability"],
            "observed_phone": ringing,
            "unavailable_fallback_received_invite": "Incoming call" in unavailable.read(),
            "unavailable_fallback_answered": "Call established" in unavailable.read(),
            "noanswer_fallback_received_invite": "Incoming call" in noanswer.read(),
            "call_received": received,
        }
        (tmp_path / "closed-popup-receiver-witness.json").write_text(
            json.dumps(witness, indent=2) + "\n")
        record_property("closed_popup_receiver_witness", json.dumps(witness))
        assert before["availability"] == "available", witness
        assert ringing["state"] == "ringing", witness
        assert lab.runtime.browser_documents.count(endpoint) == 0
        assert "Incoming call" not in unavailable.read()
        assert "Incoming call" not in noanswer.read()
        assert "Call established" not in caller.read()
        assert_no_browser_media_owner(lab)
        call_id = ringing["calls"][0]["call_id"]
        generation = ringing["calls"][0]["generation"]
        assert [(event["call_id"], event["generation"]) for event in received] == [(call_id, generation)]

        if response == "first_sip_registration":
            # The incoming-call trigger is the wakeup boundary. There was no
            # SIP contact or connected document before it fired.
            async with registered_handsets(lab, tmp_path, count=1) as (handset,):
                await asyncio.to_thread(handset.wait_for, "Incoming call", 4)
                await asyncio.to_thread(handset.command, "/accept")
                await asyncio.to_thread(caller.wait_for, "Call established", 3)
                await asyncio.to_thread(handset.wait_for, "Call established", 3)
                connected = await public_phone(lab)
                assert connected["state"] == "in_call"
                assert connected["calls"][0]["call_id"] == call_id
                assert connected["calls"][0]["generation"] == generation
                assert lab.runtime.browser_documents.count(endpoint) == 0
                assert_no_browser_media_owner(lab)
                await end_call(lab, caller)
                await lab.hass.async_block_till_done()
                assert len(received) == 1
        elif response == "decline_without_frontend":
            # The native HA API remains supported independently of the
            # notification recipe, whose only public action is Answer.
            await lab.hass.services.async_call("voip_stack", "decline", {
                "device_id": "browser-casa", "call_id": call_id,
                "expected_generation": generation,
            }, context=Context(user_id=hass_admin_user.id), blocking=True)
            await asyncio.to_thread(caller.wait_for, "603", 3)
            assert "Call established" not in caller.read()
            assert lab.runtime.browser_documents.count(endpoint) == 0
        elif response == "caller_cancel_then_open":
            await end_call(lab, caller)
            assert lab.runtime.browser_documents.count(endpoint) == 0
            client = await open_browser_ws(lab, hass_ws_client)
            document_id = "popup-opened-after-caller-cancel"
            await ws_request(client, "voip_stack/subscribe_browser_terminal",
                endpoint_id=endpoint, document_id=document_id, connection_epoch=1)
            ended = await browser_snapshot(client, endpoint)
            assert ended["state"] == "idle"
            assert not ended["can_answer"]
            with pytest.raises(ServiceValidationError):
                await lab.hass.services.async_call("voip_stack", "answer", {
                    "device_id": "browser-casa", "call_id": call_id,
                    "expected_generation": generation, "dial_id": ended["dial_id"],
                    "media_client_id": document_id,
                }, blocking=True, context=document_context(lab.runtime, endpoint, document_id))
            assert lab.calls.get_session(call_id) is None
            assert "Call established" not in caller.read()
            assert_no_browser_media_owner(lab)
        elif response == "timeout_fallback":
            session = lab.calls.get_session(call_id)
            assert session is not None
            old_dial_id = session.artifacts.dial_attempt.operation.operation_id
            timeout = lab.browser_subentry.data["call_policy"]["ringing_timeout"]
            assert timeout == 8
            # Ignoring or swiping away a notification sends no call command.
            # Observe the actual recipient through half its configured deadline.
            midpoint = lab.hass.loop.time() + timeout / 2
            while lab.hass.loop.time() < midpoint:
                waiting = await public_phone(lab)
                assert waiting["state"] == "ringing"
                assert waiting["calls"][0]["call_id"] == call_id
                assert waiting["calls"][0]["generation"] == generation
                assert "Call established" not in caller.read()
                assert "Call established" not in unavailable.read()
                assert "Call established" not in noanswer.read()
                assert lab.runtime.browser_documents.count(endpoint) == 0
                await asyncio.sleep(.01)
            # This independent auto-answering UA can establish a dialog only
            # after it receives the real No Answer fallback INVITE.
            await asyncio.to_thread(noanswer.wait_for, "Call established", timeout + 2)
            await asyncio.to_thread(caller.wait_for, "Call established", 3)
            assert "Call established" not in unavailable.read()
            assert lab.calls.get_session(call_id) is session
            assert session.generation == generation and session.answer_committed
            assert any(leg.endpoint_id == "transfer_c" and leg.driver is not None
                and leg.driver.answered for leg in session.legs.values())
            client = await open_browser_ws(lab, hass_ws_client)
            document_id = "popup-opened-after-noanswer-fallback"
            await ws_request(client, "voip_stack/subscribe_browser_terminal",
                endpoint_id=endpoint, document_id=document_id, connection_epoch=1)
            obsolete = await browser_snapshot(client, endpoint)
            assert obsolete["state"] == "idle" and not obsolete["can_answer"]
            with pytest.raises(ServiceValidationError):
                await lab.hass.services.async_call("voip_stack", "answer", {
                    "device_id": "browser-casa", "call_id": call_id,
                    "expected_generation": generation, "dial_id": old_dial_id,
                    "media_client_id": document_id,
                }, blocking=True, context=document_context(lab.runtime, endpoint, document_id))
            assert lab.calls.get_session(call_id) is session and session.answer_committed
            assert caller.read().count("Call established") == 1
            assert noanswer.read().count("Call established") == 1
            assert_no_browser_media_owner(lab)
        else:
            # Only the arriving frontend creates a real authenticated document.
            # The existing Dial offer must retain this same call and generation.
            document_id = "popup-opened-after-notification"
            client = await open_browser_ws(lab, hass_ws_client)
            await ws_request(client, "voip_stack/subscribe_browser_terminal",
                endpoint_id=endpoint, document_id=document_id, connection_epoch=1)
            joined = await browser_snapshot(client, endpoint)
            assert joined["state"] == "ringing" and joined["call_id"] == call_id
            assert joined["generation"] == generation
            answer = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": "browser-casa", "call_id": call_id,
                "expected_generation": generation, "dial_id": joined["dial_id"],
                "media_client_id": document_id,
            }, blocking=True, context=document_context(lab.runtime, endpoint, document_id)))
            async with connected_document(lab, endpoint, document_id,
                    command=answer, call_id=call_id, ready=False) as media:
                assert not answer.done(), "SIP answer must wait for actual audio READY"
                assert "Call established" not in caller.read()
                media.socket.send_ready()
                await asyncio.wait_for(answer, 3)
                await asyncio.to_thread(caller.wait_for, "Call established", 3)
                connected = await public_phone(lab)
                assert connected["state"] == "in_call"
                assert connected["calls"][0]["call_id"] == call_id
                assert connected["calls"][0]["generation"] == generation
                await lab.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": "browser-casa", "call_id": call_id,
                    "expected_generation": generation,
                }, context=Context(user_id=hass_admin_user.id), blocking=True)
    finally:
        detach()
        if answer is not None:
            if not answer.done():
                answer.cancel()
            await asyncio.gather(answer, return_exceptions=True)
        if client is not None:
            await client.close()
        await end_call(lab, caller)
        assert resources(lab)["call_scoped_quiescent"]
        if response == "timeout_fallback":
            await lab.hass.async_block_till_done()
            final = resources(lab)
            record_property("timeout_fallback_cleanup", json.dumps(final["resource_counts"]))
            assert not any(final["resource_counts"].values()), final
