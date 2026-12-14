"""Native callers can use a phone without creating a SIP account or a card."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp import web
import pytest

from custom_components.voip_stack.ha import companion
from custom_components.voip_stack.ha.companion.mobile import Phone

pytestmark = pytest.mark.ha


@pytest.fixture
async def doorbell(hass, hass_admin_user, monkeypatch):
    # A provider with no SIP dependency exercises the common invitation contract.
    channel = Mock()
    receiver = Phone("device", "mobile-entry", hass_admin_user.id, "Kitchen", channel)
    phones = {receiver.device_id: receiver}
    monkeypatch.setattr(companion, "phones", lambda _hass: dict(phones))
    manager = companion.PhoneManager(hass)
    manager.start()
    provider = AsyncMock()
    remove = manager.register_provider("doorbell", provider)
    provider.user_id = hass_admin_user.id
    try:
        yield manager, provider, phones, channel
    finally:
        remove()
        await manager.async_close()


async def test_busy_expired_and_duplicate_notifications(doorbell, hass_admin_user):
    manager, handler, phones, channel = doorbell
    assert manager.devices() == {"device": "Kitchen"}
    call = await manager.invite("device", "Visitor", 10, handler)
    assert await manager.invite("device", "Second visitor", 10, handler) is None
    payload, on_failure = channel.async_send_notification.call_args.args
    assert payload["message"] == "command_call"
    assert set(payload["data"]) == {"call_id", "call_path", "call_action"}
    assert "Visitor" not in repr(payload)
    with pytest.raises(web.HTTPNotFound):
        call.authorize(SimpleNamespace(id="other", is_active=True))
    await on_failure(payload)
    handler.async_decline.assert_awaited_once()
    assert not manager.calls
    next_call = await manager.invite("device", "Different visitor", 10, handler)
    assert next_call.key != call.key
    await on_failure(payload)
    with pytest.raises(web.HTTPNotFound):
        await call.update(hass_admin_user, {"action": "answer"})
    handler.async_answer.assert_not_awaited()
    assert next_call.state == "ringing"
    await next_call.cancel()
    assert not manager.calls


async def test_mobile_registration_revocation_during_call(doorbell, hass_admin_user, hass):
    manager, handler, phones, _ = doorbell
    call = await manager.invite("device", "Door", 15, handler)
    assert (await call.update(hass_admin_user, {"action": "answer"}))["state"] == "connecting"
    with pytest.raises(web.HTTPConflict):
        await call.update(hass_admin_user, {"action": "answer"})
    handler.async_answer.assert_awaited_once()
    phones.clear()
    manager.refresh()
    await hass.async_block_till_done()
    handler.async_unbind.assert_awaited_once_with("device")
    handler.async_hangup.assert_awaited_once()
    assert not manager.available("device") and not manager.calls


async def test_missing_push_and_reassigned_device_are_not_called(doorbell):
    manager, handler, phones, channel = doorbell
    phones["device"] = Phone("device", "mobile-entry", handler.user_id, "Phone", None)
    assert await manager.invite("device", "Door", 10, handler) is None
    phones["device"] = Phone("device", "second-entry", "other", "Phone", channel)
    assert await manager.invite("device", "Door", 10, handler) is None
    channel.async_send_notification.assert_not_called()
