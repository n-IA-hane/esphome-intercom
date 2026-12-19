"""Pickup retires only its native route-window session, retaining the real call."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests.terminal_test_inputs import legacy_intent_from

import asyncio

import pytest

from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError

from .test_automation_originate_ha import lab as lab
from .native_document_test_inputs import (
    answer_call, begin_call, connect_pair, drain_tasks, exchange_pcm,
    ready_audio, register_documents, until,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("mode,fail,fault", [
    ("parking", False, None), ("directed", False, None),
    ("parking", True, None), ("directed", True, None),
    ("parking", False, "cancel"), ("directed", False, "cancel"),
    ("parking", False, "new_generation"), ("directed", False, "new_generation"),
    ("directed", False, "canonical_offline"),
    ("directed", False, "canonical_dnd"),
    ("directed", False, "canonical_disabled"),
    ("directed", False, "canonical_stale_claim"),
])
async def test_native_pickup_retires_preliminary_session_and_preserves_parallel_call(
    lab, monkeypatch, hass_admin_user, mode, fail, fault,
):
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.ha.composition.parking import get_parking_lot
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.ha.runtime.entry import registration_data
    from custom_components.voip_stack.ha.configuration.store import config_entry

    occurrences = []

    # Observe publication on the HA loop before the pickup command returns.
    # An unmarked listener can still be queued in the executor at that point.
    @callback
    def observe(event):
        occurrences.append(dict(event.data))

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, observe)
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    phones = {}
    for name in ("route-a", "route-b", "route-c", "parallel-a", "parallel-b"):
        canonical = name == "route-c" and str(fault).startswith("canonical_")
        phones[name] = PhoneEndpoint(endpoint_id=name, username=name, name=name,
            device_id="device-" + name, kind=EndpointKind.SIP_ACCOUNT if canonical else EndpointKind.BROWSER,
            availability="unavailable" if canonical and fault == "canonical_disabled" else "offline" if canonical else "available",
            dnd=canonical and fault == "canonical_dnd", capabilities=frozenset({"audio", "dtmf"}))
    documents = {name: "document-" + name for name in phones}
    context = await register_documents(lab, tuple(phones.values()), hass_admin_user,
        tuple(documents.values()))
    tasks = []
    filters = registration_data(lab.hass).route_trigger_filters
    key = object()
    successors = []
    reached = asyncio.Event()
    rejected = fail or fault in {"canonical_dnd", "canonical_disabled", "canonical_stale_claim"}
    try:
        session, source_document, original_command = await begin_call(lab, phones["route-a"],
            "route-b", documents["route-a"], context, tasks, receive_video=False)
        await until(lambda: lab.runtime.browser_phone_states.get("route-b", {}).get("state") == "ringing",
            command=original_command)
        await original_command
        token = session.token
        source = find_document_participant(session, "route-a")
        source_identity = source, source.driver, source.media, document_audio_port(source)
        if mode == "parking":
            departing = await answer_call(lab, session, phones["route-b"], documents["route-b"],
                context, tasks, accept_video=False)
            await lab.hass.services.async_call("voip_stack", "park", {
                "device_id": "device-route-b"}, blocking=True, return_response=True, context=context)
            await until(lambda: departing.socket.closed)
            destination, picker = ("702" if fail else "701"), "route-b"
        else:
            destination, picker = "pickup." + ("route-c" if fail else "route-b"), "route-c"
        await register_documents(lab, (phones[picker],), hass_admin_user, ("pickup-owner",))
        if fault == "canonical_offline":
            lab.runtime.endpoints.update(picker, availability="offline")
        elif fault == "canonical_disabled":
            lab.runtime.endpoints.update(picker, availability="unavailable")
        if str(fault).startswith("canonical_"):
            assert lab.runtime.endpoints.require(picker).kind is EndpointKind.SIP_ACCOUNT
        parallel_session, parallel_documents = await connect_pair(lab,
            (phones["parallel-a"], phones["parallel-b"]),
            (documents["parallel-a"], documents["parallel-b"]), context, tasks,
            caller_receive=False, callee_accept=False)
        parallel_token = parallel_session.token
        parallel_legs = tuple(find_document_participant(parallel_session, name)
            for name in ("parallel-a", "parallel-b"))
        parallel_identity = tuple((leg, leg.driver, document_audio_port(leg), document_audio_port(leg).attachment)
            for leg in parallel_legs)
        filters[key] = {"destination": destination}
        if fault == "new_generation":
            from custom_components.voip_stack.ha.services import pickup as call_pickup
            module, name = call_pickup, "pickup_phone_call" if mode == "parking" else "pickup_browser"
            pickup = getattr(module, name)

            async def replace_preliminary(*args):
                preliminary, = (current for current in lab.calls.sessions.values()
                    if current.call_id not in {token.call_id, parallel_token.call_id})
                previous = preliminary.token
                recovered = await pickup(*args)
                await lab.calls.request_termination(previous.call_id,
                    legacy_intent_from(TerminationIntent, "test_route_replaced"), generation=previous.generation)
                successor = lab.calls.upsert(previous.call_id, state="connecting", owner="router")
                assert successor.generation != previous.generation
                successors.append(successor)
                return recovered

            monkeypatch.setattr(module, name, replace_preliminary)
        if fault in {"cancel", "canonical_stale_claim"}:
            from custom_components.voip_stack.ha.media import pickup_offers
            if mode == "parking":
                owner, name = lab.runtime, "pickup_route"
            else:
                owner, name = pickup_offers, "prepare_browser_pickup_offer"
            prepare = getattr(owner, name)

            async def interrupt_preparation(*args, **kwargs):
                admission = lab.calls.resource_for(token.call_id, "pickup")
                assert admission is not None and admission.token == token
                if fault == "cancel":
                    reached.set()
                    await asyncio.Event().wait()
                else:
                    lab.calls.release_resource(token.call_id, "pickup:" + token.call_id,
                        value=admission, generation=token.generation)
                return await prepare(*args, **kwargs)

            monkeypatch.setattr(owner, name, interrupt_preparation)
        pending = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
            "device_id": "device-" + picker, "destination": destination,
            "media_client_id": "pickup-owner", "receive_video": False}, blocking=True, context=context))
        tasks.append(pending)
        if fault == "cancel":
            await asyncio.wait_for(reached.wait(), 3)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        elif rejected:
            with pytest.raises((ServiceValidationError, ValueError)):
                await pending
        else:
            target_document = await ready_audio(lab, picker, "pickup-owner", tasks,
                call_id=token.call_id, command=pending)
            await pending
        assert lab.calls.get_session(token.call_id, generation=token.generation) is session
        assert lab.calls.get_session(parallel_token.call_id, generation=parallel_token.generation) is parallel_session
        assert parallel_session.live and parallel_session.state == "in_call"
        assert find_document_participant(parallel_session, "parallel-b").state == "in_call"
        assert tuple((leg, leg.driver, document_audio_port(leg), document_audio_port(leg).attachment)
            for leg in parallel_legs) == parallel_identity
        assert (source, source.driver, source.media, document_audio_port(source)) == source_identity
        # The LAB witness retained an otherwise empty router session here.
        assert set(lab.calls.sessions) == {token.call_id, parallel_token.call_id, *(s.call_id for s in successors)}
        assert all(successor.live for successor in successors)
        if not (rejected or fault):
            forwarded = [event for event in occurrences if event.get("reason") == "forwarded"
                and event.get("call_id") not in {token.call_id, parallel_token.call_id}]
            assert forwarded
            assert all(event["state"] == "idle" and event["type"] == "ended" for event in forwarded)
        if rejected or fault == "cancel":
            if mode == "parking":
                assert get_parking_lot(lab.hass).calls["701"].session is session
                assert get_parking_lot(lab.hass).calls["701"].claim is None
            else:
                assert find_document_participant(session, "route-b").state == "ringing"
        else:
            assert session.live and session.state == "in_call"
            assert session.endpoint_claims == {"route-a": "source", picker: "destination"}
            assert not get_parking_lot(lab.hass).calls
            assert source_document.media.frame_audio is document_audio_port(source)
            assert target_document.media.frame_audio is document_audio_port(find_document_participant(session, picker))
            await exchange_pcm(source_document.socket, target_document.socket, 7000)
            await exchange_pcm(target_document.socket, source_document.socket, 7000)
        await exchange_pcm(parallel_documents["parallel-a"].socket,
            parallel_documents["parallel-b"].socket, 5000)
    finally:
        unsubscribe()
        filters.pop(key, None)
        for current in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(current.call_id, legacy_intent_from(TerminationIntent, "test_done"), generation=current.generation)
        await drain_tasks(tasks)
