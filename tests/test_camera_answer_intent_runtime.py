"""Per-call camera authorization stays independent of the saved phone preference."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from .test_frontend_popup_browser import BOOTSTRAP


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "custom_components/voip_stack/frontend"
pytestmark = pytest.mark.js_runtime


def test_video_session_uses_server_camera_authorization_before_preference():
    script = r"""
import assert from 'node:assert/strict';
import vm from 'node:vm';
import {createFrontendLoader} from LOADER;
let hello={can_send:true,can_receive:true,camera_send_enabled:true,
 send:{encoding:'JPEG',codec:'jpeg'},receive:{encoding:'JPEG',codec:'jpeg'}};
const unrefTimer=(cb,ms)=>{const timer=setTimeout(cb,ms);timer.unref();return timer};
class Socket extends EventTarget {
 static OPEN=1;
 constructor(){super();this.readyState=1;queueMicrotask(()=>{
   this.onopen(new Event('open'));this.onmessage({data:JSON.stringify(hello)});
 });}
 send(){}
 close(){this.readyState=3;}
}
const context=vm.createContext({EventTarget,Event,URL,console,performance,
 setTimeout:unrefTimer,clearTimeout,WebSocket:Socket,
 window:{isSecureContext:true,location:{protocol:'https:',host:'phone.test'},setTimeout:unrefTimer},
 CustomEvent:class extends Event{constructor(type,init){super(type);this.detail=init?.detail}}});
const loader=createFrontendLoader(FRONTEND,context,'https://phone.test/voip-stack-video.js?v=intent');
const Video=(await loader.load('voip-stack-video.js')).namespace.VoipStackVideo;
const video=new Video();video.configure({callWS:async()=>({path:'/video'})},'owner');
let senders=0;
video._receiver._setupJpegDecoder=async()=>{};
video._sender._ensureSender=async()=>{senders++;video._sender._encoder={state:'configured',close(){this.state='closed'}}};
await video.start({call_id:'answered-video',endpoint_id:'desk',video_active:true,send_video:false});
await Promise.resolve();
assert.equal(video.cameraEnabled,true,'An explicitly answered video call uses its server authorization');
assert.equal(senders,1);
const ws=video._ws;
await video._applyMediaUpdate({...hello,can_send:false,camera_send_enabled:false,media_generation:1},ws,video.callId);
assert.equal(video.cameraEnabled,false,'OFF revokes the call authorization even when saved preference was already false');
assert.equal(video._canSend,false);
await video._applyMediaUpdate({...hello,media_generation:2},ws,video.callId);
await Promise.resolve();
assert.equal(video.cameraEnabled,true);
assert.equal(senders,2);
await video.close();
assert.equal(video.cameraEnabled,false,'Terminal cleanup retires this call authorization');
hello={...hello,can_send:false,camera_send_enabled:false};
await video.start({call_id:'next-receive-only',endpoint_id:'desk',video_active:true,send_video:true});
assert.equal(video.cameraEnabled,false,'Server receive-only authorization wins over a saved true preference');
assert.equal(senders,2);
await video.close();
""".replace("LOADER", json.dumps((ROOT / "tests/support/frontend_module_loader.js").as_uri())).replace("FRONTEND", json.dumps(str(FRONTEND)))
    result = subprocess.run(["node", "--no-warnings", "--experimental-vm-modules", "--input-type=module", "-e", script],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.browser_real
@pytest.mark.parametrize("allow_camera", [True, False])
def test_chromium_answer_video_preserves_preference_and_follows_owned_media(allow_camera, tmp_path):
    """Real card/engine/session/sender with controlled HA and authenticated media I/O."""
    from playwright.sync_api import sync_playwright

    assert shutil.which("chromium")
    hello = {"state": "in_call", "call_id": "answered-video", "can_receive": True,
             "can_send": allow_camera, "camera_send_enabled": allow_camera, "media_generation": 0,
             "direction": "sendrecv" if allow_camera else "recvonly",
             "send": {"encoding": "JPEG", "codec": "jpeg", "clock_rate": 90000, "max_framerate": 10},
             "receive": {"encoding": "JPEG", "codec": "jpeg", "clock_rate": 90000}}
    sockets, packets, errors = [], [], []
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        try:
            page = browser.new_page(viewport={"width": 700, "height": 900})
            page.set_default_timeout(4000)
            page.on("pageerror", lambda error: errors.append(str(error)))

            def assets(route):
                name = route.request.url.split("/")[-1].split("?")[0]
                source = FRONTEND / name
                route.fulfill(content_type="text/javascript" if source.is_file() else "text/html",
                              body=source.read_text() if source.is_file() else "<!doctype html><html><body></body></html>")

            def media(socket):
                sockets.append(socket)
                socket.on_message(lambda packet: packets.append(packet) if isinstance(packet, bytes) else None)
                socket.send(json.dumps(hello))

            page.route("https://phone.test/**", assets)
            page.route_web_socket("wss://phone.test/video*", media)
            page.goto("https://phone.test/")
            page.evaluate(BOOTSTRAP)
            page.evaluate("""async allowed=>{
              window.captures=[];window.savedPreference=!allowed;
              const source=window.cameraSource=document.createElement('canvas');source.width=160;source.height=120;
              const paint=()=>{const ctx=source.getContext('2d');ctx.fillStyle='#00ff00';ctx.fillRect(0,0,160,120)};
              paint();window.paintTimer=setInterval(paint,40);
              navigator.mediaDevices.getUserMedia=async options=>{
                if(options.audio)throw Error('Unexpected audio acquisition in the camera fixture');
                const stream=source.captureStream(15);captures.push(stream);return stream;
              };
              const service=hass.callService;
              hass.callService=async(domain,action,data)=>{
                await service(domain,action,data);
                if(action==='set_send_video'){savedPreference=data.send_video;push({send_video:savedPreference});}
              };
              const send=hass.connection.sendMessagePromise;
              hass.connection.sendMessagePromise=async request=>{
                if(request.type==='auth/sign_path')return {path:'/video'};
                if(request.type==='voip_stack/resolve_device')return phone;
                return send(request);
              };
              current={...current,state:'ringing',call_id:'answered-video',direction:'incoming',caller:'Independent caller',
                video_offered:true,send_video:savedPreference,video_camera_send_enabled:allowed,can_attach_media:false,can_control:true};
              await import('/voip-stack-card.js');
              window.card=document.createElement('voip-stack-card');card.setConfig({mode:'ha_softphone',device_id:phone.device_id});
              document.body.append(card);root.provideHass(card);
              window.engine=__voipStackEngine;
              engine.prepareAudioCall=async()=>{};
              card._ensureHaSoftphoneAudioPath=()=>{};
            }""", allow_camera)
            page.wait_for_function("card._softphoneSnapshot?.call_id==='answered-video'")
            page.evaluate("card.answerPhoneCall({video:true})")
            answer = page.evaluate("services.find(call=>call.service==='answer')")
            assert answer["data"]["send_video"] is allow_camera
            assert answer["data"]["accept_video"] is True
            assert page.evaluate("card._softphoneSnapshot.send_video") is (not allow_camera)
            page.evaluate("""async allowed=>{
              push({state:'in_call',video_active:true,video_direction:allowed?'sendrecv':'recvonly'});
              engine._callId=current.call_id;engine._endpointId=current.endpoint_id;
              await engine._ensureVideo(current);
              window.video=engine._video;
              card._settingsOpen=true;card._render();
            }""", allow_camera)
            state = page.evaluate("({enabled:video.cameraEnabled,allowed:video.canSend,pref:current.send_video,checked:card._els.videoCameraCheckbox.checked,stats:video.stats})")
            (tmp_path / "initial-camera-intent.json").write_text(json.dumps(state, indent=2))
            page.screenshot(path=str(tmp_path / "initial-camera-intent.png"))
            assert state["enabled"] is allow_camera
            assert state["checked"] is allow_camera
            if allow_camera:
                page.wait_for_function("video.stats.sent>=2")
                assert any(packet[6:8] == b"\xff\xd8" for packet in packets)
                # Repeated backend snapshots cannot overwrite this call's camera authorization.
                page.evaluate("engine._ensureVideo(current)")
                assert page.evaluate("video.cameraEnabled") is True
                checkbox = page.get_by_label("Send Camera", exact=True)
                checkbox.click()
                assert page.evaluate("services.at(-1).service") == "set_send_video"
                assert page.evaluate("services.at(-1).data.send_video") is False
                # The server publishes the committed media contract, including
                # OFF when the persisted preference was already false.
                sockets[-1].send(json.dumps({**hello, "type": "media_update", "can_send": False,
                                            "camera_send_enabled": False, "media_generation": 1}))
                page.wait_for_function("!video.cameraEnabled && !video._canSend")
                assert not checkbox.is_checked()
                assert page.evaluate("captures.every(stream=>stream.getTracks().every(track=>track.readyState==='ended'))")
                checkbox.click()
                assert page.evaluate("services.at(-1).data.send_video") is True
                sockets[-1].send(json.dumps({**hello, "type": "media_update", "media_generation": 2}))
                page.wait_for_function("video.cameraEnabled && video._canSend")
                assert checkbox.is_checked()
                checkbox.click()
                sockets[-1].send(json.dumps({**hello, "type": "media_update", "can_send": False,
                                            "camera_send_enabled": False, "media_generation": 3}))
                page.wait_for_function("!video.cameraEnabled && !video._canSend")
                assert not checkbox.is_checked()
                # Another phone/call must use its own configured preference.
                assert page.evaluate("engine.videoCameraEnabledFor('another-phone',current.call_id)") is None
                assert page.evaluate("engine.videoCameraEnabledFor(current.endpoint_id,'another-call')") is None
            else:
                assert page.evaluate("captures.length") == 0
                assert not packets
            assert page.evaluate("services.filter(call=>call.service==='set_send_video').length") == (3 if allow_camera else 0)
            assert page.evaluate("savedPreference") is (not allow_camera)
            page.evaluate("""async()=>{
              await video.close();engine._callId='';engine._endpointId='';
              push({state:'idle',call_id:'',video_active:false,send_video:savedPreference});
              card._settingsOpen=true;card._render();clearInterval(paintTimer);
            }""")
            assert page.get_by_label("Send Camera", exact=True).is_checked() is (not allow_camera)
            assert page.evaluate("captures.every(stream=>stream.getTracks().every(track=>track.readyState==='ended'))")
            captures_before = page.evaluate("captures.length")
            hello.update(call_id="next-receive-only", can_send=False, camera_send_enabled=False,
                         media_generation=0, direction="recvonly")
            page.evaluate("""async()=>{
              push({state:'in_call',call_id:'next-receive-only',video_active:true,video_direction:'recvonly'});
              engine._callId=current.call_id;engine._endpointId=current.endpoint_id;
              await engine._ensureVideo(current);card._render();
            }""")
            assert page.evaluate("video.cameraEnabled") is False
            assert not page.get_by_label("Send Camera", exact=True).is_checked()
            assert page.evaluate("captures.length") == captures_before
            assert page.evaluate("current.send_video") is (not allow_camera)
            page.evaluate("video.close()")
            assert not errors
        finally:
            browser.close()
