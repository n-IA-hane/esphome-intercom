"""A person with several numbers and no choice is refused by name, without ringing anybody."""

import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.services import browser_originate

from .test_automation_originate_ha import dial, lab as lab
from .test_browser_phone_policy_ha import browser_lab as browser_lab
from .test_trunk_access_ha import _custom_integrations as _custom_integrations

pytestmark = pytest.mark.ha
CONTACT = "Dan Example"


def list_person(runtime):
    from custom_components.voip_stack.pbx.contacts.book import ContactBook, SourcePolicy
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber

    person = Contact("dan", MANUAL_SOURCE, CONTACT, directory_only=True, numbers=(
        ContactNumber("+12025550114", label="cell"), ContactNumber("+12025550115", label="work")))
    runtime.directory.set_contact_book(ContactBook([person], {MANUAL_SOURCE: SourcePolicy(MANUAL_SOURCE, 0, "all")}, "US"))


def refused(error):
    assert error.value.translation_key == "destination_ambiguous"
    assert error.value.translation_placeholders == {"destination": CONTACT}


async def test_automation_call_names_the_ambiguous_person(lab):
    list_person(lab.runtime)
    with pytest.raises(ServiceValidationError) as error:
        await dial(lab, Context(), destination=CONTACT)
    refused(error)
    assert not any(phone.invites for phone in lab.phones)
    assert not lab.calls.sessions


async def test_card_call_names_the_ambiguous_person_and_frees_the_phone(browser_lab):
    lab = browser_lab
    list_person(lab.runtime)
    endpoint = lab.runtime.endpoints.require("browser")
    with pytest.raises(ServiceValidationError) as error:
        await browser_originate.async_originate_browser_call(
            ServiceCall(lab.hass, "voip_stack", "call", {
                "destination": CONTACT, "device_id": endpoint.device_id, "media_client_id": "browser-owner",
            }, context=lab.context), endpoint_id=endpoint.endpoint_id, browser_endpoint=endpoint)
    refused(error)
    assert not lab.calls.sessions and not any(phone.invites for phone in lab.phones)
