# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""A press never reaches a call that replaced the one it started on."""

import pytest

from .test_dashboard_intent_browser import _press
from .test_frontend_card_ux_browser import card_page as card_page
from .test_frontend_popup_browser import enable, incoming, popup_page as popup_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]

METHODS = ["mouse", "touch", "space"]


def still(page):
    """The ringing animation moves the buttons, which a real finger follows."""
    page.evaluate("""()=>{const style=document.createElement('style');
      style.textContent='*{animation:none!important}';card.shadowRoot.append(style);}""")


def account_calls(page, state):
    page.evaluate("""async state=>{
      const {voipStackEngine:engine}=await import('/voip-stack-engine.js?v=dev');
      window.ended=[];
      engine.terminateAccountCall=async(action,scope)=>{ended.push([action,scope.call_id]);};
      engine.answerPhone=async scope=>{ended.push(['answer',scope?.call_id]);};
      engine.suspendVideoForHangup=()=>{};
      window.offer=(call_id,generation)=>queryCardState({state,enabled:true,call_id,generation,
        device_id:'desk-device',endpoint_id:'desk',can_control:true,can_answer:true,
        direction:'incoming',caller:'Caller '+call_id});
      await offer('first',1);
    }""", state)
    still(page)


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("state,button,action", [
    ("ringing", "declineBtn", "decline"), ("in_call", "hangupBtn", "hangup"),
])
def test_phone_card_ends_only_the_call_that_was_pressed(card_page, method, state, button, action):
    page = card_page
    page.set_default_timeout(3000)
    account_calls(page, state)
    control = page.evaluate_handle("name=>card._els[name]", button).as_element()
    release = _press(page, control, method)
    page.evaluate("offer('second',2)")
    release()
    assert page.evaluate("ended") == []
    control.click()
    page.wait_for_function("ended.length&&!card._stopping")
    assert page.evaluate("ended") == [[action, "second"]]


def test_phone_card_still_ends_the_call_while_its_details_change(card_page):
    page = card_page
    page.set_default_timeout(3000)
    account_calls(page, "ringing")
    release = _press(page, page.evaluate_handle("card._els.declineBtn").as_element(), "touch")
    page.evaluate("queryCardState({...card._accountSnapshot,caller:'Known caller'})")
    release()
    page.wait_for_function("ended.length&&!card._stopping")
    assert page.evaluate("ended") == [["decline", "first"]]


@pytest.mark.parametrize("method", METHODS)
def test_mirrored_phone_declines_only_the_call_that_was_pressed(card_page, method):
    page = card_page
    page.set_default_timeout(3000)
    page.evaluate("""async()=>{
      const {voipStackEngine:engine}=await import('/voip-stack-engine.js?v=dev');
      window.pressed=[];
      const hardware={device_id:'physical-phone',endpoint_id:'esphome:physical-phone',kind:'esphome',
        name:'Native phone',entities:{voip_state:'sensor.native_state',destination:'sensor.native_destination',
          call:'button.native_call',decline:'button.native_decline',next:'button.native_next',
          previous:'button.native_previous',start_call_service:'esphome.native_start_call'}};
      let calls=[];
      engine.phoneStateFor=()=>({device_id:'physical-phone',endpoint_id:hardware.endpoint_id,state:'ringing',calls});
      card.config={mode:'esp_mirror',device_id:'physical-phone',name:'Native phone'};
      card._hass.connection={sendMessagePromise:async()=>({device:hardware})};
      card._hass.states={'sensor.native_state':{state:'ringing'},'sensor.native_destination':{state:'Reception'}};
      card._hass.callService=async(domain,service,data)=>{pressed.push(data.entity_id)};
      window.offer=(id,generation)=>{calls=[{id,generation,state:'early',peer_name:'Caller '+id}];card._render();};
      await card._findEntityIds();
      offer('first',1);
    }""")
    still(page)
    control = page.evaluate_handle("card._els.declineBtn").as_element()
    release = _press(page, control, method)
    page.evaluate("offer('second',2)")
    release()
    assert page.evaluate("pressed") == []
    control.click()
    page.wait_for_function("pressed.length&&!card._stopping")
    assert page.evaluate("pressed") == ["button.native_decline"]


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("name", ["Hang up call", "Reopen call"])
def test_minimized_call_acts_only_on_the_call_that_was_pressed(popup_page, method, name):
    page = popup_page
    page.set_default_timeout(3000)
    enable(page)
    page.evaluate("push({state:'in_call',call_id:'first',generation:1,direction:'incoming',caller:'First'})")
    page.wait_for_function("!__voipStackPopup._mini.hidden")
    control = page.get_by_role("button", name=name, exact=True)
    release = _press(page, control, method)
    page.evaluate("push({state:'in_call',call_id:'second',generation:2,direction:'incoming',caller:'Second'})")
    page.wait_for_function("__voipStackPopup._shown?.call_id==='second'")
    release()
    assert page.evaluate("services") == []
    assert page.evaluate("!__voipStackPopup.dialog?._dialog?.open")
    control.click()
    if name == "Reopen call":
        page.wait_for_function("__voipStackPopup.dialog?._dialog.open")
    else:
        page.wait_for_function("services.length===1")
        assert page.evaluate("services[0].data.call_id") == "second"


@pytest.mark.parametrize("method", METHODS)
def test_minimized_decline_never_ends_the_call_another_phone_just_answered(popup_page, method):
    page = popup_page
    page.set_default_timeout(3000)
    enable(page)
    incoming(page, "shared")
    page.keyboard.press("Escape")
    page.wait_for_function("!__voipStackPopup._mini.hidden")
    control = page.get_by_role("button", name="Hang up call", exact=True)
    release = _press(page, control, method)
    page.evaluate("push({...__voipStackPopup._shown,state:'in_call'})")
    page.wait_for_function("__voipStackPopup._shown?.state==='in_call'")
    release()
    assert page.evaluate("services") == []
    control.click()
    page.wait_for_function("services.length===1")
    assert page.evaluate("services[0].service") == "hangup"
