"""Saving unchanged settings keeps the current client's independent health owner."""

from copy import deepcopy
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.ha.configuration.trunk_client import create_trunk_client
from custom_components.voip_stack.ha.configuration.trunk_config import entry_trunk_configs
from custom_components.voip_stack.ha.runtime.entry import sip_trunk
from custom_components.voip_stack.ha.sip.trunk_runtime import async_stop_sip_trunk

from .support.ha_frontend import prepare_frontend_dependency
from .test_trunk_catalog_ha import catalog as catalog, custom_integrations as custom_integrations

pytestmark = pytest.mark.ha


async def unready_trunk_editor(hass, catalog, monkeypatch, register):
    from custom_components.voip_stack.ha.configuration import trunk_flow

    record = next(row for row in catalog.subentries.values() if row.data["trunk_id"] == "home")
    config = normalized_trunk_config({**record.data, "trunk_register": register,
        "trunk_options_interval": 30, "trunk_username": "line-user", "trunk_password": " opaque fixture secret ",
        "trunk_allowed_ips": [] if register else ["192.0.2.1/32"]})
    config.update(trunk_id="home", name="home")
    hass.config_entries.async_update_subentry(catalog, record, data=config)
    record = catalog.subentries[record.subentry_id]
    # Keep an unrelated line disabled so the normal reconciliation cannot start
    # an unowned client while this test observes the edited line's identity.
    other = next(row for row in catalog.subentries.values() if row.data["trunk_id"] == "work")
    hass.config_entries.async_update_subentry(catalog, other, data={**other.data, "trunk_enabled": False})
    catalog.runtime_data.trunk_configs = entry_trunk_configs(catalog)
    old = create_trunk_client(hass, config, local_ip="127.0.0.1", trunk_id="home")
    assert not old.ready
    catalog.runtime_data.services.adopt("trunk:home", old, closer=old.stop)
    monkeypatch.setattr(trunk_flow, "async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    form = await hass.config_entries.subentries.async_init((catalog.entry_id, "trunk"),
        context={"source": "reconfigure", "subentry_id": record.subentry_id})
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({}))
    return record, config, old, form


@pytest.mark.parametrize("register", [False, True], ids=["static-unready", "registered-unready"])
async def test_unchanged_unready_trunk_resaves_without_another_client(hass, catalog, monkeypatch, register):
    from custom_components.voip_stack.ha.configuration import trunk_flow

    record, config, old, form = await unready_trunk_editor(hass, catalog, monkeypatch, register)
    create = Mock(side_effect=AssertionError("Unchanged settings must not create another SIP client"))
    monkeypatch.setattr(trunk_flow, "create_trunk_client", create)
    values = form["data_schema"]({"trunk_password": ""})
    before = deepcopy(dict(record.data))
    try:
        result = await hass.config_entries.subentries.async_configure(form["flow_id"], values)
        assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        saved = catalog.subentries[record.subentry_id]
        assert normalized_trunk_config(dict(saved.data)) == normalized_trunk_config(config)
        assert saved.data["trunk_password"] == before["trunk_password"]
        assert saved.data["trunk_registration_id"] == before["trunk_registration_id"]
        assert sip_trunk(hass, "home") is old and not old.ready
        assert catalog.runtime_data.services.get("pending_trunk:home") is None
        create.assert_not_called()
    finally:
        await async_stop_sip_trunk(hass)


@pytest.mark.parametrize("register", [False, True], ids=["static", "registered"])
@pytest.mark.parametrize("field,value", [
    ("trunk_server", "other.example.org"), ("trunk_password", "replacement fixture secret"),
])
async def test_changed_unready_trunk_still_requires_candidate_validation(
        hass, catalog, monkeypatch, register, field, value):
    from custom_components.voip_stack.ha.configuration import trunk_flow

    record, config, old, form = await unready_trunk_editor(hass, catalog, monkeypatch, register)
    create = Mock(side_effect=ValueError("candidate validation rejected"))
    monkeypatch.setattr(trunk_flow, "create_trunk_client", create)
    values = form["data_schema"]({field: value, **({} if field == "trunk_password" else {"trunk_password": ""})})
    try:
        result = await hass.config_entries.subentries.async_configure(form["flow_id"], values)
        assert result["type"] == "form" and result["errors"] == {"base": "trunk_validation_failed"}
        create.assert_called_once()
        candidate = create.call_args.args[1]
        assert candidate[field] == value
        if field != "trunk_password":
            assert candidate["trunk_password"] == config["trunk_password"]
        assert catalog.subentries[record.subentry_id].data == config
        assert sip_trunk(hass, "home") is old and not old.ready
        assert catalog.runtime_data.services.get("pending_trunk:home") is None
        hass.config_entries.subentries.async_abort(form["flow_id"])
    finally:
        await async_stop_sip_trunk(hass)
