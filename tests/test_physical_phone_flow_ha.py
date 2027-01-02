"""Physical inventory uses native HA subentries and existing SIP account owners."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from homeassistant.config_entries import ConfigSubentry, SOURCE_IGNORE, SOURCE_INTEGRATION_DISCOVERY, SOURCE_USER
from homeassistant.data_entry_flow import InvalidData
import pytest
import voluptuous as vol

from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    phone_lab as phone_lab,
)

pytestmark = pytest.mark.ha
PIN, NEW_PIN = "a" * 40, "b" * 40
PROFILE = "fanvil/x3u-pro"


class AssetCatalog:
    """Recorded catalog capability data, without downloads or vendor actions."""

    def __init__(self):
        # Projection limits copied from the maintained X3U Pro/H2U/X3U assets.
        # The flow consumes catalog data; it never executes bundle code.
        functions = ["line", "speed_dial", "blf", "queue_login", "queue_pause", "park"]
        caps = {"max_lines": 6, "key_slots": [{"slot": str(slot), "max_value_bytes": 31,
                 "max_label_bytes": 16, "functions": functions} for slot in range(1, 4)],
                "functions": [*functions, "sip_account", "ldap", "language"],
                "languages": {"en": "en", "it": "it"}}
        self.profiles = {}
        for model in ("x3u-pro", "h2u-v2", "x3u"):
            profile = {"id": "fanvil/" + model, "vendor": "fanvil", "model": model,
                       "status": "software_validated", "capabilities": deepcopy(caps)}
            if model == "h2u-v2":
                profile["capabilities"].update(max_lines=1, key_slots=caps["key_slots"][:1])
            if model == "x3u":
                profile["capabilities"].update(max_lines=1, key_slots=[], languages={})
            self.profiles[profile["id"]] = (profile, {})
        self.empty_language = "fanvil/x3u"
        self.manifest = {"profiles": [data[0] for data in self.profiles.values()]}
        self.commit = PIN
        self.calls = []

    async def async_manifest(self, *, refresh=False, commit=""):
        self.calls.append(("manifest", commit, refresh))
        if refresh:
            self.commit = NEW_PIN
        return deepcopy(self.manifest)

    async def async_profile(self, identity, *, commit="", origin="", revision=""):
        self.calls.append(("profile", identity, commit))
        if identity not in self.profiles:
            raise ValueError("phone_profile_not_ready")
        return deepcopy(self.profiles[identity])


async def test_account_binding_validation_overlays_existing_account_draft(physical_flow):
    from custom_components.voip_stack.ha.configuration.physical_phone import (
        normalize_physical_phone,
        account_physical_bindings,
    )
    from custom_components.voip_stack.ha.configuration.physical_phone_validation import async_prepare_account_bindings
    from custom_components.voip_stack.ha.configuration.phone_config import phone_subentry_by_endpoint_id, phone_subentry_data

    state = physical_flow
    data = normalize_physical_phone({**identity(), **bindings(), "catalog_commit": PIN})
    saved = ConfigSubentry(subentry_type="physical_phone", title=data["name"], data=data,
        unique_id="physical_phone:" + data["phone_id"])
    state.lab.hass.config_entries.async_add_subentry(state.lab.entry, saved)
    state.lab.runtime.physical_phones = SimpleNamespace(catalog=state.catalog)
    original = phone_subentry_by_endpoint_id(state.lab.entry, "481")
    proposal = {**phone_subentry_data(original), "name": "Renamed front"}
    before = dict(saved.data)
    prepared = await async_prepare_account_bindings(state.lab.hass, state.lab.entry, "481",
        account_physical_bindings(state.lab.entry, "481"), account_data=proposal)
    assert prepared[0][1]["lines"] == before["lines"]
    assert dict(saved.data) == before and original.data["name"] == "Front desk"


@pytest.fixture
def physical_flow(phone_lab, monkeypatch):
    from custom_components.voip_stack.ha.configuration.phone_config import (
        _add_phone_subentry, sip_account_phone_data, sync_registry_from_entry,
    )

    lab = phone_lab
    from .support.ha_frontend import prepare_frontend_dependency
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "phone_provisioning": {"enabled": True}})
    for identity, name, extension in [("481", "Front desk", "481"), ("482", "Office", "482")]:
        data = sip_account_phone_data({"username": extension, "password": "fixture-owner-secret",
                                      "display_name": name, "extension": extension}, endpoint_id=identity)
        _add_phone_subentry(lab.hass, lab.entry, data=data, title=name)
    sync_registry_from_entry(lab.hass, lab.entry)
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
    for identity in ("481", "482"):
        async_ensure_endpoint_device(lab.hass, lab.entry, lab.runtime.endpoints.get(identity), lab.runtime.endpoints)
    catalog = AssetCatalog()
    monkeypatch.setattr("custom_components.voip_stack.ha.runtime.phone_profile_catalog.PhoneProfileCatalog", lambda _hass: catalog)
    reload_entry = AsyncMock()
    monkeypatch.setattr(lab.hass.config_entries, "async_reload", reload_entry)
    return SimpleNamespace(lab=lab, catalog=catalog, reload=reload_entry)


async def start(state, *, data=None):
    return await state.lab.hass.config_entries.subentries.async_init(
        (state.lab.entry.entry_id, "physical_phone"), context={"source": SOURCE_USER}, data=data)


async def submit(state, result, data):
    if result.get("step_id") in {"bindings", "phone_bindings"}:
        # Existing scenarios describe canonical records; exercise the actual UI wire values.
        data = deepcopy(data)
        english_functions = {
            "line": "Line", "blf": "Phone status (BLF)", "speed_dial": "Speed dial",
            "queue_login": "Queue login/logout", "queue_pause": "Queue pause/resume", "park": "Monitor/retrieve parking",
        }
        for line in data.get("lines", []):
            endpoint = state.lab.runtime.endpoints.get(line.get("endpoint_id"))
            if endpoint and endpoint.device_id:
                line.pop("endpoint_id")
                line["account_device"] = endpoint.device_id
            elif line.get("endpoint_id") == "__create_account__":
                line["endpoint_id"] = "Create a SIP account"
        for key in data.get("keys", []):
            key["function"] = english_functions.get(key["function"], key["function"])
            endpoint = state.lab.runtime.endpoints.get(key.get("target"))
            if endpoint and endpoint.device_id:
                key.pop("target")
                key["target_device"] = endpoint.device_id
    if result.get("step_id") in {"user", "phone_user"}:
        data = dict(data)
        advanced = dict(data.get("advanced") or {})
        for key in ("area_id", "person", "follow_ha_language", "enabled"):
            if key in data:
                advanced[key] = data.pop(key)
        if advanced:
            data["advanced"] = advanced
    return await state.lab.hass.config_entries.subentries.async_configure(result["flow_id"], data)


def physical_phone_data(record):
    from custom_components.voip_stack.ha.configuration.physical_phone import physical_phone_data as data
    return data(record)


def physical_record(state):
    return next(item for item in state.lab.entry.subentries.values() if item.subentry_type == "physical_phone")


async def reconfigure(state, step, record=None):
    item = record or physical_record(state)
    menu = await state.lab.hass.config_entries.subentries.async_init(
        (state.lab.entry.entry_id, "physical_phone"),
        context={"source": "reconfigure", "subentry_id": item.subentry_id})
    assert menu["type"] == "menu" and step in menu["menu_options"]
    return await submit(state, menu, {"next_step_id": step})


async def binding_editor(state):
    created = await submit(state, await start(state), identity())
    assert created["type"] == "abort" and created["reason"] == "phone_configured"
    return await reconfigure(state, "bindings")


def identity(**values):
    return {"name": "Desk phone", "mac": "00:11:22:33:44:55", "profile_id": PROFILE,
            "follow_ha_language": True, "enabled": True, **values}


def bindings(**values):
    return {"lines": [{"slot": "1", "endpoint_id": "481", "transport": "udp"}],
            "keys": [{"slot": "1", "function": "blf", "line": "1", "target": "482", "label": ""}],
            **values}


@pytest.fixture
def managed_desk(physical_flow):
    from custom_components.voip_stack.ha.configuration.physical_phone import (
        draft_physical_subentry, normalize_physical_phone,
    )

    state = physical_flow
    profile = deepcopy(state.catalog.profiles[PROFILE][0])
    profile.update(id="demo/desk", vendor="demo")
    profile["capabilities"].update(max_lines=1, disable_lines=True, clear_keys=True,
        resync=dict(method="sip_check_sync", standby_registration=True, user_agent="Sample", models=["Demo"]))
    state.catalog.profiles[profile["id"]] = profile, {}
    state.catalog.manifest["profiles"].append({**profile, "catalog_origin": "desk_profiles", "catalog_revision": "a" * 64})
    state.catalog.current_source = lambda phone: phone["catalog_revision"] == "a" * 64
    data = normalize_physical_phone({**identity(profile_id=profile["id"]), **bindings(),
        "catalog_origin": "desk_profiles", "catalog_revision": "a" * 64})
    record = draft_physical_subentry(data)
    state.lab.hass.config_entries.async_add_subentry(state.lab.entry, record)
    return state


@pytest.mark.parametrize("release", ["account", "desk", "delete"])
async def test_managed_desk_returns_to_free_choice_without_inheriting_keys(managed_desk, release, monkeypatch):
    from custom_components.voip_stack.ha.composition.config_entry_runtime import async_config_entry_updated
    from custom_components.voip_stack.ha.configuration.phone_config import phone_subentry_by_endpoint_id
    from custom_components.voip_stack.ha.configuration.physical_phone import async_account_physical_binding_options
    from .test_account_settings_transactions_ha import capture_applied_signatures, isolate_listener_integrations
    from .test_esphome_binding_form_ha import editor, submit as submit_account

    lab = managed_desk.lab
    record = physical_record(managed_desk)
    first = phone_subentry_by_endpoint_id(lab.entry, "481")
    second = phone_subentry_by_endpoint_id(lab.entry, "482")
    assert not await async_account_physical_binding_options(lab.hass, lab.entry, "482")
    if release == "account":
        saved = await submit_account(lab, await editor(lab, first), physical_bindings=[])
        assert saved["type"] == "abort" and saved["reason"] == "reconfigure_successful"
    elif release == "desk":
        form = await reconfigure(managed_desk, "bindings")
        # HA sends the old keys back even when only the line was removed.
        saved = await submit(managed_desk, form, {**form["data_schema"]({}), "lines": []})
        assert saved["type"] == "abort" and saved["reason"] == "reconfigure_successful"
    else:
        isolate_listener_integrations(monkeypatch)
        monkeypatch.setattr("custom_components.voip_stack.ha.media.mailbox.async_remove_mailbox", AsyncMock())
        capture_applied_signatures(lab)
        lab.hass.config_entries.async_remove_subentry(lab.entry, first.subentry_id)
        await async_config_entry_updated(lab.hass, lab.entry)
        assert lab.runtime.endpoints.get("481") is None
    assert record.data["lines"] == record.data["keys"] == []
    assert "detached_keys" not in record.data
    choices = await async_account_physical_binding_options(lab.hass, lab.entry, "482")
    assert [row["label"] for row in choices] == ["Desk phone (1)"]
    saved = await submit_account(lab, await editor(lab, second), physical_bindings=[{"binding": "Desk phone (1)"}])
    assert saved["type"] == "abort" and saved["reason"] == "reconfigure_successful"
    assert record.data["lines"] == [{"slot": "1", "endpoint_id": "482", "transport": "udp"}]
    assert record.data["keys"] == [] and "detached_keys" not in record.data


async def test_managed_desk_owner_change_requires_reassigning_the_old_keys(managed_desk):
    record = physical_record(managed_desk)
    before = deepcopy(dict(record.data))
    form = await reconfigure(managed_desk, "bindings")
    values = form["data_schema"]({})
    values["lines"][0]["account_device"] = managed_desk.lab.runtime.endpoints.get("482").device_id
    result = await submit(managed_desk, form, values)
    assert result["errors"] == {"base": "phone_line_has_keys"}
    assert record.data == before
    values["keys"][0]["target_device"] = managed_desk.lab.runtime.endpoints.get("481").device_id
    result = await submit(managed_desk, result, values)
    assert result["reason"] == "reconfigure_successful"
    assert record.data["lines"][0]["endpoint_id"] == "482"
    assert record.data["keys"][0]["target"] == "481"


@pytest.mark.parametrize("page", ["bindings", "user"])
async def test_managed_desk_stale_editor_does_not_restore_released_keys(managed_desk, page):
    from custom_components.voip_stack.ha.configuration.phone_config import phone_subentry_by_endpoint_id
    from .test_esphome_binding_form_ha import editor, submit as submit_account

    lab = managed_desk.lab
    record = physical_record(managed_desk)
    form = await reconfigure(managed_desk, page)
    first = phone_subentry_by_endpoint_id(lab.entry, "481")
    saved = await submit_account(lab, await editor(lab, first), physical_bindings=[])
    assert saved["reason"] == "reconfigure_successful"
    if page == "bindings":
        values = form["data_schema"]({})
        values["lines"][0]["account_device"] = lab.runtime.endpoints.get("482").device_id
        retry = await submit(managed_desk, form, values)
        assert retry["errors"] == {"base": "invalid_phone_configuration"}
        assert retry["data_schema"]({}) == {"lines": [], "keys": []}
        saved = await submit(managed_desk, retry, {"lines": values["lines"], "keys": []})
        assert record.data["lines"][0]["endpoint_id"] == "482"
    else:
        saved = await submit(managed_desk, form, identity(profile_id="demo/desk", name="Lobby"))
        assert record.data["name"] == "Lobby" and record.data["lines"] == []
    assert saved["reason"] == "reconfigure_successful"
    assert record.data["keys"] == []


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("last", ["bindings", "user", "same_key", "profile"])
async def test_two_phone_editors_keep_the_other_pages_changes(physical_flow, request, managed, last):
    state = physical_flow
    lab = state.lab
    lab.hass.config.external_url = "https://outside.example.org"
    lab.hass.config.internal_url = "https://inside.example.org"
    if managed:
        request.getfixturevalue("managed_desk")
    else:
        saved = await submit(state, await binding_editor(state), bindings())
        assert saved["reason"] == "reconfigure_successful"
    record = physical_record(state)
    lab.hass.config_entries.async_update_subentry(lab.entry, record,
        data={**record.data, "provisioning_address": "local"})
    keys = await reconfigure(state, "bindings")
    first = keys["data_schema"]({})
    first["keys"][0]["label"] = "Office BLF"
    if last == "same_key":
        other = await reconfigure(state, "bindings")
        second = other["data_schema"]({})
        second["keys"][0]["label"] = "Latest edit"
        assert (await submit(state, other, second))["reason"] == "reconfigure_successful"
        result = await submit(state, keys, first)
        assert result["errors"] == {"base": "invalid_phone_configuration"}
        assert result["data_schema"]({})["keys"][0]["label"] == "Latest edit"
        assert record.data["keys"][0]["label"] == "Latest edit"
        return
    user = await reconfigure(state, "user")
    changes = identity(profile_id=record.data["profile_id"], name="Updated desk")
    if last == "profile":
        changes["profile_id"] = "fanvil/h2u-v2"
        assert (await submit(state, user, changes))["reason"] == "reconfigure_successful"
        result = await submit(state, keys, first)
        assert result["errors"] == {"base": "invalid_phone_configuration"}
        assert record.data["profile_id"] == changes["profile_id"]
        assert record.data["keys"][0]["label"] == ""
        return
    pages = [(user, changes), (keys, first)]
    if last == "user":
        pages.reverse()
    assert (await submit(state, *pages[0]))["reason"] == "reconfigure_successful"
    lab.hass.config_entries.async_update_subentry(lab.entry, record, data={
        **record.data, "provisioning_token": "rotated", "pnp_enrollment": {"issued": 10}})
    assert (await submit(state, *pages[1]))["reason"] == "reconfigure_successful"
    assert record.title == record.data["name"] == "Updated desk"
    assert record.data["provisioning_address"] == "local"
    assert record.data["keys"][0]["label"] == "Office BLF"
    assert record.data["provisioning_token"] == "rotated"
    assert record.data["pnp_enrollment"] == {"issued": 10}


async def test_managed_desk_release_cannot_erase_concurrent_key_edits(managed_desk, monkeypatch):
    from custom_components.voip_stack.ha.configuration import physical_phone_validation
    from custom_components.voip_stack.ha.configuration.phone_config import phone_subentry_by_endpoint_id
    from .test_esphome_binding_form_ha import editor, submit as submit_account

    lab = managed_desk.lab
    record = physical_record(managed_desk)
    form = await editor(lab, phone_subentry_by_endpoint_id(lab.entry, "481"))
    prepare = physical_phone_validation.async_prepare_account_bindings

    async def concurrent_edit(*args, **kwargs):
        prepared = await prepare(*args, **kwargs)
        keys = [{**record.data["keys"][0], "label": "Updated"}]
        lab.hass.config_entries.async_update_subentry(lab.entry, record, data={**record.data, "keys": keys})
        return prepared

    monkeypatch.setattr(physical_phone_validation, "async_prepare_account_bindings", concurrent_edit)
    retry = await submit_account(lab, form, physical_bindings=[])
    assert retry["errors"] == {"base": "invalid_phone_configuration"}
    assert record.data["lines"] == bindings()["lines"]
    assert record.data["keys"][0]["label"] == "Updated"


@pytest.mark.parametrize("same_field", [False, True])
async def test_phone_identity_edit_checks_only_changed_fields(physical_flow, same_field):
    state = physical_flow
    await submit(state, await start(state), identity())
    record = physical_record(state)
    first = await reconfigure(state, "user")
    second = await reconfigure(state, "user")
    changed = identity(name="Current name")
    assert (await submit(state, second, changed))["reason"] == "reconfigure_successful"
    edit = identity(name="Stale name") if same_field else identity(advanced={"host": "desk.local"})
    result = await submit(state, first, edit)
    if same_field:
        assert result["errors"] == {"base": "invalid_phone_configuration"}
    else:
        assert result["reason"] == "reconfigure_successful"
        assert record.data["host"] == "desk.local"
    assert record.data["name"] == "Current name"


async def test_profile_changed_while_selecting_language_reopens_current_identity(physical_flow):
    state = physical_flow
    await submit(state, await start(state), identity())
    language = await submit(state, await reconfigure(state, "user"), identity(follow_ha_language=False))
    assert language["step_id"] == "language"
    other = await reconfigure(state, "user")
    saved = await submit(state, other, identity(profile_id=state.catalog.empty_language))
    assert saved["reason"] == "reconfigure_successful"
    conflict = await submit(state, language, {"language": "it"})
    assert conflict["step_id"] == "user"
    assert conflict["errors"] == {"base": "invalid_phone_configuration"}
    assert physical_record(state).data["profile_id"] == state.catalog.empty_language


@pytest.mark.parametrize("missing", ["resync", "disable_lines", "clear_keys"])
async def test_managed_desk_release_respects_profile_capabilities(managed_desk, missing):
    from custom_components.voip_stack.ha.configuration.physical_phone_validation import async_prepare_account_bindings

    state = managed_desk
    state.catalog.profiles["demo/desk"][0]["capabilities"].pop(missing)
    error = "phone_line_has_keys" if missing == "resync" else f"phone_{missing}_unsupported"
    with pytest.raises(ValueError, match=error):
        await async_prepare_account_bindings(state.lab.hass, state.lab.entry, "481", [])
    assert physical_record(state).data["keys"] == bindings()["keys"]


async def test_manual_editor_has_native_multiple_objects_and_creates_only_inventory(physical_flow):
    state = physical_flow
    before = {endpoint.endpoint_id for endpoint in state.lab.runtime.endpoints.endpoints}
    form = await start(state)
    assert form["type"] == "form" and form["step_id"] == "user"
    created = await submit(state, form, identity())
    assert created["type"] == "abort" and created["reason"] == "phone_configured"
    form = await reconfigure(state, "bindings")
    selectors = {key.schema: value for key, value in form["data_schema"].schema.items()}
    for name in ("lines", "keys"):
        config = selectors[name].serialize()["selector"]["object"]
        assert config["multiple"] is True and config["fields"]
    assert "fixture-owner-secret" not in repr(form)
    result = await submit(state, form, bindings(lines=[
        {"slot": "2", "endpoint_id": "482", "transport": "tcp"},
        {"slot": "1", "endpoint_id": "481", "transport": "udp"},
    ]))
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    data = physical_phone_data(physical_record(state))
    assert [line["slot"] for line in data["lines"]] == ["2", "1"]
    assert data["mac"] == "001122334455" and data["catalog_commit"] == PIN
    assert data["follow_ha_language"] is True and data["language"] == "en"
    assert data["keys"][0]["target"] == "482"
    assert len(data["provisioning_token"]) >= 32
    assert {endpoint.endpoint_id for endpoint in state.lab.runtime.endpoints.endpoints} == before
    state.reload.assert_not_awaited()


@pytest.mark.parametrize("stored_label", [None, "Waveshare S3 Audio"])
async def test_blf_editor_saves_auto_labels_and_keeps_custom_labels_on_reopen(physical_flow, stored_label):
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

    state = physical_flow
    peer = PhoneEndpoint(endpoint_id="direct:ws3", name="Waveshare S3 Audio",
                         kind=EndpointKind.ESPHOME, extension="426")
    state.lab.runtime.endpoints.register(peer)
    form = await binding_editor(state)
    key = {"slot": "1", "line": "1", "function": "blf", "target": peer.endpoint_id}
    saved = await submit(state, form, bindings(keys=[key]))
    assert saved["type"] == "abort" and saved["reason"] == "reconfigure_successful"
    record = physical_record(state)
    assert record.data["keys"] == [{**key, "label": ""}]

    # Reopen both an older key without a label and a stored explicit label over today's limit.
    stored = key if stored_label is None else {**key, "label": stored_label}
    state.lab.hass.config_entries.async_update_subentry(state.lab.entry, record,
        data={**record.data, "keys": [stored]})
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    assert values["keys"][0].get("label", "") == (stored_label or "")
    values["keys"][0]["label"] = "Waveshare S3 Audio"
    invalid = await submit(state, form, values)
    assert invalid["type"] == "form" and invalid["errors"]["base"] == "phone_key_label_too_long"
    assert physical_record(state).data["keys"] == [stored]

    values["keys"][0]["label"] = "Office phone"
    saved = await submit(state, invalid, values)
    assert saved["type"] == "abort" and saved["reason"] == "reconfigure_successful"
    form = await reconfigure(state, "bindings")
    displayed = form["data_schema"]({})["keys"][0]
    assert displayed["target"] == peer.name
    assert displayed["label"] == "Office phone"
    assert physical_record(state).data["keys"] == [{**key, "label": "Office phone"}]


async def test_editor_selects_external_contact_created_through_the_contact_flow(physical_flow):
    state = physical_flow
    created = await state.lab.hass.config_entries.subentries.async_init(
        (state.lab.entry.entry_id, "contact"), context={"source": SOURCE_USER})
    created = await submit(state, created, {"type": "contact"})
    created = await submit(state, created, {"name": "External client", "number": "003905512345"})
    assert created["type"] == "create_entry"
    reference = "contact:" + created["data"]["id"]
    form = await binding_editor(state)
    selectors = {key.schema: value for key, value in form["data_schema"].schema.items()}
    options = selectors["keys"].serialize()["selector"]["object"]["fields"]["target"]["selector"]["select"]["options"]
    assert "External client" in options and reference not in options
    complete = await submit(state, form, bindings(keys=[{"slot": "1", "line": "1",
        "function": "speed_dial", "target": "External client", "label": ""}]))
    assert complete["type"] == "abort" and complete["reason"] == "reconfigure_successful"
    assert physical_phone_data(physical_record(state))["keys"][0]["target"] == reference


async def test_native_speed_dial_lists_the_callable_ring_group_and_provisions_its_number(physical_flow):
    from custom_components.voip_stack.ha.configuration.group_config import group_roster_entries, normalize_group_data
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
    from custom_components.voip_stack.ha.configuration.profile_keys import resolve_phone_keys
    from custom_components.voip_stack.ha.configuration.physical_phone_validation import physical_validation_runtime
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    state = physical_flow
    lab = state.lab
    group = normalize_group_data({"kind": "ring", "name": "Reception ring", "extension": "621"},
                                 identity="cb1234")
    lab.hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(
        subentry_type="group", title=group["name"], unique_id="group:cb1234", data=group))
    disabled = RosterEntry("hidden", name="Disabled group", enabled=False,
                           metadata={"group_type": "ring", "endpoint_kind": "group"})
    group_row, = group_roster_entries(lab.hass, lab.entry)
    lab.runtime.directory = PhoneDirectory([group_row, disabled])
    form = await binding_editor(state)
    key_selector = next(v for k, v in form["data_schema"].schema.items() if k.schema == "keys")
    choices = key_selector.serialize()["selector"]["object"]["fields"]["target"]["selector"]["select"]["options"]
    assert "Reception ring" in choices and "Disabled group" not in choices
    first = lab.runtime.endpoints.require("481")
    instruction = {"function": "Speed dial", "target": "Reception ring"}
    saved = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], {
        "lines": [{"slot": "2", "account_device": first.device_id, "transport": "udp"}],
        "keys": [instruction],
    })
    assert saved["reason"] == "reconfigure_successful"
    phone = physical_phone_data(physical_record(state))
    assert phone["keys"][0]["target"] == group_row.metadata["endpoint_id"]
    assert phone["keys"][0]["line"] == "2"
    runtime = physical_validation_runtime(lab.hass, lab.entry)
    resolved, = resolve_phone_keys(runtime, phone, state.catalog.profiles[PROFILE][0])
    assert resolved["dial_target"] == "621" and resolved["subscription_target"] == ""
    reopened = await reconfigure(state, "bindings")
    assert reopened["data_schema"]({})["keys"][0]["target"] == "Reception ring"


@pytest.mark.parametrize("kind,capability", [("keys", "clear_keys"), ("lines", "disable_lines")])
async def test_removal_is_saved_only_when_the_selected_profile_can_clear_it(physical_flow, kind, capability):
    state = physical_flow
    initial = bindings(lines=[{"slot": "1", "endpoint_id": "481", "transport": "udp"},
                              {"slot": "2", "endpoint_id": "482", "transport": "udp"}])
    form = await binding_editor(state)
    result = await submit(state, form, initial)
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    item = physical_record(state)
    replacement = deepcopy(initial)
    replacement[kind] = [] if kind == "keys" else initial["lines"][:1]
    for supported in (False, True):
        state.catalog.profiles[PROFILE][0]["capabilities"][capability] = supported
        form = await state.lab.hass.config_entries.subentries.async_init(
            (state.lab.entry.entry_id, "physical_phone"),
            context={"source": "reconfigure", "subentry_id": item.subentry_id})
        form = await submit(state, form, {"next_step_id": "user"})
        properties = await submit(state, form, identity(update_profile=supported))
        assert properties["type"] == "abort"
        form = await reconfigure(state, "bindings", item)
        updated = await submit(state, form, replacement)
        if supported:
            assert updated["type"] == "abort" and updated["reason"] == "reconfigure_successful"
            assert state.lab.entry.subentries[item.subentry_id].data[kind] == replacement[kind]
        else:
            assert updated["type"] == "form"
            assert updated["errors"]["base"] == "phone_" + capability + "_unsupported"
            assert state.lab.entry.subentries[item.subentry_id].data[kind] == initial[kind]
            state.lab.hass.config_entries.subentries.async_abort(updated["flow_id"])


async def test_managed_lines_reject_tls_without_a_local_tls_listener(physical_flow):
    from custom_components.voip_stack.ha.configuration.physical_phone import normalize_physical_phone
    from custom_components.voip_stack.ha.configuration.physical_phone_flow import PhysicalPhoneSubentryFlowHandler
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount

    state = physical_flow
    form = await binding_editor(state)
    tls_bindings = bindings(lines=[{"slot": "1", "endpoint_id": "481", "transport": "tls"}])
    with pytest.raises(InvalidData):
        await submit(state, form, tls_bindings)
    selectors = {key.schema: value for key, value in form["data_schema"].schema.items()}
    transport = selectors["lines"].serialize()["selector"]["object"]["fields"]["transport"]
    assert transport["selector"]["select"]["options"] == ["udp", "tcp"]
    with pytest.raises(ValueError, match="invalid_phone_transport"):
        PhysicalPhoneSubentryFlowHandler()._canonical_bindings(tls_bindings)
    assert physical_phone_data(physical_record(state))["lines"] == []

    # Stored/imported data must pass the same guard before generating credentials.
    data = normalize_physical_phone({**identity(), **tls_bindings})
    endpoint = state.lab.runtime.endpoints.get("481")
    state.lab.registrar.update_accounts([SipAccount(endpoint.username, endpoint.name, "fixture-secret")])
    manager = PhysicalPhoneProvisioner(state.lab.hass, state.lab.entry)
    try:
        with pytest.raises(ValueError, match="invalid_phone_transport"):
            await manager.async_context(data, state.catalog.profiles[PROFILE][0])
    finally:
        await manager.async_close()


async def test_discovery_source_user_data_is_initialization_and_token_stays_private(physical_flow):
    state = physical_flow
    form = await start(state, data={"discovery_candidate": {
        "phone_id": "discovered-id", "mac": "00:11:22:33:44:55", "host": "192.0.2.10",
        "vendor": "Fanvil", "model": "X3U Pro", "provisioning_token": "private-discovery-token",
    }})
    assert form["type"] == "form" and form["step_id"] == "user"
    assert "private-discovery-token" not in repr(form)
    form = await submit(state, form, form["data_schema"]({}))
    result = form
    assert result["type"] == "abort" and result["reason"] == "phone_configured"
    saved = physical_phone_data(physical_record(state))
    assert saved["phone_id"] == physical_record(state).subentry_id
    assert saved["phone_id"] != "discovered-id"
    assert saved["provisioning_token"] == "private-discovery-token"
    assert saved["host"] == ""
    assert not any(call[0] == "manifest" and call[2] for call in state.catalog.calls)


@pytest.mark.parametrize("bad", [
    {"lines": [{"slot": "1", "endpoint_id": "481"}, {"slot": "1", "endpoint_id": "482"}]},
    {"lines": [{"slot": "7", "endpoint_id": "481"}]},
    {"lines": [{"slot": "0", "endpoint_id": "481"}]},
    {"lines": [{"slot": "1", "endpoint_id": "browser:missing"}]},
    {"keys": [{"slot": "4", "function": "line", "line": "1"}]},
    {"keys": [{"slot": "1", "function": "line", "line": "2"}]},
    {"keys": [{"slot": "1", "function": "blf", "line": "1", "target": "missing"}]},
    {"keys": [{"slot": "1", "function": "speed_dial", "line": "1", "target": "1" * 32}]},
    {"keys": [{"slot": "1", "function": "line", "line": "1", "label": "x" * 17}]},
])
async def test_binding_validation_uses_profile_and_existing_owners(physical_flow, bad):
    state = physical_flow
    form = await binding_editor(state)
    try:
        result = await submit(state, form, bindings(**bad))
    except InvalidData:
        # Unsupported choices are rejected by the actual native selector schema.
        pass
    else:
        assert result["type"] == "form" and result["step_id"] == "bindings" and result["errors"]
    saved = physical_phone_data(physical_record(state))
    assert saved["lines"] == [] and saved["keys"] == []


async def test_queue_alias_is_saved_as_stable_queue_identity(physical_flow):
    state = physical_flow
    queue = SimpleNamespace(queue_id="stable-queue", name="Support", extension="700", members={"481"})
    state.lab.runtime.queues = SimpleNamespace(resolve=lambda value: queue if value in {queue.queue_id, queue.name} else None)
    form = await binding_editor(state)
    result = await submit(state, form, bindings(keys=[{
        "slot": "2", "function": "queue_login", "line": "1", "target": "Support", "label": "",
    }]))
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    assert physical_phone_data(physical_record(state))["keys"][0]["target"] == queue.queue_id


async def test_direct_number_key_needs_no_target_and_keeps_a_lamp(physical_flow):
    from custom_components.voip_stack.ha.configuration.physical_phone_validation import physical_validation_runtime
    from custom_components.voip_stack.ha.configuration.profile_keys import resolve_phone_keys

    state = physical_flow
    form = await binding_editor(state)
    result = await submit(state, form, {**bindings(), "keys": [{"function": "Use direct number", "label": "Direct"}]})
    assert result["reason"] == "reconfigure_successful"
    phone = physical_phone_data(physical_record(state))
    key, = phone["keys"]
    assert (key["function"], key["target"]) == ("direct_number", "")
    resolved, = resolve_phone_keys(physical_validation_runtime(state.lab.hass, state.lab.entry), phone,
                                   state.catalog.profiles[PROFILE][0])
    assert resolved["dial_target"] == resolved["subscription_target"] == "directnumber"


async def test_queue_keys_can_be_edited_while_the_pbx_is_starting(physical_flow):
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
    from custom_components.voip_stack.ha.configuration.physical_phone_validation import physical_validation_runtime

    lab = physical_flow.lab
    queue = normalize_group_data({"kind": "queue", "name": "Support", "extension": "622", "members": ["481"]},
                                 identity="cb1235")
    lab.hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(
        subentry_type="group", title=queue["name"], unique_id="group:cb1235", data=queue))
    lab.runtime.queues = None
    found = physical_validation_runtime(lab.hass, lab.entry).queues.resolve("cb1235")
    assert found.name == "Support" and found.queue_id == "cb1235"


async def test_language_override_uses_supported_bcp_choice(physical_flow):
    state = physical_flow
    form = await submit(state, await start(state), identity(follow_ha_language=False))
    assert form["step_id"] == "language"
    with pytest.raises(InvalidData):
        await submit(state, form, {"language": "not-a-supported-language"})
    form = await submit(state, form, {"language": "it"})
    assert form["type"] == "abort" and form["reason"] == "phone_configured"
    saved = physical_phone_data(physical_record(state))
    assert saved["language"] == "it" and saved["follow_ha_language"] is False


async def test_unsupported_ha_language_requests_an_explicit_override(physical_flow):
    state = physical_flow
    state.lab.hass.config.language = "nl"
    form = await submit(state, await start(state), identity())
    assert form["step_id"] == "language" and form["errors"]["base"] == "phone_language_unsupported"
    form = await submit(state, form, {"language": "it"})
    assert form["type"] == "abort" and form["reason"] == "phone_configured"
    assert physical_phone_data(physical_record(state))["follow_ha_language"] is False


async def test_profile_without_language_omits_language_only(physical_flow):
    state = physical_flow
    form = await submit(state, await start(state), identity(profile_id=state.catalog.empty_language))
    assert form["type"] == "abort" and form["reason"] == "phone_configured"
    saved = physical_phone_data(physical_record(state))
    assert saved["language"] == "" and saved["follow_ha_language"] is True
    form = await submit(state, await start(state), identity(mac="00:11:22:33:44:66",
        profile_id=state.catalog.empty_language, follow_ha_language=False))
    assert form["step_id"] == "user" and form["errors"]["base"] == "phone_language_unsupported"


@pytest.mark.parametrize("refresh", [False, True])
async def test_reconfigure_preserves_id_token_data_and_pin_unless_explicit(physical_flow, refresh):
    from custom_components.voip_stack.ha.configuration.physical_phone import normalize_physical_phone
    state = physical_flow
    previous = normalize_physical_phone({**identity(), **bindings(), "catalog_commit": PIN})
    previous["future_option"] = "retained"
    item = ConfigSubentry(subentry_type="physical_phone", title=previous["name"], data=previous,
                          unique_id="physical_phone:" + previous["phone_id"])
    state.lab.hass.config_entries.async_add_subentry(state.lab.entry, item)
    state.catalog.commit = NEW_PIN
    form = await state.lab.hass.config_entries.subentries.async_init(
        (state.lab.entry.entry_id, "physical_phone"),
        context={"source": "reconfigure", "subentry_id": item.subentry_id})
    form = await submit(state, form, {"next_step_id": "user"})
    result = await submit(state, form, identity(name="Renamed", update_profile=refresh))
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    saved = physical_phone_data(state.lab.entry.subentries[item.subentry_id])
    assert "phone_id" not in state.lab.entry.subentries[item.subentry_id].data
    assert saved["phone_id"] == previous["phone_id"] and saved["provisioning_token"] == previous["provisioning_token"]
    assert saved["future_option"] == "retained" and saved["name"] == "Renamed"
    assert saved["catalog_commit"] == (NEW_PIN if refresh else PIN)
    state.reload.assert_not_awaited()


async def test_duplicate_mac_rejected_even_for_matching_discovery_identity(physical_flow):
    from custom_components.voip_stack.ha.configuration.physical_phone import normalize_physical_phone
    state = physical_flow
    previous = normalize_physical_phone({**identity(), **bindings(), "catalog_commit": PIN})
    state.lab.hass.config_entries.async_add_subentry(state.lab.entry, ConfigSubentry(
        subentry_type="physical_phone", title=previous["name"], data=previous,
        unique_id="physical_phone:" + previous["phone_id"]))
    form = await start(state, data={"discovery_candidate": {"phone_id": previous["phone_id"],
        "mac": previous["mac"], "provisioning_token": "different-private-token"}})
    result = await submit(state, form, identity())
    assert result["errors"]["base"] == "phone_mac_exists"


async def test_assisted_account_stays_draft_until_final_inventory_validation(physical_flow):
    from custom_components.voip_stack.ha.configuration.physical_phone_flow import CREATE_ACCOUNT
    state = physical_flow
    accounts_before = {item.subentry_id for item in state.lab.entry.subentries.values() if item.subentry_type == "phone"}
    form = await binding_editor(state)
    form = await submit(state, form, bindings(lines=[{"slot": "1", "endpoint_id": CREATE_ACCOUNT}], keys=[]))
    assert form["step_id"] == "account"
    rejected = await submit(state, form, {"name": "New account", "username": "new", "password": "",
        "identity": {"allow_external_calls": False}})
    assert rejected["errors"]["password"] == "phone_password_required"
    form = await submit(state, rejected, {"name": "New account", "username": "new", "password": "fixture-new-secret",
        "extension": "483", "enabled": True, "identity": {"allow_external_calls": False}})
    assert form["step_id"] == "bindings"
    assert {item.subentry_id for item in state.lab.entry.subentries.values() if item.subentry_type == "phone"} == accounts_before
    assert "new" not in state.lab.entry.data.get("external_call_blocked_endpoints", ())
    values = form["data_schema"]({})
    assert "fixture-new-secret" not in repr(values)
    with pytest.raises(InvalidData):
        await submit(state, form, {**values, "keys": [{"slot": "99", "function": "line", "line": "1"}]})
    assert len([item for item in state.lab.entry.subentries.values() if item.subentry_type == "phone"]) == len(accounts_before)
    assert "new" not in state.lab.entry.data.get("external_call_blocked_endpoints", ())
    result = await submit(state, form, {**values, "keys": []})
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    from custom_components.voip_stack.ha.configuration.phone_config import phone_subentry_data
    account = next(phone_subentry_data(item) for item in state.lab.entry.subentries.values()
                   if item.subentry_type == "phone" and item.data["username"] == "new")
    saved = physical_phone_data(physical_record(state))
    assert saved["lines"][0]["endpoint_id"] == account["endpoint_id"]
    assert account["voicemail"] == {"enabled": True, "max_seconds": 180}
    assert account["password"] == "fixture-new-secret"
    assert state.lab.entry.data["external_call_blocked_endpoints"] == ["new"]
    assert "allow_external_calls" not in account and "allow_external_calls" not in saved
    assert "password" not in saved["lines"][0]


async def test_cancelled_inline_account_does_not_leave_external_call_permission(physical_flow):
    from custom_components.voip_stack.ha.configuration.physical_phone_flow import CREATE_ACCOUNT

    state = physical_flow
    form = await binding_editor(state)
    before_data = deepcopy(dict(state.lab.entry.data))
    before_accounts = {row.subentry_id for row in state.lab.entry.subentries.values() if row.subentry_type == "phone"}
    form = await submit(state, form, bindings(lines=[{"slot": "1", "endpoint_id": CREATE_ACCOUNT}], keys=[]))
    form = await submit(state, form, {"name": "Not saved", "username": "not-saved", "password": "fixture-new-secret",
        "identity": {"allow_external_calls": False}})
    assert form["step_id"] == "bindings"
    state.lab.hass.config_entries.subentries.async_abort(form["flow_id"])
    assert state.lab.entry.data == before_data
    assert {row.subentry_id for row in state.lab.entry.subentries.values() if row.subentry_type == "phone"} == before_accounts


async def test_disabling_provisioning_mid_flow_aborts_without_persisting(physical_flow):
    state = physical_flow
    form = await binding_editor(state)
    state.lab.hass.config_entries.async_update_entry(state.lab.entry, data={**state.lab.entry.data,
        "phone_provisioning": {"enabled": False}})
    result = await submit(state, form, bindings())
    assert result["type"] == "abort" and result["reason"] == "phone_provisioning_disabled"


async def test_edit_preserves_valid_language_fallback_after_ha_locale_changes(physical_flow):
    from custom_components.voip_stack.ha.configuration.physical_phone import normalize_physical_phone
    state = physical_flow
    previous = normalize_physical_phone({**identity(), **bindings(), "catalog_commit": PIN, "language": "it"})
    item = ConfigSubentry(subentry_type="physical_phone", title=previous["name"], data=previous,
                          unique_id="physical_phone:" + previous["phone_id"])
    state.lab.hass.config_entries.async_add_subentry(state.lab.entry, item)
    state.lab.hass.config.language = "nl"
    form = await state.lab.hass.config_entries.subentries.async_init(
        (state.lab.entry.entry_id, "physical_phone"),
        context={"source": "reconfigure", "subentry_id": item.subentry_id})
    form = await submit(state, form, {"next_step_id": "user"})
    result = await submit(state, form, identity(name="Renamed"))
    assert result["type"] == "abort"
    saved = state.lab.entry.subentries[item.subentry_id].data
    assert saved["language"] == "it" and saved["follow_ha_language"] is True


@pytest.mark.parametrize("status", ["protocol_verified", "hardware_qualified"])
async def test_verified_catalog_statuses_remain_selectable(physical_flow, status):
    state = physical_flow
    state.catalog.profiles[PROFILE][0]["status"] = status
    form = await submit(state, await start(state), identity())
    assert form["type"] == "abort" and form["reason"] == "phone_configured"
    assert physical_phone_data(physical_record(state))["profile_id"] == PROFILE


def cache_candidate(state, *, vendor="Fanvil", model="X3U Pro"):
    from custom_components.voip_stack.ha.device.physical_phone_discovery import PhoneCandidate
    candidate = PhoneCandidate("", "001122334455", "192.0.2.10", vendor, model)
    state.lab.runtime.physical_phones = SimpleNamespace(catalog=state.catalog)
    state.lab.runtime.phone_discovery = SimpleNamespace(candidates={candidate.mac: candidate}, _closed=False)
    return candidate


async def discover(state, candidate):
    return await state.lab.hass.config_entries.flow.async_init("voip_stack",
        context={"source": SOURCE_INTEGRATION_DISCOVERY}, data={"discovery_candidate": candidate.public()})


@pytest.mark.parametrize("discovered", [False, True])
async def test_provisioning_link_uses_public_inventory_id_in_every_language(physical_flow, discovered):
    from homeassistant.helpers.translation import async_get_translations

    state = physical_flow
    hass = state.lab.hass
    if discovered:
        preview = await discover(state, cache_candidate(state))
        form = await hass.config_entries.flow.async_configure(preview["flow_id"], {})
        saved = await hass.config_entries.flow.async_configure(form["flow_id"], form["data_schema"]({}))
    else:
        form = await start(state)
        saved = await submit(state, form, identity(advanced={
            "admin_username": "fixture-user", "admin_password": "fixture-password",
        }))
    assert saved["reason"] == "phone_configured"
    item = physical_record(state)
    phone = physical_phone_data(item)
    path = "/voip-stack-provisioning/" + phone["phone_id"]
    menu = await hass.config_entries.subentries.async_init(
        (state.lab.entry.entry_id, "physical_phone"),
        context={"source": "reconfigure", "subentry_id": item.subentry_id})
    assert menu["menu_options"] == ["user", "bindings"]
    editor = await submit(state, menu, {"next_step_id": "bindings"})
    updated = await submit(state, editor, editor["data_schema"]({}))
    assert updated["reason"] == "reconfigure_successful"
    for result in (saved, menu, updated):
        assert result["description_placeholders"] == {"provisioning_panel_url": path}
        assert phone["provisioning_token"] not in repr(result)
        assert "fixture-password" not in repr(result) and "/api/voip/" not in repr(result)
    for language in ("ar", "cs", "de", "en", "fr", "it", "pt-BR"):
        subentries = await async_get_translations(hass, language, "config_subentries", {"voip_stack"})
        prefix = "component.voip_stack.config_subentries.physical_phone."
        configured = subentries[prefix + "abort.phone_configured"]
        if discovered:
            config = await async_get_translations(hass, language, "config", {"voip_stack"})
            configured = config["component.voip_stack.config.abort.phone_configured"]
        for result, template in (
            (saved, configured),
            (menu, subentries[prefix + "step.reconfigure.description"]),
            (updated, subentries[prefix + "abort.reconfigure_successful"]),
        ):
            text = template.format_map(result["description_placeholders"])
            assert text.count(f"]({path})") == 1


async def test_provisioning_menu_and_device_share_the_escaped_inventory_route(physical_flow):
    from homeassistant.helpers import device_registry as dr
    from custom_components.voip_stack.ha.configuration.physical_phone import (
        normalize_physical_phone, sync_physical_phone_devices,
    )

    hass, entry = physical_flow.lab.hass, physical_flow.lab.entry
    data = normalize_physical_phone({**identity(), "catalog_commit": PIN})
    record = ConfigSubentry(subentry_type="physical_phone", title=data["name"], data=data,
                            unique_id="physical_phone:desk /1)?#")
    hass.config_entries.async_add_subentry(entry, record)
    sync_physical_phone_devices(hass, entry)
    device = dr.async_get(hass).async_get_device_by_identifier(("voip_stack", record.unique_id), entry.entry_id)
    menu = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "physical_phone"),
        context={"source": "reconfigure", "subentry_id": record.subentry_id})
    route = "voip-stack-provisioning/desk%20%2F1%29%3F%23"
    assert menu["description_placeholders"] == {"provisioning_panel_url": "/" + route}
    assert device.configuration_url == "homeassistant://" + route
    hass.config_entries.subentries.async_abort(menu["flow_id"])


async def test_main_native_discovery_reuses_editor_without_child_flow_or_second_pbx(physical_flow):
    state = physical_flow
    candidate = cache_candidate(state)
    assert "provisioning_token" not in candidate.public() and "token" not in candidate.public()
    result = await discover(state, candidate)
    assert result["type"] == "form" and result["step_id"] == "phone_discovered"
    assert not state.catalog.calls and candidate.native_subentry is None and not candidate.token
    result = await state.lab.hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] == "form" and result["step_id"] == "phone_user"
    from homeassistant.helpers.translation import async_get_translations

    for language in ("en", "it", "cs", "de", "pt-BR"):
        translations = await async_get_translations(state.lab.hass, language, "config", {"voip_stack"})
        description = translations["component.voip_stack.config.step.phone_user.description"]
        assert description.format_map(result.get("description_placeholders") or {})
    assert candidate.token not in repr(result)
    assert not state.lab.hass.config_entries.subentries.async_progress()
    created = await state.lab.hass.config_entries.flow.async_configure(result["flow_id"], result["data_schema"]({}))
    assert created["type"] == "abort" and created["reason"] == "phone_configured"
    physical = next(item for item in state.lab.entry.subentries.values() if item.subentry_type == "physical_phone")
    assert physical_phone_data(physical)["phone_id"] == candidate.phone_id
    assert physical.data["provisioning_token"] == candidate.token
    assert physical.data["lines"] == []
    assert len([entry for entry in state.lab.hass.config_entries.async_entries("voip_stack")
                if entry.source != SOURCE_IGNORE]) == 1


async def test_confirming_native_dhcp_card_arms_bounded_enrollment_for_that_phone(physical_flow):
    from homeassistant.config_entries import SOURCE_DHCP
    from custom_components.voip_stack.ha.device.physical_phone_discovery import PhoneDiscovery
    from .test_physical_phone_dhcp_ha import HOST, MAC, info, native_cache

    state = physical_flow
    profile = {**deepcopy(state.catalog.profiles[PROFILE][0]), "id": "snom/360", "vendor": "snom", "model": "360"}
    state.catalog.profiles[profile["id"]] = (profile, {})
    state.catalog.manifest["profiles"].append(profile)
    lab = state.lab
    lab.runtime.phone_discovery = PhoneDiscovery(lab.hass, lab.entry)
    watcher = native_cache(lab)
    watcher.async_process_client(HOST, "snom360", MAC)
    flow = lab.hass.config_entries.flow
    try:
        preview = await flow.async_init("voip_stack", context={"source": SOURCE_DHCP}, data=info())
        assert preview["step_id"] == "phone_discovered"
        editor = await flow.async_configure(preview["flow_id"], {})
        assert editor["step_id"] == "phone_user"
        assert all(s.subentry_type != "physical_phone" for s in lab.entry.subentries.values())
        created = await flow.async_configure(editor["flow_id"], editor["data_schema"]({}))
        assert created["reason"] == "phone_configured"
        saved = physical_record(state)
        assert saved.data["pnp_enrollment"]["host"] == HOST
        assert saved.data["host"] == "" and saved.data["profile_id"] == "snom/360"
    finally:
        await lab.runtime.phone_discovery.async_close()
        lab.runtime.phone_discovery = None


@pytest.mark.parametrize("enabled", [False, True])
async def test_discovery_preview_is_informative_without_catalog_or_credentials(physical_flow, enabled):
    state = physical_flow
    state.lab.hass.config_entries.async_update_entry(state.lab.entry, data={**state.lab.entry.data,
        "phone_provisioning": {"enabled": enabled}})
    candidate = cache_candidate(state, vendor="snom", model="snom360")
    before = set(state.lab.entry.subentries)
    preview = await discover(state, candidate)
    assert preview["type"] == "form" and preview["step_id"] == "phone_discovered"
    assert preview["data_schema"]({}) == {} and not preview["errors"]
    assert preview["description_placeholders"] == {
        "name": "Snom 360", "mac": "00:11:22:33:44:55", "host": "192.0.2.10",
        "vendor": "snom", "model": "snom360"}
    pending = state.lab.hass.config_entries.flow.async_get(preview["flow_id"])
    assert pending["context"]["title_placeholders"] == {"name": "Snom 360"}
    assert candidate.native_subentry is None and not candidate.phone_id and not candidate.token
    assert not state.catalog.calls and set(state.lab.entry.subentries) == before
    assert state.lab.entry.data["phone_provisioning"]["enabled"] is enabled
    assert not state.lab.hass.config_entries.subentries.async_progress()


async def test_disabled_preview_can_continue_after_separate_provisioning_opt_in(physical_flow):
    state = physical_flow
    state.lab.hass.config_entries.async_update_entry(state.lab.entry, data={**state.lab.entry.data,
        "phone_provisioning": {"enabled": False}})
    candidate = cache_candidate(state)
    preview = await discover(state, candidate)
    blocked = await state.lab.hass.config_entries.flow.async_configure(preview["flow_id"], {})
    assert blocked["type"] == "form" and blocked["step_id"] == "phone_discovered"
    assert blocked["errors"] == {"base": "phone_provisioning_disabled"}
    assert not state.lab.entry.data["phone_provisioning"]["enabled"]
    assert candidate.native_subentry is None and not state.catalog.calls
    state.lab.hass.config_entries.async_update_entry(state.lab.entry, data={**state.lab.entry.data,
        "phone_provisioning": {"enabled": True}})
    editor = await state.lab.hass.config_entries.flow.async_configure(blocked["flow_id"], {})
    assert editor["type"] == "form" and editor["step_id"] == "phone_user"
    assert candidate.native_subentry is not None and candidate.token
    assert state.catalog.calls == [("manifest", "", False)]
    assert candidate.token not in repr(editor)


@pytest.mark.parametrize("change", ["disabled", "removed", "expired", "replaced"])
async def test_discovery_rechecks_live_candidate_before_entering_editor(physical_flow, change):
    state = physical_flow
    candidate = cache_candidate(state)
    before = set(state.lab.entry.subentries)
    preview = await discover(state, candidate)
    if change == "disabled":
        state.lab.hass.config_entries.async_update_entry(state.lab.entry, data={**state.lab.entry.data,
            "phone_provisioning": {"enabled": True, "discovery_enabled": False}})
    elif change == "removed":
        state.lab.runtime.phone_discovery.candidates.clear()
    elif change == "expired":
        candidate.seen -= 86400
    else:
        state.lab.runtime.phone_discovery = None
    result = await state.lab.hass.config_entries.flow.async_configure(preview["flow_id"], {})
    assert result["type"] == "abort" and result["reason"] == "phone_discovery_expired"
    assert candidate.native_subentry is None and not state.catalog.calls
    assert set(state.lab.entry.subentries) == before


@pytest.mark.parametrize("change", ["disabled", "removed", "provisioning_disabled", "changed_mac"])
async def test_discovery_editor_rechecks_candidate_before_saving(physical_flow, change):
    state = physical_flow
    candidate = cache_candidate(state)
    before = set(state.lab.entry.subentries)
    preview = await discover(state, candidate)
    editor = await state.lab.hass.config_entries.flow.async_configure(preview["flow_id"], {})
    values = editor["data_schema"]({})
    reason = "phone_discovery_expired"
    if change == "disabled":
        state.lab.hass.config_entries.async_update_entry(state.lab.entry, data={**state.lab.entry.data,
            "phone_provisioning": {"enabled": True, "discovery_enabled": False}})
    elif change == "removed":
        state.lab.runtime.phone_discovery.candidates.clear()
    elif change == "provisioning_disabled":
        state.lab.hass.config_entries.async_update_entry(state.lab.entry, data={**state.lab.entry.data,
            "phone_provisioning": {"enabled": False}})
        reason = "phone_provisioning_disabled"
    else:
        values["mac"] = "00:11:22:33:44:66"
        reason = "invalid_phone_discovery"
    result = await state.lab.hass.config_entries.flow.async_configure(editor["flow_id"], values)
    assert result["type"] == "abort" and result["reason"] == reason
    assert set(state.lab.entry.subentries) == before
    assert not any(call[0] == "profile" for call in state.catalog.calls)


async def test_discovery_candidate_removed_during_catalog_await_is_not_committed(physical_flow, monkeypatch):
    state = physical_flow
    candidate = cache_candidate(state)
    before = set(state.lab.entry.subentries)
    preview = await discover(state, candidate)
    editor = await state.lab.hass.config_entries.flow.async_configure(preview["flow_id"], {})
    original = state.catalog.async_profile
    async def load_then_expire(*args, **kwargs):
        result = await original(*args, **kwargs)
        state.lab.runtime.phone_discovery.candidates.clear()
        return result
    monkeypatch.setattr(state.catalog, "async_profile", load_then_expire)
    result = await state.lab.hass.config_entries.flow.async_configure(editor["flow_id"], editor["data_schema"]({}))
    assert result["type"] == "abort" and result["reason"] == "phone_discovery_expired"
    assert set(state.lab.entry.subentries) == before


@pytest.mark.parametrize("override", ["", "desk-admin.local"])
async def test_manual_matching_mac_keeps_native_identity_and_only_stores_explicit_host(physical_flow, override):
    state = physical_flow
    candidate = cache_candidate(state)
    form = await start(state)
    assert candidate.native_subentry is None and not candidate.phone_id and not candidate.token
    result = await submit(state, form, identity(advanced={"host": override}))
    assert result["type"] == "abort" and result["reason"] == "phone_configured"
    saved = physical_record(state)
    assert candidate.native_subentry is not None and saved.subentry_id == candidate.phone_id
    assert saved.data["provisioning_token"] == candidate.token and saved.data["host"] == override


@pytest.mark.parametrize(("vendor", "model", "matches"), [
    ("snom", "snom360", True), ("Snom", "360", True),
    ("snom", "snom3600", False), ("snom", "snomD360", False), ("other", "360", False),
])
async def test_discovery_model_preselection_requires_exact_verified_vendor_and_model(
    physical_flow, vendor, model, matches
):
    state = physical_flow
    profile = {**deepcopy(state.catalog.profiles[PROFILE][0]), "id": "snom/360", "vendor": "snom", "model": "360"}
    state.catalog.profiles[profile["id"]] = (profile, {})
    state.catalog.manifest["profiles"].append(profile)
    candidate = cache_candidate(state, vendor=vendor, model=model)
    preview = await discover(state, candidate)
    editor = await state.lab.hass.config_entries.flow.async_configure(preview["flow_id"], {})
    profile_field = next(key for key in editor["data_schema"].schema if key.schema == "profile_id")
    selector = editor["data_schema"].schema[profile_field]
    assert {"value": "snom/360", "label": "Snom 360"} in selector.config["options"]
    if matches:
        assert editor["data_schema"]({})["profile_id"] == "snom/360"
        assert editor["data_schema"]({})["name"] == "Snom 360"
    else:
        assert profile_field.default is vol.UNDEFINED
    assert state.catalog.calls == [("manifest", "", False)]


@pytest.mark.parametrize(("vendor", "model", "duplicate", "expected"), [
    ("demo", "DeskRev2", False, "demo/desk-2024"),
    ("Demo", "Demo Desk Rev 2", False, "demo/desk-2024"),
    ("demo", "DeskRev2", True, None),
    ("other", "DeskRev2", False, None),
    ("demo", "DeskRev20", False, None),
    ("yealink", "SIP-T54W", False, "yealink/t54w"),
    ("snom", "PA1+", False, "snom/pa1plus"),
    ("snom", "PA1", False, None),
])
async def test_discovery_uses_unique_profile_aliases(physical_flow, vendor, model, duplicate, expected):
    state = physical_flow
    spec = {"method": "sip_check_sync", "standby_registration": True,
            "user_agent": "Demo", "models": ["DeskRev2"]}
    profile = {"id": "demo/desk-2024", "vendor": "demo", "model": "Desk 2024",
               "catalog_origin": "desk_profiles", "catalog_revision": "a" * 64,
               "status": "software_validated", "capabilities": {"resync": spec}}
    rows = state.catalog.manifest["profiles"]
    rows.append(profile)
    if duplicate:
        rows.append({**profile, "id": "demo/other", "model": "Desk 2025"})
    for brand, code in (("yealink", "t54w"), ("snom", "pa1plus")):
        rows.append({"vendor": brand, "id": f"{brand}/{code}", "model": code, "status": "software_validated"})
    candidate = cache_candidate(state, vendor=vendor, model=model)
    preview = await discover(state, candidate)
    editor = await state.lab.hass.config_entries.flow.async_configure(preview["flow_id"], {})
    field = next(field for field in editor["data_schema"].schema if field.schema == "profile_id")
    assert (field.default() if field.default is not vol.UNDEFINED else None) == expected


@pytest.mark.parametrize("remove", ["device", "subentry"])
async def test_native_deletion_of_a_discovered_handset_preserves_pbx_and_accounts(
    phone_lab, request, hass_ws_client, remove,
):
    from homeassistant import config_entries
    from homeassistant.components import websocket_api
    from homeassistant.components.config import config_entries as entries_api, device_registry as devices_api
    from homeassistant.helpers import device_registry as dr
    from custom_components.voip_stack.ha.configuration.physical_phone import sync_physical_phone_devices

    hass, entry = phone_lab.hass, phone_lab.entry
    client = await hass_ws_client(hass)
    state = request.getfixturevalue("physical_flow")
    accounts = dict(entry.subentries)
    assert any(row.subentry_type == "phone" for row in accounts.values())
    candidate = cache_candidate(state)
    preview = await discover(state, candidate)
    flow = hass.config_entries.flow
    editor = await flow.async_configure(preview["flow_id"], {})
    assert (await flow.async_configure(editor["flow_id"], editor["data_schema"]({})))["reason"] == "phone_configured"
    record = physical_record(state)
    sync_physical_phone_devices(hass, entry)
    registry = dr.async_get(hass)
    device = registry.async_get_device_by_identifier(("voip_stack", record.unique_id), entry.entry_id)
    assert device.config_entry_id == entry.entry_id and device.config_subentry_id == record.subentry_id
    entry.supports_remove_device = await config_entries.support_remove_from_device(hass, entry.domain)
    assert entry.supports_remove_device
    try:
        if remove == "device":
            websocket_api.async_register_command(hass, devices_api.websocket_remove_device)
            command = {"type": "config/device_registry/remove", "device_id": device.id}
        else:
            websocket_api.async_register_command(hass, entries_api.config_subentry_delete)
            command = {"type": "config_entries/subentries/delete", "entry_id": entry.entry_id,
                       "subentry_id": record.subentry_id}
        await client.send_json({"id": 1, **command})
        assert (await client.receive_json())["success"]
        await hass.async_block_till_done()
        assert hass.config_entries.async_get_entry(entry.entry_id) is entry
        assert dict(entry.subentries) == accounts and not registry.async_get(device.id)
    finally:
        await client.close()


async def test_native_ignore_keeps_inventory_and_accounts_unmodified(physical_flow):
    state = physical_flow
    candidate = cache_candidate(state)
    before = set(state.lab.entry.subentries)
    discovered = await state.lab.hass.config_entries.flow.async_init("voip_stack",
        context={"source": SOURCE_INTEGRATION_DISCOVERY}, data={"discovery_candidate": candidate.public()})
    assert discovered["type"] == "form"
    ignored = await state.lab.hass.config_entries.flow.async_init("voip_stack", context={"source": SOURCE_IGNORE},
        data={"unique_id": "physical_phone:" + candidate.mac, "title": "Discovered phone"})
    assert ignored["type"] == "create_entry" and ignored["result"].source == SOURCE_IGNORE
    result = await state.lab.hass.config_entries.flow.async_init("voip_stack",
        context={"source": SOURCE_INTEGRATION_DISCOVERY}, data={"discovery_candidate": candidate.public()})
    assert result["type"] == "abort" and result["reason"] == "already_configured"
    assert set(state.lab.entry.subentries) == before
    assert not state.catalog.calls and candidate.native_subentry is None and not candidate.token


async def test_main_opt_out_and_provisioning_error_have_no_catalog_io_or_reload(physical_flow):
    from custom_components.voip_stack.config_flow import VoipStackConfigFlow
    state = physical_flow
    state.lab.hass.config_entries.async_update_entry(state.lab.entry, data={**state.lab.entry.data,
        "phone_provisioning": {"enabled": False}})
    assert "physical_phone" not in VoipStackConfigFlow.async_get_supported_subentry_types(state.lab.entry)
    form = await state.lab.hass.config_entries.flow.async_init("voip_stack",
        context={"source": "reconfigure", "entry_id": state.lab.entry.entry_id})
    assert "phone_provisioning" in form["menu_options"]
    form = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"], {"next_step_id": "phone_provisioning"})
    assert form["step_id"] == "phone_provisioning" and not state.catalog.calls
    rejected = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"], {
        "enabled": True, "base_url": "http://ha.example.test", "allow_insecure_http": False})
    assert rejected["errors"]["base"] == "phone_provisioning_url_invalid" and not state.catalog.calls
    result = await state.lab.hass.config_entries.flow.async_configure(rejected["flow_id"], {
        "enabled": False, "base_url": "", "allow_insecure_http": False})
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    assert not state.catalog.calls
    state.reload.assert_not_awaited()


@pytest.mark.parametrize("enabled", [False, True])
async def test_discovery_preference_only_does_not_validate_url_or_load_catalog(physical_flow, monkeypatch, enabled):
    state = physical_flow
    config = {"enabled": enabled, "base_url": "", "allow_insecure_http": False}
    state.lab.hass.config_entries.async_update_entry(state.lab.entry, data={**state.lab.entry.data,
        "phone_provisioning": config})
    validate_url = Mock(side_effect=AssertionError("discovery must not validate a provisioning URL"))
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.physical_phone.provisioning_base_url", validate_url)
    form = await state.lab.hass.config_entries.flow.async_init("voip_stack",
        context={"source": "reconfigure", "entry_id": state.lab.entry.entry_id})
    form = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"],
        {"next_step_id": "phone_provisioning"})
    values = form["data_schema"]({})
    assert values["discovery_enabled"] is True
    result = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"],
        {**values, "discovery_enabled": False})
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    assert state.lab.entry.data["phone_provisioning"] == {**config, "discovery_enabled": False}
    assert not state.catalog.calls
    validate_url.assert_not_called()


async def test_main_enable_reports_catalog_failure_without_persisting(physical_flow, monkeypatch):
    state = physical_flow
    monkeypatch.setattr(state.catalog, "async_manifest", AsyncMock(side_effect=ValueError("invalid_fixture_catalog")))
    before = dict(state.lab.entry.data)
    form = await state.lab.hass.config_entries.flow.async_init("voip_stack",
        context={"source": "reconfigure", "entry_id": state.lab.entry.entry_id})
    form = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"], {"next_step_id": "phone_provisioning"})
    result = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"], {
        "enabled": True, "base_url": "https://ha.example.test", "allow_insecure_http": False})
    assert result["type"] == "form" and result["errors"]["base"] == "phone_catalog_unavailable"
    assert dict(state.lab.entry.data) == before


@pytest.mark.parametrize(("base_url", "allow_http"), [
    ("", True), ("https://phone-access.example.test", False),
])
async def test_main_enable_resolves_provisional_url_before_catalog_and_accepts_correction(
    physical_flow, base_url, allow_http
):
    """The actual HA URL owner, rather than saved settings, validates the draft."""
    state = physical_flow
    state.lab.hass.config.internal_url = "http://ha.example.test:8123"
    state.lab.hass.config.external_url = None
    state.lab.hass.config.api = None
    state.lab.hass.config_entries.async_update_entry(state.lab.entry, data={**state.lab.entry.data,
        "phone_provisioning": {"enabled": False, "base_url": "https://previous.example.test"}})
    before = deepcopy(dict(state.lab.entry.data))
    form = await state.lab.hass.config_entries.flow.async_init("voip_stack",
        context={"source": "reconfigure", "entry_id": state.lab.entry.entry_id})
    form = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"],
        {"next_step_id": "phone_provisioning"})
    rejected = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"], {
        "enabled": True, "base_url": "", "allow_insecure_http": False})
    assert rejected["type"] == "form"
    assert rejected["errors"] == {"base": "phone_provisioning_url_unavailable"}
    assert dict(state.lab.entry.data) == before and not state.catalog.calls
    corrected = await state.lab.hass.config_entries.flow.async_configure(rejected["flow_id"], {
        "enabled": True, "base_url": base_url, "allow_insecure_http": allow_http})
    assert corrected["type"] == "abort" and corrected["reason"] == "reconfigure_successful"
    assert state.lab.entry.data["phone_provisioning"] == {
        "enabled": True, "discovery_enabled": True, "base_url": base_url, "allow_insecure_http": allow_http}
    assert state.catalog.calls == [("manifest", "", False)]
    state.reload.assert_not_awaited()


@pytest.mark.parametrize("url", [
    "https://ha.example.test:invalid", "https://[broken", "https://ha.example.test:0",
    "https://private-user:private-password@ha.example.test", "https://ha.example.test/?private=query",
])
async def test_main_enable_rejects_malformed_url_without_disclosing_it_or_loading_catalog(physical_flow, url):
    state = physical_flow
    before = deepcopy(dict(state.lab.entry.data))
    form = await state.lab.hass.config_entries.flow.async_init("voip_stack",
        context={"source": "reconfigure", "entry_id": state.lab.entry.entry_id})
    form = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"],
        {"next_step_id": "phone_provisioning"})
    result = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"], {
        "enabled": True, "base_url": url, "allow_insecure_http": True})
    assert result["errors"] == {"base": "phone_provisioning_url_invalid"}
    assert not state.catalog.calls and dict(state.lab.entry.data) == before


async def test_main_discovery_requires_the_current_cached_candidate(physical_flow):
    state = physical_flow
    candidate = cache_candidate(state)
    state.lab.runtime.phone_discovery.candidates.clear()
    result = await state.lab.hass.config_entries.flow.async_init("voip_stack",
        context={"source": SOURCE_INTEGRATION_DISCOVERY}, data={"discovery_candidate": candidate.public()})
    assert result["type"] == "abort" and result["reason"] == "phone_discovery_expired"


async def test_main_user_still_enforces_one_pbx(physical_flow):
    state = physical_flow
    result = await state.lab.hass.config_entries.flow.async_init("voip_stack", context={"source": SOURCE_USER})
    # Adding again never offers a second PBX, only the devices of the existing phonebook.
    assert (result["type"], result["step_id"]) == ("form", "contacts")
    assert len([entry for entry in state.lab.hass.config_entries.async_entries("voip_stack")
                if entry.source != SOURCE_IGNORE]) == 1


async def test_ignored_discovery_metadata_is_not_the_parent_pbx(physical_flow, monkeypatch):
    from custom_components.voip_stack.config_flow import VoipStackConfigFlow
    from pytest_homeassistant.common import MockConfigEntry
    state = physical_flow
    ignored = MockConfigEntry(domain="voip_stack", source=SOURCE_IGNORE,
                              unique_id="physical_phone:ignored", data={})
    ignored.add_to_hass(state.lab.hass)
    flow = VoipStackConfigFlow()
    flow.hass = state.lab.hass
    flow.context = {"source": SOURCE_USER}
    # Both are actual HA entries; force metadata-first enumeration to exercise
    # the integration's parent-selection predicate independently of insertion order.
    monkeypatch.setattr(flow, "_async_current_entries", lambda: [ignored, state.lab.entry])
    assert flow._current_entry() is state.lab.entry


async def test_main_adapter_language_and_account_keep_one_editor_draft(physical_flow):
    from custom_components.voip_stack.ha.configuration.physical_phone_flow import CREATE_ACCOUNT
    from custom_components.voip_stack.ha.configuration.phone_config import phone_subentry_data
    state = physical_flow
    candidate = cache_candidate(state)
    form = await state.lab.hass.config_entries.flow.async_init("voip_stack",
        context={"source": SOURCE_INTEGRATION_DISCOVERY}, data={"discovery_candidate": candidate.public()})
    assert form["step_id"] == "phone_discovered"
    form = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"], {})
    assert form["step_id"] == "phone_user"
    form = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"],
        form["data_schema"]({"advanced": {"follow_ha_language": False}}))
    assert form["step_id"] == "phone_language"
    result = await state.lab.hass.config_entries.flow.async_configure(form["flow_id"], {"language": "it"})
    assert result["type"] == "abort" and result["reason"] == "phone_configured"
    physical = physical_phone_data(physical_record(state))
    assert physical["phone_id"] == candidate.phone_id and physical["provisioning_token"] == candidate.token
    assert physical["language"] == "it" and physical["follow_ha_language"] is False

    # Adoption is finished. Advanced line/account editing keeps its own staged
    # account until the same physical inventory passes final validation.
    form = await reconfigure(state, "bindings")
    account_ids = {item.subentry_id for item in state.lab.entry.subentries.values() if item.subentry_type == "phone"}
    form = await submit(state, form, {"lines": [{"slot": "1", "endpoint_id": CREATE_ACCOUNT}], "keys": []})
    assert form["step_id"] == "account"
    form = await submit(state, form, {"name": "Discovery line", "username": "discovery-line", "password": "fixture-draft-secret",
                "extension": "484", "enabled": True})
    assert form["step_id"] == "bindings"
    assert {item.subentry_id for item in state.lab.entry.subentries.values() if item.subentry_type == "phone"} == account_ids
    result = await submit(state, form, form["data_schema"]({}))
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    physical = physical_phone_data(physical_record(state))
    account = next(phone_subentry_data(item) for item in state.lab.entry.subentries.values()
                   if item.subentry_type == "phone" and item.data["username"] == "discovery-line")
    assert physical["phone_id"] == candidate.phone_id and physical["provisioning_token"] == candidate.token
    assert physical["lines"][0]["endpoint_id"] == account["endpoint_id"]
    assert not state.lab.hass.config_entries.subentries.async_progress()
    state.reload.assert_not_awaited()


async def test_device_fields_reopen_with_registry_choices_and_store_canonical_ids(physical_flow):
    state = physical_flow
    initial = await start(state)
    model = next(value for field, value in initial["data_schema"].schema.items() if field.schema == "profile_id")
    assert {"value": PROFILE, "label": "Fanvil X3U Pro"} in model.config["options"]
    await submit(state, initial, identity())
    form = await reconfigure(state, "bindings")
    fields = {field.schema: selector.config for field, selector in form["data_schema"].schema.items()}
    for kind, device_field in (("lines", "account_device"), ("keys", "target_device")):
        device = fields[kind]["fields"][device_field]["selector"]
        assert device.selector_type == "device"
        assert device.config["filter"] == [{"integration": "voip_stack", "manufacturer": "VoIP Stack",
                                            "model": "SIP account", "model_id": "sip_account"}]
    office = state.lab.runtime.endpoints.get("482").device_id
    front = state.lab.runtime.endpoints.get("481").device_id
    selected = {
        "lines": [{"slot": "1", "account_device": front, "transport": "udp"}],
        "keys": [{"slot": "2", "function": "Phone status (BLF)", "line": "1", "target_device": office}],
    }
    result = await state.lab.hass.config_entries.subentries.async_configure(form["flow_id"], selected)
    assert result["reason"] == "reconfigure_successful"
    saved = physical_record(state)
    assert saved.data["lines"] == [{"slot": "1", "endpoint_id": "481", "transport": "udp"}]
    assert saved.data["keys"][0]["target"] == "482"
    assert saved.data["keys"][0]["function"] == "blf"
    assert saved.data["catalog_commit"] == PIN
    form = await reconfigure(state, "bindings")
    values = form["data_schema"]({})
    assert values["lines"] == selected["lines"]
    assert values["keys"][0] == {**selected["keys"][0], "label": "", "_original_slot": "2"}
    values["keys"][0]["target_device"] = front
    await state.lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert physical_record(state).data["keys"][0]["target"] == "481"
    state.reload.assert_not_awaited()


async def test_unmapped_line_account_form_value_is_rejected_without_saving(physical_flow):
    state = physical_flow
    form = await binding_editor(state)
    before = deepcopy(dict(physical_record(state).data))
    try:
        result = await submit(state, form, {'lines': [{'slot': '1', 'endpoint_id': 'Unlisted (999)', 'transport': 'udp'}], 'keys': []})
    except InvalidData:
        pass
    else:
        assert result['type'] == 'form' and result['errors']['base'] == 'invalid_phone_bindings'
    assert physical_record(state).data == before
    state.reload.assert_not_awaited()


async def test_esphome_line_is_a_blf_target_and_preserves_its_own_credential(physical_flow):
    from custom_components.voip_stack.ha.device.esphome_provisioning import EspHomeProvisioner
    from .test_managed_phones_ha import account_service_device, phone_record

    state = physical_flow
    lab = state.lab
    owner = lab.runtime.phone_provisioning = EspHomeProvisioner(lab.hass, lab.entry)
    await owner.async_sync()
    phone = phone_record(lab)
    service = account_service_device(lab)
    initial = await start(state)
    await submit(state, initial, identity())
    form = await reconfigure(state, "bindings")
    fields = {field.schema: selector.config["fields"] for field, selector in form["data_schema"].schema.items()}
    line_models = {f["model_id"] for f in fields["lines"]["account_device"]["selector"].config["filter"]}
    blf_models = {f["model_id"] for f in fields["keys"]["target_device"]["selector"].config["filter"]}
    assert line_models == {"sip_account", "esphome_sip_account"}
    assert blf_models == {"sip_account", "esphome_sip_account"}
    front = lab.runtime.endpoints.require("481").device_id
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], {
        "lines": [{"slot": "1", "account_device": front, "transport": "udp"}],
        "keys": [{"slot": "2", "function": "Phone status (BLF)", "line": "1", "target_device": service.id}],
    })
    assert result["reason"] == "reconfigure_successful"
    assert physical_record(state).data["keys"][0]["target"] == phone.endpoint_id
    assert phone_record(lab) == phone


async def test_account_without_a_registry_device_uses_its_name_in_the_form(physical_flow):
    from custom_components.voip_stack.ha.configuration.phone_config import (
        _add_phone_subentry, sip_account_phone_data, sync_registry_from_entry,
    )
    state = physical_flow
    account = sip_account_phone_data({'username': 'guest-alpha', 'password': 'fixture-guest-secret',
        'display_name': 'Guest desk'}, endpoint_id='sip:guest')
    _add_phone_subentry(state.lab.hass, state.lab.entry, data=account, title='Guest desk')
    sync_registry_from_entry(state.lab.hass, state.lab.entry)
    form = await binding_editor(state)
    line_selector = next(value for key, value in form['data_schema'].schema.items() if key.schema == 'lines')
    choices = line_selector.config['fields']['endpoint_id']['selector'].config['options']
    assert 'Guest desk' in choices and 'guest-alpha' not in str(choices)
    result = await submit(state, form, {'lines': [{'slot': '1', 'endpoint_id': 'Guest desk'}], 'keys': []})
    assert result['type'] == 'abort' and result['reason'] == 'reconfigure_successful'
    assert physical_record(state).data['lines'][0]['endpoint_id'] == 'guest-alpha'
    assert 'fixture-guest-secret' not in repr(form)


async def test_single_position_edits_devices_inline_and_clears_only_supported_assignments(physical_flow):
    from homeassistant.helpers.data_entry_flow import FlowManagerIndexView

    state = physical_flow
    profile = "fanvil/h2u-v2"
    caps = state.catalog.profiles[profile][0]["capabilities"]
    result = await submit(state, await start(state), identity(profile_id=profile))
    assert result["reason"] == "phone_configured"
    form = await reconfigure(state, "bindings")
    front = state.lab.runtime.endpoints.get("481").device_id
    office = state.lab.runtime.endpoints.get("482").device_id
    chosen = {"line": {"account_device": front}, "key": {"function": "blf", "target_device": office}}
    result = await state.lab.hass.config_entries.subentries.async_configure(form["flow_id"], chosen)
    assert result["reason"] == "reconfigure_successful"
    saved = physical_record(state)
    assert saved.data["lines"] == [{"slot": "1", "endpoint_id": "481", "transport": "udp"}]
    assert saved.data["keys"] == [{"slot": "1", "line": "1", "function": "blf", "target": "482", "label": ""}]
    form = await reconfigure(state, "bindings")
    serialized = FlowManagerIndexView(state.lab.hass.config_entries.subentries)._prepare_result_json(form)
    line, key = serialized["data_schema"]
    assert line["expanded"] and key["expanded"]
    fields = {field["name"]: field for section in (line, key) for field in section["schema"]}
    assert "slot" not in fields and "line" not in fields
    for name, device in [("account_device", front), ("target_device", office)]:
        assert "device" in fields[name]["selector"]
        assert fields[name]["description"]["suggested_value"] == device
    assert fields["endpoint_id"]["visible"] == {"field": "account_device", "operator": "not_exists"}
    assert fields["function"]["selector"]["select"]["translation_key"] == "physical_phone_key_function"
    rejected = await state.lab.hass.config_entries.subentries.async_configure(
        form["flow_id"], {**chosen, "key": {"function": "blf", "target_device": state.lab.device.id}})
    assert rejected["errors"]["base"] == "invalid_phone_key_target"
    assert physical_record(state).data == saved.data
    # Each edit takes the same validator and capability gates as the multi-row form.
    result = await state.lab.hass.config_entries.subentries.async_configure(
        form["flow_id"], {"line": chosen["line"], "key": {"function": "speed_dial", "target": "+3902123456"}})
    assert result["reason"] == "reconfigure_successful"
    assert physical_record(state).data["keys"][0]["target"] == "+3902123456"
    form = await reconfigure(state, "bindings")
    result = await state.lab.hass.config_entries.subentries.async_configure(form["flow_id"], {"line": {}, "key": {}})
    assert result["errors"]["base"] in {"phone_clear_keys_unsupported", "phone_disable_lines_unsupported"}
    state.lab.hass.config_entries.subentries.async_abort(form["flow_id"])
    caps.update(clear_keys=True, disable_lines=True)
    form = await reconfigure(state, "bindings")
    result = await state.lab.hass.config_entries.subentries.async_configure(form["flow_id"], {"line": {}, "key": {}})
    assert result["reason"] == "reconfigure_successful"
    assert physical_record(state).data["keys"] == physical_record(state).data["lines"] == []


async def test_single_position_queue_choice_is_scoped_to_queue_devices(physical_flow):
    from homeassistant.helpers import device_registry as dr
    from custom_components.voip_stack.apps.queue.coordinator import QueueDefinition
    from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
    from custom_components.voip_stack.apps.queue.policy import QueuePolicy
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data, sync_group_devices
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
    from custom_components.voip_stack.ha.configuration.profile_keys import resolve_phone_keys

    state = physical_flow
    data = normalize_group_data({"kind": "queue", "name": "Support", "extension": "700"}, identity="stable-queue")
    group = ConfigSubentry(subentry_type="group", title=data["name"], data=data, unique_id="group:stable-queue")
    state.lab.hass.config_entries.async_add_subentry(state.lab.entry, group)
    sync_group_devices(state.lab.hass, state.lab.entry)
    queue = QueueDefinition(data["group_id"], "Support", ("481",), "700")
    manager = QueueManager(state.lab.hass, state.lab.entry)
    manager.definitions[queue.queue_id] = queue
    manager.policies[queue.queue_id] = QueuePolicy.from_data(data["policy"])
    state.lab.runtime.queues = manager
    state.lab.runtime.directory = PhoneDirectory(manager.roster_entries())
    queue_device = dr.async_get(state.lab.hass).async_get_device_by_identifier(
        ("voip_stack", "group:stable-queue"), state.lab.entry.entry_id)
    await submit(state, await start(state), identity(profile_id="fanvil/h2u-v2"))
    form = await reconfigure(state, "bindings")
    section = next(value for field, value in form["data_schema"].schema.items() if field.schema == "key")
    fields = {field.schema: selector for field, selector in section.schema.schema.items()}
    assert {item["model"] for item in fields["queue_device"].config["filter"]} == {"Call queue"}
    assert {item["model"] for item in fields["target_device"].config["filter"]} == {"SIP account"}
    selected = {"line": {"account_device": state.lab.runtime.endpoints.get("481").device_id},
                "key": {"function": "queue_login", "queue_device": queue_device.id}}
    result = await state.lab.hass.config_entries.subentries.async_configure(form["flow_id"], selected)
    assert result["reason"] == "reconfigure_successful"
    assert physical_record(state).data["keys"][0]["target"] == "stable-queue"
    form = await reconfigure(state, "bindings")
    section = next(value for field, value in form["data_schema"].schema.items() if field.schema == "key")
    suggestions = {field.schema: field.description["suggested_value"] for field in section.schema.schema
                   if field.description}
    assert suggestions["queue_device"] == queue_device.id and "target_device" not in suggestions
    alternatives = fields["target"].config["options"]
    assert [option for option in alternatives if option.startswith("Support")] == ["Support"]
    by_name = {"line": selected["line"], "key": {"function": "speed_dial", "target": "Support"}}
    completed = await state.lab.hass.config_entries.subentries.async_configure(form["flow_id"], by_name)
    assert completed["reason"] == "reconfigure_successful"
    phone = physical_phone_data(physical_record(state))
    assert phone["keys"][0]["target"] == manager.roster_entries()[0].metadata["endpoint_id"]
    keys = resolve_phone_keys(state.lab.runtime, phone, state.catalog.profiles["fanvil/h2u-v2"][0])
    assert keys[0]["dial_target"] == "700" and keys[0]["subscription_target"] == ""


async def test_phone_addresses_need_no_per_phone_selection(physical_flow):
    state = physical_flow
    form = await start(state)
    assert "provisioning_address" not in {k.schema for k in form["data_schema"].schema}
    result = await submit(state, form, identity())
    assert result["reason"] == "phone_configured"
    assert "provisioning_address" not in physical_phone_data(physical_record(state))
    form = await reconfigure(state, "user")
    assert "provisioning_address" not in {k.schema for k in form["data_schema"].schema}


async def test_phone_address_local_auto_uses_ha_api(physical_flow):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.configuration.physical_phone import provisioning_base_url

    state = physical_flow
    hass, entry = state.lab.hass, state.lab.entry
    hass.config.api = SimpleNamespace(local_ip="192.168.10.11", use_ssl=False, port=8123)
    hass.config.internal_url = None
    hass.config.external_url = "https://outside.example.org"
    cfg = {"base_url": "https://old.example.org", "allow_insecure_http": True}
    assert provisioning_base_url(hass, entry, config=cfg, address="local") == "http://192.168.10.11:8123"
    assert provisioning_base_url(hass, entry, config=cfg, address="internet") == "https://outside.example.org"
    assert provisioning_base_url(hass, entry, config=cfg) == "https://old.example.org"


async def test_internet_address_always_requires_tls(physical_flow):
    from custom_components.voip_stack.ha.configuration.physical_phone import provisioning_base_url

    lab = physical_flow.lab
    lab.hass.config.external_url = "http://phones.example.org"
    with pytest.raises(ValueError):
        provisioning_base_url(lab.hass, lab.entry, config={"allow_insecure_http": True}, address="internet")


async def test_yealink_refresh_confirmation_is_per_handset_and_resets_on_identity_change(physical_flow):
    state = physical_flow
    for model in ("t46u", "t46s", "w7xp"):
        profile = deepcopy(state.catalog.profiles[PROFILE][0])
        profile.update(id=f"yealink/{model}", vendor="yealink", model=model)
        state.catalog.profiles[profile["id"]] = profile, {}
        state.catalog.manifest["profiles"].append(profile)
    form = await start(state)
    field = next(key for key in form["data_schema"].schema if key == "yealink_check_sync")
    assert field.default() is False
    assert field.visible == {"field": "profile_id", "operator": "in", "value": ["yealink/t46u", "yealink/t46s"]}
    values = identity(profile_id="yealink/t46u", mac="805e0c000001")
    assert (await submit(state, form, values))["reason"] == "phone_configured"
    record = physical_record(state)
    assert not record.data.get("yealink_check_sync")
    for changes, expected in [
        ({"yealink_check_sync": True}, True),
        ({"mac": "805e0c000002"}, False),
        ({"yealink_check_sync": True}, True),
        ({"profile_id": "yealink/t46s"}, False),
        ({"profile_id": "yealink/w7xp"}, False),
    ]:
        values.update(changes)
        result = await submit(state, await reconfigure(state, "user"), values)
        assert result["reason"] == "reconfigure_successful"
        assert record.data.get("yealink_check_sync", False) is expected
