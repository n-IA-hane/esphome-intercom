"""Paging uses real SIP/RTP calls, one PCM producer, and joined teardown."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_from

from .browser_document_test_inputs import connect_browser
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.composition.paging_runtime import PagingRuntime
from custom_components.voip_stack.ha.services import paging
from custom_components.voip_stack.core import rtp, sip
from .test_automation_originate_ha import lab as lab, tts_fixture

pytestmark = pytest.mark.ha


def manager(lab):
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointAvailability
    lab.calls.bind_endpoint_registry(lab.runtime.endpoints)
    group = SimpleNamespace(
        subentry_type="paging", subentry_id="all",
        data={"paging_group_id": "all", "name": "All", "members": ["bedroom0", "bedroom1"]},
    )
    owner = PagingRuntime(lab.hass, SimpleNamespace(subentries={"all": group}))
    _integration_services(lab.hass).adopt("paging", owner, closer=owner.close)
    for phone in lab.phones:
        phone.direction = "recvonly"
    for endpoint in lab.runtime.endpoints.endpoints:
        lab.runtime.endpoints.update(endpoint.endpoint_id, availability=EndpointAvailability.AVAILABLE)
    return owner


def announce(lab, **kwargs):
    return ServiceCall(lab.hass, "voip_stack", "announce", {
        "targets": ["paging:all", "bedroom0"], "tts_entity_id": "tts.test", "message": "Wake up", **kwargs,
    }, context=Context())


@pytest.mark.parametrize("contact_removed", [False, True])
async def test_registered_account_with_saved_ha_card_receives_paging(lab, monkeypatch, contact_removed):
    from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
    from custom_components.voip_stack.ha.composition import paging_dial
    from .test_automation_originate_ha import assert_call_resources_released

    owner = manager(lab)
    stream = tts_fixture(monkeypatch, lab)
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    subentry = next(value for value in entry.subentries.values()
        if value.subentry_type == "phone" and value.data.get("username") == "bedroom0")
    lab.hass.config_entries.async_update_subentry(entry, subentry, data={**subentry.data,
        "ha_bindings": [{"source": "migration", "reference": "legacy_ha_phone:paging-account"}]})
    bindings = lab.runtime.ha_bindings = HaCardBindings(lab.hass, entry, lab.runtime, lambda _changed: None)
    await bindings.async_start()
    assert bindings.has_binding("bedroom0")
    assert _integration_services(lab.hass).get("registrar").registered_contacts("bedroom0")
    assert lab.runtime.endpoints.require("bedroom0").supports_ha_client
    browser = Mock(side_effect=ServiceValidationError("browser path witness"))
    monkeypatch.setattr(paging_dial, "stage_browser_paging", browser)
    if contact_removed:
        from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
        _integration_services(lab.hass).get("registrar").remove_registration("bedroom0")
        connect_browser(lab.runtime, "bedroom0")
        recompute_account_availability(lab.hass)
    try:
        result = await asyncio.wait_for(paging.async_announce(announce(lab, targets=["bedroom0"])), 8)
        if contact_removed:
            assert result["state"] == "no_recipients", result
            assert result["targets"] == [{"endpoint_id": "bedroom0", "status": "skipped", "reason": "browser path witness"}]
            browser.assert_called_once()
            assert not lab.phones[0].invites
            # Ordinary calls ring the remaining document and require a manual answer.
            with pytest.raises(ServiceValidationError, match="did not answer: timeout"):
                await lab.hass.services.async_call("voip_stack", "call", {
                    "source_automation": "Wakeup-Caller", "destination": "bedroom0", "answer_timeout": 1,
                }, blocking=True, return_response=True)
            assert not lab.phones[0].invites
            assert_call_resources_released(lab)
            return
        browser.assert_not_called()
        # A saved HA binding does not invent an offline document output.
        # The account has one currently registered SIP recipient here.
        assert not lab.runtime.browser_documents.documents_for("bedroom0")
        assert result["state"] == "completed", result
        target = result["targets"][0]
        assert target == {"endpoint_id": "bedroom0", "status": "completed"}
        assert len(stream.calls) == 1
        assert len(lab.phones[0].invites) == 1
        assert sip.name_addr_display_name(lab.phones[0].invites[0].header("From")) == "Announcement"
        assert sip.parse_sip_uri(sip.name_addr_uri(lab.phones[0].invites[0].header("From"))).user == "Announcement"
        assert lab.phones[0].invites[0].header("Answer-Mode") == "Auto"
        assert lab.phones[0].bye.is_set()
        received = bytearray()
        while not lab.phones[0].audio.empty():
            raw, _timestamp = lab.phones[0].audio.get_nowait()
            payload = rtp.parse_packet(raw).payload
            if any(payload):
                received.extend(payload)
        expected = b"".join(stream.pcm[index:index + 2][::-1] for index in range(0, len(stream.pcm), 2))
        assert bytes(received) == expected
        assert not owner.jobs
        assert_call_resources_released(lab)
    finally:
        await bindings.async_close()
        lab.runtime.ha_bindings = None


@pytest.mark.parametrize("override,expected", [(None, 3), (2, 2)])
async def test_announcement_duration_uses_configured_owner_or_action_override(lab, monkeypatch, override, expected):
    owner = manager(lab)
    tts_fixture(monkeypatch, lab)
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "service_timeouts": {**entry.data["service_timeouts"], "announcement_timeout": 3}})
    data = {"targets": ["bedroom0"], "wait": False}
    if override is not None:
        data["timeout"] = override
    result = await paging.async_announce(announce(lab, **data))
    job = owner.jobs[result["announcement_id"]]
    try:
        assert job.data["timeout"] == expected
    finally:
        await job.stop()
    assert not owner.jobs and not lab.calls.sessions


async def test_two_phones_receive_one_complete_synthesis_and_release_claims(lab, monkeypatch):
    owner = manager(lab)
    stream = tts_fixture(monkeypatch, lab)
    result = await asyncio.wait_for(paging.async_announce(announce(lab)), 8)
    assert result["state"] == "completed", result
    assert len(stream.calls) == 1
    assert [target["status"] for target in result["targets"]] == ["completed", "completed"]
    for phone in lab.phones:
        assert len(phone.invites) == 1
        assert phone.invites[0].header("Answer-Mode") == "Auto"
        assert b"a=sendonly\r\n" in phone.invites[0].body
        assert phone.bye.is_set()
        audio, nonzero_at = bytearray(), []
        while not phone.audio.empty():
            raw, timestamp = phone.audio.get_nowait()
            packet = rtp.parse_packet(raw)
            payload = packet.payload
            if any(payload):
                audio.extend(payload)
                nonzero_at.append(timestamp)
        # Wire L16 is big endian, source TTS PCM is little endian.
        expected = b"".join(stream.pcm[index:index + 2][::-1] for index in range(0, len(stream.pcm), 2))
        assert bytes(audio) == expected
        assert phone.bye_at - nonzero_at[-1] >= 0.19
    assert not owner.jobs
    assert not lab.calls.sessions
    assert all(not endpoint.active_call_id for endpoint in lab.runtime.endpoints.endpoints)


async def test_wait_false_stop_closes_output_consumers_and_both_calls_idempotently(lab, monkeypatch):
    owner = manager(lab)
    stream = tts_fixture(monkeypatch, lab, block=True)
    pending = await paging.async_announce(announce(lab, wait=False))
    await asyncio.wait_for(stream.started.wait(), 3)
    job = owner.jobs[pending["announcement_id"]]
    async with asyncio.timeout(3):
        while len(job.delivery.output_tasks) < 2:
            await asyncio.sleep(0)
    assert set(job.delivery.output_tasks.values()) <= set(job.session.tasks)
    assert all(not task.done() for task in job.delivery.output_tasks.values())
    stop = ServiceCall(lab.hass, "voip_stack", "stop_announcement", {"announcement_id": pending["announcement_id"]}, context=Context())
    first = await asyncio.wait_for(paging.async_stop_announcement(stop), 4)
    second = await paging.async_stop_announcement(stop)
    assert first == second
    assert first["state"] == "stopped"
    assert len(stream.calls) == 1
    assert stream.cancelled.is_set()
    assert all(phone.bye.is_set() for phone in lab.phones)
    assert not owner.jobs and not lab.calls.sessions
    assert not job.session.tasks


async def test_parent_session_termination_drains_paging_children_and_both_dialogs(lab, monkeypatch):
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    owner = manager(lab)
    stream = tts_fixture(monkeypatch, lab, block=True)
    pending = await paging.async_announce(announce(lab, wait=False))
    await asyncio.wait_for(stream.started.wait(), 3)
    job = owner.jobs[pending["announcement_id"]]
    barrier = lab.calls.request_termination(job.session.call_id, legacy_intent_from(TerminationIntent, "test_parent_ended"))
    try:
        await asyncio.wait_for(asyncio.shield(barrier), 2)
        assert stream.cancelled.is_set()
        assert job.task.done() and not owner.jobs
        assert all(phone.bye.is_set() for phone in lab.phones)
        assert not lab.calls.sessions and not job.session.tasks
        assert not lab.calls.endpoint_claims_snapshot() and not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        # Only needed to unwind an original candidate's demonstrated cycle.
        for task in asyncio.all_tasks():
            if task.get_name() == f"voip-page-cleanup-{job.identity}" and not task.done():
                task.cancel()
        if not job.task.done():
            job.task.cancel()
        await asyncio.wait_for(asyncio.gather(job.task, barrier, return_exceptions=True), 3)
        owner.finished(job)


async def test_busy_phone_is_skipped_without_interrupting_it(lab, monkeypatch):
    manager(lab)
    tts_fixture(monkeypatch, lab)
    lab.calls.upsert("other", state="in_call", owner="bridge")
    lab.calls.claim_endpoint("other", "bedroom0", role="callee")
    result = await asyncio.wait_for(paging.async_announce(announce(lab)), 8)
    assert result["state"] == "partial", result
    assert result["targets"][0] == {"endpoint_id": "bedroom0", "status": "skipped", "reason": "busy"}
    assert not lab.phones[0].invites
    assert lab.calls.get_session("other").live
    assert lab.runtime.endpoints.get("bedroom0").active_call_id == "other"


async def test_no_answer_is_cancelled_and_does_not_get_partial_speech(lab, monkeypatch):
    manager(lab)
    stream = tts_fixture(monkeypatch, lab)
    lab.phones[1].auto_answer = False
    result = await asyncio.wait_for(paging.async_announce(announce(lab, answer_timeout=1)), 8)
    assert result["state"] == "partial", result
    assert result["targets"][1]["status"] == "skipped"
    assert len(stream.calls) == 1
    assert any(request.method == "CANCEL" for request in lab.phones[1].requests)
    assert not lab.phones[1].audio.qsize()
    assert not lab.calls.sessions


async def test_answer_budget_starts_at_wire_invite_after_transport_preparation(lab, monkeypatch):
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    manager(lab)
    stream = tts_fixture(monkeypatch, lab)
    original = SipCallClient._send_raw
    delayed = set()
    async def send(client, raw, host, port):
        if raw.startswith(b"INVITE ") and client.dialog_ids.call_id not in delayed:
            delayed.add(client.dialog_ids.call_id)
            await asyncio.sleep(1.1)
        return await original(client, raw, host, port)
    monkeypatch.setattr(SipCallClient, "_send_raw", send)
    result = await asyncio.wait_for(paging.async_announce(announce(lab, answer_timeout=1)), 8)
    assert result["state"] == "completed", result
    assert len(delayed) == 2 and len(stream.calls) == 1
    assert all(target["status"] == "completed" for target in result["targets"])


async def test_media_is_decoded_once_for_both_phone_outputs(lab, monkeypatch):
    from custom_components.voip_stack.ha.media import announcement_media
    from homeassistant.setup import async_setup_component
    assert await async_setup_component(lab.hass, "ffmpeg", {"ffmpeg": {"ffmpeg_bin": "/usr/bin/ffmpeg"}})
    assert await async_setup_component(lab.hass, "tts", {"tts": []})
    manager(lab)
    calls = []
    async def decoded(hass, identity):
        calls.append(identity)
        yield b"\x80\x01" * 960
    monkeypatch.setattr(announcement_media, "async_audio_stream", decoded)
    result = await asyncio.wait_for(paging.async_announce(announce(lab, message="", tts_entity_id="", media={"media_content_id": "media-source://recorded"})), 8)
    assert result["state"] == "completed", result
    assert calls == ["media-source://recorded"]
    assert all(target["status"] == "completed" for target in result["targets"])


async def test_all_recipients_hangup_closes_delivery_consumers(lab, monkeypatch):
    owner = manager(lab)
    stream = tts_fixture(monkeypatch, lab, block=True)
    result = await paging.async_announce(announce(lab, wait=False))
    await asyncio.wait_for(stream.started.wait(), 3)
    await asyncio.wait_for(asyncio.gather(*(phone.answered.wait() for phone in lab.phones)), 3)
    for phone in lab.phones:
        phone.remote_hangup()
    async with asyncio.timeout(3):
        while owner.jobs:
            await asyncio.sleep(0.01)
    assert owner.completed[result["announcement_id"]]["state"] == "failed"
    assert stream.cancelled.is_set()
    assert not lab.calls.sessions


@pytest.mark.parametrize("extra", [
    {"media": "https://example.invalid/audio.wav"},
    {"message": ""}, {"targets": []}, {"timeout": 0}, {"busy_policy": "interrupt"},
])
async def test_invalid_input_never_calls_a_phone(lab, monkeypatch, extra):
    manager(lab)
    with pytest.raises(ServiceValidationError):
        await paging.async_announce(announce(lab, **extra))
    assert not any(phone.invites for phone in lab.phones)
