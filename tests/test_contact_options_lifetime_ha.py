"""OPTIONS provenance belongs to one registrar lease and has a bounded lifetime."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core import sip_contacts
from custom_components.voip_stack.core.sip_contacts import ContactLease, SipContactCatalog
from custom_components.voip_stack.drivers.sip import sip_capabilities, sip_registrar
from .support.sip_policy import configured_registrar_policy
from .test_sip_capabilities_ha import CAPS, authorized_register

pytestmark = pytest.mark.ha


@pytest.fixture
def registration(monkeypatch):
    clock = SimpleNamespace(wall=1000.0, mono=100.0)
    observed_time = SimpleNamespace(time=lambda: clock.wall, monotonic=lambda: clock.mono)
    for module in (sip_capabilities, sip_registrar, sip_contacts):
        monkeypatch.setattr(module, 'time', observed_time)
    registrar = sip_registrar.SipRegistrar(enabled=True, policy=configured_registrar_policy(),
        accounts=[sip_registrar.SipAccount('desk', 'Desk', 'fixture-only')],
        local_ip='127.0.0.1', local_sip_port=5060)
    binding = sip_registrar.SipRegistration('desk', 'sip:desk@127.0.0.9:5061',
        '127.0.0.9', 5061, 'UDP', clock.wall + 900, call_id='registration', user_agent='Fixture')
    registrar.registrations[('desk', binding.contact_uri)] = binding
    response = sip.parse_message(sip.build_response(200, 'OK', [('Content-Type', 'application/sdp')], CAPS))
    manager = SimpleNamespace(async_options=AsyncMock(return_value=response))
    return registrar, binding, manager, clock


@pytest.mark.parametrize('lease', [60, 900])
async def test_options_expire_at_ttl_or_lease_without_extending_on_refresh(registration, lease):
    registrar, binding, manager, clock = registration
    binding.expires_at = clock.wall + lease
    assert await sip_capabilities.probe_contact(registrar, manager, 'desk', binding.capability_generation,
        current_owners=lambda: True)
    deadline = binding.capability_valid_until
    assert deadline == clock.mono + min(300, lease)
    entry = registrar.registered_roster_entries()[0]
    assert entry.sip_contacts.media.options is not None
    assert entry.sip_contacts.media.initial_offer_evidence().complete is True
    assert entry.sip_contacts.media.audio.complete is False
    # Extending the same lease cannot turn an old observation into a new one.
    binding.expires_at += 600
    assert binding.capability_valid_until == deadline
    clock.mono = deadline + .01
    clock.wall += min(300, lease) + .01
    assert entry.sip_contacts.media.options.fresh() is False
    registrar.expire()
    assert binding.capabilities is None and binding.capability_probe_due is True
    assert await sip_capabilities.probe_contact(registrar, manager, 'desk', binding.capability_generation,
        current_owners=lambda: True)
    assert binding.capability_observed_at == clock.mono and binding.capability_valid_until > deadline


@pytest.mark.parametrize('outcome', ['absent', 'malformed', '405', 'timeout'])
async def test_unusable_options_leave_no_restriction_or_media_owner(registration, outcome):
    registrar, binding, manager, _clock = registration
    if outcome == 'absent':
        manager.async_options.return_value = None
    elif outcome == 'timeout':
        manager.async_options.side_effect = TimeoutError
    else:
        manager.async_options.return_value = sip.parse_message(sip.build_response(
            405 if outcome == '405' else 200, 'Unavailable', [('Content-Type', 'application/sdp')],
            b'not an SDP catalog'))
    assert not await sip_capabilities.probe_contact(registrar, manager, 'desk', binding.capability_generation,
        current_owners=lambda: True)
    assert binding.capabilities is None and binding.capability_valid_until == 0
    assert registrar.registered_roster_entries()[0].sip_contacts.media.options is None


async def test_renewal_keeps_the_old_contact_offer_usable_until_the_reply(registration):
    registrar, binding, manager, clock = registration
    generation = binding.capability_generation
    assert await sip_capabilities.probe_contact(registrar, manager, "desk", generation, current_owners=lambda: True)
    original_deadline = binding.capability_valid_until
    assert registrar.next_expiration_at() == clock.wall + 270
    clock.wall += 270
    clock.mono += 270
    registrar.expire()
    before_refresh = registrar.registered_roster_entries()[0].sip_contacts.media.options
    assert before_refresh is not None and before_refresh.fresh()
    reply = manager.async_options.return_value
    manager.async_options.return_value = None
    assert not await sip_capabilities.probe_contact(registrar, manager, "desk", generation, current_owners=lambda: True)
    assert binding.capabilities_fresh and binding.capability_valid_until == original_deadline
    assert registrar.next_expiration_at() == clock.wall + 30
    clock.wall += 30
    clock.mono += 30
    registrar.expire()
    assert registrar.registered_roster_entries()[0].sip_contacts.media.options is None
    manager.async_options.return_value = reply
    assert await sip_capabilities.probe_contact(registrar, manager, "desk", generation, current_owners=lambda: True)
    assert binding.capability_valid_until == clock.mono + 300


async def test_authenticated_register_refresh_keeps_the_original_observation_deadline(registration):
    registrar, _binding, manager, clock = registration
    registrar.registrations.clear()
    first = authorized_register(registrar, username='desk', call_id='renewal')
    assert (await registrar.handle_register(first, ('127.0.0.1', 41000), 'UDP')).status == 200
    old = registrar.registered_contacts('desk')[0]
    assert await sip_capabilities.probe_contact(registrar, manager, 'desk', old.capability_generation,
        current_owners=lambda: True)
    clock.wall += 10
    clock.mono += 10
    refresh = authorized_register(registrar, username='desk', call_id='renewal', cseq=2)
    assert (await registrar.handle_register(refresh, ('127.0.0.1', 41000), 'UDP')).status == 200
    current = registrar.registered_contacts('desk')[0]
    assert current.capability_generation == old.capability_generation
    assert current.capability_observed_at == old.capability_observed_at
    assert current.capability_valid_until == old.capability_valid_until


@pytest.mark.parametrize('changed', ['generation', 'flow', 'user_agent', 'owner'])
async def test_pending_probe_cannot_publish_into_replaced_contact(registration, changed):
    registrar, binding, manager, _clock = registration
    response = manager.async_options.return_value

    async def replaced(*_args):
        if changed != 'owner':
            update = {'capability_generation': 'replacement'} if changed == 'generation' else (
                {'source_port': 5062} if changed == 'flow' else {'user_agent': 'New firmware'})
            registrar.registrations[('desk', binding.contact_uri)] = replace(binding, **update)
        return response

    manager.async_options.side_effect = replaced
    assert not await sip_capabilities.probe_contact(registrar, manager, 'desk', binding.capability_generation,
        current_owners=lambda: changed != 'owner')
    assert all(row.capabilities is None for row in registrar.registrations.values())


def test_two_contacts_keep_distinct_pcm_facts_and_do_not_inherit_the_accounts_native_formats():
    first, second = 'sip:desk@127.0.0.9:5061', 'sip:desk@127.0.0.10:5062'
    fields = {'registered': True, 'tx_formats': ['16000:s16le:1:20'], 'rx_formats': ['48000:s16le:1:10'],
        'sip_contacts': [
            {'uri': first, 'tx_formats': ['16000:s16le:1:20'], 'rx_formats': ['48000:s16le:1:10']},
            {'uri': second, 'tx_formats': ['48000:s16le:1:10'], 'rx_formats': ['16000:s16le:1:20']}]}
    leases = (ContactLease('desk', first, 'first'), ContactLease('desk', second, 'second'))
    catalog = SipContactCatalog.from_record('desk', 'desk', first, fields, leases)
    contacts = {str(contact.uri): contact for contact in catalog.contacts()}
    one, two = contacts[first], contacts[second]
    assert one.media.send_preference[0].sample_rate == 16000
    assert two.media.send_preference[0].sample_rate == 48000
    fields['sip_contacts'][1] = {'uri': second}
    neutral = SipContactCatalog.from_record('desk', 'desk', second, fields, leases).primary
    assert neutral.media.send_preference == neutral.media.receive_preference == ()


def test_incoming_contact_projects_only_its_account_and_binding(registration, monkeypatch):
    registrar, binding, _manager, _clock = registration
    assert registrar.incoming_contact(
        "desk", binding.source_host, binding.source_port, "UDP", contact_uri="sip:other@127.0.0.9:5061"
    ) is None
    sibling = replace(binding, contact_uri='sip:desk@127.0.0.10:5062', source_host='127.0.0.10',
        source_port=5062, capability_generation='sibling')
    registrar.registrations[('desk', sibling.contact_uri)] = sibling
    monkeypatch.setattr(registrar, 'registered_roster_entries', lambda **_kwargs: pytest.fail('Projected the whole directory'))
    selected = registrar.incoming_contact('desk', binding.source_host, binding.source_port, 'UDP')
    assert selected is not None and selected.sip_uri == binding.contact_uri
    assert [str(contact.uri) for contact in selected.sip_contacts.contacts()] == [binding.contact_uri]
    assert registrar.incoming_contact('desk', '127.0.0.11', 5061, 'UDP') is None


@pytest.mark.parametrize("outcome", [486, 503, "lost", "timeout"])
async def test_temporary_failure_during_renewal_does_not_strand_a_registered_phone(registration, outcome):
    from custom_components.voip_stack.drivers.sip.peer_capabilities import sip_target_rtp_audio_profile

    registrar, binding, manager, clock = registration
    generation = binding.capability_generation

    async def probe():
        return await sip_capabilities.probe_contact(registrar, manager, "desk", generation, current_owners=lambda: True)

    def advance(seconds):
        clock.wall += seconds
        clock.mono += seconds
        registrar.expire()

    assert await probe()
    good = manager.async_options.return_value
    deadline = binding.capability_valid_until
    advance(270)
    if outcome == "timeout":
        manager.async_options.side_effect = TimeoutError
    elif outcome == "lost":
        manager.async_options.return_value = None
    else:
        manager.async_options.return_value = sip.parse_message(sip.build_response(outcome, "Unavailable", []))
    assert not await probe()
    assert binding.capabilities_fresh and binding.capability_valid_until == deadline
    advance(30)
    assert not await probe()
    assert not binding.capabilities_fresh and not binding.capability_probe_due
    next_at = registrar.next_expiration_at()
    assert clock.wall < next_at <= clock.wall + 30
    advance(next_at - clock.wall)
    assert binding.capability_probe_due
    manager.async_options.side_effect = None
    manager.async_options.return_value = good
    assert await probe()
    profile = sip_target_rtp_audio_profile(registrar.registered_roster_entries()[0])
    assert profile.options is not None
    assert any(fmt.encoding == "L16" for fmt in profile.send_rtp_formats)
    assert not binding.capability_probe_due


@pytest.mark.parametrize("code", [486, 503])
async def test_cold_busy_obeys_retry_after_and_never_uses_an_old_binding(registration, code):
    registrar, binding, manager, clock = registration
    reply = sip.parse_message(sip.build_response(code, "Unavailable", [("Retry-After", "45")]))
    manager.async_options.return_value = reply
    assert not await sip_capabilities.probe_contact(registrar, manager, "desk", None, current_owners=lambda: True)
    assert registrar.next_expiration_at() == clock.wall + 45
    assert not binding.capability_retry_on_idle
    assert not binding.capabilities_fresh
    registrar.remove_registration("desk")
    assert registrar.next_expiration_at() is None
