"""Conditional physical-phone steps use Next without changing their staged data."""

import pytest

from .test_physical_phone_flow_ha import (
    bindings,
    custom_integration_path as custom_integration_path,
    identity,
    phone_lab as phone_lab,
    physical_flow as physical_flow,
    reconfigure,
    start,
    submit,
)

pytestmark = pytest.mark.ha


async def test_identity_account_and_binding_steps_report_that_the_flow_can_continue(physical_flow):
    from custom_components.voip_stack.ha.configuration.physical_phone_flow import CREATE_ACCOUNT

    state = physical_flow
    form = await start(state)
    assert form["last_step"] is False
    created = await submit(state, form, identity())
    assert created["reason"] == "phone_configured"
    form = await reconfigure(state, "bindings")
    assert form["last_step"] is False
    form = await submit(state, form, bindings(lines=[{"slot": "1", "endpoint_id": CREATE_ACCOUNT}], keys=[]))
    assert form["step_id"] == "account" and form["last_step"] is False
    form = await submit(state, form, {"name": "New line", "username": "new-step", "password": "fixture-only"})
    assert form["step_id"] == "bindings" and form["last_step"] is False
    assert all(record.data.get("username") != "new-step" for record in state.lab.entry.subentries.values())
    completed = await submit(state, form, form["data_schema"]({}))
    assert completed["reason"] == "reconfigure_successful"


async def test_final_language_override_keeps_the_submit_button(physical_flow):
    state = physical_flow
    form = await start(state)
    language = await submit(state, form, identity(follow_ha_language=False))
    assert language["step_id"] == "language"
    assert language.get("last_step") is not False
    completed = await submit(state, language, {"language": "it"})
    assert completed["reason"] == "phone_configured"
