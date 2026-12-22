"""Observe actual Web Audio source lifetime on a browser to SIP call."""

import asyncio

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip
from tests.support.native_authenticated_browser import NativeCard, native_browser_server
from tests.test_native_browser_authorization_chromium_ha import (
    lab as lab, native_local_accounts as native_local_accounts, until,
)

pytestmark = [pytest.mark.ha, pytest.mark.browser_real]


@pytest.fixture
async def calling_card(
    native_local_accounts, hass_client_no_auth, hass_admin_user, hass_access_token,
    tmp_path, caplog,
):
    caplog.set_level("WARNING", logger="aiohttp.access")
    caplog.set_level("WARNING", logger="homeassistant.components.websocket_api.http.connection")
    runtime = native_local_accounts
    client = await native_browser_server(runtime, hass_client_no_auth)
    source = runtime.runtime.endpoints.require("Reception")
    peer = runtime.phones[0]
    card = NativeCard()
    try:
        await card.start_native(client, tmp_path / "caller", hass_admin_user, hass_access_token,
                                device_id=source.ha_device_id)
        await until(lambda: runtime.runtime.browser_documents.count(source.endpoint_id) == 1)
        await card.command("progress")
        yield card, peer, runtime
    finally:
        await card.close()


async def progress_until(card, condition):
    async with asyncio.timeout(4):
        while not condition(state := await card.command("progress")):
            await asyncio.sleep(.02)
        return state


@pytest.mark.parametrize("final_status,alerted", [(486, True), (503, True), (486, False), (600, False)])
async def test_caller_hears_alert_and_terminal_signals_only_when_received(
    calling_card, final_status, alerted, monkeypatch,
):
    card, peer, runtime = calling_card
    peer.auto_answer = False
    if not alerted:
        def immediate_final(request, address, status, body=b""):
            if status == 180:
                reason = "Busy Here" if final_status == 486 else "Busy Everywhere"
                peer.transport.sendto(sip.build_uas_response(
                    request, final_status, reason, to_tag="bedroom"), address)
        monkeypatch.setattr(peer, "respond", immediate_final)
    await card.command("dial", destination="bedroom0")
    await asyncio.wait_for(peer.invited.wait(), 4)
    if alerted:
        state = await progress_until(card, lambda state: state["sources"])
        assert state["sources"] == [{"loop": True, "duration": 5, "ended": False}], state
        await card.command("add-card", state="remote_ringing", dashboard=final_status == 503)
        assert (await card.command("progress"))["sources"] == state["sources"]
        peer.final_status = final_status
        peer.answer()
    await until(lambda: not runtime.calls.sessions)
    state = await progress_until(card, lambda state: any(
        event[6] == final_status for event in state["events"]))
    expected = [True, False] if alerted else [False]
    assert [node["loop"] for node in state["sources"]] == expected, str(state["events"][-8:])
    assert state["sources"][-1]["duration"] == (0.6 if final_status == 503 else 1.5)
    state = await progress_until(card, lambda state: all(node["ended"] for node in state["sources"]))
    assert len(state["sources"]) == len(expected)
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("alerted", [True, False])
async def test_early_remote_audio_replaces_only_an_actual_ringback(calling_card, alerted, monkeypatch):
    card, peer, runtime = calling_card
    original = peer.respond

    def provisional(request, address, status, body=b""):
        if status == 180 and not alerted:
            return
        if status == 200 and body:
            contact = str(sip.SipUri("bedroom", *peer.transport.get_extra_info("sockname")))
            peer.transport.sendto(sip.build_uas_response(
                request, 183, "Session Progress", to_tag="bedroom", contact_uri=contact, body=body), address)
            return
        original(request, address, status, body)

    monkeypatch.setattr(peer, "respond", provisional)
    await card.command("dial", destination="bedroom0")
    await asyncio.wait_for(peer.invited.wait(), 4)
    async with asyncio.timeout(4):
        while not (snapshot := await card.command("snapshot"))["early_media"]:
            await asyncio.sleep(.02)
    assert snapshot["ringback"] is alerted and not snapshot["early_audio"]
    before = await card.command("progress")
    assert [node["loop"] for node in before["sources"]] == ([True] if alerted else [])
    destination = ("127.0.0.1", sdp.parse_sdp(peer.last_request.body)["media_port"])
    # A provider may prime the UDP flow with digital silence.
    for sequence in range(4):
        probe = rtp.build_packet(rtp.RtpPacket(peer.payload_type, sequence, sequence * 320,
            0x12345678, bytes(640)))
        await runtime.hass.loop.sock_sendto(peer.rtp_socket, probe, destination)
        await asyncio.sleep(.02)
    waiting = await card.command("snapshot")
    assert not waiting["early_audio"] and waiting["ringback"] is alerted
    assert not any(node["ended"] for node in (await card.command("progress"))["sources"])
    for sequence in range(4, 10):
        data = rtp.build_packet(rtp.RtpPacket(peer.payload_type, sequence, sequence * 320,
            0x12345678, b"\x10\x00" * 320))
        await runtime.hass.loop.sock_sendto(peer.rtp_socket, data, destination)
        await asyncio.sleep(.02)
    after = await progress_until(card, lambda state: any(e[5] for e in state["events"])
        and all(node["ended"] for node in state["sources"]))
    assert len(after["sources"]) == int(alerted)
    await card.command("hangup")
    await until(lambda: not runtime.calls.sessions)
    assert (await card.command("progress"))["sources"] == after["sources"]
    assert not runtime.runtime.rtp_port_pool.snapshot().used_ports
