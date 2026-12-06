"""Native sections are one presentation of the existing flat form contract."""

from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import NumberSelector, TextSelector
import pytest
import voluptuous as vol

from custom_components.voip_stack.ha.configuration.form_fields import SectionedSchema

pytestmark = pytest.mark.ha


def form(*, errors=None):
    flat = vol.Schema({vol.Required("name"): TextSelector(),
        vol.Optional("port", default=5060): NumberSelector({"min": 1, "max": 65535}),
        vol.Optional("domain", default=""): TextSelector()})
    return SectionedSchema(flat, {"connection": {"port", "domain"}}, errors=errors)


@pytest.mark.parametrize("values", [
    {"name": "Carrier", "port": 5070},
    {"name": "Carrier", "connection": {"port": 5070}},
    {"name": "Carrier", "port": 5070, "connection": {"port": 5070}},
])
def test_native_and_legacy_payloads_use_the_same_flat_validator(values):
    assert form()(values) == {"name": "Carrier", "port": 5070, "domain": ""}


@pytest.mark.parametrize("nested", ["not-a-section", {"unknown": True}])
def test_malformed_native_section_is_a_native_field_error(nested):
    with pytest.raises(vol.Invalid) as raised:
        form()({"name": "Carrier", "connection": nested})
    assert raised.value.path == ["connection"]


def test_explicit_native_section_overrides_prefilled_flat_values_without_bypassing_validation():
    assert form()({"name": "Carrier", "port": 5060, "connection": {"port": 5070}}) == {
        "name": "Carrier", "port": 5070, "domain": ""}
    with pytest.raises(vol.Invalid):
        form()({"name": "Carrier", "port": 5060, "connection": {"port": 0}})


@pytest.mark.parametrize("errors", [None, {"port": "invalid_port"}])
def test_native_serialization_opens_only_the_section_with_an_error(errors):
    schema = form(errors=errors)
    assert {key.schema for key in schema.schema} == {"name", "connection"}
    child = next(value for key, value in schema.schema.items() if key.schema == "connection")
    assert cv.custom_serializer(child)["expanded"] is bool(errors)
    assert schema({"name": "Carrier"}) == {"name": "Carrier", "port": 5060, "domain": ""}
    with pytest.raises(vol.Invalid):
        schema({"name": "Carrier", "connection": {"port": 0}})
