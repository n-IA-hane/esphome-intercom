"""The remote surface uses handset pixels, even with a letterboxed image."""

import pytest

from .test_frontend_card_ux_browser import card_page as card_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


def test_remote_screen_gestures_visibility_and_classic_mode(card_page):
    from playwright.sync_api import expect

    page = card_page
    page.set_default_timeout(7000)
    page.evaluate("""() => {
      window.sent = [];
      window.framesRead = 0;
      const services = {};
      for (const k of ["touch", "swipe", "take_screenshot", "take_screenshot_if_changed"])
        services["desk_" + k] = {};
      window.device = {language:"en", devices:{esp:{name:"desk"}}, entities:{}, states:{},
        services:{esphome:services}, async callService(domain, name, args) {
          sent.push([domain, name, args]);
          if (name === "desk_take_screenshot") {
            device.states["sensor.desk_screenshot_id"].state = "two";
            card.hass = device;
          }
        }, async fetchWithAuth(path, options) {
          if (!path.startsWith("/api/image_proxy/image.screen?capture=") || options.cache !== "no-store")
            throw Error("Unexpected request");
          framesRead++;
          return new Response('<svg xmlns="http://www.w3.org/2000/svg" width="1280" height="800"></svg>',
            {headers:{"Content-Type":"image/svg+xml"}});
        }};
      for (const [k,v] of Object.entries({"sensor.desk_screenshot_id":"one","sensor.desk_screenshot_status":"Ready",
          "light.desk_display_backlight":"on","image.screen":"image"})) {
        device.entities[k]={device_id:"esp"}; device.states[k]={state:v};
      }
      card.style.cssText="display:block;width:320px;height:520px";
      card.setConfig({mode:"esp_mirror", device_id:"esp", remote_control:true});
      card.hass=device;
    }""")
    remote = page.locator("voip-stack-card")
    img = remote.locator("img")
    expect(remote.get_by_role("button", name="Call", exact=True)).to_have_count(0)
    remote.get_by_role("button", name="Refresh now").click()
    page.wait_for_function("card._remoteScreen.frame==='two' && !card._remoteScreen.busy && !card._remoteScreen.loading")
    assert page.evaluate("sent.map(s=>s[1])") == ["turn_on", "desk_take_screenshot"]
    rect = img.bounding_box()
    x, y = rect["x"] + rect["width"]/2, rect["y"] + rect["height"]/2
    page.mouse.click(x, rect["y"] + 4)
    assert page.evaluate("sent.length") == 2
    page.mouse.click(x, y)
    page.wait_for_function("sent.length>=4")
    tap = page.evaluate("sent[2]")
    assert tap[1] == "desk_touch"
    assert abs(tap[2]["x"] - 640) <= 1 and abs(tap[2]["y"] - 400) <= 1
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x+rect["width"]/4, y)
    page.mouse.up()
    page.wait_for_function("sent.length>=6")
    swipe = page.evaluate("sent[4]")
    assert swipe[1] == "desk_swipe" and abs(swipe[2]["x2"] - 960) <= 1
    remote.get_by_role("button", name="Enlarge").click()
    expect(remote.get_by_role("dialog")).to_be_visible()
    remote.get_by_role("button", name="Close", exact=True).click()
    page.mouse.move(x, y)
    page.mouse.down()
    page.evaluate("device.states['sensor.desk_screenshot_id'].state='three';card.hass=device")
    page.mouse.move(x, rect["y"] + 1)
    page.mouse.up()
    page.wait_for_function("sent.filter(s=>s[1]==='desk_swipe').length===2")
    assert page.evaluate("sent.filter(s=>s[1]==='desk_swipe')[1][2].y2") == 0
    page.wait_for_function("card._remoteScreen.frame==='three' && !card._remoteScreen.afterInput")
    baseline = page.evaluate("framesRead")
    remote.get_by_role("button", name="Live off").click()
    page.wait_for_function("sent.filter(s=>s[1]==='desk_take_screenshot_if_changed').length>=4")
    expect(remote.get_by_role("button", name="Live on")).to_be_visible()
    expect(remote.get_by_role("button", name="Refresh now")).to_be_hidden()
    assert page.evaluate("framesRead") <= baseline + 1
    page.evaluate("card.remove()")
    count = page.evaluate("sent.length")
    page.wait_for_timeout(1200)
    assert page.evaluate("sent.length") == count
