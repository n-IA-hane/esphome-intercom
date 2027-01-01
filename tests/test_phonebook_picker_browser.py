"""Public phonebook, explicit dialing and the lifetime of a directory selection."""

import pytest

from .test_dashboard_card_runtime import dashboard_page as dashboard_page
from .test_frontend_card_ux_browser import card_page as card_page
from .test_frontend_popup_browser import popup_page as popup_page
from .test_phonebook_card_browser import phonebook as phonebook


pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


DIRECTORY = """size => {
  window.contacts = Array.from({length:size}, (_,i) => ({
    id:"person"+i, name:"Person "+String(i+1).padStart(4,"0"), number:"+1202555"+String(i).padStart(4,"0"),
    metadata:{contact_source:"manual", quick_dial:false},
  }));
  contacts[0].name="Alex Bell";
  contacts[0].metadata={...contacts[0].metadata, contact_numbers:[contacts[0].number,"+12025550138"],
    categories:["Night shift"], organization:"Harbour Library"};
  contacts[1].metadata.contact_source="synced";
  window.queries=[];
  window.search = async request => {
    queries.push(request);
    const {query, offset, limit} = request;
    if (query==="lag") return new Promise(resolve => {window.release = () => resolve({items:[contacts[3]],total:1});});
    if (query==="error") throw Error("offline");
    const matches=contacts.filter(c=>[c.name,c.number,c.extension,c.metadata.organization,
      ...c.metadata.categories||[],...c.metadata.contact_numbers||[]]
      .some(value=>value && value.toLowerCase().includes(query.toLowerCase())));
    return {items:matches.slice(offset,offset+limit), total:matches.length};
  };
}"""


def directory_dashboard(page, size=900):
    page.evaluate(DIRECTORY, size)
    page.evaluate("""async () => {
      const {publicDialTarget} = await import('/voip-stack-card-model.js?v=dev');
      window.owner = {...fixture.phones.find(p=>p.endpoint_id==='studio'), state:'idle', calls:[]};
      host.push({kind:'delta',revision:1,phones:[owner]});
      host.pushOwner({...ownerState,state:'idle',call_id:'',sequence:2,revision:2});
      window.calls=[];
      engine.dashboardStartCall = async (phone,target) => calls.push([phone.endpoint_id,publicDialTarget(target)]);
      const original=hass.callWS;
      hass.callWS = request => request.type==='voip_stack/phonebook/search' ? search(request) : original(request);
      window.publish = rows => {
        const roster_json=JSON.stringify({contacts:rows});
        hass={...hass,states:{'sensor.renamed_phonebook':{attributes:{roster_json}}}};
        card.hass=hass;
      };
      publish([...contacts,{id:'old',name:'Existing',number:'0041'},
        {id:'pinned',name:'Pinned',number:'0042',metadata:{contact_source:'manual',quick_dial:true}},
        {id:'bell',name:'Bell',extension:'301',metadata:{virtual_endpoint:'automation'}}]);
    }""")


@pytest.mark.parametrize("size", [900, 5000])
def test_dashboard_only_quick_contacts_are_tiles_and_search_has_bounded_pages(dashboard_page, size):
    page = dashboard_page
    directory_dashboard(page, size)
    assert page.locator(".tile.contact .tile-name").all_text_contents() == [
        "Phonebook", "Bell", "Existing", "Pinned"]
    assert page.evaluate("queries.length") == 0
    page.locator(".directory-tile button").click()
    results = page.locator(".directory-person")
    results.first.wait_for()
    assert results.count() == 50
    assert results.first.locator("ha-icon").count() == 0
    assert results.nth(1).locator("ha-icon").get_attribute("icon") == "mdi:phone"
    assert page.locator(".directory-number ha-icon").first.get_attribute("icon") == "mdi:phone"
    assert page.evaluate("queries") == [
        {"type": "voip_stack/phonebook/search", "query": "", "offset": 0, "limit": 50}]
    assert page.locator(".directory-list").evaluate("el=>el.scrollHeight>el.clientHeight")
    page.get_by_role("button", name="Next", exact=True).click()
    page.get_by_text("Person 0051", exact=True).wait_for()
    assert page.evaluate("queries.at(-1).offset") == 50
    page.get_by_role("button", name="Previous", exact=True).click()
    page.get_by_text("Alex Bell", exact=True).wait_for()
    search = page.get_by_role("searchbox")
    for term in ("night shift", "138", "library", "alex"):
        search.fill(term)
        page.wait_for_function("term=>queries.at(-1).query===term", arg=term)
        page.get_by_text("Alex Bell", exact=True).wait_for()
        assert page.evaluate("queries.at(-1).offset") == 0
    results.first.click()
    assert page.evaluate("calls") == []
    page.locator(".directory-number").nth(1).evaluate("btn=>{btn.click();btn.click()}")
    assert page.evaluate("calls") == [["studio", "+12025550138"]]
    page.locator(".directory-tile button").click()
    page.get_by_text("Person 0002", exact=True).click()
    assert page.evaluate("calls.at(-1)") == ["studio", "+12025550001"]


def test_search_rejects_late_answers_and_cannot_dial_a_changed_owner(dashboard_page):
    page = dashboard_page
    directory_dashboard(page)
    page.locator(".directory-tile button").click()
    search = page.get_by_role("searchbox")
    search.fill("lag")
    page.wait_for_function("window.release !== undefined")
    search.fill("error")
    page.get_by_text("Could not load contacts.").wait_for()
    search.fill("Person 0890")
    item = page.get_by_text("Person 0890", exact=True)
    item.wait_for()
    page.evaluate("release()")
    assert item.is_visible()
    page.evaluate("""() => {
      window.stale=card.shadowRoot.querySelector('.directory-person');
      card.setConfig({...card._config, device_id:'reception-device'});
      stale.click();
    }""")
    assert not page.locator(".phonebook-picker").is_visible()
    assert page.evaluate("calls") == []
    page.locator(".directory-tile button").click()
    page.get_by_text("Person 0002", exact=True).wait_for()
    page.evaluate("""() => {
      const phone=fixture.phones.find(p=>p.endpoint_id==='reception');
      host.push({kind:'delta',revision:2,phones:[{...phone,state:'ringing'}]});
    }""")
    assert not page.locator(".phonebook-picker").is_visible()
    assert page.evaluate("calls") == []


def test_picker_reuses_authorized_ids_and_refreshes_secondary_numbers(dashboard_page):
    page = dashboard_page
    directory_dashboard(page, 5000)
    page.evaluate("""() => {
      window.reads=0;
      for (const row of card._directory) {
        const id=row.id;
        Object.defineProperty(row,'id',{enumerable:true,get(){ reads++; return id; }});
      }
    }""")
    page.locator(".directory-tile button").click()
    page.get_by_text("Alex Bell", exact=True).wait_for()
    page.evaluate("reads=0")
    page.get_by_role("button", name="Next", exact=True).click()
    page.get_by_text("Person 0051", exact=True).wait_for()
    page.get_by_role("button", name="Previous", exact=True).click()
    page.get_by_text("Alex Bell", exact=True).wait_for()
    assert page.evaluate("reads") < 500
    page.evaluate("""() => {
      contacts[0].metadata.contact_numbers[1]='+12025550139';
      publish([...contacts,...card._common.rows.slice(contacts.length)]);
    }""")
    page.locator(".directory-person").filter(has_text="Alex Bell").get_by_text(
        "0139", exact=False).wait_for(timeout=1500)
    page.get_by_text("Alex Bell", exact=True).click()
    page.locator(".directory-number").nth(1).click()
    assert page.evaluate("calls") == [["studio", "+12025550139"]]


def sip_directory(page):
    page.evaluate(DIRECTORY, 900)
    page.evaluate("""async () => {
      const {voipStackEngine: engine}=await import('/voip-stack-engine.js?v=dev');
      const {publicDialTarget}=await import('/voip-stack-card-model.js?v=dev');
      card._hass.language='en';
      card._sharedEntityIds.phonebook='sensor.contacts';
      window.publish = rows=>{
        card._hass.states['sensor.contacts']={attributes:{roster_json:JSON.stringify({contacts:rows})}};
        card._loadSharedRoster();
        card._render();
      };
      window.calls=[];
      window.transfers=[];
      card._getDeviceInfo=async()=>card._activeDeviceInfo;
      engine.originatePhone=async (owner,target)=>{calls.push(publicDialTarget(target));};
      card._hass.callWS=async request=>{
        if (request.type === 'voip_stack/phonebook/search') return search(request);
        if (request.service === 'transfer') {
          transfers.push(request.service_data);
          return {response:{success:true}};
        }
        throw Error('Unexpected request');
      };
      window.startTransfer=()=>{
        card._accountSnapshot={...card._accountSnapshot,state:'in_call',call_id:'call-1',generation:42};
        card._toggleTransfer();
      };
      publish(contacts);
    }""")


def test_card_requires_confirmation_and_preserves_the_saved_quick_target(card_page):
    page = card_page
    sip_directory(page)
    picker = page.locator(".destination-select")
    assert picker.locator("option").all_text_contents() == ["Phonebook…", "Choose a contact"]
    assert picker.get_attribute("aria-label") == "Favorites"
    assert page.locator(".destination-label").inner_text() == "Favorites"
    assert page.evaluate("card._getAccountTargetDevice()") is None
    assert page.evaluate("card._els.callBtn.disabled")
    page.evaluate("""() => {
      window.quick={id:'desk-west',name:'West',extension:'712'};
      publish([...contacts,quick]);
      card._setAccountTarget('712');
    }""")
    picker.select_option(index=0)
    page.get_by_text("Alex Bell", exact=True).click()
    page.locator(".directory-number").nth(1).click()
    assert picker.input_value() == "+12025550138"
    assert page.evaluate("calls") == []
    assert page.evaluate("localStorage.getItem('voip_softphone_destination_desk-device')") == "712"
    page.evaluate("card._els.callBtn.click()")
    page.wait_for_function("calls.length===1 && !card._starting")
    assert page.evaluate("calls") == ["+12025550138"]
    page.evaluate("startTransfer()")
    assert picker.input_value() == ""
    picker.select_option(index=0)
    page.get_by_text("Person 0002", exact=True).click()
    assert page.evaluate("transfers") == []
    page.evaluate("card._els.callBtn.click()")
    assert page.evaluate("transfers") == [
        {"device_id":"desk-device", "call_id":"call-1", "expected_generation":42, "destination":"+12025550001"}]
    assert page.evaluate("localStorage.getItem('voip_softphone_destination_desk-device')") == "712"


def test_invalidated_directory_choice_never_falls_through_to_another_destination(card_page):
    page = card_page
    sip_directory(page)
    picker = page.locator(".destination-select")
    picker.select_option(index=0)
    page.get_by_text("Person 0002", exact=True).click()
    page.evaluate("publish([{id:'quick',extension:'772'}, ...contacts.slice(2)])")
    assert page.evaluate("card._getAccountTargetDevice()") is None
    assert page.evaluate("card._els.callBtn.disabled")
    page.evaluate("startTransfer()")
    picker.select_option(index=0)
    page.get_by_text("Person 0003", exact=True).wait_for()
    page.evaluate("""() => {
      card._accountSnapshot.generation++;
      card._render();
    }""")
    assert not page.locator(".phonebook-picker").is_visible()
    assert page.evaluate("transfers") == []


def test_full_phonebook_pages_local_numbers_and_preserves_telephone_links(phonebook):
    page = phonebook
    page.evaluate(DIRECTORY, 5000)
    page.evaluate("""async () => {
      hass.states['sensor.shared']=sensor([...contacts,{id:'desk',name:'Desk',extension:'210'}]);
      await mount({});
    }""")
    assert page.get_by_role("listitem").count() == 50
    assert page.get_by_text("Desk").is_visible()
    page.get_by_role("button", name="Next", exact=True).click()
    assert page.get_by_role("listitem").count() == 50
    page.get_by_role("searchbox").fill("night shift")
    assert page.get_by_role("listitem").count() == 1
    assert page.locator("a[href]").evaluate_all("links=>links.map(a=>a.href)") == [
        "tel:+12025550000", "tel:+12025550138"]
    page.get_by_role("searchbox").fill("no matches")
    assert page.get_by_role("listitem").count() == 0
    assert page.evaluate("queries") == []


def test_formatted_sensor_numbers_and_public_sip_routes_survive_search(card_page):
    page = card_page
    sip_directory(page)
    page.evaluate("""() => {
      contacts[2].number='';
      contacts[2].sip_uri='sip:bell@example.test;transport=tcp';
      const formatted=structuredClone(contacts);
      formatted[0].number='+1 (202) 555-0000';
      formatted[0].metadata.contact_numbers=[formatted[0].number,'+1 202 555 0138'];
      formatted[2].sip_uri='sip:bell@example.test;transport=tcp?subject=private';
      publish(formatted);
    }""")
    picker = page.locator(".destination-select")
    picker.select_option(index=0)
    page.get_by_text("Alex Bell", exact=True).click()
    page.locator(".directory-number").nth(1).click()
    assert page.evaluate("card._getAccountTargetDevice().number") == "+12025550138"
    picker.select_option(index=0)
    page.get_by_text("Person 0003", exact=True).click()
    assert page.evaluate("card._getAccountTargetDevice().sip_uri") == "sip:bell@example.test;transport=tcp"
    assert "private" not in picker.inner_html()
    assert "transport=" not in picker.inner_html()
    page.evaluate("""() => {
      contacts[2].sip_uri='sip:bell@example.test;transport=udp';
      publish(contacts);
    }""")
    assert page.evaluate("card._getAccountTargetDevice()") is None


def test_caller_name_number_and_tone_are_scoped_to_the_incoming_offer(card_page):
    page = card_page
    page.evaluate("""async () => {
      const {voipStackEngine: engine}=await import('/voip-stack-engine.js?v=dev');
      engine.setRingtoneRequest = (_, ...args) => {window.ringing=args};
      card._ringtoneEnabled=true;
      card._ringtoneMedia='media-source://settings';
      card._accountSnapshot={...card._accountSnapshot,state:'ringing',call_id:'incoming',generation:3,
        dial_id:7, direction:'incoming',caller:'Original', incoming_display_name:'Library · Alex',
        caller_number:'+12025550199',ringtone_source:'media-source://library'};
      card._render();
    }""")
    assert page.evaluate("card._els.statusText.textContent").endswith("Library · Alex")
    assert page.evaluate("card._els.statusReason.textContent").startswith("+12025550199")
    assert page.evaluate("ringing") == [True, True, "media-source://library", '["desk","incoming",3,7]']
    page.evaluate("""() => {
      card._accountSnapshot={...card._accountSnapshot,call_id:'replacement',generation:4,
        caller:'Sam',incoming_display_name:'',caller_number:'',ringtone_source:''};
      card._render();
    }""")
    assert page.evaluate("ringing") == [True, True, "media-source://settings", None]
    assert page.evaluate("card._els.statusText.textContent").endswith("Sam")
    assert "+12025550199" not in page.evaluate("card._els.statusReason.textContent")


def test_dashboard_displays_offer_identity_without_replacing_the_phone(dashboard_page):
    page = dashboard_page
    page.evaluate("""() => {
      const desk=fixture.phones.find(p=>p.endpoint_id==='studio');
      const call={...desk.calls[0],incoming_display_name:'Library · Alex',caller_number:'+12025550199'};
      host.push({kind:'delta',revision:1,phones:[{...desk,calls:[call]}]});
    }""")
    assert page.locator(".call-peer").inner_text() == "Library · Alex"
    assert page.locator(".call-number").inner_text() == "+12025550199"
    page.locator(".owner-call .answer").click()
    assert page.evaluate("host.actions") == [["answer","studio-device","mario-call"]]


def test_small_screen_picker_restores_the_original_destination_on_cancel(card_page):
    page = card_page
    sip_directory(page)
    page.evaluate("""() => {
      card._hass.language='it';
      publish([...contacts,{id:'office',name:'Ufficio',extension:'302'}]);
      card._setAccountTarget('302');
    }""")
    picker = page.locator(".destination-select")
    assert picker.locator("option").all_text_contents() == ["Rubrica…", "Ufficio"]
    picker.select_option(index=0)
    search = page.get_by_role("searchbox", name="Cerca contatti")
    assert search.get_attribute("placeholder") == "Cerca contatti"
    assert page.get_by_role("dialog", name="Rubrica").evaluate(
        "dialog=>dialog.scrollWidth<=dialog.clientWidth && dialog.getBoundingClientRect().right<=innerWidth")
    page.keyboard.press("Escape")
    assert picker.input_value() == "302"
    assert page.evaluate("calls") == []


def test_external_contact_can_be_found_by_extension_but_dials_the_number(dashboard_page):
    page = dashboard_page
    directory_dashboard(page)
    page.evaluate("""() => {
      contacts = [{id:'shop',name:'Shop',extension:'412',number:'+12025550111',
        metadata:{contact_source:'manual',contact_numbers:['+12025550111','+12025550112']}}];
      publish(contacts);
      hass.callWS = async () => { throw {code:'unknown_command'}; };
    }""")
    tile = page.locator('[data-key="contact:shop"]')
    assert tile.locator(".tile-extension").inner_text() == "+12025550111"
    tile.locator(".tile-main").click()
    assert page.evaluate("calls") == [["studio", "+12025550111"]]
    page.locator(".directory-tile button").click()
    page.get_by_role("searchbox").fill("412")
    page.locator(".directory-person").click()
    assert page.locator(".directory-number").all_text_contents() == ["+12025550111", "+12025550112"]
    page.locator(".directory-number").last.click()
    assert page.evaluate("calls") == [["studio", "+12025550111"], ["studio", "+12025550112"]]


def test_extension_is_a_dial_choice_only_when_the_number_has_a_sip_route(card_page):
    page = card_page
    sip_directory(page)
    page.evaluate("""() => {
      contacts = [{id:'shop',name:'Shop',extension:'412',number:'+12025550111',
        metadata:{contact_source:'manual',contact_numbers:['+12025550111','+12025550112']}}];
      publish(contacts);
      card._hass.callWS = async request => {
        if(request.type==='voip_stack/phonebook/search') {
          return {items:contacts.map(c=>({...c,extension:c.sip_uri?c.extension:''})),total:1};
        }
        if(request.service==='transfer') {
          transfers.push(request.service_data);
          return {response:{success:true}};
        }
        throw Error('Unexpected request');
      };
    }""")
    picker = page.locator(".destination-select")
    assert picker.input_value() == "+12025550111"
    page.evaluate("card._els.callBtn.click()")
    page.wait_for_function("calls.length===1 && !card._starting")
    assert page.evaluate("calls") == ["+12025550111"]
    page.evaluate("startTransfer()")
    assert picker.input_value() == ""
    picker.select_option(index=0)
    page.locator(".directory-person").click()
    assert page.locator(".directory-number").all_text_contents() == ["+12025550111", "+12025550112"]
    page.locator(".directory-number").last.click()
    page.evaluate("card._els.callBtn.click()")
    assert page.evaluate("transfers[0].destination") == "+12025550112"
    page.evaluate("""() => {
      card._accountSnapshot={...card._accountSnapshot,state:'idle',call_id:''};
      contacts[0].sip_uri='sip:shop@example.test';
      publish(contacts);
    }""")
    assert picker.locator('option[value="412"]').count() == 1
    picker.select_option(index=0)
    page.locator(".directory-person").click()
    assert page.locator(".directory-number").all_text_contents() == [
        "412", "+12025550111", "+12025550112", "sip:shop@example.test"]
    page.locator(".directory-number").first.click()
    assert picker.input_value() == "412"
    picker.select_option(index=0)
    page.locator(".directory-person").click()
    page.locator(".directory-number").nth(1).click()
    page.evaluate("card._els.callBtn.click()")
    page.wait_for_function("calls.length===2 && !card._starting")
    assert page.evaluate("calls[1]") == "+12025550111"


def test_read_only_phonebook_finds_external_numbers_by_the_saved_extension(phonebook):
    page = phonebook
    page.evaluate("""async () => {
      hass.states['sensor.shared']=sensor([
        {id:'shop',name:'Shop',extension:'412',number:'+12025550111',metadata:{contact_source:'manual'}},
        {id:'office',name:'Office',extension:'413',sip_uri:'sip:office@example.test',
         number:'+12025550112',metadata:{contact_source:'manual'}},
      ]);
      await mount({});
    }""")
    assert page.locator("code").all_text_contents() == ["413"]
    page.get_by_role("searchbox").fill("412")
    assert page.get_by_role("listitem").count() == 1
    assert page.get_by_role("link").get_attribute("href") == "tel:+12025550111"


def internal_directory(page):
    page.set_default_timeout(2800)
    page.evaluate("""() => {
      window.service={id:'announce', name:'Announcements', extension:'7998', enabled:true,
        metadata:{virtual_endpoint:'media',quick_dial:false}};
      window.person=contacts[1];
      window.install=rows=>{
        contacts=rows.filter(row=>row.enabled!==false && (row.metadata.contact_source || row.metadata.quick_dial===false))
          .map(row=>row.metadata.contact_source ? row : {...row,metadata:{contact_source:'internal', quick_dial:false}});
        publish(rows);
      };
      install([service]);
    }""")


def test_dashboard_internal_destination_can_move_between_quick_dial_phonebook_and_hidden(dashboard_page):
    page = dashboard_page
    directory_dashboard(page)
    internal_directory(page)
    tile = page.locator('[data-key="contact:announce"]')
    book = page.locator(".directory-tile button")
    assert tile.count() == 0 and book.count() == 1
    book.click()
    page.get_by_role("searchbox").fill("7998")
    page.get_by_text("Announcements", exact=True).click()
    assert page.evaluate("calls") == [["studio", "7998"]]
    page.evaluate("install([{...service,metadata:{virtual_endpoint:'media'}}])")
    assert book.count() == 0
    tile.locator("button.tile-main").click()
    assert page.evaluate("calls") == [["studio", "7998"], ["studio", "7998"]]
    page.evaluate("install([service,person])")
    book.click()
    page.get_by_text("Announcements", exact=True).wait_for()
    page.evaluate("""() => {
      const stale=card.shadowRoot.querySelector('.directory-person');
      publish([person]); // The previous server page still contains the removed service.
      stale.click();
    }""")
    page.get_by_text("Person 0002", exact=True).wait_for()
    assert not page.get_by_text("Announcements", exact=True).count()
    assert page.evaluate("calls.length") == 2
    page.evaluate("install([{...service,enabled:false}])")
    assert not book.count() and not tile.count()
    assert not page.locator("dialog.phonebook-picker[open]").count()


@pytest.mark.parametrize("transfer", [True, False])
def test_internal_phonebook_selection_needs_confirmation_and_is_revoked_on_removal(card_page, transfer):
    page = card_page
    sip_directory(page)
    internal_directory(page)
    picker = page.locator(".destination-select")
    if transfer:
        page.evaluate("startTransfer()")
    assert picker.locator("option").all_text_contents() == [
        "Phonebook…", "Destination" if transfer else "Choose a contact"
    ]
    assert picker.get_attribute("aria-label") == ("Destination" if transfer else "Favorites")
    picker.select_option(index=0)
    icon = page.locator(".directory-person").filter(has_text="Announcements").locator("ha-icon")
    assert icon.get_attribute("icon") == ("mdi:arrow-right-bold" if transfer else "mdi:check")
    page.get_by_text("Announcements", exact=True).click()
    assert picker.input_value() == "7998"
    assert page.evaluate("calls.length + transfers.length") == 0
    page.evaluate("install([person])")
    assert "7998" not in picker.inner_text()
    assert page.evaluate("card._els.callBtn.disabled")
    page.evaluate("install([service])")
    picker.select_option(index=0)
    page.get_by_text("Announcements", exact=True).click()
    page.evaluate("card._els.callBtn.click()")
    page.wait_for_function("calls.length + transfers.length === 1")
    assert page.evaluate("transfers[0]?.destination || calls[0]") == "7998"


@pytest.mark.parametrize("extra,expected", [
    ({}, "Welcome 7"),
    ({"sip_uri":"sip:desk@example.test;transport=tcp"}, "sip:desk@example.test;transport=tcp"),
    ({"extension":"301","sip_uri":"sip:desk@example.test"}, "301"),
])
def test_phonebook_service_uses_the_same_address_as_its_shortcut(dashboard_page, extra, expected):
    page = dashboard_page
    directory_dashboard(page)
    internal_directory(page)
    page.evaluate("""extra => {
      service={...service,name:'Welcome 7',extension:'',...extra};
      install([service]);
    }""", extra)
    page.locator(".directory-tile button").click()
    page.get_by_text("Welcome 7", exact=True).first.click()
    page.evaluate("install([{...service,metadata:{virtual_endpoint:'automation'}}])")
    page.locator('[data-key="contact:announce"] .tile-main').click()
    assert page.evaluate("calls") == [["studio", expected], ["studio", expected]]


def test_internal_search_keeps_the_shortcut_uri_and_dismisses_obsolete_routes(dashboard_page):
    page = dashboard_page
    directory_dashboard(page)
    internal_directory(page)
    page.evaluate("""() => {
      service={...service,name:'Front door', extension:'',sip_uri:'sip:door@example.test;transport=tcp;custom=internal'};
      install([service]);
      contacts[0].sip_uri='sip:door@example.test;transport=tcp';
    }""")
    page.locator(".directory-tile button").click()
    choice = page.locator(".directory-person")
    choice.wait_for()
    assert "custom" not in choice.inner_html() and "transport" not in choice.inner_html()
    choice.click()
    assert page.evaluate("calls") == [["studio", "sip:door@example.test;transport=tcp;custom=internal"]]
    page.locator(".directory-tile button").click()
    choice.wait_for()
    page.evaluate("""() => {
      window.stale=card.shadowRoot.querySelector('.directory-person');
      publish([{...service,sip_uri:'sip:door@example.test;transport=udp'}]);
      stale.click();
    }""")
    page.get_by_text("No matching contacts.", exact=True).wait_for()
    assert page.evaluate("calls.length") == 1


def account_directory(page, dashboard):
    """Serve the common sensor and the two public account directory requests separately."""
    page.set_default_timeout(3500)
    page.evaluate("""dashboard => {
      const row = (name,extension,quick=true) => ({id:'entry'+extension, name, extension,
        metadata:{directory_destination:true, quick_dial:quick}});
      window.common=[row('Welcome','708')];
      window.privateRows={
        studio:[row('Announcements','7998')], bedroom:[row('Coda','7999')],
        desk:[row('Announcements','7998')], giulia:[row('Coda','7999')],
      };
      window.books=[];
      window.lookups=[];
      window.pending=[];
      const hostHass=dashboard ? hass : card._hass;
      const call=hostHass.callWS;
      hostHass.callWS=async request=>{
        if (request.type === 'voip_stack/phonebook/for_account') {
          books.push(request.endpoint_id);
          const result={contacts:privateRows[request.endpoint_id] || [], account_directory:window.currentVersion};
          if (window.delay) return new Promise(resolve=>pending.push(()=>resolve(result)));
          if (window.fail) throw new Error('Access denied');
          if (window.mismatch) result.account_directory='obsolete';
          return result;
        }
        if (request.type === 'voip_stack/phonebook/search') {
          lookups.push(request.endpoint_id);
          const items=[...common,...(privateRows[request.endpoint_id]||[])].map(item=>({
            ...item,metadata:{...item.metadata,contact_source:'internal'}}));
          if (window.delaySearch) return new Promise(resolve=>pending.push(()=>resolve({items,total:items.length})));
          return {items,total:items.length};
        }
        return call(request);
      };
      window.installBook=(version='one',rows=common)=>{
        window.currentVersion=version;
        const roster_json=JSON.stringify({contacts:rows,...(version && {account_directory:version})});
        const sensor={attributes:{roster_json}};
        if (dashboard) {
          hass={...hass,states:{'sensor.renamed_phonebook':sensor}};
          card.hass=hass;
        } else {
          card._hass.states['sensor.contacts']=sensor;
          card._loadSharedRoster();
          card._render();
        }
      };
    }""", dashboard)


def test_dashboard_switches_account_directories_and_ignores_outdated_responses(dashboard_page):
    page = dashboard_page
    directory_dashboard(page)
    account_directory(page, True)
    page.evaluate("installBook(null)")
    assert page.evaluate("books") == []
    page.evaluate("installBook()")
    announcements = page.locator('[data-key="contact:entry7998"]')
    queue = page.locator('[data-key="contact:entry7999"]')
    welcome = page.locator('[data-key="contact:entry708"]')
    announcements.wait_for()
    assert welcome.count() and not queue.count()
    assert page.locator("#dashboard-contacts-heading").inner_text().startswith("Favorites")
    assert page.evaluate("books") == ["studio"]
    page.locator(".directory-tile button").click()
    page.locator(".directory-person").filter(has_text="Announcements").click()
    assert page.evaluate("lookups") == ["studio"]
    assert page.evaluate("calls") == [["studio","7998"]]
    page.evaluate("""() => {
      window.delay=true;
      installBook('two');
      window.delay=false;
      window.ownerState={...ownerState,endpoint_id:'bedroom',device_id:'bedroom-device',revision:4,sequence:4};
      card.setConfig({...card._config, device_id:'bedroom-device'});
    }""")
    queue.wait_for()
    page.evaluate("pending.shift()()")
    assert not announcements.count() and welcome.count()
    assert page.evaluate("books") == ["studio", "studio", "bedroom"]
    page.locator(".directory-tile button").click()
    page.locator(".directory-person").filter(has_text="Coda").click()
    assert page.evaluate("calls.at(-1)") == ["bedroom", "7999"]
    assert page.evaluate("lookups.at(-1)") == "bedroom"
    page.evaluate("host.pushOwner({...ownerState, can_control:false, revision:5, sequence:5})")
    assert not queue.count() and welcome.count()
    page.evaluate("host.pushOwner({...ownerState, can_control:true, revision:6, sequence:6})")
    queue.wait_for()
    page.evaluate("window.fail=true; installBook('three')")
    assert not queue.count() and welcome.count()
    page.evaluate("window.fail=false; window.mismatch=true; installBook('four')")
    assert not queue.count()
    page.evaluate("window.mismatch=false; installBook(null)")
    assert not queue.count()


def test_sip_card_private_only_directory_and_transfer_revoke_choices_on_owner_or_permission_change(card_page):
    page = card_page
    sip_directory(page)
    account_directory(page, False)
    page.evaluate("window.common=[]; installBook()")
    menu = page.locator(".destination-select")
    assert menu.locator("option").all_text_contents() == ["Phonebook…", "Announcements"]
    menu.select_option("7998")
    assert page.evaluate("localStorage.getItem('voip_softphone_destination_desk-device')") is None
    menu.select_option(index=0)
    page.locator(".directory-person").click()
    assert page.evaluate("lookups") == ["desk"]
    page.evaluate("""() => {
      card._accountSnapshot={...card._accountSnapshot,endpoint_id:'giulia'};
      card._render();
    }""")
    assert "Announcements" not in menu.inner_text()
    assert "Coda" in menu.inner_text()
    assert page.evaluate("card._els.callBtn.disabled")
    page.evaluate("startTransfer()")
    menu.select_option(index=0)
    page.locator(".directory-person").filter(has_text="Coda").click()
    assert menu.input_value() == "7999"
    page.evaluate("card._accountSnapshot.can_control=false; card._render()")
    assert not menu.locator("option[value='7999']").count()
    assert page.evaluate("card._getAccountTargetDevice()") is None
    page.evaluate("card._accountSnapshot.can_control=true; card._render()")
    menu.select_option(index=0)
    page.locator(".directory-person").filter(has_text="Coda").click()
    page.evaluate("card._els.callBtn.click()")
    assert page.evaluate("transfers[0].destination") == "7999"
    assert page.evaluate("lookups") == ["desk","giulia","giulia"]


def test_sip_card_discards_pending_search_on_connection_change_and_refuses_wrong_versions(card_page):
    page = card_page
    sip_directory(page)
    account_directory(page, False)
    page.evaluate("""() => {
      card._hass.connection=new EventTarget();
      window.privateRows.desk[0].metadata.quick_dial=false;
      window.common=[];
      installBook('v1');
      window.delaySearch=true;
    }""")
    menu = page.locator(".destination-select")
    assert menu.locator("option").all_text_contents() == ["Phonebook…","Choose a contact"]
    menu.select_option(index=0)
    page.wait_for_function("pending.length===1")
    page.evaluate("""() => {
      window.delay=true;
      card._hass.connection = new EventTarget();
      card._render();
      pending.shift()();
    }""")
    assert not page.locator("dialog.phonebook-picker[open]").count()
    assert not menu.locator("option[data-phonebook]").count()
    page.evaluate("window.delay=false; window.mismatch=true; installBook('v2'); pending.shift()()")
    assert not menu.locator("option[data-phonebook]").count()
    page.evaluate("window.mismatch=false; installBook('v3')")
    assert menu.locator("option[data-phonebook]").count() == 1
    page.evaluate("card._hass.connection.dispatchEvent(new Event('disconnected'))")
    assert not menu.locator("option[data-phonebook]").count()
    page.evaluate("window.fail=true; card._hass.connection.dispatchEvent(new Event('ready'))")
    assert not menu.locator("option[data-phonebook]").count()
    assert page.evaluate("books.length") == 5
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("custom", [False, True])
def test_dashboard_and_embedded_transfer_share_one_account_directory(popup_page, custom):
    page = popup_page
    page.set_default_timeout(3700)
    page.evaluate("""async custom => {
      phone={...phone,kind:'sip_account',state:'in_call',availability:'available',
        calls:[{id:'desk-call',generation:7,state:'confirmed',direction:'outgoing',peer_name:'Guest'}]};
      current={...current,state:'in_call',call_id:'desk-call',generation:7,
        can_control:true,can_attach_media:false,peer_name:'Guest'};
      const extra={id:'announce',name:'Announcements',extension:'7998',metadata:{directory_destination:true}};
      window.quick={custom:true,revision:'initial',items:[{...extra,key:'quick1',kind:'media',label:'7998'}]};
      hass.states['sensor.voip_phonebook']={attributes:{roster_json:JSON.stringify({account_directory:'A',contacts:[]})}};
      const send=hass.connection.sendMessagePromise;
      window.queries=[]; window.transfers=[];
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='voip_stack/list_devices')return {devices:[phone],entity_ids:{phonebook:'sensor.voip_phonebook'}};
        if(request.type==='voip_stack/resolve_device')return phone;
        if(request.type.startsWith('voip_stack/phonebook/')){
          queries.push(request);
          if(request.type==='voip_stack/phonebook/for_account')return {account_directory:'A',contacts:[extra],
            ...(custom?{quick:structuredClone(quick)}:{})};
          return {items:[{...extra,metadata:{contact_source:'internal'}}],total:1};
        }
        if(request.service==='transfer') {transfers.push(request.service_data);return {response:{success:true}};}
        return send(request);
      };
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(callback,request)=>{
        if(request.type==='voip_stack/phonebook/watch_quick'){
          const record={callback,request,active:true};streams.push(record);
          return()=>{record.active=false;};
        }
        if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
        const record={callback,request,active:true};streams.push(record);
        queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[phone]}));
        return()=>{record.active=false;};
      };
      await import('/voip-stack-card.js');
      await import('/voip-stack-dashboard-card.js');
      window.host=document.createElement('voip-stack-dashboard-card');
      host.setConfig({device_id:phone.device_id});document.body.append(host);root.provideHass(host);
    }""", custom)
    page.wait_for_function("host._phoneView?._accountSnapshot?.call_id==='desk-call'")
    dashboard = page.locator("voip-stack-dashboard-card")
    dashboard.get_by_role("button", name="Keypad", exact=True).first.click()
    card = page.locator("voip-stack-card")
    card.get_by_role("button", name="Transfer call", exact=True).click()
    menu = card.get_by_role("combobox", name="Destination", exact=True)
    assert menu.locator("option").all_text_contents() == (
        ["Destination", "Announcements · 7998", "Phonebook…"] if custom else ["Phonebook…", "Destination", "Announcements"])
    menu.select_option(value="phonebook")
    card.locator(".directory-person").click()
    card.get_by_role("button", name="Transfer", exact=True).click()
    assert page.evaluate("transfers") == [
        {"device_id":"desk-device","destination":"7998","call_id":"desk-call","expected_generation":7}]
    assert page.evaluate("queries") == [
        {"type":"voip_stack/phonebook/for_account","endpoint_id":"browser:desk","include_quick":True},
        {"type":"voip_stack/phonebook/search","endpoint_id":"browser:desk","query":"","offset":0,"limit":50,
         **({"include_quick": True} if custom else {})},
    ]
    if custom:
        page.evaluate("""() => {
          window.subs=streams.filter(s=>s.request.type.endsWith('/watch_quick'));
          quick={custom:true,revision:'removed',items:[]};
          subs[0].callback({revision:'removed'});
        }""")
        page.wait_for_function("host._ordered.length===0 && host._phoneView._ordered.length===0")
        assert page.evaluate("subs.length===1 && queries.length===3")
    page.evaluate("push({can_control:false})")
    page.wait_for_function("host._directory.length===0 && host._phoneView._directory.length===0")
    if custom:
        assert page.evaluate("!subs[0].active")


def test_scoped_search_error_removes_account_shortcuts_but_keeps_common_contacts(card_page):
    page = card_page
    sip_directory(page)
    account_directory(page, False)
    page.evaluate("""() => {
      const send=card._hass.callWS;
      card._hass.callWS=request=>{
        if (request.type === 'voip_stack/phonebook/search') {
          window.failedSearch=request; throw {code:'unauthorized'};
        }
        return send(request);
      };
      installBook();
    }""")
    menu = page.locator(".destination-select")
    menu.select_option("7998")
    menu.select_option(index=0)
    page.wait_for_function("window.failedSearch && !card._picker")
    assert page.evaluate("failedSearch.endpoint_id") == "desk"
    assert "Announcements" not in menu.inner_text()
    assert "Welcome" in menu.inner_text()
    assert page.evaluate("card._els.callBtn.disabled")
    assert page.evaluate("books") == ["desk"]


def test_dashboard_uses_monitored_esp_owner_for_account_directory(dashboard_page):
    page = dashboard_page
    directory_dashboard(page)
    account_directory(page, True)
    page.evaluate("""() => {
      privateRows.reception=privateRows.studio;
      card.setConfig({...card._config,device_id:'reception-device'});
      installBook('office',[]);
    }""")
    page.locator(".directory-tile button").click()
    page.locator(".directory-person").filter(has_text="Announcements").click()
    assert page.evaluate("books") == ["reception"]
    assert page.evaluate("lookups") == ["reception"]
    assert page.evaluate("calls") == [["reception","7998"]]


def test_quick_contact_caption_follows_the_profile_and_keeps_transfer_separate(card_page):
    page = card_page
    sip_directory(page)
    for locale, caption in (("it", "Preferiti"), ("de", "Favoriten"),
                            ("fr", "Favoris"), ("cs", "Oblíbené"),
                            ("pt-BR", "Favoritos"), ("ar", "المفضلة"),
                            ("en", "Favorites")):
        page.evaluate("language => {card._hass.language=language; card._render()}", locale)
        assert page.locator(".destination-label").inner_text() == caption
        assert page.locator(".destination-select").get_attribute("aria-label") == caption
    page.evaluate("card._hass.language='it'; card._render()")
    menu = page.get_by_role("combobox", name="Preferiti", exact=True)
    assert menu.locator("option").all_text_contents() == ["Rubrica…", "Scegli un contatto"]
    page.evaluate("startTransfer()")
    assert page.locator(".destination-label").inner_text() == "Destinazione"
    assert page.locator(".destination-select").get_attribute("aria-label") == "Destinazione"


def install_quick_contacts(page, *, dashboard=False, custom=False):
    page.set_default_timeout(4000)
    if dashboard:
        directory_dashboard(page)
    else:
        sip_directory(page)
    account_directory(page, dashboard)
    page.evaluate("""({dashboard, custom}) => {
      const client=dashboard?hass:card._hass;
      const send=client.callWS;
      const rows=[
        {id:'alex',name:'Alex',number:'111',metadata:{contact_source:'manual',
          quick_dial:false,contact_numbers:['111','222']}},
        {id:'kitchen',name:'Kitchen',extension:'102',metadata:{endpoint_kind:'sip_account',
          username:'kitchen',endpoint_id:'kitchen',availability:'available'}},
      ];
      const items={
        first:{id:'alex',key:'first',kind:'contact',name:'Alex',number:'111',label:'111'},
        second:{id:'alex',key:'second',kind:'contact',name:'Alex',number:'222',label:'222'},
        kitchen:{id:'kitchen',key:'kitchen',kind:'sip_account',name:'Kitchen',extension:'102',
          endpoint_id:'kitchen',number:'',label:'102'},
      };
      window.writes=[]; window.requests=[]; window.watchers=[];
      let counter=0, undo;
      window.setList=(keys,custom=true)=>{
        window.quick={custom,revision:String(++counter),items:keys.map(key=>items[key])};
        watchers.filter(s=>s.active).forEach(s=>s.notify({revision:quick.revision}));
      };
      setList(custom?['second','kitchen','first']:['kitchen'],custom);
      if(!client.connection)client.connection=new EventTarget();
      const subscribe=client.connection.subscribeMessage?.bind(client.connection);
      client.connection.subscribeMessage=async (notify,req)=>{
        if(req.type!=='voip_stack/phonebook/watch_quick')return subscribe?.(notify,req);
        const handle={notify,req,active:true};
        watchers.push(handle);
        notify({revision:quick.revision});
        return ()=>{handle.active=false};
      };
      client.callWS=async request=>{
        if(!request.type.startsWith('voip_stack/phonebook/'))return send(request);
        requests.push(request);
        if(request.type.endsWith('/for_account')){
          return {account_directory:'A',contacts:[],quick:structuredClone(quick)};
        }
        if(request.type.endsWith('/search')){
          return {total:2,items:rows.map(row=>({...row,metadata:row.id==='kitchen'?
            {contact_source:'internal'}:row.metadata,
            quick_choices:Object.values(items).filter(item=>item.id===row.id)}))};
        }
        if(!request.type.endsWith('/set_quick'))throw Error(request.type);
        writes.push(request);
        if(window.failSave)throw {code:window.failSave};
        const {action,revision,keys}=request;
        if(revision!==quick.revision)throw {code:'phonebook_changed'};
        const previous=quick.items.map(row=>row.key);
        if(action==='undo')setList(undo);
        else undo=previous;
        if(action==='add')setList([...previous,...keys]);
        if(action==='remove')setList(previous.filter(key=>!keys.includes(key)));
        if(action==='replace')setList(keys);
        if(action==='reset')setList(['kitchen'],false);
        return {quick:structuredClone(quick)};
      };
      installBook('A',rows);
    }""", {"dashboard": dashboard, "custom": custom})
    page.wait_for_function("watchers.length===1 && card._directoryScope?.quick")


def directory_versions(page, *, dashboard=False):
    """Publish a new directory version, as when another phone registers."""
    page.evaluate("""dashboard => {
      const client=dashboard?hass:card._hass;
      const send=client.callWS;
      client.callWS=async request=>{
        const reply=await send(request);
        if(!request.type.endsWith('/for_account'))return reply;
        reply.account_directory=window.currentVersion;
        if(window.slow)await new Promise(resolve=>{window.answer=resolve;});
        return reply;
      };
      window.register=version=>{window.slow=true; installBook(version,JSON.parse(
        (dashboard?hass.states['sensor.renamed_phonebook']:card._hass.states['sensor.contacts']).attributes.roster_json).contacts);};
      window.arrive=async()=>{window.slow=false; answer(); await new Promise(resolve=>setTimeout(resolve,20));};
    }""", dashboard)


@pytest.mark.parametrize("chosen", [None, "Alex · 222", "Phonebook"])
def test_another_phone_registering_keeps_the_destination_ready_to_call(card_page, chosen):
    page = card_page
    install_quick_contacts(page, custom=True)
    directory_versions(page)
    menu = page.locator(".destination-select")
    if chosen == "Phonebook":
        menu.select_option(label="Phonebook…")
        page.locator(".directory-person").filter(has_text="Kitchen").click()
        page.wait_for_function("!card._picker")
    elif chosen:
        menu.select_option(label=chosen)
    target = page.evaluate("card._getAccountTargetDevice().name")
    shown = menu.locator("option:checked").inner_text()
    options = menu.locator("option").all_text_contents()

    def ready():
        assert page.evaluate("card._getAccountTargetDevice()?.name") == target
        assert menu.locator("option:checked").inner_text() == shown
        assert menu.locator("option").all_text_contents() == options
        assert page.evaluate("!card._els.callBtn.disabled")

    page.evaluate("register('B')")
    ready()
    page.evaluate("arrive()")
    ready()
    # The connection returns after Home Assistant restarts or a tablet wakes.
    page.evaluate("card._hass.connection.dispatchEvent(new Event('disconnected'))")
    assert page.evaluate("card._els.callBtn.disabled")
    page.evaluate("card._hass.connection.dispatchEvent(new Event('ready'))")
    page.wait_for_function("card._directoryScope?.ready")
    ready()


def test_a_removed_favorite_is_not_replaced_by_another_destination(card_page):
    page = card_page
    install_quick_contacts(page, custom=True)
    directory_versions(page)
    page.locator(".destination-select").select_option(label="Alex · 222")
    page.evaluate("register('B'); setList(['kitchen','first'])")
    page.evaluate("arrive()")
    page.wait_for_function("!card._quick.items.some(item=>item.key==='second')")
    assert page.evaluate("card._getAccountTargetDevice()") is None
    assert page.evaluate("card._els.callBtn.disabled")


def test_phonebook_and_favorite_editor_stay_open_while_phones_register(card_page):
    from playwright.sync_api import expect

    page = card_page
    install_quick_contacts(page, custom=True)
    directory_versions(page)
    page.locator(".destination-select").select_option(label="Phonebook…")
    page.locator(".directory-person").filter(has_text="Alex").click()
    page.evaluate("register('B')")
    page.evaluate("arrive()")
    expect(page.locator(".directory-numbers .directory-star")).to_have_count(2)
    page.locator(".directory-numbers .directory-star").first.click()
    page.wait_for_function("writes.length===1")
    page.evaluate("register('C')")
    page.evaluate("arrive()")
    # Undo belongs to the change just made, not to the directory version.
    page.get_by_role("button", name="Undo", exact=True).click()
    page.wait_for_function("writes.length===2")
    assert page.evaluate("writes.map(item=>item.action)") == ["remove", "undo"]


@pytest.mark.parametrize("dashboard", [False, True])
def test_a_starting_call_ignores_registrations_but_stops_for_a_removed_favorite(request, dashboard):
    page = request.getfixturevalue("dashboard_page" if dashboard else "card_page")
    install_quick_contacts(page, dashboard=dashboard, custom=True)
    directory_versions(page, dashboard=dashboard)
    tiles = page.locator('[data-key^="contact:"] .tile-name')
    names = tiles.all_text_contents() if dashboard else []
    page.evaluate("""async dashboard => {
      const {voipStackEngine: engine}=await import('/voip-stack-engine.js?v=dev');
      engine[dashboard?'dashboardStartCall':'originatePhone']=(owner,target,options)=>new Promise(resolve=>{
        window.starting={name:target.name,stopped:options.shouldAbort,finish:resolve};
      });
      if(!dashboard){card._setAccountTarget('222','second');void card._startCall();}
    }""", dashboard)
    if dashboard:
        page.locator(".tile.contact").filter(has_text="222").get_by_role("button", name="Call").first.click()
    page.wait_for_function("window.starting?.name==='Alex'")
    page.evaluate("register('B')")
    assert page.evaluate("starting.stopped()") is False
    if dashboard:
        assert tiles.all_text_contents() == names
    page.evaluate("arrive()")
    assert page.evaluate("starting.stopped()") is False
    page.evaluate("setList(['first','kitchen'])")
    page.wait_for_function("starting.stopped()===true")


def test_sip_phonebook_stars_explicit_numbers_and_keeps_dialing_separate(card_page):
    from playwright.sync_api import expect

    page = card_page
    install_quick_contacts(page)
    menu = page.locator(".destination-select")
    assert menu.locator("option").all_text_contents() == ["Kitchen · 102", "Phonebook…"]
    menu.select_option(label="Phonebook…")
    page.locator(".directory-person").filter(has_text="Alex").click()
    stars = page.locator(".directory-numbers .directory-star")
    expect(stars).to_have_count(2)
    expect(page.locator(".directory-context strong")).to_have_text("Favorites of Ingresso")
    expect(page.locator(".directory-context")).to_contain_text("Each star changes only this number for that account.")
    expect(page.locator(".directory-number ha-icon").first).to_have_attribute("icon", "mdi:check")
    stars.last.click()
    expect(page.locator(".directory-context strong")).to_have_text("Favorites of Ingresso")
    expect(stars.last).to_have_attribute("aria-pressed", "true")
    expect(stars.first).to_have_attribute("aria-pressed", "false")
    assert page.evaluate("calls") == []
    assert page.evaluate("writes") == [{"type":"voip_stack/phonebook/set_quick","endpoint_id":"desk",
                                        "action":"add","keys":["second"],"revision":"1"}]
    assert page.evaluate("requests.slice(0,2).every(r=>r.include_quick && r.endpoint_id==='desk')")
    assert page.evaluate("requests.filter(r=>r.type.endsWith('for_account')).length") == 1
    page.keyboard.press("Escape")
    assert menu.locator("option").all_text_contents() == ["Kitchen · 102", "Alex · 222", "Phonebook…"]
    menu.select_option(label="Alex · 222")
    page.evaluate("card._els.callBtn.click()")
    page.wait_for_function("calls.length===1 && !card._starting")
    assert page.evaluate("calls") == ["222"]
    page.evaluate("startTransfer()")
    assert menu.input_value() == ""
    menu.select_option(label="Alex · 222")
    page.evaluate("card._els.callBtn.click()")
    assert page.evaluate("transfers[0].destination") == "222"


@pytest.mark.parametrize("custom", [False, True])
def test_star_undo_restores_the_original_mode_and_order(card_page, custom):
    from playwright.sync_api import expect

    page = card_page
    install_quick_contacts(page, custom=custom)
    page.locator(".destination-select").select_option(label="Phonebook…")
    page.locator(".directory-person").filter(has_text="Alex").click()
    star = page.locator(".directory-numbers .directory-star").last
    original = page.evaluate("quick.items")
    star.click()
    undo = page.get_by_role("button", name="Undo", exact=True)
    undo.click()
    expect(undo).to_be_hidden()
    assert page.evaluate("quick.items") == original
    assert page.evaluate("quick.custom") == custom
    assert page.evaluate("writes.at(-1)") == {"type": "voip_stack/phonebook/set_quick", "endpoint_id": "desk",
        "revision": "2", "action": "undo" if custom else "reset", "keys": []}
    star.click()
    undo.evaluate("el=>window.staleUndo=el")
    page.evaluate("setList(['first'])")
    expect(undo).to_be_hidden()
    page.evaluate("staleUndo.click()")
    assert page.evaluate("writes.length") == 3
    assert page.evaluate("calls") == []


def test_dashboard_star_undo_expires_without_changing_the_account(dashboard_page):
    from playwright.sync_api import expect

    page = dashboard_page
    page.clock.install()
    install_quick_contacts(page, dashboard=True, custom=True)
    page.locator(".directory-tile button").click()
    expect(page.locator(".directory-context strong")).to_have_text("Favorites of Studio")
    page.locator(".directory-person").filter(has_text="Alex").click()
    page.locator(".directory-star").first.click()
    undo = page.get_by_role("button", name="Undo", exact=True)
    undo.evaluate("el=>window.expiredUndo=el")
    page.clock.fast_forward(21000)
    expect(undo).to_be_hidden()
    page.evaluate("expiredUndo.click()")
    assert page.evaluate("writes.map(r=>r.action)") == ["remove"]
    assert page.evaluate("calls") == []


def test_quick_contact_settings_reorder_remove_browse_without_reset(card_page):
    from playwright.sync_api import expect

    page = card_page
    install_quick_contacts(page, custom=True)
    page.locator('button[aria-controls="voip-settings-panel"]').click()
    settings = page.locator(".quick-contacts")
    settings.locator("summary").click()
    labels = settings.locator("li span")
    expect(labels).to_have_text(["Alex · 222", "Kitchen · 102", "Alex · 111"])
    settings.get_by_role("button", name="Move down · Alex · 222").click()
    expect(labels).to_have_text(["Kitchen · 102", "Alex · 222", "Alex · 111"])
    assert page.evaluate("writes") == []
    grips = settings.locator(".quick-handle")
    grips.last.drag_to(grips.first)
    expect(labels).to_have_text(["Alex · 111", "Kitchen · 102", "Alex · 222"])
    assert page.evaluate("writes") == []
    settings.get_by_role("button", name="Save", exact=True).click()
    assert page.evaluate("writes[0].keys") == ["first", "kitchen", "second"]
    settings.get_by_role("button", name="Remove from favorites · Alex · 111").click()
    expect(labels).to_have_text(["Kitchen · 102", "Alex · 222"])
    settings.get_by_role("button", name="Add to favorites", exact=True).click()
    page.locator(".directory-person").filter(has_text="Alex").click()
    page.locator(".directory-numbers .directory-star").first.click()
    page.keyboard.press("Escape")
    expect(labels).to_have_text(["Kitchen · 102", "Alex · 222", "Alex · 111"])
    expect(settings.get_by_role("button", name="Reset favorites")).to_have_count(0)
    assert page.evaluate("writes.map(r=>r.action)") == ["replace", "remove", "add"]
    assert page.evaluate("calls") == []


@pytest.mark.parametrize("mobile", [False, True])
def test_five_quick_contact_drags_send_one_order_at_save(card_page, mobile):
    from playwright.sync_api import expect

    page = card_page
    cdp = page.context.new_cdp_session(page)
    if mobile:
        page.evaluate("""() => {
          const meta = document.createElement('meta');
          meta.name='viewport'; meta.content='width=device-width, initial-scale=1';
          document.head.append(meta);
        }""")
        cdp.send("Emulation.setDeviceMetricsOverride", {
            "width": 360, "height": 800, "mobile": True, "deviceScaleFactor": 2})
        cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True})
    else:
        page.set_viewport_size({"width": 1300, "height": 900})
    install_quick_contacts(page, custom=True)
    page.locator('button[aria-controls="voip-settings-panel"]').click()
    settings = page.locator(".quick-contacts")
    settings.locator("summary").click()
    grips = settings.locator(".quick-handle")
    labels = settings.locator("li span")
    expected = ["Alex · 222", "Kitchen · 102", "Alex · 111"]
    for _ in range(5):
        if mobile:
            settings.scroll_into_view_if_needed()
            first, last = grips.first.bounding_box(), grips.last.bounding_box()
            start = {"x": first["x"] + first["width"] / 2, "y": first["y"] + first["height"] / 2}
            end = {"x": start["x"], "y": last["y"] + last["height"] / 2}
            for kind, points in (("touchStart", [start]), ("touchMove", [end]), ("touchEnd", [])):
                cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": points})
        else:
            grips.first.drag_to(grips.last)
        expected.append(expected.pop(0))
        expect(labels).to_have_text(expected)
        assert page.evaluate("writes") == []
        assert page.evaluate("card._ordered.map(item=>item.quickKey)") == ["second", "kitchen", "first"]
    settings.get_by_role("button", name="Save", exact=True).click()
    assert page.evaluate("writes") == [{"type": "voip_stack/phonebook/set_quick", "endpoint_id": "desk",
        "revision": "1", "action": "replace", "keys": ["first", "second", "kitchen"]}]
    expect(labels).to_have_text(expected)
    assert page.evaluate("card._ordered.map(item=>item.quickKey)") == ["first", "second", "kitchen"]
    assert page.evaluate("calls") == []


def test_quick_order_cancel_undo_conflict_and_revocation_discard_unsaved_moves(card_page):
    from playwright.sync_api import expect

    page = card_page
    install_quick_contacts(page, custom=True)
    page.locator('button[aria-controls="voip-settings-panel"]').click()
    panel = page.locator(".quick-contacts")
    panel.locator("summary").click()
    save = panel.get_by_role("button", name="Save", exact=True)
    down = panel.get_by_role("button", name="Move down · Alex · 222")
    down.click()
    panel.get_by_role("button", name="Cancel", exact=True).click()
    expect(panel.locator("li span").first).to_have_text("Alex · 222")
    down.click()
    panel.get_by_role("button", name="Move up · Alex · 222").click()
    expect(save).to_be_hidden()
    assert page.evaluate("writes") == []
    down.click()
    save.evaluate("el=>window.staleSave=el")
    page.evaluate("setList(['first','second'])")
    expect(panel.locator("li span")).to_have_text(["Alex · 111", "Alex · 222"])
    expect(panel.get_by_role("alert")).to_have_text("Contacts changed. Refresh and retry.")
    page.evaluate("staleSave.click()")
    assert page.evaluate("writes") == []
    panel.get_by_role("button", name="Move up · Alex · 222").click()
    save.evaluate("el=>window.staleSave=el")
    page.evaluate("card._directoryScope.revoke(); staleSave.click()")
    expect(panel).to_be_hidden()
    assert page.evaluate("writes") == []


def test_unsaved_order_uses_original_revision_and_allows_cancel(card_page):
    from playwright.sync_api import expect

    page = card_page
    install_quick_contacts(page, custom=True)
    page.locator('button[aria-controls="voip-settings-panel"]').click()
    panel = page.locator(".quick-contacts")
    panel.locator("summary").click()
    panel.get_by_role("button", name="Move down · Alex · 222").click()
    # The backend changed before this page received its watch event.
    page.evaluate("quick={...quick, revision:'other', items:quick.items.slice(1)}")
    panel.get_by_role("button", name="Save", exact=True).click()
    expect(panel.get_by_role("alert")).to_have_text("Contacts changed. Refresh and retry.")
    expect(panel.locator("li span")).to_have_text(["Kitchen · 102", "Alex · 111"])
    assert page.evaluate("writes.map(r=>[r.action,r.revision])") == [["replace", "1"]]
    panel.get_by_role("button", name="Move up · Alex · 111").click()
    panel.get_by_role("button", name="Cancel", exact=True).click()
    expect(panel.locator("li span")).to_have_text(["Kitchen · 102", "Alex · 111"])
    assert page.evaluate("writes.map(r=>[r.action,r.revision])") == [["replace", "1"]]


def test_dashboard_embedded_order_changes_only_after_one_save(dashboard_page):
    from playwright.sync_api import expect

    page = dashboard_page
    install_quick_contacts(page, dashboard=True, custom=True)
    page.evaluate("""async () => {await import('/voip-stack-card.js')}""")
    page.locator(".header-tools .options").click()
    panel = page.locator("voip-stack-card .quick-contacts")
    panel.locator("summary").click()
    expect(panel.get_by_role("button", name="Reset favorites")).to_have_count(0)
    panel.get_by_role("button", name="Move down · Alex · 222").click()
    panel.get_by_role("button", name="Move up · Alex · 111").click()
    assert page.evaluate("writes") == []
    assert page.evaluate("card._ordered.map(item=>item.quickKey)") == ["second", "kitchen", "first"]
    panel.get_by_role("button", name="Save", exact=True).click()
    expect(panel.locator("li span")).to_have_text(["Kitchen · 102", "Alex · 111", "Alex · 222"])
    assert page.evaluate("writes.map(r=>r.keys)") == [["kitchen", "first", "second"]]
    assert page.evaluate("card._phoneView._ordered.map(item=>item.quickKey)") == ["kitchen", "first", "second"]
    page.locator(".header-tools .options").click()
    expect(page.locator(".tile-name")).to_have_text(["Kitchen", "Alex", "Alex", "Phonebook"])
    assert page.locator(".tile-extension").all_text_contents()[1:3] == ["111", "222"]
    assert page.evaluate("watchers.length") == 1


def test_account_order_changes_only_when_saved(card_page):
    from playwright.sync_api import expect

    page = card_page
    install_quick_contacts(page)
    page.evaluate("setList(['first','kitchen','second'], false)")
    page.locator('button[aria-controls="voip-settings-panel"]').click()
    panel = page.locator(".quick-contacts")
    panel.locator("summary").click()
    move = panel.get_by_role("button", name="Move down · Alex · 111")
    move.click()
    expect(panel).to_contain_text("Each star changes only this number for that account.")
    assert page.evaluate("!card._directoryScope.quick.custom && !writes.length")
    panel.get_by_role("button", name="Cancel", exact=True).click()
    assert page.evaluate("!card._directoryScope.quick.custom && !writes.length")
    move.click()
    panel.get_by_role("button", name="Save", exact=True).click()
    assert page.evaluate("writes.map(r=>r.keys)") == [["kitchen", "first", "second"]]
    assert page.evaluate("card._directoryScope.quick.custom")


def test_narrow_quick_contacts_keep_the_number_readable_above_the_actions(card_page):
    page = card_page
    page.set_viewport_size({"width": 320, "height": 800})
    install_quick_contacts(page, custom=True)
    page.evaluate("""() => {
      card.style.width='304px';
      quick.items[0].name='Amina Saleh';
      quick.items[0].label='+12025550112';
      quick.revision='renamed';
      watchers[0].notify({revision:quick.revision});
    }""")
    page.locator('button[aria-controls="voip-settings-panel"]').click()
    panel = page.locator(".quick-contacts")
    panel.locator("summary").click()
    item = panel.locator("li").filter(has_text="Amina Saleh")
    geometry = item.evaluate("""row => {
      const label=row.querySelector('span');
      const buttons=[...row.querySelectorAll('button')].map(button=>button.getBoundingClientRect());
      const span=document.createRange();
      span.setStart(label.firstChild,label.textContent.indexOf('+'));
      span.setEnd(label.firstChild,label.textContent.length);
      return {width:row.clientWidth, overflow:row.scrollWidth-row.clientWidth,
        numberLines:span.getClientRects().length, below:buttons.every(r=>r.top>=label.getBoundingClientRect().bottom),
        touch:buttons.every(r=>r.width>=44 && r.height>=44)};
    }""")
    assert 0 < geometry["width"] < 300 and geometry["overflow"] <= 1
    assert geometry["below"] and geometry["touch"] and geometry["numberLines"] == 1
    item.get_by_role("button", name="Move down · Amina Saleh · +12025550112").click()
    assert panel.evaluate("el=>el.scrollWidth <= el.clientWidth + 1")
    assert page.evaluate("writes") == []


def test_dashboard_account_grid_retains_live_phone_and_reacts_to_other_clients(dashboard_page):
    from playwright.sync_api import expect

    page = dashboard_page
    install_quick_contacts(page, dashboard=True, custom=True)
    expect(page.locator(".section:visible")).to_have_count(1)
    expect(page.locator(".tile-name")).to_have_text(["Alex", "Kitchen", "Alex", "Phonebook"])
    expect(page.locator(".tile-extension").first).to_have_text("222")
    expect(page.locator("#dashboard-contacts-heading")).to_have_text("Favorites (3)")
    description = page.locator("#dashboard-contacts-heading + .section-description")
    expect(description).to_have_text("All phones on this SIP account share these favorites.")
    expect(page.locator(".tile-dial")).to_have_count(0)
    page.locator(".tile-main").first.click()
    assert page.evaluate("calls") == [["studio", "222"]]
    kitchen = page.locator('[data-key="endpoint:kitchen"]')
    expect(kitchen).to_contain_text("Front Door")
    kitchen.locator(".pickup").click()
    assert page.evaluate("host.actions.at(-1)") == ["pickup","studio-device","kitchen-device","door-call",7]
    page.evaluate("setList(['kitchen','second'])")
    expect(page.locator(".tile-name")).to_have_text(["Kitchen", "Alex", "Phonebook"])
    page.evaluate("setList([])")
    expect(page.locator(".tile-name")).to_have_text(["Phonebook"])
    # A list nobody has changed looks the same: one section, in the account's order.
    page.evaluate("setList(['kitchen'],false)")
    expect(page.locator(".section:visible")).to_have_count(1)
    expect(page.locator(".tile-name")).to_have_text(["Kitchen", "Phonebook"])
    assert page.evaluate("watchers.length") == 1
    page.evaluate("card.remove()")
    assert page.evaluate("watchers.filter(s=>s.active).length") == 0


def test_stale_quick_edit_reloads_instead_of_overwriting_another_client(card_page):
    from playwright.sync_api import expect

    page = card_page
    install_quick_contacts(page, custom=True)
    page.locator('button[aria-controls="voip-settings-panel"]').click()
    panel = page.locator(".quick-contacts")
    panel.locator("summary").click()
    page.evaluate("""() => {
      quick={...quick, revision:'newer',items:quick.items.slice(1)};
      window.failSave='phonebook_changed';
    }""")
    panel.get_by_role("button", name="Remove from favorites · Alex · 111").click()
    expect(panel.get_by_role("alert")).to_have_text("Contacts changed. Refresh and retry.")
    expect(panel.locator("li span")).to_have_text(["Kitchen · 102", "Alex · 111"])
    page.evaluate("window.failSave='unauthorized'")
    panel.get_by_role("button", name="Remove from favorites · Alex · 111").click()
    expect(panel).to_be_hidden()
    assert page.evaluate("watchers.filter(s=>s.active).length") == 0
    assert page.evaluate("calls") == []


def test_sip_quick_selection_never_changes_target_during_a_delayed_call(card_page):
    page = card_page
    install_quick_contacts(page, custom=True)
    menu = page.locator(".destination-select")
    menu.select_option(label="Alex · 111")
    page.evaluate("""() => {
      card._getDeviceInfo=()=>new Promise(resolve=>window.finish=()=>resolve(card._activeDeviceInfo));
      card._els.callBtn.click();
      setList(['second','kitchen']);
    }""")
    page.wait_for_function("card._ordered.length===2")
    page.evaluate("finish()")
    page.wait_for_function("!card._starting")
    assert page.evaluate("calls") == []
    assert menu.input_value() == ""
    assert page.evaluate("card._els.callBtn.disabled")
    assert "Alex · 111" not in menu.inner_text()


def test_quick_revoke_during_watch_refresh_discards_the_late_result(dashboard_page):
    page = dashboard_page
    install_quick_contacts(page, dashboard=True, custom=True)
    page.evaluate("""() => {
      const read=hass.callWS;
      hass.callWS=request=>new Promise(resolve=>window.finish=()=>resolve(read(request)));
      setList(['second']);
      host.pushOwner({...card._ownerSnapshot,can_control:false,revision:6,sequence:6});
    }""")
    assert page.evaluate("!watchers[0].active")
    page.evaluate("finish()")
    assert page.evaluate("!card._directoryScope && !card._ordered")
    assert "Alex" not in page.locator(".tile-name").all_text_contents()


def install_group_favorites(page, dashboard):
    install_quick_contacts(page, dashboard=dashboard, custom=True)
    page.evaluate("""() => {
      const queueId="queue:0123456789abcdef0123456789abcdef";
      const entries=[
        {id:queueId,name:"Coda casa",metadata:{directory_destination:true,
          endpoint_id:"service:"+queueId,endpoint_kind:"service",virtual_endpoint:"queue"}},
        {id:"RG Casa",name:"RG Casa",metadata:{directory_destination:true,
          endpoint_id:"group:ring:0123456789abcdef0123456789abcdef",endpoint_kind:"group"}},
      ];
      installBook('A', entries);
      quick={custom:true,revision:'groups',items:entries.map((row,i)=>({
        id:row.id,name:row.name,kind:i?'ring_group':'queue',key:'favorite'+i,
        extension:'',number:'',label:''}))};
      watchers[0].notify({revision:quick.revision});
    }""")
    page.wait_for_function("card._ordered?.[0]?.name==='Coda casa'")


def test_group_favorites_hide_internal_ids_in_dashboard_and_preserve_dial_target(dashboard_page):
    from playwright.sync_api import expect

    page = dashboard_page
    install_group_favorites(page, True)
    tiles = page.locator(".tile-main")
    expect(tiles.first).to_have_text("Coda casa", use_inner_text=True)
    expect(tiles.nth(1)).to_have_text("RG Casa", use_inner_text=True)
    assert "queue:" not in tiles.first.get_attribute("aria-label")
    tiles.first.click()
    assert page.evaluate("calls") == [["studio", "Coda casa"]]


def test_group_favorites_hide_internal_ids_in_card_and_settings(card_page):
    from playwright.sync_api import expect

    page = card_page
    install_group_favorites(page, False)
    menu = page.locator(".destination-select")
    expect(menu.locator("option")).to_have_text(["Choose a contact", "Coda casa", "RG Casa", "Phonebook…"])
    settings = page.locator('button[aria-controls="voip-settings-panel"]')
    settings.click()
    panel = page.locator(".quick-contacts")
    panel.locator("summary").click()
    expect(panel.locator("li span")).to_have_text(["Coda casa", "RG Casa"])
    assert "queue:" not in panel.inner_text()
    settings.click()
    menu.select_option(label="RG Casa")
    page.evaluate("card._els.callBtn.click()")
    page.wait_for_function("calls.length===1 && !card._starting")
    assert page.evaluate("calls") == ["RG Casa"]


@pytest.mark.parametrize("dashboard", [False, True])
def test_linked_phonebook_routes_keep_their_own_dial_target_and_star(request, dashboard):
    page = request.getfixturevalue("dashboard_page" if dashboard else "card_page")
    install_quick_contacts(page, dashboard=dashboard)
    page.evaluate("""dashboard => {
      const client=dashboard?hass:card._hass;
      const send=client.callWS;
      client.callWS=async request=>{
        const reply=await send(request);
        if (!request.type.endsWith('/search')) return reply;
        const [person,account]=reply.items;
        person.metadata.linked_accounts=[account];
        person.metadata.number_labels={"111":"cell","222":"work"};
        return {total:1,items:[person]};
      };
    }""", dashboard)
    if dashboard:
        page.locator(".directory-tile button").click()
    else:
        page.locator(".destination-select").select_option(label="Phonebook…")
    page.locator(".directory-person").filter(has_text="Alex").click()
    assert page.locator(".directory-person").count() == 1
    options = page.locator(".directory-number")
    assert options.all_text_contents() == ["Kitchen (102)", "Mobile · 111", "Work · 222"]
    stars = page.locator(".directory-numbers .directory-star")
    assert stars.first.get_attribute("aria-pressed") == "true"
    assert stars.last.get_attribute("aria-pressed") == "false"
    assert page.evaluate("calls") == []
    options.first.click()
    if not dashboard:
        page.evaluate("card._els.callBtn.click()")
    page.wait_for_function("calls.length===1")
    assert page.evaluate("calls") == ([["studio", "kitchen"]] if dashboard else ["kitchen"])


def test_dashboard_second_account_without_extension_and_single_remaining_route(dashboard_page):
    page = dashboard_page
    install_quick_contacts(page, dashboard=True)
    page.evaluate("""() => {
      const first={id:"kitchen", name:"Kitchen", extension:"102",
        metadata:{endpoint_kind:"sip_account", username:"kitchen", endpoint_id:"kitchen"}};
      const next={id:"lab", name:"Study",
        metadata:{endpoint_kind:"sip_account", username:"lab", endpoint_id:"lab"}};
      const person={id:"alex", name:"Alex", number:"111", metadata:{contact_source:"manual"}};
      const send=hass.callWS;
      hass.callWS=async request=>{
        if (!request.type.endsWith("/search")) return send(request);
        const row=window.hiddenNumbers ? {...next, metadata:{contact_source:"internal"}} :
          {...person, metadata:{...person.metadata, linked_accounts:[first,next]}};
        return {total:1,items:[row]};
      };
      window.changeAudience=()=>{
        window.hiddenNumbers=true;
        installBook("A",[next]);
      };
      installBook("A",[person,first,next]);
    }""")
    page.locator(".directory-tile button").click()
    page.locator(".directory-person").filter(has_text="Alex").click()
    options = page.locator(".directory-number")
    assert options.all_text_contents() == ["Kitchen (102)", "Study", "111"]
    options.nth(1).click()
    assert page.evaluate("calls") == [["studio", "lab"]]
    page.evaluate("changeAudience()")
    page.locator(".directory-tile button").click()
    page.locator(".directory-person").filter(has_text="Study").click()
    assert page.evaluate("calls") == [["studio", "lab"], ["studio", "lab"]]


@pytest.mark.parametrize("source", ["manual", "imported"])
def test_standalone_phonebook_groups_public_rows_and_searches_both_routes(phonebook, source):
    page = phonebook
    page.evaluate("""async (source) => {
      hass.states["sensor.team"]=sensor([
        {id:"alex",name:"Alex",number:"111",metadata:{contact_source:source}},
        {id:"lab",name:"Office",extension:"418",
          metadata:{endpoint_kind:"sip_account",username:"lab",linked_contact_id:"alex"}}
      ]);
      await mount({entity:"sensor.team"});
    }""", source)
    for term in ("", "418", "lab", "111"):
        page.get_by_role("searchbox").fill(term)
        assert page.get_by_role("listitem").count() == 1
        assert page.locator(".contact-name").inner_text() == "Alex"
        assert "Office (418)" in page.get_by_role("listitem").inner_text()
        assert page.locator(".details a").get_attribute("href") == "tel:111"


def test_standalone_labels_and_shared_sip_lines_without_a_contact_row(phonebook):
    page = phonebook
    page.evaluate("""async () => {
      const first={id:"lab",name:"Study",metadata:{endpoint_kind:"sip_account",username:"lab"}};
      const next={id:"office",name:"Desk",extension:"418",
        metadata:{endpoint_kind:"sip_account",username:"office",linked_account_id:"lab"}};
      const person={id:"alex",name:"Alex",number:"+1 202 555 0111",metadata:{contact_source:"manual",
        contact_numbers:["+1 202 555 0111","222"],number_labels:{"+12025550111":"cell","222":"work"}}};
      hass.states["sensor.team"]=sensor([first,next,person]);
      await mount({entity:"sensor.team"});
    }""")
    assert page.get_by_role("listitem").count() == 2
    alex = page.get_by_role("listitem").filter(has_text="Alex")
    assert "Mobile" in alex.inner_text() and "Work" in alex.inner_text()
    assert alex.get_by_role("link").evaluate_all("els=>els.map(e=>e.getAttribute('href'))") == [
        "tel:+12025550111", "tel:222"]
    page.get_by_role("searchbox").fill("418")
    assert page.get_by_role("listitem").count() == 1
    assert page.locator(".contact-name").inner_text() == "Study"
    assert "Desk (418)" in page.locator(".details").inner_text()
    assert "lab" in page.locator(".details").inner_text()
    assert not page.get_by_role("link").count()


@pytest.mark.parametrize("dashboard", [False, True])
def test_linked_sip_lines_without_public_numbers_use_distinct_logins(request, dashboard):
    page = request.getfixturevalue("dashboard_page" if dashboard else "card_page")
    install_quick_contacts(page, dashboard=dashboard)
    page.evaluate("""dashboard => {
      const first={id:"kitchen", name:"Kitchen", extension:"102",
        metadata:{endpoint_kind:"sip_account", username:"kitchen", endpoint_id:"kitchen"}};
      const next={id:"lab", name:"Study",
        metadata:{endpoint_kind:"sip_account", username:"lab", endpoint_id:"lab", linked_account_id:"kitchen"}};
      const client=dashboard?hass:card._hass;
      const send=client.callWS;
      client.callWS=async request=>{
        if (!request.type.endsWith("/search")) return send(request);
        return {total:1,items:[{...first,metadata:{contact_source:"internal",linked_accounts:[
          {id:"lab",extension:"",quick_choices:[{key:"second"}]}]},quick_choices:[{key:"first"}]}]};
      };
      installBook("A",[first,next]);
    }""", dashboard)
    if dashboard:
        page.locator(".directory-tile button").click()
    else:
        page.locator(".destination-select").select_option(label="Phonebook…")
    page.locator(".directory-person").filter(has_text="Kitchen").click()
    assert page.locator(".directory-person").count() == 1
    options = page.locator(".directory-number")
    assert options.all_text_contents() == ["Kitchen (102)", "Study"]
    assert page.locator(".directory-numbers .directory-star").count() == 2
    options.last.click()
    if not dashboard:
        page.evaluate("card._els.callBtn.click()")
    page.wait_for_function("calls.length===1")
    assert page.evaluate("calls") == ([["studio", "lab"]] if dashboard else ["lab"])


@pytest.mark.parametrize("dashboard", [False, True])
def test_phone_shows_its_extension_and_dials_its_username(request, dashboard):
    page = request.getfixturevalue("dashboard_page" if dashboard else "card_page")
    install_quick_contacts(page, dashboard=dashboard)
    page.evaluate("""dashboard => {
      const phone=(id,name,extension)=>({id, name, extension,
        metadata:{endpoint_kind:"sip_account", username:id, endpoint_id:id}});
      const rows=[phone("emma","Emma","103"), phone("attic","Attic","")];
      const client=dashboard?hass:card._hass;
      const send=client.callWS;
      client.callWS=async request=>{
        if (!request.type.endsWith("/search")) return send(request);
        return {total:2,items:rows.map(row=>({...row,metadata:{contact_source:"internal"}}))};
      };
      installBook("A",rows);
    }""", dashboard)
    if dashboard:
        page.locator(".directory-tile button").click()
    else:
        page.locator(".destination-select").select_option(label="Phonebook…")
    rows = page.locator(".directory-person small")
    rows.first.wait_for()
    assert rows.all_text_contents() == ["103", "attic"]
    page.locator(".directory-person").filter(has_text="Emma").click()
    if not dashboard:
        assert page.locator(".destination-select option:checked").text_content() == "Emma · 103"
        page.evaluate("card._els.callBtn.click()")
    page.wait_for_function("calls.length===1")
    assert page.evaluate("calls") == ([["studio", "emma"]] if dashboard else ["emma"])


@pytest.mark.parametrize("touch", [False, True])
def test_dashboard_linked_favorite_tap_or_hold(dashboard_page, touch):
    from playwright.sync_api import expect

    page = dashboard_page
    install_quick_contacts(page, dashboard=True)
    page.evaluate("""personal => {
      const first={id:"kitchen", name:"Kitchen", extension:"102",
        metadata:{endpoint_kind:"sip_account", username:"kitchen", endpoint_id:"kitchen",linked_contact_id:"alex"}};
      const person={id:"alex", name:"Kitchen", number:"111",
        metadata:{contact_source:"manual",contact_numbers:["111","222"],number_labels:{"111":"cell"}}};
      const kitchen=fixture.phones.find(p=>p.endpoint_id==="kitchen");
      host.push({kind:"delta",revision:2,phones:[{...kitchen,state:"idle",calls:[]}]});
      if (personal) {
        delete first.metadata.linked_contact_id;
        const send=hass.callWS;
        hass.callWS=async request => request.type.endsWith("/for_account")
          ? {account_directory:"B", contacts:[person], links:{kitchen:"alex"}, quick:structuredClone(quick)}
          : send(request);
      }
      quick={...quick,custom:false,linked:true,revision:"linked"};
      if (personal) installBook("B",[first]);
      else {
        installBook("A",[person,first]);
        watchers[0].notify({revision:quick.revision});
      }
    }""", touch)
    page.wait_for_function("card._ordered?.[0]?.id==='kitchen'")
    tile = page.locator(".tile[data-key] .tile-main")
    expect(tile).to_have_count(1)
    expect(tile.locator(".tile-dial")).to_have_count(0)
    tile.click()
    assert page.evaluate("calls") == [["studio", "kitchen"]]
    box = tile.bounding_box()
    x, y = box["x"] + box["width"]/2, box["y"] + box["height"]/2
    if touch:
        cdp = page.context.new_cdp_session(page)
        cdp.send("Input.dispatchTouchEvent", {"type":"touchStart", "touchPoints":[{"x":x, "y":y}]})
    else:
        page.mouse.move(x, y)
        page.mouse.down()
    options = page.locator(".directory-number")
    expect(options).to_have_text(["Kitchen (102)", "Mobile · 111", "222"])
    if touch:
        cdp.send("Input.dispatchTouchEvent", {"type":"touchEnd", "touchPoints":[]})
    else:
        page.mouse.up()
    assert page.evaluate("calls") == [["studio", "kitchen"]]
    options.last.click()
    assert page.evaluate("calls") == [["studio", "kitchen"], ["studio", "222"]]


def test_dashboard_hold_offers_deposit_only_while_mailbox_enabled(dashboard_page):
    from playwright.sync_api import expect

    page = dashboard_page
    install_quick_contacts(page, dashboard=True, custom=True)
    page.evaluate("""() => {
      const kitchen=fixture.phones.find(p=>p.endpoint_id==="kitchen");
      window.mailbox=(enabled,revision)=>host.push({kind:"delta",revision,
        phones:[{...kitchen,state:"idle",calls:[],mailbox:{enabled,new:0,old:0}}]});
      mailbox(true,2);
    }""")
    tile = page.locator('[data-key="endpoint:kitchen"] .tile-main')
    options = page.locator(".directory-number")
    tile.click(delay=650)
    expect(options).to_have_count(2)
    expect(options.last).to_have_text("Leave a message")
    assert page.evaluate("calls") == []
    page.evaluate("mailbox(false,3)")
    options.last.click()
    assert page.evaluate("calls") == []
    page.evaluate("mailbox(true,4)")
    tile.click(delay=650)
    options.last.click()
    assert page.evaluate("calls") == [["studio", "voicemail.kitchen"]]
