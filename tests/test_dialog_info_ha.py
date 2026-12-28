"""BLF uses canonical call ownership and the existing SIP subscription owner."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import bind_document_audio, document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_for


from .support.sip_policy import configured_registrar_policy

import asyncio
import time
from xml.etree import ElementTree

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.presentation.call_projection import publish_bridge_projection
from custom_components.voip_stack.ha.composition.sip_events import compose_sip_application
from custom_components.voip_stack.drivers.sip.sip_registrar import SipRegistrar, SipAccount, SipRegistration
from .test_automation_originate_ha import lab as lab
from .test_trunk_calls_ha import trunks as trunks
from .test_sip_phone_transfers_ha import registered_phones as registered_phones

pytestmark = pytest.mark.ha
NS = {"d": "urn:ietf:params:xml:ns:dialog-info"}


def subscribe(*, tag="", event="dialog", expires=300, accept="application/dialog-info+xml", cseq=1, call_id="watch-101", target="101"):
    return sip.parse_message(sip.build_request("SUBSCRIBE", f"sip:{target}@127.0.0.1", [
        ("From", "<sip:watcher@127.0.0.1>;tag=watcher"),
        ("To", f"<sip:{target}@127.0.0.1>" + (f";tag={tag}" if tag else "")),
        ("Contact", "<sip:watcher@127.0.0.3:5060>"),
        ("Call-ID", call_id), ("CSeq", f"{cseq} SUBSCRIBE"),
        ("Event", event), ("Expires", str(expires)), ("Accept", accept),
    ]))


@pytest.fixture
async def blf(lab):
    lab.calls.bind_endpoint_registry(lab.runtime.endpoints)
    lab.runtime.endpoints.update("bedroom0", extension="101")
    registrar = SipRegistrar(policy=configured_registrar_policy(), enabled=True, accounts=[SipAccount("watcher", "Watcher", "test-only")],
                             local_ip="127.0.0.1", local_sip_port=5060)
    registrar.registrations["watcher"] = SipRegistration(
        username="watcher", contact_uri="sip:watcher@127.0.0.3:5060", source_host="127.0.0.3",
        source_port=5060, transport="UDP", expires_at=time.time() + 300,
    )
    methods, notifications = compose_sip_application(lab.hass, registrar), asyncio.Queue()
    async def send(_request, _address, result):
        await notifications.put(result.follow_up)
        return sip.SipMessage(status_code=200, reason="OK")
    yield methods, notifications, send
    await methods.stop()
    assert not methods.tasks and methods.dialog_unsubscribe is None


async def test_blf_tracks_ringing_answer_multiple_calls_and_final_idle(lab, blf):
    methods, notifications, send = blf
    initial = await methods.handle(subscribe(), ("127.0.0.3", 5060), "UDP", send)
    assert initial.status == 200
    initial.follow_up_scheduler()
    root = ElementTree.fromstring((await asyncio.wait_for(notifications.get(), 1)).body)
    assert root.attrib == {"entity": "sip:101@127.0.0.1", "version": "0", "state": "full"}
    assert not root.findall("d:dialog", NS)
    first = lab.calls.upsert("first", state="ringing", owner="router", route_kind="sip",
                             source_endpoint_id="other", dest_endpoint_id="bedroom0")
    lab.calls.observe_leg(first.call_id, "first-wire", kind=LegKind.SIP, role="callee", state="ringing", endpoint_id="bedroom0")
    lab.calls.claim_endpoint(first.call_id, "bedroom0", role="destination")
    publish_bridge_projection(lab.hass, first)
    ringing = ElementTree.fromstring((await asyncio.wait_for(notifications.get(), 1)).body)
    assert ringing.find("d:dialog/d:state", NS).text == "early"
    lab.calls.transition(first.call_id, state="in_call")
    lab.calls.observe_leg(first.call_id, "first-wire", kind=LegKind.SIP, role="callee", state="in_call", endpoint_id="bedroom0")
    publish_bridge_projection(lab.hass, first)
    answered = ElementTree.fromstring((await asyncio.wait_for(notifications.get(), 1)).body)
    assert answered.find("d:dialog/d:state", NS).text == "confirmed"
    publish_bridge_projection(lab.hass, first)
    await lab.hass.async_block_till_done()
    assert notifications.empty()
    second = lab.calls.upsert("second", state="connecting", owner="router", route_kind="sip",
                              source_endpoint_id="bedroom0")
    lab.calls.claim_endpoint(second.call_id, "bedroom0", role="source")
    publish_bridge_projection(lab.hass, second)
    concurrent = ElementTree.fromstring((await asyncio.wait_for(notifications.get(), 1)).body)
    assert len(concurrent.findall("d:dialog", NS)) == 2
    await lab.calls.terminate_call_wait(first.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "remote_hangup"))
    publish_bridge_projection(lab.hass, first, intent=first.termination_intent)
    remaining = ElementTree.fromstring((await asyncio.wait_for(notifications.get(), 1)).body)
    assert len(remaining.findall("d:dialog", NS)) == 1
    await lab.calls.terminate_call_wait(second.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "remote_hangup"))
    publish_bridge_projection(lab.hass, second, intent=second.termination_intent)
    idle = ElementTree.fromstring((await asyncio.wait_for(notifications.get(), 1)).body)
    assert not idle.findall("d:dialog", NS)
    assert [int(item.attrib["version"]) for item in (root, ringing, answered, concurrent, remaining, idle)] == list(range(6))


async def test_blf_refresh_keeps_dialog_version_and_removal_terminates_subscription(lab, blf):
    methods, notifications, send = blf
    first = await methods.handle(subscribe(expires=7200), ("127.0.0.3", 5060), "UDP", send)
    # The dialog-only lease contract caps full-snapshot recovery at 60 seconds.
    assert dict(first.headers)["Expires"] == "60"
    first.follow_up_scheduler()
    await asyncio.wait_for(notifications.get(), 1)
    refreshed = await methods.handle(subscribe(tag=first.to_tag, event="DIALOG", cseq=2), ("127.0.0.3", 5060), "UDP", send)
    assert refreshed.status == 200 and refreshed.to_tag == first.to_tag
    assert len(methods.subscriptions) == 1
    refreshed.follow_up_scheduler()
    refreshed_notify = await asyncio.wait_for(notifications.get(), 1)
    assert ElementTree.fromstring(refreshed_notify.body).attrib["version"] == "1"
    lab.runtime.endpoints.remove("bedroom0")
    final = await asyncio.wait_for(notifications.get(), 1)
    assert dict(final.headers)["Subscription-State"] == "terminated;reason=noresource"
    assert not methods.subscriptions
    assert methods.dialog_unsubscribe is None


@pytest.mark.parametrize("changes,status", [
    ({"tag": "unknown"}, 481), ({"accept": "application/pidf+xml"}, 406),
    ({"event": "dialog;from-tag=alone"}, 400), ({"expires": -1}, 400),
])
async def test_invalid_blf_subscription_does_not_create_state(blf, changes, status):
    methods, _notifications, send = blf
    result = await methods.handle(subscribe(**changes), ("127.0.0.3", 5060), "UDP", send)
    assert result.status == status
    assert not methods.subscriptions and methods.dialog_unsubscribe is None


async def test_dialog_filter_uses_monitored_phone_tags_and_does_not_mix_dialogs(lab, blf):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    methods, _notifications, send = blf
    lab.calls.upsert("parent", state="in_call", owner="bridge", source_endpoint_id="other",
                     dest_endpoint_id="bedroom0")
    lab.calls.add_leg("parent", "wire", kind=LegKind.SIP, role="callee", state="in_call", endpoint_id="bedroom0")
    client = SimpleNamespace(dialog=object(), dialog_ids=sip.SipDialogIds("wire", "ha-tag", "phone-tag"),
                             on_refer=None, terminate=AsyncMock(), close=AsyncMock())
    sip_calls.attach_sip_client(lab.calls, "parent", "wire", client, state="in_call")
    lab.calls.claim_endpoint("parent", "bedroom0", role="destination")
    for index, remote in enumerate(("ha-tag", "wrong")):
        result = await methods.handle(subscribe(
            call_id=f"filtered-{index}",
            event=f'dialog;call-id="wire";to-tag=phone-tag;from-tag={remote}',
        ), ("127.0.0.3", 5060), "UDP", send)
        assert result.status == 200
        root = ElementTree.fromstring(result.follow_up.body)
        dialogs = root.findall("d:dialog", NS)
        if index == 0:
            assert len(dialogs) == 1
            assert dialogs[0].attrib["local-tag"] == "phone-tag"
            assert dialogs[0].attrib["remote-tag"] == "ha-tag"
        else:
            assert dialogs == []


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("registered_phones", [{"manual": "transfer_c"}], indirect=True)
async def test_sipp_observes_baresip_ring_answer_hangup_and_resource_removal(registered_phones, trunks, tmp_path):
    import shutil
    import socket
    from pathlib import Path

    executable = shutil.which("sipp")
    if executable is None:
        pytest.skip("SIPp is not installed")
    lab = trunks
    registrar = _integration_services(lab.hass).get("registrar")
    registrar.update_accounts([*registrar.accounts.values(), SipAccount("blfwatch", "BLF watcher", "isolated-test-only")])
    lab.runtime.endpoints.update("transfer_c", extension="101", device_id="blf-phone-device")
    methods = _integration_services(lab.hass).get("sip_application")
    from homeassistant.helpers.trigger import TriggerConfig
    from custom_components.voip_stack.trigger import PhoneStateTrigger
    from custom_components.voip_stack.ha.automation.automation_context import current_execution
    native, native_tasks = [], []
    subject = PhoneStateTrigger(lab.hass, TriggerConfig("voip_stack.phone_state_changed",
        options={"phone": "blf-phone-device", "to": "held"}))
    def run(payload, _description, _context):
        async def observe():
            native.append((current_execution.get().token, payload["phone"]["state"]))
        task = asyncio.create_task(observe())
        native_tasks.append(task)
        return task
    detach = await subject.async_attach_runner(run)
    scenario = Path(__file__).parent / "fixtures/sipp/dialog-subscription.xml"
    messages = tmp_path / "dialog-messages.log"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = await asyncio.create_subprocess_exec(
        executable, f'127.0.0.1:{lab.runtime.transport_config["sip_port"]}',
        "-sf", str(scenario), "-i", "127.0.0.1", "-p", str(port), "-m", "1",
        "-trace_msg", "-message_file", str(messages), "-trace_err", "-error_file", str(tmp_path / "dialog-errors.log"),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=tmp_path,
    )
    async def wait_for(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                if process.returncode is not None:
                    raise AssertionError((await process.communicate())[0].decode())
                await asyncio.sleep(0.01)
    def captured():
        return messages.read_text() if messages.exists() else ""
    try:
        await wait_for(lambda: bool(methods.subscriptions))
        caller, _operator, destination = registered_phones
        await asyncio.to_thread(caller.dial, "transfer_c", wait_for="180 Ringing")
        await wait_for(lambda: "early</state>" in captured())
        await asyncio.to_thread(destination.command, "/accept")
        await asyncio.to_thread(caller.wait_for, "Call established", 3)
        await wait_for(lambda: "confirmed</state>" in captured())
        before_hold=len(captured())
        await asyncio.to_thread(destination.command, "/hold")
        await wait_for(lambda: 'pname="+sip.rendering" pval="no"' in captured()[before_hold:])
        from custom_components.voip_stack.ha.presentation.phone_state import phone_states
        assert phone_states(lab.hass)["transfer_c"]["state"] == "held"
        await asyncio.gather(*native_tasks)
        assert native == [(next(iter(lab.calls.sessions.values())).token, "held")]
        before_resume=len(captured())
        await asyncio.to_thread(destination.command, "/resume")
        await wait_for(lambda: "confirmed</state>" in captured()[before_resume:])
        assert 'pname="+sip.rendering" pval="no"' not in captured()[before_resume:]
        assert phone_states(lab.hass)["transfer_c"]["state"] == "in_call"
        await asyncio.to_thread(caller.hangup)
        await wait_for(lambda: not lab.calls.sessions)
        lab.runtime.endpoints.remove("transfer_c")
        output, _ = await asyncio.wait_for(process.communicate(), 5)
        assert process.returncode == 0, output.decode()
        documents = [ElementTree.fromstring(line.strip()) for line in captured().splitlines()
                     if line.strip().startswith("<dialog-info")]
        assert len(documents) >= 4
        versions = [int(item.attrib["version"]) for item in documents]
        assert versions == list(range(len(documents)))
        assert not documents[0].findall("d:dialog", NS) and not documents[-1].findall("d:dialog", NS)
        assert not methods.subscriptions
    finally:
        detach()
        if process.returncode is None:
            process.terminate()
            await process.communicate()


async def test_parking_slot_blf_tracks_reservation_without_a_fake_phone(lab, blf):
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from custom_components.voip_stack.ha.composition.parking import get_parking_lot

    entry=config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry,data={**entry.data,'parking':{**entry.data['parking'],'enabled':True}})
    methods, notifications, send=blf
    count=len(lab.runtime.endpoints.endpoints)
    result=await methods.handle(subscribe(target='701'),('127.0.0.3',5060),'UDP',send)
    assert result.status==200
    assert not ElementTree.fromstring(result.follow_up.body).findall('d:dialog',NS)
    lot=get_parking_lot(lab.hass)
    session=lab.calls.upsert('parked-call',state='in_call',owner='parking')
    session.claim_answer(session.token,lambda:True)
    parked=lot.reserve(session)
    busy=ElementTree.fromstring((await asyncio.wait_for(notifications.get(),1)).body)
    assert busy.find('d:dialog/d:state',NS).text=='confirmed'
    lot.release(parked)
    idle=ElementTree.fromstring((await asyncio.wait_for(notifications.get(),1)).body)
    assert not idle.findall('d:dialog',NS)
    assert len(lab.runtime.endpoints.endpoints)==count
    result=await methods.handle(subscribe(target='701',tag=result.to_tag,cseq=2,expires=0),('127.0.0.3',5060),'UDP',send)
    assert result.status==200
    assert methods.dialog_unsubscribe is None and not methods.subscriptions
    await lab.calls.terminate_call_wait(session.call_id,intent=legacy_intent_for(lab.calls.terminate_call_wait, 'test_complete'))


async def test_activity_projection_tracks_dialogs_and_occupied_slots(lab, blf):
    from custom_components.voip_stack.ha.presentation.dialog_info import activity_snapshot
    from custom_components.voip_stack.pbx.park import ParkingLot

    assert activity_snapshot(lab.runtime) == {"parked": [], "phones": []}
    session = lab.calls.upsert("activity", state="ringing", owner="router", route_kind="sip",
                               source_endpoint_id="other", dest_endpoint_id="bedroom0")
    lab.calls.observe_leg(session.call_id, "activity-wire", kind=LegKind.SIP, role="callee", state="ringing", endpoint_id="bedroom0")
    lab.calls.claim_endpoint(session.call_id, "bedroom0", role="destination")
    assert activity_snapshot(lab.runtime)["phones"][0]["state"] == "ringing"
    assert activity_snapshot(lab.runtime)["phones"][0]["call_ids"] == [session.call_id]
    lab.calls.transition(session.call_id, state="in_call")
    lab.calls.observe_leg(session.call_id, "activity-wire", kind=LegKind.SIP, role="callee", state="in_call", endpoint_id="bedroom0")
    assert activity_snapshot(lab.runtime)["phones"][0]["state"] == "busy"
    lot = _integration_services(lab.hass).get("parking") or ParkingLot(("701", "702"))
    _integration_services(lab.hass).adopt("parking", lot, closer=lot.close)
    parked = lot.reserve(session)
    assert activity_snapshot(lab.runtime)["parked"] == ["701"]
    lot.release(parked)
    assert activity_snapshot(lab.runtime)["parked"] == []
    await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "remote_hangup"))
    assert activity_snapshot(lab.runtime) == {"parked": [], "phones": []}


async def test_activity_subscription_updates_and_unsubscribes(lab, blf, monkeypatch, hass_admin_user):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.web import websocket_api
    from custom_components.voip_stack.ha.configuration.const import PARKING_CHANGED
    from custom_components.voip_stack.pbx.park import ParkingLot

    events = []
    connection = SimpleNamespace(user=hass_admin_user, subscriptions={}, send_result=lambda *args: None,
                                 send_event=lambda identity, value: events.append(value))
    monkeypatch.setattr(websocket_api, "require_websocket_read", lambda *args: None)
    monkeypatch.setattr(websocket_api, "require_websocket_endpoint_read", lambda *args: None)
    websocket_api.websocket_subscribe_call_events(lab.hass, connection, {"id": 77, "include_activity": True})
    assert events[-1] == {"event_type": "voip_stack.activity", "data": {"parked": [], "phones": []}}
    lot = _integration_services(lab.hass).get("parking") or ParkingLot(("701",))
    _integration_services(lab.hass).adopt("parking", lot, closer=lot.close)
    session = lab.calls.upsert("activity-stream", state="in_call", owner="router", route_kind="sip")
    lab.calls.observe_leg(session.call_id, "activity-wire", kind=LegKind.SIP, role="callee", state="in_call", endpoint_id="bedroom0")
    lab.calls.claim_endpoint(session.call_id, "bedroom0", role="destination")
    parked = lot.reserve(session)
    await lab.hass.async_block_till_done()
    activity = [event["data"] for event in events if event["event_type"] == "voip_stack.activity"][-1]
    assert activity["parked"] == ["701"] and activity["phones"][0]["state"] == "busy"
    lot.release(parked)
    await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "remote_hangup"))
    publish_bridge_projection(lab.hass, session, intent=session.termination_intent)
    await lab.hass.async_block_till_done()
    assert [event["data"] for event in events if event["event_type"] == "voip_stack.activity"][-1] == {"parked": [], "phones": []}
    connection.subscriptions[77]()
    count = len(events)
    lab.hass.bus.async_fire(PARKING_CHANGED)
    await lab.hass.async_block_till_done()
    assert len(events) == count

    websocket_api.websocket_subscribe_call_events(lab.hass, connection, {"id": 78})
    assert len(events) == count
    lab.hass.bus.async_fire(PARKING_CHANGED)
    await lab.hass.async_block_till_done()
    assert len(events) == count
    lab.hass.bus.async_fire(websocket_api.CALL_EVENT, {"type": "example"})
    await lab.hass.async_block_till_done()
    assert events[-1] == {"event_type": websocket_api.CALL_EVENT, "data": {"type": "example"}}
    connection.subscriptions[78]()


def _native_browser_participant(lab, session, endpoint_id):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.drivers.ws.frame_audio_port import FrameAudioPort
    from custom_components.voip_stack.drivers.ws.web_participation_driver import WebLegDriver

    leg_id = f"browser:{endpoint_id}"
    lab.calls.observe_leg(session.call_id, leg_id, kind=LegKind.BROWSER, role='browser_phone',
        state="in_call", endpoint_id=endpoint_id)
    leg = session.legs[leg_id]
    assert isinstance(leg.driver, WebLegDriver)
    bind_document_audio(leg, FrameAudioPort(input_format=AudioFormat(48000, "s16le", 1, 10),
        output_format=AudioFormat(48000, "s16le", 1, 20)))
    lab.calls.attach_leg_media(session.call_id, leg_id, "audio", document_audio_port(leg))
    assert leg.accepted_media_receipt.current
    return leg


async def test_native_browser_identity_does_not_borrow_its_sip_peers_tags(lab):
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot
    from .accepted_sip_test_inputs import accepted_sip_participant

    phone = PhoneEndpoint(endpoint_id="browser-blf", name="Browser", kind="browser",
        device_id="browser-device")
    lab.runtime.endpoints.register(phone)
    session = lab.calls.upsert("browser-dialog", state="in_call", owner='browser_phone',
        source_endpoint_id=phone.endpoint_id, dest_endpoint_id="bedroom0")
    browser = _native_browser_participant(lab, session, phone.endpoint_id)
    sip_peer = accepted_sip_participant(lab.calls, session,
        endpoint_id="bedroom0", wire_id="browser-dialog-wire", remote_tag="peer-tag")
    observed = snapshot(lab.runtime, phone.endpoint_id)[0]
    # Native PCM has a Call/Leg identity, never an invented SIP dialog alias.
    assert observed.identity == f"{session.call_id}:{session.generation}"
    assert observed.leg_id == browser.leg_id
    assert (observed.call_id, observed.local_tag, observed.remote_tag) == ("", "", "")
    assert observed.peer_endpoint_id == "bedroom0"
    peer = snapshot(lab.runtime, "bedroom0")[0]
    assert (peer.call_id, peer.local_tag, peer.remote_tag) == (
        sip_peer.client.dialog_ids.call_id, "peer-tag", sip_peer.client.dialog_ids.local_tag)
    assert peer.local_target == sip_peer.client.dialog.remote_target_uri


async def test_connected_destination_precedes_requested_target_in_peer_projection(lab):
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot
    from .accepted_sip_test_inputs import accepted_sip_participant

    phone = PhoneEndpoint(endpoint_id="projection-browser", name="Browser", kind="browser")
    lab.runtime.endpoints.register(phone)
    session = lab.calls.upsert(
        "projection-priority", state="in_call", owner='browser_phone',
        source_endpoint_id=phone.endpoint_id, target_endpoint_id="old-requested-target",
        dest_endpoint_id="bedroom0",
    )
    _native_browser_participant(lab, session, phone.endpoint_id)
    accepted_sip_participant(lab.calls, session, endpoint_id="bedroom0", remote_tag="peer-tag")
    assert snapshot(lab.runtime, phone.endpoint_id)[0].peer_endpoint_id == "bedroom0"


async def test_blf_hold_uses_negotiated_media_and_contact_with_rfc_parameter_names(lab):
    from dataclasses import replace
    from custom_components.voip_stack.drivers.sip.dialog_info import document
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot
    from custom_components.voip_stack.drivers.sip.hold import PreparedSipHold
    from .accepted_sip_test_inputs import accepted_sip_participant

    session = lab.calls.upsert("held-dialog", state="in_call", owner="bridge",
        dest_endpoint_id="bedroom0")
    participant = accepted_sip_participant(lab.calls, session, endpoint_id="bedroom0")
    client, driver, audio = participant.client, participant.driver, participant.audio
    original = client.dialog
    held = replace(original, remote_audio_direction="sendonly", local_audio_direction="recvonly")
    assert not snapshot(lab.runtime, "bedroom0")[0].held
    preparation = PreparedSipHold(driver, audio, held)
    try:
        # A proposed/rejected description cannot publish a held phone.
        assert not snapshot(lab.runtime, "bedroom0")[0].held
        preparation.discard()
        assert not snapshot(lab.runtime, "bedroom0")[0].held
        preparation = PreparedSipHold(driver, audio, held)
        preparation.commit()
        assert not snapshot(lab.runtime, "bedroom0")[0].held
        client.dialog = held
        preparation.commit_accepted(held)
        states = snapshot(lab.runtime, "bedroom0")
        assert len(states) == 1 and states[0].held
        root = ElementTree.fromstring(document("sip:101@127.0.0.1", 1, states))
        target = root.find("d:dialog/d:local/d:target", NS)
        assert target.attrib["uri"] == "sip:desk@127.0.0.4:5090"
        assert target.find("d:param", NS).attrib == {"pname": "+sip.rendering", "pval": "no"}
        await preparation.retire()
        preparation = PreparedSipHold(driver, audio, original)
        preparation.commit()
        client.dialog = original
        preparation.commit_accepted(original)
        states = snapshot(lab.runtime, "bedroom0")
        assert len(states) == 1 and not states[0].held
        root = ElementTree.fromstring(document("sip:101@127.0.0.1", 2, states))
        assert root.find("d:dialog/d:local/d:target/d:param", NS) is None
        await preparation.retire()
    finally:
        preparation.discard()


@pytest.mark.parametrize("gruu", [False, True])
async def test_direct_browser_notify_has_real_early_dialog_identity_and_caller_target(
    lab, blf, monkeypatch, gruu, tmp_path, hass_admin_user,
):
    import json
    from dataclasses import replace
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from .native_document_test_inputs import begin_call, drain_tasks, register_documents

    methods, _notifications, send = blf
    source = PhoneEndpoint(endpoint_id="browser-casa", name="Casa", username="Casa",
        device_id="browser-casa-device", kind="browser", availability="available")
    document_id = 'blf-caller-document'
    context = await register_documents(lab, (source,), hass_admin_user, (document_id,))
    lab.runtime.endpoints.update("bedroom0", availability="available")
    phone = lab.phones[0]
    phone.auto_answer = False
    initial = await methods.handle(subscribe(), ("127.0.0.3", 5060), "UDP", send)
    assert initial.status == 200
    call_id = ""
    tasks = []
    try:
        session, document, command = await begin_call(
            lab, source, 'bedroom0', document_id, context, tasks
        )
        call_id = session.call_id
        await asyncio.wait_for(phone.invited.wait(), 2)
        client, = (leg.dialog for leg in session.legs.values() if leg.dialog is not None)
        async with asyncio.timeout(2):
            while not client.early_dialogs:
                await asyncio.sleep(.005)
        # RouteLaunch admission can complete while the exact SIP leg rings.
        assert not session.answer_committed
        assert not session.committed_state.answer_committed
        assert find_document_participant(session, source.endpoint_id).state == "remote_ringing"
        assert document_audio_port(find_document_participant(session, source.endpoint_id)) is document.media.frame_audio
        assert client is not None and client.dialog is None and len(client.early_dialogs) == 1
        assert tuple(client.early_dialogs.values()) == (None,)
        request = subscribe(tag=initial.to_tag, cseq=2)
        if gruu:
            request = replace(request, uri="sip:101@127.0.0.1:5060;transport=udp;gr=watched-instance")
        refreshed = await methods.handle(request, ("127.0.0.3", 5060), "UDP", send)
        assert refreshed.status == 200
        assert dict(refreshed.follow_up.headers)["Event"] == "dialog"
        root = ElementTree.fromstring(refreshed.follow_up.body)
        assert root.attrib["entity"] == request.uri
        dialog = root.find("d:dialog", NS)
        session = lab.calls.get_session(call_id)
        watched = lab.runtime.endpoints.resolve("101")
        from custom_components.voip_stack.ha.presentation.dialog_info import snapshot_all

        diagnostics = {
            "watched_endpoint": watched.endpoint_id if watched is not None else None,
            "owner": session.owner, "route_kind": session.route_kind,
            "source_endpoint_id": session.metadata.get("source_endpoint_id"),
            "dest_endpoint_id": session.metadata.get("dest_endpoint_id"),
            "target_endpoint_id": session.metadata.get("target_endpoint_id"),
            "bridge_dest_call_id": session.metadata.get("bridge_dest_call_id"),
            "call_id": session.call_id, "wire_call_id": client.dialog_ids.call_id,
            "endpoint_claims": tuple(session.endpoint_claims),
            "legs": [(leg.endpoint_id, leg.role, leg.state) for leg in session.legs.values()],
            "early_dialogs": tuple(client.early_dialogs),
            "subscriptions": [item.dialog_endpoint_id for item in methods.subscriptions.values()
                              if item.event == "dialog"],
            "retired_destinations": [resource.value.endpoint_id for resource in session.resources
                                     if resource.name.startswith("retired_destination:")],
            "projected_endpoints": {key: [(state.state, state.call_id) for state in values]
                                    for key, values in snapshot_all(lab.runtime).items()},
        }
        (tmp_path / "early-dialog-projection.json").write_text(json.dumps(diagnostics, indent=2) + "\n")
        assert dialog is not None, diagnostics
        assert dialog.find("d:state", NS).text == "early"
        wire = phone.invites[-1]
        assert dialog.attrib["call-id"] == wire.header("Call-ID")
        assert dialog.attrib["local-tag"] == "bedroom"
        assert dialog.attrib["remote-tag"] == sip.extract_tag(wire.header("From"))
        assert dialog.find("d:remote/d:identity", NS).text == sip.name_addr_uri(wire.header("From"))
        assert dialog.find("d:remote/d:target", NS).attrib["uri"] == sip.name_addr_uri(wire.header("Contact"))
    finally:
        if call_id:
            session = lab.calls.get_session(call_id)
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": source.device_id, "call_id": call_id,
            }, blocking=True, context=context)
            await asyncio.wait_for(session.terminated.wait(), 2)
        await drain_tasks(tasks)
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports


def test_dialog_fallback_peer_aor_does_not_inherit_watched_gruu():
    from custom_components.voip_stack.drivers.sip.dialog_info import DialogState, document

    entity = "sip:430@127.0.0.1:5060;transport=udp;gr=watched-instance"
    local = "sip:430@127.0.0.4:5060;gr=actual-phone-instance"
    remote = "sip:Casa@127.0.0.1:5060;gr=actual-caller-instance"
    state = DialogState("unwired", "early", "recipient", peer_user="Casa",
                        local_target=local, remote_target=remote)
    root = ElementTree.fromstring(document(entity, 0, (state,)))
    assert root.attrib["entity"] == entity
    peer = sip.parse_sip_uri(root.find("d:dialog/d:remote/d:identity", NS).text)
    assert peer.user == "Casa" and "gr" not in dict(peer.params)
    assert dict(peer.params)["transport"] == "udp"
    assert root.find("d:dialog/d:local/d:target", NS).attrib["uri"] == local
    assert root.find("d:dialog/d:remote/d:target", NS).attrib["uri"] == remote


async def test_dialog_update_reads_each_handsets_preferences_once_per_batch(lab, blf):
    from types import SimpleNamespace
    from unittest.mock import Mock

    methods, notifications, send = blf
    first = ("127.0.0.3", 5060)
    second = ("127.0.0.3", 5062)
    methods.registrar.registrations["other"] = SipRegistration(
        "watcher", "sip:watcher@127.0.0.3:5062", *second, "UDP", time.time() + 300)
    preferences = Mock(side_effect=lambda user, address, transport: {"explicit_idle"} if address == first else set())
    batch = Mock(return_value=preferences)
    lab.runtime.physical_phones = SimpleNamespace(dialog_presentation=preferences, dialog_presentation_batch=batch)
    try:
        for i, address in enumerate([first] * 8 + [second] * 2):
            initial = await methods.handle(subscribe(call_id=f"watch-{i}"), address, "UDP", send)
            assert initial.status == 200
            initial.follow_up_scheduler()
            doc = ElementTree.fromstring((await asyncio.wait_for(notifications.get(), 1)).body)
            assert (doc.find("d:dialog", NS) is not None) == (address == first)
        for _ in range(2):
            preferences.reset_mock()
            batch.reset_mock()
            methods._notify_dialog_changes(dialogs={})
            batch.assert_called_once_with()
            assert preferences.call_count == 2
            assert {call.args for call in preferences.call_args_list} == {
                ("watcher", first, "UDP"), ("watcher", second, "UDP")}
            await lab.hass.async_block_till_done()
            assert notifications.empty()
    finally:
        lab.runtime.physical_phones = None


async def test_explicit_idle_display_retires_the_same_dialog_and_leaves_other_clients_unchanged(lab, blf):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.presentation.dialog_info import snapshot

    methods, notifications, send = blf
    def preferences(username, address, transport):
        assert (username, address, transport) == ("watcher", ("127.0.0.3", 5060), "UDP")
        return {"explicit_idle"}
    lab.runtime.physical_phones = SimpleNamespace(dialog_presentation=preferences, dialog_presentation_batch=lambda: preferences)

    async def current():
        result = await asyncio.wait_for(notifications.get(), 1)
        return ElementTree.fromstring(result.body)

    try:
        initial = await methods.handle(subscribe(), ("127.0.0.3", 5060), "UDP", send)
        initial.follow_up_scheduler()
        assert (await current()).findtext("d:dialog/d:state", None, NS) == "terminated"
        assert not snapshot(lab.runtime, "bedroom0")
        first = lab.calls.upsert("first", state="ringing", owner="router", route_kind="sip",
                                 source_endpoint_id="other", dest_endpoint_id="bedroom0")
        lab.calls.observe_leg(first.call_id, "first-wire", kind=LegKind.SIP, role="callee", state="ringing",
                              endpoint_id="bedroom0")
        lab.calls.claim_endpoint(first.call_id, "bedroom0", role="destination")
        publish_bridge_projection(lab.hass, first)
        ringing = await current()
        assert ringing.findtext("d:dialog/d:state", None, NS) == "early"
        await lab.calls.terminate_call_wait(first.call_id, intent=legacy_intent_for(
            lab.calls.terminate_call_wait, "remote_hangup"))
        publish_bridge_projection(lab.hass, first, intent=first.termination_intent)
        idle = await current()
        item = idle.find("d:dialog", NS)
        assert item.attrib["id"] == ringing.find("d:dialog", NS).attrib["id"]
        assert item.findtext("d:state", None, NS) == "terminated"
        remote = item.find("d:remote", NS)
        assert remote is not None and not list(remote) and not remote.attrib and not remote.text
        assert not snapshot(lab.runtime, "bedroom0")
        lab.runtime.physical_phones = None
        refreshed = await methods.handle(subscribe(tag=initial.to_tag, cseq=2), ("127.0.0.3", 5060), "UDP", send)
        refreshed.follow_up_scheduler()
        assert (await current()).find("d:dialog", NS) is None
    finally:
        lab.runtime.physical_phones = None


async def test_blf_hold_as_busy_is_per_recipient_on_change_and_resubscribe(lab, blf):
    from dataclasses import replace
    from types import SimpleNamespace
    from custom_components.voip_stack.drivers.sip.dialog_info import DialogState

    methods, notifications, send = blf
    desk = ("127.0.0.3", 5060)
    other = ("127.0.0.3", 5062)
    methods.registrar.registrations["other"] = SipRegistration(
        "watcher", "sip:watcher@127.0.0.3:5062", *other, "UDP", time.time() + 300)

    def preferences(username, address, transport):
        return {"hold_as_busy", "explicit_idle"} if address == desk else set()

    lab.runtime.physical_phones = SimpleNamespace(
        dialog_presentation=preferences, dialog_presentation_batch=lambda: preferences)
    active = DialogState("a", "confirmed", "recipient", "wire", "tag1", "tag2",
                         local_target="sip:101@192.0.2.1", peer_user="302")
    held = replace(active, held=True, rendering="no")
    dialogs = {"bedroom0": (active,)}

    async def current():
        message = await asyncio.wait_for(notifications.get(), 1)
        return ElementTree.fromstring(message.body)

    try:
        for index, address in enumerate((desk, other)):
            initial = await methods.handle(subscribe(call_id=f"desk-{index}"), address, "UDP", send)
            initial.follow_up_scheduler()
            await current()
        methods._notify_dialog_changes(dialogs=dialogs)
        for _ in range(2):
            assert (await current()).findtext("d:dialog/d:state", None, NS) == "confirmed"
        dialogs["bedroom0"] = (held,)
        methods._notify_dialog_changes(dialogs=dialogs)
        # Only the standard subscriber sees the change, the desk stays busy.
        assert (await current()).find("d:dialog/d:local/d:target/d:param", NS) is not None
        await lab.hass.async_block_till_done()
        assert notifications.empty()
        from unittest.mock import patch
        with patch("custom_components.voip_stack.ha.presentation.dialog_info.snapshot", return_value=(held,)):
            again = await methods.handle(subscribe(call_id="desk-renewal"), desk, "UDP", send)
            again.follow_up_scheduler()
            doc = await current()
        item = doc.find("d:dialog", NS)
        assert item.findtext("d:state", None, NS) == "confirmed"
        assert item.get("call-id") == "wire" and item.find("d:remote/d:identity", NS) is not None
        assert item.find("d:local/d:target/d:param", NS) is None
        assert dialogs["bedroom0"][0].held and held.rendering == "no"
    finally:
        lab.runtime.physical_phones = None
