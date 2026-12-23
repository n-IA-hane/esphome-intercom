"""The native trunk editor keeps provider and local UDP ports independent."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from homeassistant.config_entries import ConfigSubentry, SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.helpers.selector import NumberSelector
from homeassistant.helpers.translation import async_get_translations
from pytest_homeassistant.common import MockConfigEntry
import pytest
import voluptuous as vol

from custom_components.voip_stack.config_flow import VoipStackConfigFlow
from custom_components.voip_stack.drivers.sip.trunk_identity import LocalSipPortError
from custom_components.voip_stack.ha.configuration import trunk_flow
from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.ha.configuration.trunk_client import trunk_client_config
from custom_components.voip_stack.ha.sip.trunk_selection import trunk_destination_uri

pytestmark = pytest.mark.ha


def _saved_line(hass, entry, port, *, enabled=True, trunk_port=5060):
    data = normalized_trunk_config({
        "trunk_enabled": enabled, "trunk_server": "192.0.2.10", "trunk_username": "accounts",
        "trunk_password": " fixture-only ", "trunk_local_port": port, "trunk_options_interval": 30,
        "trunk_port": trunk_port,
    })
    saved = ConfigSubentry(subentry_type="trunk", title="Accounts", unique_id="trunk:accounts",
                           data={**data, "trunk_id": "accounts", "name": "Accounts"})
    hass.config_entries.async_add_subentry(entry, saved)
    return saved


@pytest.fixture
def editor(hass, monkeypatch):
    entry = MockConfigEntry(domain="voip_stack", data={"sip_port": 5060})
    entry.add_to_hass(hass)
    flow = trunk_flow.TrunkSubentryFlowHandler()
    flow.hass = hass
    flow.context = {"source": SOURCE_USER}
    flow._get_entry = lambda: entry
    flow.async_update_and_abort = Mock(side_effect=lambda *args, **kwargs: kwargs["data"])
    candidate = SimpleNamespace(start=AsyncMock(), wait_for_registration=AsyncMock(return_value=True), stop=AsyncMock())
    monkeypatch.setattr(trunk_flow, "async_advertise_host", AsyncMock(return_value="192.0.2.2"))
    monkeypatch.setattr(trunk_flow, "create_trunk_client", Mock(return_value=candidate))
    return flow


def _connection(form):
    return form["data_schema"].schema["connection"]


def _values(**connection):
    return {"trunk_server": "192.0.2.10", "trunk_username": "sales",
            "trunk_password": "test-only", "connection": connection}


def _assert_port_error(form, code):
    assert form["step_id"] == "trunk"
    assert form["errors"]["trunk_local_port"] == form["errors"]["connection"] == f"trunk_local_port_{code}"
    assert not _connection(form).options["collapsed"]
    assert "test-only" not in str(form)


async def test_native_labels_and_selector_distinguish_local_and_remote_ports(hass, enable_custom_integrations, editor):
    labels = await async_get_translations(hass, "it", "config_subentries", ["voip_stack"])
    prefix = "component.voip_stack.config_subentries.trunk.step.trunk.sections.connection.data."
    assert labels[prefix + "trunk_port"] == "Porta SIP remota"
    assert labels[prefix + "trunk_local_port"] == "Porta SIP locale"
    form = await editor.async_step_user({"name": "Sales", "trunk_register": True})
    for invalid in (True, False, -1, 65536):
        with pytest.raises(vol.Invalid):
            form["data_schema"](_values(trunk_local_port=invalid))


@pytest.mark.parametrize("port", [None, 0, 1, 5072, 65535])
async def test_registered_line_stores_a_separate_integer_port(hass, editor, port):
    entry = editor._get_entry()
    _saved_line(hass, entry, 5070)
    form = await editor.async_step_user({"name": "Sales", "trunk_register": True})
    fields = _connection(form).schema.schema
    assert isinstance(fields["trunk_local_port"], NumberSelector)
    assert fields["trunk_local_port"].config["min"] == 0
    assert fields["trunk_port"].config["min"] == 0
    values = _values(**({"trunk_local_port": port} if port is not None else {}))
    result = await editor.async_step_trunk(form["data_schema"](values))
    assert result["type"] == "create_entry"
    saved = result["data"]
    assert type(saved["trunk_local_port"]) is int
    assert saved["trunk_local_port"] == (port or 0)
    assert saved["trunk_port"] == entry.data["sip_port"] == 5060
    candidate = trunk_flow.create_trunk_client.call_args.args[1]
    assert trunk_client_config(candidate).fixed_sip_port == saved["trunk_local_port"]
    trunk_flow.create_trunk_client.return_value.start.assert_awaited_once()


@pytest.mark.parametrize("submitted,saved_port,called_uri", [
    ({}, 5060, "sip:030123@192.0.2.10:5060;transport=udp"),
    ({"trunk_port": 5080}, 5080, "sip:030123@192.0.2.10:5080;transport=udp"),
    ({"trunk_port": 0}, 0, "sip:030123@192.0.2.10;transport=udp"),
])
async def test_remote_port_zero_leaves_registration_and_calls_to_dns(hass, editor, submitted, saved_port, called_uri):
    form = await editor.async_step_user({"name": "Sales", "trunk_register": True})
    result = await editor.async_step_trunk(form["data_schema"](_values(**submitted)))
    assert result["type"] == "create_entry"
    assert result["data"]["trunk_port"] == saved_port
    config = normalized_trunk_config(result["data"])
    assert trunk_client_config(config).port == saved_port
    assert str(trunk_destination_uri(config, "030123")) == called_uri


async def test_reopening_and_disabling_a_line_keeps_the_automatic_remote_port(hass, editor):
    saved = _saved_line(hass, editor._get_entry(), 0, trunk_port=0)
    editor._get_reconfigure_subentry = lambda: saved
    form = await editor.async_step_reconfigure({"name": "Accounts", "trunk_register": True})
    assert form["data_schema"]({})["trunk_port"] == 0
    disabled = await editor.async_step_user({"name": "Accounts", "trunk_enabled": False, "trunk_register": True})
    assert disabled["trunk_port"] == 0


@pytest.mark.parametrize("empty", [None, ""])
def test_line_saved_without_a_remote_port_keeps_5060(empty):
    assert normalized_trunk_config({"trunk_port": empty})["trunk_port"] == 5060


@pytest.mark.parametrize("port,transport,reason", [
    (-1, "udp", "invalid"), (65536, "udp", "invalid"), (True, "udp", "invalid"),
    (5070.5, "udp", "invalid"), (5072, "tcp", "unsupported"), (5072, "tls", "unsupported"),
    (5060, "udp", "in_use"), (5070, "udp", "in_use"),
])
async def test_reject_invalid_or_reserved_ports_before_registration(hass, editor, port, transport, reason):
    _saved_line(hass, editor._get_entry(), 5070)
    await editor.async_step_user({"name": "Sales", "trunk_register": True})
    result = await editor.async_step_trunk(_values(trunk_local_port=port, trunk_transport=transport))
    _assert_port_error(result, reason)
    trunk_flow.create_trunk_client.assert_not_called()


async def test_binding_failure_returns_to_connection_and_disabling_keeps_saved_line(hass, editor):
    saved = _saved_line(hass, editor._get_entry(), 5070)
    editor._get_reconfigure_subentry = lambda: saved
    form = await editor.async_step_reconfigure({"name": "Accounts", "trunk_register": True})
    candidate = trunk_flow.create_trunk_client.return_value
    candidate.start.side_effect = LocalSipPortError("in_use")
    result = await editor.async_step_trunk(form["data_schema"](_values(trunk_local_port=5072)))
    _assert_port_error(result, "in_use")
    assert result["data_schema"]({})["trunk_local_port"] == 5072
    candidate.stop.assert_awaited_once()
    editor.async_update_and_abort.assert_not_called()
    disabled = await editor.async_step_user({"name": "Accounts", "trunk_enabled": False, "trunk_register": True})
    assert not disabled["trunk_enabled"]
    assert disabled["trunk_local_port"] == 5070
    assert disabled["trunk_password"] == saved.data["trunk_password"]


@pytest.mark.parametrize("automatic", [False, True])
async def test_reconfigure_retains_own_port_until_reset_to_automatic(hass, editor, monkeypatch, automatic):
    saved = _saved_line(hass, editor._get_entry(), 5070)
    editor._get_reconfigure_subentry = lambda: saved
    old = SimpleNamespace(config=trunk_client_config(saved.data))
    monkeypatch.setattr(trunk_flow, "sip_trunk", lambda *_args: old)
    form = await editor.async_step_reconfigure({"name": "Accounts", "trunk_register": True})
    assert form["data_schema"]({})["trunk_local_port"] == 5070
    changes = {"connection": {"trunk_local_port": 0}} if automatic else {}
    result = await editor.async_step_trunk(form["data_schema"](changes))
    assert result["trunk_password"] == saved.data["trunk_password"]
    assert result["trunk_local_port"] == (0 if automatic else 5070)
    assert trunk_flow.create_trunk_client.call_count == int(automatic)


async def test_switch_to_static_drops_hidden_udp_port(hass, editor):
    saved = _saved_line(hass, editor._get_entry(), 5070)
    editor._get_reconfigure_subentry = lambda: saved
    form = await editor.async_step_reconfigure({"name": "Accounts", "trunk_register": False})
    assert "trunk_local_port" not in _connection(form).schema.schema
    values = form["data_schema"]({"incoming": {"trunk_allowed_ips": ["192.0.2.10"]}})
    result = await editor.async_step_trunk(values)
    assert not result["trunk_register"]
    assert result["trunk_local_port"] == 0


@pytest.mark.parametrize("enabled", [False, True])
async def test_phone_port_cannot_take_an_active_registration_port(hass, editor, enabled):
    entry = editor._get_entry()
    _saved_line(hass, entry, 5070, enabled=enabled)
    flow = VoipStackConfigFlow()
    flow.hass = hass
    flow.context = {"source": SOURCE_RECONFIGURE}
    flow._get_reconfigure_entry = lambda: entry
    flow._finish_optional_features = AsyncMock(return_value={"type": "ok"})
    form = await flow.async_step_user()
    result = await flow.async_step_user(form["data_schema"]({"sip_port": 5070}))
    if enabled:
        assert result["errors"] == {"sip_port": "trunk_local_port_in_use"}
        flow._finish_optional_features.assert_not_awaited()
    else:
        assert result["type"] == "ok"


async def test_edit_disabled_line_without_contacting_its_provider(hass, editor):
    entry = editor._get_entry()
    saved = _saved_line(hass, entry, 5070, enabled=False)
    editor._get_reconfigure_subentry = lambda: saved
    form = await editor.async_step_reconfigure({"name": "Accounts", "trunk_register": True,
                                               "trunk_enabled": False, "configure_disabled": True})
    result = await editor.async_step_trunk(form["data_schema"](_values(trunk_local_port=5072)))
    assert not result["trunk_enabled"] and result["trunk_local_port"] == 5072
    assert result["trunk_register"] and "configure_disabled" not in result
    trunk_flow.create_trunk_client.assert_not_called()
    trunk_flow.async_advertise_host.assert_not_awaited()


async def test_offline_edit_never_disables_a_live_line(hass, editor):
    saved = _saved_line(hass, editor._get_entry(), 5070)
    editor._get_reconfigure_subentry = lambda: saved
    result = await editor.async_step_reconfigure({"name": "Accounts", "trunk_register": True,
                                                 "configure_disabled": True})
    assert result["reason"] == "trunk_changed"
    trunk_flow.create_trunk_client.assert_not_called()
    editor.async_update_and_abort.assert_not_called()
