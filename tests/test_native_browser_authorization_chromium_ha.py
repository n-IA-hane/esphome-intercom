"""HA session and media authorization in Chromium, without a card login."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import json
import re
import signal
from urllib.parse import urlencode

import pytest
from pytest_homeassistant.common import MockUser

from custom_components.voip_stack.ha.web.authorization import _endpoint_permission_entity_ids
from custom_components.voip_stack.ha.runtime.entity_identity import shared_entity_ids
from custom_components.voip_stack.ha.diagnostics.pbx_media_diagnostics import account_media_processing
from custom_components.voip_stack.ha.presentation.phone_state import phone_states
from custom_components.voip_stack.ha.directory.peer_snapshot import async_build_peer_snapshot as real_peer_snapshot
from tests.test_automation_originate_ha import lab as lab
from tests.test_browser_logical_availability_ha import resources
from tests.test_shared_account_codec_media_ha import measure_browser
from tests.support.native_authenticated_browser import NativeCard, native_browser_server


pytestmark = [pytest.mark.ha, pytest.mark.browser_real]


async def until(predicate, seconds=6):
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(.01)


async def media_stats(card, predicate, seconds=8):
    async with asyncio.timeout(seconds):
        while True:
            stats = await card.command("stats")
            if predicate(stats):
                return stats
            await asyncio.sleep(.02)


@pytest.fixture
async def native_local_accounts(lab, monkeypatch):
    """Two persisted SIP accounts declared for HA, without SIP in the browser."""
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.sip import invite_router
    from custom_components.voip_stack.ha.directory import peer_snapshot
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
    from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers
    from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
    from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry
    from custom_components.voip_stack.ha.configuration.store import config_entry

    entry = config_entry(lab.hass)
    for name in ("Reception", "Office"):
        subentry = ConfigSubentry(subentry_type="phone", title=name, unique_id=f"phone:{name}", data={
            "kind": "sip_account", "name": name, "username": name, "username_source": "user",
            "password": "isolated-fixture-only", "enabled": True,
            "ha_bindings": [{"source": "migration", "enabled": True}],
        })
        lab.hass.config_entries.async_add_subentry(entry, subentry)
        endpoint = endpoint_from_subentry(entry, subentry)
        lab.runtime.endpoints.register(endpoint)
        device = async_ensure_endpoint_device(lab.hass, entry, endpoint, lab.runtime.endpoints)
        entity = er.async_get(lab.hass).async_get_or_create("event", "voip_stack", f"{name}-call",
            config_entry=entry, device_id=device.id, suggested_object_id=f"{name.lower()}_call")
        lab.runtime.endpoints.update(name, entity_ids=(entity.entity_id,))
    # The base lab replaces this callable before fixtures execute. Capture the
    # real implementation at module import so its consumers all retain the
    # production roster without accidentally setting a mock as its own effect.
    peer_snapshot.async_build_peer_snapshot.side_effect = real_peer_snapshot
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", roster_from_peers)
    monkeypatch.setattr(invite_router, "_roster_from_peers", roster_from_peers)
    lab.runtime.directory.replace(compose_directory_entries(lab.hass, [],
        _integration_services(lab.hass).get("registrar").registered_roster_entries()))
    bindings = HaCardBindings(lab.hass, entry, lab.runtime,
        lambda ids: recompute_account_availability(lab.hass, ids))
    lab.runtime.ha_bindings = bindings
    await bindings.async_start()
    from custom_components.voip_stack.ha.composition.browser_document_runtime import bind_entry_documents
    documents = bind_entry_documents(lab.hass, lab.runtime)
    recompute_account_availability(lab.hass)
    try:
        yield lab
    finally:
        documents.close()
        await bindings.async_close()


async def test_HA_session_media_permissions_two_accounts_and_real_reload(
    native_local_accounts, hass_client_no_auth, hass_admin_user, hass_access_token, tmp_path, caplog,
):
    # Native access logging otherwise prints short-lived signed URL credentials.
    caplog.set_level("WARNING", logger="aiohttp.access")
    caplog.set_level("WARNING", logger="homeassistant.components.websocket_api.http.connection")
    caplog.set_level("ERROR", logger="homeassistant.components.http.ban")
    runtime = native_local_accounts
    client = await native_browser_server(runtime, hass_client_no_auth)
    source = runtime.runtime.endpoints.require("Reception")
    target = runtime.runtime.endpoints.require("Office")
    shared = shared_entity_ids(runtime.hass)["call_event"]
    operator = MockUser(name="Office operator").add_to_hass(runtime.hass)
    operator.mock_policy({"entities": {"entity_ids": {
        shared: {"read": True, "control": True},
        **{identity: {"read": True, "control": True}
           for identity in _endpoint_permission_entity_ids(runtime.hass, target)},
    }}})
    refresh = await runtime.hass.auth.async_create_refresh_token(operator, str(client.make_url("/")))
    operator_token = runtime.hass.auth.async_create_access_token(refresh)
    caller, callee, spectator = NativeCard(), NativeCard(), NativeCard()
    evidence = {"witness": "HA session and media authorization with Chromium",
        "http_boundary": "native HA middleware", "control": "/api/websocket",
        "signed_paths": "native auth/sign_path", "ready_bypassed": False,
        "participants": "two real Chromium documents, two HA users, two saved accounts",
        "sip_in_browser": False, "physical_device": False,
        "http_port": client.server.port, "sip_port": runtime.runtime.transport_config["sip_port"]}
    try:
        unsigned = await client.get("/api/voip_stack/ws")
        assert unsigned.status == 401
        evidence["unsigned_media_status"] = unsigned.status
        await caller.start_native(client, tmp_path / "caller", hass_admin_user, hass_access_token,
                                  device_id=source.ha_device_id, microphone_hz=650)
        await callee.start_native(client, tmp_path / "callee", operator, operator_token,
                                  device_id=target.ha_device_id, microphone_hz=950)
        await until(lambda: runtime.runtime.browser_documents.count(source.endpoint_id) == 1
            and runtime.runtime.browser_documents.count(target.endpoint_id) == 1)
        denied_state = await callee.command("control", command={"type": "voip_stack/account_state",
            "device_id": source.ha_device_id})
        assert not denied_state["success"] and "unauthorized" in denied_state["error"].lower()
        await caller.command("dial", destination="Office")
        await callee.command("wait-answer")
        await callee.command("answer")
        await asyncio.gather(*(media_stats(browser, lambda state: state["card"]["audioReady"]
            and state["card"]["stats"].get("received", 0) >= 40
            and state["card"]["stats"].get("sent", 0) >= 40)
            for browser in (caller, callee)))
        # Both producers are now live. Measure fresh views of the same duplex
        # phase, rather than a caller snapshot captured before callee startup.
        first, second = await asyncio.gather(caller.command("stats"), callee.command("stats"))
        call_id = first["card"]["callId"]
        document_id = second["card"]["mediaClientId"]
        assert call_id and second["card"]["callId"] == call_id
        assert first["native_auth"] == second["native_auth"] == ["auth_required", "auth_ok"]
        session = runtime.calls.get_session(call_id)
        assert session.controllers.endpoint_user_ids == {"Reception": hass_admin_user.id, "Office": operator.id}
        connection = runtime.calls.resource_for(call_id, "relay")
        assert connection is not None and connection.connected
        for endpoint_id, user_id in (("Reception", hass_admin_user.id), ("Office", operator.id)):
            participant = find_document_participant(session, endpoint_id)
            assert participant is not None and participant.driver.current()
            assert document_audio_port(participant).attachment.current
            grant = session.controllers.document_grant_for(participant.leg_id)
            assert grant.leg is participant and grant.user_id == user_id
            calls = phone_states(runtime.hass)[endpoint_id]["calls"]
            state, attributes = account_media_processing(runtime.runtime, endpoint_id, calls)
            assert state in {"processed", "mixed"}
            occurrence, = attributes["calls"]
            assert occurrence["call_id"] == call_id
            assert occurrence["audio_tx"] == occurrence["audio_rx"] == "repacketized"
        evidence["duplex"] = {"Reception_rx": measure_browser(first, call_id, "rx", 950),
            "Office_rx": measure_browser(second, call_id, "rx", 650),
            "Reception_tx": measure_browser(first, call_id, "tx", 650),
            "Office_tx": measure_browser(second, call_id, "tx", 950)}
        sibling = await callee.command("add-card")
        assert sibling["mediaClientId"] == document_id
        same_document = await media_stats(callee, lambda state: len(state["active_media"]) == 1)
        assert same_document["media_connections"] == 1
        evidence["same_document"] = {"cards": 2, "audio_websockets": 1}
        denied = await callee.command("control", command={"type": "call_service", "domain": "voip_stack",
            "service": "hangup", "service_data": {"device_id": source.ha_device_id, "call_id": call_id}})
        assert not denied["success"] and "unauthorized" in denied["error"].lower(), denied
        impersonation = "/api/voip_stack/ws?" + urlencode({"endpoint_id": target.endpoint_id,
            "call_id": call_id, "client_id": document_id})
        denied_admin = await caller.command("signed-fetch", path=impersonation)
        # HA's native view adapter maps Unauthorized to HTTP 401. The older
        # synthetic HTTP fixture mapped it to 403, so keep this native contract.
        assert denied_admin == {"status": 401, "signed": True}
        evidence["two_users"] = {"foreign_state_denied": True, "foreign_hangup_denied": True,
            "administrator_cannot_take_other_participation": denied_admin}
        await spectator.start_native(client, tmp_path / "new-page", operator, operator_token,
                                     device_id=target.ha_device_id)
        observer = await media_stats(spectator, lambda state: state["card"]["state"] == "in_call")
        assert observer["card"]["mediaClientId"] != document_id
        assert not observer["active_media"] and not observer["card"]["active"]
        path = "/api/voip_stack/ws?" + urlencode({"endpoint_id": target.endpoint_id,
            "call_id": call_id, "client_id": observer["card"]["mediaClientId"]})
        rejected = await spectator.command("signed-fetch", path=path)
        assert rejected == {"status": 409, "signed": True}
        evidence["new_document_while_attached"] = rejected
        old_owner = next(owner for owner in runtime.runtime.media.owners_for("audio").values()
                         if owner.client_id == document_id)
        reloaded = await callee.command("reload")
        assert reloaded == {"before": document_id, "after": document_id, "navigation": "reload"}
        after = await media_stats(callee, lambda state: state["card"]["callId"] == call_id
            and state["card"]["audioReady"] and len(state["active_media"]) == 1
            and state["card"]["stats"].get("received", 0) >= 40)
        assert after["native_auth"] == ["auth_required", "auth_ok"]
        assert after["media_connections"] == 2
        assert len(runtime.runtime.media.owners_for("audio")) == 2
        assert old_owner.released.is_set()
        assert old_owner not in runtime.runtime.media.owners_for("audio").values()
        evidence["real_reload"] = {**reloaded, "audio_websockets_for_Office": 1,
            "same_session": runtime.calls.get_session(call_id) is session}
        await callee.close()
        await until(lambda: len(runtime.runtime.media.owners_for("audio")) == 1)
        rejected_after = await spectator.command("signed-fetch", path=path)
        assert rejected_after == {"status": 409, "signed": True}
        evidence["new_document_after_disconnect"] = rejected_after
        assert runtime.calls.get_session(call_id) is session and session.live
        await caller.command("hangup")
        await until(lambda: not runtime.calls.sessions)
        await until(lambda: resources(runtime)["call_scoped_quiescent"])
        evidence["cleanup"] = resources(runtime)
    finally:
        for name, browser in (("caller", caller), ("callee", callee), ("spectator", spectator)):
            if browser.process is not None and browser.process.returncode is None:
                try:
                    evidence[f"last_{name}"] = await browser.command("stats")
                except (TimeoutError, RuntimeError, BrokenPipeError) as error:
                    evidence[f"last_{name}"] = {"error": str(error)}
        for session in list(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_done"))
        for browser in (caller, callee, spectator):
            await browser.close()
        (tmp_path / "HA_SESSION_MEDIA_AUTHORIZATION.json").write_text(json.dumps(evidence, indent=2) + "\n")


@pytest.mark.parametrize("route", ["direct_uri", "shared_account"])
async def test_real_Chromium_audio_round_trip_through_independent_SIPp_RTP_echo(
    native_local_accounts, hass_client_no_auth, hass_admin_user, hass_access_token,
    tmp_path, unused_udp_port_factory, caplog, route,
):
    """Qualify G.711 and real UDP echo separately from raw-PCAP community tests."""
    from tests.sip_peer_sockets import bind_media_pair
    from tests.support.unprivileged_sipp import sipp_peer, trace_receipt, register_sipp_account

    caplog.set_level("WARNING", logger="aiohttp.access")
    caplog.set_level("WARNING", logger="homeassistant.components.websocket_api.http.connection")
    runtime = native_local_accounts
    client = await native_browser_server(runtime, hass_client_no_auth)
    source = runtime.runtime.endpoints.require("Reception")
    peer_port = unused_udp_port_factory()
    media, rtcp = bind_media_pair()
    media_port = media.getsockname()[1]
    media.close()
    rtcp.close()
    card, observer = NativeCard(), NativeCard()
    evidence = {"peer": "independent SIPp UAS and RTP echo",
        "transport": "ordinary loopback UDP", "codec": "PCMU",
        "scope": "real Chromium microphone/READY, SIP/SDP and audio round trip through external RTP echo",
        "limitations": "Echo validates transport round trip, not an independent peer codec decoder or physical device",
        "community_packet_capture": False, "sip_in_browser": False, "route": route, "passed": False}
    try:
        destination = f"sip:echo@127.0.0.1:{peer_port}"
        if route == "shared_account":
            from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount

            registrar = _integration_services(runtime.hass).get("registrar")
            registrar.update_accounts([*registrar.accounts.values(),
                SipAccount("Office", "Office", "isolated-fixture-only")])
            evidence["registration"] = await register_sipp_account(tmp_path / "registration",
                runtime.runtime.transport_config["sip_port"], peer_port, "Office", "isolated-fixture-only")
            assert len(registrar.registered_contacts("Office")) == 1
            destination = "Office"
            target = runtime.runtime.endpoints.require("Office")
            await observer.start_native(client, tmp_path / "observer", hass_admin_user, hass_access_token,
                                        device_id=target.ha_device_id)
        async with sipp_peer(tmp_path / "sipp", peer_port, media_port=media_port) as peer:
            try:
                await card.start_native(client, tmp_path / "chromium", hass_admin_user, hass_access_token,
                                        device_id=source.ha_device_id, microphone_hz=650)
                await card.command("dial", destination=destination)
                state = await media_stats(card, lambda state: state["card"]["audioReady"]
                    and state["card"]["stats"].get("received", 0) >= 60
                    and state["card"]["stats"].get("sent", 0) >= 60)
                call_id = state["card"]["callId"]
                assert call_id and state["native_auth"] == ["auth_required", "auth_ok"]
                assert len(state["active_media"]) == 1 and not state["errors"]
                if route == "shared_account":
                    observed = await media_stats(observer, lambda view: view["card"]["state"] == "in_call")
                    observed_snapshot = await observer.command("snapshot")
                    assert not observed["active_media"] and not observed["card"]["active"]
                    assert not observed["card"]["tracks"] and not observed_snapshot["can_attach_media"]
                    assert len(runtime.runtime.media.owners_for("audio")) == 1
                    evidence["SIP_winner_HA_observer"] = {"state": observed["card"]["state"],
                        "media_websockets": 0, "microphone_tracks": 0,
                        "can_attach_media": observed_snapshot["can_attach_media"]}
                # The browser owns native frames; RTP belongs to the exact
                # permanent SIP participant talking to this independent peer.
                session = runtime.calls.get_session(call_id)
                browser_participant = find_document_participant(session, source.endpoint_id)
                assert browser_participant is not None and browser_participant.driver.current()
                assert document_audio_port(browser_participant).attachment.current
                peer_participants = [leg for leg in session.legs.values()
                    if leg.sip_call_id and leg.dialog is not None
                    and leg.dialog.dialog is not None
                    and leg.dialog.dialog.remote_sip_port == peer_port]
                assert len(peer_participants) == 1
                peer_participant = peer_participants[0]
                peer_audio = peer_participant.media.audio
                await until(lambda: peer_audio.tx_packets >= 40 and peer_audio.rx_packets >= 40, seconds=7)
                snapshot = await card.command("snapshot")
                assert snapshot["generation"] == session.generation
                assert snapshot["rtp_tx_packets"] == snapshot["rtp_rx_packets"] == 0
                assert snapshot["selected_tx_rtp_format"] == snapshot["selected_rx_rtp_format"] == "local/websocket"
                assert peer_participant.driver.current() and not peer_audio.closed
                evidence["snapshot"] = snapshot
                # The shared account fork has a browser-facing L16 leg and an
                # independently negotiated SIP destination. Check the actual
                # SIP dialog rather than confusing its codec with the browser
                # participant's public media projection.
                dialogs = [candidate.dialog for candidate in sip_calls.sip_clients_snapshot(runtime.calls).values()
                    if candidate.dialog is not None and candidate.dialog.remote_sip_port == peer_port]
                assert len(dialogs) == 1
                assert peer_participant.dialog.dialog is dialogs[0]
                peer_formats = {"tx": dialogs[0].send_format.wire_token(),
                    "rx": dialogs[0].recv_format.wire_token()}
                assert all("PCMU" in value for value in peer_formats.values())
                assert snapshot["selected_tx_rtp_format"] and snapshot["selected_rx_rtp_format"]
                evidence["independent_peer_formats"] = peer_formats
                evidence["audio"] = {"microphone_tx": measure_browser(state, call_id, "tx", 650),
                    "external_echo_rx": measure_browser(state, call_id, "rx", 650),
                    "browser": state["card"], "rtp_tx_packets": peer_audio.tx_packets,
                    "rtp_rx_packets": peer_audio.rx_packets,
                    "rtp_participant_id": peer_participant.leg_id,
                    "sip_wire_call_id": peer_participant.sip_call_id}
                assert peer_audio.tx_packets >= 40 and peer_audio.rx_packets >= 40
                # SIPp clears echo sockets before its final screen. SIGUSR2 is
                # its documented read-only statistics dump while the call lives.
                peer.send_signal(signal.SIGUSR2)
                screen_path = tmp_path / "sipp/sip-screen.log"
                await card.command("hangup")
                # OPTIONS probes count as completed SIPp scenarios, so this
                # contact is deliberately not capped at one scenario.
                # Graceful stop waits for the real INVITE dialog to complete.
                peer.send_signal(signal.SIGUSR1)
                assert await asyncio.wait_for(peer.wait(), 6) == 0, (tmp_path / "sipp/console.log").read_text()
                # The trace stream uses stdio buffering. Read the live dump
                # after normal process exit has flushed it, rather than
                # requiring a partly written file to exceed its buffer size.
                screen = screen_path.read_text()
                echoed = [int(value) for value in re.findall(r"(\d+) Total echo RTP pckts 1st stream", screen)]
                assert echoed and max(echoed) >= 40, screen
                evidence["independent_echo_packets"] = max(echoed)
                trace, receipt = trace_receipt(tmp_path / "sipp")
                for value in ("INVITE sip:", "SIP/2.0 180 Ringing", "SIP/2.0 200 OK", "ACK sip:", "BYE sip:"):
                    assert value in trace, (value, trace)
                await until(lambda: not runtime.calls.sessions and resources(runtime)["call_scoped_quiescent"])
                evidence.update(receipt, passed=True, cleanup=resources(runtime),
                                peer_exit=peer.returncode, peer_pid=peer.pid)
            except BaseException as error:
                evidence["error"] = repr(error)
                raise
            finally:
                # Keep the independent peer alive until HA can complete BYE.
                for session in list(runtime.calls.sessions.values()):
                    await runtime.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_done"))

    finally:
        if card.process is not None and card.process.returncode is None:
            try:
                evidence["last_browser"] = await card.command("stats")
            except (TimeoutError, RuntimeError, BrokenPipeError) as error:
                evidence["driver_error"] = str(error)
        for session in list(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_done"))
        await card.close()
        await observer.close()
        (tmp_path / "SIPP_CHROMIUM_RTP_ECHO.json").write_text(json.dumps(evidence, indent=2) + "\n")


@pytest.mark.parametrize("destination", ["voicemail", "browser", "callee-leaves"])
async def test_closing_chromium_releases_the_audio_call_after_reload_grace(
    native_local_accounts, hass_client_no_auth, hass_admin_user, hass_access_token, tmp_path, caplog,
    record_property, destination,
):
    """Closing either document releases the call even without a hangup command."""
    from homeassistant.core import callback
    from custom_components.voip_stack.drivers.ws.web_participation_driver import AUDIO_RESUME_SECONDS
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.ha.configuration.phone_config import update_phone_subentry
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from custom_components.voip_stack.ha.media.mailbox import get_archive, message_duration
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT

    caplog.set_level("WARNING", logger="aiohttp.access")
    caplog.set_level("WARNING", logger="homeassistant.components.websocket_api.http.connection")
    runtime = native_local_accounts
    hass = runtime.hass
    hass.config.media_dirs = {"local": str(tmp_path / "media")}
    client = await native_browser_server(runtime, hass_client_no_auth)
    source = runtime.runtime.endpoints.require("Reception")
    target = runtime.runtime.endpoints.require("Office")
    recording = asyncio.Event()

    @callback
    def observe(event):
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    remove = hass.bus.async_listen(CALL_EVENT, observe)
    caller, callee = NativeCard(), NativeCard()
    try:
        if destination == "voicemail":
            update_phone_subentry(hass, config_entry(hass), "Office", {
                "voicemail": {"enabled": True, "max_seconds": 60},
                "call_policy": {"always": {"kind": "voicemail", "target": "Office"}},
            })
        else:
            await callee.start_native(client, tmp_path / "callee", hass_admin_user, hass_access_token,
                device_id=target.ha_device_id)
        await caller.start_native(client, tmp_path / "caller", hass_admin_user, hass_access_token,
            device_id=source.ha_device_id)
        await caller.command("dial", destination="Office")
        if destination == "voicemail":
            await asyncio.wait_for(recording.wait(), 6)
        else:
            await callee.command("wait-answer")
            await callee.command("answer")
        leaving, endpoint = (callee, "Office") if destination == "callee-leaves" else (caller, "Reception")
        before = (await leaving.command("stats"))["card"]["stats"].get("sent", 0)
        stats = await media_stats(leaving, lambda state: state["card"]["audioReady"]
            and state["card"]["stats"].get("sent", 0) >= before + 70)
        session = runtime.calls.get_session(stats["card"]["callId"])
        leg = find_document_participant(session, endpoint)
        lease = document_audio_port(leg).document
        assert lease.current
        start = hass.loop.time()
        await leaving.close()
        await asyncio.wait_for(lease.released.wait(), 2)
        record_property("released_after_s", hass.loop.time() - start)
        await asyncio.wait_for(session.terminated.wait(), AUDIO_RESUME_SECONDS + 3)
        elapsed = hass.loop.time() - start
        record_property("closed_after_s", elapsed)
        assert AUDIO_RESUME_SECONDS - .1 <= elapsed < AUDIO_RESUME_SECONDS + 3
        assert session.terminal_reason == TerminalReason.MEDIA_ERROR
        assert session.termination_intent.actor_endpoint_id == endpoint
        assert not runtime.calls.sessions
        if destination == "voicemail":
            archive = await get_archive(hass)
            message, = archive.list("Office")
            record_property("stored_duration_s", message_duration(message))
            assert 0 < message_duration(message) < 10
        await until(lambda: resources(runtime)["call_scoped_quiescent"])
    finally:
        remove()
        for active in tuple(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(active.call_id,
                intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_done"))
        await caller.close()
        await callee.close()
