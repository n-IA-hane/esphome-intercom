"""Show the current account and connected party independently of the dialed target."""

from pathlib import Path

import pytest

from .test_dashboard_card_runtime import dashboard_page as dashboard_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


def set_party(page, revision, peer, device, photo, endpoint=""):
    page.evaluate("""({revision,peer,device,photo,endpoint})=>{
      const owner=fixture.phones.find(p=>p.endpoint_id==='studio');
      const call={...owner.calls[0],state:'confirmed',direction:'outgoing',pickup_available:false,
        peer_name:peer,peer_endpoint_id:endpoint || peer.toLowerCase(),peer_device_name:device,
        peer_photo:photo,incoming_display_name:'Old caller'};
      host.push({kind:'delta',revision,phones:[{...owner,name:'Test',state:'in_call',
        photo:'/api/voip_stack/contact_photo/test/owner.jpg',calls:[call]}]});
    }""", dict(revision=revision, peer=peer, device=device, photo=photo, endpoint=endpoint))
    page.wait_for_function("rev=>card._store.revision===rev && "
                           "card._els.callPeer.textContent===card._store.phones.get('studio').calls[0].peer_name",
                           arg=revision)


@pytest.mark.parametrize("dashboard_page", [None, {"width": 360, "height": 793}],
                         indirect=True, ids=["panel", "portrait"])
def test_dashboard_updates_photos_and_device_after_forwarding(dashboard_page):
    page = dashboard_page
    page.evaluate("""()=>{
      document.body.style.margin='12px';
      card.style.cssText='width:calc(100vw - 24px);height:calc(100vh - 24px)';
    }""")
    photo = Path(__file__).resolve().parents[1] / "docs/images/spotpear-raven-idle.jpg"
    prefix = "/api/voip_stack/contact_photo/test/"
    page.route("**/contact_photo/test/*", lambda route: route.fulfill(status=404)
               if route.request.url.endswith("missing.jpg") else route.fulfill(path=photo))
    set_party(page, 1, "Casa", "Waveshare S3 Touch", prefix + "home.jpg")
    page.wait_for_function("card.shadowRoot.querySelectorAll('.dashboard-header img:not([hidden])').length===2")
    assert page.locator(".identity-icon img").get_attribute("src") == prefix + "owner.jpg"
    assert page.locator(".owner-call-icon img").get_attribute("src") == prefix + "home.jpg"
    assert page.locator(".call-label").inner_text() == "In call with"
    assert page.locator(".call-device").inner_text() == "via Waveshare S3 Touch"
    assert page.locator(".call-number").is_hidden()
    assert page.locator(".dashboard-header").evaluate("""header=>{
      const box=header.getBoundingClientRect();
      return [...header.querySelectorAll('img,.call-peer,.call-device,.hangup')].every(node=>{
        const r=node.getBoundingClientRect();
        return r.width>0 && r.left>=box.left && r.right<=box.right && r.bottom<=box.bottom &&
          node.scrollWidth<=node.clientWidth;
      });
    }""")
    set_party(page, 2, "Daniele", " daniele ", prefix + "new.jpg", endpoint="reception")
    page.locator(".owner-call-icon img[src$='new.jpg']").wait_for()
    assert page.locator(".call-device").is_hidden()
    assert page.locator(".call-number").is_hidden()
    assert "Casa" not in page.locator(".owner-call").inner_text()
    set_party(page, 3, "Unknown", "", prefix + "missing.jpg")
    page.wait_for_function("card.shadowRoot.querySelector('.owner-call-icon img')?.complete")
    assert page.locator(".owner-call-icon img").is_hidden()
    assert not page.evaluate("card._els.callIcon.hidden")
    set_party(page, 4, "External", "", "https://external.invalid/photo.jpg")
    assert page.locator(".owner-call-icon img").count() == 0
    assert page.locator(".identity-icon img").is_visible()
    set_party(page, 5, "Reception", "", "", endpoint="reception")
    assert page.locator(".call-number").inner_text() == "100"
    page.evaluate("""()=>{
      const owner=card._store.phones.get('studio');
      host.push({kind:'delta',revision:6,phones:[{...owner,photo:'',state:'idle',calls:[]}]});
    }""")
    page.locator(".owner-call").wait_for(state="hidden")
    assert page.locator(".identity-icon img").count() == 0
    assert not page.evaluate("card._els.ownerIcon.hidden")


def test_tile_photo_retains_blf_and_restores_type_icon(dashboard_page):
    page = dashboard_page
    photo = Path(__file__).resolve().parents[1] / "docs/images/spotpear-raven-idle.jpg"
    prefix = "/api/voip_stack/contact_photo/test/"
    page.route("**/contact_photo/test/*", lambda route: route.fulfill(status=404)
               if route.request.url.endswith("missing.jpg") else route.fulfill(path=photo))
    tile = page.locator('[data-key="endpoint:office"] .tile-icon')

    def update(revision, url):
        page.evaluate("""([revision,photo])=>{
          const phone=card._store.phones.get('office');
          host.push({kind:'delta',revision,phones:[{...phone,photo}]});
        }""", [revision, url])
        page.wait_for_function("rev=>card._store.revision===rev", arg=revision)

    update(1, prefix + "home.jpg")
    tile.locator("img").wait_for(timeout=2500)
    assert tile.locator(".availability-icon").is_visible()
    assert tile.locator("ha-icon").first.is_hidden()
    update(2, prefix + "missing.jpg")
    page.wait_for_function("""()=>card.shadowRoot.querySelector('.tile-icon img[src$="missing.jpg"]')?.complete""")
    assert tile.locator("ha-icon").first.evaluate("icon => !icon.hidden")
    update(3, "")
    assert tile.locator("img").count() == 0
    assert tile.locator(".availability-icon").is_visible()


def test_dashboard_asks_for_a_refresh_in_red_only_without_an_active_call(dashboard_page):
    page = dashboard_page
    page.evaluate("card._entityIds.outdated=()=>true; card._renderKey=''; card._render()")
    assert page.locator(".notice").is_hidden()
    page.evaluate("""()=>{
      const owner=card._store.phones.get('studio');
      host.push({kind:'delta',revision:1,phones:[{...owner,state:'idle',calls:[]}]});
    }""")
    page.wait_for_function("card._store.revision===1", timeout=3000)
    page.locator(".notice.error").wait_for(timeout=3000)
    assert page.locator(".notice").inner_text().startswith("An older version of this card is open.")
