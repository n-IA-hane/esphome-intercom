"""A physical device opens its own admin action and exposes a ready-to-copy URL."""

from pathlib import Path
import shutil

import pytest

pytestmark = [pytest.mark.browser_real, pytest.mark.js_runtime]


def test_open_phone_copy_exact_url_and_discard_old_response():
    from playwright.sync_api import expect, sync_playwright

    assets = Path(__file__).resolve().parents[1] / "custom_components/voip_stack/frontend"
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        context = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
        page = context.new_page()

        def serve(route):
            name = route.request.url.rsplit("/", 1)[-1]
            if name in {"voip-stack-provisioning.js", "voip-stack-i18n.js"}:
                route.fulfill(content_type="text/javascript", body=(assets / name).read_text())
            else:
                route.fulfill(content_type="text/html", body="<html></html>")

        page.route("http://localhost/**", serve)
        page.goto("http://localhost/")
        page.evaluate("""async () => {
            await import('/voip-stack-provisioning.js');
            window.requests = [];
            window.panel = document.createElement('voip-stack-provisioning');
            panel.hass = {language:'it', connection:{}, callWS:async req => {
                requests.push(req);
                if (req.service_data.phone_id === 'first')
                    await new Promise(resolve => { window.finishFirst = resolve; });
                if (req.service === 'rotate_phone_provisioning_token') {
                    if (window.rotated) throw new Error('private-error');
                    await new Promise(resolve => { window.finishRotation = resolve; });
                    window.rotated = true;
                    return {response:{status:'credential_rotated'}};
                }
                const phone = req.service_data.phone_id;
                if (['both', 'local', 'internet'].includes(phone)) {
                    const path = window.rotated ? 'new' : 'old';
                    return {response:{
                        provisioning_url:'https://ignored.test/handset.xml',
                        local_provisioning_url:phone !== 'internet' ? 'http://lan.test/handset.xml' : null,
                        internet_provisioning_url:phone !== 'local' ? 'https://pbx.test/'+path+'/handset.xml' : null,
                        dhcp_provisioning_url:phone === 'both' ? 'http://lan.test/' : null,
                    }};
                }
                if (phone === 'private') {
                    const path = window.rotated ? 'new' : 'old';
                    return {response:{token_protected:true, provisioning_url:'https://pbx.test/'+path+'/handset.xml',
                        dhcp_provisioning_url:'https://pbx.test/'+path+'/'}};
                }
                return {response:{provisioning_url:'https://pbx.test/'+req.service_data.phone_id+'/handset.xml'}};
            }};
            panel.route = {path:'/first'};
            document.body.append(panel);
            panel.route = {path:'/second'};
        }""")
        field = page.get_by_label("URL di provisioning", exact=True)
        url = "https://pbx.test/second/handset.xml"
        expect(field).to_have_value(url)
        page.evaluate("finishFirst()")
        page.get_by_role("button", name="Copia URL di provisioning").click()
        assert page.evaluate("navigator.clipboard.readText()") == url
        assert page.evaluate("requests[1].service_data") == {"phone_id": "second", "include_url": True}
        assert page.evaluate("requests[1].service") == "get_phone_provisioning_state"
        rotate = page.get_by_role("button", name="Rigenera token")
        expect(rotate).to_be_hidden()
        page.evaluate("panel.route = {path:'/private'}")
        expect(field).to_have_value("https://pbx.test/old/handset.xml")
        page.once("dialog", lambda dialog: dialog.dismiss())
        rotate.click()
        assert page.evaluate("requests.length") == 3
        page.once("dialog", lambda dialog: dialog.accept())
        rotate.click()
        assert page.evaluate("requests[3].service") == "rotate_phone_provisioning_token"
        assert page.evaluate("requests[3].service_data") == {"phone_id": "private"}
        expect(field).to_have_value("")
        expect(rotate).to_be_hidden()
        expect(page.get_by_role("button", name="Copia URL di provisioning", include_hidden=True)).to_be_disabled()
        page.evaluate("finishRotation()")
        expect(field).to_have_value("https://pbx.test/new/handset.xml")
        assert page.evaluate("panel.dhcpInput.value") == "https://pbx.test/new/"
        expect(page.get_by_role("status")).to_contain_text("Token rigenerato")
        page.once("dialog", lambda dialog: dialog.accept())
        rotate.click()
        expect(page.get_by_role("status")).to_have_text("Impossibile confermare la rigenerazione del token.")
        expect(field).to_have_value("https://pbx.test/new/handset.xml")
        page.evaluate("window.rotated = false; panel.route = {path:'/both'}")
        local = page.get_by_label("URL di provisioning locale")
        internet = page.get_by_label("URL di provisioning via Internet")
        dhcp = page.get_by_label("URL per il provisioning tramite DHCP")
        note = page.get_by_text("anche sulla rete locale", exact=False)
        expect(field).to_be_hidden()
        expect(local).to_have_value("http://lan.test/handset.xml")
        expect(internet).to_have_value("https://pbx.test/old/handset.xml")
        expect(dhcp).to_have_value("http://lan.test/")
        expect(note).to_be_visible()
        for name, address in [("Copia URL locale", local), ("Copia URL Internet", internet)]:
            page.get_by_role("button", name=name).click()
            assert page.evaluate("navigator.clipboard.readText()") == address.input_value()
        page.once("dialog", lambda dialog: dialog.accept())
        rotate.click()
        expect(internet).to_have_value("")
        expect(local).to_have_value("")
        page.evaluate("finishRotation()")
        expect(internet).to_have_value("https://pbx.test/new/handset.xml")
        expect(local).to_have_value("http://lan.test/handset.xml")
        page.evaluate("panel.route = {path:'/local'}")
        expect(local).to_be_visible()
        expect(internet).to_be_hidden()
        expect(internet).to_have_value("")
        expect(note).to_be_hidden()
        expect(rotate).to_be_hidden()
        expect(dhcp).to_be_hidden()
        page.evaluate("panel.route = {path:'/internet'}")
        expect(local).to_be_hidden()
        expect(internet).to_be_visible()
        expect(rotate).to_be_visible()
        expect(note).to_be_visible()
        page.evaluate("panel.remove()")
        assert page.evaluate("Array.from(panel.shadowRoot.querySelectorAll('input')).every(i => !i.value)")
        browser.close()
