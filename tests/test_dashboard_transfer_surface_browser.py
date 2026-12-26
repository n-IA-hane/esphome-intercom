"""The real card keeps its transfer form usable inside the Dashboard."""

import re
import pytest

from .test_frontend_popup_browser import popup_page as popup_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


def test_idle_dashboard_owner_can_open_existing_voicemail(popup_page):
    from playwright.sync_api import expect

    page = popup_page
    page.evaluate("""async () => {
      phone={...phone,kind:'sip_account',state:'idle',availability:'available',calls:[],
        mailbox:{enabled:true,waiting:true,new:1,old:0}};
      current={...current,voicemail:{available:true,enabled:true,new:1,old:0,total:1}};
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='voip_stack/resolve_device')return phone;
        if(request.type==='voip_stack/voicemail/list')return {unread:1,total:1,
          messages:[{id:'saved-message',caller:'Mailbox caller',created_at:1700000000,duration:6,read:false}]};
        return send(request);
      };
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(callback,request)=>{
        if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
        const record={callback,request,active:true};streams.push(record);
        queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[phone]}));
        return()=>{record.active=false;};
      };
      await import('/voip-stack-card.js');await import('/voip-stack-dashboard-card.js');
      window.host=document.createElement('voip-stack-dashboard-card');
      host.setConfig({device_id:phone.device_id});document.body.append(host);root.provideHass(host);
    }""")
    page.wait_for_function("host._phoneView?._accountSnapshot?.voicemail?.new===1")
    mailbox = page.locator("voip-stack-dashboard-card").get_by_role("button", name="Voicemail", exact=True)
    expect(mailbox).to_be_visible()
    expect(mailbox.locator(".header-mail-count")).to_have_text("1")
    expect(mailbox.locator(".header-mail-count")).to_be_visible()
    assert mailbox.evaluate("node=>node.parentElement.classList.contains('header-tools')")
    assert mailbox.evaluate("node=>node.nextElementSibling.getAttribute('aria-label')==='Keypad'")
    assert page.evaluate("host._els.phoneHost.hidden")
    mailbox.click()
    expect(page.locator("voip-stack-dashboard-card").get_by_role("button", name=re.compile("^Listen: Mailbox caller"))).to_be_visible()
    dashboard = page.locator("voip-stack-dashboard-card")
    expect(dashboard.locator(".dashboard-header")).to_be_hidden()
    dashboard.get_by_role("button", name=re.compile("^Voicemail: Mailbox caller")).click()
    expect(dashboard.get_by_role("article").get_by_role("button", name="Delete", exact=True)).to_be_visible()
    dashboard.get_by_role("button", name="Return", exact=True).click()
    dashboard.get_by_role("button", name="Return", exact=True).click()
    page.wait_for_function("host._els.phoneHost.hidden")
    mailbox.click()
    expect(page.locator("voip-stack-dashboard-card").get_by_role("button", name=re.compile("^Listen: Mailbox caller"))).to_be_visible()
    assert page.evaluate("services") == []
    assert page.evaluate("mics") == 0
    page.evaluate("push({voicemail:{available:true,enabled:true,new:0,old:0,total:0}})")
    expect(mailbox).to_be_hidden()
    page.wait_for_function("host._els.phoneHost.hidden")



def test_esp_account_mailbox_call_has_header_hangup(popup_page):
    from playwright.sync_api import expect

    page = popup_page
    page.evaluate("""async () => {
      const account={...phone,kind:'sip_account',state:'idle',availability:'available',calls:[]};
      phone={...account,device_id:'esp-hardware',account_device_id:account.device_id,
        hardware_device_id:'esp-hardware'};
      current={...current,voicemail:{available:true,enabled:true,new:0,old:1,total:1}};
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='voip_stack/list_devices')return {devices:[account],entity_ids:{}};
        if(request.type==='voip_stack/resolve_device')return account;
        return send(request);
      };
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(callback,request)=>{
        if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
        const record={callback,request,active:true};streams.push(record);
        queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[phone]}));
        return()=>{record.active=false;};
      };
      await import('/voip-stack-card.js');await import('/voip-stack-dashboard-card.js');
      window.host=document.createElement('voip-stack-dashboard-card');
      host.setConfig({device_id:account.device_id});document.body.append(host);root.provideHass(host);
    }""")
    page.wait_for_function("host._phoneView?._accountSnapshot?.voicemail?.total===1")
    assert page.evaluate("!host._tiles.has('endpoint:browser:desk')")
    page.evaluate("""()=>{
      push({state:'in_call',call_id:'mailbox-call',generation:3,can_control:true,
        direction:'outgoing',peer_name:'Voicemail Desk'});
      phone={...phone,state:'in_call',calls:[{id:'mailbox-call',generation:3,
        state:'confirmed',direction:'outgoing',peer_name:'Voicemail Desk'}]};
      for(const r of streams)if(r.active&&r.request.type==='voip_stack/subscribe_phone_states')
        r.callback({kind:'delta',revision:2,phones:[phone]});
    }""")
    dashboard=page.locator('voip-stack-dashboard-card')
    expect(dashboard.locator('.owner-call')).to_be_visible()
    expect(dashboard.locator('.call-peer')).to_have_text('Voicemail Desk')
    dashboard.get_by_role('button',name='Hang up',exact=True).click()
    page.wait_for_function("services.some(x=>x.service==='hangup')")
    action=page.evaluate("services.find(x=>x.service==='hangup').data")
    assert action['device_id']=='desk-device'
    assert action['call_id']=='mailbox-call'
    assert action['expected_generation']==3


def mount_active_call(page, embedded):
    page.evaluate("""async embedded => {
      phone={...phone,kind:'sip_account',state:'in_call',availability:'available',
        calls:[{id:'active-call',generation:7,state:'confirmed',direction:'outgoing',peer_name:'Peer'}]};
      current={...current,state:'in_call',call_id:'active-call',generation:7,
        can_control:true,can_attach_media:false,peer_name:'Peer',parking:{enabled:true,video_supported:true}};
      window.transfers=[];window.parks=[];
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='voip_stack/resolve_device')return phone;
        if(request.type==='call_service'&&request.service==='park'){
          parks.push(request);return {response:{slot:'701'}};
        }
        if(request.type==='call_service'&&request.service==='transfer'){
          transfers.push(request);return {response:{success:true,status:200}};
        }
        return send(request);
      };
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(callback,request)=>{
        if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
        const record={callback,request,active:true};streams.push(record);
        queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[phone]}));
        return()=>{record.active=false;};
      };
      await import('/voip-stack-card.js');await import('/voip-stack-dashboard-card.js');
      window.host=document.createElement(embedded?'voip-stack-dashboard-card':'voip-stack-card');
      host.setConfig({mode:'sip_account',device_id:phone.device_id});
      document.body.append(host);root.provideHass(host);
      window.embedded=embedded;
    }""", embedded)
    page.wait_for_function("(embedded?host._phoneView:host)?._accountSnapshot?.call_id==='active-call'")
    page.evaluate("""() => {
      window.card=embedded?host._phoneView:host;
      card._accountTargets=()=>[{id:'other',username:'other',endpoint_kind:'sip_account',
        device_id:'other-device',name:'Other'}];card._render();
    }""")


@pytest.mark.parametrize("width,height", [(1101, 622), (360, 740)])
def test_dashboard_video_options_use_the_whole_scroll_surface(popup_page, tmp_path, width, height):
    page = popup_page
    page.set_viewport_size({"width": width, "height": height})
    mount_active_call(page, True)
    page.evaluate("""() => {
      host.style.cssText = "width:calc(100vw - 32px);height:calc(100vh - 80px)";
      card._syncNativeCameraCard = () => true;
      card._render();
    }""")
    page.wait_for_function("host._els.card.classList.contains('video-mode')")
    page.locator("voip-stack-card .settings-btn[aria-controls='voip-settings-panel']").click()
    page.wait_for_function("host._els.card.classList.contains('options-mode')")
    page.evaluate("""() => {
      for (const section of card._els.settingsPanel.querySelectorAll("details")) section.open = true;
    }""")
    page.screenshot(path=str(tmp_path / f"options-{width}.png"))
    sizes = page.evaluate("""() => {
      const outer = host._els.card, inner = card._els.card;
      return [inner.clientHeight, inner.scrollHeight, outer.clientHeight, outer.scrollHeight];
    }""")
    assert sizes[1] <= sizes[0] + 1, sizes
    assert sizes[3] > sizes[2], sizes
    page.mouse.move(width // 2, height - 130)
    page.mouse.wheel(0, 120)
    page.wait_for_function("host._els.card.scrollTop > 0")
    assert page.evaluate("card._els.card.scrollTop") == 0
    page.evaluate("host._els.card.scrollTop=host._els.card.scrollHeight")
    assert page.evaluate("""() => Math.abs(host._els.card.getBoundingClientRect().bottom -
      card._els.settingsPanel.getBoundingClientRect().bottom) < 40""")
    page.get_by_role("button", name="Options", exact=True).first.click()
    page.wait_for_function("host._els.card.classList.contains('video-mode')")
    assert page.evaluate("card._els.card.clientHeight >= host._els.card.clientHeight-2")


@pytest.mark.parametrize("embedded", [False, True])
@pytest.mark.parametrize("finish", ["cancel", "submit", "terminated", "park"])
def test_transfer_form_survives_visible_control_click(popup_page, tmp_path, embedded, finish):
    from playwright.sync_api import expect

    page = popup_page
    mount_active_call(page, embedded)
    card = page.locator("voip-stack-card")
    if finish == "park":
        expect(card.get_by_role("button", name="Park call", exact=True)).to_be_visible()
        if embedded:
            expect(page.get_by_role("region", name="Extensions (0)", exact=True)).to_be_visible()
            expect(card.get_by_role("button", name="Hang up call", exact=True)).to_be_hidden()
            expect(page.get_by_role("button", name="Hang up", exact=True)).to_have_count(1)
            expect(page.get_by_role("button", name="Call", exact=True)).to_have_count(0)
        box=card.get_by_role("button", name="Park call", exact=True).bounding_box()
        assert 0 <= box["x"] < 420 and box["x"] + box["width"] <= 420
        assert 0 <= box["y"] < 800 and box["y"] + box["height"] <= 800
        page.screenshot(path=str(tmp_path / "audio-call-controls-portrait.png"))
        card.get_by_role("button", name="Park call", exact=True).click()
        page.wait_for_function("parks.length===1")
        assert page.evaluate("parks[0].service_data") == {
            "device_id": "desk-device", "call_id": "active-call", "expected_generation": 7}
        return
    if embedded:
        page.locator("voip-stack-dashboard-card").get_by_role("button", name="Keypad", exact=True).first.click()
    card.get_by_role("button", name="Transfer call", exact=True).click()
    # Opening the form must preserve visibility before any transfer is sent.
    assert page.evaluate("transfers") == []
    expect(card.get_by_role("button", name="Transfer", exact=True)).to_be_visible()
    expect(card.get_by_role("combobox", name="Destination", exact=True)).to_be_visible()
    card.get_by_role("combobox", name="Destination", exact=True).select_option("other")
    if finish == "submit":
        card.get_by_role("button", name="Transfer", exact=True).click()
        page.wait_for_function("transfers.length===1&&!card._transferDraft")
        assert page.evaluate("transfers[0].service_data") == {
            "device_id": "desk-device", "call_id": "active-call", "destination": "other",
            "expected_generation": 7}
    elif finish == "cancel":
        card.get_by_role("button", name="Cancel transfer", exact=True).click()
        assert page.evaluate("card._transferDraft") is None
        assert page.evaluate("transfers") == []
    else:
        page.evaluate("""() => {
          push({state:'idle',can_attach_media:false,terminal_reason:'remote_hangup'});
          phone={...phone,state:'idle',calls:[]};
          for(const record of streams){
            if(record.active&&record.request.type==='voip_stack/subscribe_phone_states'){
              record.callback({kind:'delta',revision:2,phones:[phone]});
            }
          }
        }""")
        page.wait_for_function("!card._transferDraft")
        expect(card.get_by_role("button", name="Transfer", exact=True)).to_be_hidden()
        assert page.evaluate("transfers") == []
    if embedded:
        assert page.evaluate("host._phonePresentation.transfer") is False
        if page.evaluate("host._phonePresentation.keypad"):
            page.locator("voip-stack-dashboard-card").get_by_role("button", name="Keypad", exact=True).first.click()
        assert page.evaluate("host._els.phoneHost.hidden") is (finish == "terminated")
        assert page.evaluate("host._els.scroller.hidden") is False
    assert page.evaluate("mics") == 0
