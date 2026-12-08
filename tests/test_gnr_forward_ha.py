"""A trunk number can be rewritten by a native HA template on the same call."""

import asyncio

import pytest
from homeassistant.config_entries import ConfigSubentry

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.configuration.const import DOMAIN
from custom_components.voip_stack.ha.configuration.phone_config import (
    phone_subentry_by_endpoint_id,
    sync_registry_from_entry,
)
from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.pbx.plan.roster import dump_roster_json

from .test_automation_originate_ha import assert_call_resources_released, lab as lab
from .test_native_route_precedence_ha import attach
from .test_peer_trunk_ingress_ha import bind_peer, peer_client

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("second_forward", [False, True], ids=["direct", "forward-again"])
async def test_forward_template_preserves_original_numbers_and_leading_zero(lab, second_forward):
    entry, = lab.hass.config_entries.async_entries(DOMAIN)
    phone_index = 1 if second_forward else 0
    phone = phone_subentry_by_endpoint_id(entry, f"bedroom{phone_index}")
    extension = "456" if second_forward else "007"
    lab.hass.config_entries.async_update_subentry(
        entry, phone, data={**phone.data, "extension": extension}
    )
    if second_forward:
        lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="contact",
            title="Range reception",
            unique_id="contact:range-reception",
            data={
                "id": "range-reception",
                "name": "Range reception",
                "extension": "007",
                "metadata": {"virtual_endpoint": "automation", "automation_timeout": 30},
            },
        ))
    sync_registry_from_entry(lab.hass, entry)
    registrar = integration_services(lab.hass).get("registrar")
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    lab.hass.states.async_set(
        "sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)}
    )
    bind_peer(lab)
    lab.runtime.trunk_configs["remote"]["trunk_inbound_default_target"] = f"bedroom{1 - phone_index}"
    caller_number = "+3902123456"
    called_number = "055007"
    caller = peer_client("UDP", caller=caller_number)
    runs = []
    try:
        runs.append(await attach(lab, {"ingress": "trunk"}, [
            {"condition": "template", "value_template":
                "{{ (trigger.call.called_number_raw | default('', true)) is match('^055[0-9]{3}$') }}"},
            {"action": "voip_stack.forward", "data": {"destination": "{{ trigger.call.called_number_raw[3:] }}"}},
        ]))
        if second_forward:
            runs.append(await attach(lab, {"destination": "Range reception"}, [
                {"action": "voip_stack.forward", "data": {
                    "destination": "{{ '456' if trigger.call.called_number_raw == '055007' else 'missing' }}",
                }},
            ], trigger_name="voip_stack.call_received"))

        state = await caller.invite(
            target=called_number, remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3,
        )
        if state == "ringing":
            state = await caller.wait_for_final(timeout=3)
        assert state == "in_call"
        await asyncio.wait_for(lab.phones[phone_index].answered.wait(), 3)
        await asyncio.gather(*(task for run in runs for task in run.tasks))
        assert all(len(run.snapshots) == 1 for run in runs)
        snapshots = [run.snapshots[0] for run in runs]
        assert {item["call_id"] for item in snapshots} == {caller.dialog_ids.call_id}
        assert len({item["generation"] for item in snapshots}) == 1
        for item in snapshots:
            assert item["caller_number"] == caller_number
            assert item["called_number"] == item["called_number_raw"] == called_number
        invite, = lab.phones[phone_index].invites
        assert sip.parse_sip_uri(sip.name_addr_uri(invite.header("From"))).user == caller_number
        assert not lab.phones[1 - phone_index].invites
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        await caller.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert_call_resources_released(lab)
    finally:
        for run in runs:
            run.detach()
            for task in run.tasks:
                if not task.done():
                    task.cancel()
        active = lab.calls.get_session(caller.dialog_ids.call_id)
        if active is not None and active.live:
            await caller.terminate()
        await caller.close()
        await asyncio.gather(*(task for run in runs for task in run.tasks), return_exceptions=True)
