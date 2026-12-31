"""Standalone SIP controls show the photos authorized for a call or favorite."""

import pytest

from .test_frontend_card_ux_browser import ROOT, card_page as card_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


@pytest.fixture
def sip_photo(card_page):
    page = card_page
    page.route("**/contact_photo/test/*", lambda route: route.fulfill(status=404)
               if route.request.url.endswith("missing.jpg")
               else route.fulfill(path=ROOT / "docs/images/spotpear-raven-idle.jpg"))
    page.evaluate("""async ()=>{
      const {voipStackEngine:engine}=await import('/voip-stack-engine.js?v=dev');
      card._accountStateLoaded=true;
      card.style.height='345px';
      window.present=(state,direction,party,photo,extra={})=>{
        card._accountSnapshot={...card._accountSnapshot,state,direction,call_id:'session',generation:3,
          peer_name:party,caller:direction==='incoming'?party:'Test',callee:direction==='incoming'?'Test':party};
        engine._phoneStateRevision=1;
        engine._phoneStateFailed=false;
        engine._phoneStates.set('desk',{endpoint_id:'desk',calls:[
          {id:'other',direction,generation:3,peer_photo:'/api/voip_stack/contact_photo/test/other.jpg'},
          {id:'session',direction,generation:3,peer_name:party,
           peer_photo:'/api/voip_stack/contact_photo/test/'+photo+'.jpg',...extra}
        ]});
        engine._publishPhoneState({kind:'delta'});
      };
      window.revoke=()=>engine._resetPhoneStateSubscription('permissions_revoked');
    }""")
    return page


def test_favorite_photos_follow_selection_and_revocation_without_changing_the_number(sip_photo):
    page = sip_photo
    page.evaluate("""async () => {
      const {voipStackEngine: engine} = await import('/voip-stack-engine.js?v=dev');
      engine._phoneStateRevision = 1;
      engine._phoneStateFailed = false;
      card._rosterEntries = [
        {id:'raven',name:'Raven',extension:'102',metadata:{endpoint_id:'raven',endpoint_kind:'sip_account'}},
        {id:'courier',name:'Courier',number:'+12025550146',metadata:{endpoint_id:'contact:courier',contact_source:'manual'}}
      ];
      window.publish = (phone, external) => {
        engine._phoneStates.set('raven',{endpoint_id:'raven',photo:phone,availability:'available'});
        card._setFavorites({custom:true,items:[
          {id:'raven',kind:'sip_account',key:'r',label:'102'},
          {id:'courier',kind:'contact',key:'c',number:'+12025550146',label:'Mobile',photo_url:external}
        ]});
        card._render();
      };
      publish('/api/voip_stack/contact_photo/test/raven.jpg','/api/voip_stack/contact_photo/test/courier.jpg');
    }""")
    picker = page.locator(".destination-select")
    avatar = picker.locator("selectedcontent .destination-avatar")
    supported = page.evaluate("typeof HTMLSelectedContentElement !== 'undefined' && CSS.supports('appearance','base-select')")
    if supported:
        assert "raven.jpg" in avatar.get_attribute("style")
    picker.select_option("+12025550146")
    if supported:
        assert "courier.jpg" in avatar.get_attribute("style")
        page.evaluate("publish('', '/api/voip_stack/contact_photo/test/changed.jpg')")
        assert "changed.jpg" in avatar.get_attribute("style")
    page.evaluate("publish('', 'https://example.invalid/forbidden.jpg')")
    assert picker.locator(".destination-avatar").count() == 0
    assert picker.input_value() == "+12025550146"
    assert picker.locator("option:checked").inner_text() == "Courier · Mobile"


@pytest.mark.parametrize("width", [240, 340, 480])
def test_sip_photo_moves_from_incoming_to_hangup_without_intercepting_clicks(sip_photo, width):
    page = sip_photo
    page.set_viewport_size({"width": width + 20, "height": 600})
    page.evaluate("w=>{card.style.width=w+'px';present('ringing','incoming','Caller','caller')}", width)
    page.locator(".button-container > .call-photo").wait_for(timeout=3000)
    assert page.locator(".call-photo").evaluate("""img=>{
      const r=img.getBoundingClientRect(), panel=img.parentElement.getBoundingClientRect();
      const hit=btn=>{
        const b=btn.getBoundingClientRect();
        return b.left>=panel.left && b.right<=panel.right &&
          btn.getRootNode().elementFromPoint(b.x+b.width/2,b.y+b.height/2)===btn;
      };
      return r.width>0 && Math.abs(r.width-r.height)<1 &&
        hit(card._els.answerBtn) && hit(card._els.declineBtn);
    }""")
    page.evaluate("present('in_call','incoming','Caller','caller')")
    page.locator(".hangup-pulse > .call-photo").wait_for(timeout=3000)
    assert page.locator(".call-photo").count() == 1
    assert page.locator(".hangup-label").is_visible()
    page.evaluate("present('idle','incoming','Caller','caller')")
    assert page.locator(".call-photo").count() == 0


def test_sip_photo_follows_forwarding_and_permission_changes(sip_photo):
    page = sip_photo
    page.evaluate("present('calling','outgoing','Casa','home')")
    page.locator(".hangup-pulse img[src$='home.jpg']").wait_for(timeout=3000)
    page.evaluate("present('in_call','outgoing','Elena','new')")
    page.locator(".hangup-pulse img[src$='new.jpg']").wait_for(timeout=3000)
    assert page.locator(".call-photo").count() == 1
    page.evaluate("revoke()")
    assert page.locator(".call-photo").count() == 0
    for extra in ({"generation": 2}, {"direction": "incoming"}, {"peer_photo": ""},
                  {"peer_photo": "https://example.invalid/forbidden.jpg"}):
        page.evaluate("extra=>present('in_call','outgoing','Casa','home',extra)", extra)
        assert page.locator(".call-photo").count() == 0
    page.evaluate("present('in_call','outgoing','Casa','missing')")
    page.wait_for_function("card.shadowRoot.querySelector('.call-photo')?.complete", timeout=3000)
    assert page.locator(".call-photo").is_hidden()
    assert page.locator(".hangup-label").is_visible()


def test_popup_shows_the_caller_photo_and_the_dashboard_header_does_not_repeat_it(sip_photo):
    page = sip_photo
    page.evaluate("card.setDashboardMode(true);present('ringing','incoming','Caller','caller')")
    assert page.locator(".call-photo").count() == 0
    # A call popup is a dashboard phone with its own window and no header photo.
    page.evaluate("card.setIncomingPopupMode(true);present('ringing','incoming','Caller','caller')")
    page.locator(".button-container > .call-photo[src$='caller.jpg']").wait_for(timeout=3000)
    page.evaluate("present('in_call','incoming','Caller','caller')")
    page.locator(".hangup-pulse > .call-photo[src$='caller.jpg']").wait_for(timeout=3000)
    page.evaluate("card.setIncomingPopupMode(false);present('in_call','incoming','Caller','caller')")
    assert page.locator(".call-photo").count() == 0


@pytest.mark.parametrize("width", [320, 360, 390, 420, 480])
def test_incoming_photo_spacing_at_largest_ringing_pulse(sip_photo, width):
    page = sip_photo
    page.set_viewport_size({"width": width + 20, "height": 600})
    page.evaluate("w=>{card.style.width=w+'px';present('ringing','incoming','Caller','caller')}", width)
    photo = page.locator(".button-container > .call-photo")
    photo.wait_for()
    gaps = photo.evaluate("""async img => {
      await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
      for(const button of [card._els.answerBtn,card._els.declineBtn]) {
        for(const animation of button.getAnimations()) {
          if(animation.animationName==='ring-pulse') {animation.pause();animation.currentTime=500;}
        }
      }
      const pic=img.getBoundingClientRect();
      const left=card._els.answerBtn.getBoundingClientRect();
      const right=card._els.declineBtn.getBoundingClientRect();
      return [pic.left-left.right,right.left-pic.right,pic.width,pic.height];
    }""")
    assert min(gaps[:2]) >= 3, gaps
    assert gaps[2] >= 48 and abs(gaps[2]-gaps[3]) < 1
