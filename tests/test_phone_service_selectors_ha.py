"""HA controls select devices and dial destinations accept public strings."""

from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
from homeassistant.helpers.selector import SelectSelector
from homeassistant.helpers.service import async_get_all_descriptions

from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.ha.presentation.action_descriptions import async_update_phone_service_selectors
from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    phone_lab as phone_lab,
    managed as managed,
)

pytestmark = pytest.mark.ha


async def register_actions(hass):
    async def handler(call):
        return None

    for name in ('call', 'forward', 'transfer', 'select_inbound_destination', 'pickup',
                 'set_phone_queues', 'provision_phone'):
        hass.services.async_register('voip_stack', name, handler)


@pytest.mark.parametrize('language', ['en', 'it', 'de', 'cs', 'pt-BR', 'fr', 'ar'])
async def test_all_native_action_sections_load_and_translate(phone_lab, language):
    from homeassistant.helpers.translation import async_get_translations
    from .test_service_action_sections import action_metadata, flat_fields

    lab = phone_lab

    async def handler(call):
        raise AssertionError('Description loading must not execute an action')

    metadata = action_metadata()
    for service in metadata:
        lab.hass.services.async_register('voip_stack', service, handler)
    actions = (await async_get_all_descriptions(lab.hass))['voip_stack']
    assert set(actions) == set(metadata)
    translations = await async_get_translations(lab.hass, language, 'services', ['voip_stack'])
    catalog = json.loads((Path(__file__).parents[1] / 'custom_components/voip_stack/translations' /
                          f'{language}.json').read_text())['services']
    for service, action in actions.items():
        assert set(flat_fields(action['fields'])) == set(flat_fields(metadata[service].get('fields', {})))
        for section, row in action['fields'].items():
            if 'fields' not in row:
                continue
            assert row['collapsed'] is True
            prefix = f'component.voip_stack.services.{service}.sections.{section}'
            assert translations[prefix + '.name'] == catalog[service]['sections'][section]['name']
            assert translations[prefix + '.description'] == catalog[service]['sections'][section]['description']
    prefix = 'component.voip_stack.services.wait_for_dtmf.fields.'
    for field in ('max_digits', 'inter_digit_timeout', 'terminator'):
        assert translations[prefix + field + '.name'] == catalog['wait_for_dtmf']['fields'][field]['name']
        assert translations[prefix + field + '.description'] == catalog['wait_for_dtmf']['fields'][field]['description']


def configured_rows():
    return [
        RosterEntry('Ws3', name='Ws3', extension='102', metadata={
            'endpoint_kind': 'esphome', 'endpoint_id': 'private-ws3', 'device_id': '54da57478a40e69420df7586730f6706'}),
        RosterEntry('Casa', name='Casa', extension='101', metadata={
            'endpoint_kind': 'sip_account', 'endpoint_id': 'private-casa', 'device_id': 'private-device'}),
        RosterEntry('private-queue', name='Assistenza', metadata={'virtual_endpoint': 'queue'}),
        RosterEntry('contact-entry', name='Citofono', number='7998'),
    ]


async def descriptions(lab):
    await async_update_phone_service_selectors(lab.hass, lab.runtime.directory)
    return (await async_get_all_descriptions(lab.hass))['voip_stack']


async def test_action_selectors_save_public_strings_and_allow_manual_number(phone_lab, monkeypatch):
    from custom_components.voip_stack.ha.configuration import entry as native_entry

    lab = phone_lab
    await register_actions(lab.hass)
    lab.runtime.directory = PhoneDirectory(configured_rows())
    reads = []
    config_entry = native_entry.config_entry

    def counted(hass):
        entry = config_entry(hass)
        reads.append(entry)
        return entry

    with monkeypatch.context() as patch:
        patch.setattr(native_entry, "config_entry", counted)
        actions = await descriptions(lab)
    assert reads == [lab.entry]
    source = actions['call']['fields']['device_id']['selector']
    destination = actions['call']['fields']['destination']['selector']['select']
    assert 'device' in source
    assert destination['options'] == [
        {'value': 'Assistenza', 'label': 'Assistenza'},
        {'value': 'Casa', 'label': 'Casa'},
        {'value': '7998', 'label': 'Citofono'},
        {'value': 'Ws3', 'label': 'Ws3'},
    ]
    assert SelectSelector(destination)('Casa') == 'Casa'
    assert SelectSelector(destination)('101') == '101'
    assert SelectSelector(destination)('Reception@Hotel') == 'Reception@Hotel'
    assert '54da57478a40e69420df7586730f6706' not in repr(actions)
    assert 'device' in actions['pickup']['fields']['target_device_id']['selector']
    specific = actions['transfer']['fields']['specific_call']['fields']
    assert 'device' in specific['device_id']['selector']
    assert 'device' in actions['provision_phone']['fields']['device_id']['selector']
    assert 'purge_devices' not in actions
    assert not lab.hass.services.has_service('voip_stack', 'purge_devices')


async def test_directory_changes_refresh_current_service_choices(phone_lab):
    lab = phone_lab
    await register_actions(lab.hass)
    lab.runtime.directory = PhoneDirectory(configured_rows())
    old = deepcopy(await descriptions(lab))
    await lab.hass.async_block_till_done()
    updates = []
    unsubscribe = lab.hass.bus.async_listen('service_registered', lambda event: updates.append(event.data))
    lab.runtime.directory.replace([RosterEntry('Studio', name='Studio', metadata={'endpoint_kind': 'sip_account'})])
    current = await descriptions(lab)
    assert old['call']['fields']['destination']['selector']['select']['options'] != ['Studio']
    assert current['call']['fields']['destination']['selector']['select']['options'] == [{'value': 'Studio', 'label': 'Studio'}]
    assert current['call']['fields']['device_id']['selector'] == old['call']['fields']['device_id']['selector']
    await lab.hass.async_block_till_done()
    assert updates == [{'domain': 'voip_stack', 'service': 'call'}]
    updates.clear()
    await descriptions(lab)
    await lab.hass.async_block_till_done()
    assert not updates
    unsubscribe()


async def test_selected_addresses_keep_duplicate_labels_distinct_and_use_known_routes(phone_lab):
    from custom_components.voip_stack.drivers.sip.admission import route_refusal_response
    from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteReason

    lab = phone_lab
    await register_actions(lab.hass)
    rows = [
        RosterEntry('alice', name='Kitchen', extension='201', metadata={'endpoint_kind': 'sip_account', 'local_ha': True}),
        RosterEntry('bob', name='Kitchen', extension='202', metadata={'endpoint_kind': 'sip_account', 'local_ha': True}),
        RosterEntry('charlie', name='Kitchen', metadata={'endpoint_kind': 'sip_account', 'local_ha': True}),
        RosterEntry('external-a', name='Supplier', number='+12025550123'),
        RosterEntry('external-b', name='Supplier', number='+12025550124'),
        RosterEntry('group:ring:private', name='Ring', extension='601', metadata={'group_type': 'ring'}),
        RosterEntry('queue:private', name='Reception', metadata={'virtual_endpoint': 'queue'}),
        RosterEntry('group:conference:private', name='Conference', metadata={'group_type': 'conference'}),
    ]
    lab.runtime.directory = PhoneDirectory(rows)
    actions = await descriptions(lab)
    selector = actions['call']['fields']['destination']['selector']['select']
    options = selector['options']
    assert sorted(option['value'] for option in options if option['label'] == 'Kitchen') == ['alice', 'bob', 'charlie']
    assert sorted(option['value'] for option in options if option['label'] == 'Supplier') == ['+12025550123', '+12025550124']
    assert 'device' in actions['call']['fields']['device_id']['selector']
    assert 'device' in actions['pickup']['fields']['target_device_id']['selector']
    model = Path(__file__).parents[1] / 'custom_components/voip_stack/frontend/voip-stack-card-model.js'
    script = (
        f'import {{publicDialTarget, targetFromRosterEntry}} from {json.dumps(model.as_uri())};'
        f'const rows={json.dumps([asdict(row) for row in rows])};'
        'console.log(JSON.stringify(rows.map(row=>publicDialTarget(targetFromRosterEntry(row)))));'
    )
    result = subprocess.run(['node', '--input-type=module', '-e', script], check=True, capture_output=True, text=True)
    addresses = json.loads(result.stdout)
    assert addresses == ['alice', 'bob', 'charlie', '+12025550123', '+12025550124', '601', 'Reception', 'Conference']
    assert set(addresses) == {option['value'] for option in options}
    for row, destination in zip(rows, addresses, strict=True):
        assert SelectSelector(selector)(destination) == destination
        route = resolve_ha_router(destination, rows, trunk_ready=True)
        assert route.entry is row
        assert route.action is not RouteAction.REJECT
        assert route.reason is not RouteReason.DIRECT_URI
    ambiguous = resolve_ha_router('Kitchen', rows)
    assert ambiguous.reason is RouteReason.AMBIGUOUS_DESTINATION
    refusal = route_refusal_response(ambiguous)
    assert refusal is not None and refusal.status == 485
    for value in ['Kitchen', 'alice', '*42#', 'sip:MiXeD%20User@pbx.example;transport=tcp']:
        assert SelectSelector(selector)(value) == value


async def test_normal_phonebook_refresh_publishes_native_action_choices(managed):
    from custom_components.voip_stack.ha.composition.phonebook import entry_phonebook

    lab = managed
    await register_actions(lab.hass)
    await lab.controller.async_sync()
    owner = entry_phonebook(lab.hass, lab.runtime)
    try:
        await owner.async_start()
        current = (await async_get_all_descriptions(lab.hass))['voip_stack']
        assert 'device' in current['call']['fields']['device_id']['selector']
        assert any(option['label'] == 'Ingresso' for option in current['call']['fields']['destination']['selector']['select']['options'])
    finally:
        await owner.async_close()


PHONE_ACTION_FIELDS = [
    ('call', ('device_id',)),
    ('set_phone_memberships', ('phone',)),
    ('answer', ('specific_call', 'device_id')), ('decline', ('specific_call', 'device_id')),
    ('forward', ('specific_call', 'device_id')), ('transfer', ('specific_call', 'device_id')),
    ('hangup', ('specific_call', 'device_id')), ('set_external_call_access', ('device_id',)),
    ('set_dnd', ('device_id',)), ('set_auto_answer', ('device_id',)),
    ('set_send_video', ('device_id',)), ('set_phone_settings', ('device_id',)),
    ('set_account_settings', ('device_id',)),
    ('play_media', ('specific_call', 'device_id')),
    ('tts_say', ('specific_call', 'device_id')), ('wait_unanswered', ('specific_call', 'device_id')),
    ('wait_for_dtmf', ('specific_call', 'device_id')), ('ask_question', ('specific_call', 'device_id')),
    ('set_voicemail_settings', ('device_id',)), ('get_voicemail', ('mailbox',)),
    ('transcribe_voicemail', ('mailbox',)), ('send_to_voicemail', ('mailbox',)),
    ('park', ('specific_call', 'device_id')), ('start_recording', ('specific_call', 'device_id')),
    ('stop_recording', ('specific_call', 'device_id')), ('get_recording', ('device_id',)),
    ('delete_recording', ('device_id',)), ('get_phone_state', ('device_id',)),
    ('pickup', ('device_id',)), ('pickup', ('target_device_id',)),
]


def phone_field(actions, service, path):
    fields = actions[service]['fields']
    for part in path[:-1]:
        fields = fields[part]['fields']
    return fields[path[-1]]


@pytest.mark.parametrize('service,path', PHONE_ACTION_FIELDS)
async def test_native_phone_action_selectors_filter_account_models(phone_lab, service, path):
    from homeassistant.helpers.selector import DeviceSelector
    from custom_components.voip_stack.ha.configuration.device_selection import SIP_ACCOUNT_DEVICE_MODEL
    lab = phone_lab
    async def handler(call):
        return None
    lab.hass.services.async_register('voip_stack', service, handler)
    actions = (await async_get_all_descriptions(lab.hass))['voip_stack']
    config = phone_field(actions, service, path)['selector']['device']
    # Validate the supported HA schema itself. DeviceSelector validates IDs;
    # its model filters are applied by the native frontend device picker.
    selector = DeviceSelector(config)
    assert selector.config['filter'] == [
        {'integration': 'voip_stack', 'model': SIP_ACCOUNT_DEVICE_MODEL},
    ]


async def test_account_models_cover_managed_esp_sip_and_browser_without_claiming_generic_esp(managed):
    from homeassistant.core import ServiceCall
    from homeassistant.exceptions import ServiceValidationError
    from homeassistant.helpers import device_registry as dr
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
    from custom_components.voip_stack.ha.runtime.phone_commands import PhoneOperation
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from .test_managed_phones_ha import account_service_device

    lab = managed
    await lab.controller.async_sync()
    registry = dr.async_get(lab.hass)
    selected = [('managed_esp', account_service_device(lab))]
    for kind in ('sip_account', 'browser'):
        endpoint = PhoneEndpoint(endpoint_id='selector-' + kind, name='Selector ' + kind,
                                 username='selector_' + kind, kind=kind)
        lab.runtime.endpoints.register(endpoint)
        device = async_ensure_endpoint_device(lab.hass, lab.entry, endpoint, lab.runtime.endpoints)
        selected.append((kind, device))
    for kind, device in selected:
        assert device.model == 'SIP account', kind
        assert device.config_entry_id == lab.entry.entry_id
        assert lab.runtime.endpoints.by_device_id(device.id) is not None
    generic_entry = MockConfigEntry(domain='esphome', data={'device_name': 'kitchen_power_strip'})
    generic_entry.add_to_hass(lab.hass)
    generic = registry.async_get_or_create(config_entry_id=generic_entry.entry_id,
        identifiers={('esphome', 'kitchen-power-strip')}, name='Kitchen power strip',
        manufacturer='Espressif', model='esp01_1m')
    assert lab.runtime.endpoints.by_device_id(generic.id) is None
    with pytest.raises(ServiceValidationError):
        await lab.runtime.phones.resolve_source(ServiceCall(lab.hass, 'voip_stack', 'call',
            {'device_id': generic.id}), PhoneOperation.ORIGINATE)


async def test_provisioning_admin_and_trunk_selectors_keep_their_existing_scope(phone_lab):
    lab = phone_lab
    async def handler(call):
        return None
    for service in ('provision_phone', 'get_phone_provisioning_state',
                    'rotate_phone_provisioning_token', 'call', 'send_to_voicemail'):
        lab.hass.services.async_register('voip_stack', service, handler)
    actions = (await async_get_all_descriptions(lab.hass))['voip_stack']
    assert 'purge_devices' not in actions
    assert not lab.hass.services.has_service('voip_stack', 'purge_devices')
    for service in ('provision_phone', 'get_phone_provisioning_state', 'rotate_phone_provisioning_token'):
        # Physical phones carry buttons. Accounts, trunks and phonebook contacts do not.
        assert phone_field(actions, service, ('device_id',))['selector']['device'] == {
            'integration': 'voip_stack', 'entity': [{'integration': 'voip_stack', 'domain': ['button']}], 'multiple': False}
    assert phone_field(actions, 'call', ('trunk_id',))['selector']['device'] == {
        'filter': [{'integration': 'voip_stack', 'model': 'SIP trunk'}], 'multiple': False}
    assert phone_field(actions, 'send_to_voicemail', ('specific_call', 'device_id'))['selector']['device'] == {
        'filter': [{'integration': 'voip_stack', 'model': 'SIP account'}], 'multiple': False}

async def test_quick_manual_external_number_is_callable_from_a_group_and_an_action(phone_lab):
    from custom_components.voip_stack.ha.configuration.group_flow import destination_options
    from custom_components.voip_stack.ha.contacts.quick import QuickLayout, QuickLists, source_prefix, token
    from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
    from custom_components.voip_stack.pbx.plan.routing import RouteAction

    favorites = QuickLists()
    favorites.set("desk", QuickLayout((f"{source_prefix('manual')}{token('courier')}.{token('+12025550144')}",)))
    phone_lab.runtime.contacts = SimpleNamespace(quick=favorites)
    await register_actions(phone_lab.hass)
    entry = RosterEntry("courier", name="Courier", extension="412", number="+12025550144",
                        metadata={"contact_source": "manual"})
    directory = phone_lab.runtime.directory = PhoneDirectory([entry])
    choices = destination_options(phone_lab.hass, phone_lab.entry)
    actions = await descriptions(phone_lab)
    targets = actions["call"]["fields"]["destination"]["selector"]["select"]["options"]
    for options in (choices, targets):
        target, = [opt["value"] for opt in options if opt["label"] == "Courier"]
        route = resolve_ha_router(target, list(directory.snapshot()), trunk_ready=True)
        assert route.action is RouteAction.TRUNK
        assert target == route.target == entry.number


async def test_visible_mailbox_offers_a_separate_public_deposit_route(phone_lab, monkeypatch):
    from homeassistant.config_entries import ConfigSubentry

    lab = phone_lab
    monkeypatch.setattr(lab.hass.config, "language", "it")
    await register_actions(lab.hass)
    lab.hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(
        subentry_type="phone", title="Casa", unique_id="phone:private-casa",
        data={"kind": "sip_account", "username": "Casa", "name": "Casa",
              "voicemail": {"enabled": True}, "enabled": True}))
    rows = configured_rows()
    lab.runtime.directory = PhoneDirectory(rows)
    actions = await descriptions(lab)
    fields = [(service, ("destination",)) for service in
              ("call", "transfer", "forward", "select_inbound_destination")]
    fields.append(("select_inbound_destination", ("options", "fallback_destination")))
    for service, path in fields:
        selector = phone_field(actions, service, path)["selector"]["select"]
        assert {"value": "voicemail.Casa", "label": "Segreteria di Casa"} in selector["options"]
        assert SelectSelector(selector)("voicemail.Casa") == "voicemail.Casa"
        assert "private-casa" not in repr(selector)

    async def assert_unlisted():
        updated = await descriptions(lab)
        for service, path in fields:
            assert "voicemail.Casa" not in repr(phone_field(updated, service, path))

    for restricted in (replace(rows[1], visible_to=("owner",)), replace(rows[1], enabled=False)):
        lab.runtime.directory.replace([restricted])
        await assert_unlisted()
    lab.runtime.directory.replace([row for row in rows if row.id != "Casa"])
    await assert_unlisted()
    lab.runtime.directory.replace(rows)
    lab.hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(
        subentry_type="contact", title="Existing", unique_id="contact:existing",
        data={"id": "existing", "name": "voicemail.Casa", "number": "12345"}))
    await assert_unlisted()
