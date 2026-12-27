"""A managed SIP account's physical ESP mirror keeps native controls."""

import pytest

from .test_frontend_card_ux_browser import card_page as card_page


pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


@pytest.mark.parametrize("registered_host", [True, False])
def test_shared_sip_account_mirror_calls_answers_and_hangs_up_on_its_esp(card_page, registered_host):
    page = card_page
    # Allow the five-second answer animation to finish before pytest's deadline.
    page.set_default_timeout(10000)
    page.evaluate("""async registered=>{
      window.nativeCalls=[];window.browserCommands=0;window.browserCaptures=0;
      Object.defineProperty(navigator,'mediaDevices',{configurable:true,value:{getUserMedia:async()=>{
        browserCaptures++;throw Error('Mirror must not capture browser media')
      }}});
      window.hardware={device_id:'physical-phone',account_device_id:'account-phone',
        endpoint_id:'shared-phone',endpoint_type:'sip_account',managed:true,name:'Native phone',
        host:registered?'192.0.2.42':'',api_host:'192.0.2.42',entities:{
          voip_state:'sensor.native_state',destination:'sensor.native_destination',
          call:'button.native_call',decline:'button.native_decline',
          next:'button.native_next',previous:'button.native_previous',
          start_call_service:'esphome.native_start_call'}};
      window.nativeEntities={...hardware.entities};
      card.config={mode:'esp_mirror',device_id:'physical-phone',name:'Native phone'};
      card._hass.config.location_name='Casa';
      card._hass.connection={sendMessagePromise:async request=>{
        if(request.type==='voip_stack/resolve_device')return {device:hardware};
        throw Error('Unexpected browser request '+request.type);
      }};
      card._hass.states={'sensor.native_state':{state:'idle'},
        'sensor.native_destination':{state:'Reception'}};
      card._hass.callService=async(domain,service,data)=>{
        nativeCalls.push({domain,service,data});
        if(data.entity_id==='button.native_next')card._hass.states['sensor.native_destination'].state='Casa';
      };
      const {voipStackEngine:engine}=await import('/voip-stack-engine.js?v=dev');
      for(const method of ['originatePhone','answerPhone','terminateAccountCall']){
        engine[method]=async()=>{browserCommands++;throw Error('Mirror must not command a browser call')};
      }
      await card._findEntityIds();card._render();
    }""", registered_host)
    assert page.get_by_role("button", name="Preferito precedente", exact=True).is_visible()
    page.get_by_role("button", name="Preferito successivo", exact=True).click()
    assert page.evaluate("card._getDestination()") == "Casa"
    page.get_by_role("button", name="Chiama", exact=True).click()
    page.wait_for_function("!card._starting")
    assert page.evaluate("card._errorMsg") == ""
    assert page.evaluate("nativeCalls") == [
        {"domain": "button", "service": "press", "data": {"entity_id": "button.native_next"}},
        {"domain": "button", "service": "press", "data": {"entity_id": "button.native_call"}},
    ]
    page.evaluate("card._hass.states['sensor.native_state'].state='ringing';card._render()")
    page.get_by_role("button", name="Rispondi", exact=True).click()
    page.wait_for_function("!card._starting")
    assert page.evaluate("nativeCalls.at(-1)") == {
        "domain": "button", "service": "press", "data": {"entity_id": "button.native_call"},
    }
    page.evaluate("card._hass.states['sensor.native_state'].state='in_call';card._render()")
    page.get_by_role("button", name="Riaggancia chiamata", exact=True).click()
    page.wait_for_function("!card._stopping")
    assert page.evaluate("nativeCalls.at(-1)") == {
        "domain": "button", "service": "press", "data": {"entity_id": "button.native_decline"},
    }
    assert page.evaluate("browserCommands") == 0
    assert page.evaluate("browserCaptures") == 0
    # A logical account or a different device cannot borrow native controls
    # merely because the shared SIP model supports a browser client.
    for different_hardware in (False, True):
        page.evaluate("""different=>{
          card._hass.states['sensor.native_state'].state='idle';
          hardware={...hardware,device_id:different?'another-physical':'account-phone',
            entities:different?nativeEntities:{},softphone:true,ha_client_supported:true};
          card.config.device_id=different?'physical-phone':'account-phone';
          card._render();
        }""", different_hardware)
        before = page.evaluate("nativeCalls.length")
        page.evaluate("card._startCall()")
        assert page.evaluate("card._errorMsg") == "Select a physical ESP phone for ESP mirror mode"
        assert page.evaluate("nativeCalls.length") == before
    assert page.evaluate("browserCommands") == 0
    assert page.evaluate("browserCaptures") == 0


def test_mirror_resolves_one_phone_per_draw_and_drops_revoked_call(card_page):
    assert card_page.evaluate("""() => {
      card.config = {mode: 'esp_mirror', device_id: 'mirror'};
      card._getEspState = () => 'in_call';
      let reads = 0;
      let phone = {device_id:'mirror', calls:[{id:'one',generation:4,state:'confirmed'}]};
      card._mirroredPhoneState = () => { reads++; return phone; };
      card._render();
      const during = [reads, card._mirroredCallId, card._mirroredCallGeneration];
      phone = null;
      const after = card._sessionCallId();
      return [...during, after, reads];
    }""") == [1, "one", 4, "", 2]
