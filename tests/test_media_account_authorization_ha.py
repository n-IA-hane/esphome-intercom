"""Account access applies to the real HTTP media views and their live leases."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import base64
import json
import time
from types import SimpleNamespace

from aiohttp import ClientError, WSMsgType, WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer
import pytest
from homeassistant.auth import EVENT_USER_REMOVED, EVENT_USER_UPDATED
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED

from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .native_document_test_inputs import (
    DocumentBoundary, answer_call, begin_call, register_documents, until,
)
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


@pytest.fixture
async def media_account(lab, hass_admin_user, tmp_path):
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    from custom_components.voip_stack.ha.web.audio_ws_view import VoipAudioWebSocketView
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_owner_key
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.ha.runtime.entity_identity import shared_entity_ids
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.ha.presentation.phone_state import phone_state_observer
    from custom_components.voip_stack.ha.diagnostics.runtime_diagnostics import runtime_resource_snapshot
    from custom_components.voip_stack.ha.web.video_ws_view import VoipVideoWebSocketView

    hass = lab.hass
    phones = SimpleNamespace(calls=lab.calls, runtime=lab.runtime, endpoints=lab.runtime.endpoints)
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    endpoints = tuple(PhoneEndpoint(endpoint_id=identity, name=identity, username=identity,
        device_id=f"device-{identity}", kind=EndpointKind.BROWSER,
        capabilities=frozenset({"audio", "video", "dtmf"}))
        for identity in ("office", "kitchen"))
    documents = ("office-document-1234", "kitchen-document-1234")
    # Separate real command principals keep a kitchen user-removal notice from
    # legitimately revoking the other document whose lease must survive.
    kitchen_user = await hass.auth.async_create_user("Kitchen media controller", group_ids=[GROUP_ID_ADMIN])
    office_context = await register_documents(lab, endpoints[:1], hass_admin_user, documents[:1])
    kitchen_context = await register_documents(lab, endpoints[1:], kitchen_user, documents[1:])
    recompute_account_availability(hass)
    assert all(phones.endpoints.require(endpoint.endpoint_id).availability == "available"
        and lab.runtime.browser_documents.count(endpoint.endpoint_id) == 1 for endpoint in endpoints)
    er.async_get(hass).async_get_or_create("event", "voip_stack", "voip_stack_call_event")
    allowed = {shared_entity_ids(hass)["call_event"], "sensor.kitchen_access"}
    revoked_permissions, handlers = set(), []
    user = SimpleNamespace(id=kitchen_user.id, is_active=True, is_admin=True,
        permissions=SimpleNamespace(check_entity=lambda entity, policy: entity in allowed and (entity, policy) not in revoked_permissions))

    @web.middleware
    async def authenticated(request, handler):
        # HA supplies this identity at its HTTP boundary. All account/call/media
        # authorization and PCM handling below run through production code.
        handlers.append(asyncio.current_task())
        request["hass_user"] = user
        try:
            return await handler(request)
        except Unauthorized as error:
            raise web.HTTPForbidden() from error

    app = web.Application(middlewares=[authenticated])
    app["hass"] = hass
    app.router.add_get("/audio", VoipAudioWebSocketView().get)
    app.router.add_get("/video", VoipVideoWebSocketView().get)
    client = TestClient(TestServer(app))
    tasks, call = [], None
    try:
        peer_boundary, bootstrap_boundary = DocumentBoundary(), DocumentBoundary()
        call, peer, command = await begin_call(lab, endpoints[0], endpoints[1].name,
            documents[0], office_context, tasks, send_video=True, boundary=peer_boundary)
        await until(lambda: lab.runtime.browser_phone_states.get("kitchen", {}).get("state") == "ringing",
            command=command)
        bootstrap = await answer_call(lab, call, endpoints[1], documents[1], kitchen_context,
            tasks, send_video=True, boundary=bootstrap_boundary)
        await command
        assert call.live and call.state == "in_call"
        office_leg = find_document_participant(call, "office", media_client_id=documents[0])
        kitchen_leg = find_document_participant(call, "kitchen", media_client_id=documents[1])
        assert office_leg is not None and kitchen_leg is not None
        peer_port = document_audio_port(office_leg)
        peer_lease = peer_port.document
        assert peer_lease is not None and peer_lease.current
        peer_grant = call.controllers.document_grant_for(office_leg.leg_id)
        target_grant = call.controllers.document_grant_for(kitchen_leg.leg_id)
        assert peer_grant is not None and target_grant is not None
        assert peer_grant.user_id == hass_admin_user.id and target_grant.user_id == user.id
        # The HTTP view reconnects the same admitted document. Closing the
        # bootstrap socket must release its lease, not its Call participation.
        bootstrap_boundary.force_close()
        await asyncio.wait_for(bootstrap.worker, 1)
        await asyncio.wait_for(bootstrap.owner.released.wait(), 1)
        assert document_audio_port(kitchen_leg).document is None
        assert find_document_participant(call, "kitchen", media_client_id=documents[1]) is kitchen_leg
        for identity in ("kitchen", "office"):
            phones.endpoints.update(identity, entity_ids={f"sensor.{identity}_access"})
        await client.start_server()
        query = f"?endpoint_id=kitchen&call_id={call.call_id}&client_id={documents[1]}"
        owner_key = browser_media_owner_key(lab.calls, call.call_id, "kitchen", documents[1])
        peer_key = browser_media_owner_key(lab.calls, call.call_id, "office", documents[0])
        listeners = frozenset(phone_state_observer(hass).projection_listeners)
        yield SimpleNamespace(hass=hass, phones=phones, call=call, peer=peer,
            peer_boundary=peer_boundary, peer_port=peer_port, peer_lease=peer_lease,
            peer_leg=office_leg, peer_driver=office_leg.driver, peer_grant=peer_grant,
            target_leg=kitchen_leg, target_grant=target_grant, owner_key=owner_key,
            peer_key=peer_key, listeners=listeners, tmp_path=tmp_path,
            user=user, allowed=allowed, revoked_permissions=revoked_permissions, handlers=handlers,
            client=client, query=query)
    finally:
        await client.close()
        if call is not None and call.live:
            await hass.services.async_call("voip_stack", "hangup", {
                "device_id": endpoints[0].device_id, "call_id": call.call_id},
                blocking=True, context=office_context)
        for task in tasks:
            if not task.done():
                task.cancel()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for identity in ("office", "kitchen"):
            for document in tuple(lab.runtime.browser_documents.documents_for(identity)):
                lab.runtime.browser_documents.withdraw(document)
        resources = runtime_resource_snapshot(lab.calls, rtp_port_pool=lab.runtime.rtp_port_pool,
            call_artifacts=lab.calls, browser_media=lab.runtime.media, runtime_tasks=lab.runtime.tasks)
        (tmp_path / "resource-cleanup.json").write_text(json.dumps(resources, indent=2) + "\n")
        assert resources["call_scoped_quiescent"], resources
        assert not lab.runtime.media.owners_for("audio")
        assert not lab.runtime.media.owners_for("video")
        for result in results:
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                raise result


def assert_peer_current(lab):
    """A denied kitchen attachment must leave the exact office owner intact."""
    assert lab.phones.calls.get_session(lab.call.call_id) is lab.call and lab.call.live
    assert find_document_participant(lab.call, "office", media_client_id="office-document-1234") is lab.peer_leg
    assert lab.peer_leg.driver is lab.peer_driver and lab.peer_driver.current()
    assert document_audio_port(lab.peer_leg) is lab.peer_port and not lab.peer_port.closed
    assert lab.peer_port.document is lab.peer_lease and lab.peer_lease.current
    assert lab.call.controllers.document_grant_for(lab.peer_leg.leg_id) is lab.peer_grant
    assert lab.phones.runtime.media.owners_for("audio")[lab.peer_key] is lab.peer.owner
    assert not lab.peer.owner.released.is_set() and not lab.peer_boundary.closed


def assert_target_released(lab):
    """Check cleanup by exact document identity, alongside the retained peer."""
    for channel in ("audio", "video"):
        assert lab.owner_key not in lab.phones.runtime.media.owners_for(channel)
    assert_peer_current(lab)


async def duplex(lab, socket, hello):
    from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame, encode_audio_frame
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token

    assert hello["media_transport"] == "websocket"
    assert hello["selected_tx_rtp_format"] == hello["selected_rx_rtp_format"] == ""
    peer_hello = lab.peer_boundary.contracts[-1]
    for direction, source, destination in (("office-to-kitchen", peer_hello, hello),
                                         ("kitchen-to-office", hello, peer_hello)):
        capture = parse_audio_format_token(source["tx_format"])
        playback = parse_audio_format_token(destination["rx_format"])
        pcm = b"\x12\x34" * (capture.nominal_frame_bytes // 2)
        expected = b"\x12\x34" * (playback.nominal_frame_bytes // 2)

        async def send():
            while True:
                if direction == "office-to-kitchen":
                    lab.peer_boundary.messages.put_nowait(SimpleNamespace(
                        type=WSMsgType.BINARY, data=encode_audio_frame(pcm)))
                else:
                    await socket.send_bytes(encode_audio_frame(pcm))
                await asyncio.sleep(capture.frame_ms / 1000)

        sender = asyncio.create_task(send())
        try:
            async with asyncio.timeout(1):
                while True:
                    if direction == "office-to-kitchen":
                        incoming = await socket.receive(timeout=1)
                        assert incoming.type == WSMsgType.BINARY
                        delivered = decode_audio_frame(incoming.data)
                    else:
                        delivered = decode_audio_frame(await lab.peer_boundary.frames.get())
                    if any(delivered):
                        assert delivered == expected
                        (lab.tmp_path / f"{direction}.pcm").write_bytes(delivered)
                        break
        finally:
            sender.cancel()
            result, = await asyncio.gather(sender, return_exceptions=True)
            if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                raise result
    assert_peer_current(lab)


async def test_local_websocket_dtmf_keeps_current_parties_when_card_render_is_stale(media_account):
    from homeassistant.core import callback
    from custom_components.voip_stack.ha.configuration.const import SIP_DTMF_EVENT

    lab = media_account
    received = lab.hass.loop.create_future()
    events = []

    @callback
    def observe(event):
        events.append(dict(event.data))
        if not received.done():
            received.set_result(event.data)

    detach = lab.hass.bus.async_listen(SIP_DTMF_EVENT, observe)
    socket = await lab.client.ws_connect("/audio" + lab.query)
    try:
        hello = await socket.receive_json()
        assert hello["state"] == "in_call"
        await socket.send_json({"type": "audio_ready"})
        caller, callee = lab.call.caller, lab.call.callee
        assert caller and callee
        lab.phones.runtime.browser_phone_states.setdefault("kitchen", {}).update(
            caller="Stale caller", callee="Stale callee")
        await socket.send_json({"type": "dtmf", "digit": "5"})
        event = await asyncio.wait_for(received, 1)
        assert event["call_id"] == lab.call.call_id
        assert (event["caller"], event["callee"]) == (caller, callee)
        assert event["source"] == callee and event["source_leg"] == "callee"
        assert event["digit"] == "5" and event["transport"] == "browser"
        await duplex(lab, socket, hello)
        assert events == [event], "One admitted keypad press emits exactly one occurrence"
    finally:
        detach()
        await socket.close()


@pytest.mark.parametrize("policy", ["read", "control"])
async def test_new_media_attachment_requires_current_account_control(media_account, policy):
    lab = media_account
    lab.revoked_permissions.add(("sensor.kitchen_access", policy))
    with pytest.raises(WSServerHandshakeError) as error:
        await lab.client.ws_connect("/audio" + lab.query)
    assert error.value.status == 403
    assert_target_released(lab)


async def test_account_remapped_while_controller_lock_is_held_cannot_be_claimed(media_account, monkeypatch):
    from custom_components.voip_stack.ha.web import authorization

    lab = media_account
    controllers = lab.call.controllers
    lock = lab.phones.calls.media_controller_lock = asyncio.Lock()
    await lock.acquire()
    checked = asyncio.Event()
    native_permission = authorization.require_user_endpoint_permission

    def check(*args):
        result = native_permission(*args)
        checked.set()
        return result

    monkeypatch.setattr(authorization, "require_user_endpoint_permission", check)
    connecting = asyncio.ensure_future(lab.client.ws_connect("/audio" + lab.query))
    try:
        await asyncio.wait_for(checked.wait(), 1)
        lab.phones.endpoints.update("kitchen", entity_ids={"sensor.different_private_account"})
        lock.release()
        with pytest.raises(WSServerHandshakeError) as error:
            await asyncio.wait_for(connecting, 1)
        assert error.value.status == 403
        assert lab.call.controllers is controllers
        assert lab.call.controllers.document_grant_for(lab.target_leg.leg_id) is lab.target_grant
        assert_target_released(lab)
    finally:
        if lock.locked():
            lock.release()
        if not connecting.done():
            connecting.cancel()
        await asyncio.gather(connecting, return_exceptions=True)


@pytest.mark.parametrize("phase", ["claim", "upgrade"])
@pytest.mark.parametrize("revocation", ["permission", "participant"])
async def test_revocation_during_media_setup_cannot_start_the_PCM_loop(media_account, monkeypatch, phase, revocation):
    from custom_components.voip_stack.ha.web import audio_ws_view
    from custom_components.voip_stack.ha.web import media_ws_session

    lab = media_account
    entered, proceed = asyncio.Event(), asyncio.Event()
    started = []
    native_claim = media_ws_session.async_claim_call_media_owner
    native_prepare = web.WebSocketResponse.prepare
    native_audio = audio_ws_view._run_audio_session

    async def claim(*args, **kwargs):
        if phase == "claim":
            entered.set()
            await proceed.wait()
        return await native_claim(*args, **kwargs)

    async def prepare(socket, request):
        result = await native_prepare(socket, request)
        if phase == "upgrade":
            entered.set()
            await proceed.wait()
        return result

    async def audio(*args, **kwargs):
        started.append(True)
        await native_audio(*args, **kwargs)

    monkeypatch.setattr(media_ws_session, "async_claim_call_media_owner", claim)
    monkeypatch.setattr(web.WebSocketResponse, "prepare", prepare)
    monkeypatch.setattr(audio_ws_view, "_run_audio_session", audio)
    connecting = asyncio.ensure_future(lab.client.ws_connect("/audio" + lab.query))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        owner = lab.phones.runtime.media.owners_for("audio").get(lab.owner_key)
        if revocation == "permission":
            lab.allowed.remove("sensor.kitchen_access")
            lab.hass.bus.async_fire(EVENT_USER_UPDATED, {"user_id": lab.user.id})
        else:
            # The call and connection remain live while the leaving leg's
            # asynchronous retirement runs; only this participation is revoked.
            lab.phones.calls.release_endpoint_claim(lab.call.call_id, "kitchen")
        await lab.hass.async_block_till_done()
        proceed.set()
        try:
            socket = await asyncio.wait_for(connecting, 1)
            assert (await socket.receive(timeout=1)).type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}
        except ClientError:
            pass  # Revocation may close the transport before HTTP upgrade.
        if owner is not None:
            await asyncio.wait_for(owner.released.wait(), 1)
        assert not started
        assert_target_released(lab)
    finally:
        proceed.set()
        if not connecting.done():
            connecting.cancel()
        await asyncio.gather(connecting, return_exceptions=True)
    assert_target_released(lab)


@pytest.mark.parametrize("policy", ["read", "control"])
@pytest.mark.parametrize("notice", ["user", "entity", "removed"])
async def test_revocation_closes_audio_video_without_ending_another_owner(
    media_account, notice, policy, monkeypatch,
):
    from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame
    from custom_components.voip_stack.ha.presentation.phone_state import phone_state_observer
    from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner

    lab = media_account
    trace, writer_channels = [], {}

    def record(kind, channel, data=None, *, writer=None):
        row = {"ordinal": len(trace), "monotonic_ns": time.monotonic_ns(),
            "kind": kind, "channel": channel}
        if data is not None:
            row["original_frame_base64"] = base64.b64encode(data).decode("ascii")
        if writer is not None:
            row["writer_identity"] = id(writer)
        trace.append(row)

    native_send = web.WebSocketResponse.send_bytes

    async def send(socket, data, *args, **kwargs):
        record("server_send", writer_channels.get(id(socket), "pending"),
            bytes(data), writer=socket)
        return await native_send(socket, data, *args, **kwargs)

    # Install before READY, so even a silence quantum sent while opening the
    # second WebSocket is in the witness's original byte/sequence inventory.
    monkeypatch.setattr(web.WebSocketResponse, "send_bytes", send)
    audio = await lab.client.ws_connect("/audio" + lab.query)
    hello = await audio.receive_json()
    assert hello["state"] == "in_call"
    await audio.send_json({"type": "audio_ready"})
    video = await lab.client.ws_connect("/video" + lab.query)
    assert (await video.receive_json())["state"] == "in_call"
    channels = ("audio", "video")
    owners = {channel: lab.phones.runtime.media.owners_for(channel)[lab.owner_key]
        for channel in channels}
    writer_channels.update({id(owner.websocket): channel for channel, owner in owners.items()})
    for row in trace:
        row["channel"] = writer_channels[row["writer_identity"]]
    target_port = document_audio_port(lab.target_leg)
    target_lease = target_port.document
    assert target_lease is not None and target_lease.current

    def observe_socket(channel, client):
        # Observe the actual server writer and HTTP client. A frame already
        # written before revocation may still precede CLOSE in the TCP buffer.
        native_receive = client.receive

        async def receive(*args, **kwargs):
            message = await native_receive(*args, **kwargs)
            if message.type == WSMsgType.BINARY:
                record("client_receive", channel, bytes(message.data))
            elif message.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                record("client_closed", channel)
            return message

        monkeypatch.setattr(client, "receive", receive)

    native_revoke = MediaWebSocketOwner.revoke

    def revoke(owner):
        for channel, captured in owners.items():
            if owner is captured:
                record("owner_revoked", channel)
        return native_revoke(owner)

    for channel, client in zip(channels, (audio, video), strict=True):
        observe_socket(channel, client)
    monkeypatch.setattr(MediaWebSocketOwner, "revoke", revoke)

    async def expect_close(client, channel):
        async with asyncio.timeout(1):
            while True:
                message = await client.receive(timeout=1)
                if message.type in {WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR}:
                    return
                assert channel == "audio" and message.type == WSMsgType.BINARY
                # Retain every buffered byte; it must match an observed server
                # write preceding this exact owner's revocation below.
                decode_audio_frame(message.data)

    try:
        await duplex(lab, audio, hello)
        lab.revoked_permissions.add(("sensor.kitchen_access", policy))
        kind, data = (EVENT_ENTITY_REGISTRY_UPDATED,
            {"action": "update", "entity_id": "sensor.kitchen_access"}) if notice == "entity" else (
                EVENT_USER_REMOVED if notice == "removed" else EVENT_USER_UPDATED,
                {"user_id": lab.user.id})
        record("access_notice", "both")
        lab.hass.bus.async_fire(kind, data)
        await expect_close(audio, "audio")
        await expect_close(video, "video")
        await asyncio.wait_for(asyncio.gather(*(owner.released.wait() for owner in owners.values())), 1)
        await asyncio.wait_for(asyncio.gather(*set(lab.handlers), return_exceptions=True), 1)
        await lab.hass.async_block_till_done()
        assert_target_released(lab)
        assert target_lease.released.is_set() and not target_lease.current
        assert target_port.document is None and not target_port.closed
        assert not target_lease.send(bytes(target_port.input_format.nominal_frame_bytes))
        for channel in channels:
            revoked = next(row["ordinal"] for row in trace
                if row["kind"] == "owner_revoked" and row["channel"] == channel)
            sent = [row for row in trace if row["kind"] == "server_send" and row["channel"] == channel]
            received = [row["original_frame_base64"] for row in trace
                if row["kind"] == "client_receive" and row["channel"] == channel]
            assert all(row["ordinal"] < revoked for row in sent)
            assert received == [row["original_frame_base64"] for row in sent[:len(received)]]
            assert owners[channel].handoff_requested.is_set()
        assert lab.call.state == "in_call"
        assert frozenset(phone_state_observer(lab.hass).projection_listeners) == lab.listeners
        with pytest.raises(WSServerHandshakeError) as error:
            await lab.client.ws_connect("/audio" + lab.query)
        assert error.value.status == 403
    finally:
        (lab.tmp_path / "revocation-wire.json").write_text(json.dumps({
            "scope": "Actual aiohttp server writes, client receives and exact media-owner revocation; not packet capture.",
            "frames": trace}, indent=2) + "\n")
