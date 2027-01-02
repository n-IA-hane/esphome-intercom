"""Real browser controls preserve keyboard focus and identify mailbox messages."""

from pathlib import Path
import re
import shutil

import pytest


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "custom_components/voip_stack/frontend"
pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


@pytest.fixture
def card_page():
    playwright = pytest.importorskip("playwright.sync_api")
    if not shutil.which("chromium"):
        pytest.skip("Chromium is unavailable")
    with playwright.sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        page = browser.new_page(viewport={"width": 360, "height": 800}, timezone_id="UTC")

        def serve(route):
            name = route.request.url.split("/")[-1].split("?")[0]
            path = FRONTEND / name
            route.fulfill(
                content_type="text/javascript" if path.is_file() else "text/html",
                body=path.read_text() if path.is_file() else "<!doctype html><html><body></body></html>",
            )

        page.route("http://card.test/**", serve)
        page.route("http://cold.test/**", serve)
        page.goto("http://card.test/")
        page.evaluate("""async () => {
          await import('/voip-stack-card.js');
          const card=window.card=document.createElement('voip-stack-card');
          card.style.cssText='display:block;width:340px';
          card.config={mode:'sip_account',device_id:'desk-device',name:'Ingresso'};
          card._activeDeviceInfo={device_id:'desk-device',endpoint_id:'desk',name:'Ingresso'};
          card._accountSnapshot={state:'idle',enabled:true,call_id:'',device_id:'desk-device',endpoint_id:'desk',can_control:true};
          card._voipStateEntityId='sensor.desk_state';
          card._destinationEntityId='sensor.desk_destination';
          card._hass={language:'it',user:{is_admin:true},config:{location_name:'Casa'},states:{
            'sensor.desk_state':{state:'idle'},'sensor.desk_destination':{state:'Cucina'}}};
          document.body.append(card);
          let stateHostConfigured=false;
          window.queryCardState=async snapshot=>{
            const {voipStackEngine:engine}=await import('/voip-stack-engine.js?v=dev');
            const previousSend=card._hass.callWS;
            card._hass.callWS=async request=>{
              if(request.type==='voip_stack/account_state')return {...snapshot};
              if(previousSend)return previousSend(request);
              throw Error('Unexpected request '+request.type);
            };
            if(!stateHostConfigured){
              engine.configure(card._hass);
              stateHostConfigured=true;
            }
            // This layout fixture controls the HA query and media presentation
            // boundaries. The production reducer still admits every Call fact;
            // inspecting it does not start a separate microphone/socket flow.
            const accepted=await engine.readAccountState({endpoint_id:snapshot.endpoint_id,
              device_id:snapshot.device_id},{forMedia:true});
            if(!accepted||!card._applyAccountSnapshot(accepted)){
              throw Error('The runtime did not admit the supplied server state');
            }
            card._accountStateLoaded=true;
            card._render();
            return accepted;
          };
        }""")
        try:
            yield page
        finally:
            browser.close()


def test_browser_audio_codec_in_options_does_not_change_account_or_esp(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("()=>{window.calls=[];card._hass.callService=(...args)=>calls.push(args);}")
    page.get_by_role("button", name="Opzioni", exact=True).click()
    codec = page.get_by_role("combobox", name="Codec audio", exact=True)
    expect(codec).to_have_value("pcm")
    expect(codec.locator("option")).to_have_text(["PCM 48 kHz", "Opus 48 kHz"])
    codec.select_option("opus")
    assert page.evaluate("calls") == []
    assert page.evaluate("JSON.parse(localStorage.voip_stack_media_devices_v1).audio_codec") == "opus"
    assert page.evaluate("!('audio_codec' in card.config)")
    page.evaluate("card.config={mode:'esp_mirror',device_id:'other'};card._render()")
    expect(codec).not_to_be_visible()


def test_italian_card_commands_match_dashboard_labels(card_page):
    from playwright.sync_api import expect

    page = card_page
    expect(page.get_by_role("button", name="Chiama", exact=True)).to_be_visible()
    assert page.locator("voip-stack-card").evaluate("el => el.shadowRoot.querySelectorAll('.video-call').length") == 0
    expect(page.get_by_role("button", name="Opzioni", exact=True)).to_be_visible()
    shared = page.evaluate("""async () => {
      await import('/voip-stack-dashboard-card.js?v=dev');
      const {voipStackTranslate}=await import('/voip-stack-i18n.js');
      const dashboard=document.createElement('voip-stack-dashboard-card');
      const editor=document.createElement('voip-stack-dashboard-card-editor');
      dashboard._hass=editor._hass=card._hass;
      return ['Call','Answer','Decline','Hang up','via'].map(label=>[
        voipStackTranslate(card._hass,label),dashboard._t(label),editor._t(label)]);
    }""")
    assert shared == [[label] * 3 for label in ("Chiama", "Rispondi", "Rifiuta", "Riaggancia", "tramite")]
    page.evaluate("""() => {
      card._accountSnapshot={...card._accountSnapshot,state:'ringing',call_id:'offer',caller:'Portone'};
      card._render();
    }""")
    expect(page.get_by_role("button", name="Rispondi", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Rifiuta", exact=True)).to_be_visible()
    page.evaluate("""() => {
      card._accountSnapshot={...card._accountSnapshot,state:'in_call'};
      card._render();
    }""")
    expect(page.get_by_role("button", name="Riaggancia chiamata", exact=True)).to_be_visible()


@pytest.mark.parametrize("detail", ["version", "labels"])
def test_audio_call_details_keep_accessible_icons_and_version_in_options(card_page, detail, tmp_path):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""() => {
      document.body.style.cssText='margin:12px;background:#142234;font-family:Arial';
      document.documentElement.style.cssText='--primary-text-color:#eef3fa;--secondary-text-color:#acb8ca;--ha-card-background:rgba(20,31,44,.6);--divider-color:rgba(190,210,230,.22)';
      card._accountStateLoaded=true;
      card._accountSnapshot={...card._accountSnapshot,state:'in_call',call_id:'audio-details',
        peer_name:'Cucina',connected_at:Date.now()/1000-12};card._render();
    }""")
    page.locator("voip-stack-card").screenshot(path=str(tmp_path / "audio-details.png"))
    expect(page.get_by_role("status")).to_contain_text("Cucina")
    expect(page.locator(".audio-call-summary")).to_have_text(re.compile(r"^\d+:\d{2}$"))
    expect(page.locator(".audio-call-summary .call-duration")).to_be_visible()
    if detail == "version":
        expect(page.locator(".version")).not_to_be_visible()
        page.get_by_role("button", name="Opzioni", exact=True).click()
        expect(page.locator(".version")).to_be_visible()
    else:
        expect(page.get_by_role("button", name="Tastierino", exact=True).locator(".settings-label")).to_be_hidden()
        expect(page.get_by_role("button", name="Opzioni", exact=True).locator(".settings-label")).to_be_hidden()
    page.evaluate("""() => {
      card.config.mode='esp_mirror';card._hass.states['sensor.desk_state'].state='in_call';
      card._mirroredCallId='physical-call';card._render();
    }""")
    expect(page.locator(".microphone-control")).not_to_be_visible()
    page.locator("voip-stack-card").screenshot(path=str(tmp_path / "mirror-details.png"))
    page.evaluate("card._hass.states['sensor.desk_state'].state='unavailable';card._render()")
    expect(page.locator(".audio-call-summary")).not_to_be_visible()


@pytest.mark.parametrize(("phase", "identity", "expected"), [
    ("calling", "Answer", "Chiamata a Answer..."),
    ("in_call", "Reception@Hotel", "In chiamata con Reception@Hotel"),
    ("ended", "*42 $& {name}", "Chiamata con *42 $& {name} terminata."),
])
def test_italian_call_messages_preserve_literal_counterparty_names(card_page, phase, identity, expected):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""({phase,identity}) => {
      card._accountStateLoaded=true;
      card._accountSnapshot={...card._accountSnapshot,state:phase==='ended'?'idle':phase,
        call_id:'literal-name',direction:'outgoing',peer_name:identity,callee:identity};
      if(phase==='ended')card._captureEndReason('terminal','remote_hangup','remote',identity);
      card._render();
    }""", {"phase": phase, "identity": identity})
    expect(page.get_by_role("status")).to_have_text(expected)
    if phase == "in_call":
        expect(page.locator(".audio-call-summary")).to_be_hidden()


@pytest.mark.parametrize("identity,expected", [("", "Sconosciuto"), ("Unknown", "Unknown")])
def test_italian_card_localizes_only_the_missing_caller(card_page, identity, expected):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""identity => {
      card._accountStateLoaded=true;
      card._accountSnapshot={...card._accountSnapshot,state:'ringing',call_id:'incoming',
        direction:'incoming',caller:identity,peer_name:identity};
      card._render();
    }""", identity)
    expect(page.get_by_role("status")).to_have_text(f"In arrivo: {expected}")
    page.evaluate("""() => {
      card._accountSnapshot={...card._accountSnapshot,state:'in_call'};
      card._syncNativeCameraCard=()=>true;
      card._render();
    }""")
    assert page.evaluate("card._els.hangupPeer.textContent") == expected


@pytest.mark.parametrize("mode", ["sip_account", "esp_mirror", "ha_transfer"])
def test_keypad_activation_retains_button_focus_and_tab_order(card_page, mode):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""mode => {
      card.config.mode=mode==='esp_mirror' ? mode : 'sip_account';
      card._startCallService='call';
      if(mode==='ha_transfer') {
        card._accountSnapshot={...card._accountSnapshot,state:'in_call',call_id:'transfer-call'};
        card._transferDraft={callId:'transfer-call',keypad:false,manual:''};
      }
      card._render();
    }""", mode)
    page.get_by_role("button", name="Tastierino", exact=True).click()
    number = page.get_by_role("textbox", name="Numero, nome o URI SIP")
    expect(number).to_be_focused()
    digit = page.get_by_role("button", name="2", exact=True)
    digit.focus()
    digit.press("Space")
    expect(digit).to_be_focused()
    expect(page.get_by_role("textbox", name="Numero, nome o URI SIP")).to_have_value("2")
    page.keyboard.press("Tab")
    following = page.get_by_role("button", name="3", exact=True)
    expect(following).to_be_focused()
    following.press("Enter")
    expect(following).to_be_focused()
    expect(page.get_by_role("textbox", name="Numero, nome o URI SIP")).to_have_value("23")
    page.get_by_role("button", name="4", exact=True).click()
    assert page.evaluate("card.shadowRoot.activeElement !== card._els.keypadInput")
    number.fill("sip:cucina@example.test")
    assert page.evaluate("card._manualTarget()") == "sip:cucina@example.test"


def test_mailbox_disable_requires_confirmation_before_deleting_messages(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async () => {
      window.sent=[];
      const phone={...card._accountSnapshot,name:"Ingresso",voicemail:{available:true,enabled:true,total:2}};
      card._hass.callService=async(domain,service,data)=>{
        sent.push([domain,service,data]);
        phone.voicemail={...phone.voicemail,enabled:data.enabled};
      };
      card._loadAccountState=async()=>queryCardState(phone);
      card._settingsOpen=true;
      await queryCardState(phone);
    }""")
    box = page.get_by_role("checkbox", name="Abilita la segreteria")
    box.click()
    dialog = page.get_by_role("dialog", name="Conferma")
    expect(dialog).to_contain_text(re.compile("Ingresso.*messaggi.*impostazioni.*PIN"))
    dialog.get_by_role("button", name="Annulla").click()
    expect(box).to_be_checked()
    assert page.evaluate("sent") == []
    box.click()
    dialog.get_by_role("button", name="Disattiva la segreteria").click()
    expect(box).not_to_be_checked()
    box.click()
    expect(box).to_be_checked()
    assert page.evaluate("sent") == [
        ["voip_stack", "set_voicemail_settings", {"device_id": "desk-device", "enabled": enabled}]
        for enabled in (False, True)
    ]


def test_mailbox_actions_identify_caller_and_localized_date(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""() => {
      card._accountSnapshot.voicemail={enabled:true,total:2};
      card._mailboxMessages=[
        {id:'first',caller:'Portone',created_at:1704110400,read:false},
        {id:'second',caller:'Portone',created_at:1704196800,read:true}];
      card._mailboxOpen=true;card._mailboxOffset=2;card._mailboxTotal=2;
      card._renderMailbox();card._render();
    }""")
    # Intl locale data may pad the day/month; retain independent fixed dates.
    for day in [1, 2]:
        date = rf"0?{day}\/0?1\/2024, 12:00:00"
        for action in ["Ascolta", "Segreteria"]:
            name = re.compile(rf"^{action}: Portone, {date}$")
            expect(page.get_by_role("button", name=name)).to_be_visible()


@pytest.mark.parametrize("field,label", [
    ("queues", "Code"), ("ring_group", "Gruppo di squillo"), ("paging_groups", "Gruppi annunci"),
    ("conference_group", "Gruppo conferenza"),
])
def test_group_membership_choices_toggle_without_modifiers_and_use_confirmed_state(card_page, field, label):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async field => {
      window.saves=[];window.errors=[];window.failNext=false;
      window.confirmed={...card._accountSnapshot,endpoint_id:'desk',device_id:'desk-device',
        queues:[],groups:{ring_group:'',conference_group:''},paging_groups:[]};
      card._rosterEntries=[
        {id:'queue:first',name:'First',metadata:{virtual_endpoint:'queue'}},
        {id:'queue:second',name:'Second',metadata:{virtual_endpoint:'queue'}},
        {id:'ring:first',name:'First',metadata:{group_type:'ring'}},
        {id:'ring:second',name:'Second',metadata:{group_type:'ring'}},
        {id:'conference:first',name:'First',metadata:{group_type:'conference'}},
        {id:'conference:second',name:'Second',metadata:{group_type:'conference'}},
        {id:'paging:first',name:'First',metadata:{virtual_endpoint:'paging',paging_group_id:'first'}},
        {id:'paging:second',name:'Second, upstairs',enabled:false,
          metadata:{virtual_endpoint:'paging',paging_group_id:'second'}}];
      card._hass.services={voip_stack:{set_phone_memberships:{},set_phone_queues:{}}};
      card._hass.callService=async(domain,service,data)=>{
        saves.push({domain,service,data});
        if(failNext){failNext=false;throw Error('Rejected membership write');}
        const key=data.field||'queues';const values=data.value||data.queues;
        if(['ring_group','conference_group'].includes(key))
          confirmed={...confirmed,groups:{...confirmed.groups,[key]:values.join(', ')}};
        else confirmed={...confirmed,[key]:[...values]};
      };
      card._showError=message=>errors.push(message);
      card._loadAccountState=async()=>queryCardState(confirmed);
      await queryCardState(confirmed);
      const {voipStackEngine:engine}=await import('/voip-stack-engine.js?v=dev');
      engine._phoneStates.set('desk',{endpoint_id:'desk',device_id:'desk-device',paging_groups:['first']});
      engine._phoneStateRevision=1;engine._phoneStateFailed=false;
      card._render();
    }""", field)
    page.get_by_role("button", name="Opzioni", exact=True).click()
    groups = page.get_by_role("group", name=label, exact=True)
    expect(groups).to_be_visible(timeout=1500)
    summary = groups.locator("summary")
    summary.click()
    first = groups.get_by_role("checkbox", name="First", exact=True)
    second_name = "Second, upstairs" if field == "paging_groups" else "Second"
    second = groups.get_by_role("checkbox", name=second_name, exact=True)
    first.click()
    expect(first).to_be_checked()
    summary.click()
    summary.click()
    second.click()
    expect(first).to_be_checked()
    expect(second).to_be_checked()
    first.click()
    expect(first).not_to_be_checked()
    expect(second).to_be_checked()
    second.click()
    expect(first).not_to_be_checked()
    expect(second).not_to_be_checked()
    assert page.evaluate("saves.map(s=>s.data.value||s.data.queues)") == (
        [["first"], ["first", "second"], ["second"], []] if field == "paging_groups"
        else [["First"], ["First", "Second"], ["Second"], []])
    assert page.get_by_role("button", name="Rimuovi da tutti i gruppi annunci", exact=True).count() == 0
    page.evaluate("window.failNext=true")
    first.click()
    expect(first).not_to_be_checked()
    assert page.evaluate("errors") == ["Rejected membership write"]
    first.focus()
    first.press("Space")
    expect(groups).to_have_attribute("aria-busy", "false")
    expect(first).to_be_checked()
    first.press("Space")
    expect(groups).to_have_attribute("aria-busy", "false")
    expect(first).not_to_be_checked()


def test_conference_picker_reopens_legacy_csv_and_preserves_ring_on_conference(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async () => {
      window.saves=[];
      window.confirmed={...card._accountSnapshot,
        groups:{ring_group:'RG Casa',conference_group:'CG Casa, CG Monitor',conference_ring:true}};
      card._rosterEntries=[
        {id:'conference:monitor',name:'CG Monitor',metadata:{group_type:'conference',group_id:'monitor'}},
        {id:'conference:casa',name:'CG Casa',metadata:{group_type:'conference',group_id:'casa'}},
        {id:'ring:casa',name:'RG Casa',metadata:{group_type:'ring'}}];
      card._hass.services={voip_stack:{set_phone_memberships:{}}};
      card._hass.callService=async(domain,service,data)=>{
        saves.push({domain,service,data});
        const names=data.value.map(value=>card._rosterEntries.find(entry=>entry.metadata.group_id===value)?.name||value);
        confirmed={...confirmed,groups:{...confirmed.groups,conference_group:names.join(', ')}};
      };
      card._loadAccountState=async()=>queryCardState(confirmed);
      await queryCardState(confirmed);
    }""")
    page.get_by_role("button", name="Opzioni", exact=True).click()
    groups = page.get_by_role("group", name="Gruppo conferenza", exact=True)
    expect(groups).to_be_visible(timeout=1500)
    groups.locator("summary").click()
    casa = groups.get_by_role("checkbox", name="CG Casa", exact=True)
    monitor = groups.get_by_role("checkbox", name="CG Monitor", exact=True)
    expect(casa).to_be_checked()
    expect(monitor).to_be_checked()
    expect(page.get_by_role("checkbox", name="Squilla per le conferenze", exact=True)).to_be_checked()
    assert groups.locator("input:not([type=checkbox])").count() == 0
    casa.click()
    expect(casa).not_to_be_checked()
    casa.click()
    expect(casa).to_be_checked()
    assert page.evaluate("confirmed.groups") == {
        "ring_group": "RG Casa", "conference_group": "CG Casa, CG Monitor", "conference_ring": True,
    }
    assert page.evaluate("saves.map(s=>s.data)") == [
        {"phone": "desk", "field": "conference_group", "value": ["monitor"]},
        {"phone": "desk", "field": "conference_group", "value": ["casa", "monitor"]},
    ]
    page.get_by_role("button", name="Opzioni", exact=True).click()
    page.get_by_role("button", name="Opzioni", exact=True).click()
    expect(casa).to_be_checked()
    expect(monitor).to_be_checked()
    assert page.locator("voip-stack-card input[list='sip-account-conference-group-options']").count() == 0


def test_conference_picker_esp_mirror_uses_the_same_confirmed_membership_service(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async () => {
      const {voipStackEngine:engine}=await import('/voip-stack-engine.js?v=dev');
      card.config.mode='esp_mirror';card._settingsOpen=true;
      card._rosterEntries=[
        {id:'conference:casa',name:'CG Casa',metadata:{group_type:'conference',group_id:'casa'}},
        {id:'conference:monitor',name:'CG Monitor',metadata:{group_type:'conference',group_id:'monitor'}}];
      window.saves=[];
      window.confirmed={endpoint_id:'esp:desk',device_id:'desk-device',
        groups:{conference_group:'CG Casa, CG Monitor'}};
      engine._phoneStates.set('esp:desk',confirmed);
      engine._phoneStateRevision=1;engine._phoneStateFailed=false;
      card._hass.services={voip_stack:{set_phone_memberships:{}}};
      card._hass.callService=async(domain,service,data)=>{
        saves.push({domain,service,data});
        const names=data.value.map(value=>card._rosterEntries.find(entry=>entry.metadata.group_id===value).name);
        confirmed={...confirmed,groups:{conference_group:names.join(', ')}};
        engine._phoneStates.set('esp:desk',confirmed);
      };
      card._render();
    }""")
    groups = page.get_by_role("group", name="Gruppo conferenza", exact=True)
    expect(groups).to_be_visible()
    groups.locator("summary").click()
    casa = groups.get_by_role("checkbox", name="CG Casa", exact=True)
    monitor = groups.get_by_role("checkbox", name="CG Monitor", exact=True)
    expect(casa).to_be_checked()
    expect(monitor).to_be_checked()
    casa.click()
    expect(casa).not_to_be_checked()
    expect(monitor).to_be_checked()
    monitor.click()
    expect(monitor).not_to_be_checked()
    assert page.evaluate("saves") == [
        {"domain": "voip_stack", "service": "set_phone_memberships",
         "data": {"phone": "desk-device", "field": "conference_group", "value": ["monitor"]}},
        {"domain": "voip_stack", "service": "set_phone_memberships",
         "data": {"phone": "desk-device", "field": "conference_group", "value": []}},
    ]
    assert page.evaluate("confirmed.groups.conference_group") == ""


def test_conference_ring_esp_mirror_uses_canonical_account_state_without_firmware_switch(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async () => {
      const {voipStackEngine:engine}=await import('/voip-stack-engine.js?v=dev');
      card.config.mode='esp_mirror';card._settingsOpen=true;
      window.saves=[];
      window.confirmed={endpoint_id:'esp:desk',device_id:'desk-device',
        conference_group:'CG Casa',conference_ring:false};
      engine._phoneStates.set('esp:desk',confirmed);
      engine._phoneStateRevision=1;engine._phoneStateFailed=false;
      card._rosterEntries=[{id:'conference:casa',name:'CG Casa',
        metadata:{group_type:'conference',group_id:'casa'}}];
      card._hass.services={voip_stack:{set_phone_memberships:{},set_account_settings:{}}};
      card._hass.callService=async(domain,service,data)=>{
        if(domain!=='voip_stack'||service!=='set_account_settings')throw Error('Firmware group write');
        saves.push({domain,service,data});
        confirmed={...confirmed,conference_ring:data.conference_ring};
        engine._phoneStates.set('esp:desk',confirmed);
      };
      card._render();
    }""")
    ring = page.get_by_role("checkbox", name="Squilla per le conferenze", exact=True)
    expect(ring).not_to_be_checked()
    expect(ring).to_be_enabled(timeout=1500)
    ring.click()
    expect(ring).to_be_checked()
    ring.click()
    expect(ring).not_to_be_checked()
    assert page.evaluate("saves") == [
        {"domain": "voip_stack", "service": "set_account_settings",
         "data": {"device_id": "desk-device", "conference_ring": True}},
        {"domain": "voip_stack", "service": "set_account_settings",
         "data": {"device_id": "desk-device", "conference_ring": False}},
    ]


@pytest.mark.parametrize("field,label,kind", [
    ("ring_group", "Gruppo di squillo", "ring"),
    ("queues", "Code", "queue"),
    ("paging_groups", "Gruppi annunci", "paging"),
    ("conference_group", "Gruppo conferenza", "conference"),
])
def test_phonebook_only_group_survives_another_membership_change(card_page, field, label, kind):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async ({field,kind}) => {
      window.saves=[];
      let confirmed={...card._accountSnapshot,groups:{[field]:'Support'},queues:['Support'],paging_groups:['support']};
      const contacts=['Support','Sales'].map((name,index)=>({
        id:kind+':'+name.toLowerCase(),name,extension:String(700+index),
        metadata:{directory_destination:true,quick_dial:!!index,
          ...(kind==='paging'?{virtual_endpoint:kind,paging_group_id:name.toLowerCase()}
            :kind==='queue'?{virtual_endpoint:kind}:{group_type:kind,group_id:name.toLowerCase()})}
      }));
      card._sharedEntityIds.phonebook='sensor.contacts';
      card._hass.states['sensor.contacts']={attributes:{roster_json:JSON.stringify({contacts})}};
      card._loadSharedRoster();
      card._hass.services={voip_stack:{set_phone_memberships:{},set_phone_queues:{}}};
      card._hass.callService=async(domain,service,data)=>{
        saves.push({domain,service,data});
        const values=data.value||data.queues;
        if(['ring_group','conference_group'].includes(field)) {
          const names=values.map(id=>contacts.find(row=>row.metadata.group_id===id).name);
          confirmed={...confirmed,groups:{[field]:names.join(', ')}};
        } else confirmed={...confirmed,[field]:[...values]};
      };
      card._loadAccountState=async()=>queryCardState(confirmed);
      await queryCardState(confirmed);
    }""", {"field":field, "kind":kind})
    menu = page.locator(".destination-select")
    assert menu.locator("option").all_text_contents() == ["Rubrica…", "Sales"]
    page.get_by_role("button", name="Opzioni", exact=True).click()
    groups = page.get_by_role("group", name=label, exact=True)
    groups.locator("summary").click()
    support = groups.get_by_role("checkbox", name="Support", exact=True)
    sales = groups.get_by_role("checkbox", name="Sales", exact=True)
    sales.check()
    both = ["Sales", "Support"] if field == "queues" else ["sales", "support"]
    assert page.evaluate("saves.map(s=>s.data.value||s.data.queues)") == [both]
    expect(support).to_be_checked()
    expect(sales).to_be_checked()
    support.uncheck()
    expect(support).not_to_be_checked()
    expect(sales).to_be_checked()
    assert page.evaluate("saves.map(s=>s.data.value||s.data.queues)") == [both, both[:1]]


def test_first_target_is_the_first_favorite_not_the_first_service(card_page):
    """A new browser must not aim its Call button at the gate while favorites load."""
    chosen = card_page.evaluate("""async () => {
      const snapshot=card._accountSnapshot, send=card._hass.callWS;
      const contacts=[{id:'gate',name:'Open Gate',extension:'201',metadata:{virtual_endpoint:'automation'}},
        {id:'raven',name:'Raven',extension:'102',metadata:{endpoint_id:'raven',endpoint_kind:'sip_account',availability:'available'}}];
      const quick={custom:true,revision:'1',items:[{key:'d2',id:'raven',kind:'sip_account',label:'102',endpoint_id:'raven'},
        {key:'d1',id:'gate',kind:'automation',label:'201'}]};
      card._hass.callWS=async request=>request.type==='voip_stack/phonebook/for_account'
        ? {account_directory:'A',contacts:[],quick} : send(request);
      card._accountSnapshot=null;
      card._sharedEntityIds.phonebook='sensor.contacts';
      card._hass.states['sensor.contacts']={attributes:{roster_json:JSON.stringify({account_directory:'A',contacts})}};
      card._loadSharedRoster();
      const early=card._accountDestination;
      card._accountSnapshot=snapshot;
      card._syncDirectory();
      for(let i=0;i<50&&!card._ordered;i++)await new Promise(resolve=>setTimeout(resolve,10));
      return [early,card._accountDestination,card._ordered?.map(row=>row.name)];
    }""")
    assert chosen == ["", "raven", ["Raven", "Open Gate"]]


def test_parked_call_says_where_it_waits_until_it_is_resumed(card_page):
    """Parking is not the end of the call: another phone still needs the slot."""
    page = card_page
    page.evaluate("""async () => {
      let sequence=10;
      window.call=async (state,reason='')=>{
        sequence+=1;
        await queryCardState({...card._accountSnapshot,state,call_id:'talk',generation:4,sequence,revision:sequence,
          direction:'incoming',caller:'Cucina',peer_name:'Cucina',terminal_reason:reason});
        return [card._els.statusText.textContent,card._els.statusReason.hidden?'':card._els.statusReason.textContent];
      };
      const send=card._hass.callWS;
      card._hass.callWS=async request=>request.service==='park'
        ? {response:{slot:'701',call_id:'talk',generation:4}} : send(request);
      await call('in_call');
    }""")
    page.evaluate("card._parkCall()")
    assert page.evaluate("call('idle','forwarded')") == ["Parcheggiata nello slot: 701", ""]
    page.evaluate("call('in_call')")
    assert page.evaluate("call('idle','forwarded')") == ["Chiamata con Cucina terminata.", "Motivo: Inoltrata"]


def test_incomplete_account_directory_cannot_replace_saved_memberships(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async () => {
      window.saves=[];
      card._hass.services={voip_stack:{set_phone_queues:{}}};
      card._hass.callService=async(...args)=>saves.push(args);
      await queryCardState({...card._accountSnapshot,queues:['Support']});
      const send=card._hass.callWS;
      card._hass.callWS=req=>req.type==='voip_stack/phonebook/for_account'
        ? new Promise(resolve=>{window.finish=()=>resolve({account_directory:'A',contacts:[
          {id:'queue:support',name:'Support',metadata:{virtual_endpoint:'queue',quick_dial:false}}]})})
        : send(req);
      card._sharedEntityIds.phonebook='sensor.contacts';
      card._hass.states['sensor.contacts']={attributes:{roster_json:JSON.stringify({account_directory:'A',
        contacts:[{id:'queue:sales',name:'Sales',metadata:{virtual_endpoint:'queue'}}]})}};
      card._loadSharedRoster();
      card._render();
    }""")
    page.get_by_role("button", name="Opzioni", exact=True).click()
    group = page.get_by_role("group", name="Code", exact=True)
    group.locator("summary").click()
    sales = group.get_by_role("checkbox", name="Sales", exact=True)
    support = group.get_by_role("checkbox", name="Support", exact=True)
    expect(sales).to_be_disabled(timeout=1200)
    expect(support).to_have_count(0)
    page.evaluate("finish()")
    expect(support).to_be_checked()
    expect(sales).to_be_enabled()
    page.evaluate("card._directoryScope.revoke()")
    expect(support).to_have_count(0)
    expect(sales).to_be_disabled()
    sales.evaluate("el=>el.click()")
    assert page.evaluate("saves") == []


@pytest.mark.parametrize("field,label,kind", [
    ("ring_group", "Gruppo di squillo", "ring"),
    ("queues", "Code", "queue"),
    ("paging_groups", "Gruppi annunci", "paging"),
    ("conference_group", "Gruppo conferenza", "conference"),
])
def test_membership_picker_does_not_invent_saved_groups_outside_catalog(card_page, field, label, kind):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async ({field,kind}) => {
      window.saves=[];
      const groups={ring_group:'Missing group',conference_group:'Missing group'};
      window.confirmed={...card._accountSnapshot,groups,queues:['Missing group'],paging_groups:['Missing group']};
      card._rosterEntries=[{id:'existing',name:'Existing group',
        metadata:{group_type:kind,virtual_endpoint:kind,paging_group_id:'existing'}}];
      card._hass.services={voip_stack:{set_phone_memberships:{},set_phone_queues:{}}};
      card._hass.callService=async(domain,service,data)=>{
        saves.push({domain,service,data});
        const values=data.value||data.queues;
        if(['ring_group','conference_group'].includes(field))
          confirmed={...confirmed,groups:{...confirmed.groups,[field]:values.join(', ')}};
        else confirmed={...confirmed,[field]:[...values]};
      };
      card._loadAccountState=async()=>queryCardState(confirmed);
      await queryCardState(confirmed);
    }""", {"field": field, "kind": kind})
    page.get_by_role("button", name="Opzioni", exact=True).click()
    groups = page.get_by_role("group", name=label, exact=True)
    expect(groups).to_be_visible(timeout=1500)
    groups.locator("summary").click()
    assert groups.locator("label").all_text_contents() == ["Existing group"]
    assert groups.locator("input:not([type=checkbox])").count() == 0
    assert page.evaluate("saves") == []
    groups.get_by_role("checkbox", name="Existing group", exact=True).click()
    expect(groups.get_by_role("checkbox", name="Existing group", exact=True)).to_be_checked()
    assert page.evaluate("saves.map(s=>[s.service,s.data.value||s.data.queues])") == [[
        "set_phone_queues" if field == "queues" else "set_phone_memberships",
        ["existing"] if field == "paging_groups" else ["Existing group"],
    ]]


def test_paging_clear_renders_confirmed_state_while_phone_monitor_lags(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async () => {
      window.confirmed={...card._accountSnapshot,endpoint_id:'desk',device_id:'desk-device',paging_groups:['first']};
      card._rosterEntries=[{id:'paging:first',name:'First',metadata:{virtual_endpoint:'paging',paging_group_id:'first'}}];
      card._hass.services={voip_stack:{set_phone_memberships:{}}};
      card._hass.callService=async(domain,service,data)=>{confirmed={...confirmed,paging_groups:[...data.value]};};
      card._loadAccountState=async()=>queryCardState(confirmed);
      await queryCardState(confirmed);
      const {voipStackEngine:engine}=await import('/voip-stack-engine.js?v=dev');
      engine._phoneStates.set('desk',{endpoint_id:'desk',device_id:'desk-device',paging_groups:['first']});
      engine._phoneStateRevision=1;engine._phoneStateFailed=false;card._render();
    }""")
    page.get_by_role("button", name="Opzioni", exact=True).click()
    if page.get_by_role("group", name="Gruppi annunci", exact=True).count():
        groups = page.get_by_role("group", name="Gruppi annunci", exact=True)
        groups.locator("summary").click()
        groups.get_by_role("checkbox", name="First", exact=True).click()
        expect(groups.get_by_role("checkbox", name="First", exact=True)).not_to_be_checked()
    else:
        page.get_by_role("button", name="Rimuovi da tutti i gruppi annunci", exact=True).click()
        assert page.get_by_role("listbox", name="Gruppi annunci", exact=True).evaluate("el=>el.selectedOptions.length") == 0
    assert page.evaluate("confirmed.paging_groups") == []


def test_paging_options_save_existing_groups_once_and_clear_memberships(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""() => {
      window.saves=[]; window.loads=0;
      card._accountSnapshot={...card._accountSnapshot,endpoint_id:'desk',paging_groups:['office']};
      card._rosterEntries=[
        {id:'paging:office',name:'Ufficio',enabled:true,metadata:{virtual_endpoint:'paging',paging_group_id:'office'}},
        {id:'paging:empty',name:'Ingresso',enabled:false,metadata:{virtual_endpoint:'paging',paging_group_id:'empty'}},
        {id:'queue:support',name:'Supporto',metadata:{group_type:'queue'}}];
      card._hass.services={voip_stack:{set_phone_memberships:{}}};
      card._hass.callService=async(domain,service,data)=>{
        saves.push({domain,service,data});
        card._accountSnapshot={...card._accountSnapshot,paging_groups:[...data.value]};
      };
      card._loadAccountState=async()=>{loads++;};
      card._render();
    }""")
    page.get_by_role("button", name="Opzioni", exact=True).click()
    groups = page.get_by_role("group", name="Gruppi annunci", exact=True)
    expect(groups).to_be_visible()
    groups.locator("summary").click()
    assert groups.locator("label").all_text_contents() == ["Ingresso", "Ufficio"]
    expect(groups.get_by_role("checkbox", name="Ufficio", exact=True)).to_be_checked()
    groups.get_by_role("checkbox", name="Ingresso", exact=True).click()
    assert page.evaluate("saves") == [{"domain": "voip_stack", "service": "set_phone_memberships",
        "data": {"phone": "desk", "field": "paging_groups", "value": ["empty", "office"]}}]
    assert page.evaluate("loads") == 1
    groups.get_by_role("checkbox", name="Ingresso", exact=True).click()
    groups.get_by_role("checkbox", name="Ufficio", exact=True).click()
    assert page.evaluate("saves[2].data.value") == []
    assert page.evaluate("loads") == 3
    assert groups.locator("input:checked").count() == 0


def test_paging_options_require_admin_and_supported_server_in_esp_mirror(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async () => {
      const {voipStackEngine}=await import('/voip-stack-engine.js');
      window.engine=voipStackEngine;
      card.config.mode='esp_mirror';
      card._hass.services={voip_stack:{set_phone_memberships:{}}};
      card._settingsOpen=true;
      card._render();
    }""")
    groups = page.get_by_role("group", name="Gruppi annunci", exact=True)
    expect(groups).to_be_hidden()
    page.evaluate("""() => {
      engine._phoneStates.set('esp:desk',{endpoint_id:'esp:desk',device_id:'desk-device',paging_groups:[]});
      engine._phoneStateRevision=1;engine._phoneStateFailed=false;
      card._rosterEntries=[{id:'paging:office',name:'Ufficio',metadata:{virtual_endpoint:'paging',paging_group_id:'office'}}];
      window.saves=[];
      card._hass.callService=async(domain,service,data)=>{saves.push(data);};
      card._render();
    }""")
    expect(groups).to_be_visible()
    groups.locator("summary").click()
    groups.get_by_role("checkbox", name="Ufficio", exact=True).click()
    assert page.evaluate("saves") == [{"phone": "desk-device", "field": "paging_groups", "value": ["office"]}]
    page.evaluate("""() => {card._hass.user.is_admin=false;card._render();}""")
    expect(groups).to_be_hidden()
    page.evaluate("""async () => {await card._setGroupSetting('paging_groups',['office']);}""")
    assert page.evaluate("saves.length") == 1
    page.evaluate("""() => {engine._phoneStates.clear();}""")


def test_first_video_frame_moves_call_details_to_one_reachable_bar(card_page, tmp_path):
    from playwright.sync_api import expect

    page = card_page
    page.route("**/audio_worker_platform.mjs", lambda route: route.fulfill(
        content_type="text/javascript", body=(Path(__file__).parent / "support/audio_worker_platform.mjs").read_text()))
    page.evaluate("""async () => {
      const {voipStackEngine: engine} = await import('/voip-stack-engine.js?v=dev');
      const id = 'video-toolbar';
      window.actions = [];
      card._hangup = () => actions.push('hangup');
      window.ringtoneQueries = [];
      card._hass.callWS = async request => {
        if (request.type === 'media_source/browse_media') {
          ringtoneQueries.push(request.media_content_id);
          return {children: []};
        }
        actions.push(request.service);
        return {};
      };
      card.config.name = 'VoIP Stack';
      const state={...card._accountSnapshot,state:'in_call',call_id:id,
        generation:7,sequence:1,revision:1,endpoint_id:'desk',direction:'outgoing',
        peer_name:'Portone',can_control:true,can_attach_media:false,media_owner:'other',
        video_active:true,parking:{enabled:true,video_supported:true},
        connected_at:Date.now()/1000-12};
      await queryCardState(state);
      engine._endpointId = 'desk';
      engine._callId = id;
      engine._callGeneration = 7;
      engine.retainLocalMedia(id, 'desk', 7);
      window.deniedMute=engine.setMicrophoneMuted(true,{call_id:id,endpoint_id:'desk'});
      // The media I/O boundary is inert in this layout test. Give the real
      // AudioSession a completed inactive setup and an open transport so a
      // state notification does not begin a second, unrelated media recovery.
      // PCM delivery and microphone capture are qualified by the native peers.
      const {resolveSessionFormats}=await import('/voip-stack-media-model.js?v=dev');
      const {installAudioWorkerPlatform,createAudioTransport}=await import('/audio_worker_platform.mjs');
      installAudioWorkerPlatform(globalThis,{nativePorts:true});
      const payload={tx_format:'16000:s16le:1:20',rx_format:'16000:s16le:1:20'};
      const transport=await createAudioTransport({send(){},close(){}},payload);
      await engine._audioSession.setup({capture:false,playback:false,
        transport,agreement:transport.agreement,formats:resolveSessionFormats(payload),
        microphoneAntiAlias:true},{assertCurrent(){},activate(){}});
      engine._ws=transport;
      const video = await engine._loadVideo();
      video._callId = id;
      video._endpointId = 'desk';
      video._active = true;
      video._canReceive = true;
      await queryCardState({...state,sequence:2,revision:2,
        can_attach_media:true,media_owner:'self'});
    }""")
    assert page.evaluate("deniedMute") is False
    header = page.locator(".header")
    status = page.get_by_role("status")
    audio_time = page.locator(".audio-call-summary")
    expect(header).to_have_text("VoIP Stack")
    expect(header).to_be_visible()
    expect(status).to_have_text("In chiamata con Portone")
    expect(audio_time).to_have_text(re.compile(r"^\d+:\d{2}$"))

    hangup = page.get_by_role("button", name="Riaggancia chiamata", exact=True)
    def audio_timer_gap():
        clock_box = audio_time.locator(".call-duration").bounding_box()
        return hangup.bounding_box()["y"] - (clock_box["y"] + clock_box["height"])

    assert 0 <= audio_timer_gap() <= 16
    page.locator("voip-stack-card").screenshot(path=str(tmp_path / "audio-timer.png"))
    mute = page.locator(".microphone-control")
    mute.click()
    expect(mute).to_have_attribute("aria-pressed", "true")
    expect(mute.locator(".settings-label")).to_be_hidden()
    expect(audio_time).not_to_have_text(audio_time.inner_text())

    page.evaluate("""async () => {
      const {voipStackEngine: engine} = await import('/voip-stack-engine.js?v=dev');
      const source = document.createElement('canvas');
      source.width = 32; source.height = 24;
      const bitmap = await createImageBitmap(source);
      engine._video._receiver._queueDecodedFrame({bitmap, displayWidth:32, displayHeight:24,
        timestamp:1000, close:() => bitmap.close()});
    }""")
    expect(page.locator(".video-canvas")).to_be_visible()
    expect(header).to_be_hidden()
    expect(page.locator(".status")).to_be_hidden()
    expect(page.locator(".status-reason")).to_be_hidden()
    expect(audio_time).to_be_hidden()
    expect(page.get_by_text("Portone", exact=True).filter(visible=True)).to_have_count(1)
    expect(page.locator(".hangup-peer")).to_have_text("Portone")
    expect(page.locator(".hangup-duration")).to_be_visible()
    expect(hangup).to_have_count(1)
    assert hangup.bounding_box()["width"] == 48
    page.locator("voip-stack-card").screenshot(path=str(tmp_path / "video-toolbar.png"))
    video_time = page.locator(".hangup-duration")
    # These labels intentionally do not receive pointer events. Click their
    # screen positions, as a user would, without waiting for actionable labels.
    for label in (page.locator(".hangup-peer"), video_time):
        box = label.bounding_box()
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        assert page.evaluate("actions") == []
    expect(video_time).not_to_have_text(video_time.inner_text())
    handset = hangup.bounding_box()
    page.mouse.click(handset["x"] + handset["width"] + 2, handset["y"] + handset["height"] / 2)
    assert page.evaluate("actions") == []

    expect(mute).to_have_attribute("aria-pressed", "true")
    mute.click()
    expect(mute).to_have_attribute("aria-pressed", "false")
    keypad = page.locator("button[aria-controls=voip-keypad-panel]")
    keypad.click()
    expect(keypad).to_have_attribute("aria-expanded", "true")
    keypad.click()
    expect(keypad).to_have_attribute("aria-expanded", "false")
    options = page.locator("button[aria-controls=voip-settings-panel]")
    assert page.evaluate("ringtoneQueries") == []
    options.click()
    expect(options).to_have_attribute("aria-expanded", "true")
    assert page.evaluate("ringtoneQueries") == ["media-source://media_source"]
    options.click()
    expect(options).to_have_attribute("aria-expanded", "false")
    assert page.evaluate("actions") == []
    park = page.get_by_role("button", name="Parcheggia chiamata", exact=True)
    park.click()
    assert page.evaluate("actions") == ["park"]
    page.evaluate("""async () => {
      await queryCardState({...card._accountSnapshot,sequence:3,revision:3,
        parking:{enabled:true,video_supported:false}});
    }""")
    expect(park).to_be_disabled()
    box = park.bounding_box()
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    assert page.evaluate("actions") == ["park"]
    hangup.click()
    assert page.evaluate("actions") == ["park", "hangup"]

    page.evaluate("""async () => {
      const {voipStackEngine: engine} = await import('/voip-stack-engine.js?v=dev');
      await queryCardState({...card._accountSnapshot,sequence:4,revision:4,video_active:false});
      engine._video._active = false;
      engine._video._emit();
    }""")
    expect(page.locator(".video-canvas")).to_be_hidden()
    expect(header).to_be_visible()
    expect(status).to_have_text("In chiamata con Portone")
    expect(audio_time).to_be_visible()
    expect(audio_time).to_have_text(re.compile(r"^\d+:\d{2}$"))
    assert 0 <= audio_timer_gap() <= 16


def test_destination_picker_migrates_contacts_and_dials_only_public_addresses(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async () => {
      const {voipStackEngine: engine} = await import('/voip-stack-engine.js?v=dev');
      const contacts = [
        {id:'record-one', name:'Desk @ West', metadata:{device_id:'registry-one'}},
        {id:'record-two', extension:426, metadata:{device_id:'registry-two'}},
        {id:'record-three', name:' ', number:'+390123'},
        {id:'record-four', sip_uri:'sip:door@example.test'},
        {id:'record-five'},
      ];
      card._sharedEntityIds.phonebook='sensor.roster';
      window.updateRoster = entries => {
        card._hass.states['sensor.roster'] = {attributes:{roster_json:JSON.stringify(entries)}};
        card._loadSharedRoster();
        card._render();
      };
      window.contacts = contacts;
      window.calls = []; window.transfers = [];
      localStorage.setItem('voip_softphone_target_desk-device', 'registry-two');
      card._loadAccountTargetPreference();
      updateRoster(contacts);
      engine.prepareAudioCall = async () => {};
      card._hass.callWS = async request => {
        if(request.type==='voip_stack/account_state')return {...card._accountSnapshot};
        if(request.type==='call_service'&&request.service==='call'){
          calls.push(request.service_data.destination);
          return {response:{schema_version:2,phone:{device_id:'desk-device',endpoint_id:'desk'},
            call:{state:'idle',call_id:'',endpoint_id:'desk'}}};
        }
        if (request.service === 'transfer') {
          transfers.push(request.service_data); return {response:{success:true}};
        }
        throw Error(`Unexpected control request ${request.type}`);
      };
      engine.configure(card._hass);
    }""")
    picker = page.locator(".destination-select")
    expect(picker).to_have_value("426")
    assert picker.locator("option").evaluate_all("options => options.map(o => [o.value, o.text])") == [
        [address, address] for address in ("Desk @ West", "426", "+390123", "sip:door@example.test")
    ]
    assert page.evaluate("localStorage.getItem('voip_softphone_target_desk-device')") is None
    saved = "voip_softphone_destination_desk-device"
    assert page.evaluate("key => localStorage.getItem(key)", saved) == "426"

    picker.select_option("Desk @ West")
    await_start = "card._startAccountCall({},card._callOperationId)"
    page.evaluate(await_start)
    assert page.evaluate("calls") == ["Desk @ West"]
    assert page.evaluate("key => localStorage.getItem(key)", saved) == "Desk @ West"
    page.evaluate("""() => {
      card._accountSnapshot = {...card._accountSnapshot, state:'in_call',
        call_id:'transfer-1', endpoint_id:'desk', peer_name:'Current call'};
      card._toggleTransfer();
    }""")
    picker.select_option("sip:door@example.test")
    page.evaluate("card._submitTransfer()")
    assert page.evaluate("transfers") == [
        {"device_id": "desk-device", "call_id": "transfer-1", "destination": "sip:door@example.test"}
    ]
    assert page.evaluate("key => localStorage.getItem(key)", saved) == "Desk @ West"

    page.evaluate("""() => {
      card._accountSnapshot = {...card._accountSnapshot, state:'idle', call_id:''};
      updateRoster(contacts.slice(1));
    }""")
    expect(picker).to_have_value("")
    expect(page.get_by_role("button", name="Chiama", exact=True)).to_be_disabled()
    assert page.evaluate(await_start + ".catch(error => error.message)") == "No endpoint available"
    assert page.evaluate("calls") == ["Desk @ West"]

    page.evaluate("card._accountKeypadOpen = true; card._accountManualTarget = ''")
    assert page.evaluate(await_start + ".catch(error => error.message)") == "No destination entered"
    page.evaluate("card._setManualTarget('*42');" + await_start)
    assert page.evaluate("calls") == ["Desk @ West", "*42"]


@pytest.mark.parametrize("video_supported", [None, False, True])
def test_video_park_button_uses_backend_capability_and_public_action(card_page, video_supported):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""supported => {
      card._accountStateLoaded=true;
      card._accountSnapshot={...card._accountSnapshot,state:'in_call',
        call_id:'video-park-current',video_active:true,send_video:true,
        parking:{enabled:true}};
      if(supported!==null)card._accountSnapshot.parking.video_supported=supported;
      window.parkRequests=[];
      card._hass.callWS=request=>{
        parkRequests.push(request);
        return new Promise((_resolve,reject)=>{window.rejectPark=reject;});
      };
      card._render();
    }""", video_supported)
    park = page.get_by_role("button", name="Parcheggia chiamata", exact=True)
    expect(park).to_be_visible()
    assert park.count() == 1
    if video_supported is not True:
        expect(park).to_be_disabled()
        park.evaluate("button=>button.click()")
        assert page.evaluate("parkRequests") == []
        return

    expect(park).to_be_enabled()
    park.click()
    expect(park).to_be_disabled()
    assert page.evaluate("parkRequests") == [{
        "type": "call_service", "domain": "voip_stack", "service": "park",
        "service_data": {"device_id": "desk-device", "call_id": "video-park-current"}, "return_response": True,
    }]
    assert page.evaluate("card._accountSnapshot.call_id") == "video-park-current"
    page.evaluate("rejectPark(new Error('Parking lot is full'))")
    expect(park).to_be_enabled()
    expect(page.locator(".error")).to_have_text("Parking lot is full")
    expect(page.locator(".error")).to_be_visible()


@pytest.mark.parametrize("width,height", [(304, 238), (710, 425)])
def test_transcript_replaces_phone_inside_card_before_mailbox_refresh(card_page, width, height):
    from playwright.sync_api import expect

    page = card_page
    page.set_viewport_size({"width": width + 40, "height": height + 80})
    page.evaluate("""([width, height]) => {
      card.style.width=width+'px';card.style.height=height+'px';
      card._accountSnapshot.voicemail={enabled:true,total:1,new:1};
      const message={id:'saved',caller:'Ingresso',created_at:1704110400,read:false,
        transcription:{status:'complete',text:'Short preview'}};
      window.fullText='Buongiorno <strong>letterale</strong>\\n'+'X'.repeat(1600);
      window.requests=[];
      card._hass.callWS=async request=>{
        requests.push(request);
        if(request.type==='voip_stack/voicemail/message') return {total:1,text:fullText};
        if(request.type==='voip_stack/voicemail/list')
          return new Promise(resolve=>window.completeList=()=>resolve({total:1,messages:[{...message,read:true}]}));
        throw Error(request.type);
      };
      card._mailboxOpen=true;card._mailboxMessages=[message];
      card._mailboxTotal=card._mailboxOffset=1;
      card._renderMailbox();card._render();
    }""", [width, height])
    preview = page.get_by_role("button", name=re.compile("^Leggi trascrizione: Ingresso"))
    preview.click()
    page.wait_for_function("typeof completeList==='function'")
    assert not page.locator(".destination-row").is_visible()
    assert not page.locator(".button-container").is_visible()
    assert not page.locator(".runtime-controls").is_visible()
    reader = page.get_by_role("article")
    expect(reader).to_be_visible()
    expect(reader.get_by_role("heading", name="Ingresso")).to_be_visible()
    expect(reader.locator("time")).to_have_attribute("datetime", "2024-01-01T12:00:00.000Z")
    assert reader.locator("p").text_content() == page.evaluate("fullText")
    assert reader.locator("strong").count() == 0
    back = reader.get_by_role("button", name="Indietro")
    expect(back).to_be_focused()
    expect(back).to_have_attribute("title", "Torna ai messaggi")
    assert page.evaluate("""() => {
      const area=card._els.card.getBoundingClientRect();
      const article=card.shadowRoot.querySelector('article');
      const bounds=article.getBoundingClientRect();
      const body=article.querySelector('p');
      body.scrollTop=body.scrollHeight;
      return !document.fullscreenElement && !document.querySelector('dialog') &&
        bounds.top>=area.top && bounds.bottom<=area.bottom+1 &&
        body.scrollTop>0 && body.clientWidth>=body.scrollWidth && body.clientHeight>=40;
    }""")
    page.evaluate("completeList()")
    page.wait_for_function("card._mailboxMessages[0].read")
    assert reader.locator("p").evaluate("el=>el.scrollTop") > 0
    expect(back).to_be_focused()
    back.click()
    expect(preview).to_be_focused()
    expect(page.get_by_role("button", name="Chiama", exact=True)).to_be_hidden()
    page.get_by_role("button", name="Indietro").click()
    expect(page.get_by_role("button", name="Chiama", exact=True)).to_be_visible()
    expect(page.locator(".destination-row")).to_be_visible()
    assert not page.get_by_role("article").count()
    assert page.evaluate("requests.map(r=>r.type)") == [
        "voip_stack/voicemail/message", "voip_stack/voicemail/list",
    ]


def test_transcript_delete_returns_to_other_messages_without_showing_deleted_preview(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""() => {
      const first={id:'a',caller:'Ingresso',created_at:1704110400,
        transcription:{status:'complete',text:'Short preview'}};
      const next={id:'b',caller:'Cucina',created_at:1704196800,read:false};
      card._accountSnapshot.voicemail={enabled:true,total:2,new:1};
      card._mailboxMessages=[first,next];
      card._mailboxOpen=true;card._mailboxOffset=2;card._mailboxTotal=2;
      card._renderMailbox();card._render();
      let deleted=false;
      card._hass.callWS=async request=>{
        if(request.type==='voip_stack/voicemail/list') {
          if(!deleted)return {total:2,messages:[first,next]};
          return new Promise(resolve=>window.finishRefresh=()=>resolve({total:1,messages:[next]}));
        }
        if(request.action==='read')return {total:2,text:'Full message'};
        if(request.action==='delete'&&request.message_id==='a'){
          deleted=true;
          return {total:1};
        }
        throw Error(request.type);
      };
    }""")
    preview = page.get_by_role("button", name=re.compile("^Leggi trascrizione: Ingresso"))
    preview.click()
    page.get_by_role("article").get_by_role("button", name="Elimina").click()
    page.wait_for_function("typeof finishRefresh==='function'")
    expect(preview).to_have_count(0)
    expect(page.get_by_role("button", name=re.compile("^Ascolta: Cucina"))).to_be_visible()
    page.evaluate("finishRefresh()")
    expect(page.get_by_role("button", name="Chiama", exact=True)).to_be_hidden()
    page.get_by_role("button", name="Indietro").click()
    expect(page.get_by_role("button", name="Chiama", exact=True)).to_be_visible()


@pytest.mark.parametrize('width,height', [(275, 195), (340, 305), (690, 445)])
def test_mailbox_list_uses_one_play_target_per_row(card_page, width, height):
    from playwright.sync_api import expect

    page = card_page
    page.set_viewport_size({"width": width + 40, "height": height + 80})
    page.evaluate("""([width,height])=>{
      card.style.width=width+'px';card.style.height=height+'px';
      card._accountSnapshot.voicemail={enabled:true,total:2,new:1};
      const messages=[
        {id:'one',caller:'Front desk '+ 'Z'.repeat(90),created_at:1704110400,read:false,
          transcription:{status:'complete',text:'<b>literal</b> '+ 'W'.repeat(130)}},
        {id:'two',caller:'Office',created_at:1704110460,read:true}
      ];
      card._hass.callWS=async request=>{
        if(request.type==='voip_stack/voicemail/list')
          return new Promise(resolve=>window.completeList=()=>resolve({total:2,messages}));
        throw Error(request.type);
      };
      card._render();
    }""", [width, height])
    button = page.get_by_role('button', name='Segreteria', exact=True)
    button.click()
    expect(page.locator('.button-container')).to_be_hidden()
    expect(page.locator('.destination-row')).to_be_hidden()
    expect(page.locator('.runtime-controls')).to_be_hidden()
    page.evaluate("completeList()")
    rows = page.locator('.mailbox-item')
    expect(rows).to_have_count(2)
    expect(rows.locator('time')).to_have_text(['12:00', '12:01'])
    expect(rows.locator('.mailbox-excerpt')).to_have_count(1)
    expect(rows.first.locator('.mailbox-excerpt')).to_contain_text('<b>literal</b>')
    assert not rows.locator('summary, details, .mailbox-excerpt b').count()
    assert rows.locator('.mailbox-play ha-icon[icon="mdi:play"]').count() == 2
    assert page.evaluate("""() => {
      const list=card.shadowRoot.querySelector('.mailbox-rows');
      const [text,voice]=list.querySelectorAll('.mailbox-item');
      return list.scrollWidth<=list.clientWidth && text.offsetHeight>voice.offsetHeight &&
        [text,voice].every(row=>{
          const [preview,play]=[...row.children].map(c=>c.getBoundingClientRect());
          const icon=row.querySelector('ha-icon').getBoundingClientRect();
          return play.left>preview.right && play.width>=44 && play.height>=44 &&
            Math.abs(play.height-preview.height)<1 &&
            Math.abs((icon.top+icon.bottom)-(preview.top+preview.bottom))<2;
        });
    }""")
    rows.last.locator('.mailbox-preview').click()
    expect(page.get_by_role('article').get_by_role('heading')).to_have_text('Office')
    page.get_by_role('button', name='Indietro').click()
    expect(rows.last.locator('.mailbox-preview')).to_be_focused()
    page.get_by_role('button', name='Indietro').click()
    expect(page.locator('.destination-row')).to_be_visible()
    expect(button).to_be_focused()


def test_empty_groups_show_setup_then_queue_login_is_independent_of_membership(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.set_default_timeout(4000)
    page.evaluate("""async () => {
      window.saves=[];
      window.confirmed={...card._accountSnapshot,endpoint_id:'desk',device_id:'desk-device',
        queues:[],groups:{ring_group:'',conference_group:''},paging_groups:[],queue_states:[]};
      card._rosterEntries=[];
      card._hass.services={voip_stack:{set_phone_memberships:{},set_phone_queues:{},set_queue_agent_state:{}}};
      card._hass.callService=async(domain,service,data)=>{
        saves.push({domain,service,data});
        if(service==='set_phone_queues')confirmed={...confirmed,queues:data.queues,
          queue_states:[{queue_id:'q1',name:'Support',state:'available'}]};
        else confirmed={...confirmed,queue_states:[{...confirmed.queue_states[0],state:data.state}]};
      };
      card._loadAccountState=async()=>queryCardState(confirmed);
      await queryCardState(confirmed);
    }""")
    page.get_by_role("button", name="Opzioni", exact=True).click()
    expect(page.locator(".membership-choice:visible")).to_have_count(0)
    expect(page.locator(".membership-empty:visible")).to_have_count(4)
    expect(page.locator(".group-setup a")).to_have_attribute("href", "/config/integrations/integration/voip_stack")
    expect(page.locator(".group-setup")).to_contain_text("Aggiungi gruppo o coda")
    expect(page.locator(".group-setup")).to_contain_text("Aggiungi gruppo annunci")
    page.evaluate("""()=>{card._rosterEntries=[{id:'queue:q1',name:'Support',metadata:{virtual_endpoint:'queue'}}];
      card._render();}""")
    page.locator("#phone-queues summary").click()
    page.get_by_role("checkbox", name="Support").check()
    state = page.get_by_role("combobox", name="Support", exact=True)
    expect(state).to_have_value("available")
    for value in ("paused", "logged_out", "available"):
        state.select_option(value)
        expect(state).to_have_value(value)
        expect(page.get_by_role("checkbox", name="Support")).to_be_checked()
    assert page.evaluate("saves.slice(1).map(s=>[s.service,s.data.phone,s.data.queue,s.data.state])") == [
        ["set_queue_agent_state", "desk", "q1", value] for value in ("paused", "logged_out", "available")]


@pytest.mark.parametrize("language,expected", [
    ("it", "Per usare l'audio del browser, apri Home Assistant tramite HTTPS."),
    ("en", "Browser audio requires Home Assistant over HTTPS or another secure context."),
])
def test_insecure_audio_keeps_number_visible(card_page, language, expected):
    page = card_page
    page.evaluate("""async language => {
      const {voipStackEngine: engine} = await import('/voip-stack-engine.js?v=dev');
      card._hass.language = language;
      engine.retainBrowserTerminal = async () => {};
      engine.readPhoneState = async () => card._accountSnapshot;
      card._toggleKeypad();
    }""", language)
    assert not page.evaluate("window.isSecureContext")
    page.locator(".keypad-input").fill("003906123")
    page.evaluate("() => card._els.callBtn.click()")
    page.wait_for_function("() => !card._starting")
    assert page.evaluate("card._els.err.textContent") == expected
    assert page.locator(".keypad-input").is_visible()
    assert page.locator(".keypad-input").input_value() == "003906123"


def test_keypad_enter_uses_existing_call_once(card_page):
    page = card_page
    page.evaluate("""async () => {
      const {voipStackEngine: engine} = await import('/voip-stack-engine.js?v=dev');
      window.dialed = [];
      engine.retainBrowserTerminal = async () => {};
      engine.readPhoneState = async () => card._accountSnapshot;
      engine.prepareAudioCall = async () => {};
      engine._hass = {...card._hass, callWS: async request => {
        dialed.push([request.service, request.service_data.destination]);
        return {state:"idle"};
      }};
      card._toggleKeypad();
    }""")
    number = page.locator(".keypad-input")
    number.fill("00421")
    number.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
    number.dispatch_event("keydown", {"key": "Enter", "repeat": True})
    assert page.evaluate("dialed") == []
    number.press("Enter")
    page.wait_for_function("() => !card._starting")
    assert page.evaluate("dialed") == [["call", "00421"]]


def test_empty_mirror_preview_waits_for_selected_device(card_page):
    result = card_page.evaluate("""async () => {
      const requests = [];
      card._hass.connection = {sendMessagePromise: async request => {
        requests.push(request);
        return {device:{device_id:request.device_id, entities:{voip_state:"sensor.desk_state"}}};
      }};
      card.setConfig({type:"custom:voip-stack-card"});
      await card._findEntityIds();
      await new Promise(resolve => setTimeout(resolve, 0));
      const preview = {requests:requests.slice(), retry:!!card._deviceBindingsRetryTimer};
      card.setConfig({mode:"esp_mirror", device_id:"desk-device"});
      await new Promise(resolve => setTimeout(resolve, 0));
      return {preview, requests, state:card._voipStateEntityId};
    }""")
    assert result["preview"] == {"requests": [], "retry": False}
    assert result["requests"] == [{"type": "voip_stack/resolve_device", "device_id": "desk-device"}]
    assert result["state"] == "sensor.desk_state"


@pytest.mark.parametrize("gesture", ["keyboard", "mouse"])
def test_new_sip_card_unlocks_ringtone_on_first_gesture_without_saving(card_page, gesture):
    page = card_page
    page.evaluate("""async () => {
      window.engine = (await import('/voip-stack-engine.js?v=dev')).voipStackEngine;
      card.setConfig({mode:'sip_account', device_id:'desk-device'});
      window.dispatchEvent(new KeyboardEvent('keydown', {key:'a'}));
    }""")
    assert page.evaluate("card._ringtoneEnabled && !engine._ringtoneContext")
    if gesture == "keyboard":
        page.keyboard.press("a")
    else:
        page.mouse.click(350, 790)
    page.wait_for_function("engine._ringtoneContext?.state === 'running'", timeout=2500)
    assert page.evaluate("!Object.keys(localStorage).some(key => key.startsWith('voip_ringtone_'))")
    assert page.evaluate("!engine._ringtoneRun && !engine._ringtonePlaybacks.size")


@pytest.mark.parametrize("mode", ["saved-device", "saved-account", "esp_mirror", "popup"])
def test_ringtone_default_respects_opt_out_and_other_surfaces(card_page, mode):
    page = card_page
    page.evaluate("""async mode => {
      window.engine = (await import('/voip-stack-engine.js?v=dev')).voipStackEngine;
      if (mode.startsWith('saved-')) localStorage.setItem(
        'voip_ringtone_' + (mode==='saved-device' ? 'desk-device' : 'desk'), 'false');
      if (mode === 'popup') card.setIncomingPopupMode(true);
      card.setConfig({mode:mode==='esp_mirror' ? mode : 'sip_account',device_id:'desk-device'});
    }""", mode)
    page.keyboard.press("a")
    assert page.evaluate("!card._ringtoneEnabled && !engine._ringtoneContext")
    if mode.startswith("saved-"):
        assert page.evaluate("Object.entries(localStorage).filter(([k])=>k.startsWith('voip_ringtone_'))") == [
            ["voip_ringtone_" + ("desk-device" if mode == "saved-device" else "desk"), "false"]]


def test_blocked_incoming_ringtone_warns_until_gesture_and_retires(card_page):
    page = card_page
    page.evaluate("""async () => {
      window.engine = (await import('/voip-stack-engine.js?v=dev')).voipStackEngine;
      card.setConfig({mode:'sip_account',device_id:'desk-device'});
      const ctx = engine._ensureRingtoneContext();
      await ctx.suspend();
      const resume = ctx.resume.bind(ctx);
      ctx.resume = () => {ctx.resume = resume; return Promise.reject(new DOMException('Blocked','NotAllowedError'))};
      Object.assign(card._accountSnapshot,{state:'ringing',direction:'incoming',call_id:'incoming-1'});
      card._render();
    }""")
    assert "suoneria" in page.get_by_role("alert").inner_text()
    page.mouse.click(350, 790)
    page.wait_for_function("engine._ringtoneContext.state==='running' && !card._els.err.textContent", timeout=2500)
    assert page.evaluate("engine._ringtonePlaybacks.size") == 1
    page.evaluate("""async () => {
      Object.assign(card._accountSnapshot,{state:'idle',call_id:''});
      card._render();
      await engine._ringtoneDrain;
    }""")
    assert page.evaluate("!engine._ringtoneTimer && !engine._ringtoneRun && !engine._ringtonePlaybacks.size")


def test_cold_incoming_card_honors_chromium_autoplay_policy(card_page):
    """Load from HTML so no Playwright evaluation grants user activation."""
    page = card_page
    page.route("http://cold.test/incoming", lambda route: route.fulfill(content_type="text/html", body="""
      <body><script type="module">
        import '/voip-stack-card.js';
        import {voipStackEngine as engine} from '/voip-stack-engine.js?v=dev';
        window.engine = engine;
        const card = window.card = document.createElement('voip-stack-card');
        card.setConfig({mode:'sip_account', device_id:'desk-device'});
        card._hass = {language:'en',user:{is_admin:true},config:{},states:{}};
        card._accountSnapshot = {state:'ringing',direction:'incoming',call_id:'incoming-1',
          endpoint_id:'desk',device_id:'desk-device',enabled:true,can_control:true};
        document.body.append(card);
      </script></body>"""))
    page.goto("http://cold.test/incoming")
    warning = page.get_by_role("alert")
    warning.wait_for(state="attached", timeout=3000)
    # Chromium builds differ in their headless autoplay policy.
    if page.evaluate("engine._ringtoneContext.state === 'suspended'"):
        assert "browser blocked the ringtone" in warning.inner_text()
        warning.click()
    page.wait_for_function("engine._ringtoneContext.state==='running' && !card._els.err.textContent", timeout=2500)
    assert page.evaluate("engine._ringtonePlaybacks.size") == 1


# Only the parts of Home Assistant's searchable list that the card uses.
ROUTES = """async () => {
  customElements.define('ha-generic-picker', class extends HTMLElement {
    refreshItems() { this.search(this.query || '', this.section); }
    search(query, section) {
      this.query = query; this.section = section;
      this.rows = this.getItems(query, section);
    }
    open(section) { this.search('', section); this.dispatchEvent(new CustomEvent('picker-opened')); }
    close() { this.dispatchEvent(new CustomEvent('picker-closed')); }
    pick(value) {
      this.dispatchEvent(new CustomEvent('value-changed', {detail:{value}, bubbles:true}));
      this.close();
    }
  });
  const route = (kind, target) => 'voip_stack:route:' + JSON.stringify([kind, target]);
  const account = (id, name, detail, kind='sip_account') => ({id:route('contact', id), section:'accounts', kind, name,
    detail, action:'forward', target:id, ...(kind === 'sip_account' ? {endpoint_id:id} : {})});
  window.route = route;
  window.sent = [];
  window.asked = [];
  window.answer = {endpoint_id:'desk', ringing_timeout:17, rules:{forward:null, busy:null, unavailable:null,
    no_answer:{id:route('mobile', 'n1'), kind:'mobile', name:'', detail:'··· 101'}}, choices:[
    account('office', 'Ufficio', '102'), account('670', 'Benvenuto', '670', 'automation'),
    {id:route('mobile', 'n1'), section:'numbers', kind:'mobile', name:'', detail:'··· 101', action:'number', target:'n1'},
    {id:route('mobile', 'n2'), section:'numbers', kind:'home', name:'', detail:'+39 055 555 0102', action:'number', target:'n2'},
    {id:'voip_stack:route:voicemail', section:'voicemail', kind:'voicemail', name:'', detail:'', action:'voicemail', target:'', own:true},
    {id:route('voicemail', 'office'), section:'voicemail', kind:'voicemail', name:'Ufficio', detail:'102', action:'voicemail', target:'office'},
  ]};
  window.contacts = [{id:'c1', name:'Studio Verdi', number:'+390555550114', sip_uri:'sip:verdi@example.org',
    metadata:{contact_source:'manual', contact_numbers:['+390555550114', '+393335550115'],
      number_labels:{'+390555550114':'work', '+393335550115':'cell'}}},
    {id:'office', name:'Ufficio', extension:'102', metadata:{contact_source:'internal'}}];
  card._hass.services = {voip_stack:{set_phone_settings:{}}};
  card._hass.callWS = async request => {
    if (!request.type.startsWith('voip_stack/phonebook/')) return {children:[]};
    asked.push(request);
    if (request.type === 'voip_stack/phonebook/route_choices') return structuredClone(answer);
    if (request.type === 'voip_stack/phonebook/search') {
      const items = contacts.filter(row => row.name.toLowerCase().includes(request.query.toLowerCase()));
      return {items, total:items.length + (request.query ? 0 : 60)};
    }
    throw Error('Unexpected request ' + request.type);
  };
  // The integration answers with the saved rule, as a later request would see it.
  card._hass.callService = async (domain, name, data) => {
    sent.push(data);
    if ('ringing_timeout' in data) answer.ringing_timeout = data.ringing_timeout;
    for (const field of Object.keys(answer.rules)) {
      const action = data[field + '_action'], to = data[field + '_to'];
      if (!action) continue;
      const choice = answer.choices.find(item => item.action === action && item.target === (to || ''));
      answer.rules[field] = action === 'none' ? null : choice ? {...choice} :
        action === 'hangup' ? {id:'voip_stack:route:hangup', kind:'hangup', name:'', detail:''} :
        {id:route('contact', to), kind:'manual', name:to, detail:''};
    }
  };
  card._rosterEntries = [{id:'desk', name:'Casa', extension:'101',
    metadata:{device_id:'desk-device', endpoint_id:'desk', endpoint_kind:'sip_account', call_policy:{}}}];
  card._settingsOpen = true;
  card._render();
  window.panel = card._els.routingPanel;
  window.rules = card._els.routingControls;
  window.ringing = card._els.ringingControls;
  window.shown = field => {
    const picker = rules[field], box = document.createElement('div');
    if (picker.value) box.append(picker.valueRenderer(picker.value));
    return [...box.children].map(node => node.icon || node.textContent);
  };
  window.rows = picker => picker.rows.map(item => typeof item === 'string' ? item :
    [item.icon.slice(4), item.primary, item.secondary].filter(Boolean).join(' | '));
  window.settled = async () => { for (let i = 0; i < 20; i++) await new Promise(done => setTimeout(done)); };
  panel.open = true;
  await settled();
}"""


def test_routing_panel_asks_only_while_open_and_shows_the_saved_rules(card_page):
    page = card_page
    page.evaluate(ROUTES.replace("panel.open = true;", ""))
    assert page.evaluate("asked") == []
    page.evaluate("async () => {panel.open = true; await settled(); card._render(); await settled()}")
    assert page.evaluate("asked") == [{"type": "voip_stack/phonebook/route_choices", "device_id": "desk-device"}]
    assert page.evaluate("Object.keys(rules).map(shown)") == [[], [], [], ["mdi:cellphone", "Cellulare", "··· 101"]]
    assert page.evaluate("[rules.busy.placeholder, rules.busy.disabled]") == ["Nessuna regola", False]
    assert page.evaluate("rules.busy.sections.map(item => item.label)") == [
        "Account SIP", "I miei numeri", "Rubrica", "Segreteria"]
    # Another editor changes the account while the panel stays open.
    page.evaluate("""async () => {
      answer.rules.busy = answer.choices[0];
      card._rosterEntries[0].metadata.call_policy = {busy:{kind:'contact', target:'office'}};
      card._render();
      await settled();
    }""")
    assert page.evaluate("shown('busy')") == ["mdi:phone-classic", "Ufficio", "102"]


def test_route_list_groups_searches_and_marks_every_kind_of_destination(card_page):
    page = card_page
    page.evaluate(ROUTES)
    page.evaluate("rules.busy.open()")
    page.wait_for_function("rules.busy.rows.some(item => item.primary === 'Studio Verdi')")
    assert page.evaluate("rows(rules.busy)") == [
        "voicemail | Segreteria", "phone-hangup | Termina la chiamata",
        "Account SIP", "phone-classic | Ufficio | 102", "robot | Benvenuto | 670 · Automazione",
        "I miei numeri", "cellphone | Cellulare | ··· 101", "home | Casa | +39 055 555 0102",
        "Segreteria", "voicemail | Segreteria di Ufficio | 102",
        "Rubrica", "office-building | Studio Verdi | +390555550114 · Lavoro",
        "cellphone | Studio Verdi | +393335550115 · Cellulare", "at | Studio Verdi | sip:verdi@example.org",
        "magnify | Scrivi per cercare altri contatti"]
    # The phone's own mailbox comes first and a line separates it from the others.
    page.evaluate("rules.busy.search('', 'voicemail')")
    assert page.evaluate("rules.busy.rows.map(item => [item.primary, !!item.divider])") == [
        ["Segreteria", True], ["Segreteria di Ufficio", False]]
    assert page.evaluate("rules.busy.rowRenderer(rules.busy.rows[0]).children.length") == 2
    # Spaces in a saved number do not matter, and a name reaches the whole phonebook.
    page.evaluate("rules.busy.search('0555550102', 'numbers')")
    assert page.evaluate("rows(rules.busy)") == ["home | Casa | +39 055 555 0102"]
    page.evaluate("rules.busy.search('verdi', 'phonebook')")
    assert page.evaluate("rows(rules.busy)") == ["magnify | Caricamento..."]
    page.wait_for_function("rules.busy.rows.length === 3")
    assert page.evaluate("asked.at(-1)") == {"type": "voip_stack/phonebook/search", "query": "verdi",
                                             "offset": 0, "limit": 50, "endpoint_id": "desk"}


def test_phonebook_change_during_a_search_does_not_leave_the_list_loading(card_page):
    page = card_page
    page.evaluate(ROUTES)
    page.evaluate("""async () => {
      const send = card._hass.callWS;
      card._hass.callWS = async request => {
        if (request.type === 'voip_stack/phonebook/search' && !window.release) {
          await new Promise(done => { window.release = done; });
        }
        return send(request);
      };
      rules.forward.open('phonebook');
      while (!window.release) await settled();
      card._rosterEntries[0].metadata.call_policy = {changed:true};
      card._render();
      await settled();
      release();
    }""")
    page.wait_for_function("rules.forward.rows.length === 4", timeout=3000)


@pytest.mark.parametrize("dashboard", [False, True])
def test_every_rule_saves_the_chosen_destination_at_once(card_page, dashboard):
    page = card_page
    page.evaluate(ROUTES)
    page.evaluate("dashboard => card.setDashboardMode(dashboard)", dashboard)
    for field, value, saved, shown in (
        ("forward", "answer.choices[0].id", {"action": "forward", "to": "office"}, ["mdi:phone-classic", "Ufficio", "102"]),
        ("busy", "answer.choices[3].id", {"action": "number", "to": "n2"}, ["mdi:home", "Casa", "+39 055 555 0102"]),
        ("unavailable", "answer.choices[4].id", {"action": "voicemail"}, ["mdi:voicemail", "Segreteria"]),
        ("no_answer", "answer.choices[5].id", {"action": "voicemail", "to": "office"},
         ["mdi:voicemail", "Segreteria di Ufficio", "102"]),
        ("forward", "'voip_stack:route:hangup'", {"action": "hangup"}, ["mdi:phone-hangup", "Termina la chiamata"]),
        ("busy", "' +39 055 555 0199 '", {"action": "forward", "to": "+39 055 555 0199"},
         ["mdi:dialpad", "+39 055 555 0199"]),
        ("no_answer", "undefined", {"action": "none"}, []),
    ):
        page.evaluate(f"async () => {{rules.{field}.open(); rules.{field}.pick({value}); await settled()}}")
        assert page.evaluate("sent.at(-1)") == {
            "device_id": "desk-device", **{f"{field}_{key}": item for key, item in saved.items()}}
        assert page.evaluate(f"shown('{field}')") == shown
    count = page.evaluate("sent.length")
    page.evaluate("async () => {rules.no_answer.pick(''); await settled()}")
    assert page.evaluate("sent.length") == count


def test_a_refused_rule_shows_the_translated_reason_and_the_saved_value(card_page):
    page = card_page
    page.evaluate(ROUTES)
    page.evaluate("""async () => {
      card._hass.localize = (key, values) => key + ' ' + values.name;
      card._hass.callService = async () => { throw {message:'English', translation_domain:'voip_stack',
        translation_key:'phone_forward_loop', translation_placeholders:{name:'Casa'}}; };
      rules.no_answer.pick(answer.choices[0].id);
      await settled();
    }""")
    assert page.evaluate("card._els.err.textContent") == "component.voip_stack.exceptions.phone_forward_loop.message Casa"
    assert page.evaluate("shown('no_answer')") == ["mdi:cellphone", "Cellulare", "··· 101"]
    assert page.evaluate("rules.no_answer.disabled") is False


def test_a_failed_list_offers_retry_without_hiding_the_panel(card_page):
    page = card_page
    page.evaluate(ROUTES.replace("asked.push(request);", "asked.push(request); if (window.down) throw {message:'offline'};")
                  .replace("panel.open = true;", "window.down = true; panel.open = true;"))
    assert page.evaluate("Object.values(rules).map(item => [item.loadError, item.disabled])") == [
        ["offline", True], [None, True], [None, True], [None, True]]
    page.evaluate("async () => {window.down = false; rules.forward.dispatchEvent(new CustomEvent('picker-retry')); await settled()}")
    assert page.evaluate("[rules.forward.loadError, rules.forward.disabled]") == [None, False]


def test_ringing_limit_saves_alone_and_never_rewrites_the_destination(card_page):
    page = card_page
    page.evaluate(ROUTES)
    page.evaluate("""() => {
      window.edit = (key, value) => {
        ringing[key][key === 'enabled' ? 'checked' : 'value'] = value;
        ringing[key].dispatchEvent(new Event('input', {bubbles:true}));
      };
    }""")
    assert page.evaluate("[ringing.enabled.checked, ringing.seconds.value, ringing.save.disabled]") == [True, "17", True]
    page.evaluate("() => edit('seconds', '42')")
    # Another editor changes the destination before this timer is saved.
    page.evaluate("""async () => {
      answer.rules.no_answer = answer.choices[0];
      card._rosterEntries[0].metadata.call_policy = {no_answer:{kind:'contact', target:'office'}};
      card._render();
      await settled();
    }""")
    assert page.evaluate("[ringing.seconds.value, ...shown('no_answer')]") == ["42", "mdi:phone-classic", "Ufficio", "102"]
    page.evaluate("async () => {ringing.save.click(); await settled()}")
    assert page.evaluate("sent") == [{"device_id": "desk-device", "ringing_timeout": 42}]
    assert page.evaluate("[card._ringingDraft, ringing.seconds.value, ringing.save.disabled]") == [None, "42", True]
    # Zero is unlimited. An empty field is an error, not zero.
    page.evaluate("async () => {edit('seconds', ''); ringing.save.click(); await settled()}")
    assert page.evaluate("sent.length") == 1 and page.evaluate("!!card._els.err.textContent")
    page.evaluate("async () => {edit('seconds', '0'); ringing.save.click(); await settled()}")
    assert page.evaluate("sent.at(-1)") == {"device_id": "desk-device", "ringing_timeout": 0}
    page.evaluate("async () => {edit('enabled', false); ringing.save.click(); await settled()}")
    assert page.evaluate("sent.at(-1)") == {"device_id": "desk-device", "ringing_timeout": None}


def test_transfer_requires_fresh_selection_and_excludes_both_participants(card_page):
    page = card_page
    page.evaluate("""() => {
      window.sent = [];
      card._hass.callWS = async request => {sent.push(request.service_data);return {response:{success:true}}};
      card._accountSnapshot = {...card._accountSnapshot,state:'in_call',call_id:'talk',generation:4,
        direction:'outgoing',peer_name:'Kitchen',target_device_id:'kitchen-device',extension:'101'};
      card._rosterEntries = ['desk','kitchen','office'].map((id,i)=>({
        id,name:['Desk','Kitchen','Office'][i],extension:String(101+i),
        metadata:{endpoint_id:id,device_id:id+'-device',endpoint_kind:'sip_account',registered:true}
      }));
      card._accountDestination = 'kitchen';
      card._toggleTransfer();
    }""")
    menu = page.locator(".destination-select")
    assert menu.input_value() == ""
    assert menu.locator("option").evaluate_all("items => items.map(item=>item.value)") == ["", "office"]
    assert page.evaluate("card._els.callBtn.disabled")
    page.evaluate("card._submitTransfer()")
    menu.select_option("office")
    assert not page.evaluate("card._els.callBtn.disabled")
    page.evaluate("window.removed = card._rosterEntries.pop();card._render()")
    assert menu.input_value() == "" and page.evaluate("card._els.callBtn.disabled")
    page.evaluate("card._rosterEntries.push(removed);card._render()")
    assert menu.input_value() == "" and page.evaluate("card._els.callBtn.disabled")
    page.evaluate("card._submitTransfer()")
    page.evaluate("card._toggleKeypad()")
    number = page.locator(".keypad-input")
    for value in ("", "desk", "Kitchen", "101", "102"):
        number.fill(value)
        assert page.evaluate("card._els.callBtn.disabled"), value
        page.evaluate("card._submitTransfer()")
    assert page.evaluate("sent") == []
    number.fill("204")
    assert not page.evaluate("card._els.callBtn.disabled")
    page.evaluate("card._els.callBtn.click()")
    assert page.evaluate("sent") == [{"device_id":"desk-device", "call_id":"talk",
                                      "expected_generation":4, "destination":"204"}]
    assert page.evaluate("card._accountDestination") == "kitchen"


def test_incoming_video_offer_is_independent_of_camera_permission(card_page):
    page = card_page
    page.evaluate("""() => {
      window.present = patch => {
        Object.assign(card._accountSnapshot,patch);
        card._render();
      };
      present({state:'ringing',direction:'incoming',call_id:'incoming-1',generation:1,caller:'Porta $&',
        capabilities:['audio','video'],video_camera_send_enabled:false,send_video:false,video_offered:true});
    }""")
    status = page.get_by_role("status")
    assert "Videochiamata in arrivo" in status.inner_text()
    assert "Porta $&" in status.inner_text()
    assert status.locator('ha-icon[icon="mdi:video"]').is_visible()
    assert page.get_by_role("button", name="Rispondi", exact=True).count() == 1
    page.evaluate("present({video_offered:false,video_requested:true,send_video:true,video_camera_send_enabled:true})")
    assert "Videochiamata" not in status.inner_text()
    assert not status.locator('ha-icon[icon="mdi:video"]').is_visible()
    page.evaluate("present({video_offered:true,direction:'outgoing'})")
    assert "Videochiamata" not in status.inner_text()
    page.evaluate("present({state:'idle',direction:'incoming'})")
    assert "Videochiamata" not in status.inner_text()
    assert page.get_by_role("button", name="Chiama", exact=True).count() == 1


def test_browser_video_option_explains_pbx_account_and_camera_separately(card_page):
    page = card_page
    page.evaluate("""() => {
      card._settingsOpen = true;
      window.settings = patch => { Object.assign(card._accountSnapshot,patch);card._render(); };
      settings({browser_video_enabled:false,capabilities:['audio'],video_camera_send_enabled:true});
    }""")
    hint = page.locator(".browser-video-hint")
    camera = page.get_by_role("checkbox", name="Invia video", exact=True)
    assert "Abilita il video SIP per i client browser" in hint.inner_text(timeout=1500)
    assert not camera.is_visible()
    page.evaluate("settings({browser_video_enabled:true})")
    assert "Consenti videochiamate" in hint.inner_text()
    page.evaluate("settings({capabilities:['audio','video'],video_camera_send_enabled:false})")
    assert "automaticamente" in hint.inner_text() and not camera.is_visible()
    page.evaluate("settings({video_camera_send_enabled:true})")
    assert "solo" in hint.inner_text() and camera.is_visible()


def test_call_notices_follow_readable_conference_paging_and_busy_occurrences(card_page):
    page = card_page
    page.evaluate("""async () => {
      const {voipStackEngine: engine}=await import('/voip-stack-engine.js?v=dev');
      Object.assign(card._accountSnapshot,{state:'in_call',direction:'incoming',call_id:'talk',
        generation:4,caller:'Famiglia'});
      window.line = patch => {
        engine._phoneStateRevision = 1;
        engine._phoneStates.set('desk',{endpoint_id:'desk',calls:[
          {id:'talk',generation:4,direction:'incoming',state:'confirmed',...patch}]});
        engine._publishPhoneState({kind:'delta'});
      };
      line({conference_count:3,conference_peers:['Casa']});
      window.busy = endpoint => engine._onBusEvent({event_type:'voip_stack.call',
        data:{state:'busy',pbx_phase:'terminated',reason:'busy',dest_endpoint_id:endpoint,caller:'Citofono',
          call_id:'rejected',generation:5}});
    }""")
    reason = page.locator(".status-reason")
    assert reason.inner_text() == "Partecipanti 3 · Casa"
    page.evaluate("line({conference_count:1,conference_peers:[]})")
    assert reason.inner_text() == "Sei l'unica persona in conferenza"
    page.evaluate("line({paging_speaker:'Porta $&'})")
    assert reason.inner_text() == "Porta $&"
    page.evaluate("line({generation:3,paging_speaker:'Old'});busy('other')")
    assert not reason.is_visible()
    page.evaluate("busy('desk')")
    assert reason.inner_text() == "Chiamata persa mentre eri occupato · Citofono"
    assert page.evaluate("card._accountSnapshot.call_id") == "talk"
    page.evaluate("card._accountSnapshot.generation++;card._render()")
    assert not reason.is_visible()


def test_second_phone_in_the_same_document_explains_the_busy_browser_in_italian(card_page):
    page = card_page
    page.evaluate("""() => {
      __voipStackEngine._localMediaResources.set("other", {callId:"existing",generation:1});
      card._render();
    }""")
    assert page.locator(".status-reason").inner_text() == "In questo browser è già in corso un'altra chiamata."
    assert page.get_by_role("button", name="Chiama", exact=True).is_disabled()


@pytest.mark.parametrize(("language", "key", "label"), [
    ("it", "phone_busy", "Kitchen $& · Occupato"),
    ("en", "phone_busy", "Kitchen $& · Busy"),
    ("it", "route_not_found", "Numero non trovato"),
    ("en", "route_not_found", "Number not found"),
])
def test_call_failure_uses_translated_reason_without_ha_validation_prefix(card_page, language, key, label):
    page = card_page
    page.evaluate("""async ([language, key]) => {
      card._hass.language = language;
      card._getDeviceInfo = async () => card._activeDeviceInfo;
      card._startAccountCall = async () => {
        throw {code:"service_validation_error", translation_domain:"voip_stack",
          translation_key:key, translation_placeholders:{phone:"Kitchen $&"},
          message:"Validation error: "+key};
      };
      await card._startCall("Kitchen");
    }""", [language, key])
    assert page.evaluate("card._errorMsg") == label


def test_call_status_follows_the_answering_mailbox_and_respects_card_diagnostics(card_page):
    page = card_page
    page.evaluate("""async () => {
      const {voipStackEngine: engine} = await import('/voip-stack-engine.js?v=dev');
      engine.statsText = () => 'Sent 123';
      card._hasBrowserAudioPath = () => true;
      card._accountStateLoaded = true;
      Object.assign(card._accountSnapshot, {state:'in_call', call_id:'talk', generation:2,
        direction:'outgoing', debug_mode:true, peer_name:'Alex', callee:'Alex'});
      card._render();
    }""")
    status = page.get_by_role("status")
    stats = page.locator(".stats")
    assert status.inner_text().strip() == "In chiamata con Alex"
    assert not stats.text_content()
    page.evaluate("""() => {
      Object.assign(card._accountSnapshot, {owner:'voicemail', callee:'Studio $&'});
      card.config.show_extended_info = true;
      card._render();
    }""")
    assert status.inner_text().strip() == "Segreteria di Studio $&"
    assert stats.text_content() == "Sent 123"


def test_a_page_opened_before_an_update_asks_to_be_refreshed_only_while_idle(card_page):
    page = card_page
    page.goto("http://cold.test/")
    page.evaluate("""async () => {
      await import('/voip-stack-card.js?v=2027.1.0-1700000000');
      const ready=[]; window.build='2027.1.0-1700000000';
      window.reconnect=build=>{window.build=build;ready.forEach(done=>done());card.hass={...card._hass};};
      const card=window.card=document.createElement('voip-stack-card');
      card.style.cssText='display:block;width:340px;height:420px';
      card.config={mode:'sip_account',device_id:'desk-device',name:'Ingresso'};
      card._activeDeviceInfo={device_id:'desk-device',endpoint_id:'desk',name:'Ingresso'};
      window.show=state=>{card._accountSnapshot={state,enabled:true,call_id:state==='idle'?'':'one',
        device_id:'desk-device',endpoint_id:'desk',can_control:true};card._accountStateLoaded=true;card._render();};
      const connection={addEventListener:(name,done)=>{if(name==='ready')ready.push(done)},
        removeEventListener(){},subscribeMessage:async()=>()=>{},subscribeEvents:async()=>()=>{},
        sendMessagePromise:async request=>request.type==='voip_stack/list_devices'
          ? {devices:[],entity_ids:{phonebook:null},frontend_build:window.build} : {}};
      document.body.append(card);
      card.hass={language:'it',user:{is_admin:true},config:{},states:{},entities:{},connection,
        callWS:async()=>({}),callService:async()=>{}};
      await card._sharedEntityIds._pending; show('idle');
    }""")
    notice = page.locator(".outdated")
    assert notice.is_hidden()
    page.evaluate("reconnect('2027.1.0-1800000000')")
    page.wait_for_function("card._sharedEntityIds.build.endsWith('1800000000')")
    page.evaluate("show('idle')")
    assert notice.inner_text() == "Stai usando una versione precedente della card. Aggiorna la pagina o svuota la cache."
    box, outer = notice.bounding_box(), page.locator("ha-card").bounding_box()
    assert box["y"] + box["height"] <= outer["y"] + outer["height"]
    for state in ("calling", "ringing", "in_call", "held"):
        page.evaluate(f"show('{state}')")
        assert notice.is_hidden(), state
    page.evaluate("show('idle')")
    assert notice.is_visible()
    # A hand-written resource address carries no build, so it never asks for a refresh.
    assert page.evaluate("['dev','1','2027.1.0'].every(build=>!card._sharedEntityIds.outdated(build))")


def test_a_phonebook_that_changes_during_a_search_is_read_again_and_a_failure_is_named(card_page):
    page = card_page
    page.evaluate(ROUTES)
    page.evaluate("""() => {
      const ask = card._hass.callWS; window.errors = [];
      card._hass.callWS = async request => {
        if (request.type === 'voip_stack/phonebook/search' && errors.length) {
          asked.push(request); throw {code: errors.shift()};
        }
        return ask(request);
      };
      window.look = async query => { rules.busy.search(query, 'phonebook'); await new Promise(done => setTimeout(done, 300)); await settled(); return rows(rules.busy); };
      rules.busy.open('phonebook');
    }""")
    page.evaluate("settled()")
    page.evaluate("errors.push('phonebook_changed')")
    assert page.evaluate("look('verdi')")[0].startswith("office-building | Studio Verdi")
    assert page.evaluate("asked.filter(request => request.query === 'verdi').length") == 2
    page.evaluate("errors.push('phonebook_changed', 'phonebook_changed')")
    assert page.evaluate("look('studio')") == ["alert-circle-outline | Impossibile caricare i contatti."]
    page.evaluate("errors.push('unknown_error')")
    assert page.evaluate("look('stud')") == ["alert-circle-outline | Impossibile caricare i contatti."]
    # Opening the list again starts from a clean answer.
    page.evaluate("rules.busy.close()")
    page.evaluate("rules.busy.open('phonebook')")
    page.evaluate("settled()")
    assert page.evaluate("look('studio')")[0].startswith("office-building | Studio Verdi")


LINES = """async () => {
  const trunk = (id, name) => ({id, name, model:'SIP trunk', identifiers:[['voip_stack', 'trunk:' + id]]});
  card._hass.devices = {main:trunk('main', 'Principale'), direct:trunk('direct', 'Diretta')};
  card._rosterEntries = [{id:'desk', name:'Casa', extension:'101',
    metadata:{device_id:'desk-device', endpoint_id:'desk', endpoint_kind:'sip_account', call_policy:{}}}];
  window.asked = [];
  window.answer = {endpoint_id:'desk', selected:'main', lines:[
    {id:'direct', name:'Diretta', available:true, direct_number:true},
    {id:'backup', name:'Riserva', available:false, direct_number:false},
    {id:'main', name:'Principale', available:true, direct_number:false}]};
  card._hass.callWS = async request => {
    if (request.type !== 'voip_stack/outgoing_lines') return {children:[]};
    asked.push(request);
    return structuredClone(answer);
  };
  const {voipStackEngine:engine} = await import('/voip-stack-engine.js?v=dev');
  window.placed = [];
  engine.originatePhone = async (owner, target, context) => {
    placed.push([target.name, context.trunkId, context.directNumber]);
    return {state:'idle'};
  };
  card._render();
}"""


def test_advanced_chooses_the_line_and_number_of_the_next_call_only(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate(LINES)
    advanced, line = page.get_by_text("Avanzate", exact=True), page.get_by_role("combobox", name="Trunk SIP in uscita")
    direct = page.get_by_role("checkbox", name="Usa il mio numero diretto")
    call = page.get_by_role("button", name="Chiama", exact=True)

    def dial(number):
        page.evaluate("number => {card._accountKeypadOpen=true; card._accountManualTarget=number; card._render()}", number)

    dial("0551")
    expect(advanced).to_be_visible()
    assert page.evaluate("asked") == []
    call.click()
    page.wait_for_function("placed.length === 1 && !card._starting")
    dial("0552")
    advanced.click()
    expect(line).to_have_value("main")
    expect(direct).to_be_hidden()
    assert page.evaluate("asked") == [{"type": "voip_stack/outgoing_lines", "device_id": "desk-device"}]
    expect(line.locator("option")).to_have_text(["Diretta", "Riserva · Non disponibile", "Principale"])
    line.select_option("direct")
    expect(direct).to_be_checked()
    call.click()
    page.wait_for_function("placed.length === 2 && !card._starting")
    dial("0553")
    expect(line).to_be_hidden()
    advanced.click()
    expect(line).to_have_value("main")
    line.select_option("direct")
    direct.uncheck()
    call.click()
    page.wait_for_function("placed.length === 3 && !card._starting")
    dial("0554")
    call.click()
    page.wait_for_function("placed.length === 4")
    assert page.evaluate("placed") == [
        ["0551", None, None], ["0552", "direct", None], ["0553", "direct", False], ["0554", None, None]]


def test_advanced_appears_only_when_a_call_has_something_to_choose(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate(LINES)
    advanced = page.get_by_text("Avanzate", exact=True)
    expect(advanced).to_be_visible()
    page.evaluate("delete card._hass.devices.main; card._render()")
    expect(advanced).to_be_hidden()
    page.evaluate("card._rosterEntries[0].metadata.call_policy={outbound_caller_id:'061020310'}; card._render()")
    expect(advanced).to_be_visible()
    page.evaluate("card._accountSnapshot={...card._accountSnapshot,can_control:false}; card._render()")
    expect(advanced).to_be_hidden()
    page.evaluate("""card._accountSnapshot={...card._accountSnapshot,can_control:true};
      card._hass.callWS=async()=>{throw Error('Connection lost')}; card._render()""")
    advanced.click()
    expect(page.get_by_text("Connection lost")).to_be_visible()
    page.evaluate("card._hass.devices={}; card._render()")
    expect(advanced).to_be_hidden()
