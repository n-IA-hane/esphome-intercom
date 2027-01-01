"""An accepted remote hold updates the existing passive phone subscription."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import json

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.ha.presentation.phone_state import phone_state
from custom_components.voip_stack.ha.presentation.browser_phone_data import _browser_phone_store
from tests.test_automation_originate_ha import lab as lab, assert_call_resources_released
from tests.test_phone_monitor_ha import subscribe
from tests.test_uas_video_rejected_audio_ha import Peer, media_socket, until
from .native_document_test_inputs import answer_call, drain_tasks, register_documents

pytestmark = pytest.mark.ha


class HoldPeer(Peer):
    def datagram_received(self, raw, address):
        message = sip.parse_message(raw)
        if message.status_code == 200 and message.header("CSeq").endswith(" INVITE"):
            self.answer = message
        super().datagram_received(raw, address)

    async def register(self, listener_port):
        from custom_components.voip_stack.core.sip_auth import build_digest_authorization

        uri = f"sip:127.0.0.1:{listener_port}"
        port = self.transport.get_extra_info("sockname")[1]
        authorization = ""
        for sequence in (1, 2):
            headers = [("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-hold-register-{sequence};rport"),
                ("From", "<sip:bedroom1@127.0.0.1>;tag=hold-registration"),
                ("To", "<sip:bedroom1@127.0.0.1>"), ("Call-ID", "hold-registration"),
                ("CSeq", f"{sequence} REGISTER"), ("Expires", "120"),
                ("Contact", f"<sip:bedroom1@127.0.0.1:{port}>")]
            if authorization:
                headers.append(("Authorization", authorization))
            self.transport.sendto(sip.build_request("REGISTER", uri, headers), ("127.0.0.1", listener_port))
            response = await asyncio.wait_for(self.responses.get(), 3)
            if response.status_code == 200:
                return
            assert response.status_code == 401
            authorization = build_digest_authorization(challenge_header=response.header("WWW-Authenticate"),
                username="bedroom1", password="isolated-test-only", method="REGISTER", uri=uri)
        raise AssertionError("Registration did not complete")

    async def offer(self, listener_port, sequence, direction, *, reject=False,
                    method="INVITE", extra_headers=(), audio_port=None):
        answer = self.answer
        uri = answer.header("To").split("<", 1)[1].split(">", 1)[0]
        port = self.transport.get_extra_info("sockname")[1]
        headers = [(name, answer.header(name)) for name in ("From", "To", "Call-ID")]
        headers += [("Via", f"SIP/2.0/UDP 127.0.0.1:{port};branch=z9hG4bK-hold-{sequence};rport"),
            ("CSeq", f"{sequence} {method}"), ("Content-Type", "application/sdp"),
            ("Contact", f"<sip:bedroom1@127.0.0.1:{port}>")]
        body = self.audio_sdp(audio_port or self.old_port, 20).replace("901 1", f"901 {sequence}")
        body = body.replace("a=sendrecv", f"a={direction}")
        if reject:
            body = body.replace("RTP/AVP 8", "RTP/AVP 110").replace("8 PCMA/8000", "110 unsupported/8000")
        self.transport.sendto(sip.build_request(method, uri, [*headers, *extra_headers], body.encode()),
            ("127.0.0.1", listener_port))
        async with asyncio.timeout(3):
            while True:
                response = await self.responses.get()
                if response.status_code >= 200 and response.header("CSeq") == f"{sequence} {method}":
                    break
        if method != "INVITE":
            return body, response
        ack = [(name, value) for name, value in headers if name not in {"CSeq", "Content-Type"}]
        ack.append(("CSeq", f"{sequence} ACK"))
        self.transport.sendto(sip.build_request("ACK", uri, ack), ("127.0.0.1", listener_port))
        return body, response


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "cancelled"])
async def test_remote_hold_resume_updates_existing_monitor(lab, tmp_path, monkeypatch, outcome, hass_admin_user):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.directory import directory_runtime
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.ha.configuration.store import config_entry

    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    phone = PhoneEndpoint(endpoint_id="hold-browser", device_id="hold-browser-device",
        name="Hold browser", username="hold-browser", kind=EndpointKind.BROWSER,
        availability="available", capabilities=frozenset({"audio", "dtmf"}))
    lab.runtime.endpoints.register(phone)
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="phone",
        title=phone.name, unique_id="phone:" + phone.endpoint_id,
        data={"kind": "browser", "name": phone.name, "username": phone.endpoint_id}))
    lab.roster[:] = await directory_runtime.async_refresh_directory(lab.hass)
    context = await register_documents(lab, (phone,), hass_admin_user, ("hold-test",))
    lab.runtime.endpoints.update("bedroom1", entity_ids={"sensor.hold_source"})
    monitor = subscribe(lab.hass, "sensor.hold_source")
    audio = media_socket()
    transport, peer = await lab.hass.loop.create_datagram_endpoint(
        lambda: HoldPeer(audio.getsockname()[1], audio.getsockname()[1], 0, "PCMA"), local_addr=("127.0.0.1", 0))
    port = lab.runtime.transport_config["sip_port"]
    await peer.register(port)
    registered = {row.contact_uri for row in _integration_services(lab.hass).get("registrar").registered_contacts("bedroom1")}
    assert f"sip:bedroom1@127.0.0.1:{transport.get_extra_info('sockname')[1]}" in registered
    invite = asyncio.create_task(peer.invite(phone.username, port))
    evidence = []
    tasks = []
    try:
        await until(lambda: invite.done() or _browser_phone_store(lab.hass, phone.endpoint_id).get("state") in {"incoming", "ringing"})
        if invite.done():
            await invite
        call_id = _browser_phone_store(lab.hass, phone.endpoint_id)["call_id"]
        session = lab.calls.get_session(call_id)
        await answer_call(lab, session, phone, "hold-test", context, tasks,
            accept_video=False)
        assert await invite == call_id
        initial_route = lab.calls.task_for(call_id, "forward")
        if initial_route is not None:
            await asyncio.shield(initial_route)
        connection = lab.calls.resource_for(call_id, "relay")
        await until(lambda: connection.video_upgrade.task is not None)
        await asyncio.shield(connection.video_upgrade.task)
        await lab.hass.async_block_till_done()
        initial = session.committed_state
        assert phone_state(lab.hass, "bedroom1")["state"] == "in_call"
        if outcome == "cancelled":
            entered, release = asyncio.Event(), asyncio.Event()
            manager = _integration_services(lab.hass).get("udp_listener")
            for endpoint in manager._dialog_endpoints():
                original = endpoint.on_media_update

                async def blocked(*args, original=original):
                    result = await original(*args)
                    entered.set()
                    await release.wait()
                    return result

                monkeypatch.setattr(endpoint, "on_media_update", blocked)
            pending = asyncio.create_task(peer.offer(port, 3, "sendonly"))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                assert phone_state(lab.hass, "bedroom1")["state"] == "in_call"
                assert session.committed_state == initial
                answer = peer.answer
                headers = [(name, answer.header(name)) for name in ("Via", "From", "To", "Call-ID")]
                headers.append(("CSeq", "4 BYE"))
                uri = answer.header("To").split("<", 1)[1].split(">", 1)[0]
                peer.transport.sendto(sip.build_request("BYE", uri, headers), ("127.0.0.1", port))
                await until(lambda: not lab.calls.sessions)
                release.set()
                _, response = await asyncio.wait_for(pending, 2)
                assert response.status_code == 487
                await lab.hass.async_block_till_done()
                assert not [item for _, event in monitor.events for item in event["phones"] if item["state"] == "held"]
                assert phone_state(lab.hass, "bedroom1")["state"] == "idle"
                assert_call_resources_released(lab)
                return
            finally:
                release.set()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        if outcome == "rejected":
            before = len(monitor.events)
            _, response = await peer.offer(port, 3, "sendonly", reject=True)
            assert response.status_code == 488
            await lab.hass.async_block_till_done()
            assert phone_state(lab.hass, "bedroom1")["state"] == "in_call"
            assert session.committed_state == initial
            assert len(monitor.events) == before
        for sequence, direction, expected in ((3, "sendonly", "held"), (4, "sendrecv", "in_call")):
            if outcome == "rejected":
                sequence += 2
            before = len(monitor.events)
            previous_sequence = session.committed_state.sequence
            previous_revision = monitor.events[-1][1]["revision"]
            connected_at = session.event_context.connected_at_epoch
            body, response = await peer.offer(port, sequence, direction)
            assert response.status_code == 200
            await lab.hass.async_block_till_done()
            fresh = phone_state(lab.hass, "bedroom1")
            delta = [item for _, event in monitor.events[before:] for item in event["phones"] if item["endpoint_id"] == "bedroom1"]
            evidence.append({"offer": body, "answer": response.body.decode(), "fresh": fresh, "delta": delta,
                "legs": [(leg.leg_id, leg.sip_call_id, leg.endpoint_id) for leg in session.legs.values()],
                "committed_before": repr(initial), "committed_after": repr(session.committed_state)})
            (tmp_path / "hold-monitor.json").write_text(json.dumps(evidence, indent=2) + "\n")
            assert fresh["state"] == expected
            assert delta and delta[-1]["state"] == expected, evidence
            assert len(delta) == 1
            assert delta[-1]["calls"][0]["held"] is (expected == "held")
            assert session.generation == initial.generation and session.state == "in_call"
            assert session.committed_state.sequence == previous_sequence + 1
            assert monitor.events[-1][1]["revision"] == previous_revision + 1
            assert session.event_context.connected_at_epoch == connected_at
        assert {row.contact_uri for row in _integration_services(lab.hass).get("registrar").registered_contacts("bedroom1")} == registered
        await lab.hass.services.async_call("voip_stack", "hangup", {"device_id": phone.device_id, "call_id": call_id}, blocking=True, context=context)
        await asyncio.wait_for(peer.bye.wait(), 2)
        await until(lambda: not lab.calls.sessions)
        await lab.hass.async_block_till_done()
        assert monitor.events[-1][1]["phones"][0]["state"] == "idle"
        assert_call_resources_released(lab)
    finally:
        monitor.subscriptions[20]()
        if not invite.done():
            invite.cancel()
        await asyncio.gather(invite, return_exceptions=True)
        for session in list(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        await drain_tasks(tasks)
        # This test explicitly stops the replacement SIP runtime. Withdraw its
        # document contacts while the projection still has that exact registry,
        # matching the normal entry/fixture shutdown order.
        lab.runtime.browser_documents.close()
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        transport.close()
        audio.close()
