"""Optional cross-project tests. Use the actual Companion Lab checkout on PYTHONPATH."""

import asyncio
from uuid import UUID, uuid4

import aiortc as rtc
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components import companion_lab
from custom_components.voip_stack.ha import companion
from tests.companion_media import Microphone, assert_duplex
from tests.native_document_test_inputs import until
from tests.test_browser_logical_availability_ha import resources
from tests.test_canonical_account_calls_ha import (
    canonical_browser as canonical_browser,
    lab as lab,
    logical_browser as logical_browser,
    registered_phones as registered_phones,
    trunks as trunks,
)

pytestmark = [
    pytest.mark.ha,
    pytest.mark.parametrize("trunks", [True], indirect=True),
    pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 8}], indirect=True),
]


@pytest.fixture
async def handsets(canonical_browser, hass_admin_user, hass_ws_client, monkeypatch):
    hass = canonical_browser.hass
    monkeypatch.setattr("aioice.ice.get_host_addresses", lambda **kwargs: ["127.0.0.1"])
    monkeypatch.setattr(
        "homeassistant.components.web_rtc.async_get_ice_servers", lambda _hass: []
    )
    assert await async_setup_component(hass, "websocket_api", {})
    await companion_lab.async_setup(hass, {})
    companion.setup(hass)
    hass.bus.async_fire("companion_phone_ready")
    await hass.async_block_till_done()
    manager = hass.data["companion_phone"]
    provider = manager.providers["voip_stack"]
    clients = {}
    entries = []
    try:
        for name in ("Kitchen", "Hall"):
            entry = MockConfigEntry(
                domain="mobile_app",
                title=name,
                state=ConfigEntryState.LOADED,
                data={
                    "user_id": hass_admin_user.id,
                    "webhook_id": uuid4().hex,
                    "device_id": name,
                    "app_data": {},
                },
            )
            entry.add_to_hass(hass)
            entries.append(entry)
            phone = dr.async_get(hass).async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={("mobile_app", name)},
                name=name,
            )
            ws = clients[phone.id] = await hass_ws_client(hass)
            await ws.send_json(
                {
                    "id": 1,
                    "type": "companion_lab/subscribe",
                    "webhook_id": entry.data["webhook_id"],
                    "versions": [1],
                    "capabilities": ["notify", "calls.audio"],
                }
            )
            assert (await ws.receive_json())["success"]
            assert (await ws.receive_json())["event"]["type"] == "hello"
            assert manager.devices()[phone.id] == name
            await provider.async_bind(
                phone.id, hass_admin_user.id, canonical_browser.browser_endpoint_id
            )
        assert not manager.calls
        yield provider, clients
    finally:
        for device_id, client in clients.items():
            await provider.async_unbind(device_id)
            await client.close()
        await companion.shutdown(hass)
        await hass.data["companion_lab"].close()
        for entry in entries:
            entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def _event(ws, kind):
    async with asyncio.timeout(4):
        event = (await ws.receive_json())["event"]
    assert event["kind"] == kind
    return event


async def _command(ws, number, ref, action, **data):
    await ws.send_json(
        {
            "type": "companion_lab/call",
            "action": action,
            "id": number,
            "invitation_id": ref,
            **data,
        }
    )
    async with asyncio.timeout(5):
        return await ws.receive_json()


@pytest.mark.parametrize("action", ["answer", "decline", "cancel"])
async def test_two_ws_phones(canonical_browser, handsets, action, record_property):
    """Offer to two phones on the same account. Only one can adopt media."""
    owner = canonical_browser
    provider, clients = handsets
    a, b = clients.values()
    peer = owner.phones[0]
    peer.auto_answer = True
    pc = rtc.RTCPeerConnection(rtc.RTCConfiguration(iceServers=[]))
    pc.addTrack(Microphone())
    session = None
    try:
        result = await owner.hass.services.async_call(
            "voip_stack",
            "call",
            {"device_id": "browser-casa", "destination": "bedroom0"},
            blocking=True,
            return_response=True,
        )
        session = owner.calls.get_session(result["call"]["call_id"])
        starts = await asyncio.gather(_event(a, "start"), _event(b, "start"))
        one, two = (msg["invitation_id"] for msg in starts)
        shared = hasattr(owner.hass.data["companion_lab"], "ended")
        if shared:
            assert one == two and UUID(one).version == 4 and one != session.call_id
            assert not (await _command(b, 2, str(uuid4()), "answer"))["success"]
        else:
            assert one != two
            assert not (await _command(b, 2, one, "answer"))["success"]
        if action == "cancel":
            await owner.hass.services.async_call(
                "voip_stack",
                "hangup",
                {"device_id": "browser-casa", "call_id": session.call_id},
                blocking=True,
            )
            assert (await _event(a, "end"))["reason"] == "cancelled"
            assert (await _event(b, "end"))["reason"] == "cancelled"
            assert not peer.invites
        else:
            if action == "decline":
                assert (await _command(b, 3, two, "decline"))["event"][
                    "reason"
                ] == "declined"
                assert (await b.receive_json())["success"]
            assert (await _command(a, 2, one, "get"))["result"]["state"] == "ringing"
            assert (await _command(a, 3, one, "answer"))["result"][
                "state"
            ] == "connecting"
            await pc.setLocalDescription(await pc.createOffer())
            response = await _command(a, 4, one, "offer", sdp=pc.localDescription.sdp)
            await pc.setRemoteDescription(
                rtc.RTCSessionDescription(**response["result"])
            )
            await until(lambda: pc.connectionState == "connected", timeout=5)
            assert not peer.invites
            assert (await _command(a, 5, one, "ready"))["result"]["state"] == "active"
            if action == "answer":
                assert (await _event(b, "end"))["reason"] == "answered_elsewhere"
            await until(lambda: session.answer_committed)
            assert len(peer.invites) == 1
            sip = session.legs[peer.invites[0].header("Call-ID")].driver.client
            await assert_duplex(
                owner,
                peer,
                pc,
                sip.dialog.recv_format,
                sip.dialog.send_format,
                (sip.local_ip, sip.local_rtp_port),
                record_property,
            )
            assert (await _command(a, 6, one, "hangup"))["event"]["reason"] == "hangup"
            assert (await a.receive_json())["success"]
            await asyncio.wait_for(peer.bye.wait(), 3)
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert not provider.active
        assert resources(owner)["call_scoped_quiescent"]
        if action == "cancel":
            result = await owner.hass.services.async_call(
                "voip_stack",
                "call",
                {"device_id": "browser-casa", "destination": "bedroom0"},
                blocking=True,
                return_response=True,
            )
            session = owner.calls.get_session(result["call"]["call_id"])
            first, second = await asyncio.gather(_event(a, "start"), _event(b, "start"))
            fresh = first["invitation_id"]
            assert fresh not in (one, two)
            assert (fresh == second["invitation_id"]) is shared
            late = await _command(a, 2, one, "answer")
            if shared:
                assert late["result"] == {"state": "ended", "reason": "cancelled"}
            else:
                assert not late["success"]
            assert (await _command(a, 3, fresh, "get"))["result"]["state"] == "ringing"
            await owner.hass.services.async_call(
                "voip_stack",
                "hangup",
                {"device_id": "browser-casa", "call_id": session.call_id},
                blocking=True,
            )
            assert (await _event(a, "end"))["reason"] == "cancelled"
            assert (await _event(b, "end"))["reason"] == "cancelled"
            await asyncio.wait_for(session.terminated.wait(), 3)
            assert not provider.active and resources(owner)["call_scoped_quiescent"]
    finally:
        await pc.close()
        if session and session.live:
            await owner.hass.services.async_call(
                "voip_stack",
                "hangup",
                {"device_id": "browser-casa", "call_id": session.call_id},
                blocking=True,
            )


@pytest.mark.parametrize(
    ("winner", "both_answer"),
    [("sip", False), ("browser", False), ("ws", False), ("sip", True), ("ws", True)],
)
async def test_mixed_account(
    canonical_browser, handsets, hass_ws_client, hass_admin_user, winner, both_answer
):
    """A single provider awards the call across two phones, SIP and open cards."""
    from tests.document_media_test_inputs import connected_document
    from tests.test_account_callback_races_ha import _answer, _documents
    from tests.test_phone_callback_ha import _hangup, _start

    owner = canonical_browser
    provider, clients = handsets
    browsers = await _documents(owner, hass_ws_client)
    source, target = owner.phones
    source.auto_answer = False
    target.auto_answer = True
    a, b = clients.values()
    session = command = None
    pc = rtc.RTCPeerConnection(rtc.RTCConfiguration(iceServers=[]))
    pc.addTrack(Microphone())
    try:
        for device_id in clients:
            await provider.async_bind(device_id, hass_admin_user.id, "bedroom0")
        result = await _start(owner)
        session = owner.calls.get_session(result["call"]["call_id"])
        dial = session.artifacts.dial_attempt
        first, second = await asyncio.gather(_event(a, "start"), _event(b, "start"))
        await asyncio.wait_for(source.invited.wait(), 2)
        assert not target.invites
        shared = hasattr(owner.hass.data["companion_lab"], "ended")
        assert (first["invitation_id"] == second["invitation_id"]) is shared
        ref = first["invitation_id"]
        if winner == "browser":
            command = asyncio.create_task(_answer(owner, session, "callback-race-one"))
            async with connected_document(
                owner,
                "bedroom0",
                "callback-race-one",
                command=command,
                call_id=session.call_id,
            ):
                await asyncio.wait_for(command, 3)
                await until(lambda: session.answer_committed)
        else:
            assert (await _command(a, 2, ref, "answer"))["result"][
                "state"
            ] == "connecting"
            if both_answer:
                # The account serializes its media preparations. B may press
                # Answer while A sets up, but cannot take A's media grant.
                await b.send_json(
                    {
                        "id": 2,
                        "type": "companion_lab/call",
                        "invitation_id": second["invitation_id"],
                        "action": "answer",
                    }
                )
                state = await _command(b, 3, second["invitation_id"], "get")
                assert state["id"] == 3 and state["result"]["state"] == "connecting"
                assert not session.answer_committed
            if winner == "sip":
                source.answer()
            else:
                await pc.setLocalDescription(await pc.createOffer())
                answer = await _command(a, 3, ref, "offer", sdp=pc.localDescription.sdp)
                await pc.setRemoteDescription(
                    rtc.RTCSessionDescription(**answer["result"])
                )
                await until(lambda: pc.connectionState == "connected", timeout=5)
                assert not session.answer_committed
                assert (await _command(a, 4, ref, "ready"))["result"][
                    "state"
                ] == "active"
            await until(lambda: session.answer_committed)
        assert len(dial.adoptions) == len(target.invites) == 1
        if winner != "sip":
            await until(
                lambda: any(message.method == "CANCEL" for message in source.requests)
            )
        assert (await _event(b, "end"))["reason"] == "answered_elsewhere"
        if both_answer:
            lost = await asyncio.wait_for(b.receive_json(), 2)
            assert lost["id"] == 2
            if shared:
                assert lost["result"] == {"state": "ended", "reason": "answered_elsewhere"}
            else:
                assert not lost["success"]
        if shared:
            for number, action in enumerate(("get", "answer"), 4):
                assert (await _command(b, number, ref, action))["result"] == {
                    "state": "ended", "reason": "answered_elsewhere"
                }
        if winner == "ws":
            assert (await _command(a, 5, ref, "hangup"))["event"]["reason"] == "hangup"
            assert (await a.receive_json())["success"]
        else:
            assert (await _event(a, "end"))["reason"] == "answered_elsewhere"
            assert not (await _command(a, 5, ref, "ready"))["success"]
            assert session.live
            await _hangup(owner, session)
        await asyncio.wait_for(target.bye.wait(), 3)
        await asyncio.wait_for(session.terminated.wait(), 3)
        assert not provider.active and resources(owner)["call_scoped_quiescent"]
    finally:
        if session is not None and session.live:
            await _hangup(owner, session)
        if command is not None:
            command.cancel()
            await asyncio.gather(command, return_exceptions=True)
        for browser in browsers:
            await browser.close()
        await pc.close()


@pytest.mark.parametrize(
    ("cause", "reason"),
    [("declined", "declined_elsewhere"), ("timeout", "timeout"), ("media_error", "failed")],
)
async def test_terminal_decision(canonical_browser, handsets, cause, reason):
    """Project the PBX's terminal decision to both ringing subscribers."""
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    owner = canonical_browser
    provider, clients = handsets
    result = await owner.hass.services.async_call(
        "voip_stack",
        "call",
        {"device_id": "browser-casa", "destination": "bedroom0"},
        blocking=True,
        return_response=True,
    )
    session = owner.calls.get_session(result["call"]["call_id"])
    starts = await asyncio.gather(*(_event(ws, "start") for ws in clients.values()))
    await session.terminate(TerminationIntent(TerminalReason(cause)))
    shared = hasattr(owner.hass.data["companion_lab"], "ended")
    for ws, start in zip(clients.values(), starts, strict=True):
        event = await _event(ws, "end")
        assert event["reason"] == (reason if shared else "cancelled")
        if shared:
            result = await _command(ws, 2, start["invitation_id"], "get")
            assert result["result"] == {"state": "ended", "reason": reason}
    assert not provider.active and resources(owner)["call_scoped_quiescent"]
