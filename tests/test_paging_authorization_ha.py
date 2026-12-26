"""Paging authority comes from verified ingress, never a phonebook name."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_for


from types import SimpleNamespace
import asyncio
import json

import pytest
from homeassistant.core import callback

from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.core import sip

from .test_queue_call_ha import lab as lab, trunks as trunks, queue_lab as queue_lab
from .test_sip_capabilities_ha import wait_until

pytestmark = pytest.mark.ha


async def prepare_paging(lab):
    from custom_components.voip_stack.ha.composition.paging_runtime import PagingRuntime
    from custom_components.voip_stack.ha.configuration.paging_config import paging_group_entries
    from custom_components.voip_stack.ha.sip.trunk_runtime import async_stop_sip_trunk
    await async_stop_sip_trunk(lab.hass)
    lab.runtime.trunk_configs.clear()
    lab.runtime.trunk_config = {}
    lab.runtime.default_trunk_id = ""
    identity = "780e47a5b85c4563a3390db63be9fd3f"
    data = {"paging_group_id": identity, "name": "Paging", "extension": "402",
            "members": ["bedroom0", "bedroom1"], "answer_timeout": 1, "timeout": 10}
    entry = SimpleNamespace(subentries={identity: SimpleNamespace(subentry_type="paging", subentry_id=identity, data=data)})
    owner = PagingRuntime(lab.hass, entry)
    _integration_services(lab.hass).adopt("paging", owner, closer=owner.close)
    lab.roster.extend(paging_group_entries(entry))
    for phone in lab.phones:
        phone.direction = "recvonly"
    return owner


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("name,address", [("Source", "127.0.0.3"), ("Unknown", "127.0.0.3")])
async def test_unidentified_origin_never_acquires_named_phone_or_pages(queue_lab, name, address):
    await assert_unidentified_paging_origin(queue_lab, name, address, authenticated=False)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("name", ["Source", "Unknown"])
async def test_authenticated_account_cannot_impersonate_a_paging_origin(queue_lab, name):
    await assert_unidentified_paging_origin(queue_lab, name, "127.0.0.3", authenticated=True)


async def assert_unidentified_paging_origin(lab, name, address, *, authenticated):
    owner = await prepare_paging(lab)
    claims = []
    remove = lab.runtime.endpoints.subscribe(lambda event: claims.append(event.endpoint.active_call_id)
        if event.endpoint.endpoint_id == "source" and event.endpoint.active_call_id else None)
    client, _audio = await lab.caller(name, address, authenticate=authenticated,
        account_endpoint_id="bedroom1" if authenticated else None)
    try:
        result = await client.invite(target="402", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3, audio_direction="sendonly")
        if result == "ringing":
            await client.wait_for_final(timeout=3)
        assert client.last_sip_status_code == (403 if authenticated else 401)
        assert not claims
        assert not owner.jobs
        assert all(not phone.invites for phone in lab.phones)
    finally:
        remove()
        await client.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_verified_static_phone_can_page_without_changing_autoanswer(queue_lab):
    lab = queue_lab
    owner = await prepare_paging(lab)
    client, _audio = await lab.caller()
    result = await client.invite(target="402", remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3, audio_direction="sendonly")
    if result == "ringing":
        result = await client.wait_for_final(timeout=3)
    assert result == "in_call"
    session = lab.calls.get_session(client.dialog_ids.call_id)
    assert session.metadata["source_endpoint_id"] == "source"
    assert all(len(phone.invites) == 1 and phone.invites[0].header("Answer-Mode") == "Auto" for phone in lab.phones)
    await client.terminate()
    await asyncio.wait_for(session.terminated.wait(), 3)
    assert not owner.jobs and not lab.calls.sessions


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("group_name", ["Pagingtest", 'Paging "test" \\ Upstairs'])
async def test_named_live_paging_preserves_group_display_and_caller_identity(queue_lab, group_name, tmp_path):
    from custom_components.voip_stack.ha.configuration.paging_config import normalize_paging_group, paging_group_entries
    from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    from custom_components.voip_stack.ha.web import audio_ws_view
    from custom_components.voip_stack.pbx.plan.directory import DirectoryService
    from .browser_document_test_inputs import connect_browser
    from .test_browser_paging_ha import Browser, _answer
    from .test_automation_originate_ha import assert_call_resources_released

    lab = queue_lab
    owner = await prepare_paging(lab)
    record = next(iter(owner.entry.subentries.values()))
    record.data = normalize_paging_group({**record.data, "name": group_name}, identity=record.subentry_id)
    lab.roster[:] = [row for row in lab.roster if row.id != "paging:" + record.subentry_id]
    lab.roster.extend(paging_group_entries(owner.entry))
    lab.runtime.directory.replace(lab.roster)
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    phone_record = next(row for row in entry.subentries.values()
        if row.subentry_type == "phone" and row.data.get("username") == "bedroom0")
    lab.hass.config_entries.async_update_subentry(entry, phone_record, data={**phone_record.data,
        "ha_bindings": [{"source": "migration", "reference": "legacy_ha_phone:paging-display"}]})
    bindings = lab.runtime.ha_bindings = HaCardBindings(lab.hass, entry, lab.runtime, lambda _changed: None)
    await bindings.async_start()
    connect_browser(lab.runtime, "bedroom0", document_id="paging-display-browser")
    recompute_account_availability(lab.hass)
    lab.runtime.endpoints.update("source", name="Casa")
    for phone in lab.phones:
        phone.auto_answer = False
    client, _audio = await lab.caller()
    client.local_name = "Casa"
    browser, worker, parent = Browser(), None, None
    evidence = {"group_name": group_name, "parent_caller": "Casa", "recipients": []}
    try:
        progress = await client.invite(target="402", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3, audio_direction="sendonly")
        assert progress == "ringing"
        await wait_until(lambda: bool(_account_state(lab.hass, "bedroom0").get("call_id")))
        offered = _account_state(lab.hass, "bedroom0")
        parent = lab.calls.get_session(client.dialog_ids.call_id)
        recipient = lab.calls.get_session(offered["call_id"])
        output = await _answer(lab, lab.runtime.endpoints.require("bedroom0"), recipient,
            document_id="paging-display-browser")
        media = audio_ws_view._active_softphone_media_session(lab.hass, "bedroom0",
            document_id="paging-display-browser")
        output.playback.attach(browser)
        worker = asyncio.create_task(audio_ws_view._run_audio_session(lab.hass, browser, media,
            endpoint_id="bedroom0", playback=output.playback))
        browser.ready()
        await asyncio.wait_for(output.answer_task, 2)
        for phone in lab.phones:
            await asyncio.wait_for(phone.invited.wait(), 2)
            phone.answer()
        assert await client.wait_for_final(timeout=3) == "in_call"
        job = next(iter(owner.jobs.values()))
        assert parent.caller == "Casa" and parent.callee == group_name
        assert job.live_application.contact.service_identity(DirectoryService.PAGING) == record.subentry_id
        assert recipient.metadata["announcement_id"] == job.identity
        assert offered["audio_direction"] == "recvonly" and offered["answer_mode"] == "auto"
        assert client.local_uri_user == "source"
        for phone in lab.phones:
            request = phone.invites[-1]
            wire_identity = sip.parse_sip_uri(sip.name_addr_uri(request.header("From")))
            assert wire_identity.user == "Announcement"
            assert request.header("Answer-Mode") == "Auto"
            assert sip.parse_sip_uri(request.uri).user in {"bedroom0", "bedroom1"}
            evidence["recipients"].append({"from": request.header("From"), "uri": request.uri,
                "display_name": sip.name_addr_display_name(request.header("From"))})
        evidence.update(ha_caller=offered["caller"], application_name=output.application.contact.display_name,
                        child_caller=recipient.caller, parent_caller=parent.caller, parent_callee=parent.callee)
        assert offered["caller"] == recipient.caller == output.application.contact.display_name == group_name
        from custom_components.voip_stack.ha.presentation.phone_state import phone_state, phone_state_dto
        row = phone_state(lab.hass, "bedroom0")
        assert phone_state_dto(row, peer_readable=lambda _: True, hass=lab.hass)["calls"][0]["paging_speaker"] == "Casa"
        assert "paging_speaker" not in phone_state_dto(row, peer_readable=lambda _: False, hass=lab.hass)["calls"][0]
        escaped = group_name.replace("\\", "\\\\").replace('"', '\\"')
        for item in evidence["recipients"]:
            assert item["display_name"] == group_name
            assert item["from"].startswith(f'"{escaped}" <sip:Announcement@')
    finally:
        await client.terminate()
        if parent is not None:
            await asyncio.wait_for(parent.terminated.wait(), 3)
        await owner.close()
        browser.force_close()
        if worker is not None:
            await asyncio.wait_for(worker, 3)
        await bindings.async_close()
        lab.runtime.ha_bindings = None
        assert_call_resources_released(lab)
        (tmp_path / "paging-display-evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_paging_without_recipients_releases_the_job_and_parent_session(queue_lab, monkeypatch):
    lab = queue_lab
    owner = await prepare_paging(lab)
    for phone in lab.phones:
        phone.final_status = 486
    client, _audio = await lab.caller()
    responses = []
    terminal = []
    receive = client.protocol.datagram_received

    @callback
    def observe_terminal(event):
        if (event.data.get("call_id") == client.dialog_ids.call_id
                and event.data.get("type") in {"ended", "missed", "failed"}):
            terminal.append(dict(event.data))

    remove_terminal = lab.hass.bus.async_listen(CALL_EVENT, observe_terminal)

    def observe(raw, address):
        response = sip.parse_message(raw)
        if response.is_response and response.status_code >= 300:
            responses.append(response)
        receive(raw, address)

    monkeypatch.setattr(client.protocol, "datagram_received", observe)
    try:
        result = await client.invite(target="402", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3,
            audio_direction="sendonly")
        if result == "ringing":
            result = await client.wait_for_final(timeout=3)
        assert result == "sip_480" and client.last_sip_status_code == 480
        assert responses[-1].header("Reason") == 'SIP;cause=480;text="unavailable"'
        assert not responses[-1].header("X-Voip-Stack-Decline-Reason")
        await wait_until(lambda: not owner.jobs and not lab.calls.sessions and terminal)
        assert all(event["reason"] == event["terminal_reason"] == "unavailable"
                   and event["terminal_detail"] == "paging_ended"
                   and event["sip_status_code"] == 480 for event in terminal)
        assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
    finally:
        remove_terminal()
        await client.terminate()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_ordinary_unknown_call_does_not_claim_known_nominal_phone(queue_lab):
    lab = queue_lab
    claimed = []
    remove = lab.runtime.endpoints.subscribe(lambda event: claimed.append(event.endpoint.active_call_id)
        if event.endpoint.endpoint_id == "source" and event.endpoint.active_call_id else None)
    client, _audio = await lab.caller("Source", "127.0.0.3", authenticate=False)
    try:
        result = await client.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            await client.wait_for_final(timeout=3)
        assert not claimed
    finally:
        remove()
        await client.terminate()
    await wait_until(lambda: not lab.calls.sessions)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("identified,trunk", [("", False), ("source", True)])
async def test_paging_entry_defensively_rejects_nominal_endpoint_and_trunk(queue_lab, identified, trunk):
    from custom_components.voip_stack.ha.composition.paging import enter_paging_application
    from custom_components.voip_stack.pbx.plan.plan import ApplicationDisposition, ApplicationRequest
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    lab = queue_lab
    request = ApplicationRequest(None,
        SimpleNamespace(identified_source_endpoint_id=identified, received_via_trunk=trunk),
        RouteDecision(RouteAction.PAGING, entry=RosterEntry("page", name="Paging")),
        source_endpoint_id="source")
    result = await enter_paging_application(lab.hass, request, "127.0.0.1")
    assert result.disposition is ApplicationDisposition.REFUSED
    assert result.cause is TerminalReason.FORBIDDEN and result.application is None
    assert not lab.calls.sessions and not lab.runtime.endpoints.get("source").active_call_id


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_forwarded_live_paging_cannot_promote_nominal_source(queue_lab):
    from custom_components.voip_stack.ha.composition.paging import start_paging_application
    from homeassistant.exceptions import ServiceValidationError
    lab = queue_lab
    session = lab.calls.upsert("unverified-forward", owner="automation", state="in_call", source_endpoint_id="source")
    with pytest.raises(ServiceValidationError, match="verified internal"):
        start_paging_application(lab.hass, session,
            SimpleNamespace(identified_source_endpoint_id="", received_via_trunk=False),
            None, "127.0.0.1")
    await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
    assert not any(phone.invites for phone in lab.phones)


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_empty_saved_paging_group_uses_unavailable_policy_without_invites(queue_lab):
    from custom_components.voip_stack.ha.configuration.paging_config import normalize_paging_group, paging_group_entries

    lab = queue_lab
    owner = await prepare_paging(lab)
    record = next(iter(owner.entry.subentries.values()))
    record.data = normalize_paging_group({**record.data, "members": []}, identity=record.subentry_id)
    lab.roster[:] = [row for row in lab.roster if row.id != "paging:" + record.subentry_id]
    rows = paging_group_entries(owner.entry)
    lab.roster.extend(rows)
    lab.runtime.directory.replace(lab.roster)
    assert rows[0].extension == "402" and not rows[0].enabled
    client, _audio = await lab.caller()
    try:
        result = await client.invite(target="402", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3, audio_direction="sendonly")
        if result == "ringing":
            await client.wait_for_final(timeout=3)
        # Saved empty groups follow the existing disabled-target admission policy.
        assert client.last_sip_status_code == 403
        assert not owner.jobs
        assert not any(phone.invites for phone in lab.phones)
        assert record.data["members"] == [] and record.data["extension"] == "402"
    finally:
        await client.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)
