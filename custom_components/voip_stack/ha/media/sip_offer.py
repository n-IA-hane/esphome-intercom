"""Media offer context captured at the integration boundary."""

from dataclasses import dataclass

from homeassistant.core import HomeAssistant

from ...pbx.call.session import CallLeg, CallSession
from ...pbx.runtime.registry import CallRegistry
from ...drivers.sip.sip_client_types import SipDialog
from ...drivers.sip.sip_server_state import SipInvite


@dataclass(frozen=True, slots=True)
class SipMediaOffer[Contract: (SipInvite, SipDialog)]:
    """One SIP description delivered to its exact admitted Call and participant."""

    hass: HomeAssistant
    registry: CallRegistry
    session: CallSession
    participant: CallLeg
    local_ip: str
    previous: Contract
    updated: Contract
    method: str
