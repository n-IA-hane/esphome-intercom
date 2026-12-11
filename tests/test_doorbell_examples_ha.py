"""Install the documented visitor automations in native Home Assistant."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import socket

from homeassistant.config_entries import ConfigSubentry
from homeassistant.setup import async_setup_component
import pytest
import yaml

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient, SipDatagramQueueProtocol
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
from .test_announcement_media_ha import media_file as media_file
from .test_automation_originate_ha import lab as lab, assert_call_resources_released
from .test_group_configuration_native_ha import add_account
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab
from .test_sip_capabilities_ha import wait_until
from .test_trunk_calls_ha import sip_test_account

pytestmark = pytest.mark.ha
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def example(name):
    return yaml.safe_load((EXAMPLES / f"doorbell-{name}.yaml").read_text())


async def test_missing_call_window_restarts_and_accepts_only_a_new_matching_offer(phone_lab):
    lab = phone_lab
    hass, calls = lab.hass, lab.runtime.sip
    _, source = add_account(lab, "Door", extension="101")
    _, receiver = add_account(lab, "Home", extension="102")
    add_account(lab, "Other", extension="103")
    config = example("missing-call")
    button = config["triggers"][0]["entity_id"]
    options = config["triggers"][1]["options"]
    options.update(caller_account=source.id, destination_account=receiver.id)
    assert config["actions"][1]["delay"] == "00:00:10"
    config["actions"][1]["delay"] = {"milliseconds": 400}
    notices = []

    async def notice(call):
        notices.append(dict(call.data))

    hass.states.async_set(button, "off")
    hass.services.async_register("persistent_notification", "create", notice)
    assert await async_setup_component(hass, "automation", {"automation": [config]})
    await hass.async_block_till_done()

    async def press():
        hass.states.async_set(button, "on")
        await asyncio.sleep(.01)
        hass.states.async_set(button, "off")
        await asyncio.sleep(.01)

    async def offer(identity, caller="Door", destination="Home", *, sequence=1, forwarded=False):
        session = calls.get_session(identity) or calls.upsert(identity, state="ringing", owner="router",
            caller=caller, callee=destination, source_endpoint_id=caller, dest_endpoint_id=destination)
        if forwarded:
            calls.record_route(identity, action="forward", destination=destination)
        hass.bus.async_fire(CALL_EVENT, {
            "call_id": identity, "generation": session.generation, "sequence": sequence,
            "event_type": "account_offered", "state": "ringing", "ingress": "extension",
            "source_account_username": caller, "dest_account_username": destination,
            "caller": caller, "callee": destination, "direction": "incoming",
            "route_history": session.event_context.route_history,
        })
        await asyncio.sleep(.02)

    try:
        await offer("prior")
        await press()
        await asyncio.sleep(.2)
        await press()
        await offer("prior", sequence=2)  # Duplicate from the prior Call generation.
        await offer("wrong-sender", caller="Other")
        await offer("wrong-recipient", destination="Other")
        await offer("prior", sequence=3, forwarded=True)
        await asyncio.sleep(.14)
        assert not notices  # First deadline passed. The second press rearmed the timer.
        await wait_until(lambda: len(notices) == 1)
        assert notices[0]["notification_id"] == "front_door_missing_call"
        await press()
        await offer("new")
        await asyncio.sleep(.5)
        assert len(notices) == 1
        await press()
        await offer("new", sequence=2)
        await wait_until(lambda: len(notices) == 2)
        assert all(session.live for session in calls.sessions.values())
    finally:
        await calls.shutdown()


async def test_visitor_response_plays_ha_file_to_incoming_sip_caller_then_hangs_up(lab, media_file, tmp_path):
    media_id, expected = media_file
    (tmp_path / "notice.wav").rename(tmp_path / "visitor.wav")
    recipe = example("visitor-response")
    assert recipe["actions"][0]["data"]["media"]["media_content_id"] == media_id.replace("notice", "visitor")
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    contact = {"id": "visitor", "name": "Visitor greeting", "extension": "665",
               "metadata": {"virtual_endpoint": "automation", "automation_timeout": 30}}
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="contact", title=contact["name"], unique_id="contact:visitor", data=contact))
    registrar = lab.runtime.services.get("registrar")
    lab.roster[:] = compose_directory_entries(lab.hass, [], registrar.registered_roster_entries())
    lab.runtime.directory.replace(lab.roster)
    assert await async_setup_component(lab.hass, "automation", {"automation": [recipe]})
    await lab.hass.async_block_till_done()

    async with incoming_call(lab, "665") as (client, audio):
        observer = asyncio.create_task(client.wait_for_dialog_termination(timeout=4))
        try:
            wire = bytearray()
            async with asyncio.timeout(4):
                while len(wire) < len(expected):
                    packet = rtp.parse_packet(await lab.hass.loop.sock_recv(audio, 4096))
                    if any(packet.payload):
                        wire.extend(packet.payload)
            assert wire[::2] == expected[1::2] and wire[1::2] == expected[::2]
            assert await observer == "remote_hangup"
        finally:
            observer.cancel()
            await asyncio.gather(observer, return_exceptions=True)
        await wait_until(lambda: not lab.calls.sessions)
        assert_call_resources_released(lab)


@asynccontextmanager
async def incoming_call(lab, destination):
    account = sip_test_account(lab, "bedroom1")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as audio:
        audio.bind(("127.0.0.2", 0))
        audio.setblocking(False)
        client = SipCallClient(local_ip="127.0.0.2", local_name="Visitor", local_uri_user=account.username,
            local_sip_port=0, local_rtp_port=audio.getsockname()[1], username=account.username,
            password=account.password, supported_formats=[AudioFormat(16000, frame_ms=20)])
        client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
            lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.2", 0))
        client.local_sip_port = client.transport.get_extra_info("sockname")[1]
        client.audio_rtp_socket = audio
        try:
            state = await client.invite(target=destination, remote_host="127.0.0.1",
                remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
            if state == "ringing":
                state = await client.wait_for_final(timeout=3)
            assert state == "in_call"
            yield client, audio
        finally:
            await client.terminate()
            await client.close()


async def test_registered_internal_call_cancels_the_physical_press_deadline(lab):
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device

    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    accounts = lab.runtime.endpoints
    source, receiver = [async_ensure_endpoint_device(lab.hass, entry, accounts.require(name), accounts)
                        for name in ("bedroom1", "bedroom0")]
    recipe = example("missing-call")
    button = recipe["triggers"][0]["entity_id"]
    recipe["triggers"][1]["options"].update(caller_account=source.id, destination_account=receiver.id)
    recipe["actions"][1]["delay"] = {"milliseconds": 800}
    notices = []

    async def notice(call):
        notices.append(dict(call.data))

    lab.hass.states.async_set(button, "off")
    lab.hass.services.async_register("persistent_notification", "create", notice)
    assert await async_setup_component(lab.hass, "automation", {"automation": [recipe]})
    await lab.hass.async_block_till_done()
    lab.hass.states.async_set(button, "on")
    await wait_until(lambda: any(state.attributes.get("current", 0) == 1
                                 for state in lab.hass.states.async_all("automation")))
    async with incoming_call(lab, "bedroom0") as (client, _):
        await asyncio.sleep(.9)
        assert not notices and lab.calls.get_session(client.dialog_ids.call_id).live
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


def test_independent_camera_uses_only_the_standard_dashboard_card():
    panel = example("camera-card")
    account, camera = panel["cards"]
    assert panel["type"] == "vertical-stack"
    assert account == {"type": "custom:voip-stack-card", "mode": "sip_account",
                       "device_id": "<home_phone_account_device_id>"}
    assert camera["type"] == "picture-entity" and camera["entity"].startswith("camera.")
    assert camera["camera_view"] == "live"
