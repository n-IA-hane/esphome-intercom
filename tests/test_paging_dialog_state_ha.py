"""Paging publishes each accepted SIP leg independently of still-ringing peers."""

import asyncio

import pytest
from homeassistant.core import Context, ServiceCall

from custom_components.voip_stack.ha.services import paging
from .test_automation_originate_ha import (
    assert_call_resources_released, lab as lab, tts_fixture,
)
from .test_paging_ha import announce, manager

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("first", [0, 1])
async def test_paging_dialogs_confirm_only_the_answered_peer_during_playback(lab, monkeypatch, first):
    owner = manager(lab)
    stream = tts_fixture(monkeypatch, lab, block=True)
    for phone in lab.phones:
        phone.auto_answer = False
    pending = await paging.async_announce(announce(lab, wait=False))
    job = owner.jobs[pending["announcement_id"]]
    call_ids = set()

    async def states():
        return [await lab.hass.services.async_call(
            "voip_stack", "get_phone_state",
            {"device_id": lab.runtime.endpoints.require(f"bedroom{index}").device_id},
            blocking=True, return_response=True,
        ) for index in range(2)]

    try:
        await asyncio.wait_for(asyncio.gather(*(phone.invited.wait() for phone in lab.phones)), 3)
        async with asyncio.timeout(3):
            while True:
                early = await states()
                if all(value["state"] == "ringing" for value in early):
                    break
                await asyncio.sleep(0)
        assert all([call["state"] for call in value["calls"]] == ["early"] for value in early)
        call_ids = {call["call_id"] for value in early for call in value["calls"]}
        assert not any(phone.answered.is_set() for phone in lab.phones)

        lab.phones[first].answer()
        async with asyncio.timeout(3):
            while len(job.delivery.output_tasks) != 1:
                await asyncio.sleep(0)
        await asyncio.wait_for(stream.started.wait(), 3)
        assert job.report()["state"] == "playing"
        one_answered = await states()
        assert one_answered[first]["state"] == "in_call", one_answered
        assert [call["state"] for call in one_answered[first]["calls"]] == ["confirmed"]
        assert one_answered[1 - first]["state"] == "ringing"
        assert [call["state"] for call in one_answered[1 - first]["calls"]] == ["early"]
        assert not lab.phones[1 - first].answered.is_set()

        lab.phones[1 - first].answer()
        async with asyncio.timeout(3):
            while len(job.delivery.output_tasks) != 2:
                await asyncio.sleep(0)
        assert job.report()["state"] == "playing"
        both_answered = await states()
        assert all(value["state"] == "in_call" for value in both_answered), both_answered
        assert all([call["state"] for call in value["calls"]] == ["confirmed"] for value in both_answered)
    finally:
        stop = ServiceCall(lab.hass, "voip_stack", "stop_announcement",
            {"announcement_id": pending["announcement_id"]}, context=Context())
        result = await asyncio.wait_for(paging.async_stop_announcement(stop), 4)
        assert result["state"] == "stopped"
        assert not owner.jobs and not lab.calls.sessions
        for phone in lab.phones:
            assert any(request.method == ("BYE" if phone.answered.is_set() else "CANCEL")
                for request in phone.requests)
        assert all(lab.calls.is_terminated(call_id) for call_id in call_ids)
        assert_call_resources_released(lab)
        assert all(value["state"] == "idle" and not value["calls"] for value in await states())
