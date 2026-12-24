"""Trunk sections retain flat storage, opaque secrets and the validated client owner."""

from unittest.mock import AsyncMock, Mock
from types import SimpleNamespace

from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers.selector import TextSelectorType
from pytest_homeassistant.common import MockConfigEntry
import pytest
import voluptuous as vol

from custom_components.voip_stack.config_flow import VoipStackConfigFlow
from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.ha.configuration.trunk_client import trunk_client_config
from custom_components.voip_stack.ha.configuration.trunk_flow import TrunkSubentryFlowHandler
from custom_components.voip_stack.ha.configuration.trunk_form import TRUNK_FORM_SECTIONS, TrunkFormMixin

pytestmark = pytest.mark.ha


class TrunkEditor(TrunkFormMixin, VoipStackConfigFlow):
    """Use production form validation with storage isolated from SIP transport."""


def editor(hass, existing=None):
    existing = dict(existing or {})
    entry = MockConfigEntry(domain="voip_stack", data=existing)
    entry.add_to_hass(hass)
    flow = TrunkEditor()
    flow.hass = hass
    flow._current_entry_data = lambda: (entry, existing)
    flow._store_entry = Mock(side_effect=lambda data: data)
    return flow


def credentials(**extra):
    return {"trunk_server": "pbx.example.org", "trunk_username": "line-user",
            "trunk_password": "fixture-only", "trunk_inbound_default_target": "Desk", **extra}


def sections(schema):
    return {key.schema: value for key, value in schema.schema.items() if key.schema in TRUNK_FORM_SECTIONS}


async def test_number_plan_review_does_not_store_or_register_until_confirmed(hass):
    from custom_components.voip_stack.ha.configuration.trunk_form import _disabled_trunk_data
    flow = editor(hass)
    form = await flow.async_step_trunk()
    values = credentials(incoming={
        "trunk_did_blocks": [{"prefix": "009900", "extension_prefix": "4", "digits": 2}],
        "trunk_did_exceptions": [{"number": "00990099", "destination": "Welcome"}],
        "trunk_did_unassigned": "Reception",
    })
    review = await flow.async_step_trunk(form["data_schema"](values))
    assert review["step_id"] == "did_preview"
    assert "Welcome" in review["description_placeholders"]["preview"]
    assert values["trunk_password"] not in str(review)
    flow._store_entry.assert_not_called()
    updated = await flow.async_step_did_preview({"number": "00990003", "choice": "test"})
    assert "Reception" in updated["description_placeholders"]["preview"]
    assert "00990003" in updated["description_placeholders"]["preview"]
    flow._store_entry.assert_not_called()
    saved = await flow.async_step_did_preview({"choice": "save"})
    assert saved["trunk_did_blocks"][0]["digits"] == 2 and "preview_dids" not in saved
    assert _disabled_trunk_data({}, saved)["trunk_did_exceptions"] == saved["trunk_did_exceptions"]


@pytest.mark.parametrize("fallback,missing", [
    ("", "Non assegnato"),
    ("427", "427 (Reception)"),
    ("426", "426 (Sales, Offline)"),
    ("428", "428 (Desk, Non disponibile)"),
])
async def test_did_preview_distinguishes_unassigned_and_offline_accounts(
    hass, enable_custom_integrations, fallback, missing,
):
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    flow = editor(hass)
    flow.context = {"language": "it"}
    entry, _ = flow._current_entry_data()
    endpoints = EndpointRegistry()
    directory = PhoneDirectory([
        RosterEntry("sales", name="Sales", extension="426",
                    metadata={"endpoint_kind": "sip_account", "sip_contacts": []}),
        RosterEntry("reception", name="Reception", extension="427", metadata={
            "endpoint_kind": "sip_account", "sip_contacts": [{"uri": "sip:reception@192.0.2.1"}]}),
        RosterEntry("desk", name="Desk", extension="428", enabled=False,
                    metadata={"endpoint_kind": "sip_account", "sip_contacts": []}),
    ])
    entry.runtime_data = VoipStackRuntime(
        transport_config={}, assist_config={}, trunk_config={}, endpoints=endpoints,
        phones=PhoneAdapterRegistry(hass, endpoints), directory=directory,
    )
    form = await flow.async_step_trunk()
    values = credentials(incoming={
        "trunk_did_blocks": [{"prefix": "009900", "extension_prefix": "4", "digits": 2}],
        "trunk_did_exceptions": [
            {"number": "00990022", "destination": "423"},
            {"number": "00990024", "destination": "426"},
            {"number": "00990025", "destination": "428"},
        ],
        "trunk_did_unassigned": fallback,
    })
    review = await flow.async_step_trunk(form["data_schema"](values))
    lines = review["description_placeholders"]["preview"].splitlines()
    assert "`00990026` → 426 (Sales, Offline)" in lines
    assert "`00990027` → 427 (Reception)" in lines
    assert "`00990022` → 423 (Non assegnato)" in lines
    assert "`00990024` → 426 (Sales, Offline)" in lines
    assert "`00990025` → 428 (Desk, Non disponibile)" in lines
    sample = await flow.async_step_did_preview({"number": "00990023", "choice": "test"})
    assert sample["description_placeholders"]["preview"].splitlines()[0] == f"`00990023` → {missing}"
    directory.upsert(RosterEntry("sales", name="Sales", extension="426", metadata={
        "endpoint_kind": "sip_account", "sip_contacts": [{"uri": "sip:sales@192.0.2.2"}]}))
    refreshed = await flow.async_step_did_preview({"number": "00990026", "choice": "test"})
    assert refreshed["description_placeholders"]["preview"].splitlines()[0] == "`00990026` → 426 (Sales)"
    flow._store_entry.assert_not_called()


async def test_did_preview_routes_exact_and_unassigned_numbers_to_a_department_mailbox(
    hass, enable_custom_integrations,
):
    from custom_components.voip_stack.ha.composition.routing.endpoint_routing import ha_router_decision
    from custom_components.voip_stack.ha.configuration.mailbox_config import mailbox_options
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.pbx.plan.directory import MailboxMode
    from custom_components.voip_stack.pbx.plan.inbound_numbers import match_number
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.pbx.plan.routing import RouteAction

    flow = editor(hass)
    flow.context = {"language": "it"}
    entry, _ = flow._current_entry_data()
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title="Sales", unique_id="phone:sales", data={
            "name": "Sales", "kind": "sip_account", "username": "sales", "extension": "3001",
            "voicemail": {"enabled": True, "max_seconds": 30},
        }))
    endpoints = EndpointRegistry()
    endpoints.register(PhoneEndpoint(endpoint_id="sales", name="Sales", username="sales",
        kind=EndpointKind.SIP_ACCOUNT, extension="3001", availability="offline"))
    directory = PhoneDirectory([RosterEntry("sales", name="Sales", extension="3001",
        metadata={"endpoint_kind": "sip_account", "sip_contacts": []})])
    entry.runtime_data = VoipStackRuntime(transport_config={}, assist_config={}, trunk_config={},
        endpoints=endpoints, phones=PhoneAdapterRegistry(hass, endpoints), directory=directory)
    mailbox, = await mailbox_options(hass, entry, "it")
    assert mailbox["value"] == "voicemail.sales"
    form = await flow.async_step_trunk()
    values = credentials(incoming={
        "trunk_did_blocks": [{"prefix": "009900", "extension_prefix": "4", "digits": 2}],
        "trunk_did_exceptions": [{"number": "00990088", "destination": mailbox["value"]}],
        "trunk_did_unassigned": mailbox["value"],
    })
    review = await flow.async_step_trunk(form["data_schema"](values))
    assert review["step_id"] == "did_preview"
    entries = list(directory.snapshot())
    for number in ("00990088", "00990077"):
        matched = match_number(flow._did_candidate, number, entries)
        assert matched.unassigned == (number == "00990077")
        route = ha_router_decision(hass, matched.destination, entries, incoming_trunk=True)
        assert route.action is RouteAction.VOICEMAIL
        assert route.entry.mailbox.mode is MailboxMode.DEPOSIT
        assert route.entry.mailbox.endpoint_id == "sales"
        sample = await flow.async_step_did_preview({"number": number, "choice": "test"})
        assert sample["description_placeholders"]["preview"].splitlines()[0] == f"`{number}` → {mailbox['label']}"
    # The next preview must observe configuration changes without saving the trunk.
    phone, = entry.subentries.values()
    hass.config_entries.async_update_subentry(entry, phone, data={**phone.data, "voicemail": {"enabled": False}})
    sample = await flow.async_step_did_preview({"number": "00990077", "choice": "test"})
    assert sample["description_placeholders"]["preview"].splitlines()[0] == "`00990077` → voicemail.sales (Non assegnato)"
    flow._store_entry.assert_not_called()


@pytest.mark.parametrize("change", [
    {"trunk_did_blocks": [{"prefix": "000", "digits": 0}]},
    {"trunk_did_blocks": [{"prefix": "000", "digits": 1.5}]},
    {"trunk_did_blocks": [{"prefix": "000", "digits": 2}] * 2},
    {"trunk_did_blocks": [{"prefix": 1, "digits": 2}]},
    {"trunk_did_exceptions": [{"number": "00001", "destination": "trunk.other.123"}]},
    {"trunk_did_exceptions": [{"number": "00001", "destination": "Desk", "reject": True}]},
    {"trunk_did_exceptions": [{"number": "00001", "reject": False}]},
    {"trunk_did_exceptions": [{"number": "00001", "reject": "true"}]},
    {"trunk_did_exceptions": [{"number": "00001", "reject": True}, {"number": "00001", "destination": "Desk"}]},
    {"trunk_did_unassigned": "sip:service@example.org"},
])
async def test_reject_ambiguous_or_invalid_number_plans(hass, change):
    flow = editor(hass)
    result = await flow.async_step_trunk(credentials(**change))
    assert result["errors"]["incoming"] == "trunk_number_plan_invalid"
    flow._store_entry.assert_not_called()


@pytest.mark.parametrize("explicit_destination", [False, True])
async def test_minimal_registered_trunk_uses_native_defaults_and_flat_storage(hass, explicit_destination):
    flow = editor(hass)
    form = await flow.async_step_trunk()
    schema = form["data_schema"]
    top = {key.schema for key in schema.schema}
    assert top == set(TRUNK_FORM_SECTIONS) | {
        "trunk_server", "trunk_username", "trunk_password", "trunk_inbound_default_target"}
    assert all(value.options["collapsed"] for value in sections(schema).values())
    assert next(value for key, value in schema.schema.items() if key.schema == "trunk_password").config["type"] == TextSelectorType.PASSWORD
    values = credentials()
    if not explicit_destination:
        values.pop("trunk_inbound_default_target")
    saved = await flow.async_step_trunk(schema(values))
    assert not set(TRUNK_FORM_SECTIONS).intersection(saved)
    assert saved["trunk_transport"] == "udp" and saved["trunk_port"] == 5060
    assert saved["trunk_auth_username"] == saved["trunk_domain"] == ""
    assert saved["trunk_username"] == "line-user" and saved["trunk_password"] == "fixture-only"


async def test_existing_flat_configuration_reopens_and_keeps_opaque_password(hass):
    previous = normalized_trunk_config({**credentials(trunk_password=" opaque fixture secret "),
        "trunk_enabled": True, "trunk_options_interval": 37, "trunk_transport": "tcp", "trunk_port": 5070,
        "trunk_domain": "realm.example.org", "trunk_auth_username": "digest-user",
        "trunk_register_expires": 600, "trunk_outbound_proxy": "sip:proxy.example.org:5080",
        "trunk_media_nat": "direct", "trunk_audio_codecs": ["PCMA", "PCMU"], "trunk_video_codecs": []})
    flow = editor(hass, previous)
    form = await flow.async_step_trunk()
    password = next(key for key in form["data_schema"].schema if key.schema == "trunk_password")
    assert isinstance(password, vol.Optional) and password.default() == ""
    saved = await flow.async_step_trunk(form["data_schema"]({}))
    assert normalized_trunk_config(saved) == previous
    assert trunk_client_config(normalized_trunk_config(saved)) == trunk_client_config(previous)


async def test_existing_reversed_allowlists_resave_and_disable_without_reordering(hass):
    from custom_components.voip_stack.ha.configuration.trunk_form import _disabled_trunk_data

    previous = normalized_trunk_config({**credentials(trunk_password=" opaque secret with spaces "),
        "trunk_enabled": True, "trunk_options_interval": 37})
    previous["trunk_audio_codecs"] = ["PCMU", "PCMA"]
    previous["trunk_video_codecs"] = ["JPEG", "H264"]
    flow = editor(hass, previous)
    form = await flow.async_step_trunk()
    values = form["data_schema"]({})
    for key in ("trunk_audio_codecs", "trunk_video_codecs"):
        assert values[key] == previous[key]
    saved = await flow.async_step_trunk(values)
    assert normalized_trunk_config(saved) == previous
    assert saved["trunk_password"] == previous["trunk_password"]
    disabled = _disabled_trunk_data({}, previous)
    for key in ("trunk_audio_codecs", "trunk_video_codecs", "trunk_password"):
        assert disabled[key] == previous[key]


async def test_new_trunk_cannot_reuse_a_failed_draft_password(hass):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    flow = TrunkSubentryFlowHandler()
    flow.hass = hass
    flow._get_entry = lambda: entry
    flow._draft = credentials(trunk_password="failed-draft-secret")
    flow._async_store_trunk = AsyncMock()
    form = await flow.async_step_trunk()
    values = form["data_schema"]({"trunk_password": ""})
    result = await flow.async_step_trunk(values)
    assert result["errors"]["base"] == "trunk_password_required"
    flow._async_store_trunk.assert_not_awaited()


async def test_blank_reconfigure_uses_saved_secret_after_a_failed_candidate(hass):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    current = ConfigSubentry(subentry_type="trunk", title="Carrier", unique_id="trunk:carrier",
        data={**credentials(trunk_password=" saved opaque secret "), "trunk_id": "carrier"})
    hass.config_entries.async_add_subentry(entry, current)
    flow = TrunkSubentryFlowHandler()
    flow.hass = hass
    flow._get_entry = lambda: entry
    flow._current = current
    flow._draft = credentials(trunk_password="failed-reconfigure-secret")
    flow._async_store_trunk = AsyncMock(side_effect=lambda data: data)
    form = await flow.async_step_trunk()
    saved = await flow.async_step_trunk(form["data_schema"]({}))
    assert saved["trunk_password"] == " saved opaque secret "


@pytest.mark.parametrize("group,changes,field,error,register", [
    ("media", {"trunk_media_nat": "manual"}, "trunk_outbound_media_address", "trunk_media_address_invalid", True),
    ("identity", {"trunk_caller_id": "bad\nidentity"}, "trunk_caller_id", "trunk_caller_id_invalid", True),
    ("incoming", {"trunk_allowed_ips": ["bad network"]}, "trunk_allowed_ips", "trunk_allowed_ips_invalid", False),
    ("advanced", {"trunk_path_mtu": 575}, "trunk_path_mtu", "advanced_policy_invalid", True),
])
async def test_semantic_field_errors_open_the_section_and_keep_the_precise_error(hass, group, changes, field, error, register):
    flow = editor(hass)
    flow._trunk_register = register
    form = await flow.async_step_trunk()
    result = await flow.async_step_trunk(form["data_schema"](credentials(**{group: changes})))
    assert result["type"] == "form"
    assert result["errors"][field] == result["errors"][group] == error
    assert not sections(result["data_schema"])[group].options["collapsed"]
    assert all(value.options["collapsed"] for name, value in sections(result["data_schema"]).items() if name != group)
    flow._store_entry.assert_not_called()


async def test_first_native_trunk_page_and_mode_have_next_button(hass):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    flow = TrunkSubentryFlowHandler()
    flow.hass = hass
    flow._get_entry = lambda: entry
    assert (await flow.async_step_user())["last_step"] is False
    legacy = editor(hass)
    assert (await legacy.async_step_trunk_mode())["last_step"] is False


@pytest.mark.parametrize("changed", [False, True])
async def test_active_trunk_keeps_its_client_and_rejects_connection_changes(hass, monkeypatch, changed):
    from custom_components.voip_stack.ha.configuration import trunk_flow

    previous = normalized_trunk_config({**credentials(trunk_password=" saved opaque secret "),
        "trunk_enabled": True, "trunk_options_interval": 37})
    previous["trunk_id"] = "carrier"
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    current = ConfigSubentry(subentry_type="trunk", title="Carrier", unique_id="trunk:carrier", data=previous)
    hass.config_entries.async_add_subentry(entry, current)
    flow = TrunkSubentryFlowHandler()
    flow.hass = hass
    flow._get_entry = lambda: entry
    flow._current = current
    flow._identity = "carrier"
    flow._base_input = {"trunk_id": "carrier", "trunk_registration_id": 1}
    flow._store_entry = Mock(side_effect=lambda data: data)
    dialogs = {"existing-call": object()}
    old = SimpleNamespace(config=trunk_client_config(previous), ready=True,
        _outbound_dialogs=dialogs, inbound_endpoint=None)
    monkeypatch.setattr(trunk_flow, "sip_trunk", lambda *_args: old)
    create = Mock(side_effect=AssertionError("An active trunk must not create another client"))
    monkeypatch.setattr(trunk_flow, "create_trunk_client", create)
    form = await flow.async_step_trunk()
    values = form["data_schema"]({})
    if changed:
        values["trunk_server"] = "other.example.org"
    result = await flow.async_step_trunk(values)
    if changed:
        assert result["errors"] == {"base": "trunk_in_use"}
        flow._store_entry.assert_not_called()
    else:
        assert result["trunk_password"] == previous["trunk_password"]
        assert "trunk_audio_codecs" not in result and "trunk_video_codecs" not in result
        flow._store_entry.assert_called_once()
    assert old.ready and old._outbound_dialogs is dialogs
    assert entry.subentries[current.subentry_id].data == previous
    create.assert_not_called()

@pytest.mark.parametrize("submitted, expected", [("", None), ("new-profile", "new-profile"), (None, "original")])
async def test_trunk_ringtone_reconfigure_removes_only_an_explicitly_cleared_choice(hass, submitted, expected):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    current = ConfigSubentry(subentry_type="trunk", title="Carrier", unique_id="trunk:carrier",
        data={"trunk_id":"carrier","ringtone_id":"original", "other_setting": "unchanged"})
    hass.config_entries.async_add_subentry(entry, current)
    flow = TrunkSubentryFlowHandler()
    flow.hass = hass
    flow._current = current
    flow._name = "Carrier"
    flow._identity = "carrier"
    flow._get_entry = lambda: entry
    flow.async_update_and_abort = Mock(side_effect=lambda *_args, **kwargs: kwargs["data"])
    result = flow._store_entry(credentials(**({"ringtone_id":submitted} if submitted is not None else {})))
    assert result.get("ringtone_id") == expected
    assert result["other_setting"] == "unchanged"


async def test_exact_number_reject_round_trips_without_a_destination(hass, enable_custom_integrations):
    flow = editor(hass)
    flow.context = {"language": "it"}
    rule = {"number": "00990099", "reject": True}
    values = credentials(incoming={
        "trunk_did_blocks": [{"prefix": "009900", "extension_prefix": "4", "digits": 2}],
        "trunk_did_exceptions": [rule, {"number": "00990088", "destination": "Desk", "reject": False}],
        "trunk_did_unassigned": "Reception",
    })
    form = await flow.async_step_trunk()
    preview = await flow.async_step_trunk(form["data_schema"](values))
    assert preview["step_id"] == "did_preview"
    assert "`00990099` → Chiamata rifiutata" in preview["description_placeholders"]["preview"]
    saved = await flow.async_step_did_preview({"choice": "save"})
    assert saved["trunk_did_exceptions"] == [rule, {"number": "00990088", "destination": "Desk"}]
    assert normalized_trunk_config(saved)["trunk_did_exceptions"] == saved["trunk_did_exceptions"]
