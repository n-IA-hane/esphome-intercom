"""A forwarded local 302 stays inside the existing call and fork owner."""

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_for


import asyncio

import pytest
from homeassistant.config_entries import ConfigSubentry

from custom_components.voip_stack.ha.configuration.group_config import group_roster_entries, normalize_group_data
from custom_components.voip_stack.ha.configuration.store import config_entry

from .test_automation_originate_ha import assert_call_resources_released
from .test_local_redirect_ha import _redirect_phone, _sip_pcm, _source
from .test_trunk_route_outcomes_ha import (
    initial_ha_account, answer_route_document, connect_route_document,
    lab as lab,
    route_outcome_runtime as route_outcome_runtime,
)

pytestmark = pytest.mark.ha


def _add_group(lab, members):
    entry = config_entry(lab.hass)
    data = normalize_group_data({"kind": "ring", "name": "Redirect team",
        "members": members, "fallback": ""})
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="group", title=data["name"], unique_id="group:" + data["group_id"], data=data,
    ))
    lab.roster.extend(group_roster_entries(lab.hass, entry))
    lab.runtime.directory.replace(lab.roster)


@pytest.mark.parametrize("group", [False, True], ids=["account", "group"])
@pytest.mark.parametrize(("answered", "delayed"), [(False, False), (True, False), (True, True)],
                         ids=["ringing-source", "answered-source", "answered-source-delayed"])
async def test_forward_to_redirecting_account_preserves_the_source_and_pcm(lab, monkeypatch, group, answered, delayed):
    from custom_components.voip_stack.core import rtp
    from .support.answered_ringback import assert_italian_ringback, check_sip_progress

    lab.hass.config.country = "IT"
    target = lab.phones[1]
    target.auto_answer = not delayed
    initial = await initial_ha_account(lab)
    port = lab.runtime.transport_config["sip_port"]
    _redirect_phone(monkeypatch, lab.phones[0], [f"<sip:bedroom1@127.0.0.1:{port}>"])
    if group:
        _add_group(lab, ["bedroom0"])
    caller, audio = await _source(lab)
    try:
        assert await caller.invite(target="default", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3) == "ringing"
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        if answered:
            await answer_route_document(lab, initial, call_id)
            assert await caller.wait_for_final(timeout=3) == "in_call"
            source_leg = session.legs[caller.dialog_ids.call_id]
            assert source_leg.role == "caller" and source_leg.dialog is None
            assert source_leg.media is lab.calls.get_leg_media(call_id, caller.dialog_ids.call_id)
        task = await lab.runtime.forwarding.forward(call_id=call_id,
            destination="Redirect team" if group else "bedroom0", on_failure="terminate")
        if delayed:
            await asyncio.wait_for(target.invited.wait(), 2)
            async with asyncio.timeout(1):
                while True:
                    payload = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096)).payload
                    if any(payload):
                        assert_italian_ringback(payload, network=True)
                        break
            assert not task.done() and not target.answered.is_set()
            target.answer()
        await task
        if not answered:
            assert await caller.wait_for_final(timeout=3) == "in_call"
        assert caller.dialog is not None
        assert lab.calls.get_session(call_id) is session and session.live
        assert len(lab.phones[0].invites) == len(lab.phones[1].invites) == 1
        assert not lab.runtime.endpoints.require("bedroom0").active_call_id
        assert lab.runtime.endpoints.require("bedroom1").active_call_id == call_id
        if answered:
            await check_sip_progress(target, audio)
        await _sip_pcm(lab, caller, target, audio)
        assert caller.bye()
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.005)
        assert_call_resources_released(lab)
    finally:
        await caller.close()
        audio.close()


@pytest.mark.parametrize("expire", [False, True])
async def test_redirect_tries_separate_gruus_of_one_account_in_preference_order(lab, monkeypatch, expire):
    from dataclasses import replace

    from custom_components.voip_stack.core.sip import parse_sip_uri
    from custom_components.voip_stack.core.sip_gruu import GruuTokens
    from custom_components.voip_stack.ha.composition.routing import ring_group_fork
    from custom_components.voip_stack.pbx.dial.offers import DialDisposition, DialOutcome

    await initial_ha_account(lab)
    port = lab.runtime.transport_config["sip_port"]
    registrar = _integration_services(lab.hass).get("registrar")
    registrar._gruu_tokens = GruuTokens()
    first, = registrar.registered_contacts("bedroom1")
    first.instance_id, first.gruu_epoch = "desk", "first"
    second = registrar.registrations["other"] = replace(
        first, instance_id="mobile", gruu_epoch="second", capability_generation="other",
        source_port=6002, contact_uri="sip:bedroom1@127.0.0.1:6002")
    aor = parse_sip_uri(f"sip:bedroom1@127.0.0.1:{port}")
    desk, alias = registrar._gruu_tokens.issue(aor, first.instance_id, first.gruu_epoch)
    _, mobile = registrar._gruu_tokens.issue(aor, second.instance_id, second.gruu_epoch)
    _redirect_phone(monkeypatch, lab.phones[0], [f"<{desk}>", f"<{alias}>;q=0.8", f"<{mobile}>;q=0.5"])
    dial = ring_group_fork.async_dial_outbound_leg
    attempts = []

    async def busy(leg, **kwargs):
        if leg.endpoint_id != "bedroom1":
            return await dial(leg, **kwargs)
        attempts.append(str(leg.uri))
        if expire:
            second.gruu_epoch = "renewed"
        return DialOutcome(DialDisposition.BUSY)

    monkeypatch.setattr(ring_group_fork, "async_dial_outbound_leg", busy)
    caller, audio = await _source(lab)
    try:
        assert await caller.invite(target="default", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3) == "ringing"
        task = await lab.runtime.forwarding.forward(call_id=caller.dialog_ids.call_id,
            destination="bedroom0", on_failure="terminate")
        await asyncio.wait_for(task, 3)
        assert attempts == ([first.contact_uri] if expire else [first.contact_uri, second.contact_uri])
    finally:
        await caller.close()
        audio.close()


@pytest.mark.parametrize("late_registration", [False, True], ids=["document", "late-sip"])
async def test_forwarded_redirect_to_an_account_with_a_document(lab, monkeypatch, late_registration):
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries

    await initial_ha_account(lab)
    target = lab.runtime.endpoints.require("bedroom1")
    await lab.runtime.ha_bindings.async_set_popup_binding(lab.route_user.id, "redirect-target-card", target.endpoint_id, True)
    await connect_route_document(lab, target)
    registrar = _integration_services(lab.hass).get("registrar")
    for contact in registrar.registered_contacts(target.username):
        assert registrar.remove_contact(contact.flow_key)
    recompute_account_availability(lab.hass)
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    port = lab.runtime.transport_config["sip_port"]
    _redirect_phone(monkeypatch, lab.phones[0], [f"<sip:bedroom1@127.0.0.1:{port}>"])
    caller, audio = await _source(lab)
    try:
        assert await caller.invite(target="default", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3) == "ringing"
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        task = await lab.runtime.forwarding.forward(call_id=call_id, destination="bedroom0", on_failure="terminate")
        async with asyncio.timeout(3):
            while lab.runtime.browser_phone_states.get(target.endpoint_id, {}).get("state") != "ringing":
                await asyncio.sleep(.005)
        if late_registration:
            from .test_automation_originate_ha import register_shared_phone

            # The first INVITE may precede the new contact's OPTIONS response.
            phone = lab.phones[1]
            phone.capabilities = (
                b"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Mobile phone\r\n"
                b"c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 0 RTP/AVP 0\r\n"
                b"a=rtpmap:0 PCMU/8000\r\na=ptime:20\r\na=sendrecv\r\n"
            )

            def answer_pcmu():
                assert b"a=rtpmap:0 PCMU/8000" in phone.last_request.body
                port = phone.rtp_socket.getsockname()[1]
                body = phone.capabilities.replace(b"m=audio 0 ", f"m=audio {port} ".encode())
                phone.respond(phone.last_request, phone.remote, 200, body)
                phone.answered.set()

            monkeypatch.setattr(phone, "answer", answer_pcmu)
            await register_shared_phone(lab, 1, network=True)
        else:
            await answer_route_document(lab, target, call_id)
        async with asyncio.timeout(3):
            await task
        assert await caller.wait_for_final(timeout=3) == "in_call"
        assert lab.calls.get_session(call_id) is session
        assert not lab.runtime.endpoints.require("bedroom0").active_call_id
        assert lab.runtime.endpoints.require(target.endpoint_id).active_call_id == call_id
        assert len(lab.phones[1].invites) == int(late_registration)
        assert caller.bye()
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.005)
        assert_call_resources_released(lab)
    finally:
        await caller.close()
        audio.close()


@pytest.mark.parametrize("route", ["browser-account", "browser-group", "redirect-account", "redirect-group"])
async def test_selected_browser_offer_keeps_scope_through_sip_pickup(lab, monkeypatch, route):
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection

    await initial_ha_account(lab)
    target = lab.runtime.endpoints.require("bedroom1")
    await lab.runtime.ha_bindings.async_set_popup_binding(
        lab.route_user.id, "selected-browser", target.endpoint_id, True)
    await connect_route_document(lab, target)
    registrar = _integration_services(lab.hass).get("registrar")
    for contact in registrar.registered_contacts(target.username):
        assert registrar.remove_contact(contact.flow_key)
    recompute_account_availability(lab.hass)
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    port = lab.runtime.transport_config["sip_port"]
    if route.startswith("redirect"):
        _redirect_phone(monkeypatch, lab.phones[0], [f"<sip:bedroom1@127.0.0.1:{port}>"])
    if route.endswith("group"):
        _add_group(lab, ["bedroom1" if route == "browser-group" else "bedroom0"])
    destination = ("Redirect team" if route.endswith("group") else
        "bedroom1" if route == "browser-account" else "bedroom0")
    selected = DestinationSelection.collected(destination)
    caller, audio = await _source(lab)
    picker, picker_audio = await _source(lab, "selected-picker")
    task = None
    try:
        assert await caller.invite(target="default", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3) == "ringing"
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        origin, permissions = session.routing_origin, session.routing_permissions
        task = await lab.runtime.forwarding.forward(call_id=call_id, destination=destination,
            on_failure="terminate", selection=selected)
        async with asyncio.timeout(3):
            while (find_document_participant(session, target.endpoint_id) is None
                    or find_document_participant(session, target.endpoint_id).state != "ringing"):
                await asyncio.sleep(.005)
        offered = find_document_participant(session, target.endpoint_id)
        assert offered.selection is not None, "The selected HA offer lost its destination authority"
        assert offered.selection.scope is selected.scope
        assert offered.selection.source is selected.source
        assert offered.selection.destination == (target.endpoint_id if route.startswith("redirect") else destination)
        result = await picker.invite(target="pickup.bedroom1", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3)
        if result == "ringing":
            result = await picker.wait_for_final(timeout=3)
        assert result == "in_call"
        assert await caller.wait_for_final(timeout=3) == "in_call"
        await asyncio.gather(task, return_exceptions=True)
        replacement = session.legs[picker.dialog_ids.call_id]
        assert replacement.selection.scope is selected.scope
        assert replacement.selection.source is selected.source
        assert replacement.selection.destination == "selected-picker"
        assert lab.calls.get_session(call_id) is session and session.live
        assert session.routing_origin == origin
        assert session.routing_permissions.endpoint_ids >= permissions.endpoint_ids
        assert not target.active_call_id
        assert not lab.phones[1].invites
        picker_ended = asyncio.create_task(picker.wait_for_dialog_termination(timeout=3))
        await caller.terminate(timeout=1)
        assert await picker_ended == "remote_hangup"
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.005)
        assert_call_resources_released(lab)
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await caller.terminate(timeout=1)
        await picker.terminate(timeout=1)
        await caller.close()
        await picker.close()
        audio.close()
        picker_audio.close()


@pytest.mark.parametrize("redirect", [False, True], ids=["direct", "redirect"])
async def test_failed_forward_reclaims_original_account_before_resuming(lab, monkeypatch, redirect):
    initial = await initial_ha_account(lab)
    port = lab.runtime.transport_config["sip_port"]
    if redirect:
        _redirect_phone(monkeypatch, lab.phones[0], [f"<sip:bedroom1@127.0.0.1:{port}>"])
    lab.phones[1 if redirect else 0].final_status = 486
    caller, audio = await _source(lab)
    try:
        assert await caller.invite(target="default", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3) == "ringing"
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        original_dial = session.artifacts.dial_attempt
        task = await lab.runtime.forwarding.forward(call_id=call_id, destination="bedroom0", on_failure="resume")
        async with asyncio.timeout(3):
            while (session.artifacts.dial_attempt in {None, original_dial}
                    or initial.endpoint_id not in session.endpoint_claims
                    or lab.runtime.browser_phone_states[initial.endpoint_id]["state"] != "ringing"):
                await asyncio.sleep(.005)
        assert len(lab.phones[1].invites) == int(redirect)
        assert lab.calls.get_session(call_id) is session and session.live
        assert not lab.runtime.endpoints.require("bedroom0").active_call_id
        assert not lab.runtime.endpoints.require("bedroom1").active_call_id
        assert lab.runtime.endpoints.require(initial.endpoint_id).active_call_id == call_id
        assert lab.runtime.browser_phone_states[initial.endpoint_id]["state"] == "ringing"
        await answer_route_document(lab, initial, call_id)
        assert await caller.wait_for_final(timeout=3) == "in_call"
        result = await asyncio.wait_for(task, 3)
        assert result.status == "failed_resumed" and result.receipt.current
    finally:
        await caller.terminate(timeout=1)
        await caller.close()
        audio.close()


@pytest.mark.parametrize("blocked", ["busy", "dnd", "unbound"])
async def test_failed_forward_does_not_resume_an_ineligible_original_receiver(lab, blocked):
    initial = await initial_ha_account(lab)
    port = lab.runtime.transport_config["sip_port"]
    phone = lab.phones[0]
    phone.auto_answer = False
    caller, audio = await _source(lab)
    competing = None
    try:
        assert await caller.invite(target="default", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3) == "ringing"
        call_id = caller.dialog_ids.call_id
        previous_dial = lab.calls.get_session(call_id).artifacts.dial_attempt
        task = await lab.runtime.forwarding.forward(call_id=call_id, destination="bedroom0", on_failure="resume")
        await asyncio.wait_for(phone.invited.wait(), 3)
        await asyncio.wait_for(previous_dial.route_retirement.wait(), 3)
        assert not lab.runtime.endpoints.require(initial.endpoint_id).active_call_id
        if blocked == "busy":
            competing = lab.calls.upsert("competing-call", state="ringing", owner='browser_phone')
            lab.calls.claim_endpoint(competing.call_id, initial.endpoint_id, role="destination")
        elif blocked == "dnd":
            lab.runtime.endpoints.update(initial.endpoint_id, dnd=True)
        else:
            await lab.runtime.ha_bindings.async_set_popup_binding(
                lab.route_user.id, "ha-account-default", initial.endpoint_id, False)
            assert lab.runtime.browser_documents.withdraw(lab.route_documents[initial.endpoint_id])
        phone.respond(phone.last_request, phone.remote, 486)
        result = await task
        assert result.status == "ended"
        assert await caller.wait_for_final(timeout=3) not in {"in_call", "ringing", "timeout"}
        async with asyncio.timeout(3):
            while lab.calls.get_session(call_id) is not None:
                await asyncio.sleep(.005)
        assert lab.runtime.browser_phone_states[initial.endpoint_id]["state"] != "ringing"
        if competing is not None:
            assert competing.live
            assert lab.runtime.endpoints.require(initial.endpoint_id).active_call_id == competing.call_id
        else:
            assert not lab.runtime.endpoints.require(initial.endpoint_id).active_call_id
    finally:
        if competing is not None:
            await lab.calls.terminate_call_wait(competing.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_complete"))
        await caller.terminate(timeout=1)
        await caller.close()
        audio.close()


async def test_cancelling_forwarded_redirect_acknowledges_and_closes_late_answer(lab, monkeypatch):
    from custom_components.voip_stack.ha.composition.routing.local_redirect import LocalAccountRedirect

    release = LocalAccountRedirect.release_closed_account
    cleanup_failures = []

    def observed_release(self, endpoint_id):
        try:
            return release(self, endpoint_id)
        except Exception as error:
            cleanup_failures.append((endpoint_id, str(self.session.phase), str(error)))
            raise

    monkeypatch.setattr(LocalAccountRedirect, "release_closed_account", observed_release)
    await initial_ha_account(lab)
    port = lab.runtime.transport_config["sip_port"]
    _redirect_phone(monkeypatch, lab.phones[0], [f"<sip:bedroom1@127.0.0.1:{port}>"])
    lab.phones[1].auto_answer = False
    lab.phones[1].answer_on_cancel = True
    caller, audio = await _source(lab)
    try:
        assert await caller.invite(target="default", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3) == "ringing"
        call_id = caller.dialog_ids.call_id
        task = await lab.runtime.forwarding.forward(call_id=call_id, destination="bedroom0", on_failure="terminate")
        await asyncio.wait_for(lab.phones[1].invited.wait(), 3)
        await caller.terminate(timeout=1)
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(lab.phones[1].bye.wait(), 3)
        assert any(request.method == "ACK" for request in lab.phones[1].requests)
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(.005)
        assert_call_resources_released(lab)
        assert not cleanup_failures, cleanup_failures
    finally:
        await caller.close()
        audio.close()


async def test_failed_redirect_releases_target_while_an_original_group_offer_continues(lab, monkeypatch):
    from custom_components.voip_stack.ha.composition.routing import local_redirect
    from custom_components.voip_stack.drivers.sip import dial_participant
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from .test_automation_originate_ha import PHONE_PASSWORD

    close = dial_participant.async_close_outbound_leg
    follow = local_redirect.LocalAccountRedirect.follow
    cleanup_started = asyncio.Event()
    allow_cleanup = asyncio.Event()
    finished = asyncio.Event()

    async def observed_close(attempt, **kwargs):
        if attempt.endpoint_id == "bedroom1" and kwargs.get("bye_or_cancel"):
            cleanup_started.set()
            await allow_cleanup.wait()
        await close(attempt, **kwargs)

    async def observed_follow(self, *args):
        try:
            return await follow(self, *args)
        finally:
            finished.set()

    monkeypatch.setattr(dial_participant, "async_close_outbound_leg", observed_close)
    monkeypatch.setattr(local_redirect.LocalAccountRedirect, "follow", observed_follow)
    initial = await initial_ha_account(lab)
    port = lab.runtime.transport_config["sip_port"]
    _redirect_phone(monkeypatch, lab.phones[0], [f"<sip:bedroom1@127.0.0.1:{port}>"])
    lab.phones[1].final_status = 486
    _add_group(lab, ["bedroom0", "default"])
    caller, audio = await _source(lab)
    retry = None
    try:
        assert await caller.invite(target="Redirect team", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3) == "ringing"
        await asyncio.wait_for(lab.phones[1].invited.wait(), 3)
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        await asyncio.wait_for(cleanup_started.wait(), 3)
        from custom_components.voip_stack.pbx.call.phases import LegPhase
        (closing,) = [leg for leg in session.legs.values() if leg.endpoint_id == "bedroom1"]
        assert closing.phase is LegPhase.CLOSING
        assert lab.runtime.endpoints.require("bedroom1").active_call_id == call_id
        assert not finished.is_set()
        allow_cleanup.set()
        await asyncio.wait_for(finished.wait(), 3)
        assert session.live
        assert closing.closed and closing.leg_id not in session.legs
        assert not lab.runtime.endpoints.require("bedroom1").active_call_id
        assert lab.runtime.browser_phone_states[initial.endpoint_id]["state"] == "ringing"
        # A real second INVITE proves that the failed target is reusable while
        # the original group's independent browser offer remains live.
        lab.phones[1].final_status = 200
        retry = SipCallClient(local_ip="127.0.0.1", local_name="bedroom0",
            local_uri_user="bedroom0", username="bedroom0", password=PHONE_PASSWORD,
            local_sip_port=0, local_rtp_port=lab.phones[0].rtp_socket.getsockname()[1],
            supported_formats=[AudioFormat(16000, frame_ms=20)])
        result = await retry.invite(target="bedroom1", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3)
        if result == "ringing":
            result = await retry.wait_for_final(timeout=3)
        assert result == "in_call"
        assert len(lab.phones[1].invites) == 2
        assert lab.calls.get_session(call_id) is session and session.live
        assert lab.runtime.browser_phone_states[initial.endpoint_id]["state"] == "ringing"
        await retry.terminate(timeout=1)
        await answer_route_document(lab, initial, call_id)
        assert await caller.wait_for_final(timeout=3) == "in_call"
        assert lab.calls.get_session(call_id) is session
    finally:
        allow_cleanup.set()
        if retry is not None:
            await retry.terminate(timeout=1)
            await retry.close()
        await caller.terminate(timeout=1)
        await caller.close()
        audio.close()


@pytest.mark.parametrize("failed_endpoint,cancel_cleanup", [("bedroom1", False),
    ("bedroom1", True), ("bedroom0", False)],
    ids=["close-error", "cancelled-cleanup", "redirector-close-error"])
async def test_redirect_cleanup_error_releases_only_retired_claims(lab, monkeypatch, failed_endpoint, cancel_cleanup):
    from custom_components.voip_stack.ha.composition.routing import local_redirect
    from custom_components.voip_stack.drivers.sip import dial_participant

    initial = await initial_ha_account(lab)
    port = lab.runtime.transport_config["sip_port"]
    _redirect_phone(monkeypatch, lab.phones[0], [f"<sip:bedroom1@127.0.0.1:{port}>"])
    lab.phones[1].final_status = 486
    _add_group(lab, ["bedroom0", "default"])
    stopped = []
    final_cleanup = asyncio.Event()
    allow_cleanup = asyncio.Event()
    finished = asyncio.Event()
    follow_tasks = []
    follow_errors = []
    close = dial_participant.async_close_outbound_leg
    close_candidate = local_redirect.LocalAccountRedirect.close_candidate
    follow = local_redirect.LocalAccountRedirect.follow

    class BrokenRelay:
        async def stop(self):
            stopped.append(True)
            raise OSError("injected video relay stop failure")

    async def observed_close(attempt, **kwargs):
        if attempt.endpoint_id == failed_endpoint:
            attempt.video_relay = BrokenRelay()
        await close(attempt, **kwargs)

    async def observed_retirement(self, attempt, mode):
        # A CallLeg owns one memoized close operation, including its error.
        # Cancellation must target the redirect's final retirement barrier,
        # rather than require a second physical close of the same SIP leg.
        if attempt.endpoint_id == "bedroom1" and mode is local_redirect.LegCloseMode.CANCEL_OR_BYE:
            final_cleanup.set()
            if cancel_cleanup:
                await allow_cleanup.wait()
        await close_candidate(self, attempt, mode)

    async def observed_follow(self, *args):
        follow_tasks.append(asyncio.current_task())
        try:
            return await follow(self, *args)
        except BaseException as error:
            follow_errors.append(error)
            raise
        finally:
            finished.set()

    monkeypatch.setattr(dial_participant, "async_close_outbound_leg", observed_close)
    monkeypatch.setattr(local_redirect.LocalAccountRedirect, "close_candidate", observed_retirement)
    monkeypatch.setattr(local_redirect.LocalAccountRedirect, "follow", observed_follow)
    caller, audio = await _source(lab)
    try:
        assert await caller.invite(target="Redirect team", remote_host="127.0.0.1",
            remote_sip_port=port, timeout=3) == "ringing"
        call_id = caller.dialog_ids.call_id
        session = lab.calls.get_session(call_id)
        if cancel_cleanup:
            await asyncio.wait_for(final_cleanup.wait(), 3)
            # Repeated cancellation of this retired branch must not abandon
            # its cleanup or cancel the independent original browser offer.
            assert len(follow_tasks) == 1
            follow_tasks[0].cancel()
            await asyncio.sleep(0)
            follow_tasks[0].cancel()
            await asyncio.sleep(0)
            allow_cleanup.set()
        await asyncio.wait_for(finished.wait(), 3)
        assert stopped
        assert session.live and lab.calls.get_session(call_id) is session
        assert not lab.runtime.endpoints.require("bedroom0").active_call_id
        assert not lab.runtime.endpoints.require("bedroom1").active_call_id
        assert lab.runtime.endpoints.require(initial.endpoint_id).active_call_id == call_id
        assert lab.runtime.browser_phone_states[initial.endpoint_id]["state"] == "ringing"
        if failed_endpoint == "bedroom0":
            assert len(follow_errors) == 1 and isinstance(follow_errors[0], OSError)
            assert not lab.phones[1].invites
        else:
            assert not [error for error in follow_errors if not isinstance(error, asyncio.CancelledError)]
            assert bool(follow_errors) is cancel_cleanup
        await answer_route_document(lab, initial, call_id)
        assert await caller.wait_for_final(timeout=3) == "in_call"
        assert lab.calls.get_session(call_id) is session
    finally:
        allow_cleanup.set()
        await caller.terminate(timeout=1)
        await caller.close()
        audio.close()


@pytest.mark.parametrize("forwarded", [False, True], ids=["initial-group", "forwarded-group"])
async def test_redirect_does_not_republish_existing_browser_offers(lab, monkeypatch, forwarded):
    from homeassistant.core import callback
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    from custom_components.voip_stack.ha.automation.automation_routing import automation_event_type
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from .document_media_test_inputs import document_context
    from .test_ha_bindings_ha import dashboard

    await initial_ha_account(lab)
    declined = await initial_ha_account(lab, "card-a")
    waiting = await initial_ha_account(lab, "card-b")
    # This document's decline must leave no durable popup offer for its account.
    dashboard(lab.hass, {"views": [{"cards": [{
        "type": "custom:voip-stack-dashboard-card", "endpoint_id": declined.endpoint_id,
    }]}]})
    await lab.runtime.ha_bindings.async_reload()
    await lab.runtime.ha_bindings.async_set_popup_binding(
        lab.route_user.id, "ha-account-" + declined.endpoint_id, declined.endpoint_id, False)
    assert lab.runtime.ha_bindings.has_binding(declined.endpoint_id)
    assert not lab.runtime.ha_bindings.has_popup_binding(declined.endpoint_id)
    target = lab.runtime.endpoints.require("bedroom1")
    await lab.runtime.ha_bindings.async_set_popup_binding(lab.route_user.id, "redirect-target-card", target.endpoint_id, True)
    await connect_route_document(lab, target)
    registrar = _integration_services(lab.hass).get("registrar")
    for contact in registrar.registered_contacts(target.username):
        assert registrar.remove_contact(contact.flow_key)
    recompute_account_availability(lab.hass)
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    _add_group(lab, [declined.endpoint_id, waiting.endpoint_id, "bedroom0"])
    port = lab.runtime.transport_config["sip_port"]
    _redirect_phone(monkeypatch, lab.phones[0], [f"<sip:bedroom1@127.0.0.1:{port}>"], defer=True)
    caller, audio = await _source(lab)
    task = stop = None
    try:
        assert await caller.invite(target="default" if forwarded else "Redirect team",
            remote_host="127.0.0.1", remote_sip_port=port, timeout=3) == "ringing"
        call_id = caller.dialog_ids.call_id
        if forwarded:
            task = await lab.runtime.forwarding.forward(call_id=call_id, destination="Redirect team", on_failure="terminate")
        await asyncio.wait_for(lab.phones[0].invited.wait(), 3)
        lab.phones[0].last_request = lab.phones[0].invites[-1]
        async with asyncio.timeout(3):
            while lab.runtime.browser_phone_states.get(waiting.endpoint_id, {}).get("state") != "ringing":
                await asyncio.sleep(.005)
        assert lab.runtime.browser_phone_states[declined.endpoint_id]["state"] == "ringing"
        document = lab.route_documents[declined.endpoint_id]
        session = lab.calls.get_session(call_id)
        await lab.hass.services.async_call("voip_stack", "decline", {
            "device_id": declined.device_id, "call_id": call_id, "media_client_id": document.document_id,
            "expected_generation": session.generation, "dial_id": session.artifacts.dial_attempt.operation.operation_id,
        }, context=document_context(lab.runtime, declined.endpoint_id, document.document_id), blocking=True)
        async with asyncio.timeout(3):
            while lab.runtime.browser_phone_states[declined.endpoint_id]["state"] == "ringing":
                await asyncio.sleep(.005)
        assert lab.runtime.browser_phone_states[declined.endpoint_id]["state"] != "ringing"
        assert not lab.runtime.endpoints.require(declined.endpoint_id).active_call_id
        await lab.hass.async_block_till_done()
        events = []

        @callback
        def capture(event):
            events.append(dict(event.data))

        stop = lab.hass.bus.async_listen(CALL_EVENT, capture)
        lab.phones[0].redirect_response()
        async with asyncio.timeout(3):
            while lab.runtime.browser_phone_states.get(target.endpoint_id, {}).get("state") != "ringing":
                await asyncio.sleep(.005)
        await lab.hass.async_block_till_done()
        assert not [event for event in events if event.get("endpoint_id") == declined.endpoint_id
            and event.get("state") == "ringing"], events
        # An existing offer still receives state_changed projections when the
        # group changes. It must not become a new ringing occurrence.
        assert not [event for event in events if event.get("endpoint_id") == waiting.endpoint_id
            and automation_event_type(event) == "ringing"], events
        assert lab.runtime.browser_phone_states[declined.endpoint_id]["state"] != "ringing"
        assert lab.runtime.browser_phone_states[waiting.endpoint_id]["state"] == "ringing"
        assert lab.runtime.endpoints.require(target.endpoint_id).active_call_id == call_id
        session = lab.calls.get_session(call_id)
        assert {waiting.endpoint_id, target.endpoint_id} <= set(session.metadata["ring_endpoint_ids"])
        await answer_route_document(lab, waiting, call_id)
        assert await caller.wait_for_final(timeout=3) == "in_call"
        assert lab.calls.get_session(call_id) is session
    finally:
        if stop is not None:
            stop()
        await caller.terminate(timeout=1)
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await caller.close()
        audio.close()
