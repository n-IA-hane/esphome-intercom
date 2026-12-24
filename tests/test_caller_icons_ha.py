"""One INVITE, one selected registered display and the admitted caller's picture."""

import asyncio
import pytest

from custom_components.voip_stack.ha.contacts import photo_http
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks
from .test_automation_originate_ha import register_shared_phone, assert_call_resources_released
from .test_native_blind_transfer_handoff_ha import exercise_native_transfer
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


async def test_browser_account_publishes_its_person_to_the_selected_screen(
    queue_lab, hass_admin_user, monkeypatch
):
    """The dashboard source is an admitted SIP account, even without an incoming INVITE."""
    from homeassistant.config_entries import ConfigSubentry

    from custom_components.voip_stack.ha.web.ha_bindings import HaCardBindings
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

    from .native_document_test_inputs import begin_call, drain_tasks, register_documents

    lab = queue_lab
    await prepare_paging(lab)
    picture = "http://pbx.example:8123/api/voip_stack/contact_photo/" + "A" * 43 + "/" + "f" * 40 + ".jpg"
    caller = PhoneEndpoint(endpoint_id="sip:living", name="Living room", username="living",
        device_id="living-device", kind=EndpointKind.SIP_ACCOUNT, availability="available",
        capabilities=frozenset({"audio", "video"}))
    lab.runtime.endpoints.register(caller)
    entry = lab.hass.config_entries.async_entries("voip_stack")[0]
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="phone", title=caller.name,
        unique_id="phone:" + caller.endpoint_id, data={"name": caller.name, "kind": caller.kind.value,
        "username": caller.username, "ha_bindings": [{"source": "migration", "reference": "legacy_ha_phone:living"}]}))
    bindings = lab.runtime.ha_bindings = HaCardBindings(lab.hass, entry, lab.runtime, lambda _changed: None)
    await bindings.async_start()
    tasks = []
    try:
        monkeypatch.setattr(photo_http, "person_photo_url",
            lambda hass, source: picture if source == caller.endpoint_id else "")
        await register_shared_phone(lab, 0, network=True, user_agent="ESPHome-VoIP-Stack Call-Info-Icon/1")
        row = next(item for item in sip_registrar(lab.hass).registered_roster_entries() if item.id == "bedroom0")
        lab.roster[next(i for i, current in enumerate(lab.roster) if current.id == row.id)] = row
        lab.runtime.directory.replace(lab.roster)
        context = await register_documents(lab, (caller,), hass_admin_user, ("living-card",))
        session, _, command = await begin_call(lab, caller, "bedroom0", "living-card", context, tasks)
        await command
        await asyncio.wait_for(lab.phones[0].invited.wait(), 2)
        assert lab.phones[0].invites[0].header("Call-Info") == f"<{picture}>;purpose=icon"
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": caller.device_id, "call_id": session.call_id}, blocking=True, context=context)
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert_call_resources_released(lab)
    finally:
        await bindings.async_close()
        await drain_tasks(tasks)


@pytest.mark.parametrize("transferor", ["source", "destination"])
@pytest.mark.parametrize("linked", [True, False])
@pytest.mark.parametrize("destination", ["bedroom1", "Reception"])
async def test_refer_screen_receives_only_the_retained_callers_picture(
    trunks, monkeypatch, tmp_path, transferor, linked, destination
):
    """A departing phone always has a portrait. It must never reach the new screen."""
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data

    lab = trunks
    if destination == "Reception":
        entry = lab.hass.config_entries.async_entries("voip_stack")[0]
        group = normalize_group_data({"kind": "ring", "name": destination, "members": ["bedroom1"]})
        lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="group",
            title=group["name"], data=group, unique_id="group:ring:" + group["group_id"]))
    await register_shared_phone(lab, 1, network=True, user_agent="ESPHome-VoIP-Stack Call-Info-Icon/1")
    row = next(item for item in sip_registrar(lab.hass).registered_roster_entries() if item.id == "bedroom1")
    lab.roster[next(i for i, current in enumerate(lab.roster) if current.id == row.id)] = row
    lab.runtime.directory.replace(lab.roster)
    retained = "bedroom0" if transferor == "source" else "native-source"
    pictures = {
        "bedroom0": "http://pbx.example:8123/api/voip_stack/contact_photo/" + "A" * 43 + "/" + "1" * 40 + ".jpg",
        "native-source": "http://pbx.example:8123/api/voip_stack/contact_photo/" + "B" * 43 + "/" + "2" * 40 + ".jpg",
    }
    if not linked:
        del pictures[retained]
    monkeypatch.setattr(photo_http, "person_photo_url", lambda hass, source: pictures.get(source, ""))
    await exercise_native_transfer(lab, monkeypatch, transferor, None, 501, tmp_path, destination=destination)
    invite = lab.phones[1].invites[0]
    assert invite.header("Call-Info") == (f"<{pictures[retained]}>;purpose=icon" if linked else "")
    assert_call_resources_released(lab)


@pytest.mark.parametrize("screen_index", [0, 1])
@pytest.mark.parametrize("managed", [False, True])
async def test_shared_extension_sends_picture_only_to_the_opted_in_contact(
    queue_lab, monkeypatch, screen_index, managed
):
    """The two registrations share an account, never the image capability."""
    lab = queue_lab
    await prepare_paging(lab)
    picture = "http://pbx.example:8123/api/voip_stack/contact_photo/" + "B" * 43 + "/" + "9" * 40 + ".jpg"
    from types import SimpleNamespace
    png_url = "http://pbx.example:8123/api/vsip/" + "B" * 43 + "/" + "9" * 40 + ".png"
    monkeypatch.setattr(photo_http, "person_photo_url", lambda hass, source, *, png=False: png_url if png else picture)
    for index, phone in enumerate(lab.phones):
        phone.auto_answer = False
        product = "ESPHome-VoIP-Stack Call-Info-Icon/1" if index == screen_index else "DeskPhone/1"
        await register_shared_phone(lab, 0, peer=phone, network=True, user_agent=product)
    screen, desk = lab.phones[screen_index], lab.phones[1 - screen_index]
    row = next(item for item in sip_registrar(lab.hass).registered_roster_entries() if item.id == "bedroom0")
    assert len(row.sip_contacts.contacts()) == 2
    if managed:
        selected = next(c.lease for c in row.sip_contacts.contacts() if c.media.user_agent == "DeskPhone/1")
        monkeypatch.setattr(lab.runtime, "physical_phones", SimpleNamespace(caller_image_png=lambda lease: lease == selected))
    lab.roster[next(i for i, current in enumerate(lab.roster) if current.id == row.id)] = row
    lab.runtime.directory.replace(lab.roster)
    caller, _ = await lab.caller()
    try:
        result = await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=4)
        assert result == "ringing"
        for phone in (screen, desk):
            await asyncio.wait_for(phone.invited.wait(), 2)
        assert screen.invites[0].header("Call-Info") == f"<{picture}>;purpose=icon"
        assert not desk.invites[0].header("Call-Info")
        assert not screen.invites[0].header("Caller-Image")
        assert desk.invites[0].header("Caller-Image") == (png_url if managed else "")
        assert b"L16/16000" in desk.invites[0].body
        desk.answer()
        assert await caller.wait_for_final(timeout=3) == "in_call"
        await wait_until(lambda: any(message.method == "CANCEL" for message in screen.requests))
    finally:
        await caller.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)
