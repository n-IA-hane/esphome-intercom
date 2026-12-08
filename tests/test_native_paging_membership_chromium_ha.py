"""The card edits canonical paging membership through native HA authentication."""

import json

import pytest
from homeassistant.config_entries import ConfigSubentry

from custom_components.voip_stack.ha.configuration.paging_config import normalize_paging_group
from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
from custom_components.voip_stack.ha.runtime.entity_identity import shared_entity_ids
from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
from custom_components.voip_stack.ha.services import services
from custom_components.voip_stack.ha.services.group_membership_commands import (
    async_set_phone_memberships_service, async_set_phone_queues,
)
from custom_components.voip_stack.ha.services.phone_state import async_get_phone_state
from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
from tests.support.native_authenticated_browser import NativeCard, native_browser_server
from tests.test_automation_originate_ha import lab as lab
from tests.test_native_browser_authorization_chromium_ha import native_local_accounts as native_local_accounts

pytestmark = [pytest.mark.ha, pytest.mark.browser_real]


@pytest.mark.parametrize("ring_name_length", [40, 155])
async def test_native_card_clears_and_restores_canonical_paging_memberships(
    native_local_accounts, hass_client_no_auth, hass_admin_user, hass_access_token, tmp_path, caplog, ring_name_length,
):
    caplog.set_level("WARNING", logger="aiohttp.access")
    caplog.set_level("WARNING", logger="homeassistant.components.websocket_api.http.connection")
    lab = native_local_accounts
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    records = {}
    for identity, name, members, enabled in (
        ("office", "Office announcements", ["Reception", "Office"], True),
        ("empty", "Empty, upstairs", [], True),
        ("disabled", "Disabled group", ["Reception"], False),
    ):
        data = normalize_paging_group({"name": name, "members": members,
            "enabled": enabled, "answer_timeout": 7, "timeout": 41}, identity=identity)
        record = ConfigSubentry(subentry_type="paging", title=name,
            unique_id="paging:" + identity, data=data)
        lab.hass.config_entries.async_add_subentry(entry, record)
        records[identity] = record
    group_choices = {}
    for kind in ("queue", "ring"):
        group_choices[kind] = []
        for index in (1, 2):
            name = "Ring " + "x" * (ring_name_length - 5) if kind == "ring" and index == 1 else f"{kind} {index}"
            data = normalize_group_data({"kind": kind, "name": name,
                                         "members": [], "enabled": index == 1})
            lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
                subentry_type="group", title=data["name"], unique_id="group:" + data["group_id"], data=data))
            group_choices[kind].append((data["group_id"] if kind == "ring" else name, name))
    before = {identity: dict(record.data) for identity, record in records.items()}
    await services.async_register_services(lab.hass, {
        "set_phone_memberships": async_set_phone_memberships_service,
        "set_phone_queues": async_set_phone_queues,
        "get_phone_state": async_get_phone_state,
    })
    manager = lab.runtime.queues = QueueManager(lab.hass, entry)
    manager.refresh()
    lab.runtime.directory.replace(compose_directory_entries(lab.hass, [], []))
    lab.hass.states.async_set(shared_entity_ids(lab.hass)["phonebook"], "ready", {
        "roster_json": dump_roster_json(list(lab.runtime.directory.snapshot())),
    })
    client = await native_browser_server(lab, hass_client_no_auth)
    browser = NativeCard()
    evidence = {"physical_device": False, "http_boundary": "native HA middleware",
                "service": "voip_stack.set_phone_memberships", "before": before}
    try:
        await browser.start_native(client, tmp_path / "card", hass_admin_user, hass_access_token,
            device_id=lab.runtime.endpoints.require("Reception").ha_device_id)
        initial = await browser.command("group-settings")
        assert set(initial["selected"]) == {"office", "disabled"}
        cleared_view = await browser.command("group-settings", clear=True)
        cleared = await browser.command("snapshot")
        assert cleared["paging_groups"] == []
        assert cleared_view["selected"] == []
        assert records["office"].data["members"] == ["Office"]
        assert records["disabled"].data["members"] == records["empty"].data["members"] == []
        await browser.command("group-settings", groups=["office", "disabled", "empty"])
        restored = await browser.command("snapshot")
        assert set(restored["paging_groups"]) == set(records)
        assert records["office"].data["members"] == ["Office", "Reception"]
        for identity in ("disabled", "empty"):
            assert records[identity].data["members"] == ["Reception"]
        for identity, record in records.items():
            assert {key: value for key, value in record.data.items() if key != "members"} == {
                key: value for key, value in before[identity].items() if key != "members"}
        phone = next(row for row in entry.subentries.values() if row.unique_id == "phone:Reception")
        assert "paging_groups" not in phone.data
        steps = []
        evidence["steps"] = steps
        for field, label, choices in (
            ("queues", "Queues", group_choices["queue"]),
            ("ring_group", "Ring Group", group_choices["ring"]),
            ("paging_groups", "Paging groups", [("office", "office"), ("empty", "empty")]),
        ):
            values = [value for value, _name in choices]
            names = dict(choices)
            await browser.command("group-settings", label=label, clear=True)
            for selected in ([values[0]], values, [values[1]], []):
                displayed = await browser.command("group-settings", label=label, groups=selected)
                read = await browser.command("control", command={"type": "call_service",
                    "domain": "voip_stack", "service": "get_phone_state",
                    "service_data": {"device_id": lab.runtime.endpoints.require("Reception").ha_device_id},
                    "return_response": True})
                assert read["success"], read
                state = read["result"]["response"]
                actual = state[field].split(", ") if field == "ring_group" and state[field] else state[field]
                steps.append({"field": field, "selection": selected,
                              "displayed": displayed["selected"], "canonical": actual})
                assert set(actual) == {names[value] for value in selected}
                assert set(displayed["selected"]) == set(selected)
        evidence.update(initial=initial, cleared=cleared["paging_groups"],
                        restored=restored["paging_groups"], steps=steps, after={
                            identity: dict(record.data) for identity, record in records.items()})
    finally:
        await browser.close()
        await manager.close()
        lab.runtime.queues = None
        (tmp_path / "paging-membership-evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
