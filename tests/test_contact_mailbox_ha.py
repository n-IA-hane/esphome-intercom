"""Admin contact email and per-account delivery through native HA flow owners."""

import asyncio
import json

import pytest

from custom_components.voip_stack.ha.configuration import smtp_delivery
from custom_components.voip_stack.ha.configuration.mailbox_config import mailbox_settings
from custom_components.voip_stack.ha.configuration.phone_config import update_phone_subentry
from .test_contacts_websocket_ha import (
    PREFIX, SECRET, book_lab as book_lab, failed, lab as lab, ok, ws as ws,
)
from .test_linked_contacts_ha import account
from .test_smtp_delivery_ha import _sender, offline_smtp as offline_smtp
from .test_trunk_access_ha import _custom_integrations as _custom_integrations
from .test_voicemail_ha import mailbox_lab as mailbox_lab, speech_entity as speech_entity

pytestmark = pytest.mark.ha

ADDRESS = "team@example.org"
OTHER = "other@example.org"


async def linked(ws, *links, address=ADDRESS):
    result = ok(await ws.call("save", contact={"name": "Office", "email": address,
                                               "account_links": list(links)}))
    return result["contact"]


async def options(ws):
    return ok(await ws.call("accounts", include_voicemail=True))


def settings(result, link):
    return next(row["voicemail"] for row in result["accounts"]
                if row["subentry_id"] == link["subentry_id"])


async def request(ws, contact, link, **changes):
    saved = settings(await options(ws), link)
    return {"contact_id": contact["id"], "subentry_id": link["subentry_id"], "revision": saved["revision"],
            "enabled": True, "transcription_enabled": False, "delivery": "keep", **changes}


async def enable(ws, contact, link, sender, **changes):
    data = await request(ws, contact, link, delivery="contact", email=contact["email"],
                         sender_id=sender.entry_id, **changes)
    return ok(await ws.call("set_voicemail", **data))["voicemail"]


async def test_address_book_alone_never_creates_a_recipient(ws, offline_smtp):
    sender = await _sender(ws.hass)
    link = account(ws, "desk", "3000")
    contact = await linked(ws, link)
    assert contact["email"] == ADDRESS
    assert not sender.subentries
    assert not settings(await options(ws), link)["has_recipient"]
    failed(await ws.call("save", contact={**contact, "email": "invalid\nCc: somebody@example.org"}), "invalid_email")
    legacy = {key: value for key, value in contact.items() if key != "email"}
    latest = ok(await ws.call("save", contact=legacy))["contact"]
    assert latest["email"] == ADDRESS
    assert "email" not in ok(await ws.call("save", contact={**latest, "email": ""}))["contact"]
    assert not sender.subentries and not mailbox_settings(ws.hass, "desk")
    result = ok(await ws.call("accounts"))
    assert "smtp_senders" not in result and all("voicemail" not in row for row in result["accounts"])


async def test_contact_and_native_account_share_one_target_without_import_redirection(ws, offline_smtp):
    sender = await _sender(ws.hass, ADDRESS)
    second = await _sender(ws.hass, name="Branch")
    first = account(ws, "sales", "3000", "Sales")
    other = account(ws, "office", "3001")
    contact = await linked(ws, first, other)
    result = await options(ws)
    assert {s["id"] for s in result["smtp_senders"]} == {sender.entry_id, second.entry_id}
    assert SECRET not in json.dumps(result) and "mail.invalid" not in json.dumps(result)
    target = await enable(ws, contact, first, sender)
    assert target["recipient"] == ADDRESS and not target["can_remove"]
    assert len(sender.subentries) == 1 and not second.subentries
    recipient = mailbox_settings(ws.hass, "sales")["email_recipient"]
    assert not mailbox_settings(ws.hass, "office")
    saved = ok(await ws.call("save", contact={**contact, "email": OTHER}))["contact"]
    assert settings(await options(ws), first)["recipient"] == ADDRESS
    assert mailbox_settings(ws.hass, "sales")["email_recipient"] == recipient
    assert not second.subentries
    changed = await enable(ws, saved, first, second, remove_previous=True)
    assert changed["recipient"] == OTHER and changed["can_remove"]
    assert len(sender.subentries) == len(second.subentries) == 1
    assert mailbox_settings(ws.hass, "sales")["email_recipient"] != recipient
    failed(await ws.call("remove_recipient", recipient_id=recipient), "contact_changed")
    update_phone_subentry(ws.hass, ws.entry, "sales", {"voicemail": {
        "enabled": True, "max_seconds": 50, "email_recipient": recipient}})
    current = await options(ws)
    assert settings(current, first)["recipient"] == ADDRESS
    free, = current["unused_recipients"]
    assert free["email"] == OTHER
    assert ok(await ws.call("remove_recipient", recipient_id=free["id"])) == {"removed": True}
    assert not second.subentries and len(sender.subentries) == 1


async def test_delivery_shared_between_accounts_needs_explicit_cleanup(ws, offline_smtp):
    sender = await _sender(ws.hass)
    one, two = account(ws, "one", "3000", "One"), account(ws, "two", "3001", "Two")
    contact = await linked(ws, one, two)
    await enable(ws, contact, one, sender)
    await enable(ws, contact, two, sender)
    assert len(sender.subentries) == 1
    assert not settings(await options(ws), one)["can_remove"]
    data = await request(ws, contact, one, delivery="off", remove_previous=True)
    assert ok(await ws.call("set_voicemail", **data))["removal_skipped"]
    assert mailbox_settings(ws.hass, "one")["enabled"]
    assert "email_recipient" not in mailbox_settings(ws.hass, "one")
    assert len(sender.subentries) == 1 and settings(await options(ws), two)["can_remove"]
    data = await request(ws, contact, two, delivery="off")
    ok(await ws.call("set_voicemail", **data))
    assert len(sender.subentries) == 1
    free, = (await options(ws))["unused_recipients"]
    await enable(ws, contact, two, sender)
    failed(await ws.call("remove_recipient", recipient_id=free["id"]), "contact_changed")
    data = await request(ws, contact, two, delivery="off", remove_previous=True)
    result = ok(await ws.call("set_voicemail", **data))
    assert not result["removal_skipped"] and not sender.subentries


async def test_voice_settings_reuse_native_mailbox_and_respect_deletion(ws, speech_entity):
    from .test_voicemail_account_flow_ha import global_speech
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    row = phone_subentry_by_endpoint_id(ws.entry, "kitchen")
    link = {"entry_id": ws.entry.entry_id, "subentry_id": row.subentry_id}
    contact = await linked(ws, link)
    msg = await request(ws, contact, link, transcription_enabled=True)
    assert settings(await options(ws), link)["transcription_available"] is False
    failed(await ws.call("set_voicemail", **msg), "voicemail_transcription_unavailable")
    global_speech(ws.hass, speech_entity.entity_id, "it")
    assert settings(await options(ws), link)["transcription_available"] is False
    global_speech(ws.hass, speech_entity.entity_id, "en")
    ready = settings(await options(ws), link)
    assert ready["transcription_available"] and ready["revision"] == msg["revision"]
    assert not speech_entity.received
    result = ok(await ws.call("set_voicemail", **msg))
    assert result["voicemail"]["transcription_enabled"]
    assert mailbox_settings(ws.hass, "kitchen")["max_seconds"] == 2
    failed(await ws.call("set_voicemail", **msg), "contact_changed")
    disable = await request(ws, contact, link, enabled=False, delivery="off")
    failed(await ws.call("set_voicemail", **disable), "voicemail_delete_confirmation")
    assert mailbox_settings(ws.hass, "kitchen")["enabled"]
    ok(await ws.call("set_voicemail", **disable, confirm_delete=True))
    assert not mailbox_settings(ws.hass, "kitchen")


async def test_invalid_or_stale_mailbox_target_never_sends_or_creates_entities(ws, offline_smtp):
    sender = await _sender(ws.hass)
    first, other = account(ws, "sales", "3000", "Sales"), account(ws, "office", "3001")
    contact = await linked(ws, first)
    msg = await request(ws, contact, first, delivery="contact", sender_id=sender.entry_id, email=ADDRESS)
    for payload, code in [
        ({"email": OTHER}, "contact_changed"), ({"email": ""}, "invalid_email"),
        ({"contact_id": "different"}, "contact_changed"), ({"subentry_id": other["subentry_id"]}, "contact_changed"),
        ({"transcription_enabled": True}, "voicemail_transcription_unavailable"),
        ({"sender_id": "missing"}, "smtp_unavailable"),
    ]:
        failed(await ws.call("set_voicemail", **(msg | payload)), code)
    assert not sender.subentries and not mailbox_settings(ws.hass, "sales")


async def test_account_changed_during_smtp_setup_keeps_newer_settings(ws, offline_smtp, monkeypatch):
    sender = await _sender(ws.hass)
    link = account(ws, "sales", "3000")
    contact = await linked(ws, link)
    msg = await request(ws, contact, link, delivery="contact", email=ADDRESS, sender_id=sender.entry_id)
    original = smtp_delivery.async_ensure_recipient
    started, resume = asyncio.Event(), asyncio.Event()

    async def paused(*args):
        started.set()
        await resume.wait()
        return await original(*args)

    monkeypatch.setattr(smtp_delivery, "async_ensure_recipient", paused)
    task = asyncio.create_task(ws.call("set_voicemail", **msg))
    try:
        await asyncio.wait_for(started.wait(), 3)
        update_phone_subentry(ws.hass, ws.entry, "sales", {"voicemail": {"enabled": True, "max_seconds": 10}})
    finally:
        resume.set()
    failed(await task, "contact_changed")
    assert mailbox_settings(ws.hass, "sales") == {"enabled": True, "max_seconds": 10}
    assert len((await options(ws))["unused_recipients"]) == 1


async def test_contact_mailbox_commands_require_admin(ws, hass, hass_ws_client, hass_read_only_access_token):
    link = account(ws, "sales", "3000")
    contact = await linked(ws, link)
    client = await hass_ws_client(hass, hass_read_only_access_token)
    for command, data in [("accounts", {"include_voicemail": True}),
                          ("set_voicemail", await request(ws, contact, link)),
                          ("remove_recipient", {"recipient_id": "recipient"})]:
        await client.send_json_auto_id({"type": PREFIX + command, **data})
        failed(await client.receive_json(), "unauthorized")


async def test_batch_of_nine_hundred_contacts_never_populates_smtp(ws, offline_smtp):
    sender = await _sender(ws.hass)
    content = "Name,Phone,Email\n" + "".join(
        f"Customer {n},+1202555{n:04d},customer{n}@example.org\n" for n in range(900))
    plan = ok(await ws.call("import_preview", format="csv", content=content))
    assert not plan["errors"] and len(plan["contacts"]) == 900
    saved = ok(await ws.call("import_commit", mode="merge", contacts=plan["contacts"], revision=plan["revision"]))
    assert saved["added"] == 900
    assert not sender.subentries and not smtp_delivery.smtp_recipient_details(ws.hass)


@pytest.mark.parametrize(("transcribe", "failure"), [(False, False), (True, False), (True, True)])
async def test_new_contact_recipient_gets_one_real_mime_attachment_without_network(
        ws, speech_entity, offline_smtp, transcribe, failure):
    from unittest.mock import AsyncMock
    from homeassistant.setup import async_setup_component
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    from custom_components.voip_stack.ha.media.mailbox import get_archive
    from custom_components.voip_stack.ha.services.mailbox_services import MailboxServices
    from .test_voicemail_account_flow_ha import global_speech

    hass = ws.hass
    assert await async_setup_component(hass, "media_source", {"media_source": {}})
    sender = await _sender(hass)
    capture = AsyncMock()
    offline_smtp.return_value.__aenter__.return_value.send_message = capture
    global_speech(hass, speech_entity.entity_id, "en")
    speech_entity.fail = failure
    row = phone_subentry_by_endpoint_id(ws.entry, "kitchen")
    link = {"entry_id": ws.entry.entry_id, "subentry_id": row.subentry_id}
    contact = await linked(ws, link)
    await enable(ws, contact, link, sender, transcription_enabled=transcribe)
    if not transcribe:
        contact = ok(await ws.call("save", contact={**contact, "email": OTHER}))["contact"]
        await enable(ws, contact, link, sender)
    capture.assert_not_awaited()

    archive = await get_archive(hass)
    writer = await archive.begin("kitchen", caller="Pat", caller_name="Pat",
                                 caller_number="+12025550129", caller_origin="trunk")
    assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
    message = await writer.finish()
    provider = MailboxServices(hass, archive, {})
    await provider.received("kitchen", message)
    await asyncio.wait_for(archive._deliveries[message["id"]], 5)
    await provider.received("kitchen", message)
    capture.assert_awaited_once()
    mail = capture.await_args.args[0]
    assert mail["To"].addresses[0].addr_spec == (ADDRESS if transcribe else OTHER)
    assert "Pat" in mail["Subject"]
    body = mail.get_body().get_content()
    assert "+12025550129" in body
    assert ("A package arrived" in body) == (transcribe and not failure)
    attachment, = mail.iter_attachments()
    original = archive.segment_path(message["id"], "kitchen")
    assert attachment.get_payload(decode=True) == await hass.async_add_executor_job(original.read_bytes)
    assert archive.counts("kitchen") == (1, 0)


async def test_last_account_removed_keeps_address_and_offers_explicit_recipient_removal(ws, offline_smtp):
    sender = await _sender(ws.hass)
    link = account(ws, "team", "3000")
    contact = await linked(ws, link)
    await enable(ws, contact, link, sender)
    assert ws.hass.config_entries.async_remove_subentry(ws.entry, link["subentry_id"])
    ws.store.prune_directory_accounts(set(), set())
    survivor = ws.store.manual_contact(contact["id"])
    assert survivor and survivor.email == ADDRESS and not survivor.account_links
    assert not survivor.has_directory_target()
    assert len(sender.subentries) == 1
    free, = (await options(ws))["unused_recipients"]
    assert free["email"] == ADDRESS
    await ws.store.async_flush()
    await ws.store.async_load()
    assert ws.store.manual_contact(contact["id"]).email == ADDRESS
    result = ok(await ws.call("save", contact={**survivor.to_dict(), "email": OTHER}))
    assert result["contact"]["email"] == OTHER
    assert (await options(ws))["unused_recipients"] == [free]
    assert len(sender.subentries) == 1



async def test_new_email_replaces_only_the_requested_mailbox_on_same_sender(ws, offline_smtp):
    sender = await _sender(ws.hass)
    link = account(ws, "team", "3000")
    contact = await linked(ws, link)
    await enable(ws, contact, link, sender)
    saved = ok(await ws.call("save", contact={**contact, "email": OTHER}))["contact"]
    result = await enable(ws, saved, link, sender, remove_previous=True)
    assert result["recipient"] == OTHER and result["can_remove"]
    assert [s.unique_id for s in sender.subentries.values()] == [OTHER]
    assert not (await options(ws))["unused_recipients"]


async def test_older_native_account_form_cannot_overwrite_new_contact_delivery(ws, mailbox_lab, offline_smtp):
    from .test_voicemail_account_flow_ha import account_form, submit
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    sender = await _sender(ws.hass)
    row = phone_subentry_by_endpoint_id(ws.entry, "kitchen")
    link = {"entry_id": ws.entry.entry_id, "subentry_id": row.subentry_id}
    contact = await linked(ws, link)
    original = await account_form(ws.hass)
    await enable(ws, contact, link, sender)
    result = await submit(ws.hass, original)
    assert result["type"] == "abort" and result["reason"] == "account_changed"
    target = mailbox_settings(ws.hass, "kitchen")["email_recipient"]
    reopened = await account_form(ws.hass)
    assert target and reopened["data_schema"]({})["voicemail_email_enabled"]
    result = await submit(ws.hass, reopened, settings={"voicemail_enabled": True, "voicemail_email_enabled": False})
    assert result["reason"] == "reconfigure_successful"
    assert not settings(await options(ws), link)["has_recipient"]
    assert len(sender.subentries) == 1


async def test_csv_merge_never_redirects_a_linked_mailbox(ws, offline_smtp):
    sender = await _sender(ws.hass)
    link = account(ws, "team", "3000")
    contact = ok(await ws.call("save", contact={
        "name": "Office", "email": ADDRESS, "account_links": [link],
        "numbers": [{"raw": "+12025550129", "label": "work", "private": False}],
    }))["contact"]
    await enable(ws, contact, link, sender)
    content = f"Name,Phone,Email\nOffice,+12025550129,{OTHER}\n"
    preview = ok(await ws.call("import_preview", format="csv", content=content))
    ok(await ws.call("import_commit", mode="merge", contacts=preview["contacts"], revision=preview["revision"]))
    assert ws.store.contact_for_account(**link).email == OTHER
    assert settings(await options(ws), link)["recipient"] == ADDRESS
    assert [r.unique_id for r in sender.subentries.values()] == [ADDRESS]


async def test_account_checkbox_shows_the_delivery_address_even_for_a_named_recipient(ws, mailbox_lab, offline_smtp):
    from homeassistant.helpers import entity_registry as er

    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    from .test_voicemail_account_flow_ha import account_form, settings as account_settings

    sender = await _sender(ws.hass)
    row = phone_subentry_by_endpoint_id(ws.entry, "kitchen")
    link = {"entry_id": ws.entry.entry_id, "subentry_id": row.subentry_id}
    contact = await linked(ws, link)
    await enable(ws, contact, link, sender)
    target = mailbox_settings(ws.hass, "kitchen")["email_recipient"]
    registry = er.async_get(ws.hass)
    entity = registry.async_get_entity_id("notify", "smtp", f"{sender.entry_id}_{ADDRESS}")
    registry.async_update_entity(entity, name="Team inbox")
    form = await account_form(ws.hass)
    assert target and form["description_placeholders"]["voicemail_delivery"].count(ADDRESS) == 1
    assert "voicemail_email_recipient" not in {k.schema for k in account_settings(form).schema.schema}
    assert form["data_schema"]({})["voicemail_email_enabled"]
    assert settings(await options(ws), link)["recipient"] == ADDRESS
    ws.hass.config_entries.subentries.async_abort(form["flow_id"])

@pytest.mark.parametrize("multiple", [False, True])
async def test_account_opt_in_uses_the_linked_email_and_preserves_delivery_on_contact_change(
    ws, mailbox_lab, offline_smtp, multiple,
):
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    from .test_voicemail_account_flow_ha import account_form, submit, settings as account_settings
    sender = await _sender(ws.hass)
    second = await _sender(ws.hass, name="Branch") if multiple else None
    row = phone_subentry_by_endpoint_id(ws.entry, "kitchen")
    link = {"entry_id": ws.entry.entry_id, "subentry_id": row.subentry_id}
    contact = await linked(ws, link)
    form = await account_form(ws.hass)
    assert form["description_placeholders"]["voicemail_delivery"] == ADDRESS
    assert form["description_placeholders"]["voicemail_contacts_url"] == (
        f"/voip-stack-contacts?entry_id={ws.entry.entry_id}&account={row.subentry_id}")
    fields = {k.schema: v for k, v in account_settings(form).schema.schema.items()}
    assert ("voicemail_email_sender" in fields) == multiple
    choices = {"voicemail_enabled": True, "voicemail_email_enabled": True}
    if second:
        form = await submit(ws.hass, form, settings=choices)
        assert form["errors"]["voicemail_email_sender"] == "phone_mail_sender"
        choices["voicemail_email_sender"] = second.entry_id
    assert not sender.subentries and not (second and second.subentries)
    result = await submit(ws.hass, form, settings=choices)
    assert result["reason"] == "reconfigure_successful"
    current = settings(await options(ws), link)
    assert current["recipient"] == ADDRESS and not current["transcription_enabled"]
    assert current["sender_id"] == (second or sender).entry_id
    assert [s.unique_id for s in (second or sender).subentries.values()] == [ADDRESS]
    ok(await ws.call("save", contact={**contact, "email": OTHER}))
    form = await account_form(ws.hass)
    description = form["description_placeholders"]["voicemail_delivery"]
    assert ADDRESS in description and OTHER in description
    assert (await submit(ws.hass, form, name="Kitchen phone"))["reason"] == "reconfigure_successful"
    assert settings(await options(ws), link)["recipient"] == ADDRESS
    assert [s.unique_id for s in (second or sender).subentries.values()] == [ADDRESS]


async def test_account_email_changed_while_editing_cannot_redirect_delivery(ws, mailbox_lab, offline_smtp):
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    from .test_voicemail_account_flow_ha import account_form, submit
    sender = await _sender(ws.hass)
    row = phone_subentry_by_endpoint_id(ws.entry, "kitchen")
    link = {"entry_id": ws.entry.entry_id, "subentry_id": row.subentry_id}
    contact = await linked(ws, link)
    form = await account_form(ws.hass)
    ok(await ws.call("save", contact={**contact, "email": OTHER}))
    result = await submit(ws.hass, form, settings={"voicemail_enabled": True, "voicemail_email_enabled": True})
    assert result["reason"] == "account_changed"
    assert not sender.subentries and "email_recipient" not in mailbox_settings(ws.hass, "kitchen")


@pytest.mark.parametrize("outcome", ["fresh", "stale"])
async def test_contact_draft_supplies_email_to_native_sip_account(ws, offline_smtp, outcome):
    from .support.ha_frontend import prepare_frontend_dependency
    from .test_voicemail_account_flow_ha import submit

    ws.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(ws.hass)
    sender = await _sender(ws.hass)
    opened = ok(await ws.call("save", contact={"name": "Office", "email": ADDRESS},
                              create_account={"extension": "485"}))
    manager = ws.hass.config_entries.subentries
    form = await manager.async_configure(opened["flow_id"])
    assert form["description_placeholders"]["voicemail_delivery"] == ADDRESS
    if outcome == "stale":
        ok(await ws.call("save", contact={"name": "Other", "email": OTHER, "numbers": [{"raw": "03111111", "label": "work"}]}))
    result = await submit(ws.hass, form, settings={"voicemail_enabled": True, "voicemail_email_enabled": True})
    if outcome == "stale":
        assert result["reason"] == "account_changed" and not sender.subentries
        return
    assert result["type"] == "create_entry"
    row = next(row for row in ws.entry.subentries.values() if row.unique_id == "phone:485")
    assert ws.store.contact_for_account(ws.entry.entry_id, row.subentry_id).email == ADDRESS
    assert smtp_delivery.smtp_recipient(ws.hass, row.data["voicemail"]["email_recipient"])["email"] == ADDRESS


@pytest.mark.parametrize("fault", ["disabled", "unavailable", "reload", "concurrent"])
async def test_native_account_mailbox_refuses_unavailable_or_stale_delivery(
    ws, mailbox_lab, offline_smtp, monkeypatch, fault,
):
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    from .test_voicemail_account_flow_ha import account_form, submit

    row = phone_subentry_by_endpoint_id(ws.entry, "kitchen")
    link = {"entry_id": ws.entry.entry_id, "subentry_id": row.subentry_id}
    contact = await linked(ws, link)
    sender = await _sender(ws.hass) if fault != "unavailable" else None
    form = await account_form(ws.hass)
    if fault == "reload":
        async def fail(*args):
            raise ValueError("private setup detail")
        monkeypatch.setattr(smtp_delivery, "async_ensure_recipient", fail)
    elif fault == "concurrent":
        original = smtp_delivery.async_ensure_recipient

        async def change(*args):
            target = await original(*args)
            ok(await ws.call("save", contact={**contact, "email": OTHER}))
            return target
        monkeypatch.setattr(smtp_delivery, "async_ensure_recipient", change)
    result = await submit(ws.hass, form, settings={
        "voicemail_enabled": fault != "disabled", "voicemail_email_enabled": True,
    })
    if fault == "concurrent":
        assert result["reason"] == "account_changed"
    else:
        expected = "phone_mail_requires_voicemail" if fault == "disabled" else "phone_mail_recipient"
        assert result["errors"]["voicemail_email_enabled"] == expected
        assert not sender or not sender.subentries
    assert "email_recipient" not in mailbox_settings(ws.hass, "kitchen")


async def test_native_account_delivery_and_transcription_change_independently(
    ws, mailbox_lab, offline_smtp, speech_entity,
):
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    from .test_voicemail_account_flow_ha import account_form, global_speech, submit

    global_speech(ws.hass, speech_entity.entity_id, "en")
    row = phone_subentry_by_endpoint_id(ws.entry, "kitchen")
    link = {"entry_id": ws.entry.entry_id, "subentry_id": row.subentry_id}
    await linked(ws, link)
    sender = await _sender(ws.hass)
    other = await _sender(ws.hass, name="Branch")
    for delivery, transcript, selected in (
        (True, True, sender),
        (False, True, None),
        (True, False, sender),
        (True, False, other),
    ):
        form = await account_form(ws.hass)
        result = await submit(ws.hass, form, settings={
            "voicemail_email_enabled": delivery,
            "voicemail_transcription_enabled": transcript,
            **({"voicemail_email_sender": selected.entry_id} if selected else {}),
        })
        assert result["reason"] == "reconfigure_successful"
        current = settings(await options(ws), link)
        assert current["transcription_enabled"] == transcript
        assert current["recipient"] == (ADDRESS if delivery else "")
        assert current["sender_id"] == (selected.entry_id if selected else "")
    assert len(sender.subentries) == len(other.subentries) == 1


async def test_removed_smtp_recipient_can_be_repaired_without_changing_email(ws, offline_smtp):
    sender = await _sender(ws.hass)
    link = account(ws, "sales", "3000", "Sales")
    contact = await linked(ws, link)
    await enable(ws, contact, link, sender)
    old, = sender.subentries
    assert ws.hass.config_entries.async_remove_subentry(sender, old)
    await ws.hass.async_block_till_done()
    missing = settings(await options(ws), link)
    assert missing["has_recipient"] and not missing["recipient"]
    assert missing["recipient_missing"]
    result = await enable(ws, contact, link, sender)
    assert result["recipient"] == ADDRESS and not result["recipient_missing"]
    assert len(sender.subentries) == 1
    assert old not in sender.subentries
    assert settings(await options(ws), link)["recipient"] == ADDRESS
