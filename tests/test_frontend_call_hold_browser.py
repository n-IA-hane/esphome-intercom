"""Both call surfaces submit document-owned hold and resume without parking."""

import pytest

from .test_dashboard_transfer_surface_browser import mount_active_call
from .test_frontend_popup_browser import popup_page as popup_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


@pytest.mark.parametrize("embedded", [False, True], ids=["phone", "dashboard"])
@pytest.mark.parametrize("video", [False, True], ids=["audio", "video"])
def test_hold_and_resume_keep_call_identity_and_await_confirmation(popup_page, embedded, video):
    from playwright.sync_api import expect

    page = popup_page
    page.set_viewport_size({"width": 360, "height": 740})
    mount_active_call(page, embedded)
    page.evaluate("""video => {
      if (video) card._syncNativeCameraCard = () => true;
      const engine = __voipStackEngine;
      engine._endpointId = phone.endpoint_id;
      engine._callId = current.call_id;
      engine._callGeneration = current.generation;
      engine._localMediaResources.set(phone.endpoint_id, {callId:current.call_id,generation:current.generation});
      engine._ws = {readyState:WebSocket.OPEN};
      engine.resumeSession = async () => {};
      hass.callService=(domain,service,data)=>new Promise(resolve=>{
        services.push({domain,service,data});window.complete=resolve;
      });
      push({owns_media:true,media_owner:'self',can_attach_media:true,can_hold:true,can_resume:false,local_held:false});
    }""", video)
    card = page.locator("voip-stack-card")
    hold = card.get_by_role("button", name="Hold", exact=True)
    resume = card.get_by_role("button", name="Resume", exact=True)
    park = card.get_by_role("button", name="Park call", exact=True)
    expect(hold).to_be_visible()
    expect(park).to_be_visible()
    expect(resume).to_have_count(0)
    hold.click()
    expect(hold).to_be_disabled()
    expect(park).to_be_disabled()
    expect(resume).to_have_count(0)
    assert page.evaluate("services.length") == 1
    page.evaluate("""() => {
      push({local_held:true,can_hold:false,can_resume:true}); complete();
    }""")
    expect(resume).to_be_enabled()
    expect(park).to_be_hidden()
    assert page.evaluate("card._getEspState()") == "held"
    if embedded:
        expect(page.locator(".call-label")).to_have_text("On hold")
    expect(card.get_by_role("button", name="Call", exact=True)).to_have_count(0)
    assert page.evaluate("!card._els.hangupBtn.hidden")
    resume.click()
    expect(resume).to_be_disabled()
    page.evaluate("""() => {
      push({local_held:false,can_hold:true,can_resume:false}); complete();
    }""")
    expect(hold).to_be_enabled()
    expect(park).to_be_visible()
    actions = page.evaluate("services")
    assert [action["service"] for action in actions] == ["hold", "resume"]
    document_id = actions[0]["data"]["media_client_id"]
    assert document_id == page.evaluate("__voipStackEngine.mediaClientId")
    assert page.evaluate("__voipStackEngine.hasLocalMedia(current.call_id,phone.endpoint_id)")
    for action in actions:
        assert action["domain"] == "voip_stack"
        assert action["data"] == {
            "device_id": "desk-device", "call_id": "active-call",
            "expected_generation": 7, "media_client_id": document_id,
        }
    assert page.evaluate("[parks,transfers,mics]") == [[], [], 0]


def test_remote_hold_permissions_and_late_errors_never_control_a_successor(popup_page):
    from playwright.sync_api import expect

    page = popup_page
    mount_active_call(page, False)
    control = page.locator(".hold-control")
    expect(control).to_be_hidden()
    page.evaluate("push({state:'held',owns_media:true,can_hold:false,can_resume:false})")
    expect(control).to_be_hidden()
    page.evaluate("push({state:'in_call',owns_media:false,can_hold:true})")
    expect(control).to_be_hidden()
    page.evaluate("push({owns_media:true,can_control:false})")
    expect(control).to_be_hidden()
    page.evaluate("""() => {
      hass.language='it';
      hass.callService=()=>new Promise((resolve,reject)=>{window.fail=reject;});
      push({can_control:true});
    }""")
    expect(control).to_have_accessible_name("Attesa")
    control.click()
    expect(control).to_be_disabled()
    page.evaluate("push({generation:8,local_held:true,can_hold:false,can_resume:true})")
    expect(control).to_have_accessible_name("Riprendi")
    expect(control).to_be_enabled()
    page.evaluate("fail(new Error('old call failed'))")
    expect(page.locator("voip-stack-card .error")).to_be_empty()
    control.click()
    page.evaluate("fail(new Error('resume refused'))")
    expect(page.locator("voip-stack-card .error")).to_have_text("resume refused")
    expect(control).to_be_enabled()
    expect(control).to_have_accessible_name("Riprendi")
    page.evaluate("push({state:'idle',call_id:'active-call',generation:8,terminal_reason:'local_hangup'})")
    expect(control).to_be_hidden()


@pytest.mark.parametrize("embedded", [False, True])
def test_busy_caller_visible_over_video_then_idle_until_dismissed(popup_page, embedded):
    page = popup_page
    mount_active_call(page, embedded)
    page.evaluate("""() => {
      hass.language='it';
      card._syncNativeCameraCard=()=>true;
      card._render();
      window.busy = dest => __voipStackEngine._onBusEvent({event_type:'voip_stack.call',
        data:{state:'busy',pbx_phase:'terminated',reason:'busy',dest_endpoint_id:dest,
        caller:'Citofono',call_id:'rejected',generation:8}});
      busy("another");
    }""")
    notice = page.locator("voip-stack-card .status-reason")
    assert not notice.is_visible()
    page.evaluate("busy(phone.endpoint_id)")
    assert notice.is_visible()
    assert notice.inner_text() == "Chiamata persa mentre eri occupato · Citofono"
    assert page.evaluate("card._els.card.classList.contains('video-active')")
    page.evaluate("""() => {
      card._syncNativeCameraCard=()=>false;
      push({state:'idle',call_id:'active-call',terminal_reason:'local_hangup'});
      if(embedded) for(const r of streams) if(r.active&&r.request.type==='voip_stack/subscribe_phone_states')
        r.callback({kind:'delta',revision:2,phones:[{...phone,state:'idle',calls:[]}]});
    }""")
    line = page.locator(".notice") if embedded else notice
    assert line.is_visible()
    assert line.inner_text() == "Chiamata persa mentre eri occupato · Citofono"
    assert line.get_attribute("role") == "button"
    assert line.get_attribute("aria-live") == "polite"
    if embedded:
        line.click()
    else:
        line.press("Enter")
    assert line.get_attribute("role") == ("status" if embedded else None)
    assert "Citofono" not in line.inner_text()
    assert page.evaluate("services") == []


@pytest.mark.parametrize("embedded", [False, True])
def test_other_participant_hold_is_visible_without_granting_resume(popup_page, embedded):
    page = popup_page
    mount_active_call(page, embedded)
    page.evaluate("push({remote_held:true,local_held:false,can_hold:false,can_resume:false})")
    label = page.locator(".call-label" if embedded else ".status")
    assert "On hold" in label.inner_text()
    assert not page.locator(".hold-control").is_visible()
    assert page.get_by_role("button", name="Transfer call", exact=True).is_visible()
    assert page.get_by_role("button", name="Park call", exact=True).is_visible()
    page.evaluate("push({remote_held:false,can_hold:true})")
    assert "On hold" not in label.inner_text()
