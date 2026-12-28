"""External Playwright driver for one isolated native HA fixture."""

import base64
import json
import os
from pathlib import Path
import shutil
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from chromium_driver_input import input_lines
from worker_websocket_observer import observe_websockets

base, wav, output, user_id = sys.argv[1:5]
device_id = sys.argv[5] if len(sys.argv) > 5 else "browser-casa"
native_access_token = os.environ.get("VOIP_TEST_NATIVE_HA_ACCESS_TOKEN")
session_identity = {"userId": user_id, "accessToken": native_access_token,
                    "isAdmin": os.environ.get("VOIP_TEST_NATIVE_HA_IS_ADMIN", "1") == "1"}
assert urlsplit(base).hostname in {"127.0.0.1", "localhost"}
output = Path(output)
with sync_playwright() as runner:
    browser = runner.chromium.launch(
        executable_path=shutil.which("chromium"),
        headless=True,
        args=[
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
            "--use-file-for-fake-audio-capture=" + wav,
            "--autoplay-policy=no-user-gesture-required",
            "--mute-audio",
        ],
    )
    context = browser.new_context(
        permissions=["microphone"], viewport={"width": 480, "height": 900}
    )
    page = context.new_page()
    page.add_init_script("window.__voipTestDeviceId=" + json.dumps(device_id))
    errors = []
    messages = []
    formats = {}
    audio = {}
    media = set()
    document_media = set()
    closed_media = set()
    calls = {}
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda message: (
            print("BROWSER " + message.text, file=sys.stderr, flush=True)
            if message.type in {"warning", "error"} or (
                os.environ.get("VOIP_TEST_ENGINE_TRACE") and message.text.startswith("ENGINE_TRACE")
            )
            else None
        ),
    )
    cdp = context.new_cdp_session(page)
    observer = None
    def created(event):
        if "/api/voip_stack/ws?" in event["url"]:
            media.add(event["requestId"])
            document_media.add(event["requestId"])

    # CDP can omit websocketClosed when navigation destroys the old document.
    # Count the current document here; backend release is asserted separately.
    page.on("framenavigated", lambda frame: document_media.clear() if frame == page.main_frame else None)

    def frame(event, direction):
        request = event["requestId"]
        if request not in media:
            return
        data = event["response"]
        if data.get("opcode") == 1 and direction == "rx":
            value = json.loads(data.get("payloadData") or "{}")
            if value.get("tx_format"):
                formats[request] = (value["tx_format"], value["rx_format"])
                calls[request] = value.get("call_id")
                messages.append(value)
        if data.get("opcode") == 2:
            value = base64.b64decode(data["payloadData"])
            assert value[0] == 1
            audio.setdefault((request, direction), bytearray()).extend(value[1:])

    try:
        observer = observe_websockets(cdp, created=created,
            closed=lambda event: closed_media.add(event["requestId"]),
            frame_received=lambda event: frame(event, "rx"),
            frame_sent=lambda event: frame(event, "tx"))
        page.goto(base)
        bootstrap = """async ({userId, accessToken, isAdmin}) => {
          const ws=new WebSocket(location.origin.replace('http','ws')+(accessToken?'/api/websocket':'/control/ws'));
          window.nativeAuth=[];
          if (accessToken) {
            await new Promise((resolve,reject)=>{
              ws.onerror=()=>reject(Error('Native HA control websocket failed'));
              ws.onmessage=event=>{
                const message=JSON.parse(event.data);window.nativeAuth.push(message.type);
                if(message.type==='auth_required')ws.send(JSON.stringify({type:'auth',access_token:accessToken}));
                else if(message.type==='auth_ok')resolve();
                else reject(Error('Native HA authentication rejected: '+message.type));
              };
            });
          } else await new Promise((resolve,reject)=>{ws.onopen=resolve;ws.onerror=reject;});
          let nextId=1000;const pending=new Map(),subscriptions=new Map();
          window.controlEvents=[];
          ws.onmessage=event=>{const message=JSON.parse(event.data);window.controlEvents.push(message);
            if(message.type==='result'&&pending.has(message.id)){
              const {resolve,reject}=pending.get(message.id);pending.delete(message.id);
              message.success?resolve(message.result):reject(Error(JSON.stringify(message.error)));
            }else if(message.type==='event')subscriptions.get(message.id)?.(message.event);};
          const call=(command,callback)=>new Promise((resolve,reject)=>{
            const id=++nextId;if(callback)subscriptions.set(id,callback);
            pending.set(id,{resolve,reject});ws.send(JSON.stringify({id,...command}));});
          const connection={connected:true,sendMessagePromise:command=>call(command),
            subscribeMessage:async(callback,command)=>{
              const id=nextId+1;await call(command,callback);
              return()=>{subscriptions.delete(id);void call({type:'unsubscribe_events',subscription:id});};},
            subscribeEvents:async(callback,event_type)=>connection.subscribeMessage(callback,{type:'subscribe_events',...(event_type?{event_type}:{})}),
            addEventListener(){},removeEventListener(){}};
          const hass=window.hass={language:'en',locale:{language:'en'},user:{id:userId,is_admin:isAdmin},states:{},
            config:{components:['voip_stack'],location_name:'Isolated shared account'},connection,
            callWS:command=>call(command),callService:(domain,service,service_data)=>call({type:'call_service',domain,service,service_data}),localize:key=>key};
          await import('/voip-stack/voip-stack-card.js');
          const card=window.card=document.createElement('voip-stack-card');
          card.setConfig({mode:'sip_account',device_id:window.__voipTestDeviceId,name:'Home reception'});
          card.hass=hass;document.getElementById('card').append(card);
          window.engine=(await import('/voip-stack/voip-stack-engine.js?v=dev')).voipStackEngine;
        }"""
        page.evaluate(bootstrap, session_identity)
        if os.environ.get("VOIP_TEST_ENGINE_TRACE"):
            page.evaluate("""() => {
              let count = 0;
              const snapshot = () => ({call: engine._callId,
                claim: engine.localMediaCallIdFor(card._accountSnapshot?.endpoint_id), attach: engine._sessionAttachKey?.callKey,
                cleanup: !!engine._mediaCleanupPromise, socket: engine._ws?.readyState,
                direction:engine._audioDirection, mode:engine._audioMode,
                capture:!!engine._audioSession.captureNode, stream:!!engine._audioSession.mediaStream,
                acceptedCall:engine.accountStateFor({endpoint_id:engine.endpointId})?.call_id,
                acceptedVideo:engine.accountStateFor({endpoint_id:engine.endpointId})?.video_active,
                videoCall:engine._video?.callId, videoActive:engine.videoActive,
                videoAttachGeneration:engine._videoAttachGeneration});
              for (const name of ['_adoptAccountReplacement','resumeSession','_resumeSessionLocked',
                  '_setupAudioOrAbort','_setupAudio','_reconcileAudioMedia',
                  '_publishAccountSnapshot','reconcileSession','_ensureVideo',
                  '_connect','close','releaseLocalMedia','_mediaAttachState','_waitForMediaCleanup']) {
                const original = engine[name];
                engine[name] = function(...args) {
                  const id = ++count;
                  if (id < 300) console.log('ENGINE_TRACE', JSON.stringify({id,name,event:'enter',
                    wanted:args.find(x=>x && typeof x==='object' && x.call_id)?.call_id,
                    inputVideo:args.find(x=>x && typeof x==='object' && x.call_id)?.video_active,
                    closeReason:name==='close'?args[0]:undefined,
                    releasedCall:name==='releaseLocalMedia'?args[0]:undefined,
                    inputDirection:args.find(x=>x && typeof x==='object' && x.audio_direction)?.audio_direction,
                    inputMode:args.find(x=>x && typeof x==='object' && x.audio_mode)?.audio_mode,...snapshot()}));
                  const result = original.apply(this,args);
                  if (result?.then) result.then(value => {
                    if (id < 300) console.log('ENGINE_TRACE',JSON.stringify({id,name,event:'done',
                      resultCall:value?.call_id,resultState:value?.state,owner:value?.media_owner,...snapshot()}));
                  }, error => {
                    if (id < 300) console.log('ENGINE_TRACE',JSON.stringify({id,name,event:'error',
                      error:error?.message,...snapshot()}));
                  });
                  return result;
                };
              }
            }""")
        print(json.dumps({"result": "ready"}), flush=True)
        for line in input_lines(page, sys.stdin):
            command = json.loads(line)
            action = command["action"]
            try:
                if action == "wait-answer":
                    page.get_by_role("button", name="Answer", exact=True).wait_for(
                        timeout=8000
                    )
                    result = True
                elif action == "answer":
                    # The real button deliberately pulses. A user's center click
                    # does not require Playwright's animation-stability gate.
                    surface = page.locator("main > voip-stack-card") if command.get("standalone") else page
                    box = surface.get_by_role(
                        "button", name="Answer", exact=True
                    ).bounding_box()
                    page.mouse.click(
                        box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                    )
                    result = True
                elif action == "microphone":
                    label = "Mute microphone" if command["muted"] else "Unmute microphone"
                    button = page.get_by_role("button", name=label, exact=True)
                    button.scroll_into_view_if_needed()
                    box = button.bounding_box()
                    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                    result = True
                elif action == "hangup":
                    box = page.get_by_role(
                        "button", name="Hang up call", exact=True
                    ).bounding_box()
                    page.mouse.click(
                        box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                    )
                    result = True
                elif action == "dial":
                    page.get_by_role("button", name="Keypad", exact=True).click()
                    page.get_by_role(
                        "textbox", name="Number, name or SIP URI", exact=True
                    ).fill(command["destination"])
                    page.get_by_role("button", name="Call", exact=True).click()
                    result = True
                elif action == "screenshot":
                    page.screenshot(path=command["path"])
                    result = True
                elif action == "photo-state":
                    # Measure the rendered peer image. Never return the URL,
                    # which contains the capability for the contact photo.
                    result = page.evaluate("""() => {
                      function picture(image) {
                        if (!image) return null;
                        const box = image.getBoundingClientRect();
                        const state = {visible: image.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}),
                          complete: image.complete, width: box.width, height: box.height};
                        if (image.complete && image.naturalWidth) {
                          const canvas = document.createElement('canvas');
                          canvas.width = canvas.height = 1;
                          const context = canvas.getContext('2d');
                          context.drawImage(image, 0, 0, 1, 1);
                          state.rgb = [...context.getImageData(0, 0, 1, 1).data].slice(0, 3);
                        }
                        return state;
                      }
                      const session = card._accountSnapshot;
                      const row = card._monitoredCall();
                      const dashboard = window.siblingCard;
                      return {state: session?.state, direction: session?.direction,
                        settled: !card._starting && !card._stopping,
                        peer: row?.peer_name, supplied: !!row?.peer_photo,
                        standalone: picture(card.shadowRoot.querySelector('.call-photo')),
                        dashboard: picture(dashboard?.shadowRoot.querySelector('.owner-call-icon img')),
                        dashboardPeer: dashboard?._headerCall?.peer_name,
                        dashboardFallback: dashboard?._els?.callIcon?.hidden === false};
                    }""")
                elif action == "snapshot":
                    result = page.evaluate("""()=>hass.callWS({type:'voip_stack/account_state',
                        device_id:window.__voipTestDeviceId,media_client_id:engine.mediaClientId})""")
                elif action == "progress":
                    result = page.evaluate("""() => {
                      if (!window.progressSources) {
                        window.progressSources = [];
                        const start = AudioBufferSourceNode.prototype.start;
                        AudioBufferSourceNode.prototype.start = function(...args) {
                          const result = start.apply(this, args);
                          if (this.buffer?.sampleRate === 8000) {
                            const record = {loop:this.loop, duration:this.buffer.duration, ended:false};
                            this.addEventListener("ended", () => {record.ended = true;}, {once:true});
                            progressSources.push(record);
                          }
                          return result;
                        };
                      }
                      return {sources:progressSources, events:controlEvents
                        .map(m => m.event).filter(e => e?.endpoint_id && e?.state)
                        .map(e => [e.state,e.generation,e.direction,e.media_owner,e.ringback,
                                   e.early_audio,e.sip_status_code,e.terminal_reason])};
                    }""")
                elif action == "group-settings":
                    page.evaluate("""async () => {
                      const states=await hass.callWS({type:'get_states'});
                      window.hass={...hass,services:await hass.callWS({type:'get_services'}),
                        states:Object.fromEntries(states.map(state=>[state.entity_id,state]))};
                      card.hass=hass;
                    }""")
                    options = page.get_by_role("button", name="Options", exact=True)
                    if options.get_attribute("aria-expanded") != "true":
                        options.click()
                    groups = page.get_by_role("group", name=command.get("label", "Paging groups"), exact=True)
                    groups.wait_for(state="visible", timeout=5000)
                    if groups.get_attribute("open") is None:
                        groups.locator("summary").click()
                    if command.get("clear"):
                        desired = set()
                    elif "groups" in command:
                        desired = set(command["groups"])
                    else:
                        desired = None
                    if desired is not None:
                        for checkbox in groups.get_by_role("checkbox").all():
                            if checkbox.is_checked() != (checkbox.input_value() in desired):
                                checkbox.click()
                                page.wait_for_function("() => !card._routingSettingsBusy", timeout=5000)
                    page.wait_for_function("() => !card._routingSettingsBusy", timeout=5000)
                    result = {"selected": groups.evaluate("el=>Array.from(el.querySelectorAll('input:checked'),o=>o.value)"),
                              "choices": groups.locator("label").all_text_contents()}
                elif action == "reload":
                    before = page.evaluate("()=>engine.mediaClientId")
                    page.reload()
                    page.evaluate(bootstrap, session_identity)
                    result = {"before": before, "after": page.evaluate("()=>engine.mediaClientId"),
                              "navigation": page.evaluate("()=>performance.getEntriesByType('navigation')[0].type")}
                elif action == "add-card":
                    result = page.evaluate("""async dashboard => {
                      if (dashboard) await import('/voip-stack/voip-stack-dashboard-card.js');
                      const sibling=document.createElement(dashboard ? 'voip-stack-dashboard-card' : 'voip-stack-card');
                      sibling.setConfig(dashboard ? {device_id:window.__voipTestDeviceId} :
                        {mode:'sip_account',device_id:window.__voipTestDeviceId,name:'Second view'});
                      sibling.hass=hass;document.getElementById('card').append(sibling);
                      window.siblingCard=sibling;
                      return {mediaClientId:engine.mediaClientId};
                    }""", command.get("dashboard", False))
                    if command.get("stacked"):
                        page.evaluate("""() => {
                          card.style.cssText = "display:block;height:345px";
                          siblingCard.style.cssText = "display:block;height:520px";
                        }""")
                    page.wait_for_function("""state=>{
                      const snapshot=siblingCard._accountSnapshot || siblingCard._ownerSnapshot;
                      return snapshot?.state===state && snapshot?.call_id===card._accountSnapshot?.call_id;
                    }""",
                      arg=command.get("state", "in_call"), timeout=5000)
                elif action == "control":
                    result = page.evaluate("""async command => {
                      try {return {success:true,result:await hass.callWS(command)};}
                      catch(error) {return {success:false,error:error.message};}
                    }""", command["command"])
                elif action == "signed-fetch":
                    result = page.evaluate("""async path => {
                      const signed=await hass.callWS({type:'auth/sign_path',path});
                      const response=await fetch(signed.path);
                      return {status:response.status,signed:!!new URL(signed.path,location.origin).searchParams.get('authSig')};
                    }""", command["path"])
                elif action == "reset-audio":
                    audio.clear()
                    result = True
                elif action == "stats":
                    page.wait_for_timeout(10)
                    browser_state = page.evaluate("""() => ({
                      native_auth: nativeAuth,
                      control_events: controlEvents.filter(message=>message.type==='event'||message.success===false),
                      card: {state:card._accountSnapshot?.state,mediaHandoff:card._accountSnapshot?.media_handoff,active:engine.active,microphoneMuted:engine.microphoneMuted,callId:engine._callId,localMediaCallId:engine.localMediaCallIdFor(card._accountSnapshot?.endpoint_id),mediaClientId:engine.mediaClientId,caller:card._accountSnapshot?.caller,callee:card._accountSnapshot?.callee,audioReady:engine._audioSession.ready,contextState:engine._audioSession.audioContext?.state,tracks:engine._audioSession.mediaStream?.getTracks().map(t=>t.readyState)||[],stats:engine._stats,video:engine.stats.video,videoActive:engine.videoActive,videoCallId:engine._video?.callId,videoEndpointId:engine._video?.endpointId}
                    })""")
                    observer.check()
                    files = []
                    for (identity, direction), data in audio.items():
                        path = output / (
                            identity.replace(".", "_") + "-" + direction + ".pcm"
                        )
                        path.write_bytes(data)
                        files.append(
                            {
                                "request_id": identity,
                                "direction": direction,
                                "file": str(path),
                                "bytes": len(data),
                            }
                        )
                    result = {
                        "formats": dict(formats),
                        "calls": dict(calls),
                        "streams": files,
                        "messages": list(messages),
                        "errors": list(errors),
                        "worker_observer": observer.snapshot(),
                        "media_connections": len(media),
                        "active_media": list(document_media - closed_media),
                        **browser_state,
                    }
                elif action == "close":
                    page.evaluate("()=>card.remove()")
                    result = True
                else:
                    raise ValueError(action)
                print(json.dumps({"result": result}), flush=True)
                if action == "close":
                    break
            except Exception as error:
                print(json.dumps({"error": str(error)}), flush=True)
    except Exception as error:
        print(json.dumps({"error": str(error)}), flush=True)
        raise
    finally:
        try:
            if observer is not None:
                observer.close()
                (output / "worker-websocket-observer.json").write_text(
                    json.dumps(observer.snapshot(), indent=2) + "\n")
        finally:
            browser.close()
