"""Public HA hooks must not perform deferred imports on the event loop."""

import threading
from unittest.mock import AsyncMock

from pytest_homeassistant.common import MockConfigEntry
import pytest


pytestmark = pytest.mark.ha


async def test_schema_validation_defers_host_import_to_the_executor(hass, monkeypatch):
    from homeassistant.helpers import config_validation as cv
    from custom_components import voip_stack

    load_host = voip_stack._host
    loop_thread = threading.get_ident()

    def checked_load_host():
        assert threading.get_ident() != loop_thread, "Schema validation imports the host on the HA event loop"
        return load_host()

    monkeypatch.setattr(voip_stack, "_host", checked_load_host)
    config = {"unrelated_integration": {}}
    assert await cv.async_validate(hass, voip_stack.CONFIG_SCHEMA, config) == config


@pytest.mark.parametrize(("hook", "method", "result"), [
    ("async_setup", "setup", True),
    ("async_setup_entry", "setup_entry", True),
    ("async_unload_entry", "unload_entry", True),
    ("async_remove_entry", "remove_entry", None),
    ("async_remove_config_entry_device", "remove_device", True),
    ("async_migrate_entry", "migrate_entry", True),
])
async def test_deferred_host_import_runs_outside_the_event_loop(
    hass, monkeypatch, hook, method, result,
):
    from custom_components import voip_stack

    load_host = voip_stack._host
    host = await hass.async_add_executor_job(load_host)
    operation = AsyncMock(return_value=result)
    monkeypatch.setattr(host, method, operation)
    loop_thread = threading.get_ident()

    def checked_load_host():
        assert threading.get_ident() != loop_thread, "Deferred host imports block the HA event loop"
        return load_host()

    monkeypatch.setattr(voip_stack, "_host", checked_load_host)
    entry = MockConfigEntry(domain="voip_stack")
    arguments = [{}] if method == "setup" else [entry]
    if method == "remove_device":
        arguments.append(object())
    assert await getattr(voip_stack, hook)(hass, *arguments) is result
    operation.assert_awaited_once_with(hass, *arguments)
