"""Admin contact email and per-account voicemail controls in the Contacts panel."""

import pytest

from .test_contacts_panel_browser import calls, linked_panel, open_panel

pytestmark = [pytest.mark.browser_real, pytest.mark.js_runtime]


@pytest.fixture
def contacts():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page)
        page.evaluate("""() => {
          accounts[0].extension = "3000";
          accounts[0].usage = {};
          for (const row of accounts) row.voicemail = {
            enabled:false, transcription_enabled:false, recipient:"", has_recipient:false, sender_id:"",
            can_remove:false, revision:"initial-" + row.subentry_id,
          };
          handlers.list = async () => ({total:1,items:person ? [person] : [{
            ...fixtures.desk, name:"Office", display_name:"Office", extension:"3000", kind:"sip_account",
            subentry_id:"desk", source_id:"directory",
          }]});
          window.senders = [{id:"work", name:"Work SMTP"}];
          window.unused = [];
          handlers.accounts = async req => ({entry_id:"pbx", accounts:structuredClone(accounts),
            contact:person, smtp_senders:senders, unused_recipients:unused});
          handlers.save = async req => {
            person = {...req.contact, id:"office", source_id:"manual", revision:"next-contact"};
            return {contact:person};
          };
          handlers.set_voicemail = async req => {
            const box = accounts.find(row => row.subentry_id === req.subentry_id).voicemail;
            if (req.delivery !== "keep") {
              box.has_recipient = req.delivery === "contact";
              box.recipient = box.has_recipient ? req.email : "";
              box.sender_id = req.sender_id;
            }
            box.enabled = req.enabled;
            box.transcription_enabled = req.transcription_enabled;
            box.revision = "next-" + req.subentry_id;
            return {voicemail:structuredClone(box), removal_skipped:false};
          };
          return panel.loadList();
        }""")
        yield page
        browser.close()


def open_office(page, *, recipient="", managed=True):
    page.evaluate("""({recipient, managed}) => {
      if (recipient) Object.assign(accounts[0].voicemail, {
        enabled:true, recipient, has_recipient:true, can_remove:managed, sender_id:"work",
      });
    }""", {"recipient": recipient, "managed": managed})
    page.get_by_role("button", name="Contact details · Office").click()
    return page.get_by_role("dialog")


def test_extension_3000_can_enable_voicemail_without_an_existing_contact(contacts):
    from playwright.sync_api import expect

    page = contacts
    page.evaluate("panel.hass = {...panel.hass, language:'it'}")
    page.get_by_role("button", name="Scheda contatto · Office").click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_have_accessible_name("Scheda contatto · 3000")
    expect(dialog).to_contain_text("Office · 3000")
    email = dialog.get_by_label("Indirizzo email")
    email.fill("not-an-address")
    dialog.get_by_role("button", name="Salva", exact=True).click()
    assert not calls(page, "save")
    email.fill("office@example.org")
    dialog.get_by_label("Segreteria", exact=True).check()
    dialog.get_by_label("Trascrivi i nuovi messaggi").check()
    delivery = dialog.get_by_role("checkbox", name="Invia a office@example.org", exact=True)
    expect(delivery).not_to_be_checked()
    delivery.check()
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    assert not calls(page, "set_voicemail")
    dialog.get_by_role("button", name="Salva", exact=True).click()
    expect(page.get_by_text("Contatto salvato.")).to_be_visible()
    assert calls(page, "accounts")[0]["include_voicemail"]
    saved, = calls(page, "save")
    assert saved["contact"]["email"] == "office@example.org"
    assert saved["contact"]["account_links"] == [{"entry_id": "pbx", "subentry_id": "desk"}]
    assert saved["contact"]["numbers"] == [] and "create_account" not in saved
    assert calls(page, "set_voicemail") == [{
        "type": "voip_stack/contacts/set_voicemail", "contact_id": "office", "subentry_id": "desk",
        "enabled": True, "transcription_enabled": True, "revision": "initial-desk",
        "delivery": "contact", "sender_id": "work", "email": "office@example.org",
        "remove_previous": False, "confirm_delete": False,
    }]


def test_email_change_keeps_delivery_until_explicitly_moved(contacts):
    from playwright.sync_api import expect

    page = contacts
    dialog = open_office(page, recipient="old@example.org")
    email = dialog.get_by_label("Email address")
    email.fill("next@example.org")
    delivery = dialog.get_by_role("group", name="Voicemail by email", exact=True)
    keep = delivery.get_by_role("radio", name="Current recipient: old@example.org", exact=True)
    expect(keep).to_be_checked()
    send = delivery.get_by_role("radio", name="Send to next@example.org", exact=True)
    expect(send).to_be_visible()
    expect(send).not_to_be_checked()
    send.check()
    remove = dialog.get_by_label("Also remove old@example.org from SMTP")
    expect(remove).not_to_be_checked()
    expect(dialog).to_contain_text("check that no automations use it")
    remove.check()
    # Consent to deliver to one address must not follow subsequent typing.
    email.fill("new@example.org")
    expect(keep).to_be_checked()
    expect(send).to_have_count(0)
    expect(remove).to_have_count(0)
    save = dialog.get_by_role("button", name="Save", exact=True)
    save.click()
    expect(dialog).to_have_count(0)
    assert not calls(page, "set_voicemail")
    page.get_by_role("button", name="Edit Office", exact=True).click()
    expect(email).to_have_value("new@example.org")
    expect(keep).to_be_checked()
    save.click()
    expect(dialog).to_have_count(0)
    assert not calls(page, "set_voicemail")
    page.get_by_role("button", name="Edit Office", exact=True).click()
    expect(keep).to_be_checked()
    delivery.get_by_role("radio", name="Send to new@example.org", exact=True).check()
    expect(remove).not_to_be_checked()
    assert not calls(page, "set_voicemail")
    save.click()
    expect(dialog).to_have_count(0)
    action, = calls(page, "set_voicemail")
    assert action["delivery"] == "contact" and action["email"] == "new@example.org"
    assert not action["remove_previous"]


def test_italian_voicemail_choices_follow_email_and_precede_numbers(contacts):
    from playwright.sync_api import expect

    page = contacts
    page.evaluate("""() => {
      Object.assign(accounts[0].voicemail, {enabled:true, recipient:"old@example.org",
        has_recipient:true, can_remove:true, sender_id:"work"});
      panel.hass = {...panel.hass, language:'it'};
    }""")
    page.get_by_role("button", name="Scheda contatto · Office").click()
    dialog = page.get_by_role("dialog")
    email = dialog.get_by_label("Indirizzo email")
    email.fill("old@example.org")
    choices = dialog.get_by_role("group", name="Invio dei messaggi vocali via email", exact=True)
    keep = choices.get_by_role("radio", name="Destinatario attuale: old@example.org", exact=True)
    stop = choices.get_by_role("radio", name="Disattiva l'invio via email", exact=True)
    expect(keep).to_be_checked()
    expect(keep).to_have_value("keep")
    expect(stop).to_have_value("off")
    expect(choices.get_by_role("radio")).to_have_count(2)
    email.fill("office@example.org")
    send = choices.get_by_role("radio", name="Invia a office@example.org", exact=True)
    expect(send).to_have_value("contact")
    expect(keep).to_be_checked()
    for label in ("Destinatario attuale: old@example.org", "Invia a office@example.org", "Disattiva l'invio via email"):
        expect(choices.get_by_text(label, exact=True)).to_be_visible()
    mailbox = dialog.locator(".mailbox")
    numbers = dialog.get_by_role("group", name="Numeri", exact=True)
    assert email.bounding_box()["y"] + email.bounding_box()["height"] <= mailbox.bounding_box()["y"]
    assert mailbox.bounding_box()["y"] + mailbox.bounding_box()["height"] <= numbers.bounding_box()["y"]
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    send.check()
    expect(dialog.get_by_label("Rimuovi anche old@example.org da SMTP")).not_to_be_checked()
    assert not calls(page, "save") and not calls(page, "set_voicemail")
    dialog.get_by_role("button", name="Salva", exact=True).click()
    expect(dialog).to_have_count(0)
    action, = calls(page, "set_voicemail")
    assert action["subentry_id"] == "desk" and action["delivery"] == "contact"
    assert action["email"] == "office@example.org" and not action["remove_previous"]


def test_recipient_choices_and_removal_consent_are_per_account(contacts):
    from playwright.sync_api import expect

    page = contacts
    page.evaluate("""Object.assign(accounts[1].voicemail, {enabled:true, recipient:"home@example.org",
      has_recipient:true, can_remove:true, sender_id:"work"})""")
    dialog = open_office(page, recipient="desk@example.org")
    dialog.get_by_label("Link an existing account").select_option("home")
    dialog.get_by_label("Email address").fill("both@example.org")
    desk = dialog.get_by_role("group", name="Office · 3000 · desk", exact=True)
    home = dialog.get_by_role("group", name="Living room · 202 · home", exact=True)
    desk_keep = desk.get_by_role("radio", name="Current recipient: desk@example.org")
    home_keep = home.get_by_role("radio", name="Current recipient: home@example.org")
    expect(desk_keep).to_be_checked()
    expect(home_keep).to_be_checked()
    send = desk.get_by_role("radio", name="Send to both@example.org")
    send.check()
    desk.get_by_label("Also remove desk@example.org from SMTP").check()
    expect(home_keep).to_be_checked()
    home.get_by_role("radio", name="Stop sending email").check()
    expect(send).to_be_checked()
    expect(home.get_by_label("Also remove home@example.org from SMTP")).not_to_be_checked()
    home_keep.check()
    expect(send).to_be_checked()
    assert not calls(page, "save") and not calls(page, "set_voicemail")
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(dialog).to_have_count(0)
    action, = calls(page, "set_voicemail")
    assert action["subentry_id"] == "desk" and action["delivery"] == "contact"
    assert action["email"] == "both@example.org" and action["remove_previous"]


def test_disable_voicemail_needs_confirmation_and_honors_smtp_ownership(contacts):
    from playwright.sync_api import expect

    page = contacts
    dialog = open_office(page, recipient="external@example.org", managed=False)
    dialog.get_by_label("Voicemail", exact=True).uncheck()
    expect(dialog).to_contain_text("permanently deletes")
    expect(dialog.get_by_text("Also remove", exact=False)).to_have_count(0)
    save = dialog.get_by_role("button", name="Save", exact=True)
    save.click()
    confirm = page.get_by_role("dialog", name="Please confirm")
    expect(confirm).to_contain_text("Office · 3000")
    expect(confirm).to_contain_text("messages, settings and PINs")
    confirm.get_by_role("button", name="Cancel").click()
    assert not calls(page, "save") and not calls(page, "set_voicemail")
    save.click()
    confirm.get_by_role("button", name="Disable voicemail").click()
    expect(dialog).to_have_count(0)
    action, = calls(page, "set_voicemail")
    assert action["confirm_delete"] and not action["enabled"] and not action["remove_previous"]
    assert action["delivery"] == "off" and not action["transcription_enabled"]


def test_stopping_email_keeps_messages_and_reports_skipped_removal(contacts):
    from playwright.sync_api import expect

    page = contacts
    page.evaluate("""() => {
        const apply = handlers.set_voicemail;
        handlers.set_voicemail = async req => ({...await apply(req), removal_skipped:true});
    }""")
    dialog = open_office(page, recipient="old@example.org")
    dialog.get_by_role("radio", name="Stop sending email", exact=True).check()
    expect(dialog).to_contain_text("Voicemail stays on and keeps your messages.")
    dialog.get_by_label("Also remove old@example.org from SMTP").check()
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_text("Contact saved. The previous recipient was kept in SMTP.")).to_be_visible()
    action, = calls(page, "set_voicemail")
    assert action["enabled"] and action["delivery"] == "off"
    assert action["remove_previous"] and not action["confirm_delete"]


def test_manual_contact_can_save_an_email_even_when_mailbox_settings_are_unavailable(contacts):
    from playwright.sync_api import expect

    page = contacts
    page.evaluate("""() => {
        person = {...fixtures.pizza, email:"original@example.org"};
        const accounts = handlers.accounts;
        handlers.accounts = async req => {
          if (req.include_voicemail) throw {code:"voicemail_unavailable"};
          return accounts(req);
        };
        return panel.loadList();
    }""")
    page.get_by_role("button", name="Edit Pizza", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit contact")
    expect(dialog).to_contain_text("Voicemail settings are unavailable.")
    expect(dialog.locator(".mailbox")).to_have_count(0)
    email = dialog.get_by_label("Email address")
    expect(email).to_have_value("original@example.org")
    email.fill("pizza@example.org")
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(dialog).to_have_count(0)
    assert calls(page, "save")[0]["contact"]["email"] == "pizza@example.org"
    assert not calls(page, "set_voicemail")


def test_smtp_setup_and_multiple_senders(contacts):
    from playwright.sync_api import expect

    page = contacts
    page.evaluate("senders = []")
    dialog = open_office(page)
    dialog.get_by_label("Email address").fill("desk@example.org")
    dialog.get_by_label("Voicemail", exact=True).check()
    send = dialog.get_by_label("Send to desk@example.org")
    expect(send).to_be_disabled()
    setup = dialog.get_by_role("link", name="Set up SMTP in Home Assistant")
    expect(setup).to_have_attribute("href", "/config/integrations/add?domain=smtp")
    expect(setup).to_have_attribute("target", "_blank")
    page.evaluate('senders = [{id:"first", name:"First"}, {id:"second", name:"Second"}]')
    dialog.get_by_role("button", name="Refresh senders").click()
    send.check()
    save = dialog.get_by_role("button", name="Save", exact=True)
    save.click()
    assert not calls(page, "save")
    dialog.get_by_label("SMTP sender").select_option("second")
    save.click()
    expect(dialog).to_have_count(0)
    assert calls(page, "set_voicemail")[0]["sender_id"] == "second"


def test_same_recipient_can_switch_smtp_sender_without_a_duplicate_address(contacts):
    from playwright.sync_api import expect

    page = contacts
    page.evaluate('senders.push({id:"second", name:"Second SMTP"})')
    dialog = open_office(page, recipient="desk@example.org")
    dialog.get_by_label("Email address").fill("desk@example.org")
    choices = dialog.get_by_role("group", name="Voicemail by email", exact=True)
    keep = choices.get_by_role("radio", name="Current recipient: desk@example.org", exact=True)
    expect(keep).to_be_checked()
    expect(choices.get_by_role("radio", name="Send to desk@example.org")).to_have_count(0)
    sender = dialog.get_by_role("combobox", name="SMTP sender")
    expect(sender).to_have_value("work")
    sender.select_option("second")
    expect(sender).to_have_value("second")
    expect(keep).to_be_checked()
    expect(choices.get_by_text("desk@example.org")).to_have_count(1)
    expect(dialog.get_by_label("Also remove desk@example.org from SMTP")).to_have_count(0)
    assert not calls(page, "save") and not calls(page, "set_voicemail")
    dialog.get_by_role("button", name="Save", exact=True).click()
    expect(dialog).to_have_count(0)
    action, = calls(page, "set_voicemail")
    assert action["subentry_id"] == "desk" and action["delivery"] == "contact"
    assert action["email"] == "desk@example.org" and action["sender_id"] == "second"
    assert not action["remove_previous"]


def test_failed_second_mailbox_retries_only_the_unsaved_change(contacts):
    from playwright.sync_api import expect

    page = contacts
    page.evaluate("""() => {
      const save = handlers.set_voicemail;
      handlers.set_voicemail = req => {
        if (req.subentry_id === "home") {
          handlers.set_voicemail = save;
          throw {code:"voicemail_transcription_unavailable"};
        }
        return save(req);
      };
    }""")
    dialog = open_office(page)
    dialog.get_by_label("Link an existing account").select_option("home")
    dialog.get_by_label("Email address").fill("office@example.org")
    for group in dialog.locator(".mailbox").all():
        group.get_by_label("Voicemail", exact=True).check()
    dialog.get_by_label("Send to office@example.org").first.check()
    dialog.get_by_label("Transcribe new messages").last.check()
    save = dialog.get_by_role("button", name="Save", exact=True)
    save.click()
    expect(dialog.get_by_role("alert")).to_contain_text("Contact saved. Voicemail changes for Living room")
    expect(dialog.get_by_role("alert")).to_contain_text("speech recognition")
    expect(dialog).to_contain_text("Current recipient: office@example.org")
    dialog.get_by_label("Transcribe new messages").last.uncheck()
    save.click()
    expect(dialog).to_have_count(0)
    assert calls(page, "save")[-1]["previous_revision"] == "next-contact"
    actions = calls(page, "set_voicemail")
    assert [(a["subentry_id"], a["delivery"]) for a in actions] == [
        ("desk", "contact"), ("home", "keep"), ("home", "keep"),
    ]


def test_unused_smtp_recipients_need_explicit_confirmation(contacts):
    from playwright.sync_api import expect

    page = contacts
    page.evaluate("""() => {
        unused = [{id:"old", name:"Office", email:"old@example.org"}];
        handlers.remove_recipient = async () => {unused = []; return {removed:true};};
    }""")
    page.get_by_role("tab", name="Sources").click()
    section = page.get_by_text("SMTP recipients no longer used by voicemail")
    section.click()
    remove = page.get_by_role("button", name="Remove from SMTP · old@example.org")
    remove.click()
    confirm = page.get_by_role("dialog", name="Please confirm")
    expect(confirm).to_contain_text("automations")
    confirm.get_by_role("button", name="Cancel").click()
    assert not calls(page, "remove_recipient")
    remove.click()
    confirm.get_by_role("button", name="Remove from SMTP").click()
    expect(section).to_have_count(0)
    assert calls(page, "remove_recipient") == [{"type": "voip_stack/contacts/remove_recipient", "recipient_id": "old"}]
