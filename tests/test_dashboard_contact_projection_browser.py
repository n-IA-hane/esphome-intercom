"""Verify Dashboard labels, dial addresses and controls against the live monitor."""

import pytest

from .test_dashboard_card_runtime import (
    dashboard_page as dashboard_page,
    install_native_phone_contract,
)

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


def publish_roster(page, contacts):
    page.evaluate("""contacts => {
      const sensor = {attributes: {roster_json: JSON.stringify({version: 2, contacts})}};
      hass = {...hass, states: {'sensor.renamed_phonebook': contacts ? sensor : {state:'unavailable'}}};
      card.hass = hass;
    }""", contacts)


def test_dashboard_service_tiles_use_the_directory_type_and_translation(dashboard_page):
    page = dashboard_page
    services = [
        ("media", "Media player", "Lettore multimediale", "mdi:speaker"),
        ("queue", "Call queue", "Coda chiamate", "mdi:account-clock"),
        ("paging", "Paging group", "Gruppo annunci", "mdi:bullhorn"),
    ]
    publish_roster(page, [
        {"id": kind, "name": kind.title(), "extension": str(610 + index),
         "metadata": {"virtual_endpoint": kind, "endpoint_kind": "service"}}
        for index, (kind, *_) in enumerate(services)
    ])
    for language in ("en", "it"):
        page.evaluate("language => { hass = {...hass, language}; card.hass = hass; }", language)
        for kind, english, italian, icon in services:
            button = page.locator(f'[data-key="contact:{kind}"] .tile-main')
            label = english if language == "en" else italian
            assert button.get_attribute("title").startswith(label + ",")
            assert button.locator(".tile-icon ha-icon").first.get_attribute("icon") == icon
            assert label in button.get_attribute("aria-label")
            button.click()
            assert page.locator(".details-dialog .empty").count() == 0
            page.keyboard.press("Escape")


def test_dashboard_disambiguates_contacts_without_disclosing_sip_parameters(dashboard_page):
    page = dashboard_page
    contacts = [
        {"id": "desk1", "name": "Reception", "number": "+12025550101"},
        {"id": "desk2", "name": "Reception", "number": "+12025550102"},
        {"id": "lab1", "name": "Lab", "sip_uri": "sip:one:omit@example.test;param=omit"},
        {"id": "lab2", "name": "Lab", "sip_uri": "sips:two@example.test:5061?to=omit"},
    ]
    publish_roster(page, contacts)
    for key, address in [
        ("desk1", "+12025550101"), ("desk2", "+12025550102"),
        ("lab1", "sip:one@example.test"), ("lab2", "sips:two@example.test:5061"),
    ]:
        button = page.locator(f'[data-key="contact:{key}"] .tile-main')
        assert button.locator(".tile-extension").inner_text() == address
        assert address in button.get_attribute("aria-label")
        assert "omit" not in button.evaluate("node => node.outerHTML")
    targets = page.evaluate("""async () => {
      const {publicDialTarget} = await import('/voip-stack-card-model.js?v=dev');
      return ['lab1','lab2'].map(key => publicDialTarget(card._tileData.get('contact:' + key)));
    }""")
    assert targets == [contact["sip_uri"] for contact in contacts if "sip_uri" in contact]


def test_distinct_sip_routes_do_not_merge_when_their_public_address_matches(dashboard_page):
    page = dashboard_page
    contacts = [
        {"id": address, "name": label, "sip_uri": address}
        for label, address in [
            ("Office", "sip:desk@example.test;transport=tcp"),
            ("Workshop", "sip:desk@example.test;transport=udp"),
        ]
    ]
    publish_roster(page, contacts)
    for contact in contacts:
        tile = page.locator(".tile.contact").filter(has=page.get_by_text(contact["name"], exact=True))
        assert tile.count() == 1
        assert "transport=" not in tile.evaluate("node => node.outerHTML")


def test_dashboard_dials_the_monitored_account_through_roster_changes(dashboard_page):
    page = dashboard_page
    page.evaluate("""async () => {
      const {publicDialTarget} = await import('/voip-stack-card-model.js?v=dev');
      engine.dashboardStartCall = async (owner, target) => host.actions.push(
        [owner.device_id, publicDialTarget(target)]);
      const phones = ['east', 'west'].map(id => ({
        endpoint_id: id, account_username: id + '+night', account_device_id: 'account-' + id,
        device_id: 'shared', hardware_device_id: 'shared', name: 'Desk',
        kind: 'sip_account', extension: '', availability: 'available', state: 'idle', calls: [],
      }));
      const owner = fixture.phones.find(p => p.endpoint_id === 'studio');
      host.push({kind:'delta', revision:1, phones:[...phones, {...owner, state:'idle', calls:[]}]});
    }""")
    old = {"id": "previous", "name": "Desk", "metadata": {
        "endpoint_id": "west", "endpoint_kind": "sip_account", "device_id": "shared", "username": "previous",
    }}
    for roster in ([old], None, []):
        publish_roster(page, roster)
        for key in ("east", "west"):
            button = page.locator(f'[data-key="endpoint:{key}"] .tile-main')
            button.click()
            assert page.evaluate("host.actions.at(-1)") == ["studio-device", f"{key}+night"]
            assert button.locator(".tile-extension").inner_text() == f"{key}+night"
            assert f"{key}+night" in button.get_attribute("aria-label")
    page.evaluate("""() => {
      const phones = ['east', 'west'].map(id => ({
        ...card._store.phones.get(id), state:'ringing',
        calls:[{id:'call-' + id, generation:2, state:'early', direction:'incoming', pickup_available:true}],
      }));
      host.push({kind:'delta', revision:2, phones});
    }""")
    for key in ("east", "west"):
        assert page.get_by_role("button", name=f"Pick up: Desk, {key}+night", exact=True).is_visible()


@pytest.mark.parametrize("dashboard_page", [{"width": 320, "height": 640}], indirect=True)
@pytest.mark.parametrize("name,height", [("Amministrazione", 504), ("Reception", 400)])
def test_dashboard_narrow_header_keeps_multiple_call_actions_reachable(dashboard_page, name, height):
    page = dashboard_page
    page.evaluate("hass = {...hass, language:'it'}; card.hass = hass")
    install_native_phone_contract(page)
    page.evaluate("""([name, height]) => {
      document.body.style.cssText = 'margin:14px;font:14px/20px Arial';
      card.style.width = '292px'; card.style.height = height + 'px';
      const owner = fixture.phones.find(p => p.endpoint_id === 'studio');
      host.push({kind:'delta', revision:1, phones:[{...owner, name,
        calls:[{...owner.calls[0], peer_name:'Ingresso piano terra'},
               {...owner.calls[0], id:'other-call', generation:3, peer_name:'Consegne'}]}]});
      host.pushOwner({...ownerState, caller:'Ingresso piano terra', video_offered:true, sequence:2, revision:2});
      Object.assign(card._phoneView.presentation, {mailboxAvailable:true, mailboxUnread:2});
      card._phoneView.notify();
    }""", [name, height])
    page.wait_for_function("card.classList.contains('narrow') && !card._els.answerVideo.hidden")
    assert page.locator(".dashboard-header .voicemail").is_visible()
    buttons = page.locator(".owner-call button:visible")
    assert buttons.count() == 4
    assert buttons.evaluate_all("""buttons => buttons.every(button => {
      const b = button.getBoundingClientRect(), c = card._els.card.getBoundingClientRect();
      const hit = card.shadowRoot.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2);
      return b.width >= 44 && b.height >= 44 && b.top >= c.top && b.right <= c.right &&
        b.bottom <= c.bottom && b.left >= c.left && button.contains(hit);
    })""")
    page.locator(".owner-call .more-calls").tap()
    assert page.locator(".details-dialog .details-row").count() == 2


def test_dashboard_incoming_video_offer_matches_visible_occurrence(dashboard_page):
    page = dashboard_page
    label = page.locator(".owner-call .call-label")
    page.evaluate("""() => host.pushOwner({...ownerState,video_offered:true,video_camera_send_enabled:false,
      sequence:2,revision:2})""")
    assert label.inner_text() == "Incoming video call"
    assert page.locator(".owner-call-icon ha-icon").get_attribute("icon") == "mdi:video"
    page.evaluate("""() => {
      const owner = fixture.phones.find(row=>row.endpoint_id==='studio');
      host.push({kind:'delta',revision:1,phones:[{...owner,calls:[{...owner.calls[0],generation:3}]}]});
    }""")
    assert label.inner_text() == "Incoming call"
    page.evaluate("""() => host.pushOwner({...ownerState,generation:3,video_offered:false,video_requested:true,
      send_video:true,sequence:3,revision:3})""")
    assert label.inner_text() == "Incoming call"
    assert page.locator(".owner-call-icon ha-icon").get_attribute("icon") == "mdi:phone-incoming"
