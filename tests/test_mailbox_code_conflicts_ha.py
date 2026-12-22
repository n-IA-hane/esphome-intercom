"""Mailbox feature codes share one dial plan with public routes and parking."""

import pytest
from homeassistant.config_entries import ConfigSubentry
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.configuration.config_validation import (
    conflicting_route, entry_route_mappings, mailbox_conflicting_route, mailbox_namespace_conflicts,
    mailbox_route_aliases,
)
from custom_components.voip_stack.ha.configuration.contact_rules import (
    bulk_namespace_conflicts, validate_contact_namespace,
)
from custom_components.voip_stack.ha.configuration.parking_config import parking_namespace_conflicts, parking_settings
from custom_components.voip_stack.pbx.plan.mailbox_address import MailboxCodes
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

pytestmark = pytest.mark.ha

CUSTOM = {"voicemail_own_code": "*71", "voicemail_login_code": "*72", "voicemail_deposit_prefix": "*73"}


@pytest.mark.parametrize(("kind", "data", "route"), [
    ("phone", {"kind": "sip_account", "username": "desk", "name": "*71", "extension": "71"}, "*71"),
    ("contact", {"name": "Business", "number": "*72"}, "*72"),
    ("group", {"name": "*71", "kind": "queue", "extension": "71"}, "*71"),
    ("group", {"name": "*73009", "kind": "ring"}, "*73009"),
    ("contact", {"name": "Desk", "metadata": {"conference_group": "Team, *71"}}, "*71"),
])
async def test_proposed_codes_check_existing_routes_before_saving(hass, kind, data, route):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type=kind, title="Example", unique_id=f"{kind}:example", data=data))
    assert mailbox_conflicting_route(entry_route_mappings(entry, CUSTOM)) == route
    assert not mailbox_namespace_conflicts(entry_route_mappings(entry, entry.data))


@pytest.mark.parametrize("route", ["*71", "*72", "*73009", "voicemail+009", "mailbox+desk"])
def test_phone_group_and_contact_writers_share_the_selected_codes(route):
    existing = entry_route_mappings(None, CUSTOM)
    assert conflicting_route(candidate_routes=[route], existing=existing) == route
    assert conflicting_route(candidate_groups=[route], existing=existing) == route
    contact = RosterEntry("outside", name="Outside", number=route)
    with pytest.raises(ValueError, match="conflicts"):
        validate_contact_namespace([contact], existing=existing)
    assert bulk_namespace_conflicts([contact], existing=existing) == [(0, "number", "voicemail")]


def test_mailbox_aliases_and_freed_numbers_are_exact_even_when_the_marker_follows_the_phone():
    phone = {"username": "desk", "extension": "009", "voicemail": {"enabled": True}}
    aliases = mailbox_route_aliases(phone, MailboxCodes.from_data(CUSTOM))
    assert "*73009" in aliases and "*60009" not in aliases
    assert not mailbox_route_aliases({**phone, "voicemail": {"enabled": False}}, MailboxCodes.from_data(CUSTOM))
    mappings = [phone, *entry_route_mappings(None, CUSTOM)]
    for route in ("*97", "*98", "*60009", "71", "73009", "*73"):
        assert conflicting_route(candidate_routes=[route], existing=iter(mappings)) is None
    assert conflicting_route(candidate_routes=["*97"], existing=[{"mailbox_feature_routes": True}]) == "*97"
    assert conflicting_route(candidate_routes=["*97"], existing=[{"mailbox_feature_routes": False}]) is None
    assert conflicting_route(candidate_username="mailbox", existing=mappings) == "mailbox"


@pytest.mark.parametrize(("access", "slot", "conflict"), [
    ("*71", "900", "*71"),
    ("900", "*72", "*72"),
    ("900", "*73009", "*73009"),
    ("*97", "*60009", None),
])
def test_parking_conflicts_are_symmetric_and_use_the_proposed_values(access, slot, conflict):
    parking = {"access": access, "slots": [slot]}
    proposed = entry_route_mappings(None, {**CUSTOM, "parking": parking})
    assert mailbox_conflicting_route(proposed) == conflict
    assert parking_namespace_conflicts(parking, entry_route_mappings(None, CUSTOM)) == bool(conflict)


async def test_runtime_parking_uses_the_selected_mailbox_codes(hass):
    parking = {"access": "*97", "slots": ["*60009"], "timeout": 180}
    entry = MockConfigEntry(domain="voip_stack", data={**CUSTOM, "parking": parking})
    entry.add_to_hass(hass)
    assert parking_settings(hass)["enabled"]
    hass.config_entries.async_update_entry(entry, data={**CUSTOM, "parking": {**parking, "slots": ["*73009"]}})
    assert parking_settings(hass)["unavailable_reason"] == "route_conflict"
