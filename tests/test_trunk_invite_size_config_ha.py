"""Native trunk forms retain explicit signaling budgets independently of media."""

from unittest.mock import Mock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.config_flow import VoipStackConfigFlow
from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.ha.configuration.trunk_client import trunk_client_config
from custom_components.voip_stack.ha.configuration.trunk_form import TrunkFormMixin, _disabled_trunk_data


pytestmark = pytest.mark.ha


class _TrunkForm(TrunkFormMixin, VoipStackConfigFlow):
    """Use the production schema with storage isolated from registration."""


def _form(hass, existing=None):
    existing = dict(existing or {})
    form = _TrunkForm()
    form.hass = hass
    entry = MockConfigEntry(domain="voip_stack", data=existing)
    form._current_entry_data = lambda: (entry, existing)
    form._store_entry = Mock(side_effect=lambda data: data)
    return form


def _values(**extra):
    return {
        "trunk_server": "provider.example.org", "trunk_username": "line",
        "trunk_password": " fixture-only opaque password ",
        "trunk_inbound_default_target": "Reception", **extra,
    }


@pytest.mark.parametrize("permission,mtu", [(False, 0), (True, 1280), (False, 576), (True, 65535)])
async def test_invite_size_controls_round_trip_through_advanced_and_client(hass, permission, mtu):
    form = _form(hass)
    schema = (await form.async_step_trunk())["data_schema"]
    data = schema(_values(advanced={
        "trunk_allow_large_invite_tcp": permission, "trunk_path_mtu": mtu,
    }))
    stored = await form.async_step_trunk(data)
    normalized = normalized_trunk_config(stored)
    client = trunk_client_config(normalized)
    assert client.allow_large_invite_tcp is permission
    assert client.path_mtu == mtu
    assert isinstance(client.path_mtu, int)
    assert client.transport == "udp"
    assert client.password == " fixture-only opaque password "
    assert client.media_nat_mode == "auto"


async def test_invite_budget_omitted_advanced_keeps_existing_values_and_media(hass):
    existing = {
        "trunk_allow_large_invite_tcp": True, "trunk_path_mtu": 1280,
        "trunk_media_nat": "direct", "trunk_audio_codecs": ["G722", "OPUS"],
    }
    form = _form(hass, existing)
    schema = (await form.async_step_trunk())["data_schema"]
    stored = await form.async_step_trunk(schema(_values()))
    normalized = normalized_trunk_config(stored)
    assert normalized["trunk_allow_large_invite_tcp"] is True
    assert normalized["trunk_path_mtu"] == 1280
    assert normalized["trunk_media_nat"] == "direct"
    assert normalized["trunk_audio_codecs"] == [
        {"codec": "G722", "enabled": True}, {"codec": "OPUS", "enabled": True},
    ]


@pytest.mark.parametrize("mtu", [1, 575, 1200.5])
async def test_invalid_nonzero_mtu_is_rejected_without_storing(hass, mtu):
    form = _form(hass)
    schema = (await form.async_step_trunk())["data_schema"]
    data = schema(_values())
    data["advanced"] = {"trunk_path_mtu": mtu}
    result = await form.async_step_trunk(data)
    assert result["type"] == "form"
    assert result["errors"] == {"advanced": "advanced_policy_invalid"}
    form._store_entry.assert_not_called()


def test_disable_preserves_explicit_tcp_permission_and_known_mtu():
    existing = {"trunk_allow_large_invite_tcp": True, "trunk_path_mtu": 1280}
    disabled = _disabled_trunk_data({}, existing)
    normalized = normalized_trunk_config(disabled)
    assert normalized["trunk_allow_large_invite_tcp"] is True
    assert normalized["trunk_path_mtu"] == 1280
    assert normalized["trunk_enabled"] is False
