"""Document contacts are independent from views, CONTROL and media readiness."""

from types import SimpleNamespace

import pytest
from homeassistant.exceptions import Unauthorized

from custom_components.voip_stack.ha.web import websocket_api as api
from custom_components.voip_stack.ha.presentation import browser_phone_projection
from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .test_phone_state_ha import phones as phones

pytestmark = pytest.mark.ha


@pytest.fixture(autouse=True)
def account_entities(hass, phones):
    from custom_components.voip_stack.ha.composition.browser_document_runtime import bind_entry_documents

    documents = bind_entry_documents(hass, phones.runtime)
    # Permission checks belong to existing HA account entities. The limited
    # user still contributes presence while this actual permission check fails.
    for endpoint in tuple(phones.endpoints):
        phones.endpoints.update(endpoint.endpoint_id,
            entity_ids=frozenset({f"event.voip_{endpoint.endpoint_id}"}))
    yield
    documents.close()


class Connection:
    def __init__(self, *, user="limited-user", control=False):
        self.user = SimpleNamespace(id=user, is_active=True,
            permissions=SimpleNamespace(check_entity=lambda _entity, _policy: control))
        self.subscriptions, self.events, self.results, self.errors = {}, [], [], []
    def send_result(self, identity, result=None):
        self.results.append((identity, result))
    def send_event(self, identity, event):
        self.events.append((identity, event))
    def send_error(self, identity, code, message):
        self.errors.append((identity, code, message))


def terminal(hass, connection, identity, **selector):
    api.websocket_browser_terminal(hass, connection, {
        "id": identity, "document_id": "browser-document-one", "connection_epoch": 1,
        **selector,
    })


async def test_entry_document_timer_survives_sip_stop_and_only_its_entry_closes(hass, phones, monkeypatch):
    from custom_components.voip_stack.ha.composition.endpoint_lifecycle import async_stop_sip_endpoint
    from custom_components.voip_stack.ha.composition.integration import _async_stop_runtime, _register_runtime_shutdown
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    from custom_components.voip_stack.ha.configuration.entry import config_entry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.pbx.account.browser_documents import BrowserDocuments

    entry = config_entry(hass)
    original = entry.runtime_data
    timers = {}
    schedule = hass.loop.call_later
    def track(delay, callback, *args, **kwargs):
        handle = schedule(delay, callback, *args, **kwargs)
        owner = getattr(callback, "__self__", None)
        if isinstance(owner, BrowserDocuments):
            timers[owner] = handle
            assert 59 <= delay <= 60
        return handle
    monkeypatch.setattr(hass.loop, "call_later", track)

    def start():
        runtime = VoipStackRuntime(transport_config={}, trunk_config={}, assist_config={},
                                   endpoints=phones.endpoints, phones=original.phones)
        entry.runtime_data = runtime
        _register_runtime_shutdown(hass, entry)
        compose_call_runtime(hass, runtime).activate()
        return runtime

    old = start()
    replacement = None
    try:
        connection = object()
        contact = old.browser_documents.subscribe("kitchen", "same-document", connection, "user")
        original_timer = timers[old.browser_documents]
        await async_stop_sip_endpoint(hass)
        assert not original_timer.cancelled() and old.browser_documents.is_current(contact.contact)
        assert old.browser_documents.renew("same-document", connection, "user") == ("kitchen",)
        renewed = timers[old.browser_documents]
        assert original_timer.cancelled() and not renewed.cancelled()

        replacement = start()
        new = replacement.browser_documents.subscribe("kitchen", "same-document", object(), "user")
        new_timer = timers[replacement.browser_documents]
        await _async_stop_runtime(hass, old)
        assert renewed.cancelled() and not old.browser_documents.is_current(contact.contact)
        assert not new_timer.cancelled() and replacement.browser_documents.is_current(new.contact)
        await _async_stop_runtime(hass, replacement)
        assert new_timer.cancelled() and not replacement.browser_documents.is_current(new.contact)
    finally:
        await _async_stop_runtime(hass, old)
        if replacement is not None:
            await _async_stop_runtime(hass, replacement)
        entry.runtime_data = original


async def test_live_document_without_control_counts_but_protected_state_stays_denied(hass, phones):
    connection = Connection()
    recompute_account_availability(hass)
    assert phones.endpoints.require("kitchen").availability.value == "offline"
    terminal(hass, connection, 1, endpoint_id="kitchen")
    try:
        assert not connection.errors
        assert phones.runtime.browser_documents.count("kitchen") == 1
        assert phones.endpoints.require("kitchen").availability.value == "available"
        assert not phones.calls.sessions and not phones.runtime.media.owners_for("audio")
        assert set(connection.events[-1][1]) == {"endpoint_id", "document_id", "lease_seconds", "renew_after"}
        assert connection.events[-1][1]["lease_seconds"] == 60.0
        assert connection.events[-1][1]["renew_after"] == 20.0
        with pytest.raises(Unauthorized):
            api.websocket_subscribe_account_state(hass, connection, {"id": 2, "endpoint_id": "kitchen"})
        assert phones.runtime.browser_documents.count("kitchen") == 1
    finally:
        connection.subscriptions[1]()
        phones.runtime.browser_documents.close()
    assert phones.endpoints.require("kitchen").availability.value == "offline"


async def test_aliases_and_multiple_views_do_not_multiply_contacts_or_own_lifetime(hass, phones):
    connection = Connection(control=True)
    terminal(hass, connection, 1, endpoint_id="kitchen")
    terminal(hass, connection, 2, device_id="kitchen-device")
    try:
        assert not connection.errors
        assert phones.runtime.browser_documents.count("kitchen") == 1
        # A read subscription has no relationship with the contact's lease.
        api.websocket_subscribe_account_state(hass, connection, {"id": 3, "endpoint_id": "kitchen"})
        connection.subscriptions[3]()
        assert phones.runtime.browser_documents.count("kitchen") == 1
        connection.subscriptions[1]()
        assert phones.runtime.browser_documents.count("kitchen") == 1
        assert phones.endpoints.require("kitchen").availability.value == "available"
        api.websocket_renew_browser_terminal(hass, connection, {
            "id": 4, "document_id": "browser-document-one", "connection_epoch": 1,
        })
        assert connection.results[-1][1]["endpoint_ids"] == ("kitchen",)
        assert connection.results[-1][1]["renew_after"] == 20.0
        state = browser_phone_projection._account_state(hass, "kitchen")
        assert state["connected_documents"] == 1 and "connected_cards" not in state
    finally:
        for unsubscribe in tuple(connection.subscriptions.values()):
            unsubscribe()
        phones.runtime.browser_documents.close()


async def test_replacement_connection_is_immune_to_old_disconnect_and_renew(hass, phones):
    old, current = Connection(), Connection()
    terminal(hass, old, 1, endpoint_id="kitchen")
    old_record = phones.runtime.browser_documents.documents_for("kitchen")[0]
    terminal(hass, current, 1, endpoint_id="kitchen")
    try:
        old.subscriptions[1]()
        api.websocket_renew_browser_terminal(hass, old, {
            "id": 2, "document_id": "browser-document-one", "connection_epoch": 1,
        })
        assert old.results[-1][1]["endpoint_ids"] == ()
        assert not phones.runtime.browser_documents.is_current(old_record)
        assert phones.runtime.browser_documents.count("kitchen") == 1
    finally:
        current.subscriptions[1]()
        phones.runtime.browser_documents.close()
    assert phones.endpoints.require("kitchen").availability.value == "offline"


async def test_saved_binding_and_media_resume_do_not_create_new_call_presence(hass, phones):
    phones.runtime.ha_bindings = SimpleNamespace(
        has_binding=lambda _identity: True, has_popup_binding=lambda _identity: False)
    recompute_account_availability(hass)
    assert phones.endpoints.require("kitchen").availability.value == "offline"
    connection = Connection()
    terminal(hass, connection, 1, endpoint_id="kitchen")
    call = phones.calls.upsert("resumable", state="in_call", owner="browser",
        source_endpoint_id="kitchen")
    phones.calls.claim_endpoint(call.call_id, "kitchen", role="source")
    call.bind_media_owner("kitchen", "browser-document-one")
    connection.subscriptions[1]()
    assert phones.runtime.browser_documents.count("kitchen") == 0
    assert phones.endpoints.require("kitchen").availability.value == "offline"
    assert phones.calls.get_session(call.call_id) is call
    assert call.media_owner_for("kitchen") == "browser-document-one"
    phones.runtime.browser_documents.close()


async def test_state_subscription_rejects_conflicting_device_and_account(hass, phones):
    connection = Connection(control=True)
    api.websocket_subscribe_account_state(hass, connection, {
        "id": 1, "endpoint_id": "kitchen", "device_id": "office-device",
    })
    assert len(connection.errors) == 1 and connection.errors[0][:2] == (1, "unknown_endpoint")
    assert not connection.subscriptions and not connection.events


async def test_reconnecting_document_during_startup_retries_without_stale_contacts(hass, phones):
    from custom_components.voip_stack.ha.configuration.entry import config_entry

    entry = config_entry(hass)
    runtime = entry.runtime_data
    connection = Connection()
    msg = {"id": 2, "document_id": "browser-document-one", "connection_epoch": 1}
    try:
        entry.runtime_data = None
        terminal(hass, connection, 1, endpoint_id="kitchen")
        api.websocket_renew_browser_terminal(hass, connection, msg)
        api.websocket_ha_popup_binding(hass, connection, {"id": 3, "binding_id": "browser-document-one"})
        assert [(i, code) for i, code, _ in connection.errors] == [
            (1, "not_ready"), (2, "not_ready"), (3, "not_ready")]
        assert not connection.subscriptions and not connection.events
        # The global lifecycle listener must be able to wait for setup
        # before any account exists.
        api.websocket_subscribe_call_events(hass, connection, {"id": 5, "include_runtime_ready": True})
        assert connection.results == [(5, None)]
    finally:
        entry.runtime_data = runtime
    hass.bus.async_fire("voip_stack.runtime_ready")
    await hass.async_block_till_done()
    assert connection.events == [(5, {"event_type": "voip_stack.runtime_ready", "data": {}})]
    connection.subscriptions.pop(5)()
    terminal(hass, connection, 4, endpoint_id="kitchen")
    assert connection.events[-1][1]["endpoint_id"] == "kitchen"
    connection.subscriptions.pop(4)()
