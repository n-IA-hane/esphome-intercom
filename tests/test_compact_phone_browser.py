"""The compact SIP account card: favorites when idle, one row during a call."""

import pytest

from .test_frontend_card_ux_browser import card_page as card_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]

FAVORITES = """([names, compact = true]) => {
  card.config = {...card.config, compact};
  card._ordered = names.map(([id, name]) => ({id, name}));
  card._accountTargets = () => names.map(([id, name, number], index) => ({id, name, quickKey: 'k' + index,
    quickLabel: number, icon: 'mdi:account', number, extension: number}));
  card._render();
}"""
VISIBLE = """() => [...card.shadowRoot.querySelectorAll('button, select, input')]
  .filter(item => item.checkVisibility()).map(item => item.getAttribute('aria-label') || item.innerText.trim())"""


def favorites(page, *names, compact=True):
    page.evaluate(FAVORITES, [list(names), compact])


def state(page, **facts):
    page.evaluate("""facts => {
      card._accountSnapshot = {...card._accountSnapshot, ...facts}; card._render();
    }""", facts)


def test_idle_card_shows_only_the_favorites_and_one_tap_calls(card_page):
    favorites(card_page, ["raven", "Raven", "102"], ["door", "Front door", "201"])
    assert card_page.evaluate(VISIBLE) == ["Chiama Raven 102", "Chiama Front door 201"]
    height = card_page.evaluate("card.getBoundingClientRect().height")
    assert height < 90
    card_page.evaluate("""() => {
      window.calls = [];
      card._startCall = () => { calls.push([card._accountDestination, card._getAccountTargetDevice()?.name]); };
    }""")
    card_page.locator("voip-stack-card").get_by_role("button", name="Front door").click()
    assert card_page.evaluate("calls") == [["201", "Front door"]]


def test_a_call_replaces_the_favorites_with_its_own_commands(card_page):
    favorites(card_page, ["raven", "Raven", "102"])
    for facts, expected in (
        ({"state": "ringing", "call_id": "a", "caller": "Raven", "direction": "incoming"}, ["Rispondi", "Rifiuta"]),
        ({"state": "in_call", "call_id": "a", "caller": "Raven", "peer_name": "Raven"}, ["Riaggancia"]),
    ):
        state(card_page, **facts)
        shown = card_page.evaluate(VISIBLE)
        assert [next((word for word in expected if word in label), label) for label in shown] == expected
        assert "Raven" in card_page.locator("voip-stack-card .status").inner_text()
        assert card_page.evaluate("card.getBoundingClientRect().height") < 110
    state(card_page, state="idle", call_id="")
    assert card_page.evaluate(VISIBLE) == ["Chiama Raven 102"]


@pytest.mark.parametrize(("width", "name"), [(408, "Raven"), (260, "Raven"), (408, "Riverside Plumbing and Heating")])
def test_the_callers_number_sits_centred_under_the_name(card_page, width, name):
    card_page.set_viewport_size({"width": 500, "height": 700})
    favorites(card_page, ["raven", "Raven", "102"])
    card_page.evaluate("width => { card.style.width = width + 'px' }", width)
    state(card_page, state="ringing", call_id="a", caller=name, caller_number="102", direction="incoming")
    card_page.wait_for_timeout(60)
    line, number, height = card_page.evaluate("""() => {
      const box = name => card.shadowRoot.querySelector(name).getBoundingClientRect();
      const range = document.createRange(), item = card.shadowRoot.querySelector('.status-number');
      range.selectNodeContents(item);
      const text = range.getBoundingClientRect(), line = box('.status-line');
      return [line.x + line.width / 2, [text.x + text.width / 2, item.innerText, text.bottom <= line.bottom + 1],
              card.getBoundingClientRect().height];
    }""")
    assert number[1:] == ["102", True] and abs(number[0] - line) < 1
    assert card_page.locator("voip-stack-card .status-reason").is_hidden()
    if (width, name) == (408, "Raven"):
        assert height < 70
    state(card_page, state="ringing", call_id="b", caller="102", caller_number="102", direction="incoming")
    assert card_page.locator("voip-stack-card .status-number").is_hidden()


def test_two_numbers_of_one_person_show_their_number(card_page):
    favorites(card_page, ["a", "Raven", "102"], ["b", "Raven", "+39 055 5550142"], ["c", "Mina", "103"])
    shown = [text.split() for text in card_page.locator("voip-stack-card .favorite-buttons > button").all_inner_texts()]
    assert shown == [["Raven", "102"], ["Raven", "+39", "055", "5550142"], ["Mina"]]


@pytest.mark.parametrize(("ordered", "message"), [
    ("null", ""), ("[]", "Segna i contatti con la stella"), ("[{id:'x'}]", "Nessuno dei tuoi preferiti"),
])
def test_an_empty_list_says_what_to_do_once_favorites_are_known(card_page, ordered, message):
    favorites(card_page)
    card_page.evaluate("card._ordered = %s; card._render()" % ordered)
    shown = card_page.locator("voip-stack-card .favorite-buttons").text_content()
    assert shown.startswith(message) and bool(shown) is bool(message)


def test_the_option_is_off_by_default_and_leaves_other_cards_alone(card_page):
    favorites(card_page, ["raven", "Raven", "102"], compact=False)
    assert card_page.locator("voip-stack-card .favorite-buttons").is_hidden()
    assert card_page.evaluate("[card.getCardSize(), card.getGridOptions().min_columns]") == [7, 6]
    card_page.evaluate("card.config = {...card.config, compact: true}")
    assert card_page.evaluate("[card.getCardSize(), card.getGridOptions().rows]") == [2, "auto"]
    card_page.evaluate("card.config = {...card.config, mode: 'phonebook'}")
    assert card_page.evaluate("card.getCardSize()") == 7


def test_favorites_keep_their_icons_without_the_new_browser_select(card_page):
    """Safari and Firefox have no customizable select, and the card still needs the icons."""
    card_page.add_init_script("delete window.HTMLSelectedContentElement")
    card_page.reload()
    icon = card_page.evaluate("""async () => {
      const view = await import('/voip-stack-card-view.js');
      return [view.destinationPortraits, view.dashboardIconFor({metadata: {endpoint_kind: 'browser'}})];
    }""")
    assert icon == [False, "mdi:home-assistant"]


@pytest.mark.parametrize("width", [180, 260, 340])
def test_nothing_overflows_in_a_narrow_column(card_page, width):
    favorites(card_page, ["a", "Riverside Plumbing and Heating", "201"], ["b", "Raven", "102"])
    card_page.evaluate("width => { card.style.width = width + 'px' }", width)
    for facts in ({}, {"state": "ringing", "call_id": "a", "caller": "Riverside Plumbing and Heating"},
                  {"state": "in_call", "call_id": "a", "peer_name": "Riverside Plumbing and Heating"}):
        state(card_page, **facts)
        card_page.wait_for_timeout(60)
        assert card_page.evaluate("""() => {
          const box = card.shadowRoot.querySelector('.card'); return box.scrollWidth <= box.clientWidth }""")
