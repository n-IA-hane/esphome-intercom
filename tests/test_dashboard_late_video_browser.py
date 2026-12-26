"""The remote phone may start video after answering the Dashboard in audio."""

import pytest

from .test_frontend_popup_browser import (
    popup_page as popup_page,
    publish_camera_media,
    retire_camera_media,
    setup_camera_sender,
)
from .test_browser_video_lifecycle import encoded_picture, outgoing_center

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


def mount_dashboard(page, request, encoding):
    page.set_default_timeout(4000)
    peer = setup_camera_sender(page, request, encoding=encoding)
    page.evaluate("""async()=>{
      await import('/voip-stack-card.js');
      await import('/voip-stack-dashboard-card.js');
      phone={...phone,kind:'sip_account',state:'idle',availability:'available',calls:[]};
      current={...current,can_control:true,send_video:false,video_camera_send_enabled:true,direction:'outgoing'};
      const target={endpoint_id:'phone',device_id:'sip-phone',name:'Phone',extension:'104',
        kind:'sip_account',state:'idle',availability:'available',calls:[]};
      const rpc=hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise=async req=>{
        if(req.type==='voip_stack/resolve_device')return phone;
        if(req.type==='call_service' && req.service==='call'){
          window.call=req.service_data;
          return new Promise(resolve=>{window.finish=resolve});
        }
        return rpc(req);
      };
      const subscribe=hass.connection.subscribeMessage;
      hass.connection.subscribeMessage=async(callback,request)=>{
        if(request.type!=='voip_stack/subscribe_phone_states')return subscribe(callback,request);
        const item={callback,request,active:true};streams.push(item);
        queueMicrotask(()=>callback({kind:'snapshot',revision:1,phones:[phone,target]}));return()=>{item.active=false};
      };
      window.dashboard=document.createElement('voip-stack-dashboard-card');
      dashboard.setConfig({device_id:phone.device_id});document.body.append(dashboard);root.provideHass(dashboard);
    }""")
    page.wait_for_function("dashboard._phoneView?._accountSnapshot?.endpoint_id===phone.endpoint_id")
    return peer


def originate(page, send_camera, *, view=None):
    page.evaluate("window.call=null")
    page.evaluate("enabled=>__voipStackEngine.setCameraSendPreference(enabled)", send_camera)
    (view or page).get_by_role("button", name="Phone, 104", exact=False).click()
    page.wait_for_function("!!window.call")
    assert page.evaluate("call.receive_video")
    assert page.evaluate("call.send_video") is send_camera


def start_outgoing(page, peer, call_id, generation, send_camera, *, late=True):
    originate(page, send_camera)
    publish_camera_media(page, peer, call_id, generation, send=False, receive=False)
    if late:
        page.evaluate("""()=>{
          push({state:'in_call',media_prepared:false,video_direction:'inactive',video_negotiated:false});
          finish({response:current});
        }""")
        page.wait_for_function("!dashboard._pending")
    peer["contracts"][call_id] = (send_camera, True)
    page.evaluate(
        """({send,late})=>{
      push({state:'in_call',media_prepared:false,send_video:send,video_active:true,
        video_negotiated:true,video_direction:send?'sendrecv':'recvonly'});
      if(!late)finish({response:current});
    }""",
        {"send": send_camera, "late": late},
    )
    page.wait_for_function("!dashboard._pending && __voipStackEngine._video?.active")


@pytest.mark.parametrize("send_camera", [False, True])
@pytest.mark.parametrize("encoding", ["VP8", "H264", "JPEG"])
@pytest.mark.parametrize("late", [False, True], ids=["video-answer", "audio-then-video"])
def test_dashboard_receives_phone_video_independently_of_its_camera(
    popup_page, request, send_camera, encoding, late
):
    page = popup_page
    peer = mount_dashboard(page, request, encoding)
    call_id = "sip-camera"
    start_outgoing(page, peer, call_id, 16, send_camera, late=late)
    assert show_remote(page, peer, call_id, encoding)[0] > 200
    if send_camera:
        page.wait_for_function("__voipStackEngine._video.stats.sent>=2")
        packet = next(frame for frame in peer["packets"][call_id] if frame[1] & 1)
        red, green, blue = outgoing_center(packet, encoding)
        assert green > 180 and red < 50 and blue < 50
    else:
        assert not peer["packets"][call_id]
    assert page.evaluate("cameraRequests") == int(send_camera)
    assert page.evaluate("cameraAudioReady.length") == 1
    retire_camera_media(page, peer, call_id)


def show_remote(page, peer, call_id, encoding, color="red"):
    peer["video"][call_id].send(b"\x01\x01\x00\x00\x00\x01" + encoded_picture(encoding, color))
    page.wait_for_function("dashboard._els.card.classList.contains('video-mode')")
    return page.evaluate(
        "Array.from(dashboard._phoneView._els.videoCanvas.getContext('2d').getImageData(80,60,1,1).data)"
    )


@pytest.mark.parametrize(
    "offer,answer", [(False, "Answer"), (True, "Answer audio only"), (True, "Answer with video")]
)
def test_dashboard_answers_sip_phone_and_keeps_remote_video_independent(popup_page, request, offer, answer):
    page = popup_page
    peer = mount_dashboard(page, request, "JPEG")
    page.evaluate(
        """offer=>{
      const service=hass.callService;
      hass.callService=async(domain,action,data)=>{
        await service(domain,action,data);
        if(action==='answer')await new Promise(resolve=>{window.finishAnswer=resolve;});
      };
      __voipStackEngine.setCameraSendPreference(true);
      push({state:'ringing',call_id:'incoming-phone',generation:17,dial_id:3,
        direction:'incoming',caller:'Phone',video_offered:offer,can_answer:true});
      const call={id:current.call_id,generation:17,state:'early',direction:'incoming',peer_name:'Phone'};
      for(const row of streams)if(row.active && row.request.type==='voip_stack/subscribe_phone_states')
        row.callback({kind:'delta',revision:2,phones:[{...phone,state:'ringing',calls:[call]}]});
    }""",
        offer,
    )
    page.get_by_role("button", name=answer, exact=True).click()
    page.wait_for_function("!!window.finishAnswer")
    send = answer == "Answer with video"
    assert page.evaluate("services.find(x=>x.service==='answer').data.send_video") is send
    call_id = "incoming-phone"
    publish_camera_media(page, peer, call_id, 17, state="ringing", send=send, receive=offer)
    page.evaluate("()=>{push({state:'in_call',media_prepared:false});finishAnswer()}")
    page.wait_for_function("!dashboard._pending")
    if not offer:
        peer["contracts"][call_id] = (False, True)
        page.evaluate("push({video_active:true,video_negotiated:true,video_direction:'recvonly'})")
        page.wait_for_function("__voipStackEngine._video?.active")
    assert show_remote(page, peer, call_id, "JPEG")[0] > 200
    assert page.evaluate("cameraRequests") == int(send)
    assert bool(peer["packets"][call_id]) is send
    retire_camera_media(page, peer, call_id)


def test_failed_camera_keeps_video_and_redial_acquires_fresh_sender(popup_page, request):
    page = popup_page
    peer = mount_dashboard(page, request, "VP8")
    page.evaluate("""()=>{
      window.denied=0;
      navigator.mediaDevices.getUserMedia=async options=>{
        if(!denied++){throw new DOMException('Camera denied','NotAllowedError')}
        return cameraHarness.capture(options);
      };
    }""")
    for generation, color in [(20, "red"), (21, "blue")]:
        call_id = f"camera-{generation}"
        start_outgoing(page, peer, call_id, generation, True)
        assert not page.evaluate("__voipStackEngine._video.visible")
        pixel = show_remote(page, peer, call_id, "VP8", color)
        if generation == 20:
            page.wait_for_function("denied===1")
            assert pixel[0] > 200 and pixel[2] < 30
            assert not peer["packets"][call_id]
        else:
            assert pixel[2] > 200 and pixel[0] < 30
            page.wait_for_function("__voipStackEngine._video.stats.sent>=2")
            assert peer["packets"][call_id]
        assert page.evaluate("__voipStackEngine._audioSession.ready")
        retire_camera_media(page, peer, call_id)


@pytest.mark.parametrize("send_camera", [False, True])
def test_standalone_answer_preserves_camera_consent_when_phone_later_adds_video(
    popup_page, request, send_camera
):
    """The compact SIP card uses the document preference for its single Answer action."""
    page = popup_page
    page.set_default_timeout(4000)
    peer = setup_camera_sender(page, request, encoding="VP8")
    page.evaluate(
        """async enabled=>{
      await import('/voip-stack-card.js');
      __voipStackEngine.setCameraSendPreference(enabled);
      const service=hass.callService;
      hass.callService=async(domain,action,data)=>{
        await service(domain,action,data);
        if(action==='answer')await new Promise(resolve=>{window.finishAnswer=resolve;});
      };
      window.card=document.createElement('voip-stack-card');
      card.setConfig({mode:'sip_account',device_id:phone.device_id});
      root.shadowRoot.append(card);root.provideHass(card);
    }""",
        send_camera,
    )
    page.wait_for_function("card._accountSnapshot?.endpoint_id===phone.endpoint_id")
    page.evaluate("""push({state:'ringing',call_id:'incoming-audio',generation:18,dial_id:4,
        direction:'incoming',caller:'Phone',video_offered:false,can_answer:true,
        can_control:true,video_camera_send_enabled:true})""")
    button = page.get_by_role("button", name="Answer", exact=True)
    button.wait_for(state="visible")
    bounds = button.bounding_box()
    page.mouse.click(bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
    page.wait_for_function("!!window.finishAnswer")
    assert page.evaluate("services.find(x=>x.service==='answer').data.send_video") is send_camera
    call_id = "incoming-audio"
    publish_camera_media(page, peer, call_id, 18, state="ringing", send=False, receive=False)
    page.evaluate("()=>{push({state:'in_call',media_prepared:false});finishAnswer()}")
    page.wait_for_function("!card._starting")
    assert page.evaluate("cameraRequests===0")
    peer["contracts"][call_id] = (send_camera, True)
    page.evaluate(
        "send=>push({send_video:send,video_active:true,video_negotiated:true,video_direction:send?'sendrecv':'recvonly'})",
        send_camera,
    )
    page.wait_for_function("__voipStackEngine._video?.active")
    peer["video"][call_id].send(b"\x01\x01\x00\x00\x00\x01" + encoded_picture("VP8", "red"))
    page.wait_for_function("!card._els.videoCanvas.hidden")
    assert page.evaluate("card._els.videoCanvas.getContext('2d').getImageData(80,60,1,1).data[0]>200")
    if send_camera:
        page.wait_for_function("__voipStackEngine._video.stats.sent>=2")
    assert bool(peer["packets"][call_id]) is send_camera
    assert page.evaluate("cameraRequests") == int(send_camera)
    retire_camera_media(page, peer, call_id)


@pytest.mark.parametrize("second_view", [False, True])
@pytest.mark.parametrize("preview", [False, True])
def test_send_only_camera_never_replaces_dashboard_contacts(popup_page, request, second_view, preview):
    """The account contract can precede the peer's SIP capability refresh."""
    import json

    page = popup_page
    peer = mount_dashboard(page, request, "JPEG")
    if second_view:
        page.evaluate("""() => {
          window.second = document.createElement('voip-stack-dashboard-card');
          second.setConfig({device_id:phone.device_id});
          document.body.append(second); root.provideHass(second);
        }""")
        page.wait_for_function("second._phoneView?._accountSnapshot?.endpoint_id===phone.endpoint_id")
    page.evaluate("""preview => {
      window.views = [dashboard,window.second].filter(Boolean);
      window.videoEntries = [];
      window.previewLoads = 0;
      window.loadCardHelpers = () => { previewLoads++; return new Promise(()=>{}); };
      if (preview) hass.states['camera.preview']={state:'idle'};
      for(const view of views) {
        const card = view._phoneView;
        card._availableDevices.push({endpoint_id:'phone',device_id:'sip-phone',name:'Phone',
          ...(preview ? {camera_entity_id:'camera.preview',capabilities:['audio','camera_preview']} :
            {capabilities:['audio','video'],sip_video_codec:'jpeg'})});
        card.addEventListener('voip-presentation-changed', event => {
          if (event.detail.video) videoEntries.push(__voipStackEngine._video?.stats.rendered || 0);
        });
      }
    }""", preview)
    call_id = "send-only"
    originate(page, True, view=page.locator("voip-stack-dashboard-card").first)
    publish_camera_media(page, peer, call_id, 27, send=False, receive=False)
    peer["contracts"][call_id] = (True, False)
    page.evaluate("""() => {
      push({state:'in_call', target_device_id:'sip-phone',peer_name:'Phone',
        media_prepared:false, send_video:true, video_negotiated:true, video_active:true,
        video_direction:'sendonly'});
      finish({response:current});
    }""")
    page.wait_for_function("__voipStackEngine._video?.stats.sent >= 2")
    page.evaluate("""() => {
      for (const d of views) {
        d._phoneView._availableDevices.find(p=>p.device_id==='sip-phone').capabilities.push('video');
        d._phoneView._render();
      }
    }""")
    assert page.evaluate("videoEntries") == []
    assert page.evaluate("previewLoads") == 0
    assert page.evaluate("views.every(v=>!v._els.scroller.hidden && v._phoneView._els.videoCanvas.hidden)")
    assert page.evaluate("cameraRequests") == 1
    # A later bidirectional update keeps the same sender but does not show
    # anything until the receiver decodes and paints the first remote image.
    peer["video"][call_id].send(json.dumps({
        "type": "media_update", "media_generation": 1, "direction": "sendrecv",
        "can_send": True, "can_receive": True, "camera_send_enabled": True,
        "send": {"encoding": "JPEG", "codec": "jpeg", "clock_rate": 90000, "max_framerate": 10},
        "receive": {"encoding": "JPEG", "codec": "jpeg", "clock_rate": 90000},
    }))
    page.evaluate("push({video_direction:'sendrecv'})")
    page.wait_for_function("__voipStackEngine._video._canReceive")
    assert page.evaluate("videoEntries") == []
    assert show_remote(page, peer, call_id, "JPEG")[0] > 200
    assert page.evaluate("videoEntries.every(n=>n>0) && videoEntries.length>0")
    assert page.evaluate("views.filter(v=>v._els.card.classList.contains('video-mode')).length") == 1
    assert page.evaluate("cameraRequests") == 1
    retire_camera_media(page, peer, call_id)


@pytest.mark.parametrize("change", ["new-call", "new-generation", "sendonly"])
def test_dashboard_hides_previous_frame_before_audio_or_video_handoff(popup_page, request, change):
    """The account stream can change while a previous decoder still owns the canvas."""
    page = popup_page
    peer = mount_dashboard(page, request, "JPEG")
    start_outgoing(page, peer, "first", 31, False)
    assert show_remote(page, peer, "first", "JPEG")[0] > 200
    # Observe the synchronous presentation, before the next audio socket
    # attaches or the direction-only video update arrives on the media WS.
    hidden = page.evaluate("""change=>{
      push({call_id:change==='new-call'?'next':'first',generation:change==='new-generation'?32:31,
        video_direction:change==='sendonly'?'sendonly':'recvonly',video_active:true,
        video_negotiated:true,can_attach_media:true,media_owner:'self'});
      return dashboard._phoneView._els.videoCanvas.hidden && !dashboard._els.card.classList.contains('video-mode')
        && !dashboard._els.scroller.hidden;
    }""", change)
    assert hidden
    retire_camera_media(page, peer, "first")


@pytest.mark.parametrize("handoff", [False, True])
def test_dashboard_pending_audio_camera_never_opens_an_empty_video_view(popup_page, handoff):
    from .test_dashboard_transfer_surface_browser import mount_active_call

    page = popup_page
    mount_active_call(page, True)
    page.evaluate("""() => {
      window.loadCardHelpers=()=>new Promise(resolve=>{window.ready=resolve});
      hass.states['camera.preview']={state:'idle'};
      card._availableDevices.push({device_id:'sip-phone',name:'Phone',
        camera_entity_id:'camera.preview',capabilities:['audio','camera_preview']});
      push({target_device_id:'sip-phone',video_direction:'inactive',video_active:false,video_negotiated:false});
      card._render();
    }""")
    page.wait_for_function("typeof window.ready==='function'")
    assert page.evaluate("!host._els.scroller.hidden && card._els.nativeCameraHost.hidden")
    page.evaluate("""async handoff=>{
      const pending=card._nativeCameraMountTask;
      if(handoff) push({video_direction:'sendonly',video_negotiated:true,video_active:true});
      ready({createCardElement:()=>document.createElement('ha-card')});
      await pending;
    }""", handoff)
    assert page.evaluate("host._els.card.classList.contains('video-mode')") is not handoff
    assert page.evaluate("card._els.nativeCameraHost.childElementCount") == int(not handoff)


@pytest.mark.parametrize("send_camera", [False, True])
def test_dashboard_switches_remote_codec_without_restarting_camera(popup_page, request, send_camera):
    """The first keyframe follows the control immediately, before WebCodecs is ready."""
    import json

    page = popup_page
    peer = mount_dashboard(page, request, "H264")
    call_id = "switch"
    start_outgoing(page, peer, call_id, 41, send_camera, late=False)
    assert show_remote(page, peer, call_id, "H264")[0] > 200
    if send_camera:
        page.wait_for_function("__voipStackEngine._video.stats.sent>=2")
    contract = page.evaluate("""()=>{
      const v=__voipStackEngine._video;
      window.originalSender=[v._sender._encoder,v._sender._cameraStream,v._ws];
      return v._negotiated;
    }""")
    socket = peer["video"][call_id]
    for index, (encoding, codec, color, channel) in enumerate((
        ("VP8", "vp8", "lime", 1), ("H264", "avc1.42E01F", "blue", 2),
        ("JPEG", "jpeg", "red", 0), ("VP8", "vp8", "blue", 2),
    ), 1):
        picture = encoded_picture(encoding, color)
        socket.send(json.dumps({**contract, "type": "media_update", "media_generation": index, "receive_switch": True,
            "receive": {"encoding": encoding, "codec": codec, "clock_rate": 90000}}))
        socket.send(b"\x01\x01\x00\x00\x00\x01" + picture)
        page.wait_for_function("""channel=>dashboard._els.card.classList.contains('video-mode') &&
            dashboard._phoneView._els.videoCanvas.getContext('2d').getImageData(80,60,1,1).data[channel]>200""",
            arg=channel)
        assert page.evaluate("""()=>{
          const v=__voipStackEngine._video;
          return originalSender.every((obj,i)=>obj===[v._sender._encoder,v._sender._cameraStream,v._ws][i]);
        }""")
    assert page.evaluate("cameraRequests") == int(send_camera)
    assert page.evaluate("__voipStackEngine._video.stats.decode_errors") == 0
    retire_camera_media(page, peer, call_id)
