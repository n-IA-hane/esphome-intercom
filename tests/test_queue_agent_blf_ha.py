"""Queue keys use one authenticated operator and the existing SIP notifier."""

import asyncio
from xml.etree import ElementTree

import pytest

from .test_dialog_info_ha import lab as lab, blf as blf, subscribe, NS

pytestmark = pytest.mark.ha


def declared_queue(lab, members):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
    from custom_components.voip_stack.ha.configuration.store import config_entry

    entry = config_entry(lab.hass)
    group = ConfigSubentry(subentry_type="group", title="Support", unique_id="group:support",
        data=normalize_group_data({"kind": "queue", "name": "Support", "members": members},
                                  identity="support"))
    lab.hass.config_entries.async_add_subentry(entry, group)
    manager = QueueManager(lab.hass, entry)
    lab.runtime.queues = manager
    manager.refresh()
    assert manager.resolve("support").members == tuple(members)
    return manager, group


async def test_queue_blf_login_pause_logout_and_removal_are_real_notifications(lab, blf):
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.ha.configuration.store import config_entry
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="sip:watcher", name="Watcher", username="watcher", kind=EndpointKind.SIP_ACCOUNT))
    manager, group = declared_queue(lab, ["sip:watcher"])
    methods, notifications, send = blf
    for control in ("login", "pause"):
        result = await methods.handle(subscribe(target=f"queue-{control}+support", call_id=f"watch-{control}"),
                                      ("127.0.0.3", 5060), "UDP", send)
        assert result.status == 200
        result.follow_up_scheduler()
        notify = await asyncio.wait_for(notifications.get(), 1)
        root = ElementTree.fromstring(notify.body)
        states = [item.text for item in root.findall("d:dialog/d:state", NS)]
        assert states == []
    # An independent directory refresh must retain the native queue declaration.
    manager.refresh()
    manager.set_agent_state("support", "sip:watcher", "paused")
    notify = await asyncio.wait_for(notifications.get(), 1)
    assert "queue-pause" in ElementTree.fromstring(notify.body).attrib["entity"]
    assert ElementTree.fromstring(notify.body).find("d:dialog/d:state", NS).text == "confirmed"
    manager.set_agent_state("support", "sip:watcher", "logged_out")
    for _ in range(2):
        notify = await asyncio.wait_for(notifications.get(), 1)
        root = ElementTree.fromstring(notify.body)
        states = [item.text for item in root.findall("d:dialog/d:state", NS)]
        assert states == (["confirmed"] if "queue-login" in root.attrib["entity"] else [])
    lab.hass.config_entries.async_remove_subentry(config_entry(lab.hass), group.subentry_id)
    manager.refresh()
    for _ in range(2):
        notify = await asyncio.wait_for(notifications.get(), 1)
        assert dict(notify.headers)["Subscription-State"] == "terminated;reason=noresource"
    assert not methods.subscriptions and methods.queue_unsubscribe is None


async def test_blf_cannot_watch_queue_membership_of_an_unrelated_operator(lab, blf):
    declared_queue(lab, ["bedroom0"])
    methods, _notifications, send = blf
    result = await methods.handle(subscribe(target="queue-login+support"), ("127.0.0.3", 5060), "UDP", send)
    assert result.status == 404
    assert not methods.subscriptions


async def test_opt_in_login_indicator_tracks_availability_without_changing_pause(lab, blf):
    from types import SimpleNamespace
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind

    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="sip:watcher", name="Watcher", username="watcher",
                                                 kind=EndpointKind.SIP_ACCOUNT))
    manager, _group = declared_queue(lab, ["sip:watcher"])
    methods, notifications, send = blf
    lab.runtime.physical_phones = SimpleNamespace(dialog_presentation=lambda *_: {"login_available"},
                                                 dialog_presentation_batch=lambda: lambda *_: {"login_available"})

    async def receive():
        notify = await asyncio.wait_for(notifications.get(), 1)
        root = ElementTree.fromstring(notify.body)
        control = "login" if "queue-login" in root.attrib["entity"] else "pause"
        state = root.findtext("d:dialog/d:state", None, NS)
        remote = root.find("d:dialog/d:remote", NS)
        if control == "login":
            assert remote is not None and not list(remote) and not remote.attrib and not remote.text
        else:
            assert remote is None
        return control, state

    try:
        for control in ("login", "pause"):
            reply = await methods.handle(subscribe(target=f"queue-{control}+support", call_id=f"watch-{control}"),
                                         ("127.0.0.3", 5060), "UDP", send)
            assert reply.status == 200
            reply.follow_up_scheduler()
            assert await receive() == (control, "confirmed" if control == "login" else None)
        manager.set_agent_state("support", "sip:watcher", "paused")
        assert dict([await receive(), await receive()]) == {"login": "terminated", "pause": "confirmed"}
        manager.set_agent_state("support", "sip:watcher", "logged_out")
        assert await receive() == ("pause", None)
        assert notifications.empty()
        manager.set_agent_state("support", "sip:watcher", "available")
        assert await receive() == ("login", "confirmed")
        assert manager.agent_states["support"]["sip:watcher"] == "available"
    finally:
        lab.runtime.physical_phones = None
