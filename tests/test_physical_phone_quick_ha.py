"""One physical key layout follows only the account approved on that handset."""

from dataclasses import replace
from unittest.mock import Mock

import pytest

from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from custom_components.voip_stack.ha.configuration.destination_visibility import viewer_id
from custom_components.voip_stack.ha.configuration.physical_phone import physical_phone_data
from custom_components.voip_stack.ha.configuration.profile_keys import resolve_phone_keys
from custom_components.voip_stack.ha.configuration.quick_contacts import choices, quick_view
from custom_components.voip_stack.ha.contacts.runtime import async_attach_contacts
from custom_components.voip_stack.ha.contacts.store import ContactStore
from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner
from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
from custom_components.voip_stack.pbx.contacts.model import Contact, ContactNumber

from .favorite_lists import arrange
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
    state.numbers = [item["key"] for item in choices(lab.entry, state.second, include_all=True)
                     if item["name"] == "Friend"]
    assert len(state.numbers) == 2
    arrange(lab.hass, state.second, (state.internal,))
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
    # One switch above the keys that belong only to this phone.
    assert list(values).index("inherit_favorites") < list(values).index("keys")
    assert values["inherit_favorites"] is (action == "stop")
    values.update(inherit_favorites=action == "follow")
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
    # Keys nobody fills are one count, not a row each.
    assert "Front desk" in text and "- Free keys · 1" in text and "- 3 ·" not in text and "Hidden" not in text
    assert state.record.data == before and "quick_keys" not in before
    await confirm(state, preview)
    assert state.record.data["quick_keys"] == {
        "mode": "follow", "line": "2", "account": state.second, "slots": ["1","3"]}
    assert state.record.data["keys"] == before["keys"]
    form = await reconfigure(state, "bindings")
    assert form["last_step"] is True
    favorite, park = form["data_schema"]({})["keys"]
    # A favorite reads like the account's list. A key of this phone says so, with any special function.
    assert (favorite["label"], favorite["detail"]) == ("Front desk", "481")
    assert (park["label"], park["detail"]) == ("Park", "This phone only · Monitor/retrieve parking")
    # The list has a row for each of them. The text above keeps only what has none.
    text = form["description_placeholders"]["quick_layout"]
    assert text == "- Free keys · 1"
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
    arrange(lab.hass, state.first, ())
    manager.quick_contacts_changed()
    await lab.hass.async_block_till_done()
    assert render.call_count == 1
    lab.runtime.endpoints.claim_call("482", "busy")
    arrange(lab.hass, state.second, (state.internal, *state.numbers))
    await lab.hass.async_block_till_done()
    assert status["state"] == "waiting_idle" and render.call_count == 1
    lab.runtime.endpoints.release_call("482", "busy")
    await lab.hass.async_block_till_done()
    assert b"3=2 speed_dial +12025550122" in output() and b"+12025550123" not in output()
    assert b"+12025550124" not in output() and render.call_count == 2
    arrange(lab.hass, state.second, (state.numbers[1], state.internal))
    await lab.hass.async_block_till_done()
    assert b"1=2 speed_dial +12025550123" in output() and b"3=2 blf 481" in output()
    arrange(lab.hass, state.second, ())
    await lab.hass.async_block_till_done()
    assert b"1=clear" in output() and b"3=clear" in output() and b"2=1 park 701" in output()
    assert status["managed_slots"]["keys"] == ["1","2","3"]
    assert "quick_keys" in state.record.data


async def test_own_keys_live_next_to_the_favorites_of_the_account(quick_desk):
    state = quick_desk
    preview = await review(state)
    arrange(state.lab.hass, state.second, (state.internal, *state.numbers))
    updated = await submit(state, preview, {"confirm": True})
    assert updated["errors"] == {"base": "phone_quick_changed"}
    assert "quick_keys" not in state.record.data
    assert "Friend" in updated["description_placeholders"]["layout"]
    await confirm(state, updated)
    manager = state.lab.runtime.physical_phones = PhysicalPhoneProvisioner(state.lab.hass, state.lab.entry)
    await manager.async_start()

    async def payload():
        await manager.async_reconcile()
        await state.lab.hass.async_block_till_done()
        phone = physical_phone_data(state.record)
        return manager.files[phone["phone_id"]].files[phone["mac"] + ".cfg"]

    first = await payload()
    assert b"1=2 blf 481" in first and b"2=1 park 701" in first and b"3=2 speed_dial +12025550122" in first

    async def own(*rows, **options):
        form = await reconfigure(state, "bindings")
        values = form["data_schema"]({})
        assert values["inherit_favorites"] is True
        values["keys"] = [*(row for row in values["keys"] if "This phone only" not in row["detail"]), *rows]
        result = await submit(state, form, {**values, **options})
        assert result.get("reason") == "reconfigure_successful", result.get("errors")
        return state.record.data

    park = dict(slot="2", line="1", function="park", target="701", label="Park")
    door = dict(line="1", function="speed_dial", target="7900", label="Door")
    # A new key comes after the favorites. On a full phone the last favorite gives up its own.
    saved = await own(park, door)
    assert [(key["slot"], key["target"]) for key in saved["keys"]] == [("2", "701"), ("3", "7900")]
    assert saved["quick_keys"]["slots"] == ["1", "3"]
    changed = await payload()
    assert b"1=2 blf 481" in changed and b"3=1 speed_dial 7900" in changed and b"+1202" not in changed
    # On a chosen position it moves the favorites along.
    await own(park, {**door, "slot": "1"})
    changed = await payload()
    assert b"1=1 speed_dial 7900" in changed and b"3=2 blf 481" in changed and b"clear" not in changed
    # Removing own keys gives every position back, including one that was never a favorite.
    saved = await own()
    assert saved["quick_keys"]["slots"] == ["1", "2", "3"] and not saved["keys"]
    changed = await payload()
    assert b"1=2 blf 481" in changed and b"2=2 speed_dial +12025550122" in changed
    assert b"3=2 speed_dial +12025550123" in changed

    await own(park)
    await confirm(state, await review(state, "stop", None))
    # Only the own keys remain. The user's chosen LDAP account does too.
    assert state.record.data["quick_keys"] == {
        "mode": "directory", "line": "2", "account": state.second, "slots": []}
    changed = await payload()
    assert b"uid=482," in changed and b"uid=481," not in changed
    assert b"1=clear" in changed and b"2=1 park 701" in changed and b"3=clear" in changed


@pytest.fixture
async def key_list(quick_desk):
    """Eight keys that follow the favorites A to E. The list reads as the form shows it."""
    state = quick_desk
    lab = state.lab
    state.caps = state.catalog.profiles[PROFILE][0]["capabilities"]
    state.caps["key_slots"] = [dict(slot=str(n), functions=["blf", "speed_dial", "park"]) for n in range(1, 9)]
    numbers = {name: f"+1202555020{index}" for index, name in enumerate("ABCDE")}
    lab.runtime.contacts.upsert_manual([
        Contact(name, "manual", name, numbers=(ContactNumber(number),), share_override="share")
        for name, number in numbers.items()])
    await async_refresh_directory(lab.hass, peers=[])
    starred = {item["name"]: item["key"] for item in choices(lab.entry, state.second, include_all=True)}
    arrange(lab.hass, state.second, [starred[name] for name in numbers])
    lab.hass.config_entries.async_update_subentry(lab.entry, state.record, data={**state.record.data, "keys": []})
    await confirm(state, await review(state))
    names = {number: name for name, number in numbers.items()}
    state.numbers = numbers

    def letter(row):
        name = names.get(row.get("target"), row.get("target") or row.get("target_device"))
        return name + "*" * (row["detail"] == "This phone only")

    async def shown():
        form = await reconfigure(state, "bindings")
        rows = form["data_schema"]({})["keys"]
        state.text = form["description_placeholders"]["quick_layout"]
        lab.hass.config_entries.subentries.async_abort(form["flow_id"])
        return " ".join(letter(row) for row in rows)

    async def save(order=None, *, added=(), **values):
        """Submit the rows the browser holds after its own drag, bin and add."""
        form = await reconfigure(state, "bindings")
        data = form["data_schema"]({})
        rows = {letter(row).rstrip("*"): row for row in data["keys"]}
        if order is not None:
            data["keys"] = [rows[name] for name in order]
        data["keys"] += [{"detail": "This phone only", "line": "2", **row} for row in added]
        return await lab.hass.config_entries.subentries.async_configure(form["flow_id"], {**data, **values})

    state.shown, state.save = shown, save
    assert await shown() == "A B C D E"
    return state


@pytest.mark.parametrize(("order", "expected"), [
    ("ABCDE", "A B C D E"),
    ("EABCD", "E* A B C D"),
    ("BCDEA", "B C D E A*"),
    ("ACBDE", "A C B* D E"),
    # Three rows moved. The longest run that kept its order still follows the account.
    ("DEACB", "D E A* C* B*"),
    ("ABDE", "A B D E"),
    ("", ""),
])
async def test_the_list_of_a_phone_is_saved_as_shown_and_leaves_the_account_alone(key_list, order, expected):
    state = key_list
    before = quick_view(state.lab.hass, state.second)
    assert (await state.save(order))["reason"] == "reconfigure_successful"
    assert await state.shown() == expected
    assert quick_view(state.lab.hass, state.second) == before
    # Every removed or moved favorite leaves only this phone. Saving again changes nothing.
    saved = state.record.data
    assert len(saved["quick_keys"].get("without", ())) == 5 - len(expected.replace("*", " ").split()) + expected.count("*")
    assert ("Favorites removed from this phone" in state.text) is (len(order) < 5)
    assert (await state.save())["reason"] == "reconfigure_successful"
    assert state.record.data == saved


async def test_keys_added_on_a_phone_live_in_the_list_of_its_favorites(key_list):
    state = key_list
    lab = state.lab
    desk = lab.runtime.endpoints.get("481")
    # The function is chosen like the one of a favorite: status for a phone, dialing for the rest.
    await state.save(added=[{"target_device": desk.device_id}, {"target": "7900", "label": "Door"}])
    assert await state.shown() == f"A B C D E {desk.device_id}* 7900*"
    assert [(key["slot"], key["function"], key["target"]) for key in state.record.data["keys"]] == [
        ("6", "blf", "481"), ("7", "speed_dial", "7900")]

    # A key that calls a favorite replaces it, wherever it is.
    await state.save(added=[{"target": state.numbers["B"]}])
    assert await state.shown() == f"A C D E {desk.device_id}* 7900* B*"
    # The bin removes the destination. The favorite does not come back in its place.
    form = await reconfigure(state, "bindings")
    data = form["data_schema"]({})
    data["keys"].pop()
    await lab.hass.config_entries.subentries.async_configure(form["flow_id"], data)
    assert await state.shown() == f"A C D E {desk.device_id}* 7900*"
    assert "Favorites removed from this phone · 1" in state.text and r"- B · \+12025550201" in state.text

    await state.save("ECDA", added=[{"target": "7900", "label": "Door"}])
    assert await state.shown() == "E* C D A* 7900*"
    # Restoring brings back every favorite in order. The other keys of this phone stay where they are.
    await state.save(reset_favorites=True)
    assert await state.shown() == "A B C D 7900* E"
    assert "without" not in state.record.data["quick_keys"]
    form = await reconfigure(state, "bindings")
    assert "reset_favorites" not in {field.schema for field in form["data_schema"].schema}


async def test_a_row_shows_the_name_of_its_destination_until_the_user_writes_one(key_list):
    state = key_list
    lab = state.lab
    desk = lab.runtime.endpoints.get("481")
    lab.runtime.contacts.upsert_manual([
        Contact("gate", "manual", "Gate", sip_uris=("sip:gate@example.test",), share_override="share")])
    await async_refresh_directory(lab.hass, peers=[])
    named = {item["name"]: item["key"] for item in choices(lab.entry, state.second, include_all=True)}
    # Friend has two numbers. The last one read is the second, which the directory cannot name.
    arrange(lab.hass, state.second, [named[name] for name in ("A", "Gate", "Friend")])

    async def rows(change=None):
        form = await reconfigure(state, "bindings")
        data = form["data_schema"]({})
        shown = [(row["label"], row["detail"]) for row in data["keys"]]
        if change:
            change(data["keys"])
        result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], data)
        assert result.get("reason") == "reconfigure_successful", result.get("errors")
        return shown

    def saved():
        return [(key["target"], key["label"]) for key in state.record.data["keys"]]

    def edit(position, **values):
        def change(keys):
            row = keys[position]
            if values.keys() & {"target", "target_device"}:
                row = {name: value for name, value in row.items() if name not in {"target", "target_device"}}
            keys[position] = {**row, **values}
        return change

    assert await rows() == [("A", state.numbers["A"]), ("Gate", "sip:gate@example.test"), ("Friend", "+12025550123")]
    # A favorite dragged elsewhere keeps the name the directory cannot give.
    start = state.record.data
    await rows(lambda keys: keys.insert(0, keys.pop()))
    assert saved() == [("+12025550123", "Friend")]
    lab.hass.config_entries.async_update_subentry(lab.entry, state.record, data=start)
    # The pencil shows the favorite's name. Another destination does not keep it.
    await rows(edit(0, target_device=desk.device_id))
    assert saved() == [("481", "")]
    # Only a number the directory cannot name saves the name of its contact.
    await rows(edit(1, line="1"))
    await rows(edit(2, line="1"))
    assert saved() == [("481", ""), ("contact:gate", ""), ("+12025550123", "Friend")]
    # A name typed by the user stays with the key, whatever it calls. The destination's own name follows it.
    await rows(edit(0, target="7900", label="Door"))
    await rows(edit(0, target="7901"))
    assert saved()[0] == ("7901", "Door")
    await rows(edit(0, target_device=desk.device_id, label="Front desk"))
    assert saved()[0] == ("481", "")
    # Opening and saving never turns a name the form filled in into one the user chose.
    await rows(lambda keys: keys.append(
        {"line": "2", "function": "Monitor/retrieve parking", "target": "701"}))
    before = state.record.data
    own = "This phone only"
    assert await rows() == [("Front desk", own), ("Gate", own), ("Friend", own),
                            ("701", f"{own} · Monitor/retrieve parking")]
    assert state.record.data == before and saved()[-1] == ("701", "")


async def test_keys_of_a_phone_keep_their_place_when_a_favorite_leaves(key_list):
    state = key_list
    await state.save(added=[{"target": "7900"}])
    # A number nobody named shows itself on the phone.
    phone, profile = physical_phone_data(state.record), state.catalog.profiles[PROFILE][0]
    assert resolve_phone_keys(state.lab.runtime, phone, profile)[0]["label"] == "7900"
    # After the last favorite, the key stays on the same button.
    await state.save([*"ABCD", "7900"])
    assert await state.shown() == "A B C D 7900*" and state.record.data["keys"][0]["slot"] == "6"
    await state.save(reset_favorites=True)
    # Between two favorites, it stays between them.
    await state.save([*"AB", "7900", *"CDE"])
    assert await state.shown() == "A B 7900* C D E"
    await state.save(added=[{"target": state.numbers["A"]}])
    assert await state.shown() == "B 7900* C D E A*"
    # Eight keys are full. One more takes the button of the last favorite.
    await state.save(added=[{"target": "7901"}, {"target": "7902"}])
    assert await state.shown() == "B 7900* C D E A* 7901* 7902*"
    await state.save(added=[{"target": "7903"}])
    assert await state.shown() == "B 7900* C D A* 7901* 7902* 7903*"
    assert "Favorites that do not fit on this phone · 1" in state.text and r"- E · \+12025550204" in state.text


async def test_the_list_skips_keys_a_favorite_or_a_new_key_cannot_use(key_list):
    state = key_list
    # One button turns the page. The next one cannot be cleared, so it never shows a favorite.
    state.caps["key_slots"][0]["reserved"] = True
    state.caps["key_slots"][1]["clearable"] = False
    state.lab.hass.config_entries.async_update_subentry(state.lab.entry, state.record, data={
        **state.record.data, "quick_keys": {**state.record.data["quick_keys"], "slots": [*"345678"]}})
    assert await state.shown() == "A B C D E"
    # The order of the list holds around both.
    await state.save("ABECD")
    assert await state.shown() == "A B E* C D" and state.record.data["keys"][0]["slot"] == "5"
    await state.save("EABCD")
    assert await state.shown() == "E* A B C D" and state.record.data["keys"][0]["slot"] == "2"
    await state.save("", added=[{"target": "7900"}, {"target": "7901"}])
    assert [key["slot"] for key in state.record.data["keys"]] == ["2", "3"]


async def test_a_moved_favorite_follows_a_rename_and_a_new_account_starts_clean(key_list):
    state = key_list
    lab = state.lab
    await state.save("EABD")
    key, = state.record.data["keys"]
    assert key["slot"] == "1" and not key["label"]
    contact = lab.runtime.contacts.manual_contact("E")
    lab.runtime.contacts.upsert_manual([replace(contact, name="Renamed")])
    await async_refresh_directory(lab.hass, peers=[])
    resolved, = resolve_phone_keys(lab.runtime, physical_phone_data(state.record), state.catalog.profiles[PROFILE][0])
    assert resolved["label"] == "Renamed" and resolved["dial_target"] == state.numbers["E"]

    assert len(state.record.data["quick_keys"]["without"]) == 2
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    values["lines"] = [{"slot": "2", "endpoint_id": "481"}]
    values["keys"].pop()
    assert (await submit(state, form, values))["reason"] == "reconfigure_successful"
    # What this phone left out belonged to the list of the former account.
    assert state.record.data["quick_keys"]["account"] == state.first
    assert "without" not in state.record.data["quick_keys"]


async def test_named_keys_accept_a_position_without_requiring_one(key_list):
    state = key_list
    for slot in state.caps["key_slots"]:
        slot["label"] = f"DSS {slot['slot']}"
    state.catalog.current_source = lambda _phone: True
    state.lab.hass.config_entries.async_update_subentry(state.lab.entry, state.record, data={
        **state.record.data, "catalog_origin": "desk_profiles", "catalog_revision": "a" * 64})
    form = await reconfigure(state, "bindings")
    schema = next(value for field, value in form["data_schema"].schema.items() if field.schema == "keys")
    fields = schema.serialize()["selector"]["object"]["fields"]
    assert list(fields)[-2:] == ["slot", "detail"] and not fields["slot"].get("required")
    assert all("slot" not in row for row in form["data_schema"]({})["keys"])
    state.lab.hass.config_entries.subentries.async_abort(form["flow_id"])

    assert (await state.save(added=[{"target": "7900"}, {"target": "7901", "slot": "2"}]))["reason"] == (
        "reconfigure_successful")
    assert await state.shown() == "A 7901* B C D E 7900*"
    # Choosing a taken position moves the key that was there. Two rows cannot choose the same one.
    assert (await state.save(added=[{"target": "7902", "slot": "2"}]))["reason"] == "reconfigure_successful"
    assert await state.shown() == "A 7902* 7901* B C D E 7900*"
    await state.save("", added=[{"target": "7900"}, {"target": "7901"}])
    assert (await state.save(added=[{"target": "7902", "slot": "1"}]))["reason"] == "reconfigure_successful"
    assert await state.shown() == "7902* 7900* 7901*"
    twice = await state.save(added=[{"target": "7903", "slot": "4"}, {"target": "7904", "slot": "4"}])
    assert twice["errors"] == {"base": "invalid_phone_key"}


async def test_keys_personalized_by_an_earlier_version_stay_own_keys(quick_desk):
    state = quick_desk
    keys = [dict(slot="1", line="2", function="blf", target="481", label="Customized"), *state.record.data["keys"]]
    state.lab.hass.config_entries.async_update_subentry(state.lab.entry, state.record, data={
        **state.record.data, "keys": keys,
        "quick_keys": {"mode": "personal", "line": "2", "account": state.second, "slots": ["1"]}})
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    assert values["inherit_favorites"] is False
    assert (await submit(state, form, values))["reason"] == "reconfigure_successful"
    assert state.record.data["keys"] == keys and state.record.data["quick_keys"]["mode"] == "personal"
    await confirm(state, await review(state))
    assert state.record.data["keys"] == keys and state.record.data["quick_keys"]["slots"] == ["3"]


@pytest.mark.parametrize("unsupported", ["sparse_keys", "clear_keys"])
async def test_copy_only_preserves_manual_rows(quick_desk, unsupported):
    state = quick_desk
    state.catalog.profiles[PROFILE][0]["capabilities"].pop(unsupported)
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    assert values["copy_favorites"] is False and "inherit_favorites" not in values
    values.update(copy_favorites=True, quick_line="2")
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
    arrange(lab.hass, state.second, (state.internal, *state.numbers))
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
        arrange(lab.hass, state.second, keys)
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
    arrange(state.lab.hass, state.second, (state.internal, *state.numbers))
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
    assert not {"inherit_favorites", "copy_favorites"} & {field.schema for field in form["data_schema"].schema}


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


async def test_follow_replacement_uses_new_accounts_own_favorites(quick_desk):
    """Replacing the only account keeps the reserved keys but no former user's data."""
    state = quick_desk
    lab = state.lab
    form = await reconfigure(state, "bindings")
    values = bindings(keys=[], inherit_favorites=True)
    await confirm(state, await submit(state, form, values))
    old = physical_record(state).data["quick_keys"]
    assert old["account"] == state.first
    arrange(lab.hass, state.second, (state.numbers[1], state.internal))
    form = await reconfigure(state, "bindings")
    values = {"lines": [{"slot": "1", "endpoint_id": "482"}]}
    result = await submit(state, form, values)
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
    arrange(lab.hass, state.second, (state.internal, state.numbers[1]))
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
        arrange(lab.hass, state.second, (state.numbers[0], state.internal))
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
    arrange(lab.hass, state.second, (state.internal, state.numbers[1]))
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
    arrange(lab.hass, state.second, (state.numbers[1], state.internal))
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


async def test_account_created_inside_the_phone_form_keeps_its_chosen_favorites(quick_desk):
    from custom_components.voip_stack.ha.configuration.physical_phone_flow import CREATE_ACCOUNT

    state = quick_desk
    form = await reconfigure(state, "bindings", state.record)
    # Keep the first line and put a new account on the second.
    form = await submit(state, form, bindings(keys=[], lines=[
        {"slot": "1", "endpoint_id": "481"}, {"slot": "2", "endpoint_id": CREATE_ACCOUNT}]))
    assert form["step_id"] == "account", form.get("errors")
    values = {"name": "Reception", "username": "reception", "password": "fixture-new-secret", "extension": "483"}
    shown = [row["target"] for row in form["data_schema"](values)["quick_order"]]
    assert "482 · Office" in shown and "481 · Front desk" in shown
    form = await submit(state, form, {**values, "quick_contacts": {"quick_order": [{"target": "482 · Office"}]}})
    assert form["step_id"] == "bindings", form.get("errors")
    # Nothing is stored for an account that does not exist yet.
    lists = state.lab.runtime.contacts.quick.snapshot()
    assert not viewer_id(state.lab.entry, "reception")
    result = await submit(state, form, form["data_schema"]({}))
    assert result.get("reason") == "reconfigure_successful", result.get("errors")
    await async_refresh_directory(state.lab.hass, peers=[])
    account = next(row for row in state.lab.entry.subentries.values()
                   if row.subentry_type == "phone" and row.data["username"] == "reception")
    assert [row["name"] for row in quick_view(state.lab.hass, account.subentry_id)["items"]] == ["Office"]
    after = state.lab.runtime.contacts.quick.snapshot()
    assert {k: v for k, v in after.items() if k != account.subentry_id} == lists
