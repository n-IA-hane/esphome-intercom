"""Issue 115: a saved UDP door contact can keep its compact initial INVITE on UDP.

The production HA dialer, offer planner, SIP serializer and transport send to an
independent socket peer. Only the caller's ordinary display name is sized to
place the complete extended request at a deterministic byte boundary. The peer
declines after receiving the INVITE; this qualifies signaling, not video media.
"""

import asyncio
import re

import pytest

from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.sdp_parser import parse_media_sections, section_rtpmap
from custom_components.voip_stack.drivers.sip.calls import attach_sip_client
from custom_components.voip_stack.drivers.sip.outbound_attempts import async_close_outbound_leg
from custom_components.voip_stack.drivers.ws.frame_video_port import FrameVideoFormat
from custom_components.voip_stack.ha.composition.routing.endpoint_dialing import EndpointDialer, OutboundLegPolicy
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO
from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
from custom_components.voip_stack.ha.configuration.contact_writer import replace_contacts
from custom_components.voip_stack.ha.configuration.entry import config_entry
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.media_capabilities import SourceMediaCapabilities
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.plan.peer_media_profile import legacy_pcm_compatibility
from custom_components.voip_stack.pbx.plan.roster import parse_roster_json

from .test_automation_originate_ha import assert_call_resources_released, lab as lab
from .test_udp_outbound_flow_ha import reserve_udp_tcp_sockets


pytestmark = pytest.mark.ha


async def _read_request(reader):
    """The independent peer accepts both RFC 3261 Content-Length spellings."""
    head = await reader.readuntil(b"\r\n\r\n")
    match = re.search(rb"(?im)^(?:Content-Length|l):[ \t]*(\d+)[ \t]*\r?$", head)
    assert match is not None, head
    return head + await reader.readexactly(int(match[1]))


def _media_contract(body):
    """Resolve inherited defaults before comparing the two serialized offers."""
    _connection, _direction, sections = parse_media_sections(body)
    for section in sections:
        for payload in map(int, section["formats"]):
            mapping = section_rtpmap(section, payload)
            if mapping and mapping[0].upper() == "OPUS":
                # RFC 7587 §6.1 makes both mono preferences zero when omitted.
                # Compare every parameter, including bitrate and stereo opt-ins.
                parameters = section["fmtp"].get(payload, "")
                explicit = dict(param.strip().split("=", 1) for param in parameters.split(";") if param)
                section["fmtp"][payload] = {"stereo": "0", "sprop-stereo": "0", **explicit}
    return [(
        section["media"], section["port"], section["transport"],
        section["connection_ip"], section["direction"], section["formats"],
        [section_rtpmap(section, int(payload)) for payload in section["formats"]],
        section["fmtp"], section["rtcp_feedback"], section["image_attributes"],
        section["rtcp_port"] or section["port"] + 1,
        section["rtcp_address"] or section["connection_ip"],
    ) for section in sections]


def _size_caller_name(monkeypatch, client, size):
    """Choose a normal caller input after the actual address/SDP are known.

    The real offer builder and serializer run unchanged. There is no replaced
    SDP, injected wire header, fake transport decision or retry over the network.
    """
    prepare = client._prepare_initial_offer
    evidence = {}

    def prepare_offer(**arguments):
        prepare(**arguments)
        assert client.invite_sent_at is None
        extended = client._build_pending_invite()
        padding = size - len(extended)
        assert padding >= 0, "The fixture's normal offer already exceeds its requested boundary"
        client.local_name += "x" * padding
        extended = client._build_pending_invite()
        assert len(extended) == size
        evidence["extended"] = extended

    monkeypatch.setattr(client, "_prepare_initial_offer", prepare_offer)
    return evidence


@pytest.mark.parametrize("saved,size,expected_transport", [
    pytest.param(True, 1449, "UDP", id="saved-dahua-standard-1449-on-udp"),
    pytest.param(False, 1449, "TCP", id="unconfigured-literal-keeps-generic-size-policy"),
    pytest.param(True, 2200, "TCP", id="phone-residual-large-has-no-trunk-1470-cap"),
])
async def test_static_udp_contact_compaction_uses_the_real_dialer_and_wire(
    lab, monkeypatch, record_property, saved, size, expected_transport,
):
    udp_socket, tcp_socket = reserve_udp_tcp_sockets()
    port = udp_socket.getsockname()[1]
    uri = f"sip:8001@127.0.0.1:{port};transport=udp"
    requests, failures, connections = [], [], []
    handlers, writers = set(), set()
    acknowledged, udp_closed = asyncio.Event(), asyncio.Event()
    udp_transport = server = session = attempt = None

    def observe(raw, transport):
        request = sip.parse_message(raw)
        requests.append((transport, request, raw))
        if request.method == "ACK":
            acknowledged.set()
            return None
        assert request.method == "INVITE", request.method
        return sip.build_uas_response(request, 486, "Busy Here", to_tag="door-station")

    class Door(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, raw, address):
            try:
                response = observe(raw, "UDP")
                if response is not None:
                    self.transport.sendto(response, address)
            except BaseException as error:
                failures.append(error)

        def connection_lost(self, _error):
            udp_closed.set()

    async def stream(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        writers.add(writer)
        connections.append(writer.get_extra_info("peername"))
        try:
            while True:
                raw = await _read_request(reader)
                response = observe(raw, "TCP")
                if response is not None:
                    writer.write(response)
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            failures.append(error)
        finally:
            handlers.discard(task)
            writers.discard(writer)
            writer.close()
            await writer.wait_closed()

    try:
        udp_transport, _peer = await lab.hass.loop.create_datagram_endpoint(Door, sock=udp_socket)
        server = await asyncio.start_server(stream, sock=tcp_socket)
        registrar = integration_services(lab.hass).get("registrar")
        assert registrar.registered_contacts("8001") == ()
        assert lab.runtime.trunk_configs == {}
        entry = config_entry(lab.hass)
        if saved:
            replace_contacts(lab.hass, entry, [*contact_dicts(entry), {
                "id": "door-station", "name": "Door", "sip_uri": uri,
                "metadata": {"sip_profile": "dahua", "dahua_audio": "standard",
                             "sip_video_codec": "h264"},
            }])
        entries = parse_roster_json(contact_dicts(entry))
        target = "Door" if saved else uri
        dialer = integration_services(lab.hass).get("endpoint_dialer")
        assert isinstance(dialer, EndpointDialer)
        dialer.config[CONF_SIP_VIDEO] = True
        pcm = AudioFormat(48000, "s16le", 1, 10)
        source = SourceMediaCapabilities(
            audio_send=(pcm,), audio_receive=(pcm,), video_send=(),
            video_receive=(FrameVideoFormat("H264"),),
        )
        assert source.video_direction == "recvonly"
        session = lab.calls.upsert(
            "static-door-source", state="calling", owner="browser",
            caller="Browser", callee=target,
        )
        attempt = dialer.prepare_outbound_leg(
            member=target, peers=[], roster_entries=entries, local_name="Reception",
            source_call_id=session.call_id, source_capabilities=source,
            policy=OutboundLegPolicy(
                local_uri_user="caller", local_identity_uri="sip:caller@pbx.example",
            ),
        )
        assert attempt is not None and str(attempt.uri) == uri
        client = attempt.client
        assert client.compact_direct_udp_invite is saved
        assert not client.include_dahua_pcm
        assert client.invite_size_policy is None
        assert not client._registered_udp_transport
        attach_sip_client(lab.calls, session.call_id, client.dialog_ids.call_id,
                          client, role="callee", state="calling")
        evidence = _size_caller_name(monkeypatch, client, size)
        result = await client.invite(
            target="8001", remote_host="127.0.0.1", remote_sip_port=port,
            request_uri=uri, target_display_name="Door", timeout=3,
        )
        assert result == "busy"
        await asyncio.wait_for(acknowledged.wait(), 2)
        assert not failures, failures
        invites = [(transport, message, raw) for transport, message, raw in requests
                   if message.method == "INVITE"]
        assert len(invites) == 1
        transport, message, raw = invites[0]
        extended = sip.parse_message(evidence["extended"])
        record_property("extended_invite_bytes", len(evidence["extended"]))
        record_property("wire_invite_bytes", len(raw))
        record_property("wire_transport", transport)
        assert transport == client.signaling_transport == expected_transport
        assert bool(connections) is (expected_transport == "TCP")
        assert len(connections) == (0 if expected_transport == "UDP" else 1)
        assert message.uri == extended.uri == uri
        assert sip.parse_sip_uri(message.uri).port == port
        assert message.header("Via").startswith(f"SIP/2.0/{expected_transport} ")
        for header in ("From", "To", "Call-ID"):
            assert message.header(header) == extended.header(header)
        assert message.header("Content-Length") == str(len(message.body))
        assert _media_contract(message.body) == _media_contract(extended.body)
        original_audio, wire_audio = sdp.parse_sdp(extended.body), sdp.parse_sdp(message.body)
        for field in ("ptime", "minptime", "maxptime"):
            assert wire_audio[field] == original_audio[field]
        _connection, _direction, sections = parse_media_sections(message.body)
        video = [section for section in sections if section["media"] == "video"]
        assert len(video) == 1 and video[0]["direction"] == "recvonly"
        assert all(section_rtpmap(video[0], int(payload))[0].upper() == "H264"
                   for payload in video[0]["formats"])
        if saved:
            assert all("packetization-mode=0" in value for value in video[0]["fmtp"].values())
        assert re.search(rb"(?m)^a=rtpmap:9 G722/8000(?:/1)?\r?$", message.body)
        offered = sdp.offered_pcm_formats(message.body,
            optional_mappings=legacy_pcm_compatibility(True).optional_mappings)
        assert all(fmt.encoding.upper() != "PCM" for fmt in offered)
        if expected_transport == "UDP":
            assert len(evidence["extended"]) == 1449
            assert len(raw) < 1300
            assert not connections
        elif not saved:
            assert message.body == extended.body
            assert len(raw) >= 1300
        else:
            assert len(raw) > 1470
        assert client.last_sip_status_code == 486
    finally:
        if session is not None:
            await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        if attempt is not None:
            await async_close_outbound_leg(attempt, bye_or_cancel=True)
        if server is not None:
            server.close()
            await server.wait_closed()
        for writer in tuple(writers):
            writer.close()
        pending = tuple(handlers)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 2)
        if udp_transport is not None:
            udp_transport.close()
            await asyncio.wait_for(udp_closed.wait(), 2)
        else:
            udp_socket.close()
        tcp_socket.close()
    assert not failures, failures
    assert_call_resources_released(lab)
