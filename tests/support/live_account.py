"""A registered mobile contact and an existing browser offer for the same account."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from custom_components.voip_stack.core.sip import parse_sip_uri
from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
from custom_components.voip_stack.drivers.sip.sip_registrar import (
    SipAccount,
    SipRegistrar,
    SipRegistration,
)
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.ha.composition.routing import (
    group_candidates as routing,
)
from custom_components.voip_stack.ha.composition.routing import live_account
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointAvailability
from custom_components.voip_stack.pbx.plan.directory import DirectoryReference
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from tests.support.sip_policy import configured_registrar_policy


class LiveAccountFixture:
    def __init__(self):
        registrar = self.registrar = SipRegistrar(
            enabled=True, accounts=[SipAccount("desk", "Desk", "")],
            local_ip="192.0.2.1", local_sip_port=5060, policy=configured_registrar_policy(),
        )
        self.binding = registrar.registrations["desk"] = SipRegistration(
            "desk", "sip:desk@192.0.2.2:5678", "192.0.2.2", 5678, "UDP", time.time() + 120,
            advertised_contact_uri="sip:desk@other.invalid", user_agent="Mobile",
        )
        self.row = RosterEntry("desk", account_username="desk",
                               reference=DirectoryReference("phone", "sip_account"))
        self.endpoint = SimpleNamespace(username="desk", dnd=False, active_call_id="call",
                                        availability=EndpointAvailability.AVAILABLE)
        session = object()
        self.claim = SimpleNamespace(current=True, session=session)
        self.browser = BrowserLeg("desk", "phone", "Desk", "device", media_client_id="tab", order=5)
        self.active = (self.browser,)
        self.validate = AsyncMock(return_value=True)
        self.prepare = Mock(side_effect=self.leg)
        source = SimpleNamespace(call_id="call", driver=SimpleNamespace(endpoint_id="caller"),
                                 media_capabilities=object())
        plan = SimpleNamespace(roster_entries=[self.row], destination="desk", peers=[],
                               decision=SimpleNamespace(account=object()), ring_policy=routing.RingPolicy())
        self.invite = SimpleNamespace(caller="Caller", request_uri=parse_sip_uri("sip:desk@example.org"))
        self.group = SimpleNamespace(
            entry=self.row, session=session, endpoints={"phone": self.endpoint},
            operation=SimpleNamespace(invite=self.invite, plan=plan, source=source,
                                      _validate_source_for_destination=self.validate),
            candidates=routing.GroupCandidates(browser_legs=[self.browser], claims={"phone": self.claim}),
            dial_attempt=SimpleNamespace(accepting=True, has_claim=lambda key: key == "phone"),
            preparation=SimpleNamespace(prepare_outbound_leg=self.prepare),
        )

    @staticmethod
    def leg(**kwargs):
        return OutboundLeg(
            member=kwargs["member"], uri=parse_sip_uri(kwargs["uri_override"]), client=Mock(), ports=Mock(),
            candidate_id=kwargs["candidate_id"], endpoint_id=kwargs["endpoint_id_override"],
            order=kwargs["order"], tier=kwargs["tier"],
        )

    async def prepare_live(self):
        return await live_account.async_prepare_live_leg(
            group=self.group, endpoint_id="phone", binding=self.binding,
            active=self.active, registrar=self.registrar,
        )
