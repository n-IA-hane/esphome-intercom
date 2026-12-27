"""Native HA Chromium fixture with a passive output tap and bounded MAIN stall.

The native authentication/card bootstrap follows shared_codec_chromium. No media
transport is replaced. RX evidence comes from the actual playback worklet output,
so it also works when the media WebSocket belongs to a DedicatedWorker target.
"""

import base64
from array import array
from hashlib import sha256
import math
import time
import wave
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
# The continuity fixture owns a controlled fake-file source, not microphone DSP quality.
with wave.open(wav, 'rb') as stimulus:
    stimulus_identity = {'basename': Path(wav).name, 'sha256': sha256(Path(wav).read_bytes()).hexdigest(),
        'header': {'rate': stimulus.getframerate(), 'channels': stimulus.getnchannels(),
            'sample_bytes': stimulus.getsampwidth(), 'frames': stimulus.getnframes(),
            'compression': stimulus.getcomptype()}}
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
    # Bind the real browser primitive before production code acquires this fake-file microphone.
    page.add_init_script("""(() => {
      const nativeGetUserMedia=navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
      const keys=['echoCancellation','noiseSuppression','autoGainControl'];
      const project=value=>JSON.parse(JSON.stringify(value,(key,item)=>
        key==='deviceId'||key==='groupId'?'[redacted]':item));
      const select=value=>Object.fromEntries(keys.map(key=>[key,value[key]]));
      const observation=globalThis.__voipMainStallInput={
        scope:'unprocessed controlled tone; default production DSP is outside this fixture scope',
        method:'initial native getUserMedia constraints',requests:[]};
      navigator.mediaDevices.getUserMedia=async constraints=>{
        if(!constraints?.audio)return nativeGetUserMedia(constraints);
        const audio=constraints.audio===true?{}:constraints.audio;
        const effective={...constraints,audio:{...audio,
          ...Object.fromEntries(keys.map(key=>[key,{exact:false}]))}};
        const entry={requested:project(constraints),effective:project(effective),
          other_top_level_constraints_preserved:Object.keys(constraints).filter(key=>key!=='audio')
            .every(key=>constraints[key]===effective[key]),
          other_audio_constraints_preserved:Object.keys(audio).filter(key=>!keys.includes(key))
            .every(key=>audio[key]===effective.audio[key]),
          supported:select(navigator.mediaDevices.getSupportedConstraints()),status:'requested'};
        observation.requests.push(entry);
        let stream;
        try {
          stream=await nativeGetUserMedia(effective);
          entry.native_stream=stream instanceof MediaStream;
          entry.initial_tracks=stream.getAudioTracks().map(track=>({readyState:track.readyState,
            settings:select(track.getSettings()),capabilities:select(track.getCapabilities())}));
          if(!entry.native_stream || !entry.initial_tracks.length ||
            !entry.initial_tracks.every(track=>track.readyState==='live' && keys.every(key=>track.settings[key]===false)))
            throw Error('Initial native fake microphone processing constraints were not applied');
          entry.status='acquired';
          return stream;
        } catch(error) {
          entry.status='rejected';entry.error={name:error.name,constraint:error.constraint||null};
          stream?.getTracks().forEach(track=>track.stop());
          throw error;
        }
      };
    })()""")
    errors = []
    messages = []
    formats = {}
    audio = {}
    media = set()
    document_media = set()
    closed_media = set()
    calls = {}
    passive_pcm_frames = []
    passive_settings = []
    passive_phase = 'before_stall'
    passive_started = time.monotonic()
    def write_passive():
        (output / 'PCM-RMS-OBSERVATION.json').write_text(json.dumps({
            'browser_version': browser.version, 'frames': passive_pcm_frames,
            'stimulus_identity': stimulus_identity,
            'fixture_input': page.evaluate('() => globalThis.__voipMainStallInput || null'),
            'settings': passive_settings, 'frame_limit': 2000,
            'phase_definition': 'Driver command boundary; original CDP timestamp retained independently.'}, indent=2) + '\n')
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
    passive_assets = []
    def observe_asset(response):
        asset = Path(urlsplit(response.url).path).name
        if not (asset.startswith('voip-stack-') and asset.endswith('.js')):
            return
        raw = response.body()
        passive_assets.append({'asset':asset,'sha256':sha256(raw).hexdigest(),'bytes':len(raw)})
        (output / 'SERVED-ASSETS.json').write_text(json.dumps(passive_assets,indent=2)+'\n')
    page.on('response', observe_asset)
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
            if len(passive_pcm_frames) < 2000:
                pcm = array('h', value[1:])
                if sys.byteorder != 'little':
                    pcm.byteswap()
                passive_pcm_frames.append({'direction': direction, 'frame_index': len(passive_pcm_frames),
                    'phase_at_handler': passive_phase, 'cdp_timestamp': event.get('timestamp'),
                    'handler_monotonic': time.monotonic(), 'handler_elapsed_s': time.monotonic() - passive_started,
                    'samples': len(pcm), 'rms': math.sqrt(sum(x*x for x in pcm)/len(pcm)) if pcm else 0,
                    'abs_peak': max(map(abs, pcm), default=0), 'zero_samples': sum(x==0 for x in pcm)})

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
                elif action == "audio-codec":
                    options = page.get_by_role("button", name="Options", exact=True)
                    options.click()
                    codec = page.get_by_role("combobox", name="Audio codec", exact=True)
                    codec.wait_for()
                    previous = codec.input_value()
                    if "value" in command:
                        codec.select_option(command["value"])
                    result = {"previous": previous, "value": codec.input_value(),
                              "options": codec.locator("option").all_text_contents()}
                    options.click()
                elif action == "rtc-stats":
                    result = page.evaluate("""async () => {
                      const peer=engine._ws?._rtc?.peer;
                      if(!peer?.active)return {active:false};
                      const stats=await peer.pc.getStats();
                      const rows=[...stats.values()];
                      const transport=rows.find(item=>item.type==='transport');
                      const pair=stats.get(transport?.selectedCandidatePairId);
                      const codec=type=>stats.get(rows.find(item=>item.type===type)?.codecId)?.mimeType;
                      return {active:true,mode:peer.mode,channel:peer.channel?.label,
                        txCodec:codec('outbound-rtp'),rxCodec:codec('inbound-rtp'),
                        sent:pair?.bytesSent,received:pair?.bytesReceived,time:pair?.timestamp,
                        sections:peer.pc.localDescription.sdp.split(/\\r?\\n/).filter(line=>line.startsWith('m='))
                          .map(line=>line.split(' ')[0])};
                    }""")
                elif action == "tap-playback":
                    frequency = command.get("frequency_hz", 450)
                    assert isinstance(frequency, int) and 100 <= frequency <= 3000
                    result = page.evaluate("""async frequency => {
                      const session=engine._audioSession, context=session.audioContext;
                      if(!context||!session.playbackNode)throw Error('Actual playback worklet is unavailable');
                      const code=`class ContinuityTap extends AudioWorkletProcessor {
                        constructor(){super();this.n=0;this.sum=0;this.real=0;this.imag=0;
                          this.start=0;this.width=Math.round(sampleRate/50);}
                        process(inputs){const values=inputs[0]?.[0];if(!values)return true;
                          for(let i=0;i<values.length;i++){
                            if(this.n===0)this.start=(currentFrame+i)/sampleRate;
                            const value=values[i],phase=2*Math.PI*${frequency}*this.n/sampleRate;
                            this.sum+=value*value;this.real+=value*Math.cos(phase);this.imag+=value*Math.sin(phase);
                            if(++this.n===this.width){this.port.postMessage({start:this.start,
                              end:this.start+this.width/sampleRate,samples:this.width,
                              rms:Math.sqrt(this.sum/this.width)*32768,
                              tone_ratio:this.sum?2*(this.real*this.real+this.imag*this.imag)/(this.width*this.sum):0});
                              this.n=0;this.sum=0;this.real=0;this.imag=0;}
                          }return true;
                        }}registerProcessor('continuity-output-tap',ContinuityTap);`;
                      const url=URL.createObjectURL(new Blob([code],{type:'text/javascript'}));
                      try{await context.audioWorklet.addModule(url);}finally{URL.revokeObjectURL(url);}
                      const tap=new AudioWorkletNode(context,'continuity-output-tap');
                      const sink=context.createGain();sink.gain.value=0;
                      window.outputTap={frames:[],context,tap,sink,overflow:0};
                      tap.port.onmessage=event=>{if(outputTap.frames.length<1000)outputTap.frames.push(event.data);
                        else outputTap.overflow++;};
                      session.playbackNode.connect(tap);tap.connect(sink);sink.connect(context.destination);
                      return {sampleRate:context.sampleRate,actualPlaybackNode:true};
                    }""", frequency)
                elif action == "block-main":
                    assert command["milliseconds"] in (160, 200)
                    passive_phase = 'during_stall'
                    result = page.evaluate("""milliseconds => {
                      const start=performance.now(),audioStart=outputTap.context.currentTime;
                      while(performance.now()-start<milliseconds){}
                      return {requestedMs:milliseconds,elapsedMs:performance.now()-start,
                        audioStart,audioEnd:outputTap.context.currentTime};
                    }""", command["milliseconds"])
                    passive_phase = 'after_stall'
                elif action == "tap-stats":
                    if command.get("through") is not None:
                        page.wait_for_function("time=>outputTap.frames.some(frame=>frame.end>=time)",
                            arg=command["through"], timeout=5000)
                    result = page.evaluate("""()=>({frames:outputTap.frames,overflow:outputTap.overflow,
                      contextTime:outputTap.context.currentTime})""")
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
                elif action == "snapshot":
                    result = page.evaluate("""()=>hass.callWS({type:'voip_stack/account_state',
                        device_id:window.__voipTestDeviceId,media_client_id:engine.mediaClientId})""")
                elif action == "reload":
                    before = page.evaluate("()=>engine.mediaClientId")
                    page.reload()
                    page.evaluate(bootstrap, session_identity)
                    result = {"before": before, "after": page.evaluate("()=>engine.mediaClientId"),
                              "navigation": page.evaluate("()=>performance.getEntriesByType('navigation')[0].type")}
                elif action == "add-card":
                    result = page.evaluate("""() => {
                      const sibling=document.createElement('voip-stack-card');
                      sibling.setConfig({mode:'sip_account',device_id:window.__voipTestDeviceId,name:'Second view'});
                      sibling.hass=hass;document.getElementById('card').append(sibling);
                      window.siblingCard=sibling;
                      return {mediaClientId:engine.mediaClientId};
                    }""")
                    page.wait_for_function("""()=>siblingCard._accountSnapshot?.state==='in_call'
                      && siblingCard._accountSnapshot?.call_id===card._accountSnapshot?.call_id""", timeout=5000)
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
                    settings = page.evaluate("""() => {
                      const s=engine._audioSession, t=s.mediaStream?.getAudioTracks?.()[0], g=t?.getSettings?.()||{};
                      return {sampleRate:g.sampleRate,channelCount:g.channelCount,echoCancellation:g.echoCancellation,
                        noiseSuppression:g.noiseSuppression,autoGainControl:g.autoGainControl,
                        latency:g.latency,trackEnabled:t?.enabled,trackMuted:t?.muted,
                        contextRate:s.audioContext?.sampleRate,contextTime:s.audioContext?.currentTime,
                        contextState:s.audioContext?.state};
                    }""")
                    if settings.get('trackEnabled') is not None:
                        assert all(settings.get(key) is False for key in
                            ('echoCancellation', 'noiseSuppression', 'autoGainControl')), settings
                    if len(passive_settings) < 256:
                        passive_settings.append({'elapsed_s':time.monotonic()-passive_started,'phase':passive_phase,**settings})
                    write_passive()
                    observer.check()
                    files = []
                    for (identity, direction), data in audio.items():
                        path = output / (
                            sha256(identity.encode()).hexdigest() + "-" + direction + ".pcm"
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
            try:
                write_passive()
            finally:
                browser.close()
