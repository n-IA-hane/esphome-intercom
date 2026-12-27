"""Reconfigure a mounted Dashboard while its real embedded phone has focus."""

import pytest

from .test_frontend_popup_browser import popup_page as popup_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


@pytest.fixture
def dashboard(popup_page):
    page = popup_page
    page.evaluate("""async () => {
      const phones=['Desk','Office'].map(name=>({...phone,name,kind:'sip_account',
        device_id:name+'-device',endpoint_id:name,state:'idle',availability:'available',calls:[]}));
      const resolve=request=>phones.find(p=>p.device_id===request.device_id ||
        (!request.device_id && p.endpoint_id===request.endpoint_id));
      const state=p=>({...current,device_id:p.device_id,endpoint_id:p.endpoint_id,name:p.name});
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='voip_stack/list_devices')return {devices:phones,entity_ids:{}};
        if(request.type==='voip_stack/resolve_device')return resolve(request);
        if(request.type==='voip_stack/account_state')return state(resolve(request));
        return send(request);
      };
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(callback,request)=>{
        if(!['voip_stack/subscribe_phone_states','voip_stack/subscribe_account_state',
             'voip_stack/subscribe_browser_terminal'].includes(request.type))return subscribe(callback,request);
        const record={callback,request,active:true};streams.push(record);
        const p=resolve(request);
        const initial=request.type==='voip_stack/subscribe_phone_states'?
          {kind:'snapshot',revision:1,phones}:request.type==='voip_stack/subscribe_account_state'?
          state(p):{endpoint_id:p.endpoint_id,renew_after:60};
        queueMicrotask(()=>callback(initial));
        return()=>{record.active=false;};
      };
      let revision=1;
      window.renameDesk=()=>{
        phones[0]={...phones[0],name:'Reception',endpoint_id:'Reception'};
        hass={...hass,entities:{}};
        dashboard.hass=hass;
        for(const {active,request,callback} of streams)
          if(active&&request.type==='voip_stack/subscribe_phone_states')
            callback({kind:'snapshot',revision:++revision,phones});
      };
      window.incoming=name=>{
        const p=phones.find(row=>row.name===name);
        const call={id:name+'-call',generation:3,state:'early',direction:'incoming',peer_name:'Guest'};
        for(const {active,request,callback} of streams)if(active){
          if(request.type==='voip_stack/subscribe_phone_states')
            callback({kind:'delta',revision:++revision,phones:[{...p,state:'ringing',calls:[call]}]});
          if(request.type==='voip_stack/subscribe_account_state'&&resolve(request)===p)
            callback({...state(p),state:'ringing',direction:'incoming',call_id:call.id,
              generation:3,sequence:2,revision:2,can_answer:true,can_control:true,peer_name:'Guest'});
        }
      };
      await import('/voip-stack-card.js');
      await import('/voip-stack-dashboard-card.js');
      window.dashboard=document.createElement('voip-stack-dashboard-card');
      dashboard.setConfig({device_id:'Desk-device'});
      document.body.append(dashboard);
      root.provideHass(dashboard);
    }""")
    page.wait_for_function("dashboard._phoneView?._accountSnapshot?.endpoint_id==='Desk'")
    return page


@pytest.mark.parametrize("open_options", [False, True])
def test_rebind_phone_keeps_controls_and_incoming_call_on_the_selected_account(dashboard, open_options):
    from playwright.sync_api import expect

    page = dashboard
    options = page.locator(".dashboard-header .options")
    if open_options:
        options.click()
        options.click()
    options.focus()
    # Some browsers preserve focus across a synchronous disable/enable cycle.
    # Both accounts support these controls, including during the handoff.
    page.evaluate("""() => {
      window.disabledControls = [];
      const observer = new MutationObserver(changes => {
        for (const change of changes) disabledControls.push(change.target.title);
      });
      for (const control of [dashboard._els.options, dashboard._els.keypad])
        observer.observe(control, {attributeFilter:['disabled']});
    }""")
    for owner in ("Office", "Desk", "Office"):
        page.evaluate("""name=>{
          dashboard.setConfig({device_id:name+'-device'});
          dashboard.hass=hass;
        }""", owner)
        page.wait_for_function("name=>dashboard._ownerSnapshot?.endpoint_id===name", arg=owner)
        assert page.evaluate("dashboard._phoneView._accountSnapshot?.endpoint_id") == owner
        expect(options).to_be_enabled()
        expect(options).to_be_focused()
        expect(page.locator(".dashboard-header .keypad")).to_be_enabled()
        assert page.evaluate("disabledControls") == []
    page.evaluate("incoming('Office')")
    expect(page.locator(".owner-call .answer")).to_be_visible()
    assert page.evaluate("dashboard._phoneView._accountSnapshot.call_id") == "Office-call"
    assert page.evaluate("mics") == 0


def test_renamed_account_keeps_its_device_and_rebinds_the_embedded_phone(dashboard):
    page = dashboard
    options = page.locator(".dashboard-header .options")
    options.click()
    options.click()
    page.evaluate("renameDesk()")
    page.wait_for_function("dashboard._ownerSnapshot?.endpoint_id==='Reception'")
    page.evaluate("incoming('Reception')")
    page.wait_for_function("dashboard._ownerSnapshot?.call_id==='Reception-call'")
    assert page.evaluate("dashboard._phoneView.config.device_id") == "Desk-device"
    assert page.evaluate("dashboard._phoneView._accountSnapshot?.endpoint_id") == "Reception"
    assert page.evaluate("dashboard._phoneView._accountSnapshot.call_id") == "Reception-call"
    assert page.evaluate("mics") == 0


def test_audio_codec_follows_the_browser_when_the_dashboard_changes_account(dashboard):
    from playwright.sync_api import expect

    page = dashboard
    options = page.locator(".dashboard-header .options")
    options.click()
    codec = page.get_by_role("combobox", name="Audio codec", exact=True)
    expect(codec).to_have_value("pcm")
    codec.select_option("opus")
    options.click()
    page.evaluate("dashboard.setConfig({device_id:'Office-device'});dashboard.hass=hass")
    page.wait_for_function("dashboard._phoneView._accountSnapshot?.endpoint_id==='Office'")
    options.click()
    expect(codec).to_have_value("opus")
    assert page.evaluate("JSON.parse(localStorage.voip_stack_media_devices_v1).audio_codec") == "opus"
    assert page.evaluate("!('audio_codec' in dashboard._config) && !('audio_codec' in dashboard._phoneView.config)")
    assert page.evaluate("mics") == 0


def test_press_on_an_extension_cannot_switch_the_calling_account_on_the_same_device(dashboard):
    page = dashboard
    page.evaluate("""async () => {
      const {voipStackEngine} = await import('/voip-stack-engine.js?v=dev');
      window.origins = [];
      voipStackEngine.dashboardStartCall = async owner => origins.push(owner.endpoint_id);
    }""")
    button = page.locator('[data-key="endpoint:Office"] .tile-main')
    button.focus()
    page.keyboard.down("Space")
    page.evaluate("renameDesk()")
    page.wait_for_function("dashboard._phoneView?._accountSnapshot?.endpoint_id==='Reception'")
    page.keyboard.up("Space")
    assert page.evaluate("origins") == []
    button.press("Space")
    assert page.evaluate("origins") == ["Reception"]


def test_language_change_keeps_one_dashboard_and_an_operable_focused_header(dashboard):
    from playwright.sync_api import expect

    page = dashboard
    options = page.locator(".dashboard-header .options")
    options.click()
    options.click()
    options.focus()
    page.evaluate("""()=>{
      window.originalPhone=dashboard._phoneView;
      window.initialStreams=streams.length;
    }""")
    for language, label, heading in (("it", "Opzioni", "Interni (1)"), ("en", "Options", "Extensions (1)")):
        page.evaluate("language=>{hass={...hass,language};dashboard.hass=hass}", language)
        expect(page.locator(".dashboard-header")).to_have_count(1)
        expect(page.locator("#dashboard-internals-heading")).to_have_text(heading)
        expect(options).to_have_accessible_name(label)
        expect(options).to_be_focused()
        assert page.evaluate("dashboard._phoneView===originalPhone")
        assert page.evaluate("streams.length===initialStreams")
        page.keyboard.press("Enter")
        expect(options).to_have_attribute("aria-expanded", "true")
        page.keyboard.press("Enter")
        expect(options).to_have_attribute("aria-expanded", "false")
    assert page.evaluate("mics") == 0


def test_language_change_restores_keypad_selection_only_for_the_same_phone(dashboard):
    from playwright.sync_api import expect

    page = dashboard
    assert page.evaluate("dashboard.shadowRoot.activeElement===null")
    page.locator(".dashboard-header .keypad").click()
    field = page.locator("voip-stack-card .keypad-input")
    field.fill("012345")
    field.evaluate("input=>input.setSelectionRange(1,4,'backward')")
    page.evaluate("hass={...hass,language:'it'};dashboard.hass=hass")
    expect(field).to_have_accessible_name("Numero, nome o URI SIP")
    expect(field).to_be_focused()
    assert field.evaluate("i=>[i.selectionStart,i.selectionEnd,i.selectionDirection]") == [1, 4, "backward"]
    page.keyboard.type("9")
    expect(field).to_have_value("0945")
    page.evaluate("""()=>{
      dashboard.setConfig({device_id:'Office-device'});
      hass={...hass,language:'en'};
      dashboard.hass=hass;
    }""")
    page.wait_for_function("dashboard._phoneView._accountSnapshot?.endpoint_id==='Office'")
    expect(field).not_to_be_focused()
