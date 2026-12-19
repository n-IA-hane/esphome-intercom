"""Physical binding row names are presentation, never another binding store."""

from copy import deepcopy
import json
from types import SimpleNamespace

from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers.selector import ObjectSelector
import pytest
import voluptuous as vol

from custom_components.voip_stack.ha.configuration.physical_phone import (
    account_physical_bindings,
    account_physical_bindings_form_rows,
    account_physical_bindings_from_form,
    account_physical_bindings_selector,
    normalize_physical_phone,
)
from .test_physical_phone_flow_ha import (
    PIN,
    custom_integration_path as custom_integration_path,
    identity,
    phone_lab as phone_lab,
    physical_flow as physical_flow,
)

pytestmark = pytest.mark.ha


def binding(phone, slot):
    return json.dumps([phone, slot], separators=(",", ":"))


def test_row_names_reuse_real_options_without_exposing_an_editable_title():
    rows = [{"phone_id": "first-private-id", "slot": "1", "transport": "tcp"},
            {"phone_id": "first-private-id", "slot": "2", "transport": "udp"},
            {"phone_id": "second-private-id", "slot": "1", "transport": "udp"}]
    options = [{"value": binding("first-private-id", "1"), "label": "Desk phone (1)"},
               {"value": binding("first-private-id", "2"), "label": "Desk phone (2)"},
               {"value": binding("second-private-id", "1"), "label": "Kitchen phone (1)"}]
    form = account_physical_bindings_form_rows(rows, options=options)
    assert [row["_label"] for row in form] == [option["label"] for option in options]
    assert len({row["_label"] for row in form}) == 3
    selector = account_physical_bindings_selector(SimpleNamespace(subentries={}), options=options)
    config = selector.serialize()["selector"]["object"]
    # HA's Add dialog returns only the edited fields. The row must have a
    # readable title even before Submit and never display an internal ID.
    assert config["label_field"] == "binding"
    assert set(config["fields"]) == {"binding", "transport"}
    native = ObjectSelector(config)
    edited = native(selector.display_rows(rows))
    assert [row[config["label_field"]] for row in edited] == [opt["label"] for opt in options]
    assert account_physical_bindings_from_form(selector(edited)) == rows
    assert account_physical_bindings_from_form(selector(form)) == rows


def test_identical_display_names_keep_separate_choices_for_the_same_line():
    rows = [{"phone_id": name, "slot": "1", "transport": "udp"} for name in ("left", "right")]
    options = [{"value": binding(row["phone_id"], "1"), "label": "Desk (1)"} for row in rows]
    selector = account_physical_bindings_selector(SimpleNamespace(subentries={}), options=options)
    display = selector.display_rows(rows)
    assert [item["binding"] for item in display] == ["Desk (1)", "Desk (1) #2"]
    assert account_physical_bindings_from_form(selector(display[::-1])) == rows[::-1]
    with pytest.raises(vol.Invalid, match="invalid_phone_bindings"):
        selector([{"binding": "Desk (1) #3"}])


@pytest.mark.parametrize("forged", ["Another phone (9)", {"technical_id": "not-authoritative"}])
def test_client_row_name_is_ignored_and_rederived_from_the_selected_binding(forged):
    rows = [{"phone_id": "private-id", "slot": "3", "transport": "tcp"}]
    options = [{"value": binding("private-id", "3"), "label": "Hall phone (3)"}]
    selector = account_physical_bindings_selector(SimpleNamespace(subentries={}), options=options)
    incoming = account_physical_bindings_form_rows(rows)
    incoming[0]["_label"] = forged
    assert selector(incoming)[0]["_label"] == "Hall phone (3)"
    assert account_physical_bindings_from_form(selector(incoming)) == rows
    assert account_physical_bindings_from_form([{**rows[0], "_label": forged}]) == rows
    with pytest.raises(vol.Invalid, match="invalid_phone_bindings"):
        selector([{**incoming[0], "editable_title": "unsupported"}])


def test_changed_binding_recomputes_its_label_and_keeps_the_selected_transport():
    options = [{"value": binding("private-id", "1"), "label": "Desk phone (1)"},
               {"value": binding("private-id", "2"), "label": "Desk phone (2)"}]
    selector = account_physical_bindings_selector(SimpleNamespace(subentries={}), options=options)
    form = account_physical_bindings_form_rows(
        [{"phone_id": "private-id", "slot": "1", "transport": "tcp"}], options=options)
    form[0]["binding"] = binding("private-id", "2")
    corrected = selector(form)
    assert corrected[0]["_label"] == "Desk phone (2)"
    assert account_physical_bindings_from_form(corrected) == [
        {"phone_id": "private-id", "slot": "2", "transport": "tcp"}]


@pytest.mark.parametrize("provisioning", [False, True])
async def test_native_account_reopen_and_save_preserves_the_exact_physical_lines(physical_flow, provisioning):
    from custom_components.voip_stack.ha.configuration.phone_config import phone_subentry_by_endpoint_id

    state = physical_flow
    saved = []
    for data in (
        {**identity(), "lines": [{"slot": "1", "endpoint_id": "481", "transport": "udp"},
                                 {"slot": "2", "endpoint_id": "481", "transport": "tcp"}]},
        {**identity(name="Kitchen phone", mac="00:11:22:33:44:66"),
         "lines": [{"slot": "1", "endpoint_id": "481", "transport": "tcp"}]},
    ):
        normalized = normalize_physical_phone({**data, "keys": [], "catalog_commit": PIN})
        record = ConfigSubentry(subentry_type="physical_phone", title=normalized["name"],
            unique_id="physical_phone:" + normalized["phone_id"], data=normalized)
        state.lab.hass.config_entries.async_add_subentry(state.lab.entry, record)
        saved.append(record)
    before = {record.subentry_id: deepcopy(record.data["lines"]) for record in saved}
    original_bindings = account_physical_bindings(state.lab.entry, "481")
    account = phone_subentry_by_endpoint_id(state.lab.entry, "481")
    state.lab.hass.config_entries.async_update_entry(state.lab.entry,
        data={**state.lab.entry.data, "phone_provisioning": {"enabled": provisioning}})
    catalog_before = list(state.catalog.calls)

    async def reopen():
        return await state.lab.hass.config_entries.subentries.async_init(
            (state.lab.entry.entry_id, "phone"),
            context={"source": "reconfigure", "subentry_id": account.subentry_id})

    form = await reopen()
    assert form["type"] == "form" and form["step_id"] == "sip_account"
    values = form["data_schema"]({})
    assert [row["_label"] for row in values["physical_bindings"]] == [
        "Desk phone (1)", "Desk phone (2)", "Kitchen phone (1)"]
    for row in values["physical_bindings"]:
        row["_label"] = "Forged client title"
    completed = await state.lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert completed["type"] == "abort" and completed["reason"] == "reconfigure_successful"
    assert account_physical_bindings(state.lab.entry, "481") == original_bindings
    assert "physical_bindings" not in phone_subentry_by_endpoint_id(state.lab.entry, "481").data
    for record in saved:
        persisted = state.lab.entry.subentries[record.subentry_id].data
        assert persisted["lines"] == before[record.subentry_id]
        assert not any("_label" in row for row in persisted["lines"])
    reopened = await reopen()
    assert [row["_label"] for row in reopened["data_schema"]({})["physical_bindings"]] == [
        "Desk phone (1)", "Desk phone (2)", "Kitchen phone (1)"]
    if not provisioning:
        assert state.catalog.calls == catalog_before
