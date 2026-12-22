#!/usr/bin/env python3
"""Persistence and migration contracts for logical phone config subentries."""

from __future__ import annotations

from tests.legacy_identifier_test_inputs import (
    LEGACY_INITIAL_ACCOUNT_EXTENSION_KEY,
)

import importlib.util
from dataclasses import field, make_dataclass
from itertools import count
from pathlib import Path
import sys
import types
from unittest.mock import patch

import pytest


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "voip_stack_phone_config_test"
PKG_DIR = ROOT / "custom_components" / "voip_stack"
_SUBENTRY_IDS = count(1)
_ConfigSubentry = make_dataclass("ConfigSubentry", [
    ("data", object), ("subentry_type", str), ("title", str),
    ("unique_id", object, field(default=None)),
    ("subentry_id", str, field(default_factory=lambda: f"{next(_SUBENTRY_IDS):026d}")),
], frozen=True, kw_only=True)


def _install_ha_fakes() -> None:
    homeassistant = sys.modules.setdefault(
        "homeassistant", types.ModuleType("homeassistant")
    )
    homeassistant.__path__ = []
    config_entries = sys.modules.setdefault(
        "homeassistant.config_entries",
        types.ModuleType("homeassistant.config_entries"),
    )
    config_entries.ConfigEntry = getattr(
        config_entries, "ConfigEntry", type("ConfigEntry", (), {})
    )
    config_entries.ConfigSubentry = getattr(
        config_entries, "ConfigSubentry", _ConfigSubentry
    )
    core = sys.modules.setdefault(
        "homeassistant.core", types.ModuleType("homeassistant.core")
    )
    core.HomeAssistant = getattr(
        core, "HomeAssistant", type("HomeAssistant", (), {})
    )
    core.callback = getattr(core, "callback", lambda function: function)


def _load(name: str):
    _install_ha_fakes()
    if PKG_NAME not in sys.modules:
        package = types.ModuleType(PKG_NAME)
        package.__path__ = [str(PKG_DIR)]
        sys.modules[PKG_NAME] = package
    full_name = f"{PKG_NAME}.{name}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    spec = importlib.util.spec_from_file_location(
        full_name, PKG_DIR.joinpath(*name.split(".")).with_suffix(".py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    # Other pure-test loaders leave a no-argument ConfigSubentry placeholder.
    # Capture HA's constructor contract only in this isolated test package.
    with patch.object(sys.modules["homeassistant.config_entries"], "ConfigSubentry", _ConfigSubentry):
        spec.loader.exec_module(module)
    return module


phone_config = _load("ha.configuration.phone_config")
phone_endpoint = _load("pbx.account.phone_endpoint")
endpoint_registry = _load("pbx.account.endpoint_registry")


def _documents(counts=None):
    documents = _load("pbx.account.browser_documents").BrowserDocuments()
    for endpoint_id, document_count in (counts or {}).items():
        for index in range(document_count):
            documents.acquire(endpoint_id, f"test-document-{index}", object(), "test-user")
    return documents


@pytest.fixture(autouse=True)
def hardware_registries(monkeypatch):
    """Keep hardware projection independent from other modules' HA fakes."""
    helpers = types.ModuleType("homeassistant.helpers")
    helpers.__path__ = []
    devices = types.ModuleType("homeassistant.helpers.device_registry")
    entities = types.ModuleType("homeassistant.helpers.entity_registry")
    device_lookups = []

    class DeviceRegistry:
        def async_get(self, device_id):
            device_lookups.append(device_id)
            return None

    devices.async_get = lambda _hass: DeviceRegistry()
    helpers.device_registry = devices
    helpers.entity_registry = entities
    for module in (helpers, devices, entities):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(sys.modules["homeassistant.core"], "ServiceCall", object, raising=False)
    resolver = _load("ha.directory.device_resolver")
    monkeypatch.setattr(resolver, "dr", devices)
    monkeypatch.setattr(resolver, "er", entities)
    return device_lookups


def test_phone_config_loader_ignores_foreign_module_and_subentry_placeholders(monkeypatch):
    config_entries = sys.modules["homeassistant.config_entries"]
    placeholder = type("ConfigSubentry", (), {})
    foreign = types.ModuleType("custom_components.voip_stack.ha.configuration.phone_config")
    with patch.dict(sys.modules, {foreign.__name__: foreign}), patch.object(config_entries, "ConfigSubentry", placeholder):
        monkeypatch.setattr(sys.modules[__name__], "PKG_NAME", "voip_stack_phone_config_cold_test")
        isolated = _load("ha.configuration.phone_config")
        original = isolated.draft_phone_subentry({"kind": "sip_account", "name": "Desk"})
        renamed = isolated.draft_phone_subentry({"kind": "sip_account", "name": "Renamed"}, previous=original)
        assert isolated is not foreign
        assert config_entries.ConfigSubentry is placeholder
        assert isolated.phone_endpoint_id(original).startswith("sip:")
        assert isolated.phone_endpoint_id(renamed) == isolated.phone_endpoint_id(original)
        assert renamed.subentry_id == original.subentry_id
        assert original.data["name"] == "Desk" and renamed.data["name"] == "Renamed"


@pytest.mark.parametrize(
    ("kind", "enabled", "expected"),
    [
        ("browser", True, "offline"),
        ("browser", False, "unavailable"),
        ("sip_account", True, "offline"),
        ("sip_account", False, "unavailable"),
    ],
)
def test_configured_availability_is_independent_of_browser_cards(kind, enabled, expected):
    endpoint = phone_config.endpoint_from_data(
        types.SimpleNamespace(data={}),
        {"endpoint_id": "phone", "name": "Phone", "kind": kind, "enabled": enabled},
    )
    assert endpoint.availability.value == expected


@pytest.mark.parametrize("document_count", [0, 2])
@pytest.mark.parametrize("kind", ["browser", "sip_account"])
def test_configured_enable_cycle_preserves_policy_and_call_identity(document_count, kind, hardware_registries):
    subentry = types.SimpleNamespace(
        subentry_type=phone_config.PHONE_SUBENTRY_TYPE,
        subentry_id="phone", unique_id="phone:stable", title="Phone",
        data={"endpoint_id": "stable", "name": "Phone", "kind": kind,
              "enabled": False, "username": "desk",
              "call_policy": {"unavailable": {"kind": "contact", "target": "backup"}}},
    )
    entry = types.SimpleNamespace(
        data={}, options={}, subentries={"phone": subentry},
        runtime_data=types.SimpleNamespace(
            browser_documents=_documents({"stable": document_count}), browser_phone_states={},
        ),
    )
    hass = types.SimpleNamespace(data={"voip_stack": {}})
    registry = phone_config.async_setup_endpoint_registry(hass, entry)
    _bind_runtime(hass, entry, registry)
    original_policy = registry.require("stable").policy
    assert registry.require("stable").availability.value == "unavailable"
    registry.update("stable", device_id="stable-device")
    registry.claim_call("stable", "existing-call")
    subentry.data["enabled"] = True
    phone_config.sync_registry_from_entry(hass, entry)
    endpoint = registry.require("stable")
    assert endpoint.availability.value == ("available" if document_count else "offline")
    assert endpoint.active_call_id == "existing-call"
    assert endpoint.device_id == "stable-device"
    assert endpoint.policy == original_policy
    subentry.data["enabled"] = False
    phone_config.sync_registry_from_entry(hass, entry)
    assert registry.require("stable").availability.value == "unavailable"
    assert registry.require("stable").policy == original_policy
    assert hardware_registries == ["stable-device", "stable-device"]


def test_phone_policy_survives_rename_and_config_roundtrip():
    entry = types.SimpleNamespace(data={})
    data = {
        phone_config.CONF_PHONE_ENDPOINT_ID: "sip:stable",
        phone_config.CONF_PHONE_KIND: "sip_account",
        phone_config.CONF_PHONE_NAME: "Kitchen",
        phone_config.CONF_PHONE_POLICY: {
            "ringing_timeout": 25,
            "no_answer": {"kind": "voicemail", "target": "sip:stable"},
        },
    }
    original = phone_config.endpoint_from_data(entry, data)
    data[phone_config.CONF_PHONE_NAME] = "Renamed kitchen"
    renamed = phone_config.endpoint_from_data(entry, data)
    assert renamed.endpoint_id == original.endpoint_id
    assert renamed.policy == original.policy
    assert renamed.policy.no_answer.target == renamed.endpoint_id


def test_invalid_phone_policy_never_reaches_persistence():
    subentry = _ConfigSubentry(
        subentry_type=phone_config.PHONE_SUBENTRY_TYPE,
        title="Kitchen",
        data={
            phone_config.CONF_PHONE_ENDPOINT_ID: "sip:stable",
            phone_config.CONF_PHONE_NAME: "Kitchen",
            phone_config.CONF_PHONE_KIND: "sip_account",
        },
    )
    entry = types.SimpleNamespace(data={}, subentries={subentry.subentry_id: subentry})
    # No config_entries interface: validation must fail before any write.
    with pytest.raises(ValueError, match="between 0 and 3600 seconds"):
        phone_config.update_phone_subentry(types.SimpleNamespace(), entry, "sip:stable", {
            phone_config.CONF_PHONE_POLICY: {"ringing_timeout": -1},
        })
    assert phone_config.CONF_PHONE_POLICY not in subentry.data


def _bind_runtime(hass, entry, registry) -> None:
    previous = getattr(entry, "runtime_data", None)
    runtime_type = _load("ha.runtime.entry").VoipStackRuntime
    entry.runtime_data = runtime_type(
        transport_config={}, assist_config={}, trunk_config={},
        endpoints=registry, phones=None,
        browser_documents=previous.browser_documents if previous is not None else _documents(),
        browser_phone_states=previous.browser_phone_states if previous is not None else {},
    )
    hass.config_entries = types.SimpleNamespace(async_entries=lambda _domain: [entry])


def test_removed_sip_offline_policy_falls_back_without_breaking_setup(
    caplog,
) -> None:
    entry = types.SimpleNamespace(data={})
    endpoint = phone_config.endpoint_from_data(
        entry,
        {
            phone_config.CONF_PHONE_ENDPOINT_ID: "sip:dev-upgrade",
            phone_config.CONF_PHONE_KIND: phone_endpoint.EndpointKind.SIP_ACCOUNT.value,
            phone_config.CONF_PHONE_NAME: "Dev phone",
            phone_config.CONF_PHONE_USERNAME: "dev-phone",
            phone_config.CONF_PHONE_OFFLINE_POLICY: "wait",
        },
    )

    assert endpoint.offline_policy is phone_endpoint.OfflinePolicy.UNAVAILABLE
    assert "Unsupported persisted SIP account offline policy 'wait'" in caplog.text


def test_browser_phone_persists_auto_answer_and_send_video() -> None:
    entry = types.SimpleNamespace(data={})
    endpoint = phone_config.endpoint_from_data(
        entry,
        {
            phone_config.CONF_PHONE_ENDPOINT_ID: "browser:kitchen",
            phone_config.CONF_PHONE_KIND: phone_endpoint.EndpointKind.BROWSER.value,
            phone_config.CONF_PHONE_NAME: "Kitchen",
            phone_config.CONF_PHONE_AUTO_ANSWER: True,
            phone_config.CONF_PHONE_SEND_VIDEO: True,
        },
    )

    assert endpoint.auto_answer is True
    assert endpoint.send_video is True


def test_legacy_store_fills_only_settings_missing_from_entry_options() -> None:
    raw = {
        "dnd": True,
        "extension": "401",
        "groups": {
            "ring_group": "Ground floor",
            "conference_group": "Staff",
            "conference_ring": True,
        },
    }
    overrides = phone_config.legacy_default_phone_overrides(
        raw,
        options={LEGACY_INITIAL_ACCOUNT_EXTENSION_KEY: "999"},
    )

    assert phone_config.CONF_PHONE_EXTENSION not in overrides
    assert overrides == {
        phone_config.CONF_PHONE_DND: True,
        phone_config.CONF_PHONE_RING_GROUP: "Ground floor",
        phone_config.CONF_PHONE_CONFERENCE_GROUP: "Staff",
        phone_config.CONF_PHONE_CONFERENCE_RING: True,
    }


def test_new_sip_account_identity_is_the_literal_username() -> None:
    raw = {
        "username": "desk",
        "display_name": "Desk",
        "password": "secret",
    }
    first = phone_config.sip_account_phone_data(raw)
    second = phone_config.sip_account_phone_data(raw)

    assert first[phone_config.CONF_PHONE_ENDPOINT_ID] == second[phone_config.CONF_PHONE_ENDPOINT_ID] == 'desk'
    renamed = phone_config.sip_account_phone_data({**raw, 'username': 'renamed-desk'})
    assert renamed[phone_config.CONF_PHONE_ENDPOINT_ID] == 'renamed-desk'


def test_renamed_registered_sip_account_becomes_offline_until_new_register() -> None:
    registry = endpoint_registry.EndpointRegistry()
    registry.register(
        phone_endpoint.PhoneEndpoint(
            endpoint_id="sip:stable",
            name="Desk",
            kind=phone_endpoint.EndpointKind.SIP_ACCOUNT,
            username="desk",
            availability=phone_endpoint.EndpointAvailability.AVAILABLE,
        )
    )
    subentry = types.SimpleNamespace(
        subentry_type=phone_config.PHONE_SUBENTRY_TYPE,
        subentry_id="phone-desk",
        unique_id="phone:sip:stable",
        title="Desk",
        data={
            phone_config.CONF_PHONE_ENDPOINT_ID: "sip:stable",
            phone_config.CONF_PHONE_KIND: phone_endpoint.EndpointKind.SIP_ACCOUNT.value,
            phone_config.CONF_PHONE_NAME: "Desk",
            phone_config.CONF_PHONE_USERNAME: "renamed-desk",
            phone_config.CONF_PHONE_PASSWORD: "secret",
            phone_config.CONF_PHONE_ENABLED: True,
        },
    )
    entry = types.SimpleNamespace(
        data={},
        options={},
        subentries={subentry.subentry_id: subentry},
    )
    hass = types.SimpleNamespace(
        data={"voip_stack": {}}
    )
    _bind_runtime(hass, entry, registry)

    phone_config.sync_registry_from_entry(hass, entry)

    renamed = registry.require("sip:stable")
    assert renamed.username == "renamed-desk"
    assert renamed.availability is phone_endpoint.EndpointAvailability.OFFLINE


def test_active_removed_endpoint_is_unavailable_until_deferred_teardown() -> None:
    registry = endpoint_registry.EndpointRegistry()
    registry.register(
        phone_endpoint.PhoneEndpoint(
            endpoint_id="kitchen",
            name="Kitchen",
            kind=phone_endpoint.EndpointKind.BROWSER,
            availability=phone_endpoint.EndpointAvailability.AVAILABLE,
            active_call_id="call-1",
        )
    )
    hass = types.SimpleNamespace(
        data={"voip_stack": {}}
    )
    entry = types.SimpleNamespace(subentries={})
    _bind_runtime(hass, entry, registry)

    phone_config.sync_registry_from_entry(hass, entry)

    draining = registry.require("kitchen")
    assert draining.active_call_id == "call-1"
    assert (
        draining.availability
        is phone_endpoint.EndpointAvailability.UNAVAILABLE
    )
    assert registry.pending_removals == {"kitchen"}


def test_deferred_browser_removal_clears_presence_after_terminal_call() -> None:
    callbacks: list[tuple[object, tuple[object, ...]]] = []

    class Loop:
        @staticmethod
        def call_soon(callback, *args) -> None:
            callbacks.append((callback, args))

    subentry = types.SimpleNamespace(
        subentry_type=phone_config.PHONE_SUBENTRY_TYPE,
        subentry_id="phone-kitchen",
        unique_id="phone:kitchen",
        title="Kitchen",
        data={
            phone_config.CONF_PHONE_ENDPOINT_ID: "kitchen",
            phone_config.CONF_PHONE_KIND: phone_endpoint.EndpointKind.BROWSER.value,
            phone_config.CONF_PHONE_NAME: "Kitchen",
            phone_config.CONF_PHONE_ENABLED: True,
        },
    )
    presence = _documents({"kitchen": 1})
    stores = {"kitchen": {"state": "in_call", "caller": "Door"}}
    entry = types.SimpleNamespace(
        data={},
        options={},
        subentries={subentry.subentry_id: subentry},
        runtime_data=types.SimpleNamespace(
            browser_documents=presence,
            browser_phone_states=stores,
        ),
    )
    hass = types.SimpleNamespace(
        data={"voip_stack": {}},
        loop=Loop(),
    )
    registry = phone_config.async_setup_endpoint_registry(hass, entry)
    _bind_runtime(hass, entry, registry)
    registry.claim_call("kitchen", "call-1")
    entry.subentries.clear()

    phone_config.sync_registry_from_entry(hass, entry)
    registry.release_call("kitchen", "call-1")

    assert len(callbacks) == 1
    callback, args = callbacks.pop()
    callback(*args)
    assert registry.get("kitchen") is None
    assert "kitchen" not in presence.counts
    assert "kitchen" not in stores


def test_idle_browser_removal_immediately_forgets_runtime_store() -> None:
    subentry = types.SimpleNamespace(
        subentry_type=phone_config.PHONE_SUBENTRY_TYPE,
        subentry_id="phone-hall",
        unique_id="phone:hall",
        title="Hall",
        data={
            phone_config.CONF_PHONE_ENDPOINT_ID: "hall",
            phone_config.CONF_PHONE_KIND: phone_endpoint.EndpointKind.BROWSER.value,
            phone_config.CONF_PHONE_NAME: "Hall",
            phone_config.CONF_PHONE_ENABLED: True,
        },
    )
    stores = {"hall": {"state": "idle"}}
    entry = types.SimpleNamespace(
        data={},
        options={},
        subentries={subentry.subentry_id: subentry},
        runtime_data=types.SimpleNamespace(
            browser_documents=_documents(),
            browser_phone_states=stores,
        ),
    )
    hass = types.SimpleNamespace(data={"voip_stack": {}})
    registry = phone_config.async_setup_endpoint_registry(hass, entry)
    _bind_runtime(hass, entry, registry)
    entry.subentries.clear()

    phone_config.sync_registry_from_entry(hass, entry)

    assert registry.get("hall") is None
    assert "hall" not in stores


def test_sip_account_services_share_contact_assist_and_group_namespace(monkeypatch) -> None:
    # This route check loads the contact store even when run without the SIP
    # test modules that also supply Home Assistant's storage exception.
    if "homeassistant.exceptions" not in sys.modules:
        errors = types.ModuleType("homeassistant.exceptions")
        errors.ConfigEntryError = type("ConfigEntryError", (Exception,), {})
        monkeypatch.setitem(sys.modules, "homeassistant.exceptions", errors)
    browser = types.SimpleNamespace(
        subentry_type=phone_config.PHONE_SUBENTRY_TYPE,
        subentry_id="phone-reception",
        unique_id="phone:reception",
        title="Reception",
        data={
            phone_config.CONF_PHONE_ENDPOINT_ID: "reception",
            phone_config.CONF_PHONE_KIND: phone_endpoint.EndpointKind.BROWSER.value,
            phone_config.CONF_PHONE_NAME: "Reception",
            phone_config.CONF_PHONE_RING_GROUP: "Staff",
            phone_config.CONF_PHONE_ENABLED: True,
        },
    )
    entry = types.SimpleNamespace(
        data={
            "phonebook_contacts": [
                {"id": "front", "name": "Front Desk", "extension": "410"}
            ],
            "assist_endpoint_enabled": True,
            "assist_extension": "999",
        },
        subentries={browser.subentry_id: browser, "receptionist": types.SimpleNamespace(
            subentry_type="assist_phone", subentry_id="receptionist", data={"name": "Assistant", "extension": "404"})},
    )

    base = {
        phone_config.CONF_PHONE_ENDPOINT_ID: "sip:stable",
        phone_config.CONF_PHONE_KIND: phone_endpoint.EndpointKind.SIP_ACCOUNT.value,
        phone_config.CONF_PHONE_NAME: "Desk phone",
        phone_config.CONF_PHONE_USERNAME: "desk",
        phone_config.CONF_PHONE_PASSWORD: "secret",
        phone_config.CONF_PHONE_ENABLED: True,
    }
    # Reusing a group route for another member is intentional.
    phone_config.validate_sip_account_namespace(
        entry,
        [dict(base, ring_group="Staff")],
    )

    for changes in (
        {phone_config.CONF_PHONE_USERNAME: "410"},
        {phone_config.CONF_PHONE_EXTENSION: "999"},
        {phone_config.CONF_PHONE_EXTENSION: "404"},
        {phone_config.CONF_PHONE_RING_GROUP: "Reception"},
    ):
        with pytest.raises(ValueError, match="conflicts"):
            phone_config.validate_sip_account_namespace(
                entry,
                [dict(base, **changes)],
            )
    for changes in ({phone_config.CONF_PHONE_USERNAME: 'front-desk'}, {phone_config.CONF_PHONE_NAME: 'Staff'}):
        phone_config.validate_sip_account_namespace(entry, [dict(base, **changes)])


@pytest.mark.parametrize("username", [
    "ha_browser_legacy", "ha_browser_legacy_2", "ha_browser_legacy_12",
    "ha_phone_legacy", "ha_phone_legacy_2", "ha_phone_legacy_12",
    "ha_browser_legacy_1", "ha_browser_legacy_02", "ha_browser_legacy_2x",
    "ha_browser_" + "x" * 40, "ha_browser_" + "x" * 40 + "_2",
    "ha_phone_" + "x" * 48, "ha_phone_" + "x" * 48 + "_10", "custom-login",
])
def test_browser_conversion_keeps_saved_logins_even_when_they_match_retired_generators(username):
    assert phone_config._initial_account_username({
        "name": "Casa", "endpoint_id": "browser:legacy", "username": username,
        "ha_bindings": [{"source": "migration", "reference": "legacy_ha_phone:browser:legacy"}],
    }) == username


@pytest.mark.parametrize("username", ["", None, "   "])
def test_browser_conversion_derives_only_an_absent_login_from_the_name(username):
    assert phone_config._initial_account_username({"name": "Piano Terra", "username": username}) == "Piano Terra"
