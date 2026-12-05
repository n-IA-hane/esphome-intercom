"""Accepted protocol inputs for projections over production participant owners.

The permanent SIP driver and actual audio codec owner publish the same initial
receipt used at ingress. A wire witness can supply its negotiated dialog and
the exact reservation for that dialog; projections need no sockets.
"""

from dataclasses import dataclass

from custom_components.voip_stack.drivers.sip.audio_media_leg import AudioMediaLeg
from custom_components.voip_stack.core.sdp import RtpPcmFormat
from custom_components.voip_stack.drivers.sip.calls import attach_sip_client
from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient, SipDialog
from custom_components.voip_stack.drivers.sip.sip_participation_driver import SipLegDriver


@dataclass(frozen=True, slots=True)
class AcceptedSipParticipant:
    client: SipCallClient
    driver: SipLegDriver
    audio: AudioMediaLeg


def accepted_sip_client(
    wire_id: str,
    *,
    local_tag="ha-tag",
    remote_tag="phone-tag",
    remote_uri="sip:desk@192.0.2.20",
    remote_target_uri="sip:desk@127.0.0.4:5090",
    dialog=None,
    reservation=None,
) -> SipCallClient:
    """Construct a negotiated SIP client without publishing a participation or media."""
    assert dialog is None or dialog.call_id == wire_id
    local_port = dialog.local_rtp_port if dialog is not None else 42000
    client = SipCallClient(local_ip="127.0.0.1", local_name="projection",
        local_sip_port=5060, local_rtp_port=local_port, call_id=wire_id,
        media_reservation=reservation)
    fmt = RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    client.dialog_ids.local_tag = local_tag
    client.dialog_ids.remote_tag = dialog.remote_tag if dialog is not None else remote_tag
    client.dialog = dialog or SipDialog(target=remote_uri, remote_host="192.0.2.20",
        remote_sip_port=5060, remote_rtp_host="192.0.2.20", remote_rtp_port=41000,
        local_rtp_port=42000, call_id=wire_id, local_uri="sip:projection@127.0.0.1",
        remote_uri=remote_uri, remote_target_uri=remote_target_uri,
        send_format=fmt, recv_format=fmt, remote_tag=remote_tag)
    return client


def accepted_sip_participant(
    registry,
    session,
    *,
    endpoint_id,
    wire_id=None,
    local_tag="ha-tag",
    remote_tag="phone-tag",
    remote_uri="sip:desk@192.0.2.20",
    remote_target_uri="sip:desk@127.0.0.4:5090",
    dialog=None,
    reservation=None,
):
    """Supply complete accepted wire data, then admit its real media owner."""
    wire_id = wire_id or (dialog.call_id if dialog is not None else session.call_id)
    client = accepted_sip_client(wire_id, local_tag=local_tag, remote_tag=remote_tag,
        remote_uri=remote_uri, remote_target_uri=remote_target_uri, dialog=dialog,
        reservation=reservation)
    attach_sip_client(registry, session.call_id, wire_id, client,
        role="callee", state="in_call", endpoint_id=endpoint_id)
    driver = session.legs[wire_id].driver
    assert isinstance(driver, SipLegDriver)
    if reservation is None:
        audio = AudioMediaLeg(client.dialog, MediaStream(client.dialog.local_rtp_port))
        registry.attach_leg_media(session.call_id, wire_id, "audio", audio)
    else:
        assert reservation.ports == (client.dialog.local_rtp_port,)
        audio = driver.acquire_audio()
    assert driver.leg.accepted_media_receipt.current
    return AcceptedSipParticipant(client, driver, audio)
