"""ContactBook: priority, sharing, caller lookup, ESP budget, LDAP uid."""

from __future__ import annotations

import time

import pytest

from custom_components.voip_stack.pbx.contacts.book import (
    DEFAULT_ESP_RESERVE,
    ESP_MAX_CONTACTS,
    MANUAL_POLICY,
    ContactBook,
    SourcePolicy,
    esp_contact_budget,
    ldap_contact_uid,
)
from custom_components.voip_stack.pbx.contacts.model import (
    MANUAL_SOURCE,
    Contact,
    ContactNumber,
)
from custom_components.voip_stack.pbx.contacts.numbers import with_e164

pytestmark = pytest.mark.unit

REGION = "LB"


def test_italian_caller_lookup_accepts_national_and_international_numbers():
    numbers = with_e164([ContactNumber(raw="+393331234567")], "IT")
    book = ContactBook([Contact(id="shop", source_id=MANUAL_SOURCE, name="Shop", numbers=numbers)], {}, "IT")
    for caller in ("3331234567", "00393331234567", "+39 333 123 4567"):
        assert book.caller_name(caller) == "Shop"
    for caller in ("+393331234568", "Support 3331234567", "3331234567 ext 2", "anonymous", ""):
        assert book.caller_name(caller) == ""


@pytest.mark.parametrize(("region", "national", "country_code"), [
    ("IT", "3205550103", "39"),
    ("US", "2025550103", "1"),
    ("FI", "401234567", "358"),
])
def test_called_number_accepts_country_prefix_changes_but_never_only_a_suffix(region, national, country_code):
    stored = "+" + country_code + national
    entry = Contact("first", MANUAL_SOURCE, "Alex", numbers=with_e164([ContactNumber(stored)], region))
    book = ContactBook([entry], {}, region)
    for dialed in (stored, national):
        assert book.listed_number(dialed, "desk") == (entry, stored)
        assert book.caller_name(dialed) == entry.name
    for other in (national[:-1] + "4", national[:-1] + "8", "9" + national[1:], national[-6:]):
        assert book.listed_number(other, "desk") is None
        assert book.caller_name(other) == ""


def test_national_match_precedes_inferred_international_across_sources_and_visibility():
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    # Both are valid: an Italian mobile and a Belgian landline.
    def row(source, name, value, **fields):
        return Contact(name, source, name, numbers=with_e164([ContactNumber(value)], "IT"), **fields)

    domestic = row("dav", "Italy", "+393271550103")
    foreign = row(MANUAL_SOURCE, "Belgium", "+3271550103")
    policies = {"dav": SourcePolicy("dav", 1, "all")}
    book = ContactBook([domestic, foreign], policies, "IT")
    directory = PhoneDirectory([RosterEntry(foreign.id, name=foreign.name, number="+3271550103",
                                            metadata={"contact_source": MANUAL_SOURCE})])
    directory.set_contact_book(book)
    assert directory.caller_match("3271550103") == ("Italy", domestic)
    assert directory.caller_match("+3271550103") == ("Belgium", foreign)
    directory.replace([RosterEntry("mobile", name="Italy", number="3271550103",
                                   metadata={"contact_source": MANUAL_SOURCE})])
    directory.set_contact_book(ContactBook([domestic], policies, "IT"))
    assert directory.caller_match("+3271550103") == ("", None)
    assert directory.caller_match("3271550103") == ("Italy", domestic)
    for dialed in ("3271550103", "00393271550103", "+39 327 155 0103"):
        assert book.caller_contact(dialed) == domestic
        assert book.listed_number(dialed, "desk") == (domestic, "+393271550103")
    assert book.caller_contact("+3271550103") == foreign
    assert book.listed_number("003271550103", "desk") == (foreign, "+3271550103")
    private = row("dav", "Italy", "+393271550103", share_override="share", visible_to=("owner",))
    book = ContactBook([private, foreign], policies, "IT")
    assert book.listed_number("3271550103", "desk") is None
    assert book.listed_number("3271550103", "owner")[0].name == "Italy"
    other = row("dav", "Other", "3271550103")
    book = ContactBook([domestic, other, foreign], policies, "IT")
    assert book.caller_contact("3271550103") is None
    assert book.listed_number("3271550103", "desk") is None
    book = ContactBook([foreign], policies, "IT")
    assert book.caller_contact("3271550103") == foreign
    assert book.listed_number("3271550103", "desk") == (foreign, "+3271550103")


@pytest.mark.parametrize("value", ["*3271550103", "3271550103#123", "3271550103,123", "3271550103;ext=123"])
def test_features_and_post_dial_digits_are_not_subscriber_numbers(value):
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    contact = Contact("shop", MANUAL_SOURCE, "Shop", numbers=with_e164([ContactNumber("3271550103")], "IT"))
    book = ContactBook([contact], {}, "IT")
    directory = PhoneDirectory([RosterEntry("shop", name="Shop", number="3271550103",
                                            metadata={"contact_source": MANUAL_SOURCE})])
    directory.set_contact_book(book)
    assert directory.caller_match(value) == ("", None)
    assert book.listed_number(value, "desk") is None
    assert not with_e164([ContactNumber(value)], "IT")[0].e164


def mk(cid, source, name, *raws, **kw):
    numbers = with_e164([ContactNumber(raw=r) for r in raws], REGION)
    return Contact(id=cid, source_id=source, name=name, numbers=numbers, **kw)


@pytest.mark.parametrize("source", [MANUAL_SOURCE, "first"])
def test_called_number_uses_the_caller_id_source_before_visibility(source):
    number = "+9613111111"
    preferred = mk("primary", source, "Alex", number, share_override="share", visible_to=("desk",))
    duplicate = mk("secondary", "last", "Jordan", number)
    policies = {name: SourcePolicy(name, priority, "all") for priority, name in enumerate(("first", "last"))}
    book = ContactBook([duplicate, preferred], policies, REGION)
    assert book.caller_contact(number) is preferred
    assert book.listed_number(number, "desk")[0].display_name() == "Alex"
    assert book.listed_number(number, "other") is None


def test_constants():
    assert ESP_MAX_CONTACTS == 64
    assert DEFAULT_ESP_RESERVE == 8
    assert MANUAL_POLICY == SourcePolicy(MANUAL_SOURCE, -1, "all")


def test_sharing_modes_and_override():
    policies = {
        "cid": SourcePolicy("cid", 1, "caller_id_only"),
        "cat": SourcePolicy("cat", 2, "categories", frozenset({"Intercom"})),
        "all": SourcePolicy("all", 3, "all"),
    }
    plain = mk("1", "cid", "Plain", "+9613111111")
    forced = mk("2", "cid", "Forced", "+9613111112", share_override="share")
    intercom = mk("3", "cat", "Inter", "+9613111113", categories=frozenset({"Intercom"}))
    other_cat = mk("4", "cat", "Other", "+9613111114", categories=frozenset({"Friends"}))
    hidden = mk("5", "all", "Hidden", "+9613111115", share_override="hide")
    shown = mk("6", "all", "Shown", "+9613111116")
    man = mk("7", MANUAL_SOURCE, "Man", "+9613111117")
    man_hide = mk("8", MANUAL_SOURCE, "ManHide", "+9613111118", share_override="hide")
    book = ContactBook(
        [plain, forced, intercom, other_cat, hidden, shown, man, man_hide], policies, REGION
    )
    assert not book.is_shared(plain)
    assert book.is_shared(forced)
    assert book.is_shared(intercom)
    assert not book.is_shared(other_cat)
    assert not book.is_shared(hidden)
    assert book.is_shared(shown)
    assert book.is_shared(man)
    assert not book.is_shared(man_hide)
    assert {c.id for c in book.shared()} == {"2", "3", "6", "7"}


def test_unknown_source_and_disabled_ignored():
    book = ContactBook(
        [
            mk("1", "ghost", "Ghost", "+9613111111"),
            mk("2", MANUAL_SOURCE, "Off", "+9613111112", enabled=False),
            mk("3", MANUAL_SOURCE, "On", "+9613111113"),
        ],
        {},
        REGION,
    )
    assert [c.id for c in book.all()] == ["3"]
    assert book.caller_name("+9613111111") == ""
    assert book.caller_name("+9613111112") == ""


def test_manual_uses_manual_policy_even_if_mapping_lists_it():
    book = ContactBook(
        [mk("1", MANUAL_SOURCE, "M", "+9613111111")],
        {MANUAL_SOURCE: SourcePolicy(MANUAL_SOURCE, 5, "caller_id_only")},
        REGION,
    )
    assert book.is_shared(book.all()[0])


def test_caller_name_tier_precedence():
    policies = {"ab1": SourcePolicy("ab1", 1, "all"), "ab2": SourcePolicy("ab2", 2, "all")}
    book = ContactBook(
        [
            mk("r", "ab1", "Mom remote", "+9613123456"),
            mk("m", MANUAL_SOURCE, "Mom manual", "+9613123456"),
        ],
        policies,
        REGION,
    )
    assert book.caller_name("+9613123456") == "Mom manual"
    book = ContactBook(
        [
            mk("b", "ab2", "Two", "+9613123456"),
            mk("a", "ab1", "One", "+9613123456"),
        ],
        policies,
        REGION,
    )
    assert book.caller_name("+9613123456") == "One"


def test_caller_name_ambiguous_in_tier_gives_nothing():
    policies = {"ab1": SourcePolicy("ab1", 1, "all")}
    book = ContactBook(
        [
            mk("m1", MANUAL_SOURCE, "A", "+9613123456"),
            mk("m2", MANUAL_SOURCE, "B", "+9613123456"),
            mk("r", "ab1", "Unique", "+9613123456"),
        ],
        policies,
        REGION,
    )
    assert book.caller_name("+9613123456") == ""


def test_caller_name_same_contact_twice_counts_once():
    book = ContactBook(
        [mk("m", MANUAL_SOURCE, "Dup", "+9613123456", "03 123 456")], {}, REGION
    )
    assert book.caller_name("+9613123456") == "Dup"


def test_caller_name_forms():
    book = ContactBook([mk("m", MANUAL_SOURCE, "Mom", "+961 3 123 456")], {}, REGION)
    for caller in ("+9613123456", "009613123456", "9613123456", "03123456"):
        assert book.caller_name(caller) == "Mom", caller
    for caller in ("anonymous", "", "unknown"):
        assert book.caller_name(caller) == ""


def test_duplicate_names_distinct_numbers():
    book = ContactBook(
        [
            mk("1", MANUAL_SOURCE, "محمد", "+9613111111"),
            mk("2", MANUAL_SOURCE, "محمد", "+9613222222"),
        ],
        {},
        REGION,
    )
    assert book.caller_name("+9613111111") == "محمد"
    assert book.caller_name("03222222") == "محمد"


def test_priority_order_and_rank():
    policies = {"s1": SourcePolicy("s1", 1, "all"), "s2": SourcePolicy("s2", 2, "all")}
    contacts = [
        mk("a", "s2", "Aaa", "+9613000001"),
        mk("b", "s1", "bob", "+9613000002"),
        mk("c", "s1", "Alice", "+9613000003"),
        mk("d", MANUAL_SOURCE, "Zed", "+9613000004"),
        mk("e", "s1", "alice", "+9613000005"),
    ]
    book = ContactBook(contacts, policies, REGION)
    assert [c.id for c in book.all()] == ["d", "c", "e", "b", "a"]
    shared = book.shared()
    for i, c in enumerate(shared):
        assert book.share_rank(c.id) == i
    assert book.share_rank("nope") is None


def test_search():
    policies = {"s1": SourcePolicy("s1", 1, "caller_id_only")}
    book = ContactBook(
        [
            mk("1", MANUAL_SOURCE, "Mom", "+961 3 123 456", organization="Home"),
            mk("2", "s1", "Bob", "+9613999999", categories=frozenset({"Work"})),
        ],
        policies,
        REGION,
    )
    assert book.search("")[1] == 2
    assert [c.id for c in book.search("MOM")[0]] == ["1"]
    assert [c.id for c in book.search("home")[0]] == ["1"]
    assert [c.id for c in book.search("work")[0]] == ["2"]
    assert [c.id for c in book.search("3 123")[0]] == ["1"]
    assert [c.id for c in book.search("9613999")[0]] == ["2"]
    assert [c.id for c in book.search("", source_id="s1")[0]] == ["2"]
    assert [c.id for c in book.search("", shared=True)[0]] == ["1"]
    assert [c.id for c in book.search("", shared=False)[0]] == ["2"]
    page, total = book.search("", offset=1, limit=1)
    assert total == 2 and [c.id for c in page] == ["2"]


def test_generation_default():
    book = ContactBook([], {}, REGION)
    assert book.generation == 0
    book.generation = 3
    assert book.generation == 3


def test_esp_budget():
    assert esp_contact_budget(20, 8) == 36 and esp_contact_budget(60, 8) == 0


def test_ldap_uid_stable_and_distinct():
    a = mk("x", "s1", "A", "+9613111111")
    b = mk("x", "s2", "A", "+9613111111")
    assert ldap_contact_uid(a) == ldap_contact_uid(mk("x", "s1", "A", "+9613111111"))
    assert ldap_contact_uid(a) != ldap_contact_uid(b)
    assert len(ldap_contact_uid(a)) == 21 and ldap_contact_uid(a)[0] == "c"


def test_caller_lookup_5000_contacts_is_indexed():
    contacts = [mk(str(i), MANUAL_SOURCE, f"C{i}", f"+9617{i:06d}") for i in range(5000)]
    book = ContactBook(contacts, {}, REGION)
    callers = [f"+9617{i:06d}" for i in range(0, 5000, 5)]
    start = time.perf_counter()
    for caller in callers[:1000]:
        assert book.caller_name(caller)
    assert time.perf_counter() - start < 0.5


def test_category_sharing_is_case_insensitive():
    policies = {"cat": SourcePolicy("cat", 1, "categories", frozenset({"Intercom"}))}
    book = ContactBook(
        [mk("1", "cat", "A", "+9613111111", categories=frozenset({"intercom"}))],
        policies,
        REGION,
    )
    assert book.is_shared(book.all()[0])


def test_policy_keyed_by_policy_source_id_not_mapping_key():
    book = ContactBook(
        [
            mk("1", "a", "FromA", "+9613111111"),
            mk("2", "b", "FromB", "+9613111112"),
        ],
        {"a": SourcePolicy("b", 1, "all")},
        REGION,
    )
    assert [c.id for c in book.all()] == ["2"]
    assert book.is_shared(book.all()[0])
    assert book.caller_name("+9613111112") == "FromB"
    assert book.caller_name("+9613111111") == ""


def test_search_accepts_unicode_digits():
    book = ContactBook([mk("1", MANUAL_SOURCE, "Mom", "03123456")], {}, REGION)
    assert [c.id for c in book.search("٠٣١٢٣")[0]] == ["1"]
    assert [c.id for c in book.search("०३१२३")[0]] == ["1"]


def test_search_extension_and_panel_filter_agree():
    from custom_components.voip_stack.pbx.contacts.book import contact_matches

    media = mk("speaker", MANUAL_SOURCE, "Kitchen", extension="0104")
    other = mk("other", MANUAL_SOURCE, "Study", extension="410", sip_uris=("sip:desk@192.0.2.104",))
    book = ContactBook([media, other], {}, REGION)
    for query in ("104", "٠١٠٤", "01 04"):
        assert book.search(query) == ([media], 1)
        assert contact_matches(media, query) and not contact_matches(other, query)
    assert book.search("00104") == ([], 0)
