"""Browser presentation tests with the real page engine and controlled HA I/O."""

from pathlib import Path
import shutil

import pytest

ROOT = Path(__file__).resolve().parents[1]
FRONT = ROOT / "custom_components/voip_stack/frontend"
pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


BOOTSTRAP = """async () => {
          window.services=[]; window.streams=[]; window.contexts=0; window.mics=0;
          window.popupBindings={}; window.bindingRequests=[];
          const Context=window.AudioContext;
          window.AudioContext=class extends Context {constructor(...args){super(...args);contexts++;}};
          navigator.mediaDevices={enumerateDevices:async()=>[],addEventListener(){},
            getUserMedia:async()=>{mics++;throw Error('No media requested by this presentation test');}};
          window.phone={browser_client:true,device_id:'desk-device',endpoint_id:'browser:desk',name:'Desk',capabilities:['audio','video']};
          window.current={state:'idle',call_id:'',device_id:phone.device_id,endpoint_id:phone.endpoint_id,
            enabled:true,available:true,sequence:1,revision:1,capabilities:['audio','video']};
          const connection=new EventTarget();
          connection.subscribeMessage=async(callback,request)=>{
            const record={callback,request,active:true};streams.push(record);
            if(request.type==='voip_stack/subscribe_browser_terminal')queueMicrotask(()=>callback({endpoint_id:request.endpoint_id||phone.endpoint_id,renew_after:60}));
            if(request.type==='voip_stack/subscribe_account_state')queueMicrotask(()=>callback(current));
            if(request.type==='voip_stack/subscribe_phone_states')queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[]}));
            return()=>{record.active=false;};
          };
          connection.sendMessagePromise=async request=>{
            if(request.type==='voip_stack/ha_popup_binding'){bindingRequests.push(request);return popupBindings[request.binding_id]||null;}
            if(request.type==='voip_stack/set_ha_popup_binding'){bindingRequests.push(request);return popupBindings[request.binding_id]={...request};}
            if(request.type==='voip_stack/renew_browser_terminal')return {endpoint_ids:[phone.endpoint_id],renew_after:60};
            if(request.type==='voip_stack/list_devices')return {devices:[phone],entity_ids:{}};
            if(request.type==='voip_stack/account_state')return current;
            throw Error('Unexpected WS request '+request.type);
          };
          window.hass={connection,user:{id:'ordinary-user',is_admin:true},language:'en',states:{},
            config:{location_name:'Home',components:['voip_stack']},
            callWS:request=>connection.sendMessagePromise(request),
            callService:async(domain,service,data)=>{services.push({domain,service,data});}};
          window.push=patch=>{
            current={...current,...patch,sequence:current.sequence+1,revision:current.revision+1};
            for(const item of [...streams])if(item.active&&item.request.type==='voip_stack/subscribe_account_state')item.callback(current);
          };
          class HA extends HTMLElement {
            constructor(){super();this.attachShadow({mode:'open'});this.consumers=[];this.updateComplete=Promise.resolve();
              this.renderStart=document.createComment('HA root render part');this.shadowRoot.append(this.renderStart);}
            provideHass(element){this.consumers.push(element);element.hass=hass;}
          }
          customElements.define('home-assistant',HA);
          const root=window.root=document.createElement('home-assistant');document.body.append(root);
          // Only the HA host/dialog boundary is controlled. Its native <dialog>,
          // production popup, card, engine and engine subscription sharing are real.
          root.addEventListener('show-dialog',async event=>{
            const {dialogTag,dialogImport,dialogParams}=event.detail;await dialogImport();
            let dialog=root.shadowRoot.querySelector(dialogTag);
            if(!dialog){dialog=document.createElement(dialogTag);root.provideHass(dialog);root.shadowRoot.append(dialog);}
            dialog.showDialog(dialogParams);
          });
          await import('/voip-stack-popup.js');
        }"""

@pytest.fixture
def popup_page():
    from playwright.sync_api import sync_playwright

    assert shutil.which("chromium"), "The maintained Chromium browser is required"
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
        context = browser.new_context(viewport={"width": 420, "height": 800})
        page = context.new_page()
        page.set_default_timeout(2000)

        def serve(route):
            name = route.request.url.split("/")[-1].split("?")[0]
            path = FRONT / name
            route.fulfill(
                content_type="text/javascript" if path.is_file() else "text/html",
                body=path.read_text() if path.is_file() else "<html><body></body></html>",
            )

        page.route("http://phone.test/**", serve)
        page.goto("http://phone.test/")
        page.evaluate(BOOTSTRAP)
        page.wait_for_function("!!globalThis.__voipStackPopup")
        try:
            yield page
        finally:
            browser.close()


def setup_camera_sender(page, request, *, encoding="JPEG"):
    """Use native audio READY and video codecs; replace only HA, peer and camera hardware."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    from threading import Thread
    from urllib.parse import parse_qs, urlsplit

    peer = {"audio": {}, "video": {}, "contracts": {}, "packets": {},
            "ready": [], "errors": []}
    page.on("pageerror", lambda error: peer["errors"].append(str(error)))

    class Assets(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            source = FRONT / Path(path).name
            if Path(path).name == "audio_worker_platform.mjs":
                content, kind = (ROOT / "tests/support/audio_worker_platform.mjs").read_bytes(), "text/javascript"
            elif source.is_file() and source.suffix == ".js":
                content, kind = source.read_bytes(), "text/javascript"
            elif path == "/":
                content, kind = b"<html><body></body></html>", "text/html"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Assets)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def close_assets():
        server.shutdown()
        server.server_close()
        thread.join()

    request.addfinalizer(close_assets)
    base = f"http://127.0.0.1:{server.server_port}"

    def audio(socket):
        call_id = parse_qs(urlsplit(socket.url).query)["call_id"][0]
        peer["audio"][call_id] = socket

        def received(packet):
            if isinstance(packet, str) and json.loads(packet).get("type") == "audio_ready":
                peer["ready"].append(call_id)

        socket.on_message(received)
        # The test releases the real hello after observing the prepared
        # descriptor. Camera acquisition must still be zero at this gate.

    def video(socket):
        codec = "avc1.42E01F" if encoding == "H264" else encoding.lower()
        call_id = parse_qs(urlsplit(socket.url).query)["call_id"][0]
        peer["video"][call_id] = socket
        peer["packets"][call_id] = []
        if call_id not in peer["ready"]:
            peer["errors"].append(f"Video socket preceded audio READY for {call_id}")
        socket.on_message(lambda packet: peer["packets"][call_id].append(packet)
                          if isinstance(packet, bytes) else None)
        send, receive = peer["contracts"][call_id]
        socket.send(json.dumps({
            "can_send": send, "can_receive": receive, "camera_send_enabled": send,
            "media_generation": 0,
            "send": {"encoding": encoding, "codec": codec, "clock_rate": 90000,
                     "max_framerate": 10},
            "receive": {"encoding": encoding, "codec": codec, "clock_rate": 90000},
        }))

    page.route_web_socket(base.replace("http:", "ws:") + "/api/voip_stack/ws?*", audio)
    page.route_web_socket(base.replace("http:", "ws:") + "/api/voip_stack/video_ws?*", video)
    # Loopback is a native trustworthy origin. A real asset server preserves
    # the worklet's ordinary relative imports; no loader or rewritten source.
    page.goto(base)
    assert page.evaluate("isSecureContext") is True
    page.evaluate(BOOTSTRAP)
    # A real gesture permits the subsequent native playback context to resume;
    # no autoplay or permission security switch is changed.
    page.mouse.click(10, 10)
    page.evaluate("""async()=>{
      window.cameraRequests=0;window.cameraQueries=0;window.audioPreparations=0;
      window.cameraCaptures=[];window.cameraCaptureFacts=[];window.cameraAudioReady=[];
      window.cameraAudioContexts=[];window.cameraCallAudioContexts=[];window.cameraSockets=[];
      window.cameraOscillators=[];
      const engine=__voipStackEngine;
      const original={prepareAudioCall:engine.prepareAudioCall,resumeSession:engine.resumeSession,
        prepareVideoCameraPermission:engine.prepareVideoCameraPermission,
        request:hass.connection.sendMessagePromise,capture:navigator.mediaDevices.getUserMedia,
        send:WebSocket.prototype.send,WebSocket:window.WebSocket,Worker:window.Worker,AudioContext:window.AudioContext};
      const source=document.createElement('canvas');source.width=160;source.height=120;
      const paint=()=>{const ctx=source.getContext('2d');ctx.fillStyle='#00ff00';ctx.fillRect(0,0,160,120);};
      paint();const timer=setInterval(paint,40);
      const capture=async options=>{
        if(!options.video||options.audio!==false)throw Error('Unexpected microphone acquisition');
        const snapshot=engine.accountStateFor({endpoint_id:engine.endpointId});
        cameraCaptureFacts.push({call_id:engine.callId,generation:snapshot?.generation,
          audio_ready:cameraAudioReady.includes(engine.callId),audio_running:engine._audioSession.audioContext?.state==='running',
          authorized:engine.documentMediaAuthorized(engine.callId,engine.endpointId),
          can_send:engine._video?.cameraEnabled===true});
        cameraRequests++;const stream=source.captureStream(15);cameraCaptures.push(stream);return stream;
      };
      const prepareAudio=async()=>{audioPreparations++;return true;};
      window.cameraHarness={original,capture,prepareAudio,
        restore(){clearInterval(timer);engine.prepareAudioCall=original.prepareAudioCall;
          engine.resumeSession=original.resumeSession;hass.connection.sendMessagePromise=original.request;
          navigator.mediaDevices.getUserMedia=original.capture;WebSocket.prototype.send=original.send;
          window.WebSocket=original.WebSocket;window.Worker=original.Worker;window.AudioContext=original.AudioContext;}};
      engine.prepareAudioCall=prepareAudio;
      navigator.mediaDevices.getUserMedia=capture;
      window.AudioContext=class extends original.AudioContext{
        constructor(...args){
          super(...args);cameraAudioContexts.push(this);
          const create=this.createOscillator.bind(this);
          this.createOscillator=(...options)=>{
            const node=create(...options),record={context:this,node,ended:false};
            cameraOscillators.push(record);node.addEventListener('ended',()=>{record.ended=true;});return node;
          };
        }
      };
      window.WebSocket=class extends original.WebSocket{
        constructor(url,...args){super(url,...args);cameraSockets.push(this);}
      };
      WebSocket.prototype.send=function(data){
        if(typeof data==='string'&&JSON.parse(data).type==='audio_ready'){
          cameraAudioReady.push(new URL(this.url).searchParams.get('call_id'));
        }
        return original.send.call(this,data);
      };
      Object.defineProperty(navigator.permissions,'query',{configurable:true,value:async({name})=>{
        if(name==='camera'){cameraQueries++;throw new TypeError('camera permission query unsupported');}
        return {state:'granted'};
      }});
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='auth/sign_path')return {path:request.path};
        return original.request(request);
      };
      const {installAudioWorkerPlatform}=await import('/audio_worker_platform.mjs');
      // UI acquisition/readiness unit: native ports and production media
      // driver, with the peer routed through the controlled main socket.
      // Off-main transport isolation has its separate native Chromium test.
      installAudioWorkerPlatform(globalThis,{nativePorts:true});
    }""")
    return peer


def publish_camera_media(page, peer, call_id, generation, *, send=True, receive=True, state="calling"):
    """Publish the peer's descriptor, then release audio hello before video."""
    import json

    before = page.evaluate("cameraRequests")
    peer["contracts"][call_id] = (send, receive)
    page.evaluate("patch=>push(patch)", {
        "state": state, "call_id": call_id, "generation": generation,
        "media_prepared": True, "can_attach_media": True, "media_owner": "self",
        "audio_direction": "recvonly", "video_active": send or receive,
    })
    page.wait_for_function("id=>__voipStackEngine.callId===id&&__voipStackEngine._ws?.readyState===WebSocket.OPEN", arg=call_id)
    assert page.evaluate("cameraRequests") == before
    assert call_id not in peer["video"] and call_id not in peer["ready"]
    peer["audio"][call_id].send(json.dumps({
        "tx_format": "16000:s16le:1:20", "rx_format": "16000:s16le:1:20",
        "audio_direction": "recvonly",
    }))
    page.wait_for_function("id=>cameraAudioReady.includes(id)&&__voipStackEngine._audioSession.ready", arg=call_id)
    assert peer["ready"].count(call_id) == 1
    page.evaluate("id=>cameraCallAudioContexts.push({call_id:id,context:__voipStackEngine._audioSession.audioContext})", call_id)
    if send or receive:
        page.wait_for_function("id=>__voipStackEngine._video?.callId===id&&__voipStackEngine._video.active", arg=call_id)
    if send:
        page.wait_for_function("__voipStackEngine._video.stats.sent>=2")
        assert any(packet[6:8] == b"\xff\xd8" for packet in peer["packets"][call_id])
    else:
        assert page.evaluate("cameraRequests") == before
        assert not peer["packets"].get(call_id)


def retire_camera_media(page, peer, call_id):
    """Observe track, context and socket retirement before closing the page."""
    page.evaluate("""async()=>{
      push({state:'idle',media_prepared:false,can_attach_media:false,media_owner:'other',video_active:false});
      await __voipStackEngine.close('camera-test-peer-terminal');
      // The document ringtone drains on native ended events, separately from call media.
      await __voipStackEngine._ringtoneDrain;
    }""")
    page.wait_for_function("!__voipStackEngine.mediaCleanupPending&&!__voipStackEngine._ws&&!__voipStackEngine._audioSession.audioContext")
    # Complete the peer side of the close handshake. Observe the actual native
    # socket afterward without intercepting Playwright's on_close control path.
    peer["audio"][call_id].close(code=1000)
    if call_id in peer["video"]:
        peer["video"][call_id].close(code=1000)
    page.wait_for_function("id=>cameraSockets.filter(socket=>new URL(socket.url).searchParams.get('call_id')===id).every(socket=>socket.readyState===WebSocket.CLOSED)", arg=call_id)
    assert page.evaluate("cameraCaptures.every(stream=>stream.getTracks().every(track=>track.readyState==='ended'))")
    assert page.evaluate("cameraCallAudioContexts.every(item=>item.context?.state==='closed')")
    assert page.evaluate("cameraAudioContexts.every(context=>context===__voipStackEngine._ringtoneContext||cameraCallAudioContexts.some(item=>item.context===context))")
    assert page.evaluate("__voipStackEngine._ringtoneTimer===null&&__voipStackEngine._ringtoneRequests.size===0")
    oscillators = page.evaluate("cameraOscillators.map(item=>({ended:item.ended,context:item.context.state,document_ringtone:item.context===__voipStackEngine._ringtoneContext}))")
    assert all(item["ended"] for item in oscillators), oscillators
    assert not peer["errors"]


def enable(page):
    page.evaluate("""() => {
      const settings=document.createElement('voip-stack-popup-settings');
      document.body.append(settings);settings.hass=hass;window.settings=settings;
    }""")
    page.wait_for_function("settings._select.options.length===2")
    page.locator("voip-stack-popup-settings select").select_option("desk-device")
    page.get_by_label("Receive call popups on this device").check()
    page.get_by_role("button", name="Save", exact=True).click()
    page.wait_for_function("streams.some(s=>s.active&&s.request.type==='voip_stack/subscribe_account_state')")


def incoming(page, call_id="incoming-A"):
    page.evaluate("call=>push({state:'ringing',call_id:call,direction:'incoming',caller:'Front door'})", call_id)
    page.wait_for_function("!!__voipStackPopup.dialog?._dialog.open")
    page.wait_for_function("!!__voipStackPopup.dialog?._phone?._accountSnapshot?.call_id")


@pytest.mark.parametrize("saved", [False, True])
def test_popup_phone_choices_do_not_mutate_on_unrelated_hass_updates(popup_page, saved):
    """Native account choices stay stable while HA publishes other states."""
    page = popup_page
    if saved:
        enable(page)
    else:
        page.evaluate("""() => {
          window.settings=document.createElement('voip-stack-popup-settings');
          document.body.append(settings);settings.hass=hass;
        }""")
    select = page.locator("voip-stack-popup-settings select")
    page.wait_for_function("settings.shadowRoot.querySelector('select').options.length===2")
    pending = "" if saved else "desk-device"
    select.select_option(pending)
    checkbox = page.locator("voip-stack-popup-settings input[type=checkbox]")
    checkbox.set_checked(not saved)
    select.focus()
    before = page.evaluate("""() => {
      const select=settings.shadowRoot.querySelector('select');
      window.popupOptionNodes=Array.from(select.options);
      window.popupOptionChanges=[];
      window.popupOptionObserver=new MutationObserver(records=>{
        popupOptionChanges.push(...records.map(record=>({type:record.type,target:record.target.nodeName})));
      });
      popupOptionObserver.observe(select,{childList:true,characterData:true,attributes:true,subtree:true});
      return localStorage.getItem('voip_stack_popup_phone');
    }""")
    page.evaluate("""async () => {
      for(let index=0;index<8;index++)settings.hass={...hass,
        states:{...hass.states,'sensor.unrelated':{state:String(index),attributes:{}}}};
      await Promise.resolve();
    }""")
    assert page.evaluate("popupOptionChanges") == []
    assert select.input_value() == pending
    assert checkbox.is_checked() is (not saved)
    assert page.evaluate("localStorage.getItem('voip_stack_popup_phone')") == before
    assert select.evaluate("el=>Array.from(el.options).every((option,index)=>option===popupOptionNodes[index])")

    # A real locale change updates only the placeholder, keeping the draft.
    page.evaluate("""async () => {
      settings.hass={...hass,language:'it'};
      await Promise.resolve();
    }""")
    assert select.locator("option").first.text_content() == "-- Seleziona telefono --"
    assert select.input_value() == pending
    assert checkbox.is_checked() is (not saved)
    assert page.evaluate("popupOptionChanges") == [{"type": "childList", "target": "OPTION"}]
    assert select.evaluate("el=>Array.from(el.options).every((option,index)=>option===popupOptionNodes[index])")
    page.evaluate("""async () => {
      popupOptionChanges.length=0;
      for(let index=0;index<8;index++)settings.hass={...hass,language:'it',
        states:{...hass.states,'sensor.unrelated':{state:String(index),attributes:{}}}};
      await Promise.resolve();
    }""")
    assert page.evaluate("popupOptionChanges") == []
    assert select.input_value() == pending
    assert checkbox.is_checked() is (not saved)
    assert page.evaluate("localStorage.getItem('voip_stack_popup_phone')") == before
    page.evaluate("popupOptionObserver.disconnect()")


@pytest.mark.parametrize("return_from_modal", [False, True])
def test_popup_subscription_survives_ha_loading_render(popup_page, return_from_modal):
    """Issue #153: HA replaces its loading view after initial updateComplete."""
    page = popup_page
    enable(page)
    page.evaluate("""modal=>{
      window.presenterBefore=__voipStackPopup;
      if(modal){
        const host=document.createElement('dialog');document.body.append(host);
        host.append(__voipStackPopup);__voipStackPopup.restoreMiniHost();host.remove();
      }
      for(let view=0;view<5;view++){
        while(root.renderStart.nextSibling)root.renderStart.nextSibling.remove();
        root.shadowRoot.append(document.createElement('main'));
      }
    }""", return_from_modal)
    page.wait_for_function("__voipStackPopup.isConnected")
    assert page.evaluate("presenterBefore===__voipStackPopup")
    assert page.evaluate("streams.filter(s=>s.request.type==='voip_stack/subscribe_account_state').length") == 1
    assert page.evaluate("streams.filter(s=>s.active&&s.request.type==='voip_stack/subscribe_account_state').length") == 1
    incoming(page, "first-call-after-loading")


@pytest.mark.parametrize("audio_direction", ["sendrecv", "recvonly"])
def test_application_caller_cannot_answer_or_ring_and_next_incoming_remains_answerable(popup_page, audio_direction):
    """The local automation's incoming bridge event is not an offer to its caller."""
    from playwright.sync_api import expect

    page = popup_page
    page.evaluate("""() => {
      phone={...phone,kind:'sip_account',endpoint_id:'sip:reception',name:'Reception'};
      current={...current,endpoint_id:phone.endpoint_id,kind:phone.kind,can_answer:false};
      hass.states['sensor.voip_phonebook']={state:'ready',attributes:{roster_json:JSON.stringify([
        {id:'office_announcements',name:'Announcements',ha_bridge:true,
          metadata:{virtual_endpoint:'automation'}}])}};
      localStorage.setItem('voip_ringtone_'+phone.device_id,'true');
    }""")
    enable(page)
    page.evaluate("""async () => {
      await import('/voip-stack-card.js');
      window.card=document.createElement('voip-stack-card');
      card.setConfig({mode:'sip_account',device_id:phone.device_id});
      document.body.append(card);root.provideHass(card);
    }""")
    page.wait_for_function("card._accountSnapshot?.endpoint_id==='sip:reception'")
    page.evaluate("""() => {
      push({state:'ringing',call_id:'application-source',direction:'outgoing',role:'caller',
        owner:'automation',caller:'Reception',callee:'Announcements',peer_name:'Announcements',
        can_answer:false,auto_answer:true});
      history.pushState({},'','/?voip_answer=1&voip_endpoint=sip%3Areception&voip_call_id=application-source');
      window.dispatchEvent(new CustomEvent('location-changed'));
    }""")
    expect(page.get_by_role("button", name="Hang up call", exact=True)).to_be_visible()
    page.get_by_role("button", name="Options", exact=True).click()
    expect(page.get_by_role("button", name="Answer", exact=True)).to_be_hidden()
    expect(page.get_by_role("button", name="Decline", exact=True)).to_be_hidden()
    # Options deliberately covers the standalone call plane. Its underlying
    # action remains Hang up when the user returns to the call.
    assert page.evaluate("card._els.hangupBtn.hidden") is False
    assert page.evaluate("card._els.statusText.textContent") == "Announcements is ringing..."
    page.evaluate("""async () => {
      await card._answer();await card._decline();await card._tryAutoAnswer();card.consumePhoneAnswerLink();
      for(const action of ['answer','decline']) {
        try {
          if(action==='answer')await __voipStackEngine.dashboardAnswer(phone,current);
          else await __voipStackEngine.dashboardTerminate('decline',phone,current);
          throw Error('Blocked action unexpectedly succeeded');
        } catch(error) {if(!error.message.includes('no longer ringing'))throw error;}
      }
    }""")
    assert page.evaluate("services") == []
    assert page.evaluate("mics") == 0
    assert page.evaluate("__voipStackEngine._ringtoneRequests.size") == 0
    assert page.evaluate("!!__voipStackPopup.dialog?._dialog.open") is False
    assert page.evaluate("card._deepLinkAnswerConsumed") is False
    # Connecting the caller to an application must not manufacture a
    # minimized incoming popup beside its already-visible calling card.
    page.evaluate("push({state:'in_call',connected_at:Date.now()/1000})")
    page.wait_for_function("card._accountSnapshot.state==='in_call'")
    expect(page.get_by_role("button", name="Reopen call", exact=True)).to_be_hidden()
    assert page.evaluate("!!__voipStackPopup.dialog?._dialog.open") is False
    page.get_by_role("button", name="Options", exact=True).click()
    page.get_by_role("button", name="Hang up call", exact=True).click()
    page.wait_for_function("services.some(s=>s.service==='hangup')")
    assert page.evaluate("services.map(s=>[s.service,s.data.call_id])") == [["hangup", "application-source"]]

    # An application-owned incoming projection is also not user-answerable.
    page.evaluate("""() => {
      push({state:'ringing',call_id:'application-source',direction:'incoming',role:'callee',
        can_answer:false,auto_answer:true});
    }""")
    expect(page.get_by_role("button", name="Answer", exact=True)).to_be_hidden()
    assert page.evaluate("__voipStackEngine._ringtoneRequests.size") == 0
    assert page.evaluate("services.filter(s=>s.service==='answer'||s.service==='decline')") == []

    page.evaluate("""direction => {
      push({state:'idle',call_id:'application-source',auto_answer:false});
      history.replaceState({},'','/');
      window.prepares=[];
      __voipStackEngine.prepareAudioCall=async options=>{prepares.push(options.needsMicrophone);};
      push({state:'ringing',call_id:'genuine-incoming',direction:'incoming',role:'callee',
        owner: 'browser_phone',caller:'Front door',callee:'Reception',peer_name:'Front door',
        can_answer:true,auto_answer:false,audio_direction:direction});
    }""", audio_direction)
    page.wait_for_function("!!__voipStackPopup.dialog?._dialog.open")
    answer = page.locator("voip-stack-phone-dialog").get_by_role("button", name="Answer", exact=True)
    expect(answer).to_be_visible()
    answer.click(force=True)
    page.wait_for_function("services.some(s=>s.service==='answer')")
    assert page.evaluate("services.filter(s=>s.service==='answer').map(s=>s.data.call_id)") == ["genuine-incoming"]
    assert page.evaluate("prepares") == [audio_direction == "sendrecv"]
    assert page.evaluate("mics") == 0


def mount_dashboard(page):
    """Use the real Dashboard, embedded card and engine, controlling only HA I/O."""
    page.evaluate("""async () => {
      phone={...phone,kind:'sip_account',endpoint_id:'sip:reception',name:'Reception'};
      current={...current,endpoint_id:phone.endpoint_id,kind:phone.kind,can_answer:false};
      window.phoneRevision=1;
      window.ownerPhone={...phone,state:'idle',availability:'available',calls:[]};
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(callback,request)=>{
        if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
        const record={callback,request,active:true};streams.push(record);
        queueMicrotask(()=>callback({kind:'snapshot',revision:phoneRevision,phones:[ownerPhone]}));
        return()=>{record.active=false;};
      };
      window.pushOwner=patch=>{
        ownerPhone={...ownerPhone,...patch};phoneRevision++;
        for(const item of streams)if(item.active&&item.request.type==='voip_stack/subscribe_phone_states')
          item.callback({kind:'delta',revision:phoneRevision,phones:[ownerPhone]});
      };
      hass.states['sensor.voip_phonebook']={state:'ready',attributes:{roster_json:JSON.stringify([
        {id:'office_announcements',name:'Announcements',ha_bridge:true,
          metadata:{virtual_endpoint:'automation'}}])}};
      await import('/voip-stack-card.js');await import('/voip-stack-dashboard-card.js');
      window.dashboard=document.createElement('voip-stack-dashboard-card');
      dashboard.setConfig({device_id:phone.device_id});document.body.append(dashboard);root.provideHass(dashboard);
    }""")
    page.wait_for_function("dashboard._phoneView?._accountSnapshot?.endpoint_id==='sip:reception'&&dashboard._store.ready")


@pytest.mark.parametrize("language,reason,origin,shown", [
    ("en", "busy", "remote", "Front desk · Reason: Busy"),
    ("it", "busy", "remote", "Front desk · Motivo: Occupato"),
    ("it", "no_answer", "remote", "Front desk · Motivo: Nessuna risposta"),
    ("it", "not_found", "remote", "Front desk · Motivo: Numero non trovato"),
    ("en", "completed", "remote", ""), ("en", "local_hangup", "self", ""), ("en", "remote_hangup", "remote", ""),
    ("en", "cancelled", "self", ""), ("en", "declined", "self", ""),
])
def test_dashboard_says_why_a_call_failed_after_its_tiles_return(popup_page, language, reason, origin, shown):
    page = popup_page
    page.set_default_timeout(4000)
    page.evaluate("language=>{hass.language=language}", language)
    mount_dashboard(page)
    page.evaluate("""() => {
      push({state:'calling',call_id:'out',generation:1,direction:'outgoing',role:'caller',callee:'Front desk',
        peer_name:'Front desk'});
      pushOwner({state:'calling',calls:[{id:'out',state:'early',direction:'outgoing',peer_name:'Front desk',generation:1}]});
    }""")
    page.wait_for_function("dashboard._phoneView._accountSnapshot.state==='calling'&&!dashboard._els.ownerCall.hidden")
    page.evaluate("""([reason,origin]) => {
      push({state:'idle',call_id:'out',generation:1,direction:'outgoing',role:'caller',callee:'Front desk',
        peer_name:'Front desk',terminal_reason:reason,origin});
      pushOwner({state:'idle',calls:[]});
    }""", [reason, origin])
    page.wait_for_function("dashboard._phoneView._accountSnapshot.state==='idle'&&dashboard._els.ownerCall.hidden")
    notice = page.locator("voip-stack-dashboard-card .notice")
    assert not page.evaluate("dashboard._els.scroller.hidden")
    assert (notice.inner_text() if notice.is_visible() else "") == shown
    if language == "en" and shown:
        page.wait_for_function("dashboard._els.notice.hidden", timeout=6500)


def test_opening_the_dashboard_does_not_report_an_old_failure(popup_page):
    page = popup_page
    page.set_default_timeout(4000)
    failed = """{state:'idle',call_id:'%s',generation:1,direction:'outgoing',role:'caller',callee:'Front desk',
        peer_name:'Front desk',terminal_reason:'no_answer',origin:'remote'}"""
    page.evaluate("()=>{current={...current,...%s}}" % (failed % "earlier"))
    mount_dashboard(page)
    page.wait_for_function("dashboard._phoneView._accountSnapshot.terminal_reason==='no_answer'")
    notice = page.locator("voip-stack-dashboard-card .notice")
    assert notice.is_hidden() and not page.evaluate("dashboard._phoneView._els.statusReason.textContent")
    # A call refused at once may never show an active state here, yet it is new.
    page.evaluate("()=>push(%s)" % (failed % "now"))
    notice.wait_for()
    assert notice.inner_text() == "Front desk · Reason: No answer"


def test_dashboard_real_embedded_phone_keeps_application_caller_outgoing(popup_page):
    from playwright.sync_api import expect

    page = popup_page
    mount_dashboard(page)
    page.evaluate("""() => {
      push({state:'ringing',call_id:'application-source',generation:1,direction:'outgoing',role:'caller',owner:'automation',
        caller:'Reception',callee:'Announcements',peer_name:'Announcements',can_answer:false,auto_answer:true});
      pushOwner({state:'calling',calls:[{id:'application-source',state:'early',direction:'outgoing',
        peer_name:'Announcements',generation:1}]});
    }""")
    dashboard = page.locator("voip-stack-dashboard-card")
    expect(dashboard.get_by_role("button", name="Answer", exact=True)).to_be_hidden()
    expect(dashboard.get_by_role("button", name="Decline", exact=True)).to_be_hidden()
    expect(dashboard.get_by_role("button", name="Hang up", exact=True)).to_be_visible()
    dashboard.get_by_role("button", name="Options", exact=True).click()
    page.wait_for_function("dashboard._phoneView._settingsOpen&&!dashboard._els.phoneHost.hidden")
    embedded = dashboard.locator("voip-stack-card")
    expect(embedded.get_by_role("button", name="Answer", exact=True)).to_be_hidden()
    expect(embedded.get_by_role("button", name="Decline", exact=True)).to_be_hidden()
    assert page.evaluate("dashboard._phoneView._els.hangupBtn.hidden") is False
    expect(dashboard.get_by_role("button", name="Hang up", exact=True)).to_be_visible()
    assert page.evaluate("dashboard._phoneView._els.statusText.textContent") == "Announcements is ringing..."
    assert page.evaluate("mics") == 0
    assert page.evaluate("services") == []
    assert page.evaluate("__voipStackEngine._ringtoneRequests.size") == 0
    page.evaluate("""() => {
      push({state:'ringing',call_id:'genuine-incoming',generation:2,direction:'incoming',role:'callee',owner: 'browser_phone',
        caller:'Customer',callee:'Reception',peer_name:'Customer',can_answer:true,auto_answer:false});
      pushOwner({state:'ringing',calls:[{id:'genuine-incoming',state:'early',direction:'incoming',
        peer_name:'Customer',generation:2}]});
    }""")
    expect(dashboard.get_by_role("button", name="Answer", exact=True)).to_be_visible()
    expect(dashboard.get_by_role("button", name="Decline", exact=True)).to_be_visible()
    page.evaluate("() => {window.prepares=[];__voipStackEngine.prepareAudioCall=async options=>{prepares.push(options.needsMicrophone);};}")
    dashboard.get_by_role("button", name="Answer", exact=True).click(force=True)
    page.wait_for_function("services.some(s=>s.service==='answer')")
    assert page.evaluate("services.map(s=>[s.service,s.data.call_id])") == [["answer", "genuine-incoming"]]
    assert page.evaluate("services[0].data.expected_generation") == 2
    assert page.evaluate("prepares") == [True]


@pytest.mark.parametrize("cleanup", ["unmount", "phonebook"])
def test_standalone_esp_mirror_observes_queue_states_without_another_card(popup_page, cleanup):
    page = popup_page
    page.evaluate("""async()=>{
      await import('/voip-stack-card.js');
      window.esp={device_id:'esp-device',endpoint_id:'esphome:esp-device',name:'Kitchen',kind:'esphome',
        entities:{voip_state:'sensor.esp_voip_state',
          start_call_service:'esphome.esp_start_call'}};
      hass.states={
        'sensor.esp_voip_state':{state:'idle',attributes:{}},
        'sensor.voip_phonebook':{state:'ready',attributes:{roster_json:JSON.stringify([
          {id:'queue:first',name:'First queue',metadata:{group_type:'queue'}},
          {id:'queue:second',name:'Second queue',metadata:{group_type:'queue'}},
          {id:'queue:third',name:'Third queue',metadata:{group_type:'queue'}}])}}};
      hass.services={voip_stack:{set_phone_settings:{},set_phone_queues:{},set_queue_agent_state:{}}};
      const originalSend=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='voip_stack/resolve_device')return {device:esp};
        if(request.type==='voip_stack/list_devices')return {devices:[esp],entity_ids:{phonebook:'sensor.voip_phonebook'}};
        return originalSend(request);
      };
      window.queuePhones=[{...esp,state:'idle',queues:['First queue','Second queue','Third queue'],queue_states:[
        {queue_id:'first',name:'First queue',state:'available'},
        {queue_id:'second',name:'Second queue',state:'paused'},
        {queue_id:'third',name:'Third queue',state:'logged_out'}]}];
      let revision=1;
      const originalSubscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(callback,request)=>{
        if(request.type==='voip_stack/subscribe_phone_states'){
          const record={callback,request,active:true};streams.push(record);
          queueMicrotask(()=>callback({kind:'snapshot',revision,phones:queuePhones}));
          return()=>{record.active=false;};
        }
        return originalSubscribe(callback,request);
      };
      window.pushQueueState=state=>{
        queuePhones[0].queue_states[0]={...queuePhones[0].queue_states[0],state};
        for(const stream of streams)if(stream.active&&stream.request.type==='voip_stack/subscribe_phone_states')
          stream.callback({kind:'delta',revision:++revision,phones:queuePhones,removed:[]});
      };
      window.mirror=document.createElement('voip-stack-card');
      mirror.style.cssText='display:block;width:380px';
      mirror.setConfig({mode:'esp_mirror',device_id:esp.device_id,name:esp.name});
      mirror.hass=hass;root.shadowRoot.append(mirror);
    }""")
    page.wait_for_function("mirror._membershipSnapshot()?.endpoint_id===esp.endpoint_id")
    card = page.locator("voip-stack-card")
    card.get_by_role("button", name="Options", exact=True).click()
    page.wait_for_function("mirror._els.membershipControls.queues.summary.textContent==='First queue, Second queue, Third queue'")
    witness = page.evaluate("""() => ({
      active:streams.filter(s=>s.active&&s.request.type==='voip_stack/subscribe_phone_states').length,
      states:[...mirror._els.queueStates.querySelectorAll('select')].map(e=>e.value),
      visible:!mirror._els.queueStates.hidden,
      cards:root.shadowRoot.querySelectorAll('voip-stack-card').length,
      popup:__voipStackPopup.receivingPopups,
      accountStreams:streams.filter(s=>s.request.type==='voip_stack/subscribe_account_state').length
    })""")
    assert witness == {"active": 1, "states": ["available", "paused", "logged_out"],
        "visible": True, "cards": 1, "popup": False, "accountStreams": 0}
    card.get_by_role("combobox", name="First queue", exact=True).select_option("logged_out")
    page.wait_for_function("services.some(s=>s.service==='set_queue_agent_state')")
    assert page.evaluate("services") == [{"domain": "voip_stack", "service": "set_queue_agent_state",
        "data": {"queue": "first", "phone": "esp-device", "state": "logged_out"}}]
    page.evaluate("pushQueueState('paused')")
    page.wait_for_function("mirror._els.queueStates.querySelector('select').value==='paused'")
    assert page.evaluate("streams.filter(s=>s.request.type==='voip_stack/subscribe_phone_states').length") == 1
    assert page.evaluate("mics===0&&contexts===0")
    if cleanup == "unmount":
        page.evaluate("mirror.remove()")
    else:
        page.evaluate("mirror.setConfig({mode:'phonebook'})")
    page.wait_for_function("streams.filter(s=>s.active&&s.request.type==='voip_stack/subscribe_phone_states').length===0")
    assert page.evaluate("__voipStackEngine.phoneStateFor('',esp.device_id)") is None
    assert page.evaluate("services.length===1&&mics===0&&contexts===0")


def test_cards_share_initial_stream_and_read_only_controls_do_not_open_media(popup_page):
    page = popup_page
    page.evaluate("""async()=>{
      window.bootstrapReads=0;
      const original=hass.callWS;
      hass.callWS=request=>{
        if(request.type==='voip_stack/account_state'&&!request.media_client_id){bootstrapReads++;throw Error('Redundant initial GET');}
        return original(request);
      };
      await import('/voip-stack-card.js');
      window.cards=[0,1].map(()=>{
        const card=document.createElement('voip-stack-card');
        card.setConfig({mode:'sip_account',device_id:phone.device_id});card.hass=hass;
        root.shadowRoot.append(card);return card;
      });
    }""")
    page.wait_for_function("cards.every(card=>card._accountSnapshot?.state==='idle')")
    assert page.evaluate("bootstrapReads") == 0
    assert page.evaluate("streams.filter(s=>s.active&&s.request.type==='voip_stack/subscribe_account_state').length") == 1
    page.evaluate("push({state:'ringing',direction:'incoming',call_id:'readonly-A',can_control:false,auto_answer:true})")
    page.wait_for_function("cards.every(card=>card._els.answerBtn.disabled&&card._els.declineBtn.disabled)")
    page.evaluate("async()=>{await cards[0]._answer();await cards[0]._tryAutoAnswer();}")
    assert page.evaluate("mics") == 0
    assert page.evaluate("services") == []
    page.evaluate("push({state:'in_call',can_control:false})")
    page.wait_for_function("cards.every(card=>card._els.hangupBtn.disabled&&card._els.transferBtn.disabled)")


def test_card_setting_request_contains_only_the_changed_fields(popup_page):
    page = popup_page
    page.evaluate("""async()=>{
      await import('/voip-stack-card.js');
      const card=window.settingCard=document.createElement('voip-stack-card');
      card.setConfig({mode:'sip_account',device_id:phone.device_id});card.hass=hass;
      root.shadowRoot.append(card);
    }""")
    page.wait_for_function("settingCard._accountSnapshot?.state==='idle'")
    page.evaluate("""async()=>{
      settingCard._accountExtension='stale-extension';
      settingCard._accountGroups={ring_group:'stale-group',conference_group:'conference',conference_ring:false};
      await settingCard._setAccountSettings({conference_ring:true});
    }""")
    settings = page.evaluate("services.filter(s=>s.service==='set_account_settings')")
    assert len(settings) == 1
    assert settings[0]["data"] == {"device_id": "desk-device", "conference_ring": True}


def test_changed_popup_account_resolves_after_previous_request_finishes(popup_page):
    """Saving B while A is resolving must subscribe to B without another event."""
    page = popup_page
    page.evaluate("""async () => {
      window.secondPhone={...phone,name:'Second',device_id:'second-device',endpoint_id:'sip:second'};
      const original=hass.callWS;
      let delayed=false;
      hass.callWS=request=>{
        if(request.type==='voip_stack/list_devices')return Promise.resolve({devices:[phone,secondPhone],entity_ids:{}});
        if(request.type==='voip_stack/ha_popup_binding'&&!delayed){
          delayed=true;
          return new Promise(resolve=>{window.finishFirstBinding=resolve;});
        }
        return original(request);
      };
      await __voipStackPopup.bindPhone(phone,true);
    }""")
    page.wait_for_function("typeof finishFirstBinding==='function'")
    page.evaluate("async()=>{await __voipStackPopup.bindPhone(secondPhone,true);}")
    page.evaluate("""()=>{
      current={...current,device_id:secondPhone.device_id,endpoint_id:secondPhone.endpoint_id};
      finishFirstBinding(null);
    }""")
    page.wait_for_function("""__voipStackPopup.phone?.endpoint_id===secondPhone.endpoint_id &&
      streams.some(s=>s.active&&s.request.type==='voip_stack/subscribe_account_state'&&s.request.device_id===secondPhone.device_id)""")
    assert page.evaluate("JSON.parse(localStorage.getItem('voip_stack_popup_phone')).endpoint_id") == "sip:second"
    assert page.evaluate("streams.filter(s=>s.active&&s.request.type==='voip_stack/subscribe_account_state').length") == 1
    assert page.evaluate("mics") == 0


def test_shared_phone_terminal_resyncs_passive_browser_without_reload(popup_page):
    """Real cards/engines, two page contexts, backend initial snapshot stream."""
    first = popup_page
    second = first.context.new_page()

    def serve(route):
        path = FRONT / route.request.url.split('/')[-1].split('?')[0]
        route.fulfill(content_type='text/javascript' if path.is_file() else 'text/html',
                      body=path.read_text() if path.is_file() else '<html><body></body></html>')

    second.route('http://phone.test/**', serve)
    second.goto('http://phone.test/')
    second.evaluate(BOOTSTRAP)
    for page in (first, second):
        page.evaluate("""async()=>{
          const connection=hass.connection;
          // The server acknowledges and then delivers an initial snapshot,
          // including when this observer missed the terminal event.
          connection.subscribeMessage=async(callback,request)=>{
            const item={callback,request,active:true};streams.push(item);
            if(request.type==='voip_stack/subscribe_browser_terminal')queueMicrotask(()=>callback({endpoint_id:request.endpoint_id||phone.endpoint_id,renew_after:60}));
            if(request.type==='voip_stack/subscribe_account_state')queueMicrotask(()=>callback(current));
            if(request.type==='voip_stack/subscribe_phone_states')queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[]}));
            return()=>{item.active=false;};
          };
          const query=connection.sendMessagePromise;
          connection.sendMessagePromise=async request=>{
            if(request.type==='voip_stack/account_state'&&request.media_client_id)
              return {...current,media_owner:'other'};
            return query(request);
          };
          await import('/voip-stack-card.js');
          const card=window.card=document.createElement('voip-stack-card');
          card.setConfig({mode:'sip_account',device_id:phone.device_id});card.hass=hass;
          root.shadowRoot.append(card);
        }""")
        page.wait_for_function("card._accountSnapshot?.state==='idle'")
        page.evaluate("push({state:'in_call',call_id:'shared-A',send_video:true,video_active:true})")
        page.wait_for_function("card._accountSnapshot.state==='in_call'")
    second.evaluate("hass.connection.dispatchEvent(new Event('disconnected'))")
    first.evaluate("push({state:'idle',call_id:'shared-A',terminal_reason:'local_hangup'})")
    first.wait_for_function("card._accountSnapshot.state==='idle'")
    second.evaluate("current={...current,state:'idle',call_id:'shared-A',terminal_reason:'local_hangup',revision:99}")
    assert second.evaluate("card._accountSnapshot.state") == 'in_call'
    second.evaluate("hass.connection.dispatchEvent(new Event('ready'))")
    second.wait_for_function("card._accountSnapshot.state==='idle'")
    assert 'In Call' not in second.evaluate("card._els.statusText.textContent")
    # HA restart may lose last-terminal history while retaining device identity.
    second.evaluate("push({state:'in_call',call_id:'shared-B'});hass.connection.dispatchEvent(new Event('disconnected'));current={...current,state:'idle',call_id:'',sequence:0,revision:0};hass.connection.dispatchEvent(new Event('ready'))")
    second.wait_for_function("card._accountSnapshot.state==='idle'&&card._accountSnapshot.call_id===''")
    for page in (first, second):
        assert page.evaluate('mics') == 0
        assert page.evaluate('services') == []
    second.close()


@pytest.mark.parametrize('answer_path', ['card-button', 'popup-button', 'url', 'automatic'])
def test_explicit_answer_camera_uses_real_acquisition_when_permission_query_unsupported(popup_page, answer_path, request):
    """Companion may support GUM but reject Permissions.query(camera)."""
    page = popup_page
    peer = setup_camera_sender(page, request)
    page.evaluate("""()=>{
      __voipStackEngine.setCameraSendPreference(true);
      const service=hass.callService;
      hass.callService=async(domain,action,data)=>{
        await service(domain,action,data);
        if(action==='answer')await new Promise(resolve=>{window.finishAnswerService=resolve;});
      };
    }""")
    if answer_path == 'popup-button':
        enable(page)
    else:
        page.evaluate("""async()=>{
          await import('/voip-stack-card.js');
          const card=window.cameraCard=document.createElement('voip-stack-card');
          card.setConfig({mode:'sip_account',device_id:phone.device_id});card.hass=hass;
          root.shadowRoot.append(card);
        }""")
    page.evaluate("""automatic=>push({state:'ringing',direction:'incoming',call_id:'camera-A',generation:7,dial_id:3,
      caller:'Dashboard',send_video:true,video_camera_send_enabled:true,video_offered:true,
      can_control:true,can_attach_media:false,media_owner:'other',auto_answer:automatic})""", answer_path == 'automatic')
    if answer_path in ('card-button', 'popup-button'):
        # The production Answer pulse keeps changing its bounds. A human
        # clicks its stable centre; do the same with a trusted pointer event,
        # without disabling animation or forcing browser permission policy.
        button = page.get_by_role('button', name='Answer', exact=True)
        button.wait_for(state='visible')
        bounds = button.bounding_box()
        page.mouse.click(bounds['x'] + bounds['width'] / 2, bounds['y'] + bounds['height'] / 2)
    elif answer_path == 'url':
        page.evaluate("""()=>{
          // A notification is an explicit answer and may retry camera access
          // even when an earlier automatic page probe was denied.
          __voipStackEngine.recordAutoAnswerMedia('video',false);
          history.pushState({},'', '/?'+new URLSearchParams({voip_answer:'1',voip_endpoint:phone.endpoint_id,voip_call_id:'camera-A'}));
          dispatchEvent(new Event('location-changed'));
        }""")
    page.wait_for_function("services.some(x=>x.service==='answer')")
    assert page.evaluate("services.find(x=>x.service==='answer').data.send_video") is True
    assert page.evaluate('cameraRequests') == 0
    assert page.evaluate('audioPreparations') == 1
    publish_camera_media(page, peer, 'camera-A', 7, state='ringing')
    page.evaluate("""()=>{
      push({state:'in_call',media_prepared:false});finishAnswerService();
    }""")
    page.wait_for_function("!__voipStackEngine._phoneCommands.busy(phone.endpoint_id)")
    assert page.evaluate('cameraRequests') == 1
    assert page.evaluate('cameraCaptureFacts') == [{
        "call_id": "camera-A", "generation": 7, "audio_ready": True,
        "audio_running": True, "authorized": True, "can_send": True,
    }]
    # The sender obtains an actual MediaStream only after native audio READY.
    # Both automatic and explicit paths remain independent of Permissions API.
    assert page.evaluate('cameraQueries') == 0
    assert page.evaluate('audioPreparations') == 1
    if answer_path == "popup-button":
        from .test_browser_video_lifecycle import encoded_picture

        peer["video"]["camera-A"].send(b"\x01\x01\x00\x00\x00\x01" + encoded_picture("JPEG", "red"))
        page.wait_for_function("__voipStackPopup.dialog._phone._els.card.classList.contains('video-active')")
        assert page.evaluate("""() => {
          const e = __voipStackPopup.dialog._phone._els;
          const hit = button => {
            const b = button.getBoundingClientRect();
            return b.width > 0 && b.height >= 44 &&
              button.contains(button.getRootNode().elementFromPoint(b.x+b.width/2,b.y+b.height/2));
          };
          return e.videoCanvas.getContext('2d').getImageData(80,60,1,1).data[0] > 200 &&
            [e.hangupBtn,e.keypadBtn,e.microphoneBtn].every(hit) &&
            e.hangupDuration.getBoundingClientRect().right <= e.runtimeControls.getBoundingClientRect().left;
        }""")
        dialog = page.get_by_role("dialog")
        dialog.get_by_role("button", name="Mute microphone").click()
        assert page.evaluate("__voipStackEngine.microphoneMuted")
        dialog.get_by_role("button", name="Keypad", exact=True).click()
        assert dialog.get_by_role("button", name="5", exact=True).is_visible()
    retire_camera_media(page, peer, 'camera-A')
    page.evaluate("cameraHarness.restore()")


def setup_mailbox(page, outcome='success'):
    """Real card and engine with controlled HA mailbox and media I/O."""
    page.evaluate("""async outcome=>{
      await import('/voip-stack-card.js');
      window.savedMessages=[{id:'Desk/Fixture-2026-12-27_12-05-38',address:'mailbox*20261227120538',
        caller:'Fixture',created_at:1798373138,read:false}];
      window.digits=[];window.originations=[];window.cameraRequests=0;window.deletions=[];
      const engine=__voipStackEngine;
      engine.prepareAudioCall=async()=>true;
      navigator.mediaDevices.getUserMedia=async options=>{
        if(!options.video||options.audio!==false)throw Error('Unexpected capture');
        cameraRequests++;const track={stop(){},kind:'video'};
        return {getVideoTracks:()=>[track],getTracks:()=>[track]};
      };
      current={...current,generation:7,can_control:true,send_video:true,video_camera_send_enabled:true,
        voicemail:{enabled:true,available:true,new:1,old:0,total:1}};
      const originalQuery=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='call_service'&&request.service==='call'){
          originations.push(request.service_data);
          current={...current,state:'in_call',call_id:'mailbox-A',generation:7,
            can_attach_media:true,media_owner:'self',video_active:false};
          return {...current};
        }
        if(request.type==='voip_stack/voicemail/list')return {
          unread:savedMessages.filter(m=>!m.read).length,total:savedMessages.length,messages:[...savedMessages]};
        if(request.type==='voip_stack/voicemail/message'&&request.action==='delete'){
          deletions.push(request);
          if(outcome==='failed')throw Error('Message unavailable');
          savedMessages=[];
          push({voicemail:{enabled:true,available:true,new:0,old:0,total:0}});
          return {unread:0,total:0};
        }
        return originalQuery(request);
      };
      hass.callService=async(domain,service,data)=>{
        services.push({domain,service,data});
        if(service==='hangup')push({state:'idle',call_id:'mailbox-A'});
      };
      // Observe unexpected selection tones on the actual engine control path.
      engine.resumeSession=async(_info,device,payload)=>{
        engine._deviceId=device;engine._endpointId=phone.endpoint_id;engine._callId=payload.call_id;
        engine._callGeneration=payload.generation;
        engine._state='IN_CALL';engine._ws={readyState:WebSocket.OPEN,close(){this.readyState=WebSocket.CLOSED;},send(text){
          const data=JSON.parse(text);if(data.type!=='dtmf')throw Error('Unexpected media control');
          digits.push(data.digit);
        }};
        return true;
      };
      const card=window.mailboxCard=document.createElement('voip-stack-card');
      card.setConfig({mode:'sip_account',device_id:phone.device_id});card.hass=hass;root.shadowRoot.append(card);
    }""", outcome)
    page.wait_for_function("mailboxCard._accountSnapshot?.voicemail?.total===1")
    page.get_by_role('button', name='Voicemail', exact=True).click()
    page.get_by_role('button', name='Listen: Fixture,').wait_for(state='visible')


def expect_mailbox_playback(page):
    page.wait_for_function("originations.length===1&&!mailboxCard._mailboxBusy")
    assert page.evaluate("originations.map(data=>data.destination)") == ["mailbox*20261227120538"]
    assert page.evaluate("originations[0].send_video") is False
    assert page.evaluate("digits") == []
    assert page.evaluate("cameraRequests") == 0


def mount_mailbox_dashboard(page):
    page.evaluate("""async()=>{
      phone={...phone,kind:'sip_account',state:'idle',availability:'available',calls:[],mailbox:current.voicemail};
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=r=>r.type==='voip_stack/resolve_device'?Promise.resolve(phone):send(r);
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(cb,r)=>{
        if(r.type!=='voip_stack/subscribe_phone_states')return subscribe(cb,r);
        queueMicrotask(()=>cb({kind:'snapshot',revision:1,phones:[phone]}));return()=>{};
      };
      await import('/voip-stack-dashboard-card.js');
      const dashboard=document.createElement('voip-stack-dashboard-card');
      dashboard.setConfig({device_id:phone.device_id});root.shadowRoot.append(dashboard);root.provideHass(dashboard);
    }""")
    return page.locator("voip-stack-dashboard-card")


def test_play_last_message_clears_the_badge_only_after_mwi_on_all_surfaces(popup_page):
    from playwright.sync_api import expect

    page = popup_page
    setup_mailbox(page)
    page.get_by_role("button", name="Return", exact=True).click()
    page.evaluate("mailboxCard.id='compact-phone'")
    card = page.locator("#compact-phone")
    dashboard = mount_mailbox_dashboard(page)
    button = dashboard.locator(".header-tools .voicemail")
    compact = card.locator('[aria-controls="voip-voicemail-panel"]')
    badge = button.locator(".header-mail-count")
    expect(badge).to_have_text("1")
    button.click()
    dashboard.get_by_role("button", name="Listen: Fixture,").click()
    expect_mailbox_playback(page)
    # Starting the call does not confirm that the message has played.
    expect(badge).to_have_text("1")
    expect(compact.locator(".voicemail-count")).to_have_text("1")
    page.evaluate("""()=>{
      savedMessages[0].read=true;
      push({voicemail:{available:true,enabled:true,new:0,old:1,total:1}});
      push({state:'idle',call_id:'mailbox-A'});
    }""")
    # Check the idle header before another call or a popup can cause an unrelated redraw.
    expect(button).to_be_visible()
    expect(badge).to_be_hidden()
    expect(badge).to_have_text("")
    expect(compact).to_be_visible()
    expect(compact.locator(".voicemail-count")).to_have_text("")
    enable(page)
    incoming(page, "next-incoming")
    popup = page.locator('voip-stack-phone-dialog [aria-controls="voip-voicemail-panel"]')
    for control in (button, compact, popup):
        expect(control).to_be_visible()
        counter = control.locator(".header-mail-count, .voicemail-count")
        expect(counter).to_be_hidden()
        expect(counter).to_have_text("")
    page.evaluate("push({voicemail:{available:true,enabled:true,new:1,old:2,total:3}})")
    for control in (button, compact, popup):
        expect(control.locator(".header-mail-count, .voicemail-count")).to_have_text("1")
    page.evaluate("push({voicemail:{available:true,enabled:true,new:0,old:0,total:0}})")
    for control in (button, compact, popup):
        expect(control).to_be_hidden()


def test_mailbox_badge_tracks_unread_and_button_tracks_total(popup_page):
    page = popup_page
    setup_mailbox(page)
    page.get_by_role("button", name="Return", exact=True).click()
    button = page.get_by_role("button", name="Voicemail", exact=True)
    badge = button.locator(".voicemail-count")
    assert badge.is_visible() and badge.inner_text() == "1"
    for unread, total in [(0, 1), (0, 0), (1, 1), (2, 3), (0, 3)]:
        page.evaluate("""([count,total]) => push({voicemail:{
            enabled:true,available:true,new:count,old:total-count,total
        }})""", [unread, total])
        page.wait_for_function("""([count,total]) => {
            const box = mailboxCard._accountSnapshot.voicemail;
            return box.new === count && box.total === total;
        }""", arg=[unread, total])
        assert button.is_visible() == (total > 0)
        assert badge.is_visible() == (unread > 0)
        if unread:
            assert badge.inner_text() == str(unread)


def test_mailbox_last_delete_hides_message_indicator_from_authoritative_zero(popup_page):
    page = popup_page
    setup_mailbox(page)
    page.get_by_role('button', name='Voicemail: Fixture,').click()
    page.get_by_role('article').get_by_role('button', name='Delete', exact=True).click()
    page.wait_for_function("!mailboxCard._mailboxBusy&&mailboxCard._accountSnapshot.state==='idle'")
    assert page.evaluate('deletions') == [{
        "type": "voip_stack/voicemail/message", "endpoint_id": "browser:desk",
        "message_id": "Desk/Fixture-2026-12-27_12-05-38", "action": "delete", "include_text": False,
    }]
    assert page.evaluate('originations') == []
    assert page.evaluate('cameraRequests') == 0
    assert page.evaluate('mailboxCard._accountSnapshot.voicemail.total') == 0
    assert page.evaluate('mailboxCard._els.voicemailBtn.hidden') is True
    assert page.evaluate('mailboxCard._els.voicemailPanel.hidden') is True


def test_mailbox_playback_never_requests_camera_with_global_send_camera_enabled(popup_page):
    page = popup_page
    setup_mailbox(page)
    page.get_by_role('button', name='Listen: Fixture,').click()
    expect_mailbox_playback(page)
    page.get_by_role('button', name='Hang up call', exact=True).wait_for(state='visible')
    assert page.evaluate('mailboxCard._accountSnapshot.send_video') is True


def test_mailbox_audio_only_intent_leaves_regular_call_camera_preference(popup_page, request):
    page = popup_page
    peer = setup_camera_sender(page, request)
    page.evaluate("__voipStackEngine.setCameraSendPreference(true)")
    setup_mailbox(page)
    page.get_by_role('button', name='Listen: Fixture,').click()
    expect_mailbox_playback(page)
    page.get_by_role('button', name='Hang up call', exact=True).click()
    page.wait_for_function("mailboxCard._accountSnapshot.state==='idle'&&!mailboxCard._stopping")
    page.evaluate("""()=>{
      const engine=__voipStackEngine;
      engine.resumeSession=cameraHarness.original.resumeSession;
      engine.prepareAudioCall=cameraHarness.prepareAudio;
      navigator.mediaDevices.getUserMedia=cameraHarness.capture;
      const query=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='call_service'&&request.service==='call'){
          originations.push(request.service_data);
          return new Promise(resolve=>{window.finishOrdinaryCall=resolve;});
        }
        return query(request);
      };
      push({state:'idle',call_id:'',generation:8,can_control:true,can_attach_media:false,media_owner:'other'});
      window.ordinaryCall=mailboxCard._startCall('Ordinary peer',{receiveVideo:true});
    }""")
    page.wait_for_function("originations.length===2")
    assert page.evaluate('originations[1].destination') == 'Ordinary peer'
    assert page.evaluate('originations[1].send_video') is True
    assert page.evaluate('originations[1].receive_video') is True
    assert page.evaluate('cameraRequests') == 0
    publish_camera_media(page, peer, 'ordinary-after-mailbox', 8)
    page.evaluate("""async()=>{
      push({state:'in_call',media_prepared:false});finishOrdinaryCall({response:current});await ordinaryCall;
    }""")
    assert page.evaluate('cameraRequests') == 1
    assert page.evaluate('cameraCaptureFacts') == [{
        "call_id": "ordinary-after-mailbox", "generation": 8, "audio_ready": True,
        "audio_running": True, "authorized": True, "can_send": True,
    }]
    assert page.evaluate('mailboxCard._accountSnapshot.send_video') is True
    retire_camera_media(page, peer, 'ordinary-after-mailbox')
    page.evaluate("cameraHarness.restore()")


def test_mailbox_failed_delete_keeps_authoritative_message_count(popup_page):
    page = popup_page
    setup_mailbox(page, 'failed')
    page.get_by_role('button', name='Voicemail: Fixture,').click()
    page.get_by_role('article').get_by_role('button', name='Delete', exact=True).click()
    page.wait_for_function('deletions.length===1&&!mailboxCard._mailboxBusy')
    assert page.evaluate('originations') == []
    assert page.evaluate('mailboxCard._accountSnapshot.voicemail.total') == 1
    assert page.evaluate('mailboxCard._els.voicemailBtn.hidden') is False
    assert 'Message unavailable' in page.evaluate('mailboxCard._errorMsg')


def test_mailbox_late_list_cannot_revive_deleted_messages(popup_page):
    page = popup_page
    setup_mailbox(page)
    page.evaluate("""()=>{
      const query=hass.callWS;
      hass.callWS=request=>request.type==='voip_stack/voicemail/list'
        ? new Promise(resolve=>{window.oldMailboxResult=resolve;}) : query(request);
      mailboxCard._mailboxBusy=true;
      window.oldMailboxRead=mailboxCard._loadMailbox();
      push({voicemail:{enabled:true,available:true,new:0,old:0,total:0}});
    }""")
    page.evaluate("""async()=>{oldMailboxResult({total:1,unread:1,messages:[{id:'old'}]});await oldMailboxRead;}""")
    assert page.evaluate('mailboxCard._mailboxMessages.length') == 0
    assert page.evaluate('mailboxCard._mailboxTotal') == 0
    assert page.evaluate('mailboxCard._mailboxOpen') is False


def test_popup_has_one_themed_glass_surface(popup_page):
    """Theme blur covers the full dialog, without a second inner card layer."""
    page = popup_page
    page.evaluate("""() => {
      document.documentElement.style.cssText=`--ha-card-background:transparent;
        --ha-card-backdrop-filter:blur(10px) saturate(1.25);
        --ha-card-border:0.5px solid rgba(234,235,238,.22);
        --ha-card-box-shadow:0 14px 38px rgba(0,0,0,.34);
        --ha-card-border-radius:18px;--primary-text-color:#eee`;
      window.themeCard=card=>{
        const style=document.createElement('style');
        style.textContent=`ha-card::before{content:'';position:absolute;inset:0;
          border-radius:inherit;backdrop-filter:var(--ha-card-backdrop-filter);
          background:rgba(2,6,11,.12);pointer-events:none;z-index:-1}`;
        card.shadowRoot.append(style);
      };
    }""")
    enable(page)
    incoming(page)
    page.evaluate("themeCard(__voipStackPopup.dialog._phone)")
    surfaces = page.evaluate("""() => {
      const d=__voipStackPopup.dialog,c=d._phone._els.card;
      const outer=getComputedStyle(d._dialog),inner=getComputedStyle(c);
      return {outerBlur:outer.backdropFilter,outerShadow:outer.boxShadow,
        innerBlur:inner.backdropFilter,innerFilter:inner.filter,
        innerBackground:inner.backgroundColor,innerShadow:inner.boxShadow,
        innerBorder:inner.borderTopWidth,pseudo:getComputedStyle(c,'::before').content};
    }""")
    assert surfaces["outerBlur"] == "blur(10px) saturate(1.25)"
    assert surfaces["outerShadow"] != "none"
    assert surfaces["innerBlur"] == surfaces["innerFilter"] == "none"
    assert surfaces["innerBackground"] == "rgba(0, 0, 0, 0)"
    assert surfaces["innerShadow"] == "none" and surfaces["innerBorder"] == "0px"
    assert surfaces["pseudo"] == "none"

    page.evaluate("""() => {
      const ordinary=document.createElement('voip-stack-card');window.ordinary=ordinary;
      ordinary.setConfig({mode:'sip_account',device_id:phone.device_id});ordinary.hass=hass;
      root.shadowRoot.append(ordinary);themeCard(ordinary);
    }""")
    assert page.evaluate("getComputedStyle(ordinary._els.card,'::before').content") == '\"\"'
    assert page.evaluate("getComputedStyle(ordinary._els.card,'::before').backdropFilter") == "blur(10px) saturate(1.25)"
    page.keyboard.press("Escape")
    mini = page.evaluate("""() => {
      const style=getComputedStyle(__voipStackPopup._mini);
      return {hidden:__voipStackPopup._mini.hidden,blur:style.backdropFilter,shadow:style.boxShadow};
    }""")
    assert not mini["hidden"] and mini["blur"] == surfaces["outerBlur"]
    assert mini["shadow"] == surfaces["outerShadow"]
    assert page.evaluate("services") == []


def test_preferred_phone_restores_its_ringtone_after_dashboard_reload(popup_page):
    """The preferred account's public snapshot arrives after the card is configured."""
    from playwright.sync_api import expect

    page = popup_page

    def open_preferences():
        page.evaluate("""async () => {
          await import('/voip-stack-card.js');
          const card = document.createElement('voip-stack-card');
          card.setConfig({mode: 'sip_account'});
          root.shadowRoot.append(card);
          root.provideHass(card);
        }""")
        card = page.locator("voip-stack-card")
        page.wait_for_function(
            "streams.some(s => s.active && s.request.type === 'voip_stack/subscribe_account_state')"
        )
        card.get_by_role("button", name="Options", exact=True).click()
        return card.locator("#sip-account-ringtone-cb")

    checkbox = open_preferences()
    expect(checkbox).not_to_be_checked()
    checkbox.check()
    expect(checkbox).to_be_checked()
    page.reload()
    page.evaluate(BOOTSTRAP)
    expect(open_preferences()).to_be_checked()


@pytest.mark.parametrize("other_popup", [False, True])
def test_minimized_local_call_uses_the_microphone_owner(popup_page, other_popup):
    from playwright.sync_api import expect

    page = popup_page
    setup_mailbox(page)
    if other_popup:
        page.evaluate("""async() => {
          const other={...phone,device_id:"other-device",endpoint_id:"Other",name:"Other"};
          const send=hass.connection.sendMessagePromise;
          hass.connection.sendMessagePromise=r=>r.type==='voip_stack/list_devices'
            ?Promise.resolve({devices:[phone,other],entity_ids:{}}):send(r);
          await __voipStackPopup.bindPhone(other,true);
          await __voipStackPopup.resolveBinding();
        }""")
    page.get_by_role("button", name="Listen: Fixture,").click()
    expect_mailbox_playback(page)
    mini = page.get_by_role("button", name="Reopen call")
    expect(mini).to_be_hidden()
    page.evaluate("""() => {
      push({name:phone.name, direction:"outgoing", kind:"sip_account",
            owner:"voicemail", callee:"Voicemail: Office", peer_name:"Office"});
      mailboxCard.remove();
      window.dispatchEvent(new Event("location-changed"));
    }""")
    expect(mini).to_be_visible(timeout=2100)
    expect(mini).to_contain_text("Voicemail for Office")
    mini.click()
    dialog = page.get_by_role("dialog", name="Desk", exact=True)
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Minimize call", exact=True).click()
    if other_popup:
        page.evaluate("""()=>{const p=__voipStackPopup;
          p.onState({...p.phone,state:'in_call',direction:'outgoing',media_owner:'other',
                     call_id:'other-call',generation:77,can_control:false});
        }""")
    page.get_by_role("button", name="Hang up call", exact=True).click()
    expect(mini).to_be_hidden(timeout=2100)
    assert page.evaluate("services.filter(s=>s.service==='hangup').map(s=>s.data.call_id)") == ["mailbox-A"]
    if other_popup:
        assert page.evaluate("__voipStackPopup.receivingPopups && __voipStackPopup.phone.endpoint_id==='Other'")
    else:
        assert page.evaluate("!__voipStackPopup.receivingPopups && bindingRequests.length===0")


def test_cold_without_card_persistence_and_shared_owner(popup_page):
    page = popup_page
    assert page.locator("voip-stack-card").count() == 0
    assert page.evaluate("streams.length") == 0
    assert page.locator("voip-stack-popup button:visible").count() == 0
    enable(page)
    assert page.evaluate("mics") == 0
    assert page.evaluate("contexts") == 1  # Existing engine ringtone, unlocked by opt-in.
    saved = page.evaluate("JSON.parse(localStorage.voip_stack_popup_phone)")
    binding_id = saved.pop("binding_id")
    assert binding_id.startswith("browser-")
    assert saved == {"device_id": "desk-device", "endpoint_id": "browser:desk", "enabled": True}
    incoming(page)
    page.evaluate("""() => {
      const card=document.createElement('voip-stack-card');
      card.setConfig({mode:'sip_account',device_id:phone.device_id});card.hass=hass;
      root.shadowRoot.append(card);window.visibleCard=card;
    }""")
    page.wait_for_function("!!visibleCard._accountSnapshot?.call_id")
    assert page.evaluate("streams.filter(s=>s.active&&s.request.type==='voip_stack/subscribe_account_state').length") == 1
    assert page.evaluate("__voipStackEngine._ringtoneTimer!==null")
    assert page.evaluate("contexts") == 1
    assert page.evaluate("mics") == 0
    assert page.evaluate("visibleCard._sessionCallId()===__voipStackPopup.dialog._phone._sessionCallId()")
    assert page.evaluate("getComputedStyle(__voipStackPopup.dialog._phone._els.destRow).display") == "none"
    assert page.evaluate("getComputedStyle(__voipStackPopup.dialog._phone._els.callBtn).display") == "none"
    # Navigation/auth context does not replace the account or browser binding ID.
    page.evaluate("""() => {
      history.pushState({},'', '/config/devices');hass={...hass,user:{id:'another-user',is_admin:true}};
      for(const consumer of root.consumers)consumer.hass=hass;
    }""")
    assert page.evaluate("__voipStackPopup.binding.endpoint_id") == "browser:desk"
    assert page.evaluate("Object.keys(JSON.parse(localStorage.voip_stack_popup_phone)).sort()") == ["binding_id", "device_id", "enabled", "endpoint_id"]
    assert page.evaluate("services") == []


def test_answer_transition_keeps_popup_open_until_explicit_minimize(popup_page):
    """The accepted answer keeps the same visible call through connecting."""
    from playwright.sync_api import expect

    page = popup_page
    enable(page)
    page.evaluate("""() => push({state:'ringing',call_id:'answer-transition',generation:3,dial_id:8,
      direction:'incoming',caller:'Front door',can_answer:true})""")
    dialog = page.get_by_role("dialog", name="Desk", exact=True)
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role("button", name="Answer", exact=True)).to_be_visible()
    page.evaluate("""() => {
      window.answerDialog=root.shadowRoot.querySelector('voip-stack-phone-dialog');
      window.answerNativeDialog=answerDialog.shadowRoot.querySelector('dialog');
      window.answerCard=answerDialog.shadowRoot.querySelector('voip-stack-card');
    }""")
    assert page.evaluate("answerCard.isConnected")
    assert page.evaluate("mics") == 0
    contexts = page.evaluate("contexts")

    # Replay the accepted backend answer for this exact occurrence. The
    # presentation observer must not acquire media or replace the live view.
    for state in ("connecting", "in_call"):
        page.evaluate("state => push({state,can_answer:false})", state)
        expect(dialog).to_be_visible()
        expect(page.get_by_role("button", name="Reopen call", exact=True)).to_be_hidden()
        assert page.evaluate("""() =>
          root.shadowRoot.querySelector('voip-stack-phone-dialog')===answerDialog &&
          answerDialog.shadowRoot.querySelector('dialog')===answerNativeDialog &&
          answerDialog.shadowRoot.querySelector('voip-stack-card')===answerCard &&
          answerCard.isConnected && answerNativeDialog.matches(':modal')""")
        assert page.evaluate("[current.call_id,current.generation,current.dial_id]") == [
            "answer-transition", 3, 8,
        ]
        assert page.evaluate("mics") == 0
        assert page.evaluate("contexts") == contexts

    page.get_by_role("button", name="Minimize call", exact=True).click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_role("button", name="Reopen call", exact=True)).to_be_visible()
    assert page.evaluate("answerCard.isConnected") is False
    assert page.evaluate("mics") == 0
    page.get_by_role("button", name="Reopen call", exact=True).click()
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role("button", name="Hang up call", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Reopen call", exact=True)).to_be_hidden()
    assert page.evaluate("root.shadowRoot.querySelector('voip-stack-phone-dialog')===answerDialog")
    assert page.evaluate("mics") == 0
    assert page.evaluate("contexts") == contexts

    page.evaluate("push({state:'idle',can_answer:false})")
    expect(dialog).to_be_hidden()
    expect(page.get_by_role("button", name="Reopen call", exact=True)).to_be_hidden()
    expect(page.locator("voip-stack-phone-dialog voip-stack-card")).to_have_count(0)
    assert page.evaluate("__voipStackEngine._ringtoneTimer===null")
    assert page.evaluate("__voipStackPopup._timer===null || __voipStackPopup._timer===undefined")
    assert page.evaluate("mics") == 0
    assert page.evaluate("contexts") == contexts
    assert page.evaluate("services") == []




def test_percall_autoanswer_is_silent_without_changing_the_account_policy(popup_page):
    """Both visible surfaces honor the source offer while audio is preparing."""
    page = popup_page
    enable(page)
    page.evaluate("""async () => {
      localStorage.setItem('voip_ringtone_'+phone.device_id,'true');
      window.prepares=0;
      __voipStackEngine.prepareAudioCall=()=>{
        prepares++;return new Promise(resolve=>{window.allowAutomaticAudio=resolve;});
      };
      await import('/voip-stack-card.js');
      window.sourceCard=document.createElement('voip-stack-card');
      sourceCard.setConfig({mode:'sip_account',device_id:phone.device_id});
      document.body.append(sourceCard);root.provideHass(sourceCard);
      push({state:'ringing',call_id:'silent-callback',generation:3,dial_id:8,
        direction:'incoming',role:'callee',can_answer:true,auto_answer:false,answer_mode:'auto'});
    }""")
    page.wait_for_function("prepares===1&&!!__voipStackPopup.dialog?._dialog.open")
    assert page.evaluate("__voipStackEngine._ringtoneRequests.size") == 0
    assert page.evaluate("sourceCard._ringtoneEnabled") is True
    assert page.evaluate("services") == []
    page.evaluate("allowAutomaticAudio()")
    page.wait_for_function("services.filter(item=>item.service==='answer').length===1")
    assert page.evaluate("services.map(item=>[item.service,item.data.call_id,item.data.expected_generation,item.data.dial_id])") == [
        ["answer", "silent-callback", 3, 8],
    ]
    assert page.evaluate("current.auto_answer") is False
    assert page.evaluate("sourceCard._autoAnswer") is False
    page.evaluate("""() => {
      push({state:'idle',call_id:'',can_answer:false,answer_mode:''});
      push({state:'ringing',call_id:'normal-incoming',generation:4,dial_id:9,
        direction:'incoming',role:'callee',can_answer:true,auto_answer:false,answer_mode:''});
    }""")
    page.wait_for_function("__voipStackEngine._ringtoneRequests.has('voip-stack-global-popup')")
    assert page.evaluate("__voipStackEngine._ringtoneRequests.has(sourceCard._ringtoneRequestKey)")


@pytest.mark.parametrize("minimized", [False, True])
def test_callback_promotion_preserves_incoming_popup_controls_across_view_removal(popup_page, minimized):
    """The accepted source becomes the caller without losing its incoming UI."""
    from playwright.sync_api import expect

    page = popup_page
    enable(page)
    page.evaluate("""async () => {
      await import('/voip-stack-card.js');
      window.sourceCard=document.createElement('voip-stack-card');
      sourceCard.setConfig({mode:'sip_account',device_id:phone.device_id});
      document.body.append(sourceCard);root.provideHass(sourceCard);
      push({state:'ringing',call_id:'callback',generation:3,dial_id:8,
        direction:'incoming',role:'callee',can_answer:true,auto_answer:false,answer_mode:''});
    }""")
    dialog = page.get_by_role("dialog", name="Desk", exact=True)
    expect(dialog).to_be_visible()
    page.evaluate("window.callbackDialog=__voipStackPopup.dialog")
    if minimized:
        dialog.get_by_role("button", name="Minimize call", exact=True).click()
    for index, state in enumerate(("connecting", "remote_ringing", "in_call"), 9):
        page.evaluate("""({state,dial}) => push({state,dial_id:dial,direction:'outgoing',
          role:'caller',can_answer:false,caller:'Desk',callee:'Doorbell',peer_name:'Doorbell'})""",
                      {"state": state, "dial": index})
        page.wait_for_function("state=>__voipStackPopup.state.state===state", arg=state)
        assert page.evaluate("__voipStackPopup.dialog===callbackDialog")
        if minimized:
            expect(dialog).to_be_hidden()
            expect(page.get_by_role("button", name="Reopen call", exact=True)).to_be_visible()
        else:
            expect(dialog).to_be_visible()
            expect(dialog.get_by_role("button", name="Hang up call", exact=True)).to_be_visible()
    page.evaluate("""() => {
      sourceCard.remove();history.pushState({},'', '/camera-view');
      dispatchEvent(new CustomEvent('location-changed'));
    }""")
    assert page.evaluate("sourceCard.isConnected") is False
    assert page.evaluate("__voipStackPopup.receivingPopups") is True
    control = page.locator("voip-stack-popup") if minimized else dialog
    control.get_by_role("button", name="Hang up call", exact=True).click()
    page.wait_for_function("services.some(item=>item.service==='hangup')")
    assert page.evaluate("services.map(item=>[item.service,item.data.call_id,item.data.expected_generation])") == [
        ["hangup", "callback", 3],
    ]
    assert page.evaluate("mics") == 0
    # A replacement generation must not inherit the previous incoming origin,
    # even if it reuses the call ID without an intervening idle delivery.
    page.evaluate("push({state:'in_call',generation:4,dial_id:12,direction:'outgoing',role:'caller'})")
    expect(dialog).to_be_hidden()
    expect(page.get_by_role("button", name="Reopen call", exact=True)).to_be_hidden()
    page.evaluate("""() => push({state:'ringing',call_id:'normal-incoming',generation:5,dial_id:13,
      direction:'incoming',role:'callee',can_answer:true,auto_answer:false,answer_mode:''})""")
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role("button", name="Answer", exact=True)).to_be_visible()
    assert page.evaluate("services.filter(item=>item.service==='answer')") == []


def test_minimize_reopen_terminal_and_explicit_hangup(popup_page):
    page = popup_page
    enable(page)
    page.evaluate("""() => {
      const other=document.createElement('dialog');other.innerHTML='<input value="unsaved">';
      root.shadowRoot.append(other);other.showModal();window.other=other;
    }""")
    incoming(page)
    page.keyboard.press("Escape")
    assert page.evaluate("other.open && other.querySelector('input').value==='unsaved'")
    assert page.evaluate("!__voipStackPopup._mini.hidden")
    assert page.evaluate("__voipStackPopup.dialog._phone===null")
    assert page.evaluate("services") == []
    page.get_by_role("button", name="Reopen call").click()
    page.wait_for_function("__voipStackPopup.dialog._dialog.open")
    page.get_by_role("button", name="Minimize call").click()
    assert page.evaluate("!__voipStackPopup._mini.hidden")
    page.get_by_role("button", name="Hang up call", exact=True).click()
    page.wait_for_function("services.length===1")
    assert page.evaluate("services[0]") == {
        "domain": "voip_stack", "service": "decline",
        "data": {"device_id": "desk-device", "call_id": "incoming-A"},
    }
    page.evaluate("push({state:'idle',call_id:'incoming-A'})")
    assert page.evaluate("__voipStackPopup._mini.hidden && !__voipStackPopup.dialog._dialog.open")
    assert page.evaluate("__voipStackEngine._ringtoneTimer===null")
    assert page.evaluate("__voipStackPopup._timer===null || __voipStackPopup._timer===undefined")


def test_saved_phone_bootstraps_after_reopen_without_a_card(popup_page):
    page = popup_page
    enable(page)
    page.reload()
    page.evaluate(BOOTSTRAP)
    page.wait_for_function("streams.some(s=>s.active&&s.request.type==='voip_stack/subscribe_account_state')")
    assert page.locator("voip-stack-card").count() == 0
    assert page.locator("voip-stack-popup button:visible").count() == 0
    saved = page.evaluate("__voipStackPopup.binding")
    assert saved.pop("binding_id").startswith("browser-")
    assert saved == {"device_id": "desk-device", "endpoint_id": "browser:desk", "enabled": True}
    incoming(page, "incoming-after-reopen")
    assert page.evaluate("__voipStackPopup.state.call_id") == "incoming-after-reopen"
    assert page.evaluate("mics") == 0


@pytest.mark.parametrize("legacy_optin", [False, True])
def test_migrated_popup_preference_keeps_native_device_and_receives_calls(popup_page, legacy_optin):
    """An account migration preserves browser opt-in without another settings save."""
    page = popup_page
    page.evaluate("""async legacy => {
      phone={...phone,browser_client:false,endpoint_id:'Desk',kind:'sip_account',ha_client_supported:true};
      current={...current,endpoint_id:phone.endpoint_id};
      const saved={device_id:phone.device_id,endpoint_id:'browser:desk',enabled:true,
        binding_id:'browser-migration-1234567890'};
      if(legacy){delete saved.enabled;delete saved.binding_id;}
      else popupBindings[saved.binding_id]={...saved,endpoint_id:'Desk'};
      const original=hass.callWS;
      hass.callWS=request=>{
        if(request.type==='voip_stack/set_ha_popup_binding'&&request.enabled&&request.endpoint_id!=='Desk')
          throw Error('unknown_endpoint');
        return original(request);
      };
      localStorage.setItem('voip_stack_popup_phone',JSON.stringify(saved));
      __voipStackPopup.syncPreference(true);
      await __voipStackPopup.resolveBinding();
    }""", legacy_optin)
    page.wait_for_function("!!__voipStackPopup._unsubscribe")
    saved = page.evaluate("JSON.parse(localStorage.voip_stack_popup_phone)")
    assert saved["device_id"] == "desk-device"
    assert saved["endpoint_id"] == "Desk"
    assert saved["enabled"] is True
    if not legacy_optin:
        assert saved["binding_id"] == "browser-migration-1234567890"
        assert page.evaluate("bindingRequests.filter(r=>r.type==='voip_stack/set_ha_popup_binding')") == []
    assert page.evaluate("streams.filter(s=>s.active&&s.request.type==='voip_stack/subscribe_account_state').length") == 1
    assert page.evaluate("mics") == 0
    incoming(page, "incoming-after-migration")
    assert page.evaluate("__voipStackPopup.state.endpoint_id") == "Desk"
    page.evaluate("push({state:'idle',call_id:'incoming-after-migration'})")
    page.wait_for_function("!__voipStackPopup.dialog._dialog.open")
    assert page.evaluate("services") == []


def test_optout_keeps_phone_and_survives_restart_pageshow_and_reload(popup_page):
    page = popup_page
    enable(page)
    page.evaluate("__voipStackPopup.bindPhone(phone,false)")
    expected = {"device_id": "desk-device", "endpoint_id": "browser:desk", "enabled": False,
        "binding_id": page.evaluate("__voipStackPopup.binding.binding_id")}
    assert page.evaluate("JSON.parse(localStorage.voip_stack_popup_phone)") == expected
    page.evaluate("hass.connection.dispatchEvent(new Event('ready'));window.dispatchEvent(new PageTransitionEvent('pageshow'))")
    page.wait_for_timeout(40)
    page.evaluate("push({state:'ringing',direction:'incoming',call_id:'disabled-call'})")
    assert page.evaluate("!__voipStackPopup.dialog?._dialog.open")
    assert page.evaluate("!__voipStackPopup._unsubscribe")
    assert page.evaluate("services") == []
    page.reload()
    page.evaluate(BOOTSTRAP)
    page.wait_for_function("!!globalThis.__voipStackPopup")
    assert page.evaluate("__voipStackPopup.binding") == expected
    assert page.evaluate("streams.length") == 0
    page.evaluate("""() => {
      const settings=document.createElement('voip-stack-popup-settings');
      root.shadowRoot.append(settings);settings.hass=hass;window.settings=settings;
    }""")
    page.wait_for_function("settings._select.options.length===2")
    assert page.evaluate("settings._select.value") == "desk-device"
    assert page.evaluate("settings._enabled.checked") is False


def test_other_tab_optout_wins_over_pending_reconnect_resolution(popup_page):
    page = popup_page
    enable(page)
    other = page.context.new_page()
    def serve(route):
        name = route.request.url.split('/')[-1].split('?')[0]
        path = FRONT / name
        route.fulfill(content_type='text/javascript' if path.is_file() else 'text/html',
                      body=path.read_text() if path.is_file() else '<html><body></body></html>')
    other.route('http://phone.test/**', serve)
    other.goto('http://phone.test/')
    other.evaluate(BOOTSTRAP)
    other.wait_for_function("!!__voipStackPopup._unsubscribe")
    page.evaluate("""() => {
      window.oldPreference=localStorage.voip_stack_popup_phone;
      const original=hass.callWS;window.lateResolves=[];
      hass.callWS=request=>request.type==='voip_stack/list_devices'
        ? new Promise(resolve=>{lateResolves.push(resolve);}) : original(request);
      hass.connection.dispatchEvent(new Event('ready'));
    }""")
    page.wait_for_function("lateResolves.length>0")
    other.evaluate("__voipStackPopup.bindPhone(phone,false)")
    page.wait_for_function("__voipStackPopup.binding?.enabled===false")
    page.evaluate("""() => {
      for(const resolve of lateResolves.splice(0))resolve({devices:[phone]});
      window.dispatchEvent(new StorageEvent('storage', {key:'voip_stack_popup_phone',
        newValue:oldPreference,storageArea:localStorage}));
      push({state:'ringing',direction:'incoming',call_id:'late-ring'});
      window.dispatchEvent(new PageTransitionEvent('pageshow'));
    }""")
    page.wait_for_timeout(50)
    assert page.evaluate("__voipStackPopup.binding.enabled") is False
    assert page.evaluate("!__voipStackPopup._unsubscribe && !__voipStackPopup.dialog?._dialog.open")
    assert page.evaluate("services") == []
    other.close()


def test_disabled_popup_does_not_block_scoped_notification_on_mounted_card(popup_page):
    page = popup_page
    page.evaluate("""async () => {
      await import('/voip-stack-card.js');
      await __voipStackPopup.bindPhone(phone,false);
      const card=document.createElement('voip-stack-card');
      card.setConfig({mode:'sip_account',device_id:phone.device_id});card.hass=hass;
      root.shadowRoot.append(card);window.visibleCard=card;
      window.prepares=0;
      __voipStackEngine.prepareAudioCall=()=>{prepares++;return new Promise(resolve=>{window.allow=resolve;});};
      window.link=id=>{history.pushState({},'', '/?voip_answer=1&voip_endpoint=browser%3Adesk&voip_call_id='+id);
        window.dispatchEvent(new CustomEvent('location-changed'));};
    }""")
    page.wait_for_function("visibleCard._accountSnapshot?.endpoint_id===phone.endpoint_id")
    page.evaluate("push({state:'ringing',direction:'incoming',call_id:'mounted-A'});link('stale-A')")
    assert page.evaluate("prepares") == 0
    page.evaluate("link('mounted-A')")
    page.wait_for_function("prepares===1 && !!allow")
    assert page.evaluate("services") == []  # No backend answer before media preparation.
    page.evaluate("allow()")
    page.wait_for_function("services.some(s=>s.service==='answer')")
    assert page.evaluate("services.filter(s=>s.service==='answer')[0].data.call_id") == "mounted-A"
    page.evaluate("push({state:'idle',call_id:'mounted-A'});link('mounted-A')")
    assert page.evaluate("services.filter(s=>s.service==='answer').length") == 1
    page.wait_for_function("!__voipStackEngine.mediaIntent && !__voipStackEngine.mediaCleanupPending")
    page.evaluate("""() => {
      __voipStackEngine.prepareAudioCall=async()=>{prepares++;};
      push({state:'ringing',direction:'incoming',call_id:'mounted-B'});link('mounted-B');
    }""")
    page.wait_for_function("services.filter(s=>s.service==='answer').length===2")
    assert page.evaluate("services.filter(s=>s.service==='answer')[1].data.call_id") == "mounted-B"
    assert page.evaluate("__voipStackPopup.binding.enabled") is False


def test_call_duration_tick_does_not_render_the_whole_card(popup_page):
    page = popup_page
    enable(page)
    incoming(page)
    page.evaluate("push({state:'in_call',call_id:'incoming-A',connected_at:Date.now()/1000-12,media_owner:'other'})")
    page.wait_for_function("!__voipStackPopup.dialog._phone._els.hangupBtn.hidden")
    initial = page.evaluate("""() => {
      const card=__voipStackPopup.dialog._phone;
      window.durationRenders=0;
      const render=card._render;
      card._render=function(){durationRenders++;return render.call(this);};
      return card._els.hangupDuration.textContent;
    }""")
    page.wait_for_function("__voipStackPopup.dialog._phone._els.hangupDuration.textContent !== " + repr(initial))
    assert page.evaluate("durationRenders") == 0
    assert page.evaluate("__voipStackPopup.dialog._phone._els.audioCallDuration.textContent") == page.evaluate("__voipStackPopup.dialog._phone._els.hangupDuration.textContent")


def test_detached_popup_stops_page_and_connection_listeners(popup_page):
    page = popup_page
    enable(page)
    incoming(page)
    page.evaluate("push({state:'in_call',call_id:'incoming-A',connected_at:Date.now()/1000-12,media_owner:'other'})")
    page.get_by_role("button", name="Minimize call").click()
    page.evaluate("""() => {
      const popup=__voipStackPopup;
      window.detachedServices=services.length;
      window.detachedState=__voipStackEngine.callId;
      popup.remove();
      popup.hass=hass;
    }""")
    page.wait_for_function("__voipStackPopup._unsubscribe === null && __voipStackPopup._timer === null")
    assert page.evaluate("__voipStackPopup.isConnected") is False
    observed = page.evaluate("""() => {
      const popup=__voipStackPopup;
      window.originalPopupSync=popup.syncPreference;
      let reads=0;popup.syncPreference=()=>{reads++;};
      for(const type of ['location-changed','pageshow','storage'])window.dispatchEvent(new Event(type));
      hass.connection.dispatchEvent(new Event('ready'));
      popup.hass=hass;
      return {reads,services:services.length-detachedServices,callId:__voipStackEngine.callId};
    }""")
    assert observed == {"reads": 0, "services": 0, "callId": page.evaluate("detachedState")}
    page.evaluate("__voipStackPopup.syncPreference=originalPopupSync;root.shadowRoot.append(__voipStackPopup)")
    page.wait_for_function("__voipStackPopup._unsubscribe !== null && __voipStackPopup._timer !== null")
    assert page.evaluate("services.length-detachedServices") == 0


def test_rx_animation_has_fixed_hitbox_and_rejects_stale_call(popup_page):
    page = popup_page
    enable(page)
    incoming(page)
    page.evaluate("push({state:'in_call',call_id:'incoming-A',connected_at:Date.now()/1000-12,media_owner:'other'})")
    page.wait_for_function("!__voipStackPopup.dialog._phone._els.hangupBtn.hidden")
    result = page.evaluate("""() => {
      const card=__voipStackPopup.dialog._phone,button=card._els.hangupBtn;
      const rect=button.getBoundingClientRect();window.initialRect=[rect.x,rect.y,rect.width,rect.height];
      window.initialPulse=card.shadowRoot.querySelector('.hangup-pulse').getBoundingClientRect().width;
      const level=(call,value)=>__voipStackEngine.dispatchEvent(new CustomEvent('audio-level',
        {detail:{endpoint_id:phone.endpoint_id,call_id:call,level:value}}));window.level=level;
      level('old-call',1);
      return {scale:button.style.getPropertyValue('--voip-hangup-scale'),rect:initialRect};
    }""")
    assert result["scale"] == "1.0000"
    assert min(result["rect"][2:]) >= 44
    page.evaluate("level('incoming-A',1)")
    page.wait_for_timeout(130)
    assert page.evaluate("__voipStackPopup.dialog._phone._els.hangupBtn.style.getPropertyValue('--voip-hangup-scale')") == "1.2400"
    assert page.evaluate("__voipStackPopup.dialog._phone._els.card.style.getPropertyValue('--voip-hangup-scale')") == ""
    assert page.evaluate("__voipStackPopup.dialog._phone.shadowRoot.querySelector('.hangup-pulse').getBoundingClientRect().width > initialPulse*1.06")
    assert page.evaluate("""() => {
      const b=__voipStackPopup.dialog._phone._els.hangupBtn,r=b.getBoundingClientRect();
      return JSON.stringify([r.x,r.y,r.width,r.height])===JSON.stringify(initialRect) && getComputedStyle(b).transform==='none';
    }""")
    page.emulate_media(reduced_motion="reduce")
    assert page.evaluate("getComputedStyle(__voipStackPopup.dialog._phone.shadowRoot.querySelector('.hangup-pulse')).transform") == "none"
    page.evaluate("level('incoming-A',0)")
    assert page.evaluate("__voipStackPopup.dialog._phone._els.hangupBtn.style.getPropertyValue('--voip-hangup-scale')") == "1.0000"
    page.get_by_role("button", name="Minimize call").click()
    assert page.evaluate("__voipStackPopup._duration.textContent") in {"00:12", "00:13"}
    page.get_by_role("button", name="Reopen call").click()
    dialog = page.locator("voip-stack-phone-dialog")
    dialog.get_by_role("button", name="Hang up call", exact=True).click()
    page.wait_for_function("services.length===1")
    assert page.evaluate("services") == [{
        "domain": "voip_stack", "service": "hangup",
        "data": {"device_id": "desk-device", "call_id": "incoming-A"},
    }]
    page.evaluate("push({state:'idle',call_id:'incoming-A'})")
    assert page.evaluate("__voipStackPopup._timer===null")


def test_call_attention_has_finite_budget_and_same_state_render_does_not_restart_it(popup_page):
    """Inspect actual CSS animations, with a deterministic finish instead of sleep."""
    page = popup_page
    enable(page)
    incoming(page)
    page.wait_for_function("__voipStackPopup.dialog?._phone?._els.answerBtn.hidden === false")
    timing = page.evaluate("""() => {
      const card=window.attentionCard=__voipStackPopup.dialog._phone;
      const nodes=[card._els.answerBtn,card._els.declineBtn,card._els.statusIndicator];
      window.attentionAnimations=nodes.flatMap(node=>node.getAnimations()).filter(
        animation=>['ring-pulse','blink'].includes(animation.animationName));
      return attentionAnimations.map(animation=>({name:animation.animationName,
        iterations:animation.effect.getTiming().iterations,end:animation.effect.getComputedTiming().endTime}));
    }""")
    assert sorted(item["name"] for item in timing) == ["blink", "ring-pulse", "ring-pulse"]
    assert all(item["end"] == 5000 for item in timing)
    assert all(0 < item["iterations"] < float("inf") for item in timing)
    page.evaluate("""async () => {
      for(const animation of attentionAnimations)animation.finish();
      await Promise.all(attentionAnimations.map(animation=>animation.finished));
      for(let index=0;index<50;index++)attentionCard._render();
    }""")
    assert page.evaluate("attentionAnimations.every(animation=>animation.playState==='finished')")
    page.evaluate("push({state:'idle',call_id:'incoming-A'})")
    assert page.evaluate("""() => [attentionCard._els.answerBtn,attentionCard._els.declineBtn,
      attentionCard._els.statusIndicator].flatMap(node=>node.getAnimations()).every(
        animation=>animation.playState!=='running')""")


@pytest.mark.parametrize("minimized", [False, True])
def test_foreground_answer_link_reuses_existing_answer_once(popup_page, minimized):
    page = popup_page
    enable(page)
    incoming(page)
    if minimized:
        page.get_by_role("button", name="Minimize call").click()
    # Only the microphone preparation boundary is controlled. The real card
    # Answer, engine intent/Call-ID ownership and HA command are exercised.
    page.evaluate("""() => {
      window.prepares=0;__voipStackEngine.prepareAudioCall=async()=>{prepares++;};
      history.pushState({},'', '/?voip_answer=1&voip_endpoint=browser%3Adesk&voip_call_id=incoming-A');
      history.replaceState({dialog:'voip-stack-phone-dialog'},'');
      window.dispatchEvent(new CustomEvent('location-changed'));
    }""")
    page.wait_for_function("services.some(item=>item.service==='answer')")
    assert page.evaluate("services.filter(item=>item.service==='answer').length") == 1
    data = page.evaluate("services.find(item=>item.service==='answer').data")
    assert data["device_id"] == "desk-device"
    assert data["call_id"] == "incoming-A"
    assert data["media_client_id"] == page.evaluate("__voipStackEngine.mediaClientId")
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow'))")
    page.wait_for_timeout(60)
    assert page.evaluate("prepares") == 1
    assert page.evaluate("services.filter(item=>item.service==='answer').length") == 1
    assert page.evaluate("new URL(location.href).searchParams.has('voip_answer')") is False
    assert page.evaluate("history.state.dialog") == "voip-stack-phone-dialog"


def native_popup_host_order(page):
    """Use installed HA's unawaited showDialog, followed by synchronous append."""
    page.evaluate("""() => {
      window.hostOrder=[];
      root.addEventListener('show-dialog',async event=>{
        event.stopImmediatePropagation();
        const {dialogTag,dialogImport,dialogParams}=event.detail;await dialogImport();
        let dialog=root.shadowRoot.querySelector(dialogTag);
        if(!dialog){dialog=document.createElement(dialogTag);root.provideHass(dialog);}
        hostOrder.push({step:'showDialog',connected:dialog.isConnected});
        const pending=dialog.showDialog(dialogParams);
        if(dialog.parentNode!==root.shadowRoot)root.shadowRoot.append(dialog);
        hostOrder.push({step:'appended',connected:dialog.isConnected});
        Promise.resolve(pending).then(()=>hostOrder.push({step:'resolved',connected:dialog.isConnected}));
      },{capture:true});
    }""")


def setup_answer_url_accounts(page, *, cards, popup=None, states=("ringing", "ringing"), defer=False):
    """Publish account-scoped HA replies to real mounted cards and page engine."""
    native_popup_host_order(page)
    page.evaluate("""async ({cards,popup,states,defer})=>{
      window.accounts=[{...phone,name:'Desk',extension:'400'},
        {...phone,name:'Reception',extension:'412',device_id:'reception-device',endpoint_id:'browser:reception'}];
      window.accountStates=accounts.map((p,index)=>({...current,...p,state:states[index],
        call_id:states[index]==='ringing'?(index?'reception-A':'desk-A'):'',
        direction:'incoming',role:'callee',owner: 'browser_phone',caller:'Front door',
        can_answer:states[index]==='ringing',auto_answer:false,generation:7,dial_id:3}));
      window.deferInitial=defer;window.pendingInitial=[];window.mountedCards=[];
      const accountIndex=request=>accounts.findIndex(p=>
        request.device_id?p.device_id===request.device_id:
        request.endpoint_id?p.endpoint_id===request.endpoint_id:p.device_id===phone.device_id);
      const connection=hass.connection,subscribe=connection.subscribeMessage.bind(connection);
      const request=connection.sendMessagePromise.bind(connection);
      connection.subscribeMessage=async(callback,message)=>{
        if(message.type!=='voip_stack/subscribe_account_state')return subscribe(callback,message);
        const index=accountIndex(message);if(index<0)throw Error('Unknown account subscription');
        const record={callback,request:message,active:true};streams.push(record);
        const deliver=()=>{if(record.active)callback(accountStates[index]);};
        if(deferInitial)pendingInitial.push(deliver);else queueMicrotask(deliver);
        return()=>{record.active=false;};
      };
      connection.sendMessagePromise=async message=>{
        if(message.type==='voip_stack/list_devices')return {devices:accounts,entity_ids:{}};
        if(message.type==='voip_stack/account_state')return accountStates[accountIndex(message)];
        return request(message);
      };
      window.pushAccount=(index,patch)=>{
        accountStates[index]={...accountStates[index],...patch,
          sequence:accountStates[index].sequence+1,revision:accountStates[index].revision+1};
        for(const record of [...streams])if(record.active&&
          record.request.type==='voip_stack/subscribe_account_state'&&accountIndex(record.request)===index)
          record.callback(accountStates[index]);
      };
      window.prepares=0;window.releaseReady=null;
      __voipStackEngine.prepareAudioCall=()=>{
        prepares++;return new Promise(resolve=>{window.releaseReady=resolve;});
      };
      await import('/voip-stack-card.js');
      for(const index of cards){
        const card=document.createElement('voip-stack-card');
        card.setConfig({mode:'sip_account',device_id:accounts[index].device_id});
        root.shadowRoot.append(card);root.provideHass(card);mountedCards.push(card);
      }
      if(popup!==null)await __voipStackPopup.bindPhone(accounts[popup],true);
      window.answerLink=async query=>{
        history.pushState({},'','/?voip_answer=1'+(query?'&'+query:''));
        dispatchEvent(new CustomEvent('location-changed'));
        await new Promise(requestAnimationFrame);await new Promise(requestAnimationFrame);
      };
    }""", {"cards": cards, "popup": popup, "states": states, "defer": defer})
    if defer:
        page.wait_for_function("pendingInitial.length>0")
        return
    page.wait_for_function("mountedCards.every(card=>!!card._accountSnapshot?.endpoint_id)")
    if popup is not None:
        page.wait_for_function("!!__voipStackPopup.state?.endpoint_id&&!!__voipStackPopup._unsubscribe")


def finish_answer_url_ready(page, *, device_id, call_id):
    page.wait_for_function("prepares===1&&typeof releaseReady==='function'")
    assert page.evaluate("services") == []
    page.evaluate("releaseReady()")
    page.wait_for_function("services.filter(x=>x.service==='answer').length===1")
    answer = page.evaluate("services.find(x=>x.service==='answer').data")
    assert answer["device_id"] == device_id
    assert answer["call_id"] == call_id
    assert answer["expected_generation"] == 7 and answer["dial_id"] == 3
    assert answer["media_client_id"] == page.evaluate("__voipStackEngine.mediaClientId")
    assert page.evaluate("new URL(location.href).searchParams.has('voip_answer')") is False


def test_answer_url_uses_unique_ringing_card_when_enabled_popup_is_idle(popup_page):
    page = popup_page
    setup_answer_url_accounts(page, cards=[1], popup=0, states=("idle", "ringing"))
    page.evaluate("answerLink('')")
    finish_answer_url_ready(page, device_id="reception-device", call_id="reception-A")
    assert page.evaluate("__voipStackEngine._accountControllers.get(mountedCards[0]._accountRuntimeKey())===mountedCards[0]")


@pytest.mark.parametrize("saved_mode", ["current", "legacy"])
def test_answer_url_unscoped_uses_legacy_preferred_card_without_device_selector(popup_page, saved_mode):
    page = popup_page
    page.evaluate("""async savedMode=>{
      await import('/voip-stack-card.js');
      const migration=await import('/voip-stack-legacy-migration.js');
      window.preferredCard=document.createElement('voip-stack-card');
      preferredCard.setConfig({mode:savedMode==='legacy'?migration.LEGACY_ACCOUNT_CARD_MODE:'sip_account'});
      root.shadowRoot.append(preferredCard);root.provideHass(preferredCard);
      window.prepares=0;window.releaseReady=null;
      __voipStackEngine.prepareAudioCall=()=>{
        prepares++;return new Promise(resolve=>{window.releaseReady=resolve;});
      };
    }""", saved_mode)
    page.wait_for_function("preferredCard._accountSnapshot?.endpoint_id===phone.endpoint_id")
    assert page.evaluate("__voipStackPopup.receivingPopups") is False
    assert page.evaluate("streams.some(x=>x.active&&x.request.type==='voip_stack/subscribe_account_state'&&!x.request.device_id&&!x.request.endpoint_id)")
    page.evaluate("""()=>{
      push({state:'ringing',direction:'incoming',role:'callee',owner: 'browser_phone',
        call_id:'preferred-A',can_answer:true,auto_answer:false,generation:7,dial_id:3});
      history.pushState({},'','/?voip_answer=1');
      dispatchEvent(new CustomEvent('location-changed'));
    }""")
    finish_answer_url_ready(page, device_id="desk-device", call_id="preferred-A")


@pytest.mark.parametrize("cards, expected", [([0, 1], None), ([0, 0], "desk-A")])
def test_answer_url_counts_distinct_ringing_accounts_not_card_instances(popup_page, cards, expected):
    page = popup_page
    setup_answer_url_accounts(page, cards=cards)
    page.evaluate("answerLink('')")
    if expected is None:
        assert page.evaluate("prepares") == 0
        assert page.evaluate("services") == []
        assert page.evaluate("new URL(location.href).searchParams.has('voip_answer')") is False
    else:
        finish_answer_url_ready(page, device_id="desk-device", call_id=expected)
        page.evaluate("""async()=>{
          dispatchEvent(new CustomEvent('location-changed'));
          dispatchEvent(new PageTransitionEvent('pageshow'));
          await new Promise(requestAnimationFrame);await new Promise(requestAnimationFrame);
        }""")
        assert page.evaluate("prepares") == 1
        assert page.evaluate("services.filter(x=>x.service==='answer').length") == 1


@pytest.mark.parametrize("selector", ["Reception", "412"])
def test_answer_url_explicit_account_selects_its_mounted_card(popup_page, selector):
    page = popup_page
    setup_answer_url_accounts(page, cards=[1], popup=0)
    page.evaluate("value=>answerLink('voip_account='+value)", selector)
    finish_answer_url_ready(page, device_id="reception-device", call_id="reception-A")


def test_answer_url_does_not_create_a_receiver_for_an_unrepresented_account(popup_page):
    page = popup_page
    setup_answer_url_accounts(page, cards=[0], popup=0)
    page.evaluate("answerLink('voip_account=Reception')")
    assert page.evaluate("prepares") == 0
    assert page.evaluate("services") == []
    assert page.evaluate("streams.filter(x=>x.request.type==='voip_stack/subscribe_account_state').every(x=>x.request.device_id!=='reception-device'&&x.request.endpoint_id!=='browser:reception')")


def test_answer_url_enabled_ringing_popup_takes_precedence_over_fixed_cards(popup_page):
    page = popup_page
    # A card for the same account registers first, alongside another ringing
    # account. The enabled incoming popup is still the single selected view.
    setup_answer_url_accounts(page, cards=[0, 1], popup=0)
    page.evaluate("answerLink('')")
    page.wait_for_function("prepares===1&&typeof releaseReady==='function'")
    assert page.evaluate("__voipStackEngine._accountControllers.get(__voipStackPopup.dialog._phone._accountRuntimeKey())===__voipStackPopup.dialog._phone")
    assert page.evaluate("__voipStackEngine._accountControllers.get(mountedCards[0]._accountRuntimeKey())!==mountedCards[0]")
    finish_answer_url_ready(page, device_id="desk-device", call_id="desk-A")


@pytest.mark.parametrize("cards, popup", [([0], None), ([1], 0)])
def test_answer_url_absent_receiver_is_consumed_before_a_future_call(popup_page, cards, popup):
    page = popup_page
    setup_answer_url_accounts(page, cards=cards, popup=popup, states=("idle", "idle"))
    page.evaluate("answerLink('')")
    assert page.evaluate("prepares") == 0
    assert page.evaluate("services") == []
    assert page.evaluate("new URL(location.href).searchParams.has('voip_answer')") is False
    page.evaluate("""async()=>{
      pushAccount(0,{state:'ringing',call_id:'future-A',can_answer:true,generation:8,dial_id:4});
      if(!mountedCards.length){
        const card=document.createElement('voip-stack-card');
        card.setConfig({mode:'sip_account',device_id:accounts[0].device_id});
        root.shadowRoot.append(card);root.provideHass(card);mountedCards.push(card);
      }
      dispatchEvent(new CustomEvent('location-changed'));
      dispatchEvent(new PageTransitionEvent('pageshow'));
      await new Promise(requestAnimationFrame);await new Promise(requestAnimationFrame);
    }""")
    page.wait_for_function("mountedCards.every(card=>!!card._accountSnapshot?.endpoint_id)")
    assert page.evaluate("prepares") == 0
    assert page.evaluate("services") == []


@pytest.mark.parametrize("popup", [None, 0])
def test_cold_answer_url_waits_for_all_represented_accounts_first_snapshot(popup_page, popup):
    page = popup_page
    # The URL precedes view mounting. No receiver has delivered an authoritative
    # account snapshot yet, so absence at this point must not consume the link.
    page.evaluate("history.replaceState({},'','/?voip_answer=1');dispatchEvent(new CustomEvent('location-changed'))")
    setup_answer_url_accounts(page, cards=[0, 1], popup=popup, states=("ringing", "idle"), defer=True)
    page.wait_for_function("pendingInitial.length===2")
    page.evaluate("pendingInitial.shift()()")
    page.wait_for_function("mountedCards[0]._accountSnapshot?.state==='ringing'")
    page.evaluate("async()=>{await new Promise(requestAnimationFrame);await new Promise(requestAnimationFrame)}")
    assert page.evaluate("prepares") == 0
    assert page.evaluate("services") == []
    assert page.evaluate("new URL(location.href).searchParams.has('voip_answer')") is True
    page.evaluate("pendingInitial.splice(0).forEach(deliver=>deliver())")
    finish_answer_url_ready(page, device_id="desk-device", call_id="desk-A")


@pytest.mark.parametrize("selector", ["", "voip_account=400"])
def test_answer_url_persistent_card_answers_each_new_observed_call_once(popup_page, selector):
    page = popup_page
    setup_answer_url_accounts(page, cards=[0], states=("ringing", "idle"))
    page.evaluate("value=>answerLink(value)", selector)
    finish_answer_url_ready(page, device_id="desk-device", call_id="desk-A")
    page.evaluate("pushAccount(0,{state:'idle',can_answer:false})")
    page.wait_for_function("!__voipStackEngine.mediaIntent&&!__voipStackEngine.mediaCleanupPending")
    page.evaluate("""async selector=>{
      pushAccount(0,{state:'ringing',call_id:'desk-B',can_answer:true,generation:8,dial_id:4});
      await answerLink(selector);
    }""", selector)
    page.wait_for_function("prepares===2&&typeof releaseReady==='function'")
    assert page.evaluate("services.filter(x=>x.service==='answer').length") == 1
    page.evaluate("releaseReady()")
    page.wait_for_function("services.filter(x=>x.service==='answer').length===2")
    answers = page.evaluate("services.filter(x=>x.service==='answer').map(x=>x.data)")
    assert [answer["call_id"] for answer in answers] == ["desk-A", "desk-B"]
    assert [answer["expected_generation"] for answer in answers] == [7, 8]
    assert [answer["dial_id"] for answer in answers] == [3, 4]
    page.evaluate("""async()=>{
      dispatchEvent(new CustomEvent('location-changed'));dispatchEvent(new PageTransitionEvent('pageshow'));
      await new Promise(requestAnimationFrame);await new Promise(requestAnimationFrame);
    }""")
    assert page.evaluate("prepares") == 2
    assert page.evaluate("services.filter(x=>x.service==='answer').length") == 2


def test_answer_url_waits_for_authoritative_popup_snapshot_over_retained_idle(popup_page):
    page = popup_page
    setup_answer_url_accounts(page, cards=[0], states=("idle", "idle"))
    page.evaluate("""async()=>{
      mountedCards[0].remove();
      accountStates[0]={...accountStates[0],state:'ringing',call_id:'desk-A',can_answer:true};
      deferInitial=true;
      await __voipStackPopup.bindPhone(accounts[0],true);
      // A native connection restart retains the last cached idle projection
      // while requiring a fresh initial account subscription receipt.
      hass.connection.dispatchEvent(new Event('disconnected'));
      hass.connection.dispatchEvent(new Event('ready'));
    }""")
    page.wait_for_function("pendingInitial.length>0")
    page.evaluate("answerLink('')")
    assert page.evaluate("prepares") == 0
    assert page.evaluate("services") == []
    assert page.evaluate("new URL(location.href).searchParams.has('voip_answer')") is True
    page.evaluate("pendingInitial.splice(0).forEach(deliver=>deliver())")
    finish_answer_url_ready(page, device_id="desk-device", call_id="desk-A")


@pytest.mark.parametrize("selector", ["", "voip_account=Desk", "voip_account=400",
                                     "voip_endpoint=browser%3Adesk"])
def test_answer_url_optional_account_and_call_selectors_use_enabled_popup(popup_page, selector):
    """Owner contract: a saved enabled receiver can answer without a Call-ID."""
    page = popup_page
    native_popup_host_order(page)
    page.evaluate("phone={...phone,extension:'400'};current={...current,name:phone.name,extension:phone.extension}")
    enable(page)
    incoming(page)
    page.evaluate("""selector => {
      window.prepares=0;window.releaseReady=null;
      __voipStackEngine.prepareAudioCall=()=>{
        prepares++;return new Promise(resolve=>{window.releaseReady=resolve;});
      };
      history.pushState({},'','/?voip_answer=1'+(selector?'&'+selector:''));
      dispatchEvent(new CustomEvent('location-changed'));
    }""", selector)
    page.wait_for_function("prepares===1&&typeof releaseReady==='function'")
    assert page.evaluate("services") == []
    page.evaluate("releaseReady()")
    page.wait_for_function("services.filter(x=>x.service==='answer').length===1")
    answer = page.evaluate("services.find(x=>x.service==='answer').data")
    assert answer["device_id"] == "desk-device"
    assert answer["call_id"] == "incoming-A"
    assert answer["media_client_id"] == page.evaluate("__voipStackEngine.mediaClientId")
    page.evaluate("""async()=>{
      dispatchEvent(new CustomEvent('location-changed'));
      dispatchEvent(new PageTransitionEvent('pageshow'));
      push({state:'ringing',call_id:'incoming-A'});
      await new Promise(requestAnimationFrame);await new Promise(requestAnimationFrame);
    }""")
    assert page.evaluate("prepares") == 1
    assert page.evaluate("services.filter(x=>x.service==='answer').length") == 1
    assert page.evaluate("new URL(location.href).searchParams.has('voip_answer')") is False


def test_cold_answer_link_focuses_fresh_popup_over_stale_same_device_controller(popup_page, tmp_path):
    """Use HA20261028.5's unawaited showDialog-then-append host boundary."""
    import json

    page = popup_page
    page.goto("http://phone.test/?voip_answer=1&voip_endpoint=Desk&voip_call_id=cold-owner-A")
    page.evaluate(BOOTSTRAP)
    page.evaluate("""async () => {
      window.hostOrder=[];window.prepares=0;window.releaseReady=null;
      // Installed HA20261028.5 make-dialog-manager.ts calls showDialog without
      // awaiting its Promise, and synchronously appends the element afterward.
      // Capture phase replaces only this fixture's append-first HA boundary.
      root.addEventListener('show-dialog',async event=>{
        event.stopImmediatePropagation();
        const {dialogTag,dialogImport,dialogParams}=event.detail;await dialogImport();
        let dialog=root.shadowRoot.querySelector(dialogTag);
        if(!dialog){dialog=document.createElement(dialogTag);root.provideHass(dialog);}
        hostOrder.push({step:'showDialog',connected:dialog.isConnected});
        const pending=dialog.showDialog(dialogParams);
        if(dialog.parentNode!==root.shadowRoot)root.shadowRoot.append(dialog);
        hostOrder.push({step:'appended',connected:dialog.isConnected});
        Promise.resolve(pending).then(()=>hostOrder.push({step:'resolved',connected:dialog.isConnected}));
      },{capture:true});
      __voipStackEngine.prepareAudioCall=()=>{
        prepares++;return new Promise(resolve=>{window.releaseReady=resolve;});
      };
      await import('/voip-stack-card.js');
      const card=window.previousView=document.createElement('voip-stack-card');
      card.setConfig({mode:'sip_account',device_id:phone.device_id});
      root.shadowRoot.append(card);root.provideHass(card);
    }""")
    page.wait_for_function("previousView._accountSnapshot?.endpoint_id==='browser:desk'")
    # Establish the old view's controller through its ordinary presentation API.
    # Merely mounting an idle card no longer implicitly focuses an Answer URL.
    assert page.evaluate("previousView.focusPhoneView()")
    page.wait_for_function("previousView._accountSnapshot?.endpoint_id==='browser:desk'&&__voipStackEngine._accountControllers.get(previousView._accountRuntimeKey())===previousView")
    assert page.evaluate("prepares") == 0
    assert page.evaluate("services") == []
    page.evaluate("""() => {
      // The physical HA device ID is preserved when a legacy browser identity
      // migrates to its canonical SIP account. The old view retains its last
      // snapshot; only new native HA requests resolve the canonical identity.
      phone={...phone,kind:'sip_account',endpoint_type:'sip_account',ha_client_supported:true,
        endpoint_id:'Desk'};
      current={...current,endpoint_id:phone.endpoint_id,state:'ringing',direction:'incoming',
        role:'callee',owner: 'browser_phone',call_id:'cold-owner-A',generation:7,dial_id:3,
        caller:'Front door',can_answer:true,auto_answer:false};
      const saved={device_id:phone.device_id,endpoint_id:'browser:desk',enabled:true,
        binding_id:'browser-cold-migration-1234567890'};
      popupBindings[saved.binding_id]={...saved};
      localStorage.setItem('voip_stack_popup_phone',JSON.stringify(saved));
      __voipStackPopup.syncPreference(true);
    }""")
    page.wait_for_function("__voipStackPopup.binding?.endpoint_id==='Desk'&&!!__voipStackPopup._unsubscribe")
    # Native HA publishes the fresh canonical account on the existing device
    # subscription. The old view rejects its mismatched legacy endpoint itself.
    page.evaluate("push(current)")
    def witness():
        return page.evaluate("""()=>{
          const popup=__voipStackPopup,card=popup.dialog?._phone,engine=__voipStackEngine;
          return {url:location.href,hostOrder,prepares,services,binding:popup.binding,
            state:popup.state,dialogError:popup.dialog?._error?.textContent,
            streams:streams.map(s=>({active:s.active,request:s.request})),
            previous:{connected:previousView.isConnected,endpoint:previousView._getAccountEndpointId(),
              controller:engine._accountControllers.get(previousView._accountRuntimeKey())===previousView},
            popup:{open:popup.dialog?._dialog.open,connected:card?.isConnected,
              endpoint:card?._getAccountEndpointId(),call:card?._accountSnapshot?.call_id,
              controller:!!card&&engine._accountControllers.get(card._accountRuntimeKey())===card,
              consumed:card?._deepLinkAnswerConsumed,error:card?._errorMsg}};
        }""")

    try:
        page.wait_for_function("__voipStackPopup.binding?.endpoint_id==='Desk'&&__voipStackPopup.dialog?._dialog.open&&__voipStackPopup.dialog?._phone?._accountSnapshot?.endpoint_id==='Desk'")
    finally:
        (tmp_path / "cold-popup-mount-observed.json").write_text(json.dumps(witness(), indent=2) + "\n")
    (tmp_path / "cold-popup-before-ready.json").write_text(json.dumps(witness(), indent=2) + "\n")
    try:
        page.wait_for_function("prepares===1&&typeof releaseReady==='function'")
    finally:
        (tmp_path / "cold-popup-observed.json").write_text(json.dumps(witness(), indent=2) + "\n")
    assert page.evaluate("hostOrder") == [
        {"step": "showDialog", "connected": False},
        {"step": "appended", "connected": True},
        {"step": "resolved", "connected": True},
    ]
    assert page.evaluate("services") == []  # No backend Answer before audio READY.
    page.evaluate("releaseReady()")
    page.wait_for_function("services.filter(x=>x.service==='answer').length===1")
    answer = page.evaluate("services.find(x=>x.service==='answer').data")
    assert answer["device_id"] == "desk-device"
    assert answer["call_id"] == "cold-owner-A"
    assert answer["expected_generation"] == 7 and answer["dial_id"] == 3
    assert answer["media_client_id"] == page.evaluate("__voipStackEngine.mediaClientId")
    page.evaluate("""async()=>{
      dispatchEvent(new Event('location-changed'));dispatchEvent(new PageTransitionEvent('pageshow'));
      push({state:'ringing',call_id:'cold-owner-A'});
      await new Promise(requestAnimationFrame);await new Promise(requestAnimationFrame);
    }""")
    assert page.evaluate("prepares") == 1
    assert page.evaluate("services.filter(x=>x.service==='answer').length") == 1
    assert page.evaluate("new URL(location.href).searchParams.has('voip_answer')") is False
    page.evaluate("""async()=>{
      push({state:'idle',call_id:'cold-owner-A'});
      push({state:'ringing',call_id:'cold-owner-B',generation:8,dial_id:4});
      history.replaceState({},'','/?voip_answer=1&voip_endpoint=Desk&voip_call_id=cold-owner-A');
      dispatchEvent(new Event('location-changed'));
      await new Promise(requestAnimationFrame);await new Promise(requestAnimationFrame);
    }""")
    assert page.evaluate("prepares") == 1
    assert page.evaluate("services.filter(x=>x.service==='answer').length") == 1


def test_answer_link_rejects_wrong_scope_and_changed_call_during_permission(popup_page):
    page = popup_page
    enable(page)
    incoming(page)
    page.evaluate("""() => {
      window.prepares=0;window.allow=null;
      __voipStackEngine.prepareAudioCall=()=>{prepares++;return new Promise(resolve=>{window.allow=resolve;});};
      window.link=query=>{history.pushState({},'', '/?'+query);window.dispatchEvent(new CustomEvent('location-changed'));};
      link('voip_answer=1&voip_endpoint=browser%3Adesk&voip_call_id=old-call');
      link('voip_answer=1&voip_endpoint=another&voip_call_id=incoming-A');
      push({state:'ringing',call_id:'incoming-A'});
    }""")
    assert page.evaluate("prepares") == 0
    assert page.evaluate("services") == []
    page.evaluate("link('voip_answer=1&voip_endpoint=browser%3Adesk&voip_call_id=incoming-A')")
    page.wait_for_function("prepares===1 && !!allow")
    page.evaluate("push({state:'ringing',call_id:'incoming-B'});allow()")
    page.wait_for_timeout(80)
    assert page.evaluate("services") == []
    assert page.evaluate("__voipStackPopup.binding.endpoint_id") == "browser:desk"


@pytest.mark.parametrize("hidden_mode", ["popup", "dashboard"])
def test_video_hangup_bounds_follow_visible_runtime_controls(popup_page, hidden_mode):
    """Exercise the production builder and layout owner in a real native dialog."""
    page = popup_page
    page.set_viewport_size({"width": 1280, "height": 900})
    page.evaluate("""async () => {
      await import('/voip-stack-card.js');
      const {buildMainCardSkeleton}=await import('/voip-stack-card-view.js');
      const Card=customElements.get('voip-stack-card');
      const dialog=document.createElement('voip-stack-phone-dialog');
      root.shadowRoot.append(dialog);dialog._title.textContent='Test';
      // The static layout fixture has no phone/media lifecycle. Its template,
      // native dialog, CSS and measured layout methods are production code.
      const view=document.createElement('div');view.attachShadow({mode:'open'});
      view._attachEventHandlers=()=>{};view._observeLayout=()=>{};
      view._layoutPhoneActivity=Card.prototype._layoutPhoneActivity;
      view._measureLayout=Card.prototype._measureLayout;
      buildMainCardSkeleton.call(view,'layout-fixture');dialog._view.append(view);
      const e=view._els;e.card.classList.add('video-active');
      for(const item of [e.header,e.destRow,e.answerBtn,e.declineBtn,e.callBtn,
          e.placeholderBtn,e.settingsPanel,e.keypadPanel,e.voicemailPanel])item.hidden=true;
      for(const button of e.runtimeControls.querySelectorAll('button'))button.hidden=true;
      e.settingsBtn.hidden=false;e.keypadBtn.hidden=false;e.hangupBtn.hidden=false;
      e.hangupPeer.textContent='Waveshare P4 Touch';e.hangupDuration.textContent='00:25';
      e.videoCanvas.hidden=false;e.videoShade.hidden=false;
      dialog._dialog.showModal();
      const box=node=>{const b=node.getBoundingClientRect();
        return {left:b.left,right:b.right,top:b.top,bottom:b.bottom,width:b.width,height:b.height};};
      const textBoxes=node=>{const r=document.createRange();r.selectNodeContents(node);
        return [...r.getClientRects()].filter(b=>b.width>0&&b.height>0)
          .map(b=>({left:b.left,right:b.right,top:b.top,bottom:b.bottom}));};
      window.layoutFixture={view,e,dialog,measure:()=>view._measureLayout(),
        inspect:()=>({card:box(e.card),button:box(e.hangupBtn),controls:box(e.runtimeControls),
          paddingRight:parseFloat(getComputedStyle(e.hangupBtn.parentElement).paddingRight),
          copy:textBoxes(e.hangupPeer.parentElement),
          duration:textBoxes(e.hangupDuration)})};
    }""")

    def assert_readable(state):
        card, button = state["card"], state["button"]
        assert card["left"] > 100  # A hidden control's viewport origin is not card-relative.
        assert button["width"] >= 44 and button["height"] >= 44
        assert button["left"] >= card["left"] - 1
        assert button["right"] <= card["right"] + 1
        for key in ("copy", "duration"):
            assert state[key]
            for rect in state[key]:
                assert rect["left"] >= button["right"] - 1
                assert rect["right"] <= card["right"] + 1
                assert rect["top"] >= button["top"] - 1
                assert rect["bottom"] <= button["bottom"] + 1

    # A visible toolbar still needs its own space, including after it reappears.
    page.evaluate("layoutFixture.measure()")
    visible = page.evaluate("layoutFixture.inspect()")
    assert_readable(visible)
    assert visible["controls"]["width"] > 0 and visible["paddingRight"] > 0
    assert max(rect["right"] for rect in visible["duration"]) <= visible["controls"]["left"]

    page.evaluate("""mode=>{
      if(mode==='popup')layoutFixture.view.setAttribute('data-receive-popup','');
      else layoutFixture.e.card.classList.add('dashboard-inline-options');
      layoutFixture.measure();
    }""", hidden_mode)
    hidden = page.evaluate("layoutFixture.inspect()")
    assert hidden["controls"]["width"] == 0 and hidden["controls"]["height"] == 0
    assert_readable(hidden)
    assert hidden["paddingRight"] == 8

    page.evaluate("""()=>{
      layoutFixture.view.removeAttribute('data-receive-popup');
      layoutFixture.e.card.classList.remove('dashboard-inline-options');
      layoutFixture.measure();
    }""")
    restored = page.evaluate("layoutFixture.inspect()")
    assert_readable(restored)
    assert restored["paddingRight"] > 0
    assert max(rect["right"] for rect in restored["duration"]) <= restored["controls"]["left"]


@pytest.mark.parametrize(("language", "in_call"), [
    ("en", "In call"), ("it-IT", "In chiamata"), ("de-DE", "Im Gespräch"),
    ("pt-BR", "Em chamada"), ("cs-CZ", "Probíhá hovor"),
])
def test_active_call_labels_use_the_selected_locale_and_keep_peer_data(popup_page, language, in_call):
    page = popup_page
    enable(page)
    page.evaluate("""language => {
      hass={...hass,language};
      for(const element of root.consumers)element.hass=hass;
    }""", language)
    incoming(page)
    page.evaluate("push({state:'in_call',call_id:'incoming-A',caller:'Answer',peer_name:'Answer',media_owner:'other'})")
    assert page.evaluate("__voipStackPopup.dialog._phone._els.hangupState.textContent") == in_call
    assert page.evaluate("__voipStackPopup.dialog._phone._els.hangupPeer.textContent") == "Answer"


def test_popup_labels_follow_existing_italian_catalogue(popup_page):
    page = popup_page
    enable(page)
    page.evaluate("""() => {
      hass={...hass,language:'it-IT'};
      for(const element of root.consumers)element.hass=hass;
      settings.hass=hass;
    }""")
    assert page.get_by_role("heading", name="Popup chiamate").count() == 1
    assert page.get_by_role("button", name="Salva", exact=True).count() == 1
    assert page.get_by_label("Ricevi popup chiamate su questo dispositivo").count() == 1
    incoming(page)
    page.get_by_role("button", name="Minimizza chiamata").click()
    assert page.get_by_role("button", name="Riapri chiamata").count() == 1
    assert page.get_by_role("button", name="Riaggancia chiamata").count() == 1


def test_sip_popup_binding_is_server_declared_and_stable_without_media(popup_page):
    page = popup_page
    assert page.evaluate("bindingRequests") == []
    page.evaluate("phone={...phone,browser_client:false,kind:'sip_account',ha_client_supported:true}")
    enable(page)
    binding = page.evaluate("JSON.parse(localStorage.getItem('voip_stack_popup_phone'))")
    assert binding["binding_id"].startswith("browser-")
    assert page.evaluate("popupBindings[__voipStackPopup.binding.binding_id].enabled") is True
    writes = page.evaluate("bindingRequests.filter(r=>r.type==='voip_stack/set_ha_popup_binding').length")
    page.evaluate("hass.connection.dispatchEvent(new Event('ready'))")
    page.wait_for_function("__voipStackPopup._bindingServerSynced!==null")
    assert page.evaluate("__voipStackPopup.binding.binding_id") == binding["binding_id"]
    assert page.evaluate("bindingRequests.filter(r=>r.type==='voip_stack/set_ha_popup_binding').length") == writes
    assert page.evaluate("mics") == 0


def test_legacy_disabled_preference_never_inherits_server_optin(popup_page):
    page = popup_page
    page.evaluate("""() => {
      localStorage.setItem('voip_stack_popup_phone',JSON.stringify({device_id:phone.device_id,
        endpoint_id:phone.endpoint_id,enabled:false}));
      __voipStackPopup.syncPreference(true);
    }""")
    page.wait_for_function("__voipStackPopup._bindingServerSynced!==null")
    assert page.evaluate("__voipStackPopup.binding.enabled") is False
    assert page.evaluate("popupBindings[__voipStackPopup.binding.binding_id].enabled") is False
    assert page.evaluate("!__voipStackPopup._unsubscribe && mics===0")


def test_server_popup_optout_is_respected_on_reconnect(popup_page):
    page = popup_page
    enable(page)
    page.evaluate("""() => {
      popupBindings[__voipStackPopup.binding.binding_id].enabled=false;
      hass.connection.dispatchEvent(new Event('ready'));
    }""")
    page.wait_for_function("__voipStackPopup.binding.enabled===false")
    assert page.evaluate("!__voipStackPopup._unsubscribe")
    assert page.evaluate("popupBindings[__voipStackPopup.binding.binding_id].enabled") is False


def test_explicit_popup_optin_can_reenable_server_optout(popup_page):
    page = popup_page
    enable(page)
    binding_id = page.evaluate("__voipStackPopup.binding.binding_id")
    page.evaluate("""() => {
      popupBindings[__voipStackPopup.binding.binding_id].enabled=false;
      hass.connection.dispatchEvent(new Event('ready'));
    }""")
    page.wait_for_function("__voipStackPopup.binding.enabled===false&&!__voipStackPopup._unsubscribe")
    page.wait_for_function("!settings._enabled.checked")
    page.get_by_label("Receive call popups on this device").check()
    page.get_by_role("button", name="Save", exact=True).click()
    page.wait_for_function("__voipStackPopup.binding.enabled&&!!__voipStackPopup._unsubscribe")
    assert page.evaluate("__voipStackPopup.binding.binding_id") == binding_id
    assert page.evaluate("popupBindings[__voipStackPopup.binding.binding_id].enabled") is True
    assert page.evaluate("streams.filter(s=>s.active&&s.request.type==='voip_stack/subscribe_account_state').length") == 1
    assert page.evaluate("mics") == 0


def test_sip_call_is_shared_observation_without_browser_capture(popup_page):
    page = popup_page
    page.evaluate("""async () => {
      phone={...phone,browser_client:false,kind:'sip_account',ha_client_supported:true};
      await import('/voip-stack-card.js');
      const card=window.observerCard=document.createElement('voip-stack-card');
      card.setConfig({mode:'sip_account',device_id:phone.device_id});card.hass=hass;
      root.shadowRoot.append(card);
    }""")
    page.wait_for_function("observerCard._accountSnapshot?.endpoint_id===phone.endpoint_id")
    page.evaluate("push({state:'in_call',direction:'outgoing',call_id:'native-call',can_attach_media:false,media_is_local:false,media_owner:'other'})")
    page.wait_for_function("observerCard._accountSnapshot?.call_id==='native-call'")
    assert page.evaluate("mics===0 && !__voipStackEngine.active")
    assert page.get_by_role("button", name="Hang up call", exact=True).is_visible()


def test_revoked_account_stream_clears_open_popup_and_card_without_hangup(popup_page):
    page = popup_page
    enable(page)
    page.evaluate("""async () => {
      await import('/voip-stack-card.js');
      window.observedCard = document.createElement('voip-stack-card');
      observedCard.setConfig({mode:'sip_account', device_id:phone.device_id});
      observedCard.hass = hass;
      root.shadowRoot.append(observedCard);
    }""")
    incoming(page, "private-call")
    page.wait_for_function("observedCard._accountSnapshot?.call_id === 'private-call'")
    page.evaluate("""() => {
      for (const stream of streams) {
        if (stream.active && stream.request.type === 'voip_stack/subscribe_account_state') {
          stream.callback({kind:'closed', reason:'permissions_revoked',
            endpoint_id:phone.endpoint_id, device_id:phone.device_id});
        }
      }
    }""")
    page.wait_for_function("!__voipStackPopup.dialog._dialog.open")
    assert page.evaluate("__voipStackPopup.dialog._phone") is None
    assert page.evaluate("__voipStackPopup.state.state") == "unavailable"
    assert page.evaluate("__voipStackPopup.state.caller || ''") == ""
    assert page.evaluate("observedCard._accountSnapshot?.caller || ''") == ""
    assert page.evaluate("observedCard._accountSnapshot?.call_id || ''") == ""
    assert page.evaluate("services") == []
    assert page.evaluate("mics") == 0
    assert page.evaluate("streams.filter(s=>s.active && s.request.type==='voip_stack/subscribe_account_state').length") == 0


def test_video_handset_and_each_runtime_icon_keep_independent_native_hit_targets(popup_page):
    page = popup_page
    page.set_viewport_size({"width": 1100, "height": 850})
    page.evaluate("""async()=>{
      await import('/voip-stack-card.js');
      const {buildMainCardSkeleton}=await import('/voip-stack-card-view.js');
      const Card=customElements.get('voip-stack-card');
      const dialog=document.createElement('voip-stack-phone-dialog');root.shadowRoot.append(dialog);
      const view=document.createElement('div');view.attachShadow({mode:'open'});
      const hits=[];window.controlHits=hits;
      view._hangup=()=>hits.push('hangup');view._parkCall=()=>hits.push('park');
      view._toggleKeypad=()=>hits.push('keypad');view._toggleSettings=()=>hits.push('settings');
      view._sessionCallId=()=>'owned-call';view._getAccountEndpointId=()=>'Desk @ East';
      __voipStackEngine.setMicrophoneMuted=()=>hits.push('microphone');
      view._attachEventHandlers=()=>Card.prototype._attachEventHandlers.call(view);
      view._observeLayout=()=>{};view._layoutPhoneActivity=Card.prototype._layoutPhoneActivity;
      view._measureLayout=Card.prototype._measureLayout;
      buildMainCardSkeleton.call(view,'independent-hits');dialog._view.append(view);
      const e=view._els;e.card.classList.add('video-active');
      for(const item of [e.header,e.destRow,e.answerBtn,e.declineBtn,e.callBtn,e.placeholderBtn,
          e.settingsPanel,e.keypadPanel,e.voicemailPanel])item.hidden=true;
      for(const button of e.runtimeControls.querySelectorAll('button'))button.hidden=true;
      for(const button of [e.parkBtn,e.keypadBtn,e.settingsBtn,e.microphoneBtn,e.hangupBtn])button.hidden=false;
      e.videoCanvas.hidden=false;e.videoCanvas.width=160;e.videoCanvas.height=90;
      e.hangupPeer.textContent='Sala, Nord';e.hangupDuration.textContent='00:45';
      dialog._dialog.showModal();view._measureLayout();
      const point=node=>{const r=node.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2,width:r.width,height:r.height};};
      window.hitTargets=()=>Object.fromEntries(['hangupBtn','parkBtn','keypadBtn','settingsBtn','microphoneBtn','hangupPeer']
        .map(key=>[key,point(e[key])]));
      window.videoLayout=()=>({fit:getComputedStyle(e.videoCanvas).objectFit,
        position:getComputedStyle(e.videoCanvas).objectPosition});
    }""")
    points = page.evaluate("hitTargets()")
    assert points["hangupBtn"]["width"] >= 44 and points["hangupBtn"]["height"] >= 44
    for key in ("hangupBtn", "parkBtn", "keypadBtn", "settingsBtn", "microphoneBtn", "hangupPeer"):
        page.mouse.click(points[key]["x"], points[key]["y"])
    assert page.evaluate("controlHits") == ["hangup", "park", "keypad", "settings", "microphone"]
    assert page.evaluate("videoLayout()") == {"fit": "contain", "position": "50% 50%"}


def test_audio_and_video_call_controls_keep_receive_intent_and_camera_privacy_separate(popup_page, tmp_path, request):
    import json

    page = popup_page
    peer = setup_camera_sender(page, request)
    page.evaluate("""async()=>{
      await import('/voip-stack-card.js');
      const {buildMainCardSkeleton}=await import('/voip-stack-card-view.js');
      const Card=customElements.get('voip-stack-card');
      const view=window.intentView=document.createElement('div');view.attachShadow({mode:'open'});
      view._observeLayout=()=>{};view._attachEventHandlers=()=>Card.prototype._attachEventHandlers.call(view);
      window.intentControls=[];view._startCall=(destination='',options={})=>intentControls.push({destination,options});
      buildMainCardSkeleton.call(view,'single-call-camera-intent');
      view._els.callBtn.click();
      phone={...phone,endpoint_id:'Desk'};current={...current,endpoint_id:'Desk',can_control:true};
      const card=window.intentCard=new Card();
      card.setConfig({mode:'sip_account',device_id:'desk-device'});
      root.shadowRoot.append(card);root.provideHass(card);
      window.intentRequests=[];window.intentScopes=[];
      const engine=__voipStackEngine;
      window.intentOriginalRequest=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type!=='call_service'||request.service!=='call')return intentOriginalRequest(request);
        const intent=request.service_data;
        intentRequests.push({receive:intent.receive_video,send:intent.send_video});
        intentScopes.push({peer:intent.destination,device_id:intent.device_id,endpoint_id:engine._mediaIntent?.endpointId,
          negotiation_fields:['codec','video_codec','sip_video_codec','payload_type','sdp'].filter(key=>key in intent)});
        return new Promise(resolve=>{window.finishIntentCall=resolve;});
      };
    }""")
    page.wait_for_function("intentCard._accountSnapshot?.endpoint_id==='Desk'")
    # Keep all eight input/payload combinations, but prove acquisition through
    # each call's authorized sender instead of counting permission preflights.
    variants = [
        ({"receiveVideo": False, "sendVideo": False}, True, True, False, False),
        ({"receiveVideo": True}, False, True, False, True),
        ({"receiveVideo": True}, True, True, True, True),
        ({"receiveVideo": False, "sendVideo": True}, True, False, True, False),
        ({}, True, True, True, True),
        ({"receiveVideo": True}, True, False, False, True),
        ({}, True, False, False, True),
        ({}, False, True, False, True),
    ]
    for index, (options, camera_enabled, preference, send, receive) in enumerate(variants):
        call_id = f"camera-intent-{index}"
        generation = 100 + index
        before = page.evaluate("cameraRequests")
        page.evaluate("""value=>{
          __voipStackEngine.setCameraSendPreference(value.preference);
          push({state:'idle',call_id:'',generation:value.generation,direction:'outgoing',
            capabilities:['audio','video'],send_video:value.preference,video_camera_send_enabled:value.cameraEnabled,
            can_attach_media:false,media_owner:'other',media_prepared:false,video_active:false});
          window.intentCall=intentCard._startAccountCall({},intentCard._callOperationId,'Peer with video',value.options);
        }""", {"generation": generation, "cameraEnabled": camera_enabled,
                  "preference": preference, "options": options})
        page.wait_for_function("count=>intentRequests.length===count", arg=index + 1)
        assert page.evaluate("cameraRequests") == before
        publish_camera_media(page, peer, call_id, generation, send=send, receive=receive)
        page.evaluate("""async()=>{
          push({state:'in_call',media_prepared:false});finishIntentCall({response:current});await intentCall;
        }""")
        assert page.evaluate("cameraRequests") == before + int(send)
        assert page.evaluate("current.send_video") is preference
        retire_camera_media(page, peer, call_id)
    observed = page.evaluate("""async()=>{
      const view=intentView,card=intentCard,engine=__voipStackEngine;
      const result={controls:intentControls,requests:intentRequests,scopes:intentScopes,cameraRequests,
        captureFacts:cameraCaptureFacts,audioPreparations,
        callLabel:view._els.callBtn.getAttribute('aria-label'),
        callCount:view.shadowRoot.querySelectorAll('button[aria-label="Call"]').length,
        removedVideoControl:!view._els.videoCallBtn&&!view.shadowRoot.querySelector('button[aria-label="Video call"]')};
      hass.connection.sendMessagePromise=intentOriginalRequest;
      view.remove();card.remove();await engine.close('single-call-intent-test-complete');
      cameraHarness.restore();const original=cameraHarness.original;
      result.cleanup={methods_restored:hass.connection.sendMessagePromise===original.request&&
        engine.prepareAudioCall===original.prepareAudioCall&&engine.resumeSession===original.resumeSession&&
        engine.prepareVideoCameraPermission===original.prepareVideoCameraPermission&&
        navigator.mediaDevices.getUserMedia===original.capture&&WebSocket===original.WebSocket&&
        WebSocket.prototype.send===original.send&&AudioContext===original.AudioContext,
        audio_context:!!engine._audioSession.audioContext,ws:!!engine._ws,
        pending:engine.mediaCleanupPending,view_connected:view.isConnected,card_connected:card.isConnected};
      return result;
    }""")
    (tmp_path / "single-call-camera-intent.json").write_text(json.dumps(observed, indent=2))
    assert observed["controls"] == [{"destination": "", "options": {}}]
    assert observed["requests"] == [
        {"receive": False, "send": False}, {"receive": True, "send": False},
        {"receive": True, "send": True}, {"receive": False, "send": True},
        {"receive": True, "send": True}, {"receive": True, "send": False},
        {"receive": True, "send": False}, {"receive": True, "send": False},
    ]
    assert observed["scopes"] == [{"peer": "Peer with video", "device_id": "desk-device",
        "endpoint_id": "Desk", "negotiation_fields": []}] * 8
    assert observed["cameraRequests"] == 3
    assert observed["captureFacts"] == [
        {"call_id": f"camera-intent-{index}", "generation": 100 + index,
         "audio_ready": True, "audio_running": True, "authorized": True, "can_send": True}
        for index in (2, 3, 4)
    ]
    assert observed["audioPreparations"] == 8
    assert observed["callLabel"] == "Call" and observed["callCount"] == 1 and observed["removedVideoControl"]
    assert observed["cleanup"] == {"methods_restored": True, "audio_context": False,
        "ws": False, "pending": False, "view_connected": False, "card_connected": False}
    assert page.evaluate("mics===0&&contexts===8&&cameraAudioContexts.every(context=>context.state==='closed')")


@pytest.mark.parametrize("late_result", ["accepted", "failure", "reused-generation", "legacy-generation"])
def test_dashboard_hangup_interrupts_deferred_originate_without_reclaiming_next_call(popup_page, tmp_path, late_result):
    """Real dashboard/card/engine; only the HA transport and audio boundary are controlled."""
    import json

    page = popup_page
    page.evaluate("""async()=>{
      phone={...phone,kind:'sip_account',state:'idle',available:true,availability:'available',calls:[]};
      window.peer={endpoint_id:'peer',device_id:'peer-device',name:'Peer',extension:'104',kind:'esphome',
        state:'idle',availability:'available',calls:[],capabilities:['audio']};
      current={...current,can_control:true,can_attach_media:false};
      window.pendingStarts=[];window.hangups=[];window.audioAttaches=[];window.replacementTerminated=false;
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='voip_stack/resolve_device')return phone;
        if(request.type==='call_service'&&request.service==='call')return new Promise((resolve,reject)=>pendingStarts.push({request,resolve,reject}));
        return send(request);
      };
      const service=hass.callService;
      hass.callService=async(domain,action,data)=>{
        await service(domain,action,data);
        if(action==='hangup'){
          hangups.push(data);
          if(hangups.length===1)return new Promise(resolve=>window.finishHangup=resolve);
          if(data.expected_generation && data.expected_generation!==current.generation)throw Error('Stale generation');
          if(current.call_id===data.call_id)replacementTerminated=true;
        }
      };
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(callback,request)=>{
        if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
        const item={callback,request,active:true};streams.push(item);
        queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[phone,peer]}));return()=>{item.active=false};
      };
      window.publish=(callId,state='calling',generation=7)=>{
        const calls=callId?[{id:callId,generation,state:state==='in_call'?'confirmed':'early',direction:'outgoing',peer_name:'Peer'}]:[];
        phone={...phone,state:callId?state:'idle',calls};
        push({call_id:callId,state:callId?state:'idle',generation,direction:'outgoing',can_attach_media:false});
        for(const item of streams)if(item.active&&item.request.type==='voip_stack/subscribe_phone_states')
          item.callback({kind:'snapshot',revision:current.revision,phones:[phone,peer]});
      };
      await import('/voip-stack-card.js');await import('/voip-stack-dashboard-card.js');
      window.dashboard=document.createElement('voip-stack-dashboard-card');dashboard.setConfig({device_id:phone.device_id});
      document.body.append(dashboard);root.provideHass(dashboard);window.engine=__voipStackEngine;
      window.originateCompletions=[];
      const originate=engine.originatePhone;let command=0;
      engine.originatePhone=function(...args){
        const occurrence=command++;
        return originate.apply(this,args).finally(()=>originateCompletions.push(occurrence));
      };
      engine.prepareAudioCall=async()=>{};
      engine._setupAudio=async()=>{audioAttaches.push(engine.callId)};
    }""")
    page.wait_for_function("dashboard._phoneView?._accountSnapshot?.endpoint_id===phone.endpoint_id")
    tile = page.locator(".tile[data-key='endpoint:peer'] .tile-main")
    tile.click()
    page.wait_for_function("pendingStarts.length===1")
    page.evaluate("publish('call-A')")
    # Preserve the original disabled terminal control before the assertion.
    (tmp_path / "pending-originate.json").write_text(json.dumps(page.evaluate("({pending:dashboard._pending,disabled:dashboard._els.hangup.disabled,starts:pendingStarts.length,call:current.call_id})"), indent=2))
    assert page.evaluate("dashboard._els.hangup.disabled") is False
    page.evaluate("dashboard._ownerCommand('hangup',{id:'another-call',generation:7})")
    assert page.evaluate("hangups.length") == 0
    page.evaluate("dashboard._els.hangup.click();dashboard._els.hangup.click()")
    page.wait_for_function("hangups.length===1")
    assert page.evaluate("hangups[0].call_id") == "call-A"
    page.evaluate("publish('');finishHangup()")
    page.wait_for_function("!dashboard._pending")
    tile.click()
    page.wait_for_function("pendingStarts.length===2")
    assert page.evaluate("pendingStarts[0].request.service_data.request_id !== pendingStarts[1].request.service_data.request_id")
    assert page.evaluate("pendingStarts[1].request.service_data.request_id.split(':')[0]") == "2"
    replacement_id = "call-A" if late_result == "reused-generation" else "call-B"
    page.evaluate("""identity=>{
      publish(identity,'calling',8);pendingStarts[1].resolve({response:{...current,state:'calling',can_attach_media:false}});
    }""", replacement_id)
    page.wait_for_function("""identity=>{
      const snapshot=engine.accountStateFor({endpoint_id:phone.endpoint_id});
      return snapshot?.call_id===identity&&snapshot.generation===8&&
        dashboard._phoneView?._accountSnapshot?.call_id===identity&&originateCompletions.includes(1);
    }""", arg=replacement_id)
    assert page.evaluate("engine.localMediaCallIdFor(phone.endpoint_id)") == ""
    page.evaluate("""lateResult=>{
      if(lateResult==='failure')pendingStarts[0].reject(Error('Old originate failed'));
      else {
        const old={...current,call_id:'call-A',generation:7,state:'in_call',can_attach_media:true};
        if(lateResult==='legacy-generation')delete old.generation;
        pendingStarts[0].resolve({response:old});
      }
      // A cleanup request for old A may complete after B owns the phone.
      if(window.finishHangup)finishHangup();
    }""", late_result)
    page.wait_for_function("engine._phoneCommands.pendingCount===0&&originateCompletions.length===2")
    assert page.evaluate("engine.accountStateFor({endpoint_id:phone.endpoint_id}).call_id") == replacement_id
    assert page.evaluate("dashboard._phoneView._accountSnapshot.call_id") == replacement_id
    assert page.evaluate("engine.localMediaCallIdFor(phone.endpoint_id)") == ""
    assert page.evaluate("current.generation") == 8
    assert page.evaluate("replacementTerminated") is False
    if late_result != "failure":
        assert page.evaluate("hangups.at(-1).expected_generation ?? null") == (None if late_result == "legacy-generation" else 7)
    assert page.evaluate("hangups.every(data=>data.call_id==='call-A')")
    assert page.evaluate("audioAttaches.length") == 0
    assert page.evaluate("dashboard._error") == ""
    assert page.evaluate("pendingStarts.length") == 2
    # A detached/reconnected view does not abort an otherwise valid call.
    page.evaluate("dashboard.remove();document.body.append(dashboard)")
    assert page.evaluate("engine.accountStateFor({endpoint_id:phone.endpoint_id}).call_id") == replacement_id
    page.wait_for_function("identity=>dashboard._phoneView?._accountSnapshot?.call_id===identity", arg=replacement_id)
    assert page.evaluate("engine.localMediaCallIdFor(phone.endpoint_id)") == ""


@pytest.mark.parametrize("replacement", ["call", "account", "generation", "idle"])
def test_card_park_binds_visible_call_and_ignores_a_late_failure_on_replacement(popup_page, tmp_path, replacement):
    import json

    page = popup_page
    page.evaluate("""async()=>{
      current={...current,state:'in_call',call_id:'park-A',generation:7,can_control:true,
        can_attach_media:false,parking:{enabled:true}};
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='voip_stack/resolve_device')return phone;
        if(request.type==='call_service'&&request.service==='park'){
          window.parkRequest=request;return new Promise((resolve,reject)=>{window.finishPark=resolve;window.rejectPark=reject});
        }
        return send(request);
      };
      await import('/voip-stack-card.js');window.card=document.createElement('voip-stack-card');
      card.setConfig({mode:'sip_account',device_id:phone.device_id});document.body.append(card);root.provideHass(card);
    }""")
    page.wait_for_function("card._accountSnapshot?.call_id==='park-A'")
    page.get_by_role("button", name="Park call", exact=True).click()
    page.wait_for_function("!!window.parkRequest")
    payload = page.evaluate("parkRequest.service_data")
    (tmp_path / "park-payload.json").write_text(json.dumps(payload, indent=2))
    assert payload == {"device_id": "desk-device", "call_id": "park-A", "expected_generation": 7}
    page.evaluate("""replacement=>{
      if(replacement==='account')card.setConfig({mode:'sip_account',device_id:'another-device'});
      else push(replacement==='idle'?{state:'idle'}:replacement==='generation'?{generation:8}:{call_id:'park-B',generation:8});
      rejectPark(Error('The old park failed'));
    }""", replacement)
    page.wait_for_function("!card._parkingBusy")
    assert page.evaluate("card._errorMsg") == ""
    if replacement not in ("account", "idle"):
        page.evaluate("push({can_control:false})")
        assert page.get_by_role("button", name="Park call", exact=True).is_disabled()
        page.evaluate("window.parkRequest=null;card._parkCall()")
        assert page.evaluate("window.parkRequest") is None


@pytest.mark.parametrize("generation", [None, 9])
def test_mirror_park_uses_known_wire_identity_and_only_supplied_generation(popup_page, generation):
    page = popup_page
    page.evaluate("""async()=>{
      await import('/voip-stack-card.js');window.card=document.createElement('voip-stack-card');
      card.setConfig({mode:'esp_mirror',device_id:phone.device_id});document.body.append(card);root.provideHass(card);
    }""")
    page.wait_for_function("!!card._els")
    page.evaluate("""()=>{
      card._voipStateEntityId='sensor.mirror';hass.states['sensor.mirror']={state:'in_call'};
      card._availableDevices=[{device_id:phone.device_id,parking:{enabled:true}},
        {device_id:'another-device',parking:{enabled:true}}];
      window.mirrorPark=[];
      const request=hass.callWS;
      hass.callWS=async message=>{
        if(message.type==='call_service'&&message.service==='park'){
          mirrorPark.push(message);return {response:{slot:'701'}};
        }
        return request(message);
      };
      window.publishMirror=(revision,phones)=>{
        for(const stream of streams){
          if(stream.active&&stream.request.type==='voip_stack/subscribe_phone_states')
            stream.callback({kind:'snapshot',revision,phones});
        }
      };
    }""")
    page.evaluate("card._parkCall()")
    assert page.evaluate("mirrorPark") == []
    page.evaluate("""generation=>card._onMirroredBridgeStateEvent({data:{device_id:phone.device_id,
      state:'in_call',call_id:'known-wire-call',...(generation===null?{}:{generation})}})""", generation)
    page.evaluate("card._parkCall()")
    assert page.evaluate("mirrorPark") == [], "An unordered bus event cannot authorize a Call control"
    page.evaluate("""generation=>publishMirror(2,[{
      endpoint_id:'esp:desk',device_id:phone.device_id,calls:[{id:'known-wire-call',state:'confirmed',
        ...(generation===null?{}:{generation})}]
    }])""", generation)
    page.evaluate("card._parkCall()")
    expected = {"device_id": "desk-device", "call_id": "known-wire-call"}
    if generation is not None:
        expected["expected_generation"] = generation
    assert page.evaluate("mirrorPark.at(-1).service_data") == expected

    page.evaluate("""()=>{
      card.setConfig({mode:'esp_mirror',device_id:'another-device'});
      card._voipStateEntityId='sensor.mirror';card._render();
    }""")
    assert page.evaluate("card._mirroredCallId") == ""
    assert page.evaluate("card._mirroredCallGeneration") == 0
    assert page.evaluate("card._mirroredConnectedPeer") == ""
    assert page.evaluate("card._els.parkBtn.disabled") is True
    before = page.evaluate("mirrorPark.length")
    page.evaluate("card._parkCall()")
    assert page.evaluate("mirrorPark.length") == before
    page.evaluate("""()=>{
      card._onMirroredBridgeStateEvent({data:{device_id:'another-device',state:'in_call',
        call_id:'new-device-wire-call',generation:10}});card._render();
    }""")
    assert page.evaluate("card._els.parkBtn.disabled") is True
    page.evaluate("""()=>publishMirror(3,[{
      endpoint_id:'esp:another',device_id:'another-device',calls:[{
        id:'new-device-wire-call',state:'confirmed',generation:10}]
    }])""")
    assert page.evaluate("card._els.parkBtn.disabled") is False
    page.evaluate("card._parkCall()")
    assert page.evaluate("mirrorPark.at(-1).service_data") == {
        "device_id": "another-device", "call_id": "new-device-wire-call", "expected_generation": 10}
    page.evaluate("""()=>{
      card._onMirroredBridgeStateEvent({data:{device_id:'another-device',state:'cancelled',
        call_id:'old-device-wire-call',generation:9}});
      publishMirror(2,[{endpoint_id:'esp:another',device_id:'another-device',calls:[]}]);
    }""")
    assert page.evaluate("card._sessionCallId()") == "new-device-wire-call"
    assert page.evaluate("card._sessionCallGeneration()") == 10


@pytest.mark.parametrize("calls", [
    [{"id": "established-before-mount", "generation": 12, "state": "confirmed", "held": False}],
    [{"id": "held-before-mount", "generation": 14, "state": "confirmed", "held": True}],
    [{"id": "one", "generation": 12, "state": "confirmed", "held": False},
     {"id": "two", "generation": 13, "state": "confirmed", "held": False}],
])
def test_midcall_mirror_mount_uses_the_existing_native_phone_snapshot(popup_page, calls):
    page = popup_page
    page.evaluate("""async calls=>{
      const state=calls.every(call=>call.held)?'held':'in_call';
      phone={...phone,browser_client:false,ha_client_supported:false,kind:'esphome',state,
        availability:'available',calls,parking:{enabled:true},entities:{voip_state:'sensor.mirror'}};
      hass.states['sensor.mirror']={state};
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='voip_stack/resolve_device')return {device:phone};
        return send(request);
      };
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(callback,request)=>{
        if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
        const item={callback,request,active:true};streams.push(item);
        queueMicrotask(()=>callback({kind:'snapshot',revision:15,phones:[phone]}));return()=>{item.active=false};
      };
      await import('/voip-stack-card.js');window.engine=__voipStackEngine;engine.configure(hass);
      window.releaseMonitor=engine.subscribePhoneStates(()=>{});
      while(!engine.phoneStateFor('',phone.device_id))await new Promise(resolve=>setTimeout(resolve,1));
      window.card=document.createElement('voip-stack-card');card.setConfig({mode:'esp_mirror',device_id:phone.device_id});
      document.body.append(card);root.provideHass(card);
      window.parkPayloads=[];const rpc=hass.callWS;
      hass.callWS=async request=>{
        if(request.type==='call_service'&&request.service==='park'){parkPayloads.push(request.service_data);return {response:{slot:'701'}};}
        return rpc(request);
      };
    }""", calls)
    page.wait_for_function("card._voipStateEntityId==='sensor.mirror' && !!card._els")
    page.wait_for_function("card._availableDevices.some(device=>device.parking?.enabled)")
    assert page.evaluate("engine.phoneStateFor('',phone.device_id).calls") == calls
    park = page.get_by_role("button", name="Park call", exact=True)
    if len(calls) == 1 and calls[0]["held"]:
        assert page.evaluate("card._sessionCallId()") == "held-before-mount"
        assert page.evaluate("card._mirroredCallGeneration") == 14
        assert park.is_hidden()
        page.evaluate("card._parkCall()")
        assert page.evaluate("parkPayloads") == []
    elif len(calls) == 1:
        assert park.is_enabled()
        park.click()
        assert page.evaluate("parkPayloads") == [{"device_id": "desk-device",
            "call_id": "established-before-mount", "expected_generation": 12}]
    else:
        assert park.is_disabled()
        page.evaluate("card._parkCall()")
        assert page.evaluate("parkPayloads") == []
    # No sip_bridge_state event is replayed or synthesized in this bootstrap.


@pytest.mark.parametrize("surface", ["card", "popup", "dashboard"])
def test_transcript_list_detail_and_last_delete_preserve_phone(popup_page, surface):
    from playwright.sync_api import expect

    page = popup_page
    setup_mailbox(page)
    page.evaluate("""() => {
      window.fullText = 'Delivery <script>literal text</script> ' + 'at the door. '.repeat(24);
      savedMessages.push({id:'text',caller:'Courier',read:false,created_at:2,
        transcription:{status:'complete',text:fullText.slice(0,120)}});
      window.messageActions=[];
      window.counts=()=>({enabled:true,available:true,total:savedMessages.length,
        new:savedMessages.filter(m=>!m.read).length,old:savedMessages.filter(m=>m.read).length});
      const original=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='voip_stack/voicemail/list')
          return {total:savedMessages.length,messages:savedMessages.map(m=>({...m}))};
        if(request.type==='voip_stack/voicemail/message'){
          messageActions.push([request.message_id,request.action]);
          if(request.action==='read') savedMessages.find(m=>m.id===request.message_id).read=true;
          else savedMessages=savedMessages.filter(m=>m.id!==request.message_id);
          push({voicemail:counts()});
          return {...counts(),text:request.include_text ? fullText : undefined};
        }
        return original(request);
      };
      push({voicemail:counts()});
    }""")
    if surface == "popup":
        enable(page)
        incoming(page, "unrelated-call")
        host = page.locator("voip-stack-phone-dialog")
        host.get_by_role("button", name="Voicemail", exact=True).click()
    elif surface == "dashboard":
        host = mount_mailbox_dashboard(page)
        host.get_by_role("button", name="Voicemail", exact=True).click()
    else:
        host = page.locator("voip-stack-card")
    preview = host.get_by_role("button", name="Read transcript: Courier,")
    expect(preview).to_be_visible()
    expect(host.get_by_role("button", name="Listen: Fixture,")).to_be_visible()
    expect(host.locator(".mailbox-list summary")).to_have_count(0)
    expect(host.locator(".destination-row")).to_be_hidden()
    expect(host.locator(".button-container")).to_be_hidden()
    expect(host.get_by_role("button", name="Listen: Courier,")).to_be_visible()
    preview.click()
    expect(host.get_by_text(page.evaluate("fullText"), exact=True)).to_be_visible()
    reader = host.get_by_role("article")
    expect(reader.get_by_role("heading", name="Courier")).to_be_visible()
    expect(host.locator(".button-container")).to_be_hidden()
    expect(host.locator(".destination-row")).to_be_hidden()
    expect(host.locator(".runtime-controls")).to_be_hidden()
    if surface == "dashboard":
        expect(host.locator(".dashboard-header")).to_be_hidden()
    if surface == "popup":
        expect(host.get_by_role("button", name="Answer", exact=True)).to_be_hidden()
    host.get_by_role("button", name="Return", exact=True).click()
    expect(preview).to_be_focused()
    if surface == "dashboard":
        expect(host.locator(".dashboard-header")).to_be_hidden()
    if surface == "popup":
        expect(host.get_by_role("button", name="Answer", exact=True)).to_be_hidden()
    page.evaluate("""()=>{savedMessages=savedMessages.filter(m=>m.id==='text');push({voicemail:counts()});}""")
    expect(host.get_by_role("button", name="Listen: Fixture,")).to_have_count(0)
    preview.click()
    host.get_by_role("button", name="Delete", exact=True).click()
    expect(preview).to_have_count(0)
    expect(host.get_by_role("button", name="Voicemail", exact=True)).to_be_hidden()
    assert page.evaluate("messageActions") == [["text", "read"], ["text", "read"], ["text", "delete"]]
    assert page.evaluate("originations") == []
    assert page.evaluate("services.some(s=>s.service==='hangup')") is False
    if surface == "popup":
        assert page.evaluate("current.call_id") == "unrelated-call"


def test_completed_transcript_refreshes_open_mailbox_without_count_change(popup_page):
    from playwright.sync_api import expect

    page = popup_page
    setup_mailbox(page)
    page.evaluate("""()=>{
      savedMessages[0].transcription={status:'complete',text:'Delivery arrived'};
      push({voicemail:{...current.voicemail,revision:'transcript-committed'}});
    }""")
    expect(page.get_by_role("button", name="Read transcript: Fixture,")).to_be_visible()
    assert page.evaluate("mailboxCard._accountSnapshot.voicemail.new") == 1


def test_transcript_read_after_remount_cannot_hold_controls_or_reveal_stale_text(popup_page):
    page = popup_page
    setup_mailbox(page)
    page.evaluate("""() => {
      const first=mailboxCard._mailboxMessages[0];
      const original=hass.callWS;
      hass.callWS=request=>request.type==="voip_stack/voicemail/message"
        ? new Promise(resolve=>window.releaseRead=resolve) : original(request);
      window.pending=mailboxCard._mailboxAction({...first,
        transcription:{status:"complete",text:"old preview"}},"read");
      mailboxCard.remove();
      root.shadowRoot.append(mailboxCard);
      releaseRead({total:1,text:"stale private text"});
    }""")
    page.evaluate("pending")
    assert page.evaluate("mailboxCard._mailboxBusy") is False
    assert page.evaluate("mailboxCard._mailboxOperation") is None
    assert page.evaluate("mailboxCard._mailboxDetail") is None
    assert "stale private text" not in page.evaluate("mailboxCard.shadowRoot.textContent")


@pytest.mark.parametrize("event", ["incoming", "revoked"])
@pytest.mark.parametrize("pending", [False, True])
def test_transcript_retires_on_new_call_or_lost_control(popup_page, event, pending):
    from playwright.sync_api import expect

    page = popup_page
    setup_mailbox(page)
    page.evaluate("""pending => {
      savedMessages[0].transcription={status:'complete',text:'Short preview'};
      const original=hass.callWS;
      hass.callWS=request=>request.type!=='voip_stack/voicemail/message' ? original(request)
        : new Promise(resolve=>{
            window.releaseBody=()=>resolve({total:1,text:'Confidential message'});
            if(!pending)releaseBody();
          });
      push({voicemail:{...current.voicemail,revision:'ready'}});
    }""", pending)
    page.get_by_role("button", name="Read transcript: Fixture,").click()
    page.wait_for_function("typeof releaseBody==='function'")
    if not pending:
        expect(page.get_by_text("Confidential message", exact=True)).to_be_visible()
    page.evaluate("""event=>{
      push(event==='incoming'
        ? {state:'ringing',call_id:'replacement',generation:8,direction:'incoming',caller:'Visitor'}
        : {can_control:false});
      releaseBody();
    }""", event)
    page.wait_for_function("!mailboxCard._mailboxBusy")
    expect(page.get_by_role("article")).to_have_count(0)
    assert page.evaluate("mailboxCard._mailboxDetail") is None
    assert "Confidential message" not in page.evaluate("mailboxCard.shadowRoot.textContent")
    if event == "incoming":
        expect(page.get_by_role("button", name="Answer", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Decline", exact=True)).to_be_visible()
    assert page.evaluate("originations") == []
    assert page.evaluate("services.some(s=>s.service==='hangup')") is False


def test_transcript_audio_option_uses_existing_audio_only_mailbox_call(popup_page):
    page = popup_page
    setup_mailbox(page)
    page.evaluate("""() => {
      savedMessages[0].transcription={status:"complete",text:"A message"};
      push({voicemail:{...current.voicemail,revision:"ready"}});
    }""")
    assert page.locator(".mailbox-list summary").count() == 0
    page.get_by_role("button", name="Listen: Fixture,").click()
    expect_mailbox_playback(page)
    assert page.evaluate("services.some(s=>s.service==='hangup')") is False


def setup_ringtone_media(page):
    import io
    import math
    import struct
    import wave

    audio = io.BytesIO()
    with wave.open(audio, "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(struct.pack("<3200h", *(int(8000 * math.sin(i * 0.1728)) for i in range(3200))))
    page.route("http://phone.test/media/local/Sounds/Bell.wav*", lambda route:
               route.fulfill(content_type="audio/wav", body=audio.getvalue()))
    page.evaluate("""async () => {
      await import('/voip-stack-card.js');
      window.ringSource='media-source://media_source/local/Sounds/Bell.wav';
      window.ringLoads=0;window.ringSources=[];window.ringMode="success";
      const create=AudioContext.prototype.createBufferSource;
      AudioContext.prototype.createBufferSource=function(){
        const source=create.call(this);ringSources.push(source);return source;
      };
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='media_source/browse_media'){
          return {children:request.media_content_id==='media-source://media_source' ?
            [{title:"Sounds", can_expand:true, media_content_id:'media-source://media_source/local/Sounds'}] :
            [{title:"Bell",can_play:true,media_content_type:"audio/wav",media_content_id:ringSource},
             {title:"Movie",can_play:true,media_content_type:"video/mp4",media_content_id:ringSource+".mp4"}]};
        }
        if(request.type==='media_source/resolve_media'){
          ringLoads++;
          if(request.media_content_id!==ringSource) throw Error("Unexpected ringtone");
          if(ringMode==="missing") throw Error("Removed");
          if(ringMode==="foreign") return {url:"https://example.invalid/sound", mime_type:"audio/wav"};
          if(ringMode==="held") await new Promise(resolve=>window.releaseTone=resolve);
          return {url:"/media/local/Sounds/Bell.wav?temporary=1",mime_type:"audio/wav"};
        }
        if(request.type==="voip_stack/resolve_device")return phone;
        return send(request);
      };
      window.ringCard=document.createElement('voip-stack-card');
      ringCard.setConfig({mode:'sip_account'});root.shadowRoot.append(ringCard);root.provideHass(ringCard);
    }""")
    page.wait_for_function("ringCard._accountSnapshot?.endpoint_id===phone.endpoint_id")
    card = page.locator("voip-stack-card")
    card.get_by_role("button", name="Options", exact=True).click()
    selector = card.get_by_role("combobox", name="Ringtone sound")
    selector.select_option(label="Sounds/")
    selector.select_option(label="Bell")
    assert selector.locator("option").all_text_contents() == ["Built-in ringtone", "Parent folder", "Bell"]
    assert page.evaluate("ringCard._ringtoneEnabled") is False
    card.locator("#sip-account-ringtone-cb").check()
    assert page.evaluate("Object.values(localStorage).includes(ringSource)")
    assert not page.evaluate("JSON.stringify(localStorage).includes('temporary=1')")


def test_custom_ringtone_is_shared_single_and_retires_on_answer(popup_page):
    from playwright.sync_api import expect

    page = popup_page
    setup_ringtone_media(page)
    enable(page)
    page.evaluate("""async () => {
      phone={...phone,kind:'sip_account',state:'idle',availability:'available',calls:[]};
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(cb,r)=>{
        if(r.type!=='voip_stack/subscribe_phone_states')return subscribe(cb,r);
        queueMicrotask(()=>cb({kind:'snapshot',revision:1,phones:[phone]}));return()=>{};
      };
      await import('/voip-stack-dashboard-card.js');
      window.dashboard=document.createElement('voip-stack-dashboard-card');
      dashboard.setConfig({device_id:phone.device_id});root.shadowRoot.append(dashboard);root.provideHass(dashboard);
    }""")
    page.wait_for_function("dashboard._phoneView?._accountSnapshot?.endpoint_id===phone.endpoint_id")
    assert page.evaluate("dashboard._phoneView._ringtoneEnabled&&dashboard._phoneView._ringtoneMedia===ringSource")
    incoming(page)
    page.wait_for_function("ringSources.some(source=>source.loop&&source.buffer)")
    assert page.evaluate("ringLoads===1&&ringSources.length===1&&mics===0")
    assert page.evaluate("__voipStackEngine._ringtoneRequests.has('voip-stack-global-popup')")
    assert page.evaluate("__voipStackEngine._ringtonePlaybacks.size===1&&__voipStackEngine._ringtoneTimer===null")
    page.evaluate("push({state:'in_call',can_answer:false})")
    page.wait_for_function("!__voipStackEngine._ringtoneRun")
    page.evaluate("__voipStackEngine._ringtoneDrain")
    assert page.evaluate("ringSources[0].onended===null")
    page.evaluate("push({state:'idle',can_answer:true});ringCard._toggleRingtone()")
    assert not page.evaluate("dashboard._phoneView._ringtoneEnabled")
    incoming(page, "explicitly-off")
    expect(page.locator("voip-stack-phone-dialog dialog")).to_be_visible()
    assert page.evaluate("!__voipStackEngine._ringtoneRun&&ringLoads===1")


@pytest.mark.parametrize("mode", ["missing", "held", "timeout", "foreign", "oversize", "invalid"])
def test_custom_ringtone_fallback_and_late_resolution(popup_page, mode):
    page = popup_page
    setup_ringtone_media(page)
    if mode in {"oversize", "invalid"}:
        data = bytes(1024 * 1024 + 1) if mode == "oversize" else b"not a sound"
        page.route("http://phone.test/media/local/Sounds/Bell.wav*", lambda route:
                   route.fulfill(content_type="audio/wav", body=data))
    page.evaluate("mode=>window.ringMode=mode", "held" if mode == "timeout" else mode)
    page.evaluate("push({state:'ringing',call_id:'incoming-A',direction:'incoming',caller:'Front door'})")
    page.wait_for_function("ringLoads===1")
    if mode != "held":
        page.wait_for_function("__voipStackEngine._ringtoneTimer!==null", timeout=3500)
        assert page.evaluate("__voipStackEngine._ringtonePlaybacks.size") == 1
    page.evaluate("push({state:'idle'})")
    if mode in {"held", "timeout"}:
        page.evaluate("async()=>{releaseTone();await new Promise(r=>setTimeout(r,80));}")
    assert page.evaluate("!__voipStackEngine._ringtoneRun&&ringSources.length===0")
    assert page.evaluate("ringCard._ringtoneMedia===ringSource")


def test_custom_ringtone_restores_builtin_without_changing_switch(popup_page):
    page = popup_page
    setup_ringtone_media(page)
    card = page.locator("voip-stack-card")
    selector = card.get_by_role("combobox", name="Ringtone sound")
    selector.select_option(label="Parent folder")
    selector.select_option(label="Built-in ringtone")
    assert page.evaluate("!ringCard._ringtoneMedia&&ringCard._ringtoneEnabled")
    assert not page.evaluate("Object.values(localStorage).includes(ringSource)")
    page.evaluate("push({state:'ringing',call_id:'incoming-A',direction:'incoming',caller:'Front door'})")
    page.wait_for_function("__voipStackEngine._ringtoneTimer!==null")
    assert page.evaluate("ringLoads===0&&ringSources.length===0")


def test_popup_size_local_choice_survives_reload_and_rotation(popup_page):
    """Issue #153. The view grows without changing the persistent receiver or opening media."""
    page = popup_page
    page.set_viewport_size({"width": 1280, "height": 800})
    enable(page)
    incoming(page)
    dialog = page.locator("voip-stack-phone-dialog dialog")
    assert dialog.bounding_box()["width"] == 560
    page.evaluate("__voipStackPopup.dialog.closeDialog()")
    before = page.evaluate("[localStorage.getItem('voip_stack_popup_phone'), bindingRequests.length]")
    for label, width in [("Large", 960), ("Full screen", 1280)]:
        page.get_by_label(label, exact=True).check()
        page.get_by_role("button", name="Save", exact=True).click()
        assert page.evaluate("[localStorage.getItem('voip_stack_popup_phone'), bindingRequests.length]") == before
        page.evaluate("__voipStackPopup.open()")
        page.wait_for_function("!!__voipStackPopup.dialog?._dialog.open")
        assert dialog.bounding_box()["width"] == width
        page.evaluate("__voipStackPopup.dialog.closeDialog()")
    page.reload()
    page.evaluate(BOOTSTRAP)
    page.wait_for_function("streams.some(s=>s.active&&s.request.type==='voip_stack/subscribe_account_state')")
    incoming(page, "tablet")
    for width, height in [(1280, 800), (800, 1280), (390, 844), (844, 390)]:
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_function("document.documentElement.clientWidth===innerWidth")
        assert dialog.bounding_box() == {"x": 0, "y": 0, "width": width, "height": height}
        answer = dialog.get_by_role("button", name="Answer", exact=True)
        # Ringing buttons deliberately pulse. Check the real hit target while they move.
        assert answer.evaluate("""el=>{
          const b=el.getBoundingClientRect();
          return !el.disabled && el.contains(el.getRootNode().elementFromPoint(b.x+b.width/2,b.y+b.height/2));
        }""")
        assert answer.bounding_box()["y"] + answer.bounding_box()["height"] <= height
        assert dialog.evaluate("d=>d.scrollWidth<=d.clientWidth && d.scrollHeight<=d.clientHeight")
    assert page.evaluate("window.mics") == 0
    page.keyboard.press("Escape")
    assert not dialog.is_visible()
    assert page.evaluate("__voipStackPopup.minimized")


def test_popup_size_resize_keeps_the_same_video_view_and_call(popup_page):
    page = popup_page
    page.set_viewport_size({"width": 1280, "height": 800})
    page.evaluate("localStorage.setItem('voip_stack_popup_size', 'bad-value')")
    enable(page)
    incoming(page)
    dialog = page.locator("voip-stack-phone-dialog dialog")
    assert dialog.bounding_box()["width"] == 560
    immediate = page.evaluate("""() => {
      const presenter = __voipStackPopup;
      window.savedPopupView = presenter.dialog._phone;
      const view = savedPopupView;
      const e = view._els;
      e.card.classList.add('video-active');
      for (const item of [e.header,e.destRow,e.answerBtn,e.declineBtn,e.callBtn,
          e.placeholderBtn,e.settingsPanel,e.keypadPanel,e.voicemailPanel]) item.hidden=true;
      e.hangupBtn.hidden=false;
      e.videoCanvas.hidden=false;
      e.videoShade.hidden=false;
      view._measureLayout();
      localStorage.setItem('voip_stack_popup_size', 'fullscreen');
      window.dispatchEvent(new StorageEvent('storage', {key:'voip_stack_popup_size'}));
      // Inspect the same layout pass as the resize, before ResizeObserver runs.
      const canvas = e.videoCanvas.getBoundingClientRect();
      const button = e.hangupBtn.getBoundingClientRect();
      return { bottom: canvas.bottom, top: button.top, width: canvas.width };
    }""")
    assert immediate["width"] > 1200
    assert abs(immediate["bottom"] - immediate["top"]) <= 1, immediate
    page.wait_for_function("savedPopupView._els.videoCanvas.clientHeight > 610")
    assert page.evaluate("savedPopupView === __voipStackPopup.dialog._phone")
    assert page.evaluate("savedPopupView._els.videoCanvas.clientWidth > 1200")
    assert page.evaluate("""() => {
      const e=savedPopupView._els;
      const btn=e.hangupBtn.getBoundingClientRect();
      const canvas=e.videoCanvas.getBoundingClientRect();
      return btn.height>=44 && btn.bottom<=innerHeight && canvas.bottom<=btn.top+1;
    }""")
    assert page.evaluate("services.length===0 && mics===0")


def test_mini_stays_above_map_and_clear_of_bottom_action(popup_page):
    page = popup_page
    page.set_viewport_size({"width": 360, "height": 720})
    enable(page)
    page.evaluate("""() => {
      const map = document.createElement('hui-map-overview');
      map.style.cssText = 'position:fixed;inset:0;z-index:1000;background:white';
      const add = window.add = document.createElement('button');
      add.style.cssText = 'position:fixed;right:16px;bottom:16px;width:56px;height:56px';
      add.textContent = 'Add';
      const sheet = window.mapSheet = document.createElement('ha-snap-bottom-sheet');
      sheet.popover = 'manual';
      sheet.style.cssText = 'position:fixed;inset:auto 0 0;margin:0;width:100%;height:50%;background:white';
      sheet.append(add);
      map.attachShadow({mode:'open'}).append(sheet);
      root.shadowRoot.append(map);
      sheet.showPopover();
    }""")
    incoming(page)
    page.evaluate("push({state:'in_call',connected_at:Date.now()/1000-35})")
    page.keyboard.press("Escape")
    assert page.evaluate("""() => {
      const popup = __voipStackPopup, b = popup._hangup.getBoundingClientRect();
      return root.shadowRoot.elementFromPoint(b.x+b.width/2,b.y+b.height/2) === popup &&
        b.bottom < add.getBoundingClientRect().top && !!popup._duration.textContent;
    }""")
    assert page.evaluate("mapSheet.matches(':popover-open')")
    # An already minimized call also survives navigating into the map.
    page.evaluate("mapSheet.hidePopover();mapSheet.showPopover();dispatchEvent(new Event('location-changed'))")
    page.wait_for_function("""() => {
      const popup = __voipStackPopup, b = popup._hangup.getBoundingClientRect();
      return root.shadowRoot.elementFromPoint(b.x+b.width/2,b.y+b.height/2) === popup;
    }""")
    page.locator("voip-stack-popup .hangup").click()
    assert page.evaluate("services.map(item=>item.service)") == ["hangup"]
    page.evaluate("push({state:'idle',call_id:'incoming-A'})")
    assert page.evaluate("mapSheet.matches(':popover-open') && !__voipStackPopup.matches(':popover-open')")


def test_popup_mute_and_keypad_use_the_active_document_call(popup_page):
    page = popup_page
    enable(page)
    incoming(page)
    page.evaluate("""() => {
      const engine = __voipStackEngine;
      window.tones = [];
      engine._endpointId = phone.endpoint_id;
      engine._callId = current.call_id;
      engine._callGeneration = 3;
      engine._localMediaResources.set(phone.endpoint_id, {callId:current.call_id,generation:3});
      engine._ws = {readyState:WebSocket.OPEN,send:packet=>tones.push(JSON.parse(packet))};
      engine.resumeSession = async () => {};
      push({state:'in_call',generation:3,can_answer:false,can_control:true,media_owner:'self',
        owns_media:true,can_attach_media:true});
    }""")
    dialog = page.get_by_role("dialog")
    assert dialog.get_by_role("button", name="Mute microphone").is_visible()
    dialog.get_by_role("button", name="Mute microphone").click()
    assert page.evaluate("__voipStackEngine.microphoneMuted")
    dialog.get_by_role("button", name="Keypad", exact=True).click()
    dialog.get_by_role("button", name="5", exact=True).click()
    assert page.evaluate("tones") == [{"type": "dtmf", "digit": "5", "duration_ms": 160}]
    assert not dialog.get_by_role("button", name="Options", exact=True).is_visible()
    assert page.evaluate("services") == []


def test_visible_account_card_replaces_duplicate_popup_until_navigation(popup_page):
    page = popup_page
    enable(page)
    page.evaluate("""async () => {
      await import('/voip-stack-card.js');
      settings.remove();
      window.account = document.createElement('voip-stack-card');
      account.setConfig({mode:'sip_account',device_id:phone.device_id});
      account.style.cssText='display:block;width:360px';
      root.shadowRoot.append(account);root.provideHass(account);
    }""")
    page.wait_for_function("account._accountSnapshot?.endpoint_id===phone.endpoint_id")
    page.evaluate("""() => push({state:'ringing',generation:3,call_id:'desk-A',direction:'incoming',
      can_answer:true,can_control:true})""")
    page.wait_for_function("!account._els.answerBtn.hidden")
    page.evaluate("() => new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))")
    assert not page.get_by_role("dialog").is_visible()
    page.evaluate("push({state:'in_call',can_answer:false})")
    assert page.get_by_role("button", name="Hang up call", exact=True).count() == 1
    page.evaluate("account.remove();dispatchEvent(new CustomEvent('location-changed'))")
    page.wait_for_function("!__voipStackPopup._mini.hidden")
    page.locator("voip-stack-popup .hangup").click()
    assert page.evaluate("services.map(item=>[item.service,item.data.call_id])") == [["hangup", "desk-A"]]


def test_offscreen_card_keeps_popup_and_escape_restores_only_visible_controls(popup_page):
    page = popup_page
    enable(page)
    page.evaluate("""async () => {
      await import('/voip-stack-card.js');
      settings.remove();
      window.account = document.createElement('voip-stack-card');
      account.setConfig({mode:'sip_account',device_id:phone.device_id});
      account.style.cssText='display:block;width:360px;position:absolute;top:1100px';
      root.shadowRoot.append(account);root.provideHass(account);
    }""")
    page.wait_for_function("account._accountSnapshot?.endpoint_id===phone.endpoint_id")
    page.evaluate("""() => push({state:'ringing',generation:3,call_id:'desk-A',direction:'incoming',
      can_answer:true,can_control:true})""")
    page.wait_for_function("!!__voipStackPopup.dialog?._dialog.open")
    page.evaluate("account.style.top='0';push({state:'in_call',can_answer:false})")
    page.keyboard.press("Escape")
    assert page.evaluate("__voipStackPopup._mini.hidden")
    assert page.get_by_role("button", name="Hang up call", exact=True).count() == 1
    assert page.evaluate("services") == []


def test_visible_dashboard_header_handles_the_same_offer_without_popup(popup_page):
    page = popup_page
    enable(page)
    page.evaluate("""async () => {
      settings.remove();
      await import('/voip-stack-card.js');
      await import('/voip-stack-dashboard-card.js');
      window.dashboard = document.createElement('voip-stack-dashboard-card');
      dashboard.setConfig({device_id:phone.device_id});
      root.shadowRoot.append(dashboard);root.provideHass(dashboard);
    }""")
    page.wait_for_function("dashboard._phoneView?._accountSnapshot?.endpoint_id===phone.endpoint_id")
    page.evaluate("""() => {
      const offer = {state:'ringing',generation:3,call_id:'desk-A',direction:'incoming',
        can_answer:true,can_control:true};
      const line = {...phone,state:'ringing',kind:'sip_account',availability:'available',
        calls:[{id:'desk-A',generation:3,direction:'incoming',state:'early',peer_name:'Guest'}]};
      for (const stream of streams) if(stream.active && stream.request.type==='voip_stack/subscribe_phone_states')
        stream.callback({kind:'delta',revision:2,phones:[line]});
      push(offer);
    }""")
    page.wait_for_function("dashboard._headerCall?.id==='desk-A'")
    page.evaluate("() => new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)))")
    assert not page.get_by_role("dialog").is_visible()
    assert page.locator("voip-stack-dashboard-card").get_by_role("button", name="Answer", exact=True).is_visible()


@pytest.mark.parametrize("live_states", [False, True], ids=["ha_2026_12", "ha_2027_1"])
def test_open_popup_follows_the_phonebook_on_both_frontend_contracts(popup_page, live_states):
    """HA 2027.1 keeps one hass object and publishes states through a context."""
    page = popup_page
    page.evaluate("""live => {
      const roster = names => ({'sensor.voip_stack_phonebook': {state: String(names.length), attributes: {
        roster_json: JSON.stringify({contacts: names.map(name => ({id: name, name, extension: '100'}))})}}});
      let states = roster(['Kitchen']);
      const send = hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise = request => request.type === 'voip_stack/list_devices'
        ? Promise.resolve({devices: [phone], entity_ids: {phonebook: 'sensor.voip_stack_phonebook'}}) : send(request);
      window.subscribers = new Set();
      if (live) {
        Object.defineProperty(hass, 'states', {get: () => states, enumerable: true, configurable: true});
        document.addEventListener('context-request', event => {
          if (event.context !== 'states') return;
          event.stopPropagation();
          const receive = event.callback, stop = () => subscribers.delete(send), send = value => receive(value, stop);
          subscribers.add(send); send(states);
        });
      } else hass.states = states;
      window.publish = names => {
        states = roster(names);
        if (live) for (const send of [...subscribers]) send(states);
        else { window.hass = {...hass, states}; for (const element of root.consumers) element.hass = hass; }
      };
    }""", live_states)
    enable(page)
    incoming(page)
    names = """() => (root.shadowRoot.querySelector('voip-stack-phone-dialog')?._phone?._commonContacts || []).map(c => c.name)"""
    page.wait_for_function(f"({names})().length === 1")
    page.evaluate("publish(['Kitchen', 'Office'])")
    page.wait_for_function(f"({names})().length === 2")
    if live_states:
        page.evaluate("root.shadowRoot.querySelector('voip-stack-phone-dialog').remove()")
        assert page.evaluate("subscribers.size") == 0
