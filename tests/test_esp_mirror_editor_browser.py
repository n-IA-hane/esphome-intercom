"""ESP mirror selects native phone hardware independently of its SIP account."""

from pathlib import Path
import shutil

import pytest


FRONTEND = Path(__file__).resolve().parents[1] / "custom_components/voip_stack/frontend"
pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


@pytest.mark.parametrize("legacy", [False, True])
def test_removed_esp_assignment_can_select_every_native_phone_and_keep_account_mode(legacy):
    from playwright.sync_api import sync_playwright

    physical = [
        {"device_id": "physical-headless", "endpoint_id": "headless-account",
         "account_device_id": "account-headless", "endpoint_type": "sip_account",
         "name": "Kitchen phone", "hardware_name": "Freenove", "managed": True,
         "api_available": False, "can_control": True, "capabilities": ["audio"],
         "entities": {"voip_state": "sensor.kitchen_voip_state",
                      "start_call_service": "esphome.kitchen_start_call"}},
        {"device_id": "physical-screen", "endpoint_id": "screen-account",
         "account_device_id": "account-screen", "endpoint_type": "sip_account",
         "name": "Hall phone", "hardware_name": "P4", "managed": True,
         "api_available": True, "can_control": True, "capabilities": ["audio", "video"],
         "entities": {"voip_state": "sensor.hall_voip_state",
                      "start_call_service": "esphome.hall_start_call"}},
    ]
    accounts = [
        {"device_id": row["account_device_id"], "endpoint_id": row["endpoint_id"],
         "endpoint_type": "sip_account", "browser_client": True, "ha_client_supported": True,
         "name": row["name"], "can_control": True}
        for row in physical
    ] + [{"device_id": "account-sip", "endpoint_id": "desk-account",
          "endpoint_type": "sip_account", "browser_client": True, "ha_client_supported": True,
          "name": "Desk SIP", "can_control": True}]
    payload = {"devices": accounts, "physical_devices": physical}
    if legacy:
        payload = {"devices": accounts + [
            {**row, "kind": "esphome", "endpoint_type": "esphome"} for row in physical
        ]}
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        try:
            page = browser.new_page()
            page.set_default_timeout(4000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            def assets(route):
                path = FRONTEND / route.request.url.split("/")[-1].split("?")[0]
                route.fulfill(
                    content_type="text/javascript" if path.is_file() else "text/html",
                    body=path.read_text() if path.is_file() else "<html><body></body></html>",
                )

            page.route("https://editor.test/**", assets)
            page.goto("https://editor.test/")
            page.evaluate("""async payload=>{
              // Only HA's native form boundary is controlled; its schema and
              // config events come from the complete production editor.
              customElements.define('ha-form',class extends HTMLElement{
                constructor(){super();this.attachShadow({mode:'open'});this._data={};this._schema=[]}
                set computeLabel(value){this._label=value;this.render()}
                set schema(value){this._schema=value;this.render()}
                get schema(){return this._schema}
                set data(value){this._data=value;this.render()}
                get data(){return this._data}
                render(){
                  this.shadowRoot.replaceChildren();
                  for(const field of this._schema){
                    const label=document.createElement('label');label.textContent=this._label?.(field)||field.name;
                    if(field.selector?.boolean){
                      const input=document.createElement('input');input.type='checkbox';
                      input.id=field.name;label.htmlFor=input.id;input.checked=!!this._data[field.name];
                      input.addEventListener('change',()=>this.dispatchEvent(new CustomEvent('value-changed',{
                        detail:{value:{...this._data,[field.name]:input.checked}},bubbles:true,composed:true})));
                      this.shadowRoot.append(label,input);
                      continue;
                    }
                    if(!field.selector?.select)continue;
                    const select=document.createElement('select');select.name=field.name;
                    select.id=field.name;label.htmlFor=select.id;
                    for(const option of field.selector.select.options){
                      const node=document.createElement('option');node.value=option.value;node.textContent=option.label;
                      select.append(node);
                    }
                    select.value=this._data[field.name]||'';
                    select.addEventListener('change',()=>this.dispatchEvent(new CustomEvent('value-changed',{
                      detail:{value:{...this._data,[field.name]:select.value}},bubbles:true,composed:true})));
                    this.shadowRoot.append(label,select);
                  }
                }
              });
              window.requests=[];window.changes=[];
              const hass={language:'en',config:{components:['voip_stack']},states:{},
                // A generic ESPHome device is not a VoIP phone and must never
                // enter the picker through a registry-wide fallback.
                devices:{'nonphone':{id:'nonphone',name:'ESP lamp',config_entries:['esphome-lamp']}},
                connection:{sendMessagePromise:async request=>{requests.push(request);return structuredClone(payload)}}};
              await import('/voip-stack-card-editor.js');
              window.editor=document.createElement('voip-stack-card-editor');
              editor.setConfig({type:'custom:voip-stack-card',mode:'esp_mirror',device_id:'removed-physical',
                name:'Existing card',entity_id:'legacy-entity',custom_user_option:{keep:true}});
              editor.addEventListener('config-changed',event=>changes.push(event.detail.config));
              editor.hass=hass;document.body.append(editor);
            }""", payload)
            page.wait_for_function("editor._devicesLoaded")
            picker = page.get_by_label("VoIP Device", exact=True)
            assert picker.input_value() == "removed-physical"
            assert picker.locator("option:checked").inner_text() == "Missing phone"
            assert set(picker.locator("option").evaluate_all("nodes=>nodes.map(node=>node.value)")) == {
                "", "removed-physical", "physical-headless", "physical-screen",
            }
            picker.select_option("physical-headless")
            config = page.evaluate("changes.at(-1)")
            assert config["device_id"] == "physical-headless", "Save hardware identity, not SIP-account identity"
            assert "entity_id" not in config and "endpoint_id" not in config
            assert config["custom_user_option"] == {"keep": True}
            assert config["name"] == "Existing card"
            page.evaluate("editor.setConfig(changes.at(-1))")
            assert picker.input_value() == "physical-headless"
            picker.select_option("physical-screen")
            assert page.evaluate("changes.at(-1).device_id") == "physical-screen"
            toggle = page.get_by_label("Open in remote control mode", exact=True)
            assert not toggle.is_checked()
            assert "remote_control" not in page.evaluate("changes.at(-1)")
            toggle.check()
            assert page.evaluate("changes.at(-1).remote_control") is True
            assert page.evaluate("changes.at(-1).device_id") == "physical-screen"
            assert page.evaluate("""() => Object.fromEntries(editor._els.form.schema
                .filter(f=>f.name.startsWith("remote_") && f.name !== "remote_control")
                .map(f=>[f.name, f.selector.entity?.filter.domain || Object.keys(f.selector)[0]]))""") == {
                "remote_image": "image", "remote_backlight": "light", "remote_service": "text",
                "remote_capture_id": "sensor", "remote_capture_status": "sensor",
            }
            bindings = {"remote_image": "image.hall_screen", "remote_service": "waveshare_p4_touch",
                        "remote_backlight": "light.hall_backlight", "remote_capture_id": "sensor.hall_screenshot_id",
                        "remote_capture_status": "sensor.hall_screenshot_status"}
            page.evaluate("""bindings => {
              const form = editor._els.form;
              form.dispatchEvent(new CustomEvent('value-changed',{detail:{value:{...form.data,...bindings}}}));
              editor.setConfig(changes.at(-1));
            }""", bindings)
            assert bindings.items() <= page.evaluate("editor._els.form.data").items()
            toggle.uncheck()
            assert "remote_control" not in page.evaluate("changes.at(-1)")
            assert not page.evaluate("editor._els.form.schema.some(f=>f.name==='remote_image')")
            toggle.check()
            assert bindings.items() <= page.evaluate("changes.at(-1)").items()
            page.evaluate("editor.hass = {...editor._hass, language:'it'}")
            assert page.get_by_label("Apri in modalità controllo remoto", exact=True).is_checked()
            page.evaluate("editor.hass = {...editor._hass, language:'en'}")
            picker.select_option("physical-headless")
            assert not bindings.keys() & page.evaluate("changes.at(-1)").keys()
            assert page.evaluate("changes.at(-1).custom_user_option.keep") is True
            page.get_by_label("Card Mode", exact=True).select_option("sip_account")
            assert not toggle.count()
            assert "remote_control" not in page.evaluate("changes.at(-1)")
            accounts_picker = page.get_by_label("SIP account", exact=True)
            assert set(accounts_picker.locator("option").evaluate_all("nodes=>nodes.map(node=>node.value)")) == {
                "", "account-headless", "account-screen", "account-sip",
            }
            assert page.evaluate("changes.at(-1).device_id") is None
            assert not errors
        finally:
            browser.close()
