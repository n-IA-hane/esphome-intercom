"""Discover native ESP phones without a long public endpoint state."""

import pytest
from homeassistant.helpers import entity_registry as er

from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    phone_lab as phone_lab,
    managed as managed,
    phone_record,
    bind_account,
)

pytestmark = pytest.mark.ha


async def test_state_presence_discovers_unknown_route_without_inventing_formats(phone_lab):
    from custom_components.voip_stack.ha.directory.device_resolver import VoipDeviceResolver
    from custom_components.voip_stack.ha.directory.peer_snapshot import device_is_phonebook_available
    from custom_components.voip_stack.drivers.sip.peer_capabilities import sip_target_rtp_audio_profile

    lab = phone_lab
    device, = await VoipDeviceResolver(lab.hass).list_devices()
    assert device["device_id"] == lab.device.id
    assert device["name"] == "Ingresso"
    assert device["route_id"] == "phone_node"
    assert device["entities"]["voip_state"]
    assert "voip_endpoint" not in device["entities"]
    assert not {"host", "sip_port", "sip_transport", "audio_mode", "sip_video_codec", "tx_formats", "rx_formats"} & device.keys()
    assert not device_is_phonebook_available(lab.hass, device)
    profile = sip_target_rtp_audio_profile(None)
    from custom_components.voip_stack.core.codec_policy import available_audio_codecs
    assert {fmt.encoding for fmt in profile.send_rtp_formats} == {"OPUS", "G722", "PCMA", "PCMU"} & set(available_audio_codecs())
    # A missing/invalid legacy sensor cannot suppress device identity.
    legacy = er.async_get(lab.hass).async_get_or_create(
        "sensor", "esphome", "84c7bb000001-voip_endpoint", config_entry=lab.native,
        device_id=lab.device.id)
    lab.hass.states.async_set(legacy.entity_id, "unavailable")
    state_id = device["entities"]["voip_state"]
    lab.hass.states.async_set(state_id, "unavailable")
    again, = await VoipDeviceResolver(lab.hass).list_devices()
    assert again["device_id"] == device["device_id"]
    assert not device_is_phonebook_available(lab.hass, again)


async def test_state_entity_must_belong_to_esphome_and_legacy_alone_is_not_discovery(phone_lab):
    from custom_components.voip_stack.ha.directory.device_resolver import VoipDeviceResolver

    lab = phone_lab
    registry = er.async_get(lab.hass)
    state = next(item for item in registry.entities.values() if "voip_state" in item.unique_id)
    registry.async_remove(state.entity_id)
    for platform, role in (("esphome", "voip_endpoint"), ("voip_stack", "voip_state")):
        registry.async_get_or_create("sensor", platform, "other-" + role,
            config_entry=lab.native, device_id=lab.device.id)
    assert await VoipDeviceResolver(lab.hass).list_devices() == []


@pytest.mark.parametrize("transport", ["udp", "tcp"])
@pytest.mark.parametrize("identity_key", ["device_id", "endpoint_id"])
async def test_direct_sip_uses_explicit_existing_contact_and_survives_entity_rename(phone_lab, transport, identity_key):
    from custom_components.voip_stack.ha.directory.device_resolver import VoipDeviceResolver
    from custom_components.voip_stack.ha.directory.peer_snapshot import device_is_phonebook_available
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry, merge_roster_overrides
    from custom_components.voip_stack.pbx.plan.routing import RouteAction
    from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
    from custom_components.voip_stack.ha.directory.esphome_phone_inventory import _get_voip_devices
    from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries

    lab = phone_lab
    identity = lab.device.id if identity_key == "device_id" else f"esphome:{lab.device.id}"
    contact = RosterEntry("direct-phone", name="Direct phone",
        sip_uri=f"sip:phone_node@127.0.0.2:5077;transport={transport}",
        metadata={identity_key: identity})
    store_manual_roster_entries(lab.hass, [contact])
    device, = await VoipDeviceResolver(lab.hass).list_devices()
    assert device["api_host"] == "127.0.0.2"
    assert not {"host", "sip_port", "sip_transport", "audio_mode", "sip_audio_tx_formats"} & device.keys()
    assert not device_is_phonebook_available(lab.hass, device)
    assert await _get_voip_devices(lab.hass) == []
    assert not lab.runtime.endpoints.endpoints
    route = resolve_ha_router(contact.name, [contact])
    assert route.action is RouteAction.FORWARD and route.sip_uri == contact.sip_uri
    registry = er.async_get(lab.hass)
    registry.async_update_entity(device["entities"]["voip_state"], new_entity_id="sensor.renamed_phone_state")
    renamed, = await VoipDeviceResolver(lab.hass).list_devices()
    assert renamed["entities"]["voip_state"] == "sensor.renamed_phone_state"
    assert renamed["route_id"] == "phone_node"
    discovered = RosterEntry("phone_node", name="Ingresso", metadata={identity_key: identity})
    merged = merge_roster_overrides([discovered], [contact])
    assert len(merged) == 1 and merged[0].sip_uri == contact.sip_uri


async def test_authenticated_contact_and_options_are_authoritative_without_endpoint(managed):
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.ha.directory.esphome_phone_inventory import _get_voip_devices

    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    await bind_account(lab, phone)
    binding, = lab.registrar.registered_contacts(phone.username)
    body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Native\r\nc=IN IP4 127.0.0.2\r\nt=0 0\r\n"
        "m=audio 0 RTP/AVP 96 97\r\na=rtpmap:96 L16/16000/1\r\na=rtpmap:97 L16/48000/1\r\n"
        "a=ptime:10\r\na=maxptime:20\r\n"
        "m=video 0 RTP/AVP 26\r\na=rtcp:0 IN IP4 127.0.0.2\r\na=sendrecv\r\n")
    binding.capabilities = sdp.options_capabilities(body)
    device, = await _get_voip_devices(lab.hass)
    assert device["endpoint_id"] == phone.endpoint_id
    assert device["registered"] and device["sip_capabilities_known"]
    assert (device["host"], device["sip_port"], device["sip_transport"]) == ("127.0.0.2", 41000, "udp")
    assert device["audio_mode"] == "full_duplex"
    assert device["sip_audio_tx_formats"] == binding.capabilities["sip_audio_tx_formats"]
    assert device["sip_audio_rx_formats"] == binding.capabilities["sip_audio_rx_formats"]
    assert binding.capabilities["sip_audio_tx_formats"] == ["L16/16000/1", "L16/48000/1"]
    assert binding.capabilities["sip_audio_rx_formats"] == ["L16/16000/1/10", "L16/48000/1/10"]
    assert device["sip_video_codec"] == "jpeg"
    assert device["capabilities"] == sorted(lab.runtime.endpoints.require(phone.endpoint_id).capabilities)
    with pytest.raises(sdp.SdpError):
        sdp.offered_video_formats(body)  # RTCP zero is not an ordinary media endpoint.
    assert "voip_endpoint" not in device["entities"]


@pytest.mark.parametrize("direction,mode", [("sendonly", "mic_only"), ("recvonly", "speaker_only")])
def test_options_derives_one_way_role_without_inventing_packet_time(direction, mode):
    from custom_components.voip_stack.core import sdp

    body = ("v=0\r\no=- 1 1 IN IP4 192.0.2.1\r\ns=Capabilities\r\n"
        "c=IN IP4 192.0.2.1\r\nt=0 0\r\nm=audio 0 RTP/AVP 96\r\n"
        f"a=rtpmap:96 L16/16000/1\r\na={direction}\r\n")
    caps = sdp.options_capabilities(body)
    assert caps["audio_mode"] == mode
    assert caps["sip_audio_tx_formats"] == (["L16/16000/1"] if direction == "sendonly" else [])
    assert caps["sip_audio_rx_formats"] == (["L16/16000/1"] if direction == "recvonly" else [])
    assert caps["sip_audio_receiver_ptime"] == 0


def test_ha_pcm_preferences_keep_twenty_ms_receive_and_optional_ten_ms():
    from custom_components.voip_stack.core.audio_format import HA_SIP_PCM_TX_FORMATS, HA_SIP_PCM_RX_FORMATS

    assert HA_SIP_PCM_TX_FORMATS[0].wire_token() == "48000:s16le:1:10"
    assert HA_SIP_PCM_RX_FORMATS[0].wire_token() == "16000:s16le:1:20"
    assert any(fmt.sample_rate == 16000 and fmt.frame_ms == 10 for fmt in HA_SIP_PCM_RX_FORMATS)


def test_unusable_optional_video_does_not_erase_audio_capabilities():
    from custom_components.voip_stack.core import sdp

    body = ("v=0\r\no=- 1 1 IN IP4 192.0.2.1\r\ns=Capabilities\r\n"
        "c=IN IP4 192.0.2.1\r\nt=0 0\r\nm=audio 0 RTP/AVP 96\r\n"
        "a=rtpmap:96 L16/16000/1\r\na=sendrecv\r\na=ptime:10\r\n"
        "m=video 0 RTP/AVP invalid\r\n")
    caps = sdp.options_capabilities(body)
    assert caps["audio_mode"] == "full_duplex"
    assert caps["sip_audio_tx_formats"] == ["L16/16000/1"]
    assert caps["sip_audio_rx_formats"] == ["L16/16000/1/10"]
    assert "sip_video_codec" not in caps


async def test_card_directory_availability_requires_route_and_current_state(managed):
    from custom_components.voip_stack.ha.directory.esphome_phone_inventory import _get_voip_devices
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointAvailability
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries

    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    device, = await _get_voip_devices(lab.hass)
    endpoint_id = device["endpoint_id"]
    assert lab.runtime.endpoints.get(endpoint_id).availability is EndpointAvailability.OFFLINE
    store_manual_roster_entries(lab.hass, [RosterEntry("direct-phone", name="Entrance",
        sip_uri="sip:phone_node@127.0.0.2:5077;transport=tcp",
        metadata={"device_id": lab.device.id})])
    routed, = await _get_voip_devices(lab.hass)
    assert routed["endpoint_id"] == endpoint_id
    assert lab.runtime.endpoints.get(endpoint_id).availability is EndpointAvailability.OFFLINE
    await bind_account(lab, phone)
    await _get_voip_devices(lab.hass)
    assert lab.runtime.endpoints.get(endpoint_id).availability is EndpointAvailability.AVAILABLE

    state_id = routed["entities"]["voip_state"]
    lab.hass.states.async_set(state_id, "unavailable")
    offline, = await _get_voip_devices(lab.hass)
    assert offline["endpoint_id"] == endpoint_id
    assert lab.runtime.endpoints.get(endpoint_id).availability is EndpointAvailability.AVAILABLE
    for contact in lab.registrar.registered_contacts(phone.username):
        lab.registrar.remove_contact(contact.flow_key)
    await _get_voip_devices(lab.hass)
    assert lab.runtime.endpoints.get(endpoint_id).availability is EndpointAvailability.OFFLINE
    lab.hass.states.async_set(state_id, "idle")
    await _get_voip_devices(lab.hass)
    assert lab.runtime.endpoints.get(endpoint_id).availability is EndpointAvailability.OFFLINE
    await bind_account(lab, phone)
    await _get_voip_devices(lab.hass)
    assert lab.runtime.endpoints.get(endpoint_id).availability is EndpointAvailability.AVAILABLE


async def test_observation_cannot_reassign_a_configured_physical_owner(phone_lab, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from custom_components.voip_stack.ha.directory import esphome_phone_inventory as inventory
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint

    lab = phone_lab
    identity = "esphome:existing-owner"
    owner = lab.runtime.endpoints.register(PhoneEndpoint(identity, "Existing owner", "esphome",
        device_id="other-native-device", username="existing_owner"))
    monkeypatch.setattr("custom_components.voip_stack.ha.directory.device_resolver.get_resolver", lambda hass:
        SimpleNamespace(list_devices=AsyncMock(return_value=[{
            "endpoint_id": identity, "device_id": lab.device.id, "name": "New observation",
        }])))
    assert await inventory._get_voip_devices(lab.hass) == []
    assert lab.runtime.endpoints.get(identity) == owner
    assert lab.runtime.endpoints.by_device_id(lab.device.id) is None


async def test_peer_projection_uses_inventory_availability_once(managed, monkeypatch):
    from custom_components.voip_stack.ha.directory import peer_snapshot
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries

    lab = managed
    await lab.controller.async_sync()
    await bind_account(lab, phone_record(lab))
    store_manual_roster_entries(lab.hass, [RosterEntry("direct-phone", name="Entrance",
        sip_uri="sip:phone_node@127.0.0.2:5077;transport=tcp",
        metadata={"device_id": lab.device.id})])
    def duplicate_calculation(*args):
        raise AssertionError("Peer projection must use inventory availability")
    monkeypatch.setattr(peer_snapshot, "device_is_phonebook_available", duplicate_calculation)
    peer, = await peer_snapshot.async_build_peer_snapshot(lab.hass)
    endpoint = lab.runtime.endpoints.get(peer.endpoint_id)
    assert peer.device["availability"] == endpoint.availability.value == "available"


async def test_legacy_endpoint_label_does_not_replace_native_friendly_name(phone_lab):
    from custom_components.voip_stack.ha.directory.device_resolver import VoipDeviceResolver

    lab = phone_lab
    sensor = er.async_get(lab.hass).async_get_or_create("sensor", "esphome",
        "84c7bb000001-voip_endpoint", config_entry=lab.native, device_id=lab.device.id)
    lab.hass.states.async_set(sensor.entity_id,
        "Old label | 127.0.0.2 | 5060 | 40000 | full_duplex | 16000:s16le:1:20 | 16000:s16le:1:20 | sip_tcp")
    device, = await VoipDeviceResolver(lab.hass).list_devices()
    assert device["name"] == "Ingresso"
