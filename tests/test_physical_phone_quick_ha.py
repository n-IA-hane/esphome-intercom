"""One physical key layout follows only the account approved on that handset."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id
from custom_components.voip_stack.ha.configuration.physical_phone import physical_phone_data
from custom_components.voip_stack.ha.configuration.quick_contacts import quick_view, save_quick
from custom_components.voip_stack.ha.contacts.runtime import async_attach_contacts
from custom_components.voip_stack.ha.contacts.store import ContactStore
from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner
from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber

from .test_physical_phone_flow_ha import (
    PROFILE, binding_editor, bindings, physical_flow as physical_flow, physical_record, reconfigure, submit,
)
from .test_physical_phone_runtime_ha import (
    custom_integration_path as custom_integration_path, hass_config_dir as hass_config_dir,
    hass_storage as hass_storage, phone_lab as phone_lab,
)

pytestmark = pytest.mark.ha


@pytest.fixture
async def quick_desk(physical_flow):
    state = physical_flow
    lab = state.lab
    lab.registrar.enabled = True
    lab.registrar.update_accounts([SipAccount(user, user, "fixture-only") for user in ("481", "482")])
    store = lab.runtime.contacts = ContactStore(lab.hass, lab.entry.entry_id)
    await store.async_load()
    unsubscribe = async_attach_contacts(lab.hass, lab.entry, lab.runtime)
    state.first = viewer_id(lab.entry, "481")
    state.second = viewer_id(lab.entry, "482")
    store.upsert_manual([
        Contact("friend", "manual", "Friend", numbers=(ContactNumber("+12025550122"),
            ContactNumber("+12025550123"), ContactNumber("+12025550124", private=True)),
            share_override="share", visible_to=(state.second,)),
        Contact("hidden", "manual", "Hidden", numbers=(ContactNumber("+12025550125"),),
                share_override="share", visible_to=(state.first,)),
    ])
    await async_refresh_directory(lab.hass, peers=[])
    profile, templates = state.catalog.profiles[PROFILE]
    profile["capabilities"].update(clear_keys=True, disable_lines=True, sparse_keys=True)
    profile["outputs"] = [{"path": "{mac}.cfg", "format": "cfg", "template": "templates/test.jinja2"}]
    templates["templates/test.jinja2"] = (
        "{% for k in keys %}{{ k.slot }}={{ k.line }} {{ k.function }} {{ k.dial_target }}\n{% endfor %}"
        "{% for slot in retired['keys'] %}{{ slot }}=clear\n{% endfor %}"
        "directory={{ directory.ldap.bind_dn }}\n")
    form = await binding_editor(state)
    result = await submit(state, form, bindings(
        lines=[{"slot": "1", "endpoint_id": "481"}, {"slot": "2", "endpoint_id": "482"}],
        keys=[{"slot": "2", "line": "1", "function": "park", "target": "701", "label": "Park"}]))
    assert result["reason"] == "reconfigure_successful"
    state.record = physical_record(state)
    view = quick_view(lab.hass, state.second)
    assert "Hidden" not in str(view) and "+12025550124" not in str(view)
    state.internal = next(item["key"] for item in view["items"] if item.get("endpoint_id") == "481")
    from custom_components.voip_stack.ha.configuration.quick_contacts import choices
    state.numbers = [item["key"] for item in choices(lab.entry, state.second) if item["name"] == "Friend"]
    assert len(state.numbers) == 2
    save_quick(lab.hass, state.second, (state.internal,))
    try:
        yield state
    finally:
        if lab.runtime.physical_phones is not None:
            await lab.runtime.physical_phones.async_close()
            lab.runtime.physical_phones = None
        unsubscribe()
        await store.async_flush()


async def review(state, action="follow", line="2"):
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    if action == "follow" and "inherit_favorites" in values:
        assert list(values).index("inherit_favorites") < list(values).index("keys")
        values.update(inherit_favorites=True)
    else:
        values.update(quick_action=action)
    if line:
        values["quick_line"] = line
    preview = await submit(state, form, values)
    assert preview["step_id"] == "quick_preview", preview.get("errors")
    return preview


async def confirm(state, preview):
    result = await submit(state, preview, {"confirm": True})
    assert result["reason"] == "reconfigure_successful"


async def test_follow_layout_fills_confirmed_blanks_and_retires_them(quick_desk, monkeypatch):
    state = quick_desk
    lab = state.lab
    before = state.record.data
    preview = await review(state)
    text = preview["description_placeholders"]["layout"]
    assert "Front desk" in text and "3" in text and "Hidden" not in text
    assert state.record.data == before and "quick_keys" not in before
    await confirm(state, preview)
    assert state.record.data["quick_keys"] == {
        "mode": "follow", "line": "2", "account": state.second, "slots": ["1","3"]}
    assert state.record.data["keys"] == before["keys"]
    form = await reconfigure(state, "bindings")
    assert len(form["data_schema"]({})["keys"]) == 1
    assert "Front desk" in form["description_placeholders"]["quick_layout"]
    lab.hass.config_entries.subentries.async_abort(form["flow_id"])

    from custom_components.voip_stack.ha.device import physical_phone_provisioning as owner
    render = Mock(wraps=owner.render_phone_bundle)
    monkeypatch.setattr(owner, "render_phone_bundle", render)
    manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    await manager.async_start()
    await lab.hass.async_block_till_done()
    phone = physical_phone_data(state.record)
    identity = phone["phone_id"]
    status = manager.states[identity]
    def output():
        return manager.files[identity].files[phone["mac"]+".cfg"]
    assert b"1=2 blf 481" in output() and b"2=1 park 701" in output()
    assert b"3=clear" in output() and b"uid=482," in output()
    assert status["managed_slots"]["keys"] == ["1", "2", "3"]
    assert "Front desk" not in repr(manager.public_state(identity))
    assert render.call_count == 1
    save_quick(lab.hass, state.first, ())
    manager.quick_contacts_changed()
    await lab.hass.async_block_till_done()
    assert render.call_count == 1
    lab.runtime.endpoints.claim_call("482", "busy")
    save_quick(lab.hass, state.second, (state.internal, *state.numbers))
    await lab.hass.async_block_till_done()
    assert status["state"] == "waiting_idle" and render.call_count == 1
    lab.runtime.endpoints.release_call("482", "busy")
    await lab.hass.async_block_till_done()
    assert b"3=2 speed_dial +12025550122" in output() and b"+12025550123" not in output()
    assert b"+12025550124" not in output() and render.call_count == 2
    save_quick(lab.hass, state.second, (state.numbers[1], state.internal))
    await lab.hass.async_block_till_done()
    assert b"1=2 speed_dial +12025550123" in output() and b"3=2 blf 481" in output()
    save_quick(lab.hass, state.second, ())
    await lab.hass.async_block_till_done()
    assert b"1=clear" in output() and b"3=clear" in output() and b"2=1 park 701" in output()
    assert status["managed_slots"]["keys"] == ["1","2","3"]
    assert "quick_keys" in state.record.data


async def test_review_is_bound_to_the_layout_and_customization_is_explicit(quick_desk):
    state = quick_desk
    preview = await review(state)
    save_quick(state.lab.hass, state.second, (state.internal, *state.numbers))
    updated = await submit(state, preview, {"confirm":True})
    assert updated["errors"] == {"base":"phone_quick_changed"}
    assert "quick_keys" not in state.record.data
    assert "Friend" in updated["description_placeholders"]["layout"]
    await confirm(state, updated)
    await confirm(state, await review(state, "personalize", None))
    assert state.record.data["quick_keys"]["mode"] == "personal"
    assert len(state.record.data["keys"]) == 3
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    values["keys"][0]["label"] = "Customized"
    assert (await submit(state, form, values))["reason"] == "reconfigure_successful"
    save_quick(state.lab.hass, state.second, (state.numbers[1],))
    assert state.record.data["keys"][0]["label"] == "Customized"
    preview = await review(state, "restore")
    assert "Customized" in preview["description_placeholders"]["layout"]
    await confirm(state, preview)
    assert [key["function"] for key in state.record.data["keys"]] == ["park"]
    assert state.record.data["quick_keys"]["slots"] == ["1","3"]
    await confirm(state, await review(state, "stop", None))
    # Stop releases all key positions. The user's chosen LDAP account remains.
    assert state.record.data["quick_keys"] == {
        "mode": "directory", "line": "2", "account": state.second, "slots": []}
    manager = state.lab.runtime.physical_phones = PhysicalPhoneProvisioner(state.lab.hass, state.lab.entry)
    await manager.async_start()
    await state.lab.hass.async_block_till_done()
    phone = physical_phone_data(state.record)
    payload = manager.files[phone["phone_id"]].files[phone["mac"]+".cfg"]
    assert b"uid=482," in payload and b"uid=481," not in payload
    assert [key["function"] for key in state.record.data["keys"]] == ["park"]


@pytest.mark.parametrize("unsupported", ["sparse_keys", "clear_keys"])
async def test_copy_only_preserves_manual_rows(quick_desk, unsupported):
    state = quick_desk
    state.catalog.profiles[PROFILE][0]["capabilities"].pop(unsupported)
    form = await reconfigure(state, "bindings")
    actions = next(v for k,v in form["data_schema"].schema.items() if k.schema == "quick_action")
    assert actions.config["options"] == ["copy"]
    values = form["data_schema"]({})
    values.update(quick_action="copy",quick_line="2")
    await confirm(state, await submit(state, form, values))
    assert [key["function"] for key in state.record.data["keys"]] == ["blf","park"]
    assert state.record.data["quick_keys"]["mode"] == "copy"


async def test_manual_positions_collisions_and_account_removal_are_isolated(quick_desk):
    from custom_components.voip_stack.ha.configuration.physical_phone import apply_account_bindings
    from custom_components.voip_stack.ha.configuration.physical_phone_validation import async_prepare_account_bindings

    state = quick_desk
    lab = state.lab
    caps = state.catalog.profiles[PROFILE][0]["capabilities"]
    caps["key_slots"][0]["clearable"] = False
    manual = [dict(slot="1",line="1",function="blf",target="481",label="Existing"), *state.record.data["keys"]]
    lab.hass.config_entries.async_update_subentry(lab.entry, state.record, data={**state.record.data,"keys":manual})
    save_quick(lab.hass, state.second, (state.internal, *state.numbers))
    preview = await review(state)
    text = preview["description_placeholders"]["layout"]
    assert "Friend" in text and "Front desk" not in text
    assert text.count("· 1") >= 2  # One duplicate and one overflow.
    await confirm(state, preview)
    assert state.record.data["quick_keys"]["slots"] == ["3"]
    old_keys = state.record.data["keys"]
    assert len(old_keys) == 2 and old_keys[0]["label"] == "Existing"
    prepared = await async_prepare_account_bindings(lab.hass, lab.entry, "482", [])
    apply_account_bindings(lab.hass, lab.entry, prepared)
    assert "quick_keys" not in state.record.data
    assert state.record.data["keys"] == old_keys


async def test_follow_default_is_first_line_and_cancel_never_acquires_slots(quick_desk):
    state = quick_desk
    preview = await review(state, line=None)
    assert "Front desk" in preview["description_placeholders"]["account"]
    assert "Friend" not in preview["description_placeholders"]["layout"]
    form = await submit(state, preview, {"confirm":False})
    assert form["step_id"] == "bindings" and "quick_keys" not in state.record.data
    state.lab.hass.config_entries.subentries.async_abort(form["flow_id"])


async def test_only_the_last_same_turn_layout_is_rendered_and_visibility_revokes_old_file(quick_desk, monkeypatch):
    from custom_components.voip_stack.ha.device import physical_phone_provisioning as owner
    state = quick_desk
    lab = state.lab
    await confirm(state, await review(state))
    manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    await manager.async_start()
    await lab.hass.async_block_till_done()
    render = Mock(wraps=owner.render_phone_bundle)
    monkeypatch.setattr(owner,"render_phone_bundle",render)
    for keys in ((state.internal, *state.numbers), (), (state.numbers[1],)):
        save_quick(lab.hass, state.second, keys)
    await lab.hass.async_block_till_done()
    assert render.call_count == 1
    data = physical_phone_data(state.record)
    identity = data["phone_id"]
    path = data["mac"]+".cfg"
    assert b"+12025550123" in manager.files[identity].files[path]
    store = lab.runtime.contacts
    contact = store.manual_contact("friend")
    store.upsert_manual([replace(contact, visible_to=(state.first,))])
    # A previously prepared file must already be unavailable before the worker runs.
    assert await manager.async_file(identity,data["provisioning_token"],path) is None
    await lab.hass.async_block_till_done()
    assert b"+12025550123" not in manager.files[identity].files[path]
    assert b"1=clear" in manager.files[identity].files[path]


async def test_overflow_preview_names_the_exact_number_without_changing_keys(quick_desk):
    state = quick_desk
    original = state.record.data
    save_quick(state.lab.hass, state.second, (state.internal, *state.numbers))
    preview = await review(state)
    text = preview["description_placeholders"]["layout"]
    assert "Friend" in text and "+12025550123" in text
    assert "+12025550124" not in text and "Hidden" not in text
    assert state.record.data == original


def test_large_quick_preview_limits_only_the_displayed_examples():
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.configuration.physical_phone_flow import PhysicalPhoneSubentryFlowHandler
    from custom_components.voip_stack.ha.configuration.physical_phone_quick import KeyLayout

    flow = SimpleNamespace(_profile={"capabilities": {"key_slots": []}}, _quick_label=lambda key: key)
    layout = KeyLayout(overflow=[{"name": f"Contact {n}", "number": str(n)} for n in range(903)])
    text = PhysicalPhoneSubentryFlowHandler._layout_text(flow, {"slots": []}, layout, [])
    assert "overflow · 903" in text and "Contact 23 · 23" in text and "Contact 24" not in text
    assert text.endswith("+879")


async def test_profile_that_rewrites_unmanaged_positions_cannot_copy_or_follow(quick_desk):
    state = quick_desk
    state.catalog.profiles[PROFILE][0]["capabilities"]["sparse_keys"] = False
    form = await reconfigure(state, "bindings")
    assert all(field.schema != "quick_action" for field in form["data_schema"].schema)


async def test_reference_follows_account_when_line_slots_swap(quick_desk):
    state = quick_desk
    await confirm(state, await review(state))
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    for line in values["lines"]:
        line["slot"] = "2" if line["slot"] == "1" else "1"
    result = await submit(state, form, values)
    assert result.get("reason") == "reconfigure_successful"
    saved = physical_record(state).data
    assert saved["quick_keys"]["line"] == "1"
    assert saved["quick_keys"]["account"] == state.second
    assert saved["quick_keys"]["slots"] == ["1", "3"]


async def test_manual_layout_can_select_a_phonebook_line_without_copying_keys(quick_desk):
    state = quick_desk
    original = state.record.data["keys"]
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    values["quick_line"] = "2"
    assert (await submit(state, form, values))["reason"] == "reconfigure_successful"
    record = physical_record(state)
    assert record.data["keys"] == original
    assert record.data["quick_keys"] == {
        "mode": "directory", "line": "2", "account": state.second, "slots": []}
    reopened = await reconfigure(state, "bindings")
    fields = {k.schema: k for k in reopened["data_schema"].schema}
    assert fields["quick_line"].description["suggested_value"] == "2"


async def test_inherit_keys_in_same_submission_as_first_line(quick_desk):
    state = quick_desk
    form = await reconfigure(state, "bindings")
    assert (await submit(state, form, {"lines": [], "keys": []}))["reason"] == "reconfigure_successful"
    form = await reconfigure(state, "bindings")
    assert form["data_schema"]({})["inherit_favorites"] is False
    values = {"lines": [{"slot": "1", "endpoint_id": "482"}], "keys": [], "inherit_favorites": True}
    preview = await submit(state, form, values)
    assert preview["step_id"] == "quick_preview"
    assert "Front desk" in preview["description_placeholders"]["layout"]
    await confirm(state, preview)
    assert physical_record(state).data["quick_keys"]["account"] == state.second


@pytest.mark.parametrize("confirm_selection", [False, True])
async def test_new_phone_offers_favorites_without_claiming_unconfirmed_slots(quick_desk, confirm_selection):
    from .test_physical_phone_flow_ha import start, identity
    state = quick_desk
    device = state.lab.runtime.endpoints.get("482").device_id
    form = await start(state)
    preview = await submit(state, form, identity(mac="00:11:22:33:44:99", account_device=device))
    assert preview["step_id"] == "quick_preview", preview.get("errors")
    assert "Front desk" in preview["description_placeholders"]["layout"]
    result = await submit(state, preview, {"confirm": confirm_selection})
    assert result.get("reason") == "phone_configured"
    phone, = [s for s in state.lab.entry.subentries.values()
              if s.subentry_type == "physical_phone" and s is not state.record]
    assert ("quick_keys" in phone.data) is confirm_selection
    if confirm_selection:
        assert phone.data["quick_keys"]["account"] == state.second


async def test_paged_key_order_skips_page_button_and_reflows_on_reorder(quick_desk):
    from custom_components.voip_stack.ha.configuration.physical_phone_quick import project_keys
    state = quick_desk
    profile = state.catalog.profiles[PROFILE][0]
    slots = [dict(slot=str(i), page=(i-1)//8+1, position=(i-1)%8+1,
                  functions=["blf","speed_dial"], reserved=i%8 == 0) for i in range(1,17)]
    profile["capabilities"]["key_slots"] = list(reversed(slots))
    phone = physical_phone_data(state.record)
    phone["keys"] = []
    items = [dict(id=str(n), name=f"Test {n}", number=f"+120255501{n:02}", kind="contact")
             for n in range(15)]
    items[7] = dict(id="481", endpoint_id="481", name="Desk", kind="sip_account")
    selection = {"mode":"follow","line":"2","slots":[s["slot"] for s in slots]}
    first = project_keys(state.lab.runtime, phone, profile, selection, items)
    assert [k["slot"] for k in first.keys] == [str(i) for i in range(1,16) if i != 8]
    assert first.keys[7]["function"] == "blf" and first.keys[7]["slot"] == "9"
    assert first.overflow == items[14:]
    items.insert(0, items.pop(7))
    updated = project_keys(state.lab.runtime, phone, profile, selection, items)
    assert updated.keys[0]["function"] == "blf" and updated.keys[0]["target"] == "481"
    assert updated.keys[7]["function"] == "speed_dial" and updated.keys[7]["target"] == items[7]["number"]


async def test_profile_mailbox_code_is_scoped_to_the_enabled_line(quick_desk):
    state = quick_desk
    lab = state.lab
    profile, _ = state.catalog.profiles[PROFILE]
    profile["capabilities"]["line_mailbox"] = True
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, "voicemail_own_code": "*72"})
    owner = lab.entry.subentries[state.second]
    lab.hass.config_entries.async_update_subentry(lab.entry, owner,
        data={**owner.data, "voicemail": {"enabled": True}})
    manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    await manager.async_start()
    await lab.hass.async_block_till_done()
    phone = physical_phone_data(state.record)
    context = await manager.async_context(phone, profile)
    assert [row["mailbox_code"] for row in context["lines"]] == ["", "mailbox"]
    profile["capabilities"].pop("line_mailbox")
    context = await manager.async_context(phone, profile)
    assert not any("mailbox_code" in row for row in context["lines"])


@pytest.mark.parametrize("review_again", [False, True])
async def test_follow_replacement_uses_new_accounts_own_favorites(quick_desk, review_again):
    """Replacing the only account keeps the reserved keys but no former user's data."""
    state = quick_desk
    lab = state.lab
    form = await reconfigure(state, "bindings")
    values = bindings(keys=[], inherit_favorites=True)
    await confirm(state, await submit(state, form, values))
    old = physical_record(state).data["quick_keys"]
    assert old["account"] == state.first
    save_quick(lab.hass, state.second, (state.numbers[1], state.internal))
    form = await reconfigure(state, "bindings")
    values = {"lines": [{"slot": "1", "endpoint_id": "482"}]}
    if review_again:
        values["quick_action"] = "follow"
    result = await submit(state, form, values)
    if review_again:
        assert result.get("step_id") == "quick_preview", result.get("errors")
        assert "Friend" in result["description_placeholders"]["layout"]
        assert physical_record(state).data["quick_keys"] == old
        await confirm(state, result)
    else:
        assert result.get("reason") == "reconfigure_successful"
    record = physical_record(state)
    assert record.data.get("quick_keys") == {**old, "account": state.second}
    assert not record.data["keys"]
    manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    await manager.async_start()
    await lab.hass.async_block_till_done()
    phone = physical_phone_data(record)
    cfg = manager.files[phone["phone_id"]].files[phone["mac"] + ".cfg"]
    assert b"1=1 speed_dial +12025550123" in cfg and b"2=1 blf 481" in cfg
    assert b"+12025550125" not in cfg
    save_quick(lab.hass, state.second, (state.internal, state.numbers[1]))
    await lab.hass.async_block_till_done()
    updated = manager.files[phone["phone_id"]].files[phone["mac"] + ".cfg"]
    assert b"1=1 blf 481" in updated and b"2=1 speed_dial +12025550123" in updated


async def test_replacement_does_not_acquire_manual_or_unconfirmed_slots(quick_desk):
    state = quick_desk
    original = state.record.data["keys"]
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    values["lines"] = [{"slot": "1", "endpoint_id": "481"}]
    assert (await submit(state, form, values))["reason"] == "reconfigure_successful"
    assert "quick_keys" not in state.record.data and state.record.data["keys"] == original
    await confirm(state, await review(state, line=None))
    assert state.record.data["quick_keys"]["slots"] == ["1", "3"]
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    values["lines"] = [{"slot": "1", "endpoint_id": "482"}]
    assert (await submit(state, form, values))["reason"] == "reconfigure_successful"
    assert state.record.data["keys"] == original
    assert state.record.data.get("quick_keys") == {
        "mode": "follow", "line": "1", "account": state.second, "slots": ["1", "3"]}


async def test_line_replacement_never_enables_follow_on_a_manual_phone(quick_desk):
    state = quick_desk
    manual = state.record.data["keys"]
    for endpoint in ("481", "482"):
        form = await reconfigure(state, "bindings")
        values = form["data_schema"]({})
        values["lines"] = [{"slot": "1", "endpoint_id": endpoint}]
        assert (await submit(state, form, values))["reason"] == "reconfigure_successful"
        assert not state.record.data.get("quick_keys")
        assert state.record.data["keys"] == manual


async def test_two_lines_keep_dnd_and_favorites_isolated_during_reprovisioning(quick_desk):
    """Two registrations on one socket keep independent feature subscriptions."""
    from xml.etree import ElementTree
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.ha.composition.sip_events import compose_sip_application
    from custom_components.voip_stack.ha.services.account_policy import async_set_endpoint_dnd
    from .test_physical_phone_sync_ha import HOST, register
    from .test_sip_feature_sync_ha import NS

    state = quick_desk
    lab = state.lab
    await confirm(state, await review(state))
    for user in ("481", "482"):
        await register(lab, (user, "fixture-only"), ua="Fanvil X3U Pro 001122334455")
    manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    await manager.async_start()
    await lab.hass.async_block_till_done()
    phone = physical_phone_data(state.record)
    identity = phone["phone_id"]
    app = compose_sip_application(lab.hass, lab.registrar)
    events = []
    tags = {}

    async def notify(request, addr, result):
        notification = ElementTree.fromstring(result.follow_up.body)
        events.append((notification.findtext(f"{{{NS}}}device"), notification.findtext(f"{{{NS}}}doNotDisturbOn")))
        return sip.SipMessage(status_code=200)

    async def subscribe(user, seq, enabled=None):
        target = f"sip:{user}@localhost"
        xml = (f'<SetDoNotDisturb xmlns="{NS}"><device>001122334455</device>'
               f'<doNotDisturbOn>{str(enabled).lower()}</doNotDisturbOn></SetDoNotDisturb>')
        msg = sip.SipMessage(method="SUBSCRIBE", uri=target, headers=(
            ("From", f"<{target}>;tag=line-{user}"), ("To", f"<{target}>" + tags.get(user, "")),
            ("Contact", f"<sip:{user}@{HOST}:5062>"), ("Call-ID", f"dnd-{user}"),
            ("CSeq", f"{seq} SUBSCRIBE"), ("Event", "as-feature-event"), ("Expires", "300"),
            ("Content-Type", "application/x-as-feature-event+xml")),
            body=xml.encode() if enabled is not None else b"")
        result = await app.handle(msg, (HOST, 5062), "UDP", notify)
        assert result.status == 200
        tags[user] = f";tag={result.to_tag}"
        result.follow_up_scheduler()
        await lab.hass.async_block_till_done()
        assert events[-1][0] == target

    try:
        initial = manager.states[identity]["desired_revision"]
        await subscribe("481", 1)
        await subscribe("482", 1)
        assert len(app.subscriptions) == 2
        events.clear()
        await subscribe("481", 2, True)
        assert set(events) == {("sip:481@localhost", "true")}
        assert lab.runtime.endpoints.get("481").dnd and not lab.runtime.endpoints.get("482").dnd
        assert manager.states[identity]["desired_revision"] == initial
        events.clear()
        save_quick(lab.hass, state.second, (state.numbers[0], state.internal))
        await lab.hass.async_block_till_done()
        assert manager.states[identity]["desired_revision"] != initial
        rendered = manager.files[identity].files[phone["mac"] + ".cfg"]
        assert b"1=2 speed_dial +12025550122" in rendered and b"3=2 blf 481" in rendered
        assert b"2=1 park 701" in rendered
        assert not events
        await async_set_endpoint_dnd(lab.hass, "482", True)
        await lab.hass.async_block_till_done()
        assert set(events) == {("sip:482@localhost", "true")}
        events.clear()
        await subscribe("481", 3, False)
        assert set(events) == {("sip:481@localhost", "false")}
        assert not lab.runtime.endpoints.get("481").dnd and lab.runtime.endpoints.get("482").dnd
        assert manager.files[identity].files[phone["mac"] + ".cfg"] == rendered
    finally:
        await app.stop()
    assert not app.subscriptions and not app.subscription_timers


async def test_fanvil_profile_reprovisions_only_followed_positions_after_handoff(quick_desk):
    """Run the actual optional X3U Pro bundle through the production file renderer."""
    from xml.etree import ElementTree
    from .test_fanvil_blf_pickup_wire_ha import _catalog

    state = quick_desk
    lab = state.lab
    state.catalog.profiles[PROFILE] = _catalog()
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"enabled": True, "base_url": "https://phones.example.org"}})
    await confirm(state, await review(state))
    save_quick(lab.hass, state.second, (state.internal, state.numbers[1]))
    manager = lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    await manager.async_start()
    await lab.hass.async_block_till_done()
    phone = physical_phone_data(state.record)

    async def keys():
        await lab.hass.async_block_till_done()
        raw = await manager.async_file(phone["phone_id"], phone["provisioning_token"], phone["mac"] + ".cfg")
        assert raw is not None, manager.states[phone["phone_id"]].get("error")
        doc = ElementTree.fromstring(raw)
        assert [node.findtext("FeatureSync") for node in doc.findall("sip/line")] == ["1", "1"]
        return {key.get("index"): key.findtext("Value") for key in doc.findall("dsskey/dssSide/Fkey")}

    first = await keys()
    assert first["1"].startswith("481@2/bc") and first["2"].startswith("701@1/bc")
    assert first["3"] == "+12025550123@2/f"
    save_quick(lab.hass, state.second, (state.numbers[1], state.internal))
    assert await keys() == {"1": first["3"], "2": first["2"], "3": first["1"]}
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    for line in values["lines"]:
        line["slot"] = "2" if line["slot"] == "1" else "1"
    assert (await submit(state, form, values))["reason"] == "reconfigure_successful"
    await manager.async_reconcile()
    moved = await keys()
    assert moved["1"] == "+12025550123@1/f" and moved["3"].startswith("481@1/bc")
    assert moved["2"] == first["2"]
