"""The shared production video surface fits its actual card or dashboard slot."""

import json
from pathlib import Path

import numpy as np
import pytest

from .test_frontend_popup_browser import BOOTSTRAP, popup_page as popup_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


@pytest.fixture
def video_page(popup_page):
    # Match the standards-mode HA document, including percentage auto heights.
    popup_page.route("http://phone.test/video-geometry", lambda route: route.fulfill(
        content_type="text/html", body="<!doctype html><html><body></body></html>"))
    popup_page.route("**/audio_worker_platform.mjs", lambda route: route.fulfill(
        content_type="text/javascript", body=(Path(__file__).parent / "support/audio_worker_platform.mjs").read_text()))
    popup_page.goto("http://phone.test/video-geometry")
    popup_page.evaluate(BOOTSTRAP)
    assert popup_page.evaluate("document.compatMode") == "CSS1Compat"
    return popup_page


SHOW_VIDEO = r"""async ({mode,width,height,frameWidth,frameHeight,padded})=>{
 document.body.style.cssText='margin:0;background:#000;font-family:Arial;color:white';
 phone={...phone,kind:'sip_account',endpoint_id:'browser:desk',name:'Desk',available:true,availability:'available'};
 current={...current,state:'in_call',call_id:'pixel-call',generation:7,endpoint_id:phone.endpoint_id,
  direction:'outgoing',role:'caller',caller:'Desk',callee:'Pattern',peer_name:'Pattern',
  can_control:true,can_attach_media:false,media_owner:'other',can_answer:false,
  video_active:true,parking:{enabled:true,video_supported:true}};
 const ownerPhone={...phone,state:'in_call',calls:[{id:'pixel-call',generation:7,state:'confirmed',direction:'outgoing',peer_name:'Pattern'}]};
 const send=hass.connection.sendMessagePromise;
 hass.connection.sendMessagePromise=async request=>request.type==='voip_stack/resolve_device'?phone:send(request);
 const subscribe=hass.connection.subscribeMessage;
 hass.connection.subscribeMessage=async(callback,request)=>{
   if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
   const item={callback,request,active:true};streams.push(item);
   queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[ownerPhone]}));
   return()=>{item.active=false;};
 };
 hass.states['sensor.voip_phonebook']={state:'ready',attributes:{roster_json:'[]'}};
 await import('/voip-stack-card.js');
 const holder=window.holder=document.createElement('div');
 holder.style.cssText=`position:relative;margin:20px;width:${width}px;height:${height === null ? "auto" : `${height}px`};overflow:hidden;background:#000`;
 document.body.append(holder);
 if(mode==='dashboard'){
   await import('/voip-stack-dashboard-card.js');
   const dashboard=window.dashboard=document.createElement('voip-stack-dashboard-card');
   dashboard.style.cssText='display:block;width:100%;height:100%';
   dashboard.setConfig({device_id:phone.device_id});holder.append(dashboard);root.provideHass(dashboard);
   for(let i=0;i<40&&!dashboard._phoneView?._softphoneSnapshot?.call_id;i++)await new Promise(r=>setTimeout(r,10));
   window.card=dashboard._phoneView;
 }else{
   window.card=document.createElement('voip-stack-card');
   card.style.cssText='display:block;width:100%;height:100%';
   card.setConfig({mode:'ha_softphone',device_id:phone.device_id,name:'Desk'});
   holder.append(card);root.provideHass(card);
   for(let i=0;i<40&&!card._softphoneSnapshot?.call_id;i++)await new Promise(r=>setTimeout(r,10));
 }
 const {voipStackEngine:engine}=await import('/voip-stack-engine.js?v=dev');
 window.engine=engine;
 const video=await engine._loadVideo();
 // Only media I/O is inert: the production AudioSession is already prepared,
 // and decoded frames below still enter the real receiver/canvas pipeline.
 // Server snapshots, their ordered reducer and both presenters remain real.
 const {resolveSessionFormats}=await import('/voip-stack-media-model.js?v=dev');
 const {installAudioWorkerPlatform,createAudioTransport}=await import('/audio_worker_platform.mjs');
 installAudioWorkerPlatform(globalThis,{nativePorts:true});
 const payload={tx_format:'16000:s16le:1:20',rx_format:'16000:s16le:1:20'};
 const transport=await createAudioTransport({send(){},close(){}},payload);
 await engine._audioSession.setup({capture:false,playback:false,
   transport,agreement:transport.agreement,formats:resolveSessionFormats(payload),
   microphoneAntiAlias:true},{assertCurrent(){},activate(){}});
 engine._endpointId=phone.endpoint_id;engine._deviceId=phone.device_id;
 engine._callId='pixel-call';engine._callGeneration=7;
 engine._ws=transport;
 engine.retainLocalMedia('pixel-call',phone.endpoint_id,7);engine._state='ACTIVE';
 video._callId='pixel-call';video._endpointId=phone.endpoint_id;video._active=true;video._canReceive=true;
 push({can_attach_media:true,media_owner:'self'});
 card._render();
 const source=document.createElement('canvas');source.width=frameWidth;source.height=frameHeight;
 const ctx=source.getContext('2d');ctx.fillStyle='#000';ctx.fillRect(0,0,frameWidth,frameHeight);
 const top=padded?frameHeight/4:0;
 ctx.fillStyle='#00c8ff';ctx.fillRect(0,top,frameWidth,frameHeight-top);
 ctx.fillStyle='#ed2040';ctx.fillRect(0,top,frameWidth,5);
 ctx.fillStyle='#2050ff';ctx.fillRect(0,frameHeight-5,frameWidth,5);
 ctx.fillStyle='#20ec50';ctx.fillRect(0,top,5,frameHeight-top);
 ctx.fillStyle='#ffe020';ctx.fillRect(frameWidth-5,top,5,frameHeight-top);
 ctx.strokeStyle='#fff';ctx.lineWidth=3;ctx.beginPath();ctx.arc(frameWidth/2,(top+frameHeight)/2,Math.min(frameWidth,frameHeight-top)/5,0,2*Math.PI);ctx.stroke();
 const bitmap=await createImageBitmap(source);
 video._receiver._queueDecodedFrame({bitmap,displayWidth:frameWidth,displayHeight:frameHeight,timestamp:1000,close:()=>bitmap.close()});
 return {mode,width,height,frameWidth,frameHeight,padded};
}"""

GEOMETRY = r"""() => {
 const rect=element=>element.getBoundingClientRect().toJSON();
 const e=card._els,style=getComputedStyle(e.videoCanvas);
 return {slot:rect(holder),host:rect(card),card:rect(e.card),canvas:rect(e.videoCanvas),
   objectFit:style.objectFit,objectPosition:style.objectPosition,
   intrinsic:{width:e.videoCanvas.width,height:e.videoCanvas.height},hangup:rect(e.hangupBtn),
   toolbar:rect(e.hangupBtn.parentElement),
   actions:[...e.runtimeControls.querySelectorAll('button')].filter(b=>!b.hidden&&b.getBoundingClientRect().width)
     .map(b=>({label:b.getAttribute('aria-label'),rect:rect(b)})),mics,services};
}"""

def show_video(page, presenter, slot, frame, *, padded=False):
    page.set_viewport_size({"width": 720, "height": 720})
    page.evaluate(SHOW_VIDEO, {"mode": presenter, "width": slot[0], "height": slot[1],
        "frameWidth": frame[0], "frameHeight": frame[1], "padded": padded})
    page.wait_for_function("card?._els.card.classList.contains('video-active') && engine._video.visible")
    assert page.evaluate("""() => {
      const state=engine.softphoneStateFor({endpoint_id:phone.endpoint_id});
      return state.call_id==='pixel-call' && state.generation===7 &&
        state.can_attach_media===true && state.media_owner==='self' &&
        card._softphoneSnapshot.call_id===state.call_id &&
        engine.documentMediaAuthorized(state.call_id,state.endpoint_id);
    }""")
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    return page.evaluate(GEOMETRY)


def media_pixels(page, path):
    from PIL import Image
    page.locator("voip-stack-card canvas.video-canvas").screenshot(path=str(path),
        style=".video-shade,.card > :not(.video-canvas){visibility:hidden!important}")
    pixels = np.asarray(Image.open(path).convert("RGB"))
    # Saturated frame colors exclude the native HA card's grey border.
    colored = (pixels.max(axis=2).astype(int) - pixels.min(axis=2).astype(int) > 85) & (pixels.max(axis=2) > 100)
    ys, xs = np.where(colored)
    assert len(xs), "The production receiver did not paint its decoded frame"
    return pixels, {"x": int(xs.min()), "y": int(ys.min()),
        "width": int(xs.max() - xs.min() + 1), "height": int(ys.max() - ys.min() + 1)}


@pytest.mark.parametrize("presenter", ["card", "dashboard"])
@pytest.mark.parametrize("slot", [(240, 240), (500, 220), (500, 440)])
@pytest.mark.parametrize("frame", [(640, 360), (320, 240), (240, 425), (240, 240)])
def test_decoded_video_centers_without_cropping_inside_its_visible_slot(video_page, tmp_path, presenter, slot, frame):
    page = video_page
    geometry = show_video(page, presenter, slot, frame)
    page.screenshot(path=str(tmp_path / "controls.png"))
    pixels, content = media_pixels(page, tmp_path / "media.png")
    (tmp_path / "geometry.json").write_text(json.dumps({"geometry": geometry, "content": content}, indent=2))
    viewport, canvas = geometry["slot"], geometry["canvas"]
    assert geometry["card"]["height"] <= viewport["height"] + 1
    assert canvas["right"] <= viewport["right"] + 1 and canvas["bottom"] <= viewport["bottom"] + 1
    assert geometry["objectFit"] == "contain" and geometry["objectPosition"] == "50% 50%"
    assert geometry["intrinsic"] == {"width": frame[0], "height": frame[1]}
    assert abs(canvas["x"] + content["x"] + content["width"] / 2 - (viewport["x"] + viewport["width"] / 2)) <= 1.5
    # The actual toolbar occludes the bottom of the card. Center the complete
    # decoded frame in the region above it, including on narrow HA slots.
    toolbar = geometry["toolbar"]
    assert abs(canvas["bottom"] - toolbar["top"]) <= 1.5
    frame_top = canvas["y"] + content["y"]
    frame_bottom = frame_top + content["height"]
    assert abs((frame_top - canvas["top"]) - (toolbar["top"] - frame_bottom)) <= 2
    assert abs((frame_top + frame_bottom) / 2 - (canvas["top"] + toolbar["top"]) / 2) <= 1.5
    scale = min(canvas["width"] / frame[0], canvas["height"] / frame[1])
    assert abs(content["width"] - frame[0] * scale) <= 2
    assert abs(content["height"] - frame[1] * scale) <= 2
    # The white source circle is an independent check against aspect stretching.
    center = pixels[int(content["y"] + content["height"] * .2):int(content["y"] + content["height"] * .8),
                    int(content["x"] + content["width"] * .2):int(content["x"] + content["width"] * .8)]
    ys, xs = np.where(center.min(axis=2) > 200)
    assert len(xs) and abs((xs.max() - xs.min()) - (ys.max() - ys.min())) <= 2
    hangup = geometry["hangup"]
    assert hangup["width"] == 48 and hangup["left"] >= viewport["left"]
    assert hangup["bottom"] <= viewport["bottom"] + 1
    assert all(action["rect"]["left"] >= hangup["right"] for action in geometry["actions"])
    assert geometry["mics"] == 0


@pytest.mark.parametrize("presenter", ["card", "dashboard"])
def test_video_auto_height_keeps_the_existing_280px_fallback(video_page, presenter):
    geometry = show_video(video_page, presenter, (500, None), (320, 240))
    assert 280 <= geometry["card"]["height"] <= 282
    assert geometry["slot"]["height"] >= geometry["card"]["height"]


@pytest.mark.parametrize("presenter", ["card", "dashboard"])
def test_encoded_black_padding_is_preserved_instead_of_cropped_to_fake_centering(video_page, tmp_path, presenter):
    page = video_page
    geometry = show_video(page, presenter, (500, 440), (320, 240), padded=True)
    pixels, content = media_pixels(page, tmp_path / "encoded-padding.png")
    source = page.evaluate("() => [...card._els.videoCanvas.getContext('2d').getImageData(160,20,1,1).data]")
    assert source[:3] == [0, 0, 0]
    assert geometry["intrinsic"] == {"width": 320, "height": 240}
    assert content["y"] + content["height"] / 2 > pixels.shape[0] / 2 + 40


@pytest.mark.parametrize("presenter", ["card", "dashboard"])
@pytest.mark.parametrize("slot", [(320, 216), (320, 240), (500, 440)])
def test_small_video_slot_keeps_only_the_left_handset_as_hangup(video_page, presenter, slot, tmp_path):
    page = video_page
    page.evaluate("current={...current,send_video:true,video_camera_send_enabled:true}")
    geometry = show_video(page, presenter, slot, (640, 360))
    # This geometry case starts with an active camera. Account preference alone
    # does not enable capture in an established call: the production control
    # correctly reflects the media engine's effective camera state.
    page.evaluate("""() => {
      engine._video._cameraEnabled=true;card._render();
      const call=hass.callService;
      hass.callService=async(domain,service,data)=>{
        const result=await call(domain,service,data);
        if(domain==='voip_stack'&&service==='set_send_video'){
          engine._video._cameraEnabled=Boolean(data.send_video);
        }
        return result;
      };
    }""")
    page.evaluate("""() => {
      window.hangups=0; window.parks=[]; card._hangup=()=>hangups++;
      const send=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async request=>{
        if(request.type==='call_service'&&request.domain==='voip_stack'&&request.service==='park'){
          parks.push(request);return {};
        }
        return send(request);
      };
    }""")
    phone = page.locator("voip-stack-card")
    controls = page.locator("voip-stack-dashboard-card") if presenter == "dashboard" else phone
    # The informational labels ignore pointer events; exercise actual screen
    # clicks rather than waiting for the labels themselves to become targets.
    for label in (phone.locator(".hangup-peer"), phone.locator(".hangup-duration")):
        box = label.bounding_box()
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        assert page.evaluate("hangups") == 0
    for index, label in enumerate(("Options", "Options", "Keypad", "Contacts", "Park call")):
        controls.get_by_role("button", name=label, exact=True).click()
        if label == "Options":
            assert page.evaluate("card._settingsOpen") is (index == 0)
            if index == 0:
                checkbox = controls.get_by_role("checkbox", name="Send Camera", exact=True)
                assert checkbox.is_checked()
                def inspect():
                    return page.evaluate("""() => {
                      const rect=e=>e?.getBoundingClientRect().toJSON();
                      const deep=(x,y)=>{let e=document.elementFromPoint(x,y),path=[];while(e){path.push({tag:e.localName,id:e.id,class:e.className});const next=e.shadowRoot?.elementFromPoint(x,y);if(!next||next===e)break;e=next;}return path;};
                      const e=card._els,b=e.videoCameraCheckbox,r=b.getBoundingClientRect(),label=b.labels?.[0],l=label?.getBoundingClientRect();
                      return {slot:rect(holder),card:rect(e.card),settings:rect(e.settingsPanel),checkbox:rect(b),label:rect(label),checked:b.checked,
                        checkboxHit:deep(r.x+r.width/2,r.y+r.height/2),labelHit:l?deep(l.x+l.width/2,l.y+l.height/2):[],
                        dashboard:typeof dashboard==='undefined'?null:{header:rect(dashboard.shadowRoot.querySelector('.dashboard-header')),phoneHost:rect(dashboard._els.phoneHost),headerHeight:dashboard.shadowRoot.querySelector('.dashboard-header').clientHeight,phoneHeight:dashboard._els.phoneHost.clientHeight,scrollHeight:dashboard._els.card.scrollHeight,clientHeight:dashboard._els.card.clientHeight},
                        cardDOM:card.shadowRoot.innerHTML,dashboardDOM:typeof dashboard==='undefined'?null:dashboard.shadowRoot.innerHTML};
                    }""")
                before = inspect()
                print(json.dumps({k:v for k,v in before.items() if not k.endswith('DOM')}))
                (tmp_path / 'options-before.json').write_text(json.dumps(before, indent=2))
                page.screenshot(path=str(tmp_path / 'options-before.png'))
                # Wheel over this surface as a user would. A control visible
                # only through a clipped strip is not a reachable option row.
                area = before["slot"]
                page.mouse.move(area["x"] + area["width"] / 2, area["bottom"] - 24)
                for _ in range(8):
                    state = inspect()
                    box, label_box = state["checkbox"], state["label"]
                    if all(area["top"] <= item["top"] and item["bottom"] <= area["bottom"]
                           for item in (box, label_box)):
                        break
                    page.mouse.wheel(0, 100)
                    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                try:
                    checkbox.uncheck(timeout=1000)
                    state = inspect()
                    assert all(area["top"] <= item["top"] and item["bottom"] <= area["bottom"]
                               for item in (state["checkbox"], state["label"]))
                finally:
                    (tmp_path / 'options-after.json').write_text(json.dumps(inspect(), indent=2))
                    page.screenshot(path=str(tmp_path / 'options-after.png'))
                assert not checkbox.is_checked()
                assert page.evaluate("services.filter(item=>item.service==='set_send_video'&&item.data?.send_video===false).length") == 1
        if label in ("Keypad", "Contacts"):
            assert page.evaluate("card._keypadOpen()") is (label == "Keypad")
        assert page.evaluate("hangups") == 0
        assert page.evaluate("services.filter(item=>item.service==='hangup').length") == 0
    assert page.evaluate("parks.length") == 1
    assert page.evaluate("parks[0].service_data") == {
        "device_id": "desk-device", "call_id": "pixel-call", "expected_generation": 7}
    phone.get_by_role("button", name="Hang up call", exact=True).click()
    assert page.evaluate("hangups") == 1
    assert geometry["hangup"]["width"] == 48


@pytest.mark.parametrize("presenter", ["card", "dashboard"])
def test_video_region_follows_measured_toolbar_and_slot_resize(video_page, tmp_path, presenter):
    page = video_page
    show_video(page, presenter, (500, 440), (640, 360))
    # A theme can change the actual bar height without resizing the card.
    page.evaluate("card._els.hangupBtn.parentElement.style.height='73px'")
    page.wait_for_function("Math.abs(card._els.videoCanvas.getBoundingClientRect().bottom - card._els.hangupBtn.parentElement.getBoundingClientRect().top)<1.5")
    for width, height in ((500, 440), (240, 240), (500, 220)):
        page.evaluate("([width,height])=>{holder.style.width=`${width}px`;holder.style.height=`${height}px`}", [width, height])
        page.wait_for_function("([width,height])=>Math.abs(card.getBoundingClientRect().width-width)<3 && Math.abs(card.getBoundingClientRect().height-height)<3", arg=[width, height])
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        geometry = page.evaluate(GEOMETRY)
        _, content = media_pixels(page, tmp_path / f"resized-{width}x{height}.png")
        canvas, toolbar = geometry["canvas"], geometry["toolbar"]
        assert toolbar["height"] == 73
        assert abs(canvas["bottom"] - toolbar["top"]) <= 1.5
        assert abs(canvas["top"] + content["y"] + content["height"] / 2 - (canvas["top"] + toolbar["top"]) / 2) <= 1.5
        assert geometry["hangup"]["width"] == 48
        assert geometry["card"]["height"] <= geometry["slot"]["height"] + 1
        assert geometry["mics"] == 0


@pytest.fixture
def native_options_page():
    """Use native HA card geometry and classic scrollbars around production UI."""
    import shutil
    from playwright.sync_api import sync_playwright
    from .test_frontend_popup_browser import FRONT

    with sync_playwright() as runner:
        browser = runner.chromium.launch(
            executable_path=shutil.which("chromium"), headless=True,
            ignore_default_args=["--hide-scrollbars"],
        )
        context = browser.new_context(
            viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
        )
        page = context.new_page()
        page.set_default_timeout(2000)

        def serve(route):
            name = route.request.url.split("/")[-1].split("?")[0]
            source = FRONT / name
            route.fulfill(
                content_type="text/javascript" if source.is_file() else "text/html",
                body=source.read_text() if source.is_file() else
                '<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><body></body>',
            )

        page.route("http://phone.test/**", serve)
        page.goto("http://phone.test/")
        page.evaluate(BOOTSTRAP)
        # HA's adopted host styles animate all properties by default. A plain
        # undefined ha-card hides the responsive-padding/scroll-owner race.
        page.evaluate("""() => {
          const sheet=new CSSStyleSheet();
          sheet.replaceSync(`:host {
            background:var(--ha-card-background,var(--card-background-color,white));
            box-sizing:border-box;border-width:var(--ha-card-border-width,1px);
            border-style:solid;border-color:var(--divider-color,#e0e0e0);
            border-radius:var(--ha-card-border-radius,12px);color:var(--primary-text-color);
            transition:0.3s ease-out;display:block;position:relative;
          }`);
          customElements.define('ha-card',class extends HTMLElement {
            constructor(){super();const shadow=this.attachShadow({mode:'open'});
              shadow.adoptedStyleSheets=[sheet];shadow.append(document.createElement('slot'));}
          });
        }""")
        try:
            yield page
        finally:
            browser.close()


MOUNT_NATIVE_OPTIONS = r"""async height => {
 document.body.style.cssText='margin:0;font:14px/20px Arial';
 phone={...phone,kind:'sip_account',name:'Desk',available:true,availability:'available'};
 current={...current,can_control:true,can_attach_media:false,ha_client_supported:true,
   video_camera_send_enabled:true,send_video:true,paging_groups:[],queue_states:[]};
 hass.services={voip_stack:{set_phone_settings:{},set_phone_memberships:{}}};
 const subscribe=hass.connection.subscribeMessage;
 hass.connection.subscribeMessage=async(callback,request)=>{
   if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
   const item={callback,request,active:true};streams.push(item);
   queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[{...phone,state:'idle',calls:[]}]}));
   return()=>{item.active=false;};
 };
 await import('/voip-stack-card.js');await import('/voip-stack-dashboard-card.js');
 const holder=window.optionsHolder=document.createElement('main');
 holder.style.cssText=`margin:80px 8px 0;width:374px;height:${height}px`;
 document.body.append(holder);
 const tail=document.createElement('div');tail.style.height='24px';document.body.append(tail);
 const dashboard=window.optionsDashboard=document.createElement('voip-stack-dashboard-card');
 dashboard.setConfig({device_id:phone.device_id});holder.append(dashboard);root.provideHass(dashboard);
 for(let i=0;i<40&&!dashboard._phoneView?._softphoneSnapshot;i++)await new Promise(resolve=>setTimeout(resolve,10));
 if(!dashboard._phoneView?._softphoneSnapshot)throw Error('Production Dashboard did not bind its phone');
 window.optionsPhone=dashboard._phoneView;
 window.optionsScroll=()=>({inner:optionsPhone._els.card.scrollTop,outer:dashboard._els.card.scrollTop,
   maximum:dashboard._els.card.scrollHeight-dashboard._els.card.clientHeight,windowY:scrollY,
   cardY:dashboard._els.card.getBoundingClientRect().y});
}"""


def test_dashboard_first_touch_uses_the_final_options_scroll_surface(native_options_page, tmp_path):
    """The first real swipe must use the same owner as a later identical swipe."""
    page = native_options_page
    page.evaluate(MOUNT_NATIVE_OPTIONS, 888)
    options = page.locator("voip-stack-dashboard-card .dashboard-header .options")
    options.click()
    # Calibrate an ordinary external slot near its content's overflow threshold,
    # then return to idle. No layout read occurs after the next gear tap.
    page.wait_for_timeout(400)
    page.evaluate("""() => {
      const e=optionsDashboard._els;
      optionsHolder.style.height=`${e.phoneHost.getBoundingClientRect().height+
        e.card.querySelector('.dashboard-header').getBoundingClientRect().height-6}px`;
    }""")
    options.click()
    page.wait_for_function("optionsPhone._els.card.clientHeight===0")
    gesture = page.evaluate("""() => {
      scrollTo(0,0);const button=optionsDashboard._els.options.getBoundingClientRect();
      const outer=optionsDashboard._els.card.getBoundingClientRect();
      return {button:{x:button.x+button.width/2,y:button.y+button.height/2},
        x:outer.right-35,startY:Math.min(outer.bottom-75,innerHeight-100),endY:outer.top+160};
    }""")
    session = page.context.new_cdp_session(page)
    result = {}
    try:
        session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [gesture["button"]]})
        session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        for index in (1, 2):
            session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [
                {"x": gesture["x"], "y": gesture["startY"], "id": 1}]})
            for step in range(1, 13):
                page.wait_for_timeout(20)
                y = gesture["startY"] + (gesture["endY"]-gesture["startY"])*step/12
                session.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [
                    {"x": gesture["x"], "y": y, "id": 1}]})
            session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
            page.wait_for_timeout(400)
            result[str(index)] = page.evaluate("optionsScroll()")
        assert result["1"]["maximum"] > 0
        assert result["1"]["outer"] > 0, result
        assert result["1"]["windowY"] == 0, result
        assert result["1"]["inner"] == 0, result
        assert page.evaluate("mics") == 0
    finally:
        (tmp_path / "first-options-touch.json").write_text(json.dumps(result, indent=2))
        session.detach()


def test_dashboard_wheel_uses_its_ancestor_and_standalone_keeps_document_handoff(native_options_page, tmp_path):
    """Native wheel chaining serves the Dashboard; standalone boundary still exits."""
    page = native_options_page
    page.evaluate(MOUNT_NATIVE_OPTIONS, 400)
    page.locator("voip-stack-dashboard-card .dashboard-header .options").click()
    page.wait_for_timeout(400)
    position = page.evaluate("""() => {
      const r=optionsPhone._els.settingsPanel.getBoundingClientRect();
      return {x:r.right-20,y:r.top+50};
    }""")
    page.mouse.move(position["x"], position["y"])
    page.mouse.wheel(0, 180)
    page.wait_for_timeout(300)
    dashboard = page.evaluate("optionsScroll()")
    try:
        assert dashboard["outer"] > 100, dashboard
        assert dashboard["inner"] == 0 and dashboard["windowY"] == 0, dashboard
        # Exercise the same production card outside a Dashboard, at its bottom.
        page.evaluate("""() => {
          optionsHolder.remove();scrollTo(0,0);
          const c=window.standaloneOptions=document.createElement('voip-stack-card');
          c.style.cssText='display:block;width:374px;height:400px';
          c.setConfig({mode:'ha_softphone',device_id:phone.device_id});document.body.append(c);root.provideHass(c);
          const tail=document.createElement('div');tail.style.height='1600px';document.body.append(tail);
        }""")
        page.wait_for_function("standaloneOptions._softphoneSnapshot?.state==='idle'")
        page.locator("voip-stack-card").get_by_role("button", name="Options", exact=True).click()
        page.wait_for_timeout(400)
        position = page.evaluate("""() => {
          const c=standaloneOptions._els.card;c.scrollTop=c.scrollHeight-c.clientHeight;
          scrollTo(0,0);const r=c.getBoundingClientRect();
          window.standaloneWheelPrevented=null;
          c.addEventListener('wheel',event=>setTimeout(()=>standaloneWheelPrevented=event.defaultPrevented,0),{once:true});
          return{x:r.right-20,y:r.bottom-40,viewportWidth:innerWidth,viewportHeight:innerHeight};
        }""")
        assert 0 < position["x"] < position["viewportWidth"], position
        assert 0 < position["y"] < position["viewportHeight"], position
        page.mouse.move(position["x"], position["y"])
        page.mouse.wheel(0, 180)
        page.wait_for_function("scrollY>100 && standaloneWheelPrevented!==null")
        assert page.evaluate("standaloneWheelPrevented") is True
        assert page.evaluate("mics") == 0
    finally:
        (tmp_path / "options-wheel.json").write_text(json.dumps({"dashboard": dashboard,
            "windowY": page.evaluate("scrollY"),
            "standaloneWheelPrevented": page.evaluate("globalThis.standaloneWheelPrevented")}, indent=2))
