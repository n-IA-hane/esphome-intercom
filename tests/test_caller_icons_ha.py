"""One INVITE, one selected registered display and the admitted caller's picture."""

import asyncio
import pytest

from custom_components.voip_stack.ha.contacts import photo_http
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks
from .test_automation_originate_ha import register_shared_phone, assert_call_resources_released
from .test_paging_authorization_ha import prepare_paging
from .test_sip_capabilities_ha import wait_until

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


@pytest.mark.parametrize("advertised,linked", [(True, True), (False, True), (True, False)])
async def test_caller_person_only_reaches_a_registered_screen(queue_lab, monkeypatch, advertised, linked):
    lab = queue_lab
    await prepare_paging(lab)
    picture = "http://127.0.0.1:8123/api/voip_stack/contact_photo/one/photo.jpg"
    lookups = []

    def photo(hass, endpoint_id):
        assert hass is lab.hass
        lookups.append(endpoint_id)
        return picture if linked and endpoint_id == "source" else ""

    monkeypatch.setattr(photo_http, "person_photo_url", photo)
    ua = "ESPHome-VoIP-Stack" + (" Call-Info-Icon/1" if advertised else "")
    await register_shared_phone(lab, 0, network=True, user_agent=ua)
    registrar = sip_registrar(lab.hass)
    row = next(item for item in registrar.registered_roster_entries() if item.id == "bedroom0")
    assert row.sip_contacts.media.user_agent == ua
    lab.roster[next(i for i, current in enumerate(lab.roster) if current.id == row.id)] = row
    lab.runtime.directory.replace(lab.roster)
    caller, _ = await lab.caller()
    try:
        result = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4)
        await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
        assert lookups == (["source"] if advertised else [])
        assert lab.phones[0].invites[0].header("Call-Info") == (
            f"<{picture}>;purpose=icon" if advertised and linked else "")
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        assert result == "in_call"
    finally:
        await caller.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)
