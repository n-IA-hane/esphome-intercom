"""Dashboard outgoing calls use this browser client's camera intention."""

import json
from pathlib import Path
import shutil

import pytest

from .test_frontend_popup_browser import BOOTSTRAP


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "custom_components/voip_stack/frontend"
pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


@pytest.mark.parametrize("camera_on", [True, False])
def test_dashboard_top_options_and_outgoing_media_share_camera_intent(camera_on, tmp_path):
    """Use real top gear, embedded card, tile, originate engine and JPEG sender."""
    from playwright.sync_api import sync_playwright

    packets, errors, outbound = [], [], []
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        try:
            page = browser.new_page(viewport={"width": 760, "height": 900})
            page.set_default_timeout(4000)
            page.on("pageerror", lambda error: errors.append(str(error)))

            def assets(route):
                path = FRONTEND / route.request.url.split("/")[-1].split("?")[0]
                route.fulfill(content_type="text/javascript" if path.is_file() else "text/html",
                              body=path.read_text() if path.is_file() else "<!doctype html><html><body></body></html>")

            def media(socket):
                socket.on_message(lambda packet: packets.append(packet) if isinstance(packet, bytes) else None)
                enabled = outbound[-1]["send_video"]
                socket.send(json.dumps({"can_send": enabled, "can_receive": True,
                    "camera_send_enabled": enabled, "media_generation": 0,
                    "send": {"encoding": "JPEG", "codec": "jpeg", "clock_rate": 90000, "max_framerate": 10},
                    "receive": {"encoding": "JPEG", "codec": "jpeg", "clock_rate": 90000}}))

            def call(route):
                data = route.request.post_data_json
                outbound.append(data)
                route.fulfill(json={"response": {"state": "calling", "call_id": "dashboard-outgoing",
                    "device_id": "desk-device", "endpoint_id": "browser:desk", "can_attach_media": False}})

            page.route("https://phone.test/**", assets)
            page.route("https://phone.test/call", call)
            page.route_web_socket("wss://phone.test/video*", media)
            page.goto("https://phone.test/")
            page.evaluate(BOOTSTRAP)
            page.evaluate("""async legacyPreference=>{
              window.captures=[];window.savedPreference=false;
              const source=window.cameraSource=document.createElement('canvas');source.width=160;source.height=120;
              const paint=()=>{const ctx=source.getContext('2d');ctx.fillStyle='#00ff00';ctx.fillRect(0,0,160,120)};
              paint();window.paintTimer=setInterval(paint,40);
              navigator.mediaDevices.getUserMedia=async()=>{const stream=source.captureStream(15);captures.push(stream);return stream};
              phone={...phone,kind:'sip_account',state:'idle',available:true,availability:'available',calls:[]};
              current={...current,send_video:legacyPreference,video_camera_send_enabled:true,can_control:true};
              window.peer={device_id:'p4-device',endpoint_id:'p4',kind:'esphome',name:'P4',extension:'104',
                state:'idle',available:true,availability:'available',capabilities:['audio','video'],calls:[]};
              const original=hass.connection.sendMessagePromise;
              hass.connection.sendMessagePromise=async request=>{
                if(request.type==='voip_stack/resolve_device')return phone;
                if(request.type==='auth/sign_path')return {path:'/video'};
                if(request.type==='call_service')return (await fetch('/call',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(request.service_data)})).json();
                return original(request);
              };
              const service=hass.callService;hass.callService=async(domain,action,data)=>{
                await service(domain,action,data);
                if(action==='set_send_video'){savedPreference=data.send_video;push({send_video:savedPreference})}
              };
              const subscribe=hass.connection.subscribeMessage;
              hass.connection.subscribeMessage=async(callback,request)=>{
                if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
                const item={callback,request,active:true};streams.push(item);
                queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[phone,peer]}));return()=>{item.active=false};
              };
              await import('/voip-stack-card.js');await import('/voip-stack-dashboard-card.js');
              window.dashboard=document.createElement('voip-stack-dashboard-card');dashboard.setConfig({device_id:phone.device_id});
              document.body.append(dashboard);root.provideHass(dashboard);window.engine=__voipStackEngine;
              engine.prepareAudioCall=async()=>{};
            }""", not camera_on)
            page.wait_for_function("dashboard._phoneView?._softphoneSnapshot?.endpoint_id===phone.endpoint_id")
            page.evaluate("dashboard._els.options.click()")
            checkbox = page.get_by_label("Send Camera", exact=True)
            assert not checkbox.is_checked()
            if camera_on:
                checkbox.check()
                page.wait_for_function("engine.cameraSendPreference()")
            assert checkbox.is_checked() is camera_on
            page.evaluate("dashboard._els.options.click()")
            page.get_by_role("button", name="P4, 104", exact=False).click()
            page.wait_for_function("!dashboard._pending")
            # Preserve the exact production payload and state before the assertion.
            (tmp_path / "outgoing.json").write_text(json.dumps({"outbound": outbound,
                "state": page.evaluate("({pref:current.send_video,owner:dashboard._owner(),embedded:dashboard._phoneView._getSoftphoneEndpointId()})")}, indent=2))
            assert outbound[-1]["send_video"] is camera_on
            assert outbound[-1]["receive_video"] is True
            page.evaluate("""async()=>{
              window.card=dashboard._phoneView;
              push({state:'in_call',call_id:'dashboard-outgoing',direction:'outgoing',video_active:true,video_direction:'sendrecv'});
              engine._callId=current.call_id;engine._endpointId=current.endpoint_id;
              await engine._ensureVideo(current);card._render();
              // The real receiver paints one decoded remote frame to expose the call toolbar.
              const bitmap=await createImageBitmap(cameraSource);
              engine._video._receiver._queueDecodedFrame({bitmap,displayWidth:160,displayHeight:120,timestamp:1000,close:()=>bitmap.close()});
            }""")
            page.wait_for_function("engine._video.visible")
            page.evaluate("card._els.settingsBtn.click()")
            # Opening either gear starts an actual asynchronous device scan.
            # Compare the panels once that scan has completed on each side,
            # rather than racing the temporary disabled state of its selectors.
            page.wait_for_function("!card._mediaDeviceBusy")
            assert checkbox.is_checked() is camera_on
            # Both gears expose one complete panel, retaining the same control
            # nodes, handlers and values, including every device selector.
            page.evaluate("""()=>{
              window.commonPanel=card._els.settingsPanel;
              window.commonControls=[...commonPanel.querySelectorAll('input,select,button,a')];
              window.controlState=()=>commonControls.map(node=>({tag:node.tagName,type:node.type,
                value:node.value,checked:node.checked,disabled:node.disabled,hidden:node.hidden}));
              window.beforeControls=controlState();
              card._els.settingsBtn.click();dashboard._els.options.click();
            }""")
            page.wait_for_function("!card._mediaDeviceBusy")
            assert page.evaluate("card._els.settingsPanel===commonPanel && commonControls.every(node=>commonPanel.contains(node))")
            assert page.evaluate("controlState()") == page.evaluate("beforeControls")
            assert page.evaluate("commonControls.filter(node=>node.tagName==='INPUT').length") >= 5
            assert page.evaluate("engine.videoCameraEnabledFor(phone.endpoint_id,current.call_id)") is camera_on
            if camera_on:
                page.wait_for_function("engine._video.stats.sent>=2")
                assert any(packet[6:8] == b"\xff\xd8" for packet in packets)
            else:
                assert not packets
            assert page.evaluate("engine.cameraSendPreference()") is camera_on
            assert page.evaluate("current.send_video") is (not camera_on)
            assert page.evaluate("services.filter(call=>call.service==='set_send_video').length") == 0
            assert page.evaluate("dashboard._phoneView===card && card._getSoftphoneEndpointId()===dashboard._owner().endpoint_id")
            page.screenshot(path=str(tmp_path / "camera-state.png"))
            page.evaluate("async()=>{await engine._video.close();clearInterval(paintTimer)}")
            assert not errors
        finally:
            browser.close()
