"""Admin voicemail routing through HA's SMTP flow and notify registry, offline."""

import asyncio
from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.configuration.mailbox_config import smtp_recipients
from custom_components.voip_stack.ha.configuration import smtp_delivery as smtp

pytestmark = pytest.mark.ha
ADDRESS = "Ops+voicemail@example.org"


@pytest.fixture
def pbx(hass):
    entry = MockConfigEntry(domain="voip_stack")
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def offline_smtp(monkeypatch):
    """Use Core's real SMTP integration with both network transports disconnected."""
    from homeassistant.components import smtp
    from homeassistant.components.smtp.helpers import SmtpClient

    client = MagicMock()
    monkeypatch.setattr(smtp, "SMTP", client)
    monkeypatch.setattr(SmtpClient, "connection_is_valid", lambda self: True)
    yield client
    client.return_value.send_message.assert_not_called()


async def test_exact_recipient_rejects_reused_names_and_other_platforms(hass):
    from custom_components.voip_stack.ha.configuration.mailbox_config import smtp_recipient_entity

    registry = er.async_get(hass)
    original = registry.async_get_or_create("notify", "smtp", "office")
    renamed = registry.async_update_entity(original.entity_id, new_entity_id="notify.inbox")
    assert smtp_recipient_entity(hass, original.id) == renamed
    assert smtp_recipient_entity(hass, renamed.entity_id) is None
    registry.async_remove(renamed.entity_id)
    replacement = registry.async_get_or_create("notify", "smtp", "sales", suggested_object_id="inbox")
    assert replacement.entity_id == renamed.entity_id
    assert smtp_recipient_entity(hass, original.id) is None
    assert smtp_recipient_entity(hass, replacement.id) == replacement
    registry.async_update_entity(replacement.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    assert smtp_recipient_entity(hass, replacement.id) is None
    for domain, platform in (("sensor", "smtp"), ("notify", "other")):
        other = registry.async_get_or_create(domain, platform, "recipient")
        assert smtp_recipient_entity(hass, other.id) is None


async def _sender(hass, *addresses, name="Office"):
    entry = MockConfigEntry(domain="smtp", title=name, data={
        "sender": f"{name}@example.org", "server": "mail.invalid", "port": 587,
        "encryption": "starttls", "verify_ssl": True,
    }, subentries_data=[{
        "subentry_type": "recipient", "title": "Shared inbox", "unique_id": address, "data": {},
    } for address in addresses])
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_parallel_creation_survives_reload_and_uses_registry_identity(hass, offline_smtp, pbx):
    sender = await _sender(hass)
    assert smtp.smtp_senders(hass) == [{"id": sender.entry_id, "name": sender.title}]
    assert smtp.smtp_recipient_details(hass) == {}
    one, two = await asyncio.gather(
        smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS),
        smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS),
    )
    assert one == two
    assert len(sender.subentries) == 1
    assert smtp.smtp_recipient(hass, one) == {
        "email": ADDRESS, "sender_id": sender.entry_id, "name": sender.title,
    }
    registry = er.async_get(hass)
    registry.async_update_entity(smtp_recipients(hass)[one].entity_id, new_entity_id="notify.renamed")
    assert await hass.config_entries.async_reload(sender.entry_id)
    assert smtp_recipients(hass)[one].entity_id == "notify.renamed"
    assert await smtp.async_recipient_usage(hass, pbx) == {
        one: ({"id": one, "email": ADDRESS, "name": sender.title}, []),
    }
    assert await smtp.async_remove_recipient(hass, pbx, one)
    await hass.async_block_till_done()
    assert not sender.subentries
    assert one not in smtp_recipients(hass)
    assert not await smtp.async_remove_recipient(hass, pbx, one)


async def test_existing_inbox_is_reused_and_never_owned(hass, offline_smtp, pbx):
    first = await _sender(hass, ADDRESS)
    second = await _sender(hass, ADDRESS, name="Home")
    recipient = await smtp.async_ensure_recipient(hass, pbx, first.entry_id, " Ops+voicemail@EXAMPLE.ORG ")
    assert len(first.subentries) == len(second.subentries) == 1
    assert smtp_recipients(hass)[recipient].config_entry_id == first.entry_id
    assert len(smtp.smtp_recipient_details(hass)) == 2
    assert not await smtp.async_recipient_usage(hass, pbx)
    assert not await smtp.async_remove_recipient(hass, pbx, recipient)
    assert len(first.subentries) == 1


async def test_shared_reference_survives_even_when_other_pbx_is_disabled(hass, offline_smtp, pbx):
    from homeassistant.config_entries import ConfigEntryDisabler

    other = MockConfigEntry(domain="voip_stack", disabled_by=ConfigEntryDisabler.USER)
    other.add_to_hass(hass)
    sender = await _sender(hass)
    recipient = await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    assert not await smtp.async_remove_recipient(hass, other, recipient)
    accounts = []
    for owner in (pbx, other):
        row = ConfigSubentry(
            subentry_type="phone", title="Office", unique_id="phone:desk",
            data={"kind": "sip_account", "enabled": False, "voicemail": {"email_recipient": recipient}},
        )
        hass.config_entries.async_add_subentry(owner, row)
        accounts.append(row.subentry_id)
    usage = await smtp.async_recipient_usage(hass, pbx)
    assert set(usage[recipient][1]) == set(accounts)
    hass.config_entries.async_remove_subentry(pbx, accounts[0])
    assert not await smtp.async_remove_recipient(hass, pbx, recipient)
    hass.config_entries.async_remove_subentry(other, accounts[1])
    assert len(sender.subentries) == 1
    assert await smtp.async_remove_recipient(hass, pbx, recipient)
    await hass.async_block_till_done()


@pytest.mark.parametrize("change", ["title", "address", "recreate", "sender"])
async def test_external_edits_do_not_inherit_removal(hass, offline_smtp, pbx, change):
    sender = await _sender(hass)
    recipient = await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    (child,) = sender.subentries.values()
    if change == "title":
        hass.config_entries.async_update_subentry(sender, child, title="Personal inbox")
    elif change == "address":
        manager = hass.config_entries.subentries
        form = await manager.async_init((sender.entry_id, "recipient"), context={
            "source": "reconfigure", "subentry_id": child.subentry_id,
        })
        await manager.async_configure(form["flow_id"], {"recipient": "private@example.org"})
    elif change == "recreate":
        hass.config_entries.async_remove_subentry(sender, child.subentry_id)
        hass.config_entries.async_add_subentry(sender, ConfigSubentry(
            subentry_type="recipient", title=ADDRESS, unique_id=ADDRESS, data={},
        ))
    else:
        hass.config_entries.async_update_entry(sender, data={**sender.data, "sender": "new@example.org"})
    await hass.async_block_till_done()
    assert len(sender.subentries) == 1
    assert recipient in smtp_recipients(hass)
    assert not await smtp.async_recipient_usage(hass, pbx)
    assert not await smtp.async_remove_recipient(hass, pbx, recipient)
    assert len(sender.subentries) == 1


async def test_disabling_recipient_does_not_create_an_alternative(hass, offline_smtp, pbx):
    from homeassistant.exceptions import HomeAssistantError

    sender = await _sender(hass)
    recipient = await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    entity = smtp_recipients(hass)[recipient]
    er.async_get(hass).async_update_entity(entity.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    assert smtp.smtp_recipient(hass, recipient) is None
    assert not await smtp.async_remove_recipient(hass, pbx, recipient)
    with pytest.raises(HomeAssistantError):
        await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    assert len(sender.subentries) == 1


async def test_removed_or_disabled_sender_never_creates_a_recipient(hass, offline_smtp, pbx):
    from homeassistant.config_entries import ConfigEntryDisabler
    from homeassistant.exceptions import HomeAssistantError

    sender = await _sender(hass)
    await hass.config_entries.async_set_disabled_by(sender.entry_id, ConfigEntryDisabler.USER)
    assert not smtp.smtp_senders(hass)
    with pytest.raises(HomeAssistantError):
        await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    assert not sender.subentries
    await hass.config_entries.async_remove(sender.entry_id)
    with pytest.raises(HomeAssistantError):
        await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)


async def test_failed_flow_is_closed_and_redacted(hass, pbx, offline_smtp, monkeypatch):
    from homeassistant.exceptions import HomeAssistantError

    sender = await _sender(hass)
    manager = hass.config_entries.subentries

    async def unavailable(*_args):
        raise RuntimeError("Private server details")

    monkeypatch.setattr(manager, "async_configure", unavailable)
    with pytest.raises(HomeAssistantError) as error:
        await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    assert str(error.value) == "SMTP recipient unavailable"
    assert not manager.async_progress()
    assert not sender.subentries
    assert not await smtp.async_recipient_usage(hass, pbx)


async def test_only_the_original_subentry_can_be_removed_even_with_domain_case_variants(
    hass, offline_smtp, pbx,
):
    sender = await _sender(hass, "different@example.org")
    (manual,) = sender.subentries.values()
    recipient = await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    hass.config_entries.async_update_subentry(sender, manual, unique_id="Ops+voicemail@EXAMPLE.ORG")
    await hass.async_block_till_done()
    assert await smtp.async_remove_recipient(hass, pbx, recipient)
    await hass.async_block_till_done()
    assert list(sender.subentries) == [manual.subentry_id]


async def test_reload_can_finish_before_the_flow_returns(hass, offline_smtp, pbx, monkeypatch):
    sender = await _sender(hass)
    manager = hass.config_entries.subentries
    configure = manager.async_configure

    async def completed(*args):
        result = await configure(*args)
        await hass.async_block_till_done()
        return result

    monkeypatch.setattr(manager, "async_configure", completed)
    monkeypatch.setattr(smtp, "_RELOAD_TIMEOUT", 0.1)
    recipient = await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    assert smtp_recipients(hass)[recipient].config_entry_id == sender.entry_id


async def test_retry_after_failed_setup_keeps_single_subentry_and_ownership(
    hass, offline_smtp, pbx, monkeypatch,
):
    from homeassistant.components import smtp as integration
    from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError

    sender = await _sender(hass)

    async def unavailable(*_args):
        raise ConfigEntryNotReady("Test outage")

    with monkeypatch.context() as patch:
        patch.setattr(integration, "async_setup_entry", unavailable)
        patch.setattr(smtp, "_RELOAD_TIMEOUT", 1)
        with pytest.raises(HomeAssistantError):
            await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
        await hass.async_block_till_done()
        assert len(sender.subentries) == 1
        assert not await smtp.async_recipient_usage(hass, pbx)
    assert await hass.config_entries.async_reload(sender.entry_id)
    recipient = await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    (child,) = sender.subentries.values()
    records = await Store(hass, 1, f"voip_stack.smtp_recipients.{pbx.entry_id}").async_load()
    assert records == {child.subentry_id: {
        "sender_id": sender.entry_id, "sender": "Office@example.org", "email": ADDRESS, "registry_id": recipient,
    }}
    assert await smtp.async_remove_recipient(hass, pbx, recipient)
    await hass.async_block_till_done()


async def test_redelivery_and_concurrent_explicit_removal(hass, pbx, offline_smtp):
    sender = await _sender(hass)
    recipient = await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    again = await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    assert recipient == again
    results = await asyncio.gather(
        smtp.async_remove_recipient(hass, pbx, recipient),
        smtp.async_remove_recipient(hass, pbx, recipient),
    )
    assert sorted(results) == [False, True]
    await hass.async_block_till_done()
    assert not sender.subentries
    assert recipient not in smtp_recipients(hass)
    assert not await smtp.async_recipient_usage(hass, pbx)


@pytest.mark.parametrize("address", ["", "one@example.org,two@example.org", "a@a.org\r\nBcc: other@example.org"])
async def test_no_flow_for_invalid_recipient(hass, pbx, offline_smtp, address):
    sender = await _sender(hass)
    with pytest.raises(ValueError):
        await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, address)
    assert not sender.subentries
    assert not hass.config_entries.subentries.async_progress()


async def test_removal_waits_for_other_notify_targets_to_return(hass, pbx, offline_smtp, monkeypatch):
    from homeassistant.components import smtp as integration

    sender = await _sender(hass, "keep@example.org")
    (kept_id,) = smtp_recipients(hass)
    remove_id = await smtp.async_ensure_recipient(hass, pbx, sender.entry_id, ADDRESS)
    setup = integration.async_setup_entry

    async def delayed(*args):
        await asyncio.sleep(0)
        return await setup(*args)

    monkeypatch.setattr(integration, "async_setup_entry", delayed)
    assert await smtp.async_remove_recipient(hass, pbx, remove_id)
    assert smtp.smtp_recipient(hass, kept_id) is not None
    assert remove_id not in smtp_recipients(hass)
