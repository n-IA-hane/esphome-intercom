"""Choose the numeric aliases of the PBX functions on their own page."""

import pytest
from homeassistant.helpers.selector import TextSelector
from pytest_homeassistant.common import MockConfigEntry

from .support.ha_frontend import prepare_frontend_dependency
from .test_voicemail_ha import custom_integrations as custom_integrations

pytestmark = pytest.mark.ha

DEFAULTS = {"voicemail_own_code": "*97", "voicemail_login_code": "*98", "voicemail_deposit_prefix": "*60"}
CUSTOM = {"voicemail_own_code": "*11", "voicemail_login_code": "*12", "voicemail_deposit_prefix": "*13"}
QUEUE = {"queue_login_code": "*45", "queue_pause_code": "*46"}
NO_QUEUE = dict.fromkeys(QUEUE, "")


@pytest.fixture
def flows(hass, custom_integrations):
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    return hass.config_entries.flow


async def open_settings(flows, entry):
    menu = await flows.async_init("voip_stack", context={"source": "reconfigure", "entry_id": entry.entry_id})
    return await flows.async_configure(menu["flow_id"], {"next_step_id": "user"})


async def open_codes(flows, entry):
    menu = await flows.async_init("voip_stack", context={"source": "reconfigure", "entry_id": entry.entry_id})
    assert menu["menu_options"].index("feature_codes") == 1
    return await flows.async_configure(menu["flow_id"], {"next_step_id": "feature_codes"})


def saved_entry(hass, data):
    entry = MockConfigEntry(domain="voip_stack", version=7, minor_version=7, data=data)
    entry.add_to_hass(hass)
    return entry


def shown(form):
    return {key.schema: key.description["suggested_value"] for key in form["data_schema"].schema}


async def test_install_saves_the_effective_codes_without_asking(flows):
    form = await flows.async_init("voip_stack", context={"source": "user"})
    assert not DEFAULTS.keys() & {key.schema for key in form["data_schema"].schema["advanced"].schema.schema}
    result = await flows.async_configure(form["flow_id"], {})
    assert result["type"] == "create_entry"
    assert (DEFAULTS | NO_QUEUE).items() <= result["data"].items()


async def test_codes_have_their_own_page_and_preserve_every_other_setting(hass, flows):
    voice = {"tts_entity_id": "tts.saved", "language": "it"}
    entry = saved_entry(hass, {"voicemail": voice})
    form = await open_codes(flows, entry)
    assert form["step_id"] == "feature_codes" and shown(form) == DEFAULTS | NO_QUEUE
    assert all(isinstance(field, TextSelector) for field in form["data_schema"].schema.values())
    result = await flows.async_configure(form["flow_id"], CUSTOM)
    assert result["reason"] == "reconfigure_successful"
    assert (CUSTOM | NO_QUEUE).items() <= entry.data.items() and entry.data["voicemail"] == voice
    assert shown(await open_codes(flows, entry)) == CUSTOM | NO_QUEUE


async def test_general_settings_keep_the_saved_codes(hass, flows):
    entry = saved_entry(hass, CUSTOM | QUEUE)
    menu = await flows.async_init("voip_stack", context={"source": "reconfigure", "entry_id": entry.entry_id})
    form = await flows.async_configure(menu["flow_id"], {"next_step_id": "user"})
    result = await flows.async_configure(form["flow_id"], {"advanced": {"media_timeout": 99}})
    assert result["reason"] == "reconfigure_successful"
    assert (CUSTOM | QUEUE).items() <= entry.data.items()


@pytest.mark.parametrize(("changes", "conflict"), [
    ({"voicemail_own_code": "97"}, None),
    ({"voicemail_login_code": "*97"}, None),
    ({"voicemail_own_code": "*601"}, None),
    ({"voicemail_deposit_prefix": "*81"}, None),
    ({"queue_login_code": "*97"}, None),
    ({"queue_pause_code": "46"}, None),
    ({"queue_login_code": "*4", "queue_pause_code": "*46"}, None),
    ({"voicemail_own_code": "*41"}, "*41"),
    ({"voicemail_deposit_prefix": "*42"}, "*42101"),
    ({"queue_login_code": "*42"}, "*42101"),
])
async def test_invalid_codes_leave_saved_routes_untouched_and_stay_visible(hass, flows, changes, conflict):
    saved = {"parking": {"access": "*41", "slots": ["*42101"]}}
    entry = saved_entry(hass, saved)
    form = await open_codes(flows, entry)
    result = await flows.async_configure(form["flow_id"], DEFAULTS | changes)
    assert result["errors"] == {"base": "voicemail_code_in_use" if conflict else "invalid_mailbox_codes"}
    if conflict:
        assert result["description_placeholders"]["route"] == conflict
    assert shown(result) == DEFAULTS | NO_QUEUE | changes
    assert entry.data == saved


async def test_an_emptied_queue_alias_is_removed(hass, flows):
    entry = saved_entry(hass, DEFAULTS | QUEUE)
    form = await open_codes(flows, entry)
    assert shown(form) == DEFAULTS | QUEUE
    # The frontend leaves an emptied optional field out of the submission.
    result = await flows.async_configure(form["flow_id"], DEFAULTS)
    assert result["reason"] == "reconfigure_successful"
    assert (DEFAULTS | NO_QUEUE).items() <= entry.data.items()
