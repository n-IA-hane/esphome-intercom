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
@pytest.mark.parametrize("allow_camera,answer_video", [(True, True), (False, True), (False, False)])
def test_chromium_answer_video_preserves_preference_and_follows_owned_media(allow_camera, answer_video, tmp_path):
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
                if(action==='set_send_video'){push({
                  video_requested:data.send_video,video_negotiated:true,video_status:'active',video_failure_reason:'',
                  video_direction:data.send_video?'sendrecv':'recvonly'});}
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
            page.evaluate("video => card.answerPhoneCall({video})", answer_video)
            answer = page.evaluate("services.find(call=>call.service==='answer')")
            assert answer["data"]["send_video"] is allow_camera
            assert "accept_video" not in answer["data"], "Local camera choice must preserve automatic remote video"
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
              push({state:'idle',call_id:current.call_id,video_active:false,send_video:savedPreference});
              card._settingsOpen=true;card._render();clearInterval(paintTimer);
            }""")
            assert not page.get_by_label("Send Camera", exact=True).is_checked()
            assert page.evaluate("engine.cameraSendPreference()") is False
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


@pytest.fixture
def camera_pending_page():
    """Production dashboard/card/engine/video with separately deferred HA and media I/O."""
    from playwright.sync_api import sync_playwright

    hello = {"can_receive": True, "can_send": True, "camera_send_enabled": True,
             "media_generation": 0, "direction": "sendrecv",
             "send": {"encoding": "JPEG", "codec": "jpeg", "clock_rate": 90000, "max_framerate": 10},
             "receive": {"encoding": "JPEG", "codec": "jpeg", "clock_rate": 90000}}
    sockets = []
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        page = browser.new_page(viewport={"width": 760, "height": 900})
        page.set_default_timeout(4000)

        def assets(route):
            path = FRONTEND / route.request.url.split("/")[-1].split("?")[0]
            route.fulfill(content_type="text/javascript" if path.is_file() else "text/html",
                          body=path.read_text() if path.is_file() else "<!doctype html><html><body></body></html>")

        def media(socket):
            sockets.append(socket)
            socket.send(json.dumps(hello))

        page.route("https://phone.test/**", assets)
        page.route_web_socket("wss://phone.test/video*", media)
        page.goto("https://phone.test/")
        page.evaluate(BOOTSTRAP)
        page.evaluate("""async()=>{
          window.cameraStreams=[];window.cameraRpc=[];window.savedPreference=false;
          window.push=patch=>{
            const changed=patch.state!==undefined&&patch.state!==current.state;
            current={...current,...patch,sequence:current.sequence+Number(changed)};
            for(const item of streams)if(item.active&&item.request.type==='voip_stack/subscribe_ha_softphone_state')item.callback(current);
          };
          window.cameraSource=document.createElement('canvas');cameraSource.width=160;cameraSource.height=120;
          cameraSource.getContext('2d').fillRect(0,0,160,120);
          navigator.mediaDevices.getUserMedia=async()=>{const stream=cameraSource.captureStream(15);cameraStreams.push(stream);return stream};
          phone={...phone,kind:'sip_account',state:'in_call',availability:'available',calls:[{
            id:'camera-call',generation:7,state:'confirmed',direction:'incoming',peer_name:'Caller'}]};
          current={...current,state:'in_call',call_id:'camera-call',generation:7,video_active:true,
            video_direction:'sendrecv',video_requested:true,video_negotiated:true,video_status:'active',
            send_video:false,video_camera_send_enabled:true,can_control:true,can_attach_media:false};
          const send=hass.connection.sendMessagePromise;
          hass.connection.sendMessagePromise=async request=>{
            if(request.type==='voip_stack/resolve_device')return {device:phone};
            if(request.type==='auth/sign_path')return {path:'/video'};
            return send(request);
          };
          const subscribe=hass.connection.subscribeMessage;
          hass.connection.subscribeMessage=async(callback,request)=>{
            if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
            const item={callback,request,active:true};streams.push(item);
            queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[phone]}));return()=>{item.active=false};
          };
          const service=hass.callService;
          hass.callService=async(domain,action,data)=>{
            await service(domain,action,data);
            if(action==='set_send_video')return new Promise((resolve,reject)=>cameraRpc.push({data,resolve,reject}));
          };
          window.ackRpc=(patch={})=>{const rpc=cameraRpc.at(-1);const requested=rpc.data.send_video;
            // The admitted call intent commits without writing an account preference.
            current={...current,video_requested:requested,
              video_negotiated:true,video_status:'active',video_failure_reason:'',
              video_direction:requested?'sendrecv':'recvonly',...patch};
            for(const item of streams)if(item.active&&item.request.type==='voip_stack/subscribe_ha_softphone_state')item.callback(current);
            rpc.resolve();};
          await import('/voip-stack-card.js');await import('/voip-stack-dashboard-card.js');
          window.dashboard=document.createElement('voip-stack-dashboard-card');dashboard.setConfig({device_id:phone.device_id});
          document.body.append(dashboard);root.provideHass(dashboard);window.engine=__voipStackEngine;
          engine.prepareAudioCall=async()=>{};
        }""")
        page.wait_for_function("dashboard._phoneView?._softphoneSnapshot?.call_id==='camera-call'")
        page.evaluate("""async()=>{
          window.card=dashboard._phoneView;card._ensureHaSoftphoneAudioPath=()=>{};
          engine._callId=current.call_id;engine._endpointId=current.endpoint_id;
          await engine._ensureVideo(current);window.video=engine._video;
          const bitmap=await createImageBitmap(cameraSource);
          video._receiver._queueDecodedFrame({bitmap,displayWidth:160,displayHeight:120,timestamp:1000,close:()=>bitmap.close()});
          dashboard._els.options.click();window.commonPanel=card._els.settingsPanel;
        }""")
        page.wait_for_function("video.active && card._settingsOpen")
        try:
            yield page, sockets, hello
        finally:
            browser.close()


def camera_control_state(page):
    return page.evaluate("""()=>({checked:card._els.videoCameraCheckbox.checked,
      disabled:card._els.videoCameraCheckbox.disabled,busy:card._els.videoCameraCheckbox.getAttribute('aria-busy'),
      engine:engine.videoCameraEnabledFor(current.endpoint_id,current.call_id),rpc:cameraRpc.length,
      hangupDisabled:card._els.hangupBtn.disabled})""")


@pytest.mark.browser_real
def test_camera_requested_value_stays_busy_until_media_commit_through_both_gears(camera_pending_page, tmp_path):
    page, sockets, hello = camera_pending_page
    checkbox = page.get_by_label("Send Camera", exact=True)
    for index, requested in enumerate((False, True), 1):
        checkbox.click()
        page.evaluate("() => new Promise(requestAnimationFrame)")
        before = camera_control_state(page)
        (tmp_path / f"requested-{index}.json").write_text(json.dumps(before, indent=2))
        assert before["checked"] is requested
        assert before["disabled"] and before["busy"] == "true"
        assert not before["hangupDisabled"]
        page.wait_for_function("count=>cameraRpc.length===count", arg=index)
        page.evaluate("ackRpc()")
        page.evaluate("() => new Promise(requestAnimationFrame)")
        after_rpc = camera_control_state(page)
        assert after_rpc["checked"] is requested and after_rpc["disabled"]
        assert after_rpc["engine"] is (not requested)
        sockets[-1].send(json.dumps({**hello, "type": "media_update", "can_send": requested,
            "camera_send_enabled": requested, "direction": "sendrecv" if requested else "recvonly",
            "media_generation": index}))
        page.wait_for_function("!card._els.videoCameraCheckbox.disabled")
        assert checkbox.is_checked() is requested
        assert page.evaluate("card._els.videoCameraCheckbox.getAttribute('aria-busy')") == "false"
        assert page.evaluate("cameraRpc.at(-1).data") == {"device_id": "desk-device",
            "send_video": requested, "media_client_id": page.evaluate("engine.mediaClientId"),
            "call_id": "camera-call", "expected_generation": 7}
        page.evaluate("card._els.settingsBtn.click();card._els.settingsBtn.click()")
        assert page.evaluate("card._els.settingsPanel===commonPanel")
    assert page.evaluate("cameraRpc.length") == 2


@pytest.mark.browser_real
@pytest.mark.parametrize("outcome", ["rpc_error", "permission_denied", "peer_rejected", "audio_only"])
def test_camera_pending_finishes_from_existing_failure_or_intent_result(camera_pending_page, outcome):
    page, sockets, hello = camera_pending_page
    sockets[-1].send(json.dumps({**hello, "type": "media_update", "can_send": False,
        "camera_send_enabled": False, "media_generation": 1, "direction": "recvonly"}))
    page.wait_for_function("!video.cameraEnabled")
    page.evaluate("push({video_direction:'recvonly'})")
    if outcome == "permission_denied":
        page.evaluate("()=>{navigator.mediaDevices.getUserMedia=async()=>{throw Error('Permission denied')}}")
    page.get_by_label("Send Camera", exact=True).click()
    if outcome == "permission_denied":
        page.wait_for_function("!card._els.videoCameraCheckbox.disabled && !!card._errorMsg")
        assert page.evaluate("cameraRpc.length") == 0
    else:
        page.wait_for_function("cameraRpc.length===1")
        if outcome == "rpc_error":
            page.evaluate("cameraRpc[0].reject(Error('RPC rejected'))")
        else:
            page.evaluate("""outcome=>ackRpc({last_sip_event:'ACK',video_requested:true,
              video_status:'rejected',video_failure_reason:outcome==='peer_rejected'?'sip_488':'video_rejected',
              video_negotiated:outcome==='peer_rejected',video_active:outcome==='peer_rejected',
              video_direction:'recvonly'})""", outcome)
        page.wait_for_function("!card._els.videoCameraCheckbox.disabled")
    assert not page.get_by_label("Send Camera", exact=True).is_checked()
    assert page.evaluate("card._els.videoCameraCheckbox.getAttribute('aria-busy')") == "false"


@pytest.mark.browser_real
@pytest.mark.parametrize("replacement", ["account", "call", "generation"])
def test_camera_permission_continuation_cannot_send_or_mark_busy_on_a_replacement(camera_pending_page, replacement):
    page, sockets, hello = camera_pending_page
    sockets[-1].send(json.dumps({**hello, "type": "media_update", "can_send": False,
        "camera_send_enabled": False, "media_generation": 1, "direction": "recvonly"}))
    page.wait_for_function("!video.cameraEnabled")
    page.evaluate("()=>{navigator.mediaDevices.getUserMedia=()=>new Promise(resolve=>window.allowCamera=resolve)}")
    page.get_by_label("Send Camera", exact=True).click()
    page.wait_for_function("!!window.allowCamera")
    page.evaluate("""replacement=>{
      if(replacement==='account')card.setConfig({mode:'ha_softphone',device_id:'another-device'});
      else push(replacement==='call'?{call_id:'replacement',video_active:false}:{generation:8});
      allowCamera(cameraSource.captureStream(15));
    }""", replacement)
    page.evaluate("() => new Promise(requestAnimationFrame)")
    assert page.evaluate("cameraRpc.length") == 0
    assert page.evaluate("card._els.videoCameraCheckbox.disabled") is False
    assert page.evaluate("card._errorMsg") == ""


@pytest.mark.browser_real
@pytest.mark.parametrize("state", ["idle", "held"])
def test_local_camera_choice_does_not_wait_for_an_inapplicable_media_update(camera_pending_page, state):
    page, _sockets, _hello = camera_pending_page
    page.evaluate("""async state=>{
      if(state==='idle'){await video.close();engine._callId='';engine._endpointId=''}
      push({state});
    }""", state)
    requested = state == "idle"
    page.get_by_label("Send Camera", exact=True).click()
    page.wait_for_function("card._videoCameraPending===null")
    page.wait_for_function("!card._els.videoCameraCheckbox.disabled")
    assert page.evaluate("cameraRpc.length") == 0
    assert page.evaluate("engine.cameraSendPreference()") is requested
    assert page.evaluate("current.send_video") is False
    assert page.evaluate("card._els.videoCameraCheckbox.checked") is True
    assert page.evaluate("card._els.videoCameraCheckbox.getAttribute('aria-busy')") == "false"


@pytest.mark.browser_real
@pytest.mark.parametrize("access", ["webview-granted", "webview-denied", "another-document"])
def test_send_camera_checks_the_document_and_native_camera_permission(camera_pending_page, access):
    page, _sockets, _hello = camera_pending_page
    page.evaluate("""async access=>{
      await video.close();
      engine._callId=''; engine._endpointId='';
      push({state:access==='another-document'?'in_call':'idle',
        media_owner:access==='another-document'?'other':'available',
        video_active:false,video_direction:'inactive',send_video:false});
      window.cameraOpens=0;window.probedTracks=[];
      Object.defineProperty(navigator,'permissions',{configurable:true,value:{
        query:async()=>({state:'denied'})}});
      navigator.mediaDevices.getUserMedia=async()=>{
        cameraOpens++;
        if(access==='webview-denied')throw new DOMException('Not allowed','NotAllowedError');
        const stream=cameraSource.captureStream(10);probedTracks.push(...stream.getTracks());return stream;
      };
    }""", access)
    checkbox = page.get_by_label("Send Camera", exact=True)
    checkbox.click()
    if access in ("webview-granted", "another-document"):
        # The user contract permits this client's next-call preference while
        # another document owns the call, with no RPC or remote media change.
        page.wait_for_function("engine.cameraSendPreference()")
        assert page.evaluate("probedTracks.map(track=>track.readyState)") == ["ended"]
        assert page.evaluate("cameraRpc.length") == 0
        assert page.evaluate("current.video_active") is False
        assert page.evaluate("current.send_video") is False
    else:
        page.wait_for_function("!!card._errorMsg")
        assert page.evaluate("cameraRpc.length") == 0
        assert not checkbox.is_checked()
    assert page.evaluate("cameraOpens") == 1


@pytest.mark.browser_real
def test_camera_rpc_failure_does_not_leak_feedback_into_the_next_call(camera_pending_page):
    page, _sockets, _hello = camera_pending_page
    page.get_by_label("Send Camera", exact=True).click()
    page.wait_for_function("cameraRpc.length===1")
    page.evaluate("""()=>{
      push({call_id:'replacement',generation:8,video_active:false,video_direction:'inactive'});
      cameraRpc[0].reject(Error('Old call failed'));
    }""")
    page.evaluate("() => new Promise(requestAnimationFrame)")
    assert not page.get_by_label("Send Camera", exact=True).is_disabled()
    assert not page.get_by_label("Send Camera", exact=True).is_checked()
    assert page.evaluate("card._errorMsg") == ""
    assert page.evaluate("cameraRpc[0].data") == {"device_id": "desk-device", "send_video": False,
        "call_id": "camera-call", "expected_generation": 7, "media_client_id": page.evaluate("engine.mediaClientId")}


@pytest.mark.browser_real
def test_negative_camera_retry_needs_own_rpc_and_fresh_read_with_unchanged_sequence(camera_pending_page):
    page, sockets, hello = camera_pending_page
    sockets[-1].send(json.dumps({**hello, "type": "media_update", "can_send": False,
        "camera_send_enabled": False, "media_generation": 1, "direction": "recvonly"}))
    page.wait_for_function("!video.cameraEnabled")
    page.evaluate("""()=>{
      window.oldRejection={last_sip_event:'rtp_media',video_requested:true,video_negotiated:true,
        video_status:'degraded',video_failure_reason:'sip_488',video_direction:'recvonly'};
      push(oldRejection);window.sameSequence=current.sequence;window.freshReads=[];
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=request=>request.type==='voip_stack/ha_softphone_state'
        ?new Promise(resolve=>freshReads.push({request,resolve})):send(request);
    }""")
    checkbox = page.get_by_label("Send Camera", exact=True)
    for retry in range(1, 3):
        checkbox.click()
        page.wait_for_function("count=>cameraRpc.length===count", arg=retry)
        page.evaluate("push(oldRejection)")
        page.evaluate("() => new Promise(requestAnimationFrame)")
        assert checkbox.is_checked() and checkbox.is_disabled()
        assert page.evaluate("freshReads.length") == retry - 1
        page.evaluate("ackRpc(oldRejection)")
        page.wait_for_function("count=>freshReads.length===count", arg=retry)
        assert checkbox.is_checked() and checkbox.is_disabled()
        page.evaluate("freshReads.at(-1).resolve({...current})")
        page.wait_for_function("!card._els.videoCameraCheckbox.disabled")
        assert not checkbox.is_checked()
        assert page.evaluate("current.sequence") == page.evaluate("sameSequence")
    assert page.evaluate("freshReads.length") == 2


@pytest.mark.browser_real
@pytest.mark.parametrize("winner", ["default", "intent"])
def test_camera_pending_yields_to_a_later_controller_result(camera_pending_page, winner):
    page, sockets, hello = camera_pending_page
    sockets[-1].send(json.dumps({**hello, "type": "media_update", "can_send": False,
        "camera_send_enabled": False, "media_generation": 1, "direction": "recvonly"}))
    page.wait_for_function("!video.cameraEnabled")
    page.get_by_label("Send Camera", exact=True).click()
    page.wait_for_function("cameraRpc.length===1")
    page.evaluate("ackRpc()")
    page.wait_for_function("card._videoCameraPending?.confirmed")
    page.evaluate("""winner=>push({send_video:winner==='intent',video_requested:false,
      video_direction:'recvonly',last_sip_event:'ACK'})""", winner)
    assert not page.get_by_label("Send Camera", exact=True).is_disabled()
    assert not page.get_by_label("Send Camera", exact=True).is_checked()


@pytest.mark.browser_real
@pytest.mark.parametrize("ending", ["idle", "detach"])
def test_camera_pending_clears_on_idle_or_view_detach(camera_pending_page, ending):
    page, _sockets, _hello = camera_pending_page
    page.get_by_label("Send Camera", exact=True).click()
    page.wait_for_function("cameraRpc.length===1")
    if ending == "idle":
        page.evaluate("push({state:'idle'})")
    else:
        page.evaluate("card.remove();dashboard._els.phoneHost.append(card)")
    assert page.evaluate("card._videoCameraPending") is None
    assert page.evaluate("card._els.videoCameraCheckbox.disabled") is False
    assert page.evaluate("card._els.videoCameraCheckbox.getAttribute('aria-busy')") == "false"
    page.evaluate("cameraRpc[0].reject(Error('Late old camera error'))")
    page.evaluate("() => new Promise(requestAnimationFrame)")
    assert page.evaluate("card._errorMsg") == ""


@pytest.mark.browser_real
def test_idle_camera_local_choice_ignores_a_later_legacy_account_push(camera_pending_page):
    page, _sockets, _hello = camera_pending_page
    page.evaluate("""async()=>{
      await video.close();engine._callId='';engine._endpointId='';push({state:'idle'});
    }""")
    page.get_by_label("Send Camera", exact=True).click()
    page.wait_for_function("engine.cameraSendPreference()")
    page.evaluate("push({send_video:false})")
    page.wait_for_function("!card._els.videoCameraCheckbox.disabled")
    assert page.get_by_label("Send Camera", exact=True).is_checked()
    assert page.evaluate("cameraRpc.length") == 0
    page.evaluate("push({send_video:true})")
    assert page.get_by_label("Send Camera", exact=True).is_checked()
    assert page.evaluate("card._errorMsg") == ""
