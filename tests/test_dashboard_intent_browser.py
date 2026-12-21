"""Activate the destination or incoming call the operator actually pressed."""

import pytest

from .test_dashboard_card_runtime import dashboard_page as dashboard_page
from .test_frontend_popup_browser import popup_page as popup_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


@pytest.mark.parametrize("surface", ["header", "details", "reused-id"])
def test_embedded_answer_keeps_the_selected_call_when_the_account_is_ahead(popup_page, surface):
    page = popup_page
    page.evaluate("""async surface => {
      const first={id:'a',generation:7,state:'early',direction:'incoming',peer_name:'First caller'};
      const next={...first,id:surface==='reused-id'?'a':'b',generation:8,peer_name:'Next caller'};
      phone={...phone,kind:'sip_account',state:'ringing',availability:'available',
        calls:surface==='details'?[first,next]:[first]};
      current={...current,state:'ringing',direction:'incoming',role:'callee',
        call_id:next.id,generation:next.generation,dial_id:18,peer_name:next.peer_name,
        can_answer:true,can_control:true,can_attach_media:false,auto_answer:false};
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='voip_stack/resolve_device')return phone;
        if(request.type==='call_service'){services.push(request);return {};}
        return send(request);
      };
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(callback,request)=>{
        if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
        queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[phone]}));
        return()=>{};
      };
      await import('/voip-stack-card.js');
      await import('/voip-stack-dashboard-card.js');
      window.dashboard=document.createElement('voip-stack-dashboard-card');
      dashboard.setConfig({device_id:phone.device_id});document.body.append(dashboard);root.provideHass(dashboard);
    }""", surface)
    page.wait_for_function("dashboard._phoneView?._accountSnapshot?.generation===8 && !dashboard._els.answer.hidden")
    assert page.locator(".owner-call .call-peer").inner_text() == "First caller"
    if surface == "details":
        page.locator(".more-calls").click()
        page.locator(".details-row").filter(has_text="First caller").get_by_role("button", name="Answer").click()
    else:
        page.locator(".owner-call .answer").click()
    page.wait_for_function("!dashboard._pending && !dashboard._phoneView._starting")
    assert page.evaluate("services.map(row=>row.service)") == []
    assert page.evaluate("mics") == 0


def _press(page, button, method):
    button.scroll_into_view_if_needed()
    if method == "space":
        button.focus()
        page.keyboard.down("Space")
        return lambda: page.keyboard.up("Space")
    box = button.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    if method == "touch":
        cdp = page.context.new_cdp_session(page)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
        return lambda: cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    page.mouse.move(x, y)
    page.mouse.down()
    return page.mouse.up


@pytest.mark.parametrize("method,action", [
    ("mouse", "answer"), ("touch", "answer"), ("space", "answer"), ("touch", "answer-video"),
    ("mouse-space", "answer"), ("touch", "leg"), ("touch", "pickup-list"),
    ("touch", "decline"), ("mouse", "hangup"), ("touch", "pickup"), ("touch", "details"),
])
def test_control_does_not_follow_a_replacement_call_during_a_press(dashboard_page, method, action):
    page = dashboard_page
    page.set_default_timeout(3000)
    page.evaluate("""action=>{
      const selected=action.startsWith('pickup')?'kitchen':'studio';
      const original=fixture.phones.find(p=>p.endpoint_id===selected);
      const owner=fixture.phones.find(p=>p.endpoint_id==='studio');
      const other={...original.calls[0],id:'other',generation:15,peer_name:'Other'};
      const pickup=action.startsWith('pickup');
      window.offer=step=>{
        const gen=['leg','pickup-list'].includes(action)?7:step;
        const call={...original.calls[0],generation:gen,leg_id:'leg-'+(action==='leg'?step:gen),peer_name:'Caller '+gen,
          ...(action==='hangup'?{direction:'outgoing',state:'confirmed',pickup_available:false}:{})};
        const updated={...original,state:action==='hangup'?'in_call':'ringing',
          ...(action==='pickup-list'&&step===8?{device_id:'new-account'}:{}),
          calls:action==='details'||action==='pickup-list'?[call,other]:[call]};
        host.pushOwner({...ownerState,call_id:call.id,generation:gen,dial_id:gen+10,video_offered:true,
          direction:call.direction,state:updated.state,revision:step-5,sequence:step-5});
        host.push({kind:'delta',revision:step-6,removed:[],phones:pickup
          ?[{...owner,state:'idle',calls:[]},updated]:[updated]});
      };
      offer(7);
    }""", action)
    if action == "details":
        page.locator(".more-calls").click()
        button = page.locator(".details-row").first.get_by_role("button", name="Answer audio only")
    elif action.startswith("pickup"):
        button = page.locator('[data-key="endpoint:kitchen"] .pickup')
        if action == "pickup-list":
            button.click()
            button = page.locator(".details-row").first.get_by_role("button", name="Pick up")
    elif action == "leg":
        button = page.locator(".owner-call .answer")
    else:
        button = page.locator(".owner-call ." + action)
    release = _press(page, button, method)
    if method == "mouse-space":
        page.keyboard.down("Space")
    page.evaluate("offer(8)")
    if method == "mouse-space":
        page.keyboard.up("Space")
    release()
    assert page.evaluate("host.actions") == []
    # A new press on the actual replacement still works.
    button.click()
    assert len(page.evaluate("host.actions")) == 1


@pytest.mark.parametrize("change", ["target", "owner", "unrelated"])
def test_contact_press_rechecks_the_dial_address_and_calling_phone(dashboard_page, change):
    page = dashboard_page
    page.set_default_timeout(3000)
    page.evaluate("""()=>{
      const owner=fixture.phones.find(p=>p.endpoint_id==='studio');
      host.push({kind:'delta',revision:1,phones:[{...owner,state:'idle',calls:[]}],removed:[]});
    }""")
    button = page.locator('[data-key="contact:support"] .tile-main')
    release = _press(page, button, "touch")
    page.evaluate("""what=>{
      if(what==='target'){
        const attrs=hass.states['sensor.renamed_phonebook'].attributes;
        const roster=JSON.parse(attrs.roster_json);
        roster.contacts.find(c=>c.id==='support').number='+1 202-555-0199';
        attrs.roster_json=JSON.stringify(roster);card.hass={...hass};
      }else if(what==='owner'){
        card.setConfig({device_id:'reception-device'});
      }else{
        const phone=fixture.phones.find(p=>p.endpoint_id==='garage');
        host.push({kind:'delta',revision:2,phones:[{...phone,dnd:true}],removed:[]});
      }
    }""", change)
    release()
    actions = page.evaluate("host.actions")
    assert actions == ([["call", "studio-device", "Support desk"]] if change == "unrelated" else [])


def test_details_keep_the_focused_pickup_when_an_unrelated_extension_changes(dashboard_page):
    page = dashboard_page
    page.set_default_timeout(3000)
    page.evaluate("""()=>{
      const owner=fixture.phones.find(p=>p.endpoint_id==='studio');
      const kitchen=fixture.phones.find(p=>p.endpoint_id==='kitchen');
      const next={...kitchen.calls[0],id:'b',generation:8,leg_id:'leg-b',peer_name:'Second caller'};
      host.push({kind:'delta',revision:1,removed:[],phones:[
        {...owner,state:'idle',calls:[]},{...kitchen,calls:[kitchen.calls[0],next]}]});
    }""")
    page.locator('[data-key="endpoint:kitchen"] .pickup').click()
    button = page.locator(".details-row").filter(has_text="Second caller").get_by_role("button")
    button.focus()
    page.evaluate("""()=>{
      const phone=fixture.phones.find(p=>p.endpoint_id==='garage');
      host.push({kind:'delta',revision:2,phones:[{...phone,dnd:true}],removed:[]});
    }""")
    assert button.evaluate("b=>b.matches(':focus')")
    page.keyboard.press("Enter")
    assert page.evaluate("host.actions") == [["pickup", "studio-device", "kitchen-device", "b", 8]]
