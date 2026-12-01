"""Real-card parking driver with read-only control/media dependency witnesses."""

import base64
import json
import os
from pathlib import Path
import re
import shutil
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

base, wav, output, user_id = sys.argv[1:]
assert urlsplit(base).hostname in {"127.0.0.1", "localhost"}
output = Path(output)
surface = os.environ.get("VOIP_PICKUP_SURFACE", "card")
assert surface in {"card", "dashboard"}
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
    page.set_default_timeout(8000)
    errors = []
    messages = []
    formats = {}
    audio = {}
    media = set()
    calls = {}
    wire_events = []
    sockets = {}
    service_calls = {}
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
    cdp.send("Network.enable")
    cdp.on(
        "Network.webSocketCreated",
        lambda event: sockets.update({event["requestId"]: event["url"]}) or (
            (media.add(event["requestId"]), wire_events.append({
                "event": "audio_ws_created", "request_id": event["requestId"]}))
            if "/api/voip_stack/ws?" in event["url"] else None),
    )

    def frame(event, direction):
        request = event["requestId"]
        response = event["response"]
        if response.get("opcode") == 1:
            value = json.loads(response.get("payloadData") or "{}")
            if "/control/ws" in sockets.get(request, ""):
                if direction == "tx" and value.get("type") == "call_service":
                    service_calls[value["id"]] = value
                    wire_events.append({"event": "service_request", "timestamp": event["timestamp"],
                        "id": value["id"], "service": value.get("service"),
                        "destination": value.get("service_data", {}).get("destination")})
                elif direction == "rx" and value.get("type") == "result" and value.get("id") in service_calls:
                    command = service_calls[value["id"]]
                    wire_events.append({"event": "service_result", "timestamp": event["timestamp"],
                        "id": value["id"], "service": command.get("service"),
                        "destination": command.get("service_data", {}).get("destination"),
                        "success": value.get("success")})
            elif request in media and direction == "tx" and value.get("type") == "audio_ready":
                wire_events.append({"event": "audio_ready", "timestamp": event["timestamp"], "request_id": request})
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

    cdp.on("Network.webSocketFrameReceived", lambda event: frame(event, "rx"))
    cdp.on("Network.webSocketFrameSent", lambda event: frame(event, "tx"))
    try:
        page.goto(base)
        page.evaluate(
            """async ({userId,surface}) => {
          const ws=new WebSocket(location.origin.replace('http','ws')+'/control/ws');
          await new Promise((resolve,reject)=>{ws.onopen=resolve;ws.onerror=reject;});
          let nextId=1000;const pending=new Map(),subscriptions=new Map();
          window.controlEvents=[];window.requestLog=[];window.audioPathObservations=[];
          ws.onmessage=event=>{const message=JSON.parse(event.data);window.controlEvents.push(message);
            if(message.type==='result'&&pending.has(message.id)){
              const {resolve,reject,row}=pending.get(message.id);pending.delete(message.id);
              row.pending=false;row.success=message.success;
              message.success?resolve(message.result):reject(Error(JSON.stringify(message.error)));
            }else if(message.type==='event')subscriptions.get(message.id)?.(message.event);};
          const call=(command,callback)=>new Promise((resolve,reject)=>{
            const id=++nextId;if(callback)subscriptions.set(id,callback);
            const row={id,type:command.type,service:command.service,destination:command.service_data?.destination,
              media_client_id:command.media_client_id,
              send_video:command.service_data?.send_video,receive_video:command.service_data?.receive_video,
              pending:true};window.requestLog.push(row);
            pending.set(id,{resolve,reject,row});ws.send(JSON.stringify({id,...command}));});
          const connection={connected:true,sendMessagePromise:command=>call(command),
            subscribeMessage:async(callback,command)=>{
              const id=nextId+1;await call(command,callback);
              return()=>{subscriptions.delete(id);void call({type:'unsubscribe_events',subscription:id});};},
            subscribeEvents:async(callback,event_type)=>connection.subscribeMessage(callback,{type:'subscribe_events',...(event_type?{event_type}:{})}),
            addEventListener(){},removeEventListener(){}};
          const hass=window.hass={language:'en',locale:{language:'en'},user:{id:userId,is_admin:true},states:{},
            config:{components:['voip_stack'],location_name:'Isolated shared account'},connection,
            callWS:command=>call(command),callService:(domain,service,service_data)=>call({type:'call_service',domain,service,service_data}),localize:key=>key};
          hass.states=Object.fromEntries((await call({type:'get_states'})).map(state=>[state.entity_id,state]));
          await import('/voip-stack/voip-stack-card.js');
          if(surface==='dashboard'){
            await import('/voip-stack/voip-stack-dashboard-card.js');
            const dashboard=window.dashboard=document.createElement('voip-stack-dashboard-card');
            dashboard.setConfig({device_id:'browser-casa'});dashboard.hass=hass;
            document.getElementById('card').append(dashboard);
            await new Promise(resolve=>{const check=()=>dashboard._phoneView?resolve():requestAnimationFrame(check);check();});
            window.card=dashboard._phoneView;
          }else{
            const card=window.card=document.createElement('voip-stack-card');
            card.setConfig({mode:'ha_softphone',device_id:'browser-casa',name:'Home reception'});
            card.hass=hass;document.getElementById('card').append(card);
          }
          const card=window.card;
          window.engine=(await import('/voip-stack/voip-stack-engine.js?v=dev')).voipStackEngine;
          const ensure=card._ensureHaSoftphoneAudioPath;
          card._ensureHaSoftphoneAudioPath=function(snapshot){
            const result=ensure.call(this,snapshot);
            if(window.audioPathObservations.length<500)window.audioPathObservations.push({
              last_sip_event:snapshot.last_sip_event,call_id:snapshot.call_id,
              generation:snapshot.generation,can_attach_media:snapshot.can_attach_media,
              starting:card._starting,intent:engine._mediaIntent?.endpointId,
              attachPending:!!engine._sessionAttachPromise,ownedCallId:engine.softphoneCallIdFor(snapshot.endpoint_id)});
            return result;
          };
        }""",
            {"userId": user_id, "surface": surface},
        )
        if os.environ.get("VOIP_TEST_ENGINE_TRACE"):
            page.evaluate("""() => {
              let count = 0;
              const snapshot = () => ({call: engine._callId,
                claim: engine.softphoneCallIdFor(card._softphoneSnapshot?.endpoint_id), attach: engine._sessionAttachKey?.callKey,
                cleanup: !!engine._mediaCleanupPromise, socket: engine._ws?.readyState,
                direction:engine._audioDirection, mode:engine._audioMode,
                capture:!!engine._audioSession.captureNode, stream:!!engine._audioSession.mediaStream});
              for (const name of ['_adoptSoftphoneReplacement','resumeSession','_resumeSessionLocked',
                  '_setupAudioOrAbort','_setupAudio','_reconcileAudioMedia',
                  '_connect','close','_mediaAttachState','_waitForMediaCleanup']) {
                const original = engine[name];
                engine[name] = function(...args) {
                  const id = ++count;
                  if (id < 300) console.log('ENGINE_TRACE', JSON.stringify({id,name,event:'enter',
                    wanted:args.find(x=>x && typeof x==='object' && x.call_id)?.call_id,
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
        for line in sys.stdin:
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
                    box = page.get_by_role(
                        "button", name="Answer", exact=True
                    ).bounding_box()
                    page.mouse.click(
                        box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                    )
                    result = True
                elif action == "hangup":
                    box = page.get_by_role(
                        "button", name="Hang up" if surface == "dashboard" else "Hang up call", exact=True
                    ).bounding_box()
                    page.mouse.click(
                        box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
                    )
                    result = True
                elif action == "dial":
                    if surface == "dashboard":
                        if page.evaluate("() => card._settingsOpen"):
                            page.get_by_role("button", name="Options", exact=True).first.click()
                        if page.evaluate("() => card._keypadOpen()"):
                            page.get_by_role("button", name="Keypad", exact=True).first.click()
                        label = "Retrieve parked call" if command["destination"] == "701" else "External SIP peer"
                        page.get_by_role("button", name=re.compile("^" + re.escape(label) + r".*\. Call$")).click()
                    else:
                        page.get_by_role("button", name="Keypad", exact=True).click()
                        page.get_by_role(
                            "textbox", name="Number, name or SIP URI", exact=True
                        ).fill(command["destination"])
                        page.get_by_role("button", name="Call", exact=True).click()
                    result = True
                elif action == "park":
                    if surface == "dashboard" and not page.get_by_title("Park call", exact=True).is_visible():
                        # The dashboard's Options surface intentionally shows
                        # settings only. Keypad exposes the ordinary call bar.
                        if page.evaluate("() => card._settingsOpen"):
                            page.get_by_role("button", name="Options", exact=True).first.click()
                        page.get_by_role("button", name="Keypad", exact=True).first.click()
                    page.get_by_title("Park call", exact=True).click()
                    result = True
                elif action == "prepared-barrier":
                    # The card has handled the actual prepared projection and
                    # every other control request currently in flight has settled.
                    # No READY, claim or resume is injected by this observer.
                    page.wait_for_function("""() =>
                      audioPathObservations.some(row=>row.last_sip_event==='BROWSER_MEDIA_PREPARED') &&
                      requestLog.every(row=>!row.pending || (row.type==='call_service' && row.service==='call' && row.destination==='701'))
                    """, timeout=6000)
                    page.evaluate("() => new Promise(resolve=>requestAnimationFrame(()=>queueMicrotask(resolve)))")
                    result = True
                elif action == "screenshot":
                    page.screenshot(path=command["path"])
                    result = True
                elif action == "stats":
                    page.wait_for_timeout(10)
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
                        "formats": formats,
                        "calls": calls,
                        "streams": files,
                        "messages": messages,
                        "errors": errors,
                        "media_connections": len(media),
                        "wire_events": wire_events,
                        "requests": page.evaluate("() => requestLog"),
                        "audio_path_observations": page.evaluate("() => audioPathObservations"),
                        "progress": page.evaluate("""() => ({starting:card._starting,
                          intent:engine._mediaIntent?.endpointId,
                          dashboardOperations:engine._dashboardOperations.size,
                          attachPending:!!engine._sessionAttachPromise,
                          ownedCallId:engine.softphoneCallIdFor(card._softphoneSnapshot?.endpoint_id),
                          pending:requestLog.filter(row=>row.pending)})"""),
                        "surface": surface,
                        "dashboard": page.evaluate("""() => window.dashboard ? {
                          owner:dashboard._owner(),pending:dashboard._pending,
                          tiles:[...dashboard._tiles.values()].map(tile=>tile.main.getAttribute('aria-label')),
                          error:dashboard._error} : null"""),
                        "control_events": page.evaluate(
                            "()=>controlEvents.filter(message=>message.type==='event'||message.success===false)"
                        ),
                        "card": page.evaluate(
                            "()=>({state:card._softphoneSnapshot?.state,callId:engine._callId,ownedCallId:engine.softphoneCallIdFor(card._softphoneSnapshot?.endpoint_id),mediaClientId:engine.mediaClientId,caller:card._softphoneSnapshot?.caller,callee:card._softphoneSnapshot?.callee,audioReady:engine._audioSession.ready,contextState:engine._audioSession.audioContext?.state,tracks:engine._audioSession.mediaStream?.getTracks().map(t=>t.readyState)||[],stats:engine._stats,video:engine.stats.video,videoActive:engine.videoActive})"
                        ),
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
        browser.close()
