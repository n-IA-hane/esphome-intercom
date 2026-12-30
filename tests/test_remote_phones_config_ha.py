"""Remote SIP phone settings round-trip through the native HA entry editor."""

import json

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.helpers.selector import BooleanSelector, TextSelector
from homeassistant.helpers.translation import async_get_translations
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.diagnostics import TO_REDACT
from custom_components.voip_stack.ha.configuration.config import entry_transport_config
from custom_components.voip_stack.ha.configuration.remote_phones import public_host
from .test_voicemail_codes_flow_ha import custom_integrations as custom_integrations, flows as flows, open_settings

pytestmark = pytest.mark.ha

DEFAULTS = {
    "sip_remote_phones": False,
    "sip_ipv6_address": "",
    "sip_public_host": "",
    "sip_public_dns": "",
    "sip_local_networks": [],
}


@pytest.mark.parametrize("active", ["debug_mode", "show_sensitive_data", "media_capture"])
async def test_general_settings_keep_network_and_diagnostics_choices_flat(hass, flows, active):
    saved = {"sip_port": 5070, "rtp_port": 41000, "advertise_host": "10.1.2.3",
             "max_dialog_subscription_expires": 600, "debug_mode": False, "media_capture": False,
             "show_sensitive_data": False, "default_ringing_timeout": 0}
    saved[active] = True
    entry = MockConfigEntry(domain="voip_stack", version=7, minor_version=7, data=saved)
    entry.add_to_hass(hass)
    form = await open_settings(flows, entry)
    schema = form["data_schema"]
    assert saved.items() <= schema({}).items()
    assert schema.schema["network"].options["collapsed"]
    assert not schema.schema["diagnostics"].options["collapsed"]
    assert {"sip_port", "rtp_port", "advertise_host", "max_dialog_subscription_expires"} == set(
        schema.schema["network"].schema.schema)
    assert {"debug_mode", "media_capture", "show_sensitive_data"} == set(schema.schema["diagnostics"].schema.schema)
    assert "default_ringing_timeout" in schema.schema and "sip_registrar_enabled" in schema.schema
    assert schema({"sip_port": 5071}) == schema({"network": {"sip_port": 5071}})
    result = await flows.async_configure(form["flow_id"], {
        "network": {"sip_port": 5071}, "diagnostics": {active: False},
    })
    assert result["reason"] == "reconfigure_successful"
    assert {**saved, "sip_port": 5071, active: False}.items() <= entry.data.items()
    assert not {"network", "diagnostics", "advanced"}.intersection(entry.data)


async def test_general_settings_reopen_the_network_section_with_the_rejected_ports(hass, flows):
    form = await flows.async_init("voip_stack", context={"source": "user"})
    assert form["data_schema"].schema["diagnostics"].options["collapsed"]
    rejected = await flows.async_configure(form["flow_id"], {
        "network": {"sip_port": 5070, "rtp_port": 5070},
    })
    assert rejected["errors"] == {"base": "sip_rtp_port_conflict"}
    network = rejected["data_schema"].schema["network"]
    assert not network.options["collapsed"]
    suggested = {key.schema: key.description["suggested_value"] for key in network.schema.schema}
    assert suggested["sip_port"] == suggested["rtp_port"] == 5070
    corrected = await flows.async_configure(form["flow_id"], {"network": {"sip_port": 5070, "rtp_port": 40000}})
    assert corrected["type"] == "create_entry"
    assert corrected["data"]["sip_port"] == 5070


async def test_remote_phones_are_optional_on_an_isolated_lan(hass, flows):
    hass.config.external_url = None
    form = await flows.async_init("voip_stack", context={"source": "user"})
    schema = form["data_schema"].schema
    assert isinstance(schema["sip_remote_phones"], BooleanSelector)
    advanced = schema["advanced"]
    assert advanced.options["collapsed"]
    for key in ("sip_public_host", "sip_public_dns", "sip_local_networks"):
        assert isinstance(advanced.schema.schema[key], TextSelector)
    assert advanced.schema.schema["sip_local_networks"].config["multiple"]
    result = await flows.async_configure(form["flow_id"], {})
    assert result["type"] == "create_entry"
    assert DEFAULTS.items() <= result["data"].items()
    assert DEFAULTS.items() <= entry_transport_config().items()


async def test_native_sip_settings_have_labels_help_and_errors_in_every_language(hass, flows):
    await flows.async_init("voip_stack", context={"source": "user"})
    prefix = "component.voip_stack.config."
    for language in ("ar", "cs", "de", "en", "fr", "it", "pt-BR"):
        texts = await async_get_translations(hass, language, "config", {"voip_stack"})
        for key in DEFAULTS:
            section = "" if key == "sip_remote_phones" else "sections.advanced."
            for name in ("data", "data_description"):
                assert texts[f"{prefix}step.user.{section}{name}.{key}"].strip()
        for error in ("invalid_sip_ipv6_address", "invalid_sip_public_address", "invalid_sip_local_networks"):
            assert texts[f"{prefix}error.{error}"].strip()
        for section, keys in {
            "network": ("sip_port", "rtp_port", "advertise_host", "max_dialog_subscription_expires"),
            "diagnostics": ("debug_mode", "media_capture", "show_sensitive_data"),
        }.items():
            path = f"{prefix}step.user.sections.{section}"
            assert texts[f"{path}.name"].strip() and texts[f"{path}.description"].strip()
            for key in keys:
                assert texts[f"{path}.data.{key}"].strip()
                assert texts[f"{path}.data_description.{key}"].strip()


async def test_external_url_follows_ha_changes_without_copying_it_into_sip_settings(hass, flows):
    hass.config.external_url = "https://Home.Example.org:8123/ha"
    entry = MockConfigEntry(domain="voip_stack", version=7, minor_version=7, data={"advertise_host": "10.1.1.4"})
    entry.add_to_hass(hass)
    form = await open_settings(flows, entry)
    video = await flows.async_configure(form["flow_id"], {"sip_remote_phones": True, "experimental_sip_video": True})
    assert video["step_id"] == "video"
    result = await flows.async_configure(video["flow_id"], {})
    assert result["reason"] == "reconfigure_successful"
    config = entry_transport_config(entry)
    assert config["sip_remote_phones"] and config["sip_public_host"] == ""
    assert config["advertise_host"] == "10.1.1.4"
    assert public_host(hass, config) == "home.example.org"
    hass.config.external_url = "http://new.example.org."
    assert public_host(hass, config) == "new.example.org"
    hass.config.external_url = None
    assert public_host(hass, config) == ""


async def test_advanced_settings_can_be_saved_preserved_and_cleared(hass, flows):
    hass.config.external_url = None
    entry = MockConfigEntry(domain="voip_stack", version=7, minor_version=7, data={})
    entry.add_to_hass(hass)
    form = await open_settings(flows, entry)
    result = await flows.async_configure(form["flow_id"], {
        "sip_remote_phones": True,
        "advanced": {
            "sip_public_host": "  Phones.Example.org. ",
            "sip_public_dns": " 10.1.2.3 ",
            "sip_local_networks": [" 10.4.0.5/16 ", "10.4.0.0/16", "", "100.72.0.0/24"],
        },
    })
    assert result["reason"] == "reconfigure_successful"
    saved = {
        "sip_public_host": "phones.example.org",
        "sip_public_dns": "10.1.2.3",
        "sip_local_networks": ["10.4.0.0/16", "100.72.0.0/24"],
    }
    assert "advanced" not in entry.data
    assert saved.items() <= entry.data.items()
    assert saved.items() <= entry_transport_config(entry).items()
    assert public_host(hass, entry.data) == "phones.example.org"
    diagnostics = json.dumps(async_redact_data(entry.as_dict(), TO_REDACT))
    for private in (saved["sip_public_host"], saved["sip_public_dns"], *saved["sip_local_networks"]):
        assert private not in diagnostics
    form = await open_settings(flows, entry)
    assert form["data_schema"]({})["sip_remote_phones"]
    assert saved.items() <= form["data_schema"].schema["advanced"].schema({}).items()
    await flows.async_configure(form["flow_id"], {"sip_remote_phones": False})
    assert not entry.data["sip_remote_phones"] and saved.items() <= entry.data.items()
    form = await open_settings(flows, entry)
    await flows.async_configure(form["flow_id"], {"advanced": {key: DEFAULTS[key] for key in saved}})
    assert DEFAULTS.items() <= entry.data.items()


@pytest.mark.parametrize("advanced", [
    {}, {"sip_public_host": "192.168.10.2"}, {"sip_public_host": "100.70.0.1"},
    {"sip_public_host": "224.1.2.3"}, {"sip_public_host": "999.0.0.1"},
    {"sip_public_host": "sip:phones.example.org"}, {"sip_public_host": "https://phones.example.org/"},
    {"sip_public_host": "home.local"}, {"sip_public_host": "bad..example.org"},
    {"sip_public_host": "2001:db8::1"}, {"sip_public_host": "home.example.org:5060"},
    {"sip_public_dns": "dns.example.org"}, {"sip_public_dns": "0.0.0.0"},
    {"sip_public_dns": "224.0.0.1"}, {"sip_public_dns": "::1"},
    {"sip_local_networks": ["192.168.1.0"]}, {"sip_local_networks": ["10.0.0.0/33"]},
    {"sip_local_networks": ["0.0.0.0/0"]}, {"sip_local_networks": ["ff00::/8"]},
    {"sip_local_networks": ["10.0.0.0/8", "224.0.0.0/4"]},
])
async def test_invalid_remote_settings_keep_saved_lan_and_open_advanced(hass, flows, advanced):
    hass.config.external_url = "https://valid.example.org" if advanced else None
    saved = {"advertise_host": "10.1.2.3"}
    entry = MockConfigEntry(domain="voip_stack", version=7, minor_version=7, data=saved)
    entry.add_to_hass(hass)
    form = await open_settings(flows, entry)
    result = await flows.async_configure(form["flow_id"], {"sip_remote_phones": True, "advanced": advanced})
    error = "invalid_sip_local_networks" if "sip_local_networks" in advanced else "invalid_sip_public_address"
    assert result["errors"] == {"advanced": error}
    assert not result["data_schema"].schema["advanced"].options["collapsed"]
    assert entry.data == saved


@pytest.mark.parametrize("url", [
    "https://10.1.2.3:8123", "https://[::1]", "https://bad.example.org:65536",
    "https://user@phones.example.org", "https://[invalid", "invalid", "ftp://phones.example.org",
    "https://home.ex\nample.org", "https://home.arpa",
])
async def test_invalid_external_url_can_be_overridden_by_a_public_literal(hass, url):
    hass.config.external_url = url
    assert public_host(hass, {}) == ""
    assert public_host(hass, {"sip_public_host": " 1.1.1.1 "}) == "1.1.1.1"


async def test_ipv6_listener_roundtrip_and_redaction(hass, flows):
    entry = MockConfigEntry(domain="voip_stack", version=7, minor_version=7, data={})
    entry.add_to_hass(hass)
    form = await open_settings(flows, entry)
    result = await flows.async_configure(form["flow_id"], {"advanced": {
        "sip_ipv6_address": " fd12:0345::0010 ", "sip_local_networks": ["2001:db8:42::7/64"],
        "sip_public_dns": "fd12:345::1"}})
    assert result["reason"] == "reconfigure_successful"
    saved = entry_transport_config(entry)
    assert saved["sip_ipv6_address"] == "fd12:345::10"
    assert saved["sip_local_networks"] == ["2001:db8:42::/64"]
    assert "fd12:345" not in json.dumps(async_redact_data(entry.as_dict(), TO_REDACT))
    form = await open_settings(flows, entry)
    await flows.async_configure(form["flow_id"], {"advanced": {"sip_ipv6_address": ""}})
    assert entry_transport_config(entry)["sip_ipv6_address"] == ""


@pytest.mark.parametrize("value", ["::", "::1", "fe80::a", "ff02::1", "fd00::2%4",
                                  "fd00::2/64", "[fd00::2]:5060", "::ffff:192.0.2.3", "192.0.2.2"])
async def test_invalid_ipv6_listener_does_not_change_config(hass, flows, value):
    form = await flows.async_init("voip_stack", context={"source": "user"})
    result = await flows.async_configure(form["flow_id"], {"advanced": {"sip_ipv6_address": value}})
    assert result["errors"] == {"advanced": "invalid_sip_ipv6_address"}
