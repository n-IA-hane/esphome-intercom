"""Production DOM controls retire a transfer independently of its old promise."""

import pytest

from .test_frontend_card_ux_browser import card_page as card_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


@pytest.mark.parametrize("old_outcome", ["resolve", "reject"])
def test_retired_transfer_allows_call_and_cannot_unlock_new_transfer(card_page, old_outcome):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async () => {
      card._hass.language='en';card._softphoneStateLoaded=true;
      await queryCardState({...card._softphoneSnapshot,state:'in_call',endpoint_id:'desk',
        call_id:'reused-call-id',generation:11,sequence:1,can_control:true,
        can_attach_media:false,media_owner:'other'});
      card._softphoneTargets=()=>[{id:'other',username:'other',endpoint_kind:'sip_account',
        device_id:'other-device',name:'Other'}];
      window.pendingTransfers=[];
      card._hass.callWS=request=>new Promise((resolve,reject)=>{
        pendingTransfers.push({request,resolve,reject});
      });
      card._render();
    }""")
    page.get_by_role("button", name="Transfer call", exact=True).click()
    page.get_by_role("button", name="Transfer", exact=True).click()
    assert page.evaluate("pendingTransfers.length") == 1
    page.evaluate("""async () => {
      await queryCardState({...card._softphoneSnapshot,state:'idle',sequence:2,
        terminal_reason:'remote_hangup'});
    }""")
    expect(page.get_by_role("button", name="Call", exact=True)).to_be_enabled()

    # A new generation may reuse an identity while the old response is late.
    page.evaluate("""async () => {
      await queryCardState({...card._softphoneSnapshot,state:'in_call',
        generation:12,sequence:1,terminal_reason:''});
    }""")
    page.get_by_role("button", name="Transfer call", exact=True).click()
    page.get_by_role("button", name="Transfer", exact=True).click()
    assert page.evaluate("pendingTransfers.length") == 2
    page.evaluate("""outcome => {
      if(outcome==='resolve')pendingTransfers[0].resolve({response:{success:false,status:487}});
      else pendingTransfers[0].reject(new Error('old transfer ended'));
    }""", old_outcome)
    expect(page.get_by_role("button", name="Transfer", exact=True)).to_be_disabled()
    assert page.evaluate("card._errorMsg") == ""
    page.evaluate("pendingTransfers[1].resolve({response:{success:true,status:200}})")
    expect(page.get_by_role("button", name="Transfer call", exact=True)).to_be_enabled()


@pytest.mark.parametrize("status,state,shows_error", [
    (487, "cancelled", False), (486, "busy", True), (487, "failed", True),
])
def test_transfer_result_distinguishes_cancellation_from_failure(card_page, status, state, shows_error):
    from playwright.sync_api import expect

    page = card_page
    page.evaluate("""async result => {
      card._hass.language='en';card._softphoneStateLoaded=true;
      await queryCardState({...card._softphoneSnapshot,state:'in_call',endpoint_id:'desk',
        call_id:'active-transfer',generation:11,sequence:1,can_control:true,
        can_attach_media:false,media_owner:'other'});
      card._softphoneTargets=()=>[{id:'other',username:'other',endpoint_kind:'sip_account',
        device_id:'other-device',name:'Other'}];
      card._hass.callWS=async()=>({response:result});
      card._render();
    }""", {"success": False, "status": status, "state": state})
    page.get_by_role("button", name="Transfer call", exact=True).click()
    page.get_by_role("button", name="Transfer", exact=True).click()
    page.wait_for_function("!card._transferBusy")
    if shows_error:
        expect(page.get_by_text(f"Transfer failed ({status})", exact=True)).to_be_visible()
    else:
        assert page.evaluate("card._errorMsg") == ""
        assert page.evaluate("card._transferDraft") is None
        expect(page.get_by_role("button", name="Transfer call", exact=True)).to_be_enabled()
