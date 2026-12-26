"""Retry a real account form without dropping the submitted fields."""

import probatio
import pytest
from homeassistant.config_entries import ConfigSubentry, SOURCE_USER
from homeassistant.helpers import config_validation as cv

from .test_group_configuration_native_ha import prepare_flows
from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    phone_lab as phone_lab,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize(("field", "username", "extension"), [
    ("name", "", "305"), ("extension", "new-login", "301"), ("username", "casa", "305"),
])
async def test_account_retry_retains_section_values_and_identifies_owner(phone_lab, field, username, extension):
    lab = phone_lab
    prepare_flows(lab)
    other = ConfigSubentry(subentry_type="phone", title="Cucina", unique_id="phone:Casa",
        data={"kind": "sip_account", "name": "Cucina", "username": "Casa",
              "extension": "301", "password": "other-fixture"})
    lab.hass.config_entries.async_add_subentry(lab.entry, other)
    flow = lab.hass.config_entries.subentries
    first = await flow.async_init((lab.entry.entry_id, "phone"), context={"source": SOURCE_USER})
    retry = await flow.async_configure(first["flow_id"], {
        "name": "Casa", "extension": extension, "username": username, "password": "new-fixture",
        "settings": {"dnd": True, "video_enabled": False, "voicemail_enabled": True},
        "identity": {"allow_external_calls": False},
    })
    assert retry["type"] == "form"
    assert retry["errors"][field] == f"phone_{field}_taken"
    assert retry["description_placeholders"]["phone"] == "Cucina"
    schema = probatio.to_field_list(retry["data_schema"], custom_serializer=cv.custom_serializer)
    fields = {item["name"]: item for section in schema for item in section.get("schema", [section])}
    def displayed(key):
        row = fields[key]
        return row.get("description", {}).get("suggested_value", row.get("default"))
    assert [displayed(key) for key in ("name", "extension", "username")] == ["Casa", extension, username]
    assert displayed("dnd") and displayed("voicemail_enabled")
    assert not displayed("video_enabled") and not displayed("allow_external_calls")
    assert displayed("password") == "new-fixture"
    assert "new-fixture" not in str(retry["description_placeholders"])
    corrected = {key: displayed(key) for key in fields if displayed(key) is not None}
    corrected.update(username="new-login", extension="305")
    result = await flow.async_configure(first["flow_id"], corrected)
    assert result["type"] == "create_entry"
    assert result["data"]["name"] == "Casa" and result["data"]["username"] == "new-login"
    assert result["data"]["dnd"] and result["data"]["voicemail"]["enabled"]
