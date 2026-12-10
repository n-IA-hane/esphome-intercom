#!/usr/bin/env python3
"""Regression tests for private administrator-only phonebook exports."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import types

import pytest


ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "voip_stack"
MODULE = ROOT / "custom_components" / "voip_stack" / "ha/services/phonebook_services.py"
SERVICES = ROOT / "custom_components" / "voip_stack" / "ha/services/services.py"
PACKAGE = "voip_stack_phonebook_security_test"


def _load_phonebook_services(monkeypatch):
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(COMPONENT)]
    monkeypatch.setitem(sys.modules, PACKAGE, package)

    homeassistant = types.ModuleType("homeassistant")
    homeassistant.__path__ = []
    core = types.ModuleType("homeassistant.core")
    core.ServiceCall = object
    exceptions = types.ModuleType("homeassistant.exceptions")
    exceptions.ServiceValidationError = ValueError
    monkeypatch.setitem(sys.modules, "homeassistant", homeassistant)
    monkeypatch.setitem(sys.modules, "homeassistant.core", core)
    monkeypatch.setitem(sys.modules, "homeassistant.exceptions", exceptions)

    const = types.ModuleType(f"{PACKAGE}.ha.configuration.const")
    const.DOMAIN = "voip_stack"
    const.CONF_ASSIST_ENDPOINT_ENABLED = "assist_endpoint_enabled"
    const.CONF_ASSIST_EXTENSION = "assist_extension"
    config = types.ModuleType(f"{PACKAGE}.ha.configuration.config")
    config.assist_config = lambda _hass: {}
    validation = types.ModuleType(f"{PACKAGE}.ha.configuration.config_validation")
    validation.route_namespace_conflicts = lambda **_kwargs: False
    runtime = types.ModuleType(f"{PACKAGE}.ha.presentation.phonebook_runtime")
    runtime.push_roster_json_to_esps = lambda *_args, **_kwargs: None
    runtime_data = types.ModuleType(f"{PACKAGE}.ha.runtime.entry")
    runtime_data.endpoint_directory = lambda hass: hass.data.get(
        "voip_stack", {}
    ).get("endpoint_registry", types.SimpleNamespace(endpoints=()))
    runtime_data.runtime_data = lambda hass: getattr(hass, "runtime", None)
    roster = types.ModuleType(f"{PACKAGE}.pbx.plan.roster")
    roster.RosterEntry = object
    roster.normalize_roster_key = lambda value: "".join(
        char for char in str(value or "").lower() if char.isalnum()
    )
    roster.parse_roster_json = lambda _value: []
    roster.dump_roster_json = json.dumps
    directory = types.ModuleType(f"{PACKAGE}.ha.directory.directory_runtime")

    async def refresh_directory(hass):
        return hass.runtime.entries

    directory.async_refresh_directory = refresh_directory
    mailbox = types.ModuleType(f"{PACKAGE}.ha.media.mailbox")
    mailbox.mailbox_settings = lambda _hass, _endpoint: {}
    store = types.ModuleType(f"{PACKAGE}.ha.configuration.store")
    store.config_entry = lambda _hass: None
    store.manual_roster_entries = lambda _hass: []
    store.store_manual_roster_entries = lambda _hass, _entries: None
    for dependency in (
        config,
        const,
        validation,
        runtime,
        runtime_data,
        roster,
        store,
        mailbox,
        directory,
    ):
        monkeypatch.setitem(sys.modules, dependency.__name__, dependency)

    name = f"{PACKAGE}.ha.services.phonebook_services"
    spec = importlib.util.spec_from_file_location(name, MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def test_export_returns_roster_only_in_service_response(monkeypatch) -> None:
    module = _load_phonebook_services(monkeypatch)
    entries = [{"name": "Private", "sip_uri": "sip:427@10.0.0.7"}]
    roster_json = json.dumps(entries)

    class Sensor:
        extra_state_attributes = {"roster_json": "stale sensor data"}

        async def async_update(self) -> None:
            raise AssertionError("Export must not drive a presentation entity")

    async def refresh(_hass) -> None:
        return None

    hass = types.SimpleNamespace(
        data={"voip_stack": {"phonebook_sensor": Sensor()}},
        runtime=types.SimpleNamespace(phonebook_sensor=Sensor(), entries=entries),
    )
    call = types.SimpleNamespace(hass=hass, data={})
    handlers = module.build_phonebook_service_handlers(refresh)

    result = asyncio.run(handlers["export_phonebook"](call))

    assert result == {"roster_json": roster_json, "contacts": []}
    assert "_fire_call_event" not in MODULE.read_text()


def test_export_service_requires_a_private_response() -> None:
    source = SERVICES.read_text()
    registration = source[source.index('"export_phonebook"') :]

    assert "supports_response=SupportsResponse.ONLY" in registration


def test_contact_group_lists_are_validated_as_individual_router_aliases():
    from custom_components.voip_stack.ha.configuration.contact_rules import validate_contact_namespace
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    contact = RosterEntry("desk", name="Desk", extension="401", metadata={
        "ring_group": "Night, Ground Floor", "conference_group": "Staff",
    })
    validate_contact_namespace([contact], existing=[{"name": "Reception"}])
    for alias in ("Night", "Ground Floor", "Staff"):
        with pytest.raises(ValueError, match="conflicts with an existing phone"):
            validate_contact_namespace([contact], existing=[{"name": alias}])


def test_contact_namespace_conflict_is_rejected_before_persistence():
    from custom_components.voip_stack.ha.configuration.contact_rules import validate_contact_namespace
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    contact = RosterEntry("kitchen", name="Kitchen", extension="401")
    with pytest.raises(ValueError, match="conflicts with an existing phone"):
        validate_contact_namespace([contact], existing=[{"username": "existing", "extension": "401"}])
