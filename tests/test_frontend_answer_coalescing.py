"""The page engine coalesces Answer across views of the same call."""

from pathlib import Path
import shutil
import subprocess

import pytest

from .test_frontend_popup_browser import enable, popup_page as popup_page

pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is unavailable")
def test_same_call_answer_is_shared_by_production_card_and_engine():
    result = subprocess.run([
        "node", "--no-warnings", "--experimental-vm-modules",
        str(Path(__file__).with_name("frontend_answer_coalescing.mjs")),
    ], capture_output=True, text=True, check=False, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.browser_real
def test_real_popup_joins_card_auto_answer_during_media_preparation(popup_page):
    """Real Chromium/card/popup/engine; only HA and media permission I/O wait."""
    page = popup_page
    enable(page)
    page.evaluate("""async () => {
      await import('/voip-stack-card.js');
      window.card=document.createElement('voip-stack-card');
      card.setConfig({mode:'ha_softphone',device_id:phone.device_id});
      document.body.append(card);root.provideHass(card);
      const engine=window.engine=__voipStackEngine;
      engine.recordAutoAnswerMedia('audio',true);
      window.prepares=0;
      const gate=new Promise(resolve=>{window.releaseMedia=resolve});
      engine.prepareAudioCall=async()=>{prepares++;await gate};
      // The answer race ends at HA's accepted control operation. RTP/WebSocket
      // data paths have their own media witnesses; no second pipeline is opened.
      engine.resumeSession=async()=>true;
      const service=hass.callService;
      hass.callService=async(domain,action,data)=>{
        await service(domain,action,data);
        if(action==='answer')push({state:'in_call',can_answer:false,can_attach_media:false});
      };
    }""")
    page.wait_for_function("card._softphoneSnapshot?.endpoint_id===phone.endpoint_id")
    page.evaluate("""() => {
      card.focusPhoneView();
      push({state:'ringing',call_id:'popup-shared-answer',direction:'incoming',role:'callee',
        caller:'Front door',can_answer:true,can_control:true,auto_answer:true,audio_direction:'sendrecv'});
    }""")
    page.wait_for_function("prepares===1 && !!engine._mediaIntent")
    page.wait_for_function("!!__voipStackPopup.dialog?._phone?._softphoneSnapshot?.call_id")
    page.evaluate("""() => {
      window.popupPhone=__voipStackPopup.dialog._phone;
      popupPhone.focusPhoneView();
      window.joinedAnswer=popupPhone._tryAutoAnswer();
    }""")
    assert page.evaluate("popupPhone._errorMsg") == ""
    assert page.evaluate("prepares") == 1
    page.evaluate("releaseMedia()")
    page.wait_for_function("services.filter(s=>s.service==='answer').length===1 && !engine._mediaIntent")
    page.evaluate("joinedAnswer")
    assert page.evaluate("services.filter(s=>s.service==='answer').map(s=>s.data.call_id)") == ["popup-shared-answer"]
    assert page.evaluate("[card._errorMsg,popupPhone._errorMsg]") == ["", ""]
    assert page.evaluate("engine._softphoneAnswerOperations.size") == 0
