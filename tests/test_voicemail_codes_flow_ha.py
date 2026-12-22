"""Configure PBX voicemail codes through the native advanced settings."""

import pytest
from homeassistant.helpers.selector import TextSelector
from pytest_homeassistant.common import MockConfigEntry

from .support.ha_frontend import prepare_frontend_dependency
from .test_voicemail_ha import custom_integrations as custom_integrations

pytestmark = pytest.mark.ha

DEFAULTS = {"voicemail_own_code": "*97", "voicemail_login_code": "*98", "voicemail_deposit_prefix": "*60"}
CUSTOM = {"voicemail_own_code": "*11", "voicemail_login_code": "*12", "voicemail_deposit_prefix": "*13"}


@pytest.fixture
def flows(hass, custom_integrations):
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    return hass.config_entries.flow


async def open_settings(flows, entry):
    menu = await flows.async_init("voip_stack", context={"source": "reconfigure", "entry_id": entry.entry_id})
    return await flows.async_configure(menu["flow_id"], {"next_step_id": "user"})


async def test_install_shows_and_persists_effective_voicemail_codes_without_opening_advanced(flows):
    form = await flows.async_init("voip_stack", context={"source": "user"})
    advanced = form["data_schema"].schema["advanced"]
    assert advanced.options["collapsed"]
    assert all(isinstance(advanced.schema.schema[key], TextSelector) for key in DEFAULTS)
    assert DEFAULTS.items() <= advanced.schema({}).items()
    result = await flows.async_configure(form["flow_id"], {})
    assert result["type"] == "create_entry"
    assert DEFAULTS.items() <= result["data"].items()
    assert "advanced" not in result["data"]


async def test_reconfigure_changes_only_requested_codes_and_preserves_voice(hass, flows):
    voice = {"tts_entity_id": "tts.saved", "language": "it"}
    entry = MockConfigEntry(domain="voip_stack", version=7, minor_version=7, data={"voicemail": voice})
    entry.add_to_hass(hass)
    form = await open_settings(flows, entry)
    result = await flows.async_configure(form["flow_id"], {"advanced": CUSTOM})
    assert result["reason"] == "reconfigure_successful"
    assert CUSTOM.items() <= entry.data.items()
    assert "advanced" not in entry.data
    form = await open_settings(flows, entry)
    assert CUSTOM.items() <= form["data_schema"].schema["advanced"].schema({}).items()
    result = await flows.async_configure(form["flow_id"], {"advanced": {"voicemail_own_code": "*97"}})
    assert result["reason"] == "reconfigure_successful"
    assert {**CUSTOM, "voicemail_own_code": "*97"}.items() <= entry.data.items()
    assert entry.data["voicemail"] == voice


async def test_new_codes_survive_video_and_assist_steps(flows):
    form = await flows.async_init("voip_stack", context={"source": "user"})
    video = await flows.async_configure(form["flow_id"], {
        "advanced": CUSTOM, "experimental_sip_video": True, "assist_endpoint_enabled": True,
    })
    assert video["step_id"] == "video"
    assist = await flows.async_configure(video["flow_id"], {})
    assert assist["step_id"] == "assist"
    result = await flows.async_configure(assist["flow_id"], {"assist_extension": "401"})
    assert result["type"] == "create_entry"
    assert CUSTOM.items() <= result["data"].items()


@pytest.mark.parametrize(("changes", "conflict"), [
    ({"voicemail_own_code": "97"}, None),
    ({"voicemail_login_code": "*97"}, None),
    ({"voicemail_own_code": "*601"}, None),
    ({"voicemail_deposit_prefix": "*81"}, None),
    ({"voicemail_own_code": "*41"}, "*41"),
    ({"voicemail_deposit_prefix": "*42"}, "*42101"),
])
async def test_invalid_codes_leave_saved_routes_untouched_and_reopen_advanced(hass, flows, changes, conflict):
    saved = {"parking": {"access": "*41", "slots": ["*42101"]}}
    entry = MockConfigEntry(domain="voip_stack", version=7, minor_version=7, data=saved)
    entry.add_to_hass(hass)
    form = await open_settings(flows, entry)
    result = await flows.async_configure(form["flow_id"], {"advanced": changes})
    assert result["errors"] == {"advanced": "voicemail_code_in_use" if conflict else "invalid_mailbox_codes"}
    if conflict:
        assert result["description_placeholders"]["route"] == conflict
    advanced = result["data_schema"].schema["advanced"]
    assert not advanced.options["collapsed"]
    assert changes.items() <= {key.schema: key.description["suggested_value"] for key in advanced.schema.schema
                               if key.schema in changes}.items()
    assert entry.data == saved
