# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""HA and ESP snapshot payload for a projected phone observation."""

from dataclasses import asdict, dataclass

from ...pbx.call.observations import CallState


@dataclass(slots=True)
class SipPhoneState:
    """Public SIP phone state exposed by HA and mirrored by ESP snapshots."""

    state: str = CallState.IDLE.value
    call_id: str = ""
    direction: str = ""
    caller: str = ""
    callee: str = ""
    local_uri: str = ""
    remote_uri: str = ""
    contact: str = ""
    sip_transport: str = "udp"
    sip_status_code: int = 0
    terminal_reason: str = ""
    terminal_detail: str = ""
    selected_tx_format: str = ""
    selected_rx_format: str = ""
    rtp_tx_packets: int = 0
    rtp_rx_packets: int = 0
    rtp_tx_bytes: int = 0
    rtp_rx_bytes: int = 0
    last_sip_event: str = ""

    def as_dict(self) -> dict[str, str | int]:
        return asdict(self)


def sip_phone_state(**values: object) -> dict[str, str | int]:
    """Return a complete SipPhoneState dict, ignoring unknown keys."""

    allowed = SipPhoneState.__dataclass_fields__
    clean = {key: value for key, value in values.items() if key in allowed}
    return SipPhoneState(**clean).as_dict()
