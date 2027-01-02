"""Keep the published function addresses and the PBX parsers identical."""

from pathlib import Path
import re

import pytest

from custom_components.voip_stack.pbx.plan.directory import QueueAgentDestination
from custom_components.voip_stack.pbx.plan.feature_address import (
    Feature, FeatureCodes, PersonRoute, parse_feature_address, parse_person_route,
)
from custom_components.voip_stack.pbx.plan.mailbox_address import parse_mailbox_address
from custom_components.voip_stack.pbx.plan.parking_address import parse_parking_address

DOCUMENT = Path(__file__).parents[1] / "docs" / "FEATURE_ADDRESSES.md"
# A published name is permanent. Add new functions, never edit this set.
PUBLISHED = {"mailbox", "voicemail", "park", "pickup", "queuelogin", "queuepause"}


def resolve(address):
    """What the PBX does with an address, whichever feature owns it."""
    if (queue := QueueAgentDestination.parse(address)) is not None:
        return queue.control.value, queue.queue
    if parse_feature_address(address) == (Feature.DIRECT_NUMBER, None):
        return Feature.DIRECT_NUMBER, None
    return parse_parking_address({}, address) or parse_mailbox_address(address)


def rows(heading):
    section = DOCUMENT.read_text().split(heading, 1)[1].split("\n## ", 1)[0]
    table = [line for line in section.splitlines() if line.startswith("| `")]
    return [[cell.strip().strip("`") for cell in line.strip("|").split("|")] for line in table]


def test_every_function_is_published_and_no_published_name_disappears():
    published = rows("# Function addresses")
    assert {name for name, *_ in published} == {feature.value for feature in Feature}
    assert PUBLISHED <= {feature.value for feature in Feature}
    for name, dial, _purpose, _alias in published:
        feature, target = parse_feature_address(dial)
        assert feature == name and feature.address(target or "") == dial
        assert resolve(dial) is not None and resolve(dial.upper())[0] == resolve(dial)[0]


def test_every_number_of_a_person_is_published_and_its_word_stays_free():
    published = [dial for dial, _who in rows("## Call one number of a person") if "+" in dial]
    assert sorted(published) == sorted(route.address("Alex") for route in PersonRoute)
    assert {route.value for route in PersonRoute} == {"extension", "mobile", "home", "work", "fax", "other"}
    for dial in published:
        route, person = parse_person_route(dial.upper())
        assert (route.value, person) == (dial.partition("+")[0], "ALEX") and parse_feature_address(dial) is None
        assert parse_person_route(route.value) is None and parse_person_route(route.value + "+") is None


def test_keypad_aliases_reach_the_same_function():
    aliases = {dial: alias for _name, dial, _purpose, alias in rows("# Function addresses") if alias}
    # The PIN menu asks for the extension that the name already contains.
    assert resolve(aliases.pop("mailbox+401")) == ("login", "")
    # Queue prefixes have no default: the user chooses them.
    assert {dial for dial, alias in aliases.items() if alias == "Choose one"} == {"queuelogin+1002", "queuepause+1002"}
    aliases = {dial: alias for dial, alias in aliases.items() if alias != "Choose one"}
    assert len(aliases) == 5
    for dial, alias in aliases.items():
        assert resolve(alias) == resolve(dial)


def test_queue_aliases_exist_only_after_the_user_chooses_them():
    codes = FeatureCodes(queue_login="*45", queue_pause="*46")
    codes.validate()
    assert FeatureCodes.from_data(codes.as_data()) == codes
    for alias, name in (("*451002", "queuelogin+1002"), ("*461002", "queuepause+1002")):
        assert QueueAgentDestination.parse(alias, codes) == QueueAgentDestination.parse(name) is not None
        assert QueueAgentDestination.parse(alias) is None
    for address in ("*45", "*45x", "*97", "*471002"):
        assert QueueAgentDestination.parse(address, codes) is None


def test_older_spellings_keep_their_meaning():
    older = rows("## Older spellings")
    assert len(older) == 6
    for old, current in older:
        assert old != current and resolve(old) == resolve(current) is not None


@pytest.mark.parametrize("address", ["voicemail", "pickup", "queuelogin", "park+unknown", "mailboxes", "parking",
                                     "queuelogin.1002", "queue_login+1002", "sip:mailbox@example.org", "Kitchen", ""])
def test_ordinary_names_and_incomplete_addresses_are_not_functions(address):
    assert resolve(address) is None


def test_the_public_names_have_one_owner():
    root = Path(__file__).parents[1] / "custom_components" / "voip_stack" / "pbx"
    pattern = re.compile(r"""["'](?:queue-?(?:login|pause)|pickup)[.+]?["']""")
    found = {path.name for path in root.rglob("*.py") if pattern.search(path.read_text())}
    assert "feature_address.py" in found and "directory.py" not in found
