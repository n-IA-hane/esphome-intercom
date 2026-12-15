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
    call = await manager.ring_device("device", "Visitor", 10, handler)
    assert await manager.ring_device("device", "Second visitor", 10, handler) is None
    payload, on_failure = channel.async_send_notification.call_args.args
    assert payload["message"] == "command_call"
    assert set(payload["data"]) == {"call_id", "call_path", "call_action"}
    assert "Visitor" not in repr(payload)
    with pytest.raises(web.HTTPNotFound):
        call.authorize(SimpleNamespace(id="other", is_active=True))
    await on_failure(payload)
    handler.async_decline.assert_awaited_once()
    assert not manager.calls
    next_call = await manager.ring_device("device", "Different visitor", 10, handler)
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
    call = await manager.ring_device("device", "Door", 15, handler)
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
    assert await manager.ring_device("device", "Door", 10, handler) is None
    phones["device"] = Phone("device", "second-entry", "other", "Phone", channel)
    assert await manager.ring_device("device", "Door", 10, handler) is None
    channel.async_send_notification.assert_not_called()


async def test_only_webrtc_capable_phones_are_selectable(hass, hass_admin_user):
    from homeassistant.helpers import device_registry as dr
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.voip_stack.ha.companion.mobile import phones

    entries = {}
    hass.data["mobile_app"] = {"config_entries": entries, "push_channel": {}}
    expected = None
    for name, advertisement in (("Stock", {}), ("Retired", {"native_calls": 1}),
                                ("Kitchen", {"native_calls": 2})):
        entry = MockConfigEntry(domain="mobile_app", title=name, data={
            "user_id": hass_admin_user.id,
            "app_data": advertisement,
            "device_id": name,
            "webhook_id": name,
        })
        entry.add_to_hass(hass)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("mobile_app", name)}, name=name
        )
        entries[name] = entry
        if name == "Kitchen":
            expected = device.id
    assert list(phones(hass)) == [expected]


async def test_companion_uses_home_assistant_ice_and_rotates_relay_credentials(hass, hass_ws_client):
    from homeassistant.components import web_rtc
    from homeassistant.setup import async_setup_component

    from custom_components.voip_stack.ha.companion.rtc import ice_configuration

    assert await async_setup_component(hass, "web_rtc", {})
    original = web_rtc.async_get_ice_servers(hass)
    assert original
    assert ice_configuration(hass).iceServers[0].urls == original[0].urls
    relay = "turns:relay.example.test:443?transport=tcp"
    credentials = iter(("first", "second", "third"))

    def provide():
        return [web_rtc.RTCIceServer(relay, "user", next(credentials))]

    remove = web_rtc.async_register_ice_servers(hass, provide)
    try:
        first = ice_configuration(hass).iceServers[-1]
        assert first.urls == [relay] and first.username == "user" and first.credential == "first"
        assert ice_configuration(hass).iceServers[-1].credential == "second"
        client = await hass_ws_client(hass)
        await client.send_json({"id": 1, "type": "web_rtc/ice_servers"})
        reply = await client.receive_json()
        assert reply["success"] and reply["result"][-1]["credential"] == "third"
        await client.close()
    finally:
        remove()
    assert all(relay not in server.urls for server in ice_configuration(hass).iceServers)


async def test_companion_ice_ignores_invalid_urls_and_preserves_local_calls(hass, monkeypatch, caplog):
    from homeassistant.components import web_rtc

    from custom_components.voip_stack.ha.companion.rtc import ice_configuration

    def broken(_hass):
        raise ValueError("private-ice-material")

    monkeypatch.setattr(web_rtc, "async_get_ice_servers", broken)
    assert ice_configuration(hass).iceServers == []
    assert "private-ice-material" not in caplog.text
    servers = [web_rtc.RTCIceServer(["unsupported:", "stun:bad:70000", "stun:example.test:80"])]
    monkeypatch.setattr(web_rtc, "async_get_ice_servers", lambda _hass: servers)
    assert ice_configuration(hass).iceServers[0].urls == ["stun:example.test:80"]


async def test_lab_phone_selection_follows_events_without_polling(doorbell, hass):
    """Subscription loss changes availability without touching existing Local Push channels."""
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    manager, handler, phones, channel = doorbell
    target = SimpleNamespace(user_id=handler.user_id, name="Hall")
    active = {"hall": target}
    hub = Mock()
    hub.target.side_effect = lambda key, capability: active.get(key)
    hub.targets.return_value = active
    hass.data["companion_lab"] = hub
    events = []
    unsubscribe = hass.bus.async_listen(
        "companion_phone_availability", lambda event: events.append(event.data))
    try:
        async_dispatcher_send(hass, "companion_lab_availability", "hall")
        await hass.async_block_till_done()
        assert events[-1] == {"device_id": "hall", "available": True}
        assert manager.devices() == {"device": "Kitchen", "hall": "Hall"}
        assert manager.user_id("hall") == target.user_id
        handle = await manager.ring_device("hall", "Door", 120, handler)
        hub.ring.assert_called_once_with("hall", target.user_id, "Door", 90, handle)
        channel.async_send_notification.assert_not_called()
        assert not manager.calls
        handler.answered_elsewhere = Mock(return_value=True)
        handle.invitation.end = AsyncMock()
        await handle.cancel()
        handle.invitation.end.assert_awaited_once_with("answered_elsewhere")
        active.clear()
        async_dispatcher_send(hass, "companion_lab_availability", "hall")
        await hass.async_block_till_done()
        assert events[-1] == {"device_id": "hall", "available": False}
        assert not manager.available("hall") and manager.available("device")
        assert manager.devices() == {"device": "Kitchen"}
        assert await manager.ring_device("hall", "Door", 30, handler) is None
        call = await manager.ring_device("device", "Door", 30, handler)
        assert call is not None
        channel.async_send_notification.assert_called_once()
        await call.end()
    finally:
        unsubscribe()
        hass.data.pop("companion_lab")


async def test_legacy_and_lab_never_double_ring_one_device(doorbell, hass):
    manager, handler, phones, channel = doorbell
    original = await manager.ring_device("device", "Door", 20, handler)
    hub = Mock()
    hub.target.return_value = phones["device"]
    hub.ring.return_value = None
    hass.data["companion_lab"] = hub
    try:
        assert await manager.ring_device("device", "Second", 20, handler) is None
        hub.ring.assert_not_called()
        await original.end()
        assert await manager.ring_device("device", "Busy", 20, handler) is None
        hub.ring.assert_called_once()
        assert [c.args[0]["data"]["call_action"]
                for c in channel.async_send_notification.call_args_list] == ["ring", "cancel"]
    finally:
        hass.data.pop("companion_lab")
