"""Retained JPEG receiver limits survive public HA parking and compensation."""

from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests import media_negotiation_inputs as media_inputs

from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

from .browser_document_test_inputs import connect_browser
from dataclasses import asdict, replace
import asyncio as asyncio
import json
import pytest
from tests import test_owned_video_hold_sequence_ha as held
from tests import retained_video_peer
from .native_video_test_inputs import native_relation, current_video
from tests.test_queue_call_ha import queue_lab as queue_lab
from tests.test_trunk_calls_ha import trunks as trunks
from tests.test_parked_browser_video_retarget_ha import pickup, verify_resumed_browser_media
from custom_components.voip_stack.ha.web import video_ws_view
from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry

pytestmark = pytest.mark.ha
lab = held.lab
source_call = held.source_call
custom_integrations = held.custom_integrations
RECEIVER = "26 recv [x=[8:8:240],y=[8:8:240],sar=1.0,q=1.0]"


@pytest.fixture(autouse=True)
def independent_240px_peer(monkeypatch, request):
    dialect = getattr(request, "param", "strict")
    if dialect in {"legacy_on_hold", "legacy_on_resume", "legacy_on_retarget"}:
        original_plan = sdp.plan_browser_video_offer

        def bounded_local_offer(*args, **kwargs):
            formats = original_plan(*args, **kwargs)
            return tuple(
                replace(
                    fmt,
                    image_attributes=sdp.parse_imageattr(
                        f"{fmt.payload_type} send [x=64,y=64] recv [x=64,y=64]"
                    )[1],
                )
                if fmt.encoding == "JPEG"
                else fmt
                for fmt in formats
            )

        monkeypatch.setattr(sdp, "plan_browser_video_offer", bounded_local_offer)
    original = retained_video_peer.VideoPeer

    class Strict240Peer(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.contracts = []

        def finish(self, request, remote, port, direction, status):
            respond = self.phone.respond

            def fixed_receiver_answer(request, remote, code, body):
                # A receive-only UA negotiates its fixed RFC6236 receiver envelope. The receiver's
                # physical240px limit never changes; it advertises the attribute
                # only when the local offer negotiates imageattr.
                if code == 200 and b"a=imageattr:" in request.body:
                    incompatible = (
                        dialect == "legacy_on_hold"
                        and (
                            direction == "inactive"
                            or getattr(self, "legacy_active", False)
                        )
                    ) or (
                        dialect == "legacy_on_resume"
                        and direction != "inactive"
                        and getattr(self, "legacy_active", False)
                    )
                    if dialect == "legacy_on_retarget":
                        incompatible = getattr(self, "legacy_active", False)
                    attributes = (
                        "26 send [x=640,y=480] recv [x=640,y=480]"
                        if incompatible
                        else RECEIVER
                    )
                    if dialect == "legacy_on_hold" and direction == "inactive":
                        self.legacy_active = True
                    body = body.replace(
                        b"a=rtpmap:26 JPEG/90000\r\n",
                        b"a=rtpmap:26 JPEG/90000\r\na=imageattr:"
                        + attributes.encode()
                        + b"\r\n",
                    )
                framerate = getattr(self, "answer_framerate", None)
                if code == 200 and framerate is not None:
                    body = body.replace(b"a=rtpmap:26 JPEG/90000\r\n",
                        b"a=rtpmap:26 JPEG/90000\r\n" + f"a=framerate:{framerate}\r\n".encode())
                self.contracts.append(
                    {
                        "cseq": request.header("CSeq"),
                        "offer": request.body.decode(),
                        "answer": body.decode(),
                        "fixed_receiver_limit": [240, 240],
                    }
                )
                return respond(request, remote, code, body)

            self.phone.respond = fixed_receiver_answer
            try:
                return super().finish(request, remote, port, direction, status)
            finally:
                self.phone.respond = respond

    monkeypatch.setattr(retained_video_peer, "VideoPeer", Strict240Peer)


def format_contract(fmt):
    return asdict(fmt) if fmt is not None else None


async def test_public_park_and_browser701_keep_retained240px_receiver_contract(
    source_call, tmp_path
):
    state = source_call
    picker = PhoneEndpoint(
        endpoint_id="imageattr-picker",
        username="imageattr-picker",
        name="Imageattr picker",
        device_id="imageattr-picker-device",
        kind=EndpointKind.BROWSER,
        availability="available",
        capabilities=frozenset({"audio", "dtmf", "video"}),
    )
    state.lab.runtime.endpoints.register(picker)
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.configuration.store import config_entry
    entity = er.async_get(state.lab.hass).async_get_or_create("event", "voip_stack", picker.endpoint_id,
        config_entry=config_entry(state.lab.hass), suggested_object_id=picker.username)
    state.lab.runtime.endpoints.update(picker.endpoint_id, entity_ids=(entity.entity_id,))
    connect_browser(state.lab.runtime, picker.endpoint_id, document_id="new-browser-owner",
        user_id=state.context.user_id)
    state.lab.roster.append(
        RosterEntry(
            picker.username,
            name=picker.name,
            metadata={"local_ha": True, "endpoint_id": picker.endpoint_id},
        )
    )
    state.lab.runtime.directory.replace(state.lab.roster)
    initial_video = native_relation(state).component.codec
    initial = {
        "dialog_send": format_contract(state.client.dialog.send_video_format),
        "browser_hello": state.video_boundary.json[0],
    }
    assert initial_video.send_video_format.image_attributes is not None
    assert (
        initial_video.send_video_format.image_attributes.recv.sets[0].x.maximum == 240
    )
    parked = await state.lab.hass.services.async_call(
        "voip_stack",
        "park",
        {"device_id": state.endpoint.device_id},
        blocking=True,
        return_response=True,
    )
    assert parked["call_id"] == state.call_id and parked["slot"] == "701"
    application = state.lab.calls.resource_for(state.call_id, "parking")
    after_park = {
        "dialog_send": format_contract(state.client.dialog.send_video_format),
        "dialog_recv": format_contract(state.client.dialog.recv_video_format),
        "application_invite_send": format_contract(
            getattr(application.invite, "send_video_format", None)
        ),
        "application_remote_sdp": str(getattr(application.invite, "remote_sdp", "")),
    }
    await pickup(state, picker)
    await held.wait_until(lambda: current_video(state) is not None)
    from .test_retained_browser_video_handoff_ha import attach_recipient_video
    await attach_recipient_video(state, picker, current_video(state))
    video = native_relation(state).component.codec
    hello = state.video_boundary.json[0]
    evidence = {
        "initial": initial,
        "after_park": after_park,
        "after_pickup": {
            "dialog_send": format_contract(state.client.dialog.send_video_format),
            "video_send": format_contract(video.send_video_format),
            "browser_hello": hello,
        },
        "independent_peer_sdp": state.peer.contracts,
    }
    (tmp_path / "imageattr-boundary-red.json").write_text(
        json.dumps(evidence, indent=2, default=repr) + "\n"
    )
    assert len(state.peer.contracts) == 1, "A connection move must not send a SIP offer"
    assert "a=imageattr:" in state.peer.contracts[0]["offer"]
    assert after_park["dialog_send"]["image_attributes"] is not None
    assert after_park["application_invite_send"]["image_attributes"] is not None
    assert video.send_video_format.image_attributes is not None, (
        "BROWSER PICKUP LOST RETAINED RECEIVER240px CONTRACT"
    )
    limits = video.send_video_format.image_attributes.recv.sets[0]
    assert (limits.x.maximum, limits.y.maximum) == (240, 240)
    assert hello["send"].get("image_attributes"), (
        "Browser HELLO omitted actual fixed peer receiver limits"
    )

    await verify_resumed_browser_media(state, picker, receive_video=False)


@pytest.mark.parametrize("independent_240px_peer", ["legacy_on_hold"], indirect=True)
async def test_current_local_legacy_removal_is_kept_for_next_hold_step_and_rollback(
    source_call, tmp_path
):
    state = source_call
    await held.verify_browser_media(state)
    from custom_components.voip_stack.ha.media.source_offer import (
        compensate_source_media, prepare_source_video_update,
    )

    stale_formats = tuple(
        x
        for x in (
            state.client.dialog.recv_video_format,
            state.client.dialog.send_video_format,
        )
        if x is not None
    )
    state.peer.legacy_active = True
    first = await prepare_source_video_update(
        state.lab.hass,
        state.call_id,
        source_client=state.client,
        local_video_rtp_port=state.peer.video_port,
        video_formats=stale_formats,
        video_direction="sendonly",
    )
    await publish_prepared_source(state, first)
    assert "a=imageattr:" not in state.client.dialog.local_sdp_body
    state.source = await state.driver.acquire_source()
    first_removed = next(
        i
        for i, row in enumerate(state.peer.contracts)
        if "a=imageattr:" not in row["offer"]
    )
    before_rollback = len(state.peer.contracts)
    assert await compensate_source_media(state.lab.hass, state.call_id, first,
        owner_guard=lambda: state.source_leg.driver.current() and state.source_leg.dialog is state.client) is not None
    state.source = await state.driver.acquire_source()
    second = await prepare_source_video_update(
        state.lab.hass,
        state.call_id,
        source_client=state.client,
        local_video_rtp_port=state.peer.video_port,
        video_formats=stale_formats,
        video_direction="inactive",
    )
    await publish_prepared_source(state, second)
    assert await compensate_source_media(state.lab.hass, state.call_id, second,
        owner_guard=lambda: state.source_leg.driver.current() and state.source_leg.dialog is state.client) is not None
    state.source = await state.driver.acquire_source()
    evidence = {
        "offers": state.peer.contracts,
        "before_rollback": before_rollback,
        "first_removed": first_removed,
        "final_local_sdp": state.client.dialog.local_sdp_body,
    }
    (tmp_path / "legacy-imageattr-compensation.json").write_text(
        json.dumps(evidence, indent=2) + "\n"
    )
    audio = [
        row["offer"].split("m=audio", 1)[1].split("m=video", 1)[0]
        for row in state.peer.contracts
    ]
    assert len(set(audio)) == 1, (
        "Video-only changes altered the negotiated audio contract"
    )
    await held.verify_browser_media(state)
    assert all(
        "a=imageattr:" not in row["offer"]
        for row in state.peer.contracts[first_removed:]
    ), (
        "A stale compensation snapshot reintroduced imageattr after the live local SDP had removed it"
    )


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_uas_public_call_park_browser701_keeps_current_local_receiver_limits(
    queue_lab, trunks, tmp_path, hass_admin_user
):
    import socket
    import asyncio
    from custom_components.voip_stack.ha.web import audio_ws_view
    from custom_components.voip_stack.ha.configuration.const import (
        CONF_SIP_VIDEO,
        CONF_VIDEO_CAMERA_SEND,
    )
    from custom_components.voip_stack.ha.configuration.store import config_entry

    state = queue_lab
    entry = config_entry(state.hass)
    state.hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "parking": {**entry.data["parking"], "enabled": True},
            CONF_SIP_VIDEO: True,
            CONF_VIDEO_CAMERA_SEND: True,
        },
    )
    state.runtime.transport_config.update(
        {CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True}
    )
    from custom_components.voip_stack.ha.composition import endpoint_runtime

    await endpoint_runtime.async_stop_sip_endpoint(state.hass)
    assert await endpoint_runtime.async_start_sip_endpoint(state.hass)
    state.calls = trunks.calls = state.runtime.sip
    controller = PhoneEndpoint(
        endpoint_id="uas-controller",
        username="b",
        name="UAS controller",
        device_id="uas-controller-device",
        kind=EndpointKind.BROWSER,
        availability="available",
        capabilities=frozenset({"audio", "dtmf", "video"}),
    )
    picker = PhoneEndpoint(
        endpoint_id="uas-picker",
        username="uas-picker",
        name="UAS picker",
        device_id="uas-picker-device",
        kind=EndpointKind.BROWSER,
        availability="available",
        capabilities=frozenset({"audio", "dtmf", "video"}),
    )
    from homeassistant.core import Context
    from homeassistant.helpers import entity_registry as er
    context = Context(user_id=hass_admin_user.id)
    for endpoint, document_id in ((controller, "uas-controller-owner"), (picker, "new-browser-owner")):
        state.runtime.endpoints.register(endpoint)
        entity = er.async_get(state.hass).async_get_or_create("event", "voip_stack", endpoint.endpoint_id,
            config_entry=entry, suggested_object_id=endpoint.username)
        state.runtime.endpoints.update(endpoint.endpoint_id, entity_ids=(entity.entity_id,))
        connect_browser(state.runtime, endpoint.endpoint_id, document_id=document_id,
            user_id=hass_admin_user.id)
        state.roster.append(RosterEntry(endpoint.username, name=endpoint.name,
            metadata={"local_ha": True, "endpoint_id": endpoint.endpoint_id}))
    state.runtime.directory.replace(state.roster)
    tasks = []
    caller = None
    audio_socket = None
    video_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    video_socket.bind(("127.0.0.2", 0))
    video_socket.setblocking(False)
    try:
        receiver = sdp.RtpVideoFormat(
            payload_type=26,
            encoding="JPEG",
            image_attributes=sdp.parse_imageattr(RECEIVER)[1],
        )
        from tests.test_trunk_calls_ha import sip_test_account
        from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
        from custom_components.voip_stack.core.audio_format import AudioFormat

        source = PhoneEndpoint(
            endpoint_id="uas-source",
            username="a",
            name="A",
            kind=EndpointKind.SIP_ACCOUNT,
            availability="available",
            capabilities=frozenset({"audio", "video", "dtmf"}),
        )
        state.runtime.endpoints.register(source)
        account = sip_test_account(state, source.endpoint_id)
        audio_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        audio_socket.bind(("127.0.0.2", 0))
        audio_socket.setblocking(False)
        caller = SipCallClient(
            local_ip="127.0.0.2",
            local_name="A",
            local_uri_user=account.username,
            username=account.username,
            password=account.password,
            call_id="uas-imageattr",
            local_sip_port=0,
            local_rtp_port=audio_socket.getsockname()[1],
            supported_formats=[AudioFormat(16000, frame_ms=20)],
            video_formats=(receiver,),
            local_video_rtp_port=video_socket.getsockname()[1],
            video_direction="recvonly",
            generic_video_relay=True,
        )
        from custom_components.voip_stack.drivers.sip.sip_client import PreparedDialogMediaUpdate

        peer_updates = []

        async def accept_receiver_update(previous, updated, method):
            moved = previous.remote_video_rtp_port != updated.remote_video_rtp_port
            assert (
                not moved
                or previous.video_format.direction
                == updated.video_format.direction
                == "inactive"
            ), "UA only accepts held endpoint retarget"
            assert (
                previous.send_format == updated.send_format
                and previous.recv_format == updated.recv_format
            )
            assert previous.remote_rtp_port == updated.remote_rtp_port
            peer_updates.append(
                {
                    "method": method,
                    "previous_video_port": previous.remote_video_rtp_port,
                    "next_video_port": updated.remote_video_rtp_port,
                    "moved": moved,
                    "previous_direction": previous.video_format.direction,
                    "next_direction": updated.video_format.direction,
                    "accepted_local_sdp": updated.local_sdp_body,
                }
            )

            async def settled():
                pass

            return PreparedDialogMediaUpdate(settled, settled)

        caller.on_media_update = accept_receiver_update
        assert (
            await caller.invite(
                target=controller.username,
                remote_host="127.0.0.1",
                remote_sip_port=state.runtime.transport_config["sip_port"],
                timeout=3,
            )
            == "ringing"
        )
        call_id = caller.dialog_ids.call_id
        from types import SimpleNamespace
        from .test_retained_browser_video_handoff_ha import attach_recipient_audio, attach_recipient_video
        from custom_components.voip_stack.pbx.bridge.participation import select_participant
        picked = SimpleNamespace(lab=state, call_id=call_id, tasks=tasks, context=context)
        answer = asyncio.create_task(state.hass.services.async_call("voip_stack", "answer", {
            "device_id": controller.device_id, "call_id": call_id,
            "media_client_id": "uas-controller-owner", "send_video": True,
            "accept_video": True}, blocking=True, context=context))
        tasks.append(answer)
        picked.audio, picked.boundary = await attach_recipient_audio(picked, controller,
            client_id="uas-controller-owner", command=answer)
        await answer
        assert await caller.wait_for_final(timeout=3) == "in_call"
        tasks.append(asyncio.create_task(caller.wait_for_dialog_termination()))
        session = state.calls.get_session(call_id)
        picked.source_leg = select_participant(session, peer_of=find_document_participant(session, controller.endpoint_id).leg_id)
        await held.wait_until(lambda: current_video(picked) is not None)
        initial = current_video(picked)
        assert initial is not None and initial.port.document_can_send
        await attach_recipient_video(picked, controller, initial)
        initial_hello = picked.video_boundary.json[0]
        parked = await asyncio.wait_for(
            state.hass.services.async_call(
                "voip_stack",
                "park",
                {"device_id": controller.device_id},
                blocking=True,
                return_response=True,
            ),
            5,
        )
        assert parked["call_id"] == call_id and parked["slot"] == "701"
        await pickup(picked, picker)
        await held.wait_until(lambda: current_video(picked) is not None)
        video = native_relation(picked).component.codec
        await attach_recipient_video(picked, picker, current_video(picked))
        hello = picked.video_boundary.json[0]
        (tmp_path / "uas-imageattr-boundaries.json").write_text(
            json.dumps(
                {
                    "initial": initial_hello,
                    "after_pickup": hello,
                    "peer_local_sdp": caller.dialog.local_sdp_body,
                    "peer_updates": peer_updates,
                },
                indent=2,
            )
            + "\n"
        )
        assert (
            initial_hello["send"]["image_attributes"]["recv"]["sets"][0]["x"]["max"]
            == 240
        )
        assert video.send_video_format.image_attributes is not None
        limits = video.send_video_format.image_attributes.recv.sets[0]
        assert (limits.x.maximum, limits.y.maximum) == (240, 240)
        assert hello["send"]["image_attributes"]["recv"]["sets"][0]["x"]["max"] == 240
        from aiohttp import WSMsgType
        from types import SimpleNamespace
        import struct
        from custom_components.voip_stack.core.media.audio_ws import (
            encode_audio_frame,
            decode_audio_frame,
        )
        from custom_components.voip_stack.core import rtp

        audio = picked.audio
        picked_boundary = picked.boundary
        rate, _pcm, channels, ptime = picked_boundary.json[0]["tx_format"].split(":")
        samples = round(int(rate) * float(ptime) / 1000) * int(channels)
        peer_format = caller.dialog.send_format
        async def browser_microphone():
            for _ in range(12):
                picked_boundary.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                    data=encode_audio_frame(struct.pack("<h", -2345) * samples)))
                await asyncio.sleep(float(ptime) / 1000)

        async def independent_audio():
            source_samples = peer_format.audio_format.nominal_frame_samples
            for index in range(8):
                packet = rtp.RtpPacket(peer_format.payload_type, 1000 + index,
                    index * source_samples, 0x11223344, struct.pack("!h", 1234) * source_samples)
                await state.hass.loop.sock_sendto(audio_socket, rtp.build_packet(packet),
                    (caller.dialog.remote_rtp_host, caller.dialog.remote_rtp_port))
                await asyncio.sleep(peer_format.frame_ms / 1000)

        await asyncio.gather(browser_microphone(), independent_audio())
        async with asyncio.timeout(2):
            while True:
                pcm = decode_audio_frame(await picked_boundary.audio.get())
                values = struct.unpack(f"<{len(pcm) // 2}h", pcm)
                if values and all(abs(value - 1234) < 2 for value in values):
                    break
        async with asyncio.timeout(2):
            while True:
                packet = rtp.parse_packet(
                    await state.hass.loop.sock_recv(audio_socket, 65535)
                )
                values = struct.unpack(f"!{len(packet.payload) // 2}h", packet.payload)
                if values and all(abs(value + 2345) < 2 for value in values):
                    break
    finally:
        for session in tuple(state.calls.sessions.values()):
            await state.calls.request_termination(
                session.call_id, legacy_intent_from(held.TerminationIntent, "uas_test_cleanup")
            )
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if caller is not None:
            await caller.terminate()
            await caller.close()
        if audio_socket is not None:
            audio_socket.close()
        video_socket.close()


def test_offer_adapter_preserves_non_jpeg_and_other_jpeg_contract_fields():
    from custom_components.voip_stack.drivers.sip.bridge_contract import (
        _source_video_offer_kwargs,
    )
    from custom_components.voip_stack.core.audio_format import AudioFormat

    local_attrs = sdp.parse_imageattr("26 send * recv *")[1]
    stale_attrs = sdp.parse_imageattr(RECEIVER)[1]
    jpeg = sdp.RtpVideoFormat(
        payload_type=26,
        encoding="JPEG",
        max_framerate=10,
        image_attributes=stale_attrs,
        direction="recvonly",
    )
    h264 = sdp.RtpVideoFormat(
        payload_type=103, encoding="H264", fmtp="packetization-mode=1"
    )
    vp8 = sdp.RtpVideoFormat(payload_type=104, encoding="VP8")
    body = media_inputs.build_offer_directional(
        "127.0.0.1",
        "127.0.0.1",
        40000,
        [AudioFormat(16000)],
        [AudioFormat(16000)],
        video_port=40002,
        video_formats=(replace(jpeg, image_attributes=local_attrs), h264, vp8),
    )
    original = {
        "video_formats": (jpeg, h264, vp8),
        "local_video_rtp_port": 40004,
        "video_direction": "inactive",
    }
    actual = _source_video_offer_kwargs(original, body)
    assert actual["video_formats"][1] is h264 and actual["video_formats"][2] is vp8
    assert actual["video_formats"][0] == replace(jpeg, image_attributes=local_attrs)
    assert {k: v for k, v in actual.items() if k != "video_formats"} == {
        k: v for k, v in original.items() if k != "video_formats"
    }
    assert original["video_formats"][0] is jpeg
    legacy = _source_video_offer_kwargs(original, sdp.remove_image_attributes(body))
    assert legacy["video_formats"][0] == replace(jpeg, image_attributes=None)
    assert _source_video_offer_kwargs(original, "") is original


async def test_compensation_returns_a_new_staged_full_answer_without_publishing_it():
    from types import SimpleNamespace
    from custom_components.voip_stack.drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite

    previous = SimpleNamespace(call_id="wire", local_sdp_body="previous")
    candidate = SimpleNamespace(call_id="wire", local_sdp_body="accepted")
    fresh = SimpleNamespace(call_id="wire", local_sdp_body="fresh", max_framerate=13)

    class SignalingOwner:
        dialog = previous
        def commit_prepared_reinvite(self, old, updated):
            assert self.dialog is old
            self.dialog = updated
            return True
        async def restore_prepared_reinvite(self, old, updated, *, commit):
            assert old is previous and updated is candidate and commit is False
            return fresh

    endpoint = SignalingOwner()
    prepared = PreparedEndpointVideoReinvite(endpoint, None, previous, candidate)
    compensation = await prepared.compensate(previous)
    assert compensation is not None and compensation.previous is candidate
    assert compensation.candidate is fresh and not compensation.committed
    assert endpoint.dialog is candidate
    assert compensation.commit() and endpoint.dialog is fresh


async def publish_prepared_source(state, prepared):
    from custom_components.voip_stack.drivers.sip.media_leg_updates import prepare_accepted_leg_update
    assert prepared is not None
    old = state.client.dialog
    update = await prepare_accepted_leg_update(state.lab.calls, state.call_id,
        old, prepared.candidate, before_commit=prepared.commit,
        validate_owner=lambda: state.source_leg.driver.current() and state.source_leg.dialog is state.client)
    await update.commit()
    state.source = await state.driver.acquire_source()
    return state.client.dialog


def permanent_identity(state):
    owner = state.lab.calls.get_leg_media(state.call_id, state.client.dialog.call_id)
    return (owner, owner.audio, owner.audio.stream.rtp_socket.fileno(),
        owner.audio.stream.rtcp_socket.fileno(), owner.video,
        owner.video.rtp_socket.fileno(), owner.video.rtcp_socket.fileno(),
        owner.audio.stream.lease, owner.video.lease)


@pytest.mark.parametrize("independent_240px_peer", ["legacy_on_resume"], indirect=True)
@pytest.mark.parametrize("unrelated_framerate_change", [False, True])
async def test_accepted_resume_legacy_withdrawal_compensates_the_held_contract(
    source_call, tmp_path, unrelated_framerate_change,
):
    from custom_components.voip_stack.ha.media.source_offer import (
        compensate_source_media, prepare_source_video_update,
    )
    from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg
    state = source_call
    identity = permanent_identity(state)
    await state.lab.hass.services.async_call("voip_stack", "park",
        {"device_id": state.endpoint.device_id}, blocking=True, return_response=True)
    previous = state.client.dialog
    state.peer.legacy_active = True
    prepared = await prepare_source_video_update(state.lab.hass, state.call_id,
        source_client=state.client, local_video_rtp_port=identity[4].local_port,
        video_formats=(previous.recv_video_format, previous.send_video_format),
        video_direction="sendrecv")
    accepted = await publish_prepared_source(state, prepared)
    assert "a=imageattr:" not in accepted.local_sdp_body
    if unrelated_framerate_change:
        # The independent UA changes its actual answer, before parsing and the
        # common media preparation. A previous Python snapshot is never edited.
        state.peer.answer_framerate = 13
    restored = await compensate_source_media(state.lab.hass, state.call_id, prepared,
        owner_guard=lambda: state.source_leg.driver.current() and state.source_leg.dialog is state.client)
    assert restored is not None and state.client.dialog is restored
    assert restored is not previous and restored.local_video_direction == previous.local_video_direction
    assert "a=imageattr:" not in restored.local_sdp_body
    assert restored.send_video_format.max_framerate == (13 if unrelated_framerate_change else None)
    assert restored.recv_video_format.max_framerate is None
    owner = identity[0]
    peer = video_leg(owner.video).peer
    assert peer.recv_format == restored.recv_video_format
    assert peer.send_format == restored.send_video_format
    assert permanent_identity(state) == identity
    assert not identity[-1].released and not identity[-2].released
    assert all(row["video_port"] == owner.video.local_port for row in state.peer.events)
    application = state.lab.calls.resource_for(state.call_id, "parking")
    assert application.media.video_hold.current and application.media.video_hold.stream is owner.video
    (tmp_path / "accepted-legacy-held-restore.json").write_text(json.dumps({
        "offers": state.peer.contracts, "previous": format_contract(previous.video_format),
        "accepted": format_contract(accepted.video_format),
        "actual_compensation": format_contract(restored.video_format),
        "rtp_ports": [owner.audio.local_port, owner.video.local_port],
    }, indent=2))


@pytest.mark.parametrize("independent_240px_peer", ["legacy_on_retarget"], indirect=True)
@pytest.mark.parametrize("unrelated_framerate_change", [False, True])
async def test_repeated_hold_rollback_preserves_current_legacy_receiver_contract(
    source_call, tmp_path, unrelated_framerate_change,
):
    from custom_components.voip_stack.ha.media.source_offer import (
        compensate_source_media, prepare_source_video_update,
    )
    state = source_call
    await held.verify_browser_media(state)
    identity = permanent_identity(state)
    owner = identity[0]
    original_audio, original_video = owner.audio.attachment, owner.video.attachment
    counts = []
    for cycle in range(2):
        before = len(state.peer.contracts)
        plan = await state.driver.prepare_application(lambda _reason: None)
        try:
            assert owner.audio.attachment is original_audio and owner.video.attachment is original_video
            plan.commit()
            assert plan.media.video_hold.current and plan.media.video_hold.stream is owner.video
            await held.wait_until(lambda: plan.media.counters["tx_silence"] >= 4)
        finally:
            await plan.rollback()
        assert len(state.peer.contracts) == before
        assert permanent_identity(state) == identity
        assert owner.audio.attachment is original_audio and original_audio.current
        assert owner.video.attachment is original_video and original_video.current
        await held.verify_browser_media(state)
        counts.append(len(state.peer.contracts))
        if cycle == 0:
            state.peer.legacy_active = True
            previous = state.client.dialog
            prepared = await prepare_source_video_update(state.lab.hass, state.call_id,
                source_client=state.client, local_video_rtp_port=owner.video.local_port,
                video_formats=(previous.recv_video_format, previous.send_video_format),
                video_direction="sendrecv")
            await publish_prepared_source(state, prepared)
            if unrelated_framerate_change:
                state.peer.answer_framerate = 13
            restored = await compensate_source_media(state.lab.hass, state.call_id, prepared,
                owner_guard=lambda: state.source_leg.driver.current() and state.source_leg.dialog is state.client)
            assert restored is not None
            state.source = await state.driver.acquire_source()
            assert "a=imageattr:" not in restored.local_sdp_body
            assert restored.send_video_format.max_framerate == (13 if unrelated_framerate_change else None)
            assert restored.recv_video_format.max_framerate is None
    (tmp_path / "same-leg-hold-rollback.json").write_text(json.dumps({
        "offers": state.peer.contracts, "offer_counts_after_holds": counts,
        "actual_final_contract": format_contract(state.client.dialog.video_format),
        "local_video_port": owner.video.local_port,
    }, indent=2))
    assert all(row["video_port"] == owner.video.local_port for row in state.peer.events)
    assert not identity[-1].released and not identity[-2].released
