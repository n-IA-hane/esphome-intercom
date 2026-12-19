"""Media announcements use existing dial strings and never create a SIP endpoint."""
import pytest

from custom_components.voip_stack.pbx.plan.roster import RosterEntry, parse_roster_json, dump_roster_json
from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
from custom_components.voip_stack.pbx.plan.routing import RouteAction
from custom_components.voip_stack.ha.configuration.contact_rules import contact_from_data


def test_media_direct_dial_does_not_add_directory_entries():
    entries = []
    route = resolve_ha_router("media.nest_cucina", entries, trunk_ready=True)
    assert route.action.value == "media"
    assert route.action.is_local_application and route.entry.service.identity == "media.nest_cucina"
    assert not route.sip_uri and entries == []


@pytest.mark.parametrize("data", [
    {"type": "media", "media_player": "media_player.nest_cucina"},
    {"number": "media.nest_cucina"}, {"sip_uri": "media.nest_cucina"},
])
def test_media_contact_round_trips_as_local_destination(data):
    entry = contact_from_data(dict(name="Nest cucina", extension="120", **data))
    restored, = parse_roster_json(dump_roster_json([entry]))
    for alias in ("Nest cucina", "120", "media.nest_cucina"):
        route = resolve_ha_router(alias, [restored], trunk_ready=True)
        assert route.action.value == "media"
        assert not route.sip_uri and route.entry.service.identity == "media.nest_cucina"
    assert not restored.addressing.managed_account and not restored.addressing.physical_contact


@pytest.mark.parametrize("data", [
    {"type": "media"}, {"type": "media", "media_player": "switch.kitchen"},
    {"type": "media", "media_player": "media_player.kitchen", "number": "101"},
    {"type": "media", "media_player": "media_player.kitchen", "sip_uri": "sip:101@pbx.invalid"},
    {"media_player": "media_player.kitchen"}, {"number": "media.bad/name"},
])
def test_invalid_or_mixed_media_targets_are_rejected(data):
    with pytest.raises(ValueError):
        contact_from_data(dict(name="Invalid", **data))


def test_media_prefix_does_not_steal_an_existing_local_name_or_sip_address():
    entry = RosterEntry("media.room", name="media.room", sip_uri="sip:10@host.invalid")
    assert resolve_ha_router("media.room", [entry]).action is RouteAction.FORWARD
    assert resolve_ha_router("sip:media.room@host.invalid", []).action is RouteAction.DIRECT
    assert resolve_ha_router("media.bad/name", [], trunk_ready=True).action is RouteAction.REJECT
