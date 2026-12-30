"""An internal assistant waits for the account's own mobile diversion to finish."""

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.pbx.contacts.model import ContactNumber
from custom_components.voip_stack.pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS

from .test_assist_contact_choices_ha import (
    CELL, book_lab as book_lab, invoke, lab as lab, office as office, publish,
    queue_lab as queue_lab, trunks as trunks,
)

pytestmark = [
    pytest.mark.ha,
    pytest.mark.parametrize("trunks", [True], indirect=True),
    # Separate listeners for the colleague's desk and the outgoing line.
    pytest.mark.parametrize("office", [{"line": "work"}], indirect=True),
]


async def test_assist_waits_for_the_last_personal_destination(office):
    """The same caller can retry an unanswered desk and its busy mobile."""
    publish(office, [ContactNumber(CELL, label="cell", private=True)], linked=True, directory_only=True)
    number_id = office.store.manual_contact("alex").numbers[0].number_id
    office.runtime.endpoints.update("bedroom0", policy=PhonePolicy.from_data({
        "no_answer": {"kind": "mobile", "target": number_id}, "ringing_timeout": 1}))
    desk, mobile = office.phones
    desk.auto_answer = False
    mobile.final_status = 486
    assert await invoke(office, "bedroom0") == {"status": "not_answered", "resumed": True}
    assert len(desk.invites) == len(mobile.invites) == 1
    assert sip.parse_sip_uri(mobile.invites[0].uri).user == CELL
    assert office.session.control.application.conversation is office.conversation

    office.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = ["bedroom0"]
    assert await invoke(office, "bedroom0") == {"status": "not_answered", "resumed": True}
    assert len(mobile.invites) == 1
    assert office.session.control.application.conversation is office.conversation

    office.runtime.transport_config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = []
    mobile.final_status = 200
    assert await invoke(office, "bedroom0") == {"status": "connected"}
    assert len(desk.invites) == 3 and len(mobile.invites) == 2
    assert sip.parse_sip_uri(mobile.invites[-1].uri).user == CELL
