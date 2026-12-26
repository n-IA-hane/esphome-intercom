"""An admin can publish contacts without putting them in every quick-dial menu."""

import json

import pytest

from .test_contacts_panel_browser import (
    open_panel,
    mount,
    linked_panel,
    calls,
    anna,
    pick_json,
)

pytestmark = [pytest.mark.browser_real, pytest.mark.js_runtime]


def destination_panel(page):
    page.set_viewport_size({"width": 320, "height": 720})
    page.evaluate("""() => {
        window.mode = "quick";
        window.viewers = [];
        handlers.accounts = async () => ({accounts: [
          {subentry_id: "one", name: "Ufficio", extension: "201", username: "desk", enabled: true, contact_id: "other"},
          {subentry_id: "two", name: "Studio", extension: "202", username: "studio", enabled: true},
        ]});
        handlers.list = async () => ({total: 2, items: [
            {...fixtures.desk, id: "office", subentry_id: "office-id", kind: "native",
             display_name: "Annunci ufficio", extension: "7998", directory_visibility: mode,
             shared: mode !== "hidden" && !viewers.length, visible_to: viewers},
            {...fixtures.desk, source_id: "directory", subentry_id: "", kind: "service"}
        ]});
        handlers.set_destination_visibility = async req => {
          window.mode = req.visibility; window.viewers = req.visible_to; return {};
        };
    }""")
    mount(page, "it")
    page.wait_for_function("panel.sourcesData && panel.items.length === 2")
    return page.locator('li[data-id="office"]')


def test_internal_destination_visibility_follows_the_server_in_all_languages():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        row = destination_panel(page)
        button = row.locator(".visibility-button")
        dialog = page.get_by_role("dialog")
        for language, limited in (
            ("en", "Selected extensions only"), ("fr-FR", "Certains postes uniquement"),
            ("ar", "أرقام داخلية محددة فقط"), ("de-DE", "Nur ausgewählte Nebenstellen"),
            ("cs-CZ", "Pouze vybrané linky"), ("pt-BR", "Somente alguns ramais"),
            ("it-IT", "Solo alcuni interni"),
        ):
            page.evaluate("language => panel.hass = {...panel.hass, language}", language)
            page.locator(".guide summary").click()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            button.click()
            scope = dialog.get_by_role("combobox")
            expect(scope).to_have_value("share")
            expect(scope.locator('option[value="selected"]')).to_have_text(limited)
            scope.select_option("selected")
            expect(dialog.locator(".extension-picker select")).to_be_visible()
            assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
            page.keyboard.press("Escape")
        assert not calls(page, "set_destination_visibility")
        expect(row).to_contain_text("Destinazione di chiamata")
        expect(row).to_contain_text("7998")
        expect(row.get_by_text("Visibile in rubrica", exact=True)).to_have_count(0)
        other = page.locator('li[data-id="desk"]')
        expect(other.locator(".visibility-button")).to_have_count(0)
        expect(other.locator(".contact-visibility")).to_contain_text("Tutti")
        expect(page.locator(".guide")).to_contain_text("digitando il numero o il nome")
        expect(button).to_contain_text("Tutti")
        previous = "quick"
        for value in ("book", "hidden", "quick"):
            button.click()
            scope = dialog.get_by_label("Chi lo trova in Rubrica?")
            assert scope.locator("option").all_text_contents() == ["Tutti", "Nessuno", "Solo alcuni interni"]
            scope.select_option("hide" if value == "hidden" else "share")
            quick = dialog.get_by_label("Aggiungi anche ai preferiti")
            if value == "hidden":
                expect(quick).to_be_disabled()
                expect(dialog).to_contain_text("digitando il numero o il nome")
            else:
                quick.set_checked(value == "quick")
            dialog.get_by_role("button", name="Salva").click()
            page.wait_for_function("v => panel.items[0].directory_visibility === v", arg=value)
            expect(button).to_contain_text({"quick":"Nei preferiti comuni","book":"Solo in rubrica",
                                            "hidden":"Solo composizione diretta"}[value])
            assert calls(page, "set_destination_visibility")[-1] == {
                "type": "voip_stack/contacts/set_destination_visibility", "subentry_id": "office-id",
                "visibility": value, "previous": previous, "visible_to": [], "previous_visible_to": [],
            }
            previous = value
        assert not calls(page, "set_share") and not calls(page, "set_presentation")
        browser.close()


def test_destination_picker_keeps_restrictions_until_explicit_save():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        row = destination_panel(page)
        dialog = page.get_by_role("dialog")
        button = row.locator(".visibility-button")
        button.click()
        scope = dialog.get_by_label("Chi lo trova in Rubrica?")
        scope.select_option("selected")
        add = dialog.get_by_label("Interni", exact=True)
        save = dialog.get_by_role("button", name="Salva")
        expect(save).to_be_disabled()
        add.select_option("one")
        add.select_option("two")
        expect(dialog.locator(".extension-chip")).to_have_count(2)
        assert not calls(page, "set_destination_visibility")
        save.click()
        expect(button).to_contain_text("2 interni")
        assert calls(page, "set_destination_visibility")[-1]["visible_to"] == ["one", "two"]
        button.click()
        expect(dialog.get_by_label("Aggiungi anche ai preferiti")).to_be_checked()
        dialog.locator(".extension-chip").first.click()
        dialog.locator(".extension-chip").first.click()
        expect(scope).to_have_value("selected")
        expect(save).to_be_disabled()
        expect(dialog).to_contain_text("Scegli almeno un interno")
        dialog.get_by_role("button", name="Annulla").click()
        expect(button).to_contain_text("2 interni")
        assert len(calls(page, "set_destination_visibility")) == 1
        button.click()
        dialog.locator(".extension-chip").first.click()
        dialog.get_by_label("Aggiungi anche ai preferiti").uncheck()
        save.click()
        expect(button).to_contain_text("1 interno")
        assert calls(page, "set_destination_visibility")[-1] == {
            "type":"voip_stack/contacts/set_destination_visibility", "subentry_id":"office-id",
            "previous":"quick", "visibility":"book", "previous_visible_to":["one","two"], "visible_to":["two"],
        }
        button.click()
        scope.select_option("share")
        save.click()
        expect(button).to_contain_text("Tutti")
        assert calls(page, "set_destination_visibility")[-1]["previous_visible_to"] == ["two"]
        assert calls(page, "set_destination_visibility")[-1]["visible_to"] == []
        browser.close()


def test_concurrent_visibility_change_reloads_the_actual_destination():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        row = destination_panel(page)
        page.evaluate("""() => {
            handlers.set_destination_visibility = async () => {
                await new Promise(resolve => { window.finishChange = resolve; });
                window.mode = "book";
                throw new Error("Contacts changed. Refresh and retry.");
            };
        }""")
        button = row.locator(".visibility-button")
        button.click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_role("combobox").select_option("hide")
        dialog.get_by_role("button", name="Salva").click()
        page.evaluate("panel.renderList()")
        assert dialog.evaluate("el => el.inert")
        expect(dialog.locator("select")).to_have_value("hide")
        page.evaluate("finishChange()")
        expect(button).to_contain_text("Solo in rubrica")
        expect(button).to_be_enabled()
        expect(page.locator(".toast")).to_have_text("I contatti sono cambiati. Aggiorna e riprova.")
        browser.close()


@pytest.mark.parametrize(
    "visibility,quick", [(False, False), (True, False), (True, True)]
)
def test_file_visibility_is_distinct_from_quick_dial(visibility, quick):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 320, "height": 720})
        page.evaluate(
            """anna => {
            handlers.import_preview = async () => ({contacts:[anna], errors:[], visibility_options:true});
        }""",
            anna(),
        )
        mount(page)
        page.get_by_role("tab", name="Import").click()
        pick_json(page)
        panel = page.get_by_role("tabpanel")
        visible = panel.get_by_label("List the new contacts in everyone's phonebook")
        pinned = panel.get_by_label("Also add to favorites")
        expect(visible).to_be_checked()
        expect(pinned).not_to_be_checked()
        expect(panel).to_contain_text("Caller identification still works")
        if not visibility:
            pinned.check()
            visible.uncheck()
            expect(pinned).not_to_be_checked()
            expect(pinned).to_be_disabled()
        elif quick:
            pinned.check()
        assert panel.evaluate("el=>el.scrollWidth <= el.clientWidth")
        panel.get_by_role("button", name="Import", exact=True).click()
        page.wait_for_function("requests.some(r=>r.type.endsWith('/import_commit'))")
        assert calls(page, "import_commit") == [
            {
                "type": "voip_stack/contacts/import_commit",
                "mode": "merge",
                "contacts": [anna()],
                "publish": visibility,
                "quick_dial": quick,
            }
        ]
        browser.close()


def test_save_before_account_settings_only_when_the_contact_changed():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page, deep=True)
        page.evaluate("""() => {
            window.requests.length=0;
            customElements.define('ha-form',class extends HTMLElement {
              set schema(s) {this.textContent='Existing account';}
            });
            panel.hass.callApi=async(method,url,data)=>{
                if(method==='POST') {
                  window.editedId=data.subentry_id;
                  return {flow_id:'edit',type:'form',step_id:'sip_account',handler:['pbx','phone'],data_schema:[]};
                }
                return {};
            };
        }""")
        dialog = page.get_by_role("dialog", name="Edit contact")
        control = dialog.get_by_role("button", name="Configure SIP account · Office")
        expect(control).to_be_visible()
        dialog.get_by_label("Number", exact=True).first.fill("03222222")
        expect(
            dialog.get_by_role("button", name="Save and configure SIP account · Office")
        ).to_be_visible()
        dialog.get_by_label("Number", exact=True).first.fill("03111111")
        control.click()
        account = page.get_by_role("dialog", name="SIP account · Office")
        expect(account).to_be_visible()
        assert page.evaluate("window.editedId") == "desk"
        assert not calls(page, "save")
        account.get_by_role("button", name="Cancel").click()
        page.get_by_role("button", name="Contact details · Office").click()
        dialog.get_by_label("Number", exact=True).first.fill("03222222")
        dialog.get_by_role(
            "button", name="Save and configure SIP account · Office"
        ).click()
        expect(account).to_be_visible()
        assert len(calls(page, "save")) == 1
        account.get_by_role("button", name="Cancel").click()
        expect(account).to_have_count(0)
        browser.close()


def test_bulk_quick_dial_and_select_ringtone_on_an_existing_contact():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""() => {
          const original=handlers.sources;
          handlers.sources=async()=>({...await original(),entry_id:"pbx",ringtones:[{value:"ring1",label:"Amber"}]});
          handlers.accounts=async()=>({entry_id:"pbx",accounts:[],contact:fixtures.pizza});
          handlers.set_presentation=async()=>({count:1});
        }""")
        mount(page, "it")
        page.wait_for_function("panel.sourcesData?.entry_id === 'pbx'")
        page.get_by_role("listitem").filter(has_text="Pizza").get_by_role(
            "checkbox"
        ).check()
        page.get_by_role("button", name="Rimuovi dai preferiti").click()
        page.wait_for_function("requests.some(r=>r.type.endsWith('/set_presentation'))")
        (bulk,) = calls(page, "set_presentation")
        assert (
            bulk["targets"] == [{"source_id": "manual", "id": "pizza"}]
            and bulk["quick_dial"] is False
        )
        page.get_by_role("listitem").filter(has_text="Pizza").get_by_role(
            "button", name="Modifica Pizza"
        ).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("Aggiungi anche ai preferiti").uncheck()
        dialog.get_by_label("Suoneria", exact=True).select_option("ring1")
        dialog.get_by_role("button", name="Salva", exact=True).click()
        expect(dialog).to_have_count(0)
        (saved,) = calls(page, "save")
        assert (
            saved["contact"]["ringtone_id"] == "ring1"
            and saved["contact"]["quick_dial"] is False
        )
        browser.close()


def test_guided_migration_opens_an_editable_suggestion_without_linking_automatically():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate(
            """anna => {
          handlers.import_preview=async()=>({contacts:[anna],errors:[],visibility_options:true,
            suggestions:[{name:'Anna',contact:anna.id,extension:'418'}]});
          handlers.accounts=async()=>({contact:anna,accounts:[],entry_id:'pbx'});
          handlers.export=async()=>({content:JSON.stringify(anna),count:1});
        }""",
            anna(),
        )
        mount(page)
        page.get_by_role("button", name="Export", exact=True).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("Export format").select_option("migration")
        with page.expect_download():
            dialog.get_by_role("button", name="Download").click()
        assert calls(page, "export")[0]["migration"]
        page.get_by_role("tab", name="Import", exact=True).click()
        pick_json(page, content=json.dumps(anna()).encode())
        page.get_by_role("button", name="Import", exact=True).click()
        page.get_by_role("button", name="Review account").click()
        expect(dialog.get_by_role("radio", name="Create a new SIP account", exact=True)).to_be_checked()
        extension = dialog.get_by_label("Extension number", exact=True)
        expect(extension).to_have_value("418")
        expect(dialog.get_by_text("Dial 418 to call this person.")).to_be_visible()
        extension.fill("419")
        expect(dialog.get_by_text("Dial 419 to call this person.")).to_be_visible()
        expect(dialog.get_by_role("button", name="Review phone login", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Cancel").click()
        assert not calls(page, "save")
        assert calls(page, "accounts")[0]["contact_id"] == "anna"
        browser.close()


def test_contacts_follow_the_home_assistant_user_language_on_each_tab():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 320, "height": 720})
        mount(page)
        page.wait_for_function("panel.sourcesData?.sources?.length")
        for language, title in (
            ("it-IT", "Rubrica e interni"),
            ("de-DE", "Kontakte und Nebenstellen"),
            ("fr-FR", "Contacts et postes"),
            ("pt-BR", "Contatos e ramais"),
            ("cs-CZ", "Kontakty a linky"),
            ("ar", "جهات الاتصال والأرقام الداخلية"),
            ("en", "Contacts and extensions"),
        ):
            state = page.evaluate("""async language => {
                document.documentElement.dir = language === "ar" ? "rtl" : "ltr";
                panel.hass = {...panel.hass, language, locale: {language: "de"}};
                const root = panel.shadowRoot;
                const widths = [];
                for (const id of ["sources", "import", "contacts"]) {
                    panel.selectTab(id);
                    widths.push(document.documentElement.scrollWidth);
                }
                await panel.openEditor(null);
                const dialog = panel.editDialog;
                const heading = root.querySelector("h1").textContent;
                const visible = dialog.innerText;
                const overflow = dialog.scrollWidth - dialog.clientWidth;
                dialog.close();
                return {heading, widths, visible, overflow};
            }""", language)
            assert state["heading"] == title
            assert max(state["widths"]) <= 320 and state["overflow"] <= 1
            assert "[object " not in state["visible"] and "null" not in state["visible"].splitlines()
        page.evaluate("panel.hass = {...panel.hass, language:undefined, locale:{language:'it'}}")
        assert page.locator("h1").inner_text() == "Rubrica e interni"
        browser.close()


def test_visibility_is_independent_of_quick_dial_and_account_creation():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""() => {
            const original = handlers.sources;
            handlers.sources = async () => ({...await original(), entry_id: "pbx"});
            handlers.accounts = async () => ({entry_id: "pbx", accounts: [], contact: null});
        }""")
        mount(page, "it")
        page.wait_for_function("panel.sourcesData?.entry_id")
        row = page.locator('li[data-id="pizza"]')
        row.locator(".visibility-button").click()
        dialog = page.get_by_role("dialog")
        assert dialog.locator("option").all_text_contents() == ["Tutti", "Nessuno", "Solo alcuni interni"]
        dialog.get_by_role("button", name="Annulla").click()
        synced = page.locator('li[data-id="mom"]')
        synced.locator(".visibility-button").click()
        expect(dialog.get_by_role("combobox")).to_have_value("inherit")
        expect(dialog.locator('option[value="inherit"]')).to_have_text("Come nella rubrica di origine")
        dialog.get_by_role("button", name="Annulla").click()
        page.get_by_role("button", name="Aggiungi contatto", exact=True).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("Nome", exact=True).fill("Alex")
        dialog.get_by_label("Numero", exact=True).fill("020000000")
        visible = dialog.get_by_label("Chi lo trova in Rubrica?")
        quick = dialog.get_by_label("Aggiungi anche ai preferiti")
        private = dialog.get_by_label("Nascondi questo numero in rubrica e nei file esportati", exact=True)
        visible.select_option("hide")
        expect(quick).to_be_disabled()
        expect(dialog).to_contain_text("Anche per i contatti nascosti")
        visible.select_option("share")
        private.check()
        expect(dialog.get_by_text("Tutti i numeri sono nascosti.", exact=False)).to_be_visible()
        expect(dialog).to_contain_text("I numeri nascosti non compaiono in rubrica o nei file esportati. Il centralino continua a riconoscere chi chiama e a inoltrare le chiamate a questi numeri.")
        expect(visible).to_be_disabled()
        expect(quick).not_to_be_checked()
        expect(quick).to_be_disabled()
        private.uncheck()
        expect(dialog.get_by_text("I numeri nascosti non compaiono", exact=False)).to_be_hidden()
        expect(dialog.get_by_text("Tutti i numeri sono nascosti.", exact=False)).to_be_hidden()
        expect(visible).to_be_enabled()
        expect(visible).to_have_value("share")
        quick.uncheck()
        dialog.get_by_role("button", name="Salva", exact=True).click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/save'))")
        saved, = calls(page, "save")
        assert "create_account" not in saved and saved["contact"]["account_links"] == []
        assert saved["contact"]["share_override"] == "share" and not saved["contact"]["quick_dial"]
        assert "visible_to" not in saved["contact"]
        browser.close()


def personal_phonebook(page):
    page.set_viewport_size({"width": 360, "height": 720})
    page.evaluate("""() => {
        const original = handlers.sources;
        handlers.sources = async () => ({...await original(), entry_id: "pbx"});
        fixtures.pizza.visible_to = ["old"];
        fixtures.pizza.share_override = "share";
        fixtures.pizza.shared = false;
        fixtures.pizza.quick_dial = true;
        handlers.accounts = async req => ({entry_id: "pbx", accounts: [
            {subentry_id: "other", name: "Kitchen", extension: "201", username: "kitchen", contact_id: "mom"},
            {subentry_id: "old", name: "Desk", extension: "202", username: "desk", enabled: false},
        ], contact: req.contact_id ? fixtures.pizza : null});
        handlers.set_contact_visibility = async req => {
          Object.assign(req.contact_id === "mom" ? fixtures.mom : fixtures.pizza, {
            visible_to: req.visible_to, quick_dial: req.quick_dial, share_override: req.value,
            shared: req.value === "share" && !req.visible_to.length,
          });
          return {};
        };
    }""")
    mount(page)
    page.wait_for_function("panel.sourcesData?.entry_id && panel.items.length === 3")


@pytest.mark.parametrize("contact,source", [("pizza", "manual"), ("mom", "src1")])
def test_contact_visibility_is_independent_of_linked_accounts_and_source_rules(contact, source):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        personal_phonebook(page)
        button = page.locator(f'li[data-id="{contact}"] .visibility-button')
        dialog = page.get_by_role("dialog")
        button.click()
        scope = dialog.get_by_label("Who can find this in Phonebook?")
        if source == "manual":
            expect(scope).to_have_value("selected")
            expect(dialog.get_by_label("Also add to favorites")).to_be_checked()
            dialog.locator(".extension-chip").click()
        else:
            expect(scope).to_have_value("inherit")
            scope.select_option("selected")
        add = dialog.get_by_label("Extensions", exact=True)
        expect(add).to_contain_text("Kitchen")
        add.select_option("other")
        dialog.get_by_label("Also add to favorites").uncheck()
        assert not calls(page, "set_contact_visibility")
        dialog.get_by_role("button", name="Save").click()
        expect(button).to_contain_text("1 extension")
        expect(button).to_contain_text("Phonebook only")
        assert calls(page, "set_contact_visibility") == [{
            "type": "voip_stack/contacts/set_contact_visibility", "contact_id": contact, "source_id": source,
            "value": "share", "quick_dial": False, "visible_to": ["other"],
            "previous_visible_to": ["old"] if source == "manual" else [],
            "previous_override": "share" if source == "manual" else "inherit",
            "previous_quick_dial": True,
        }]
        button.click()
        expect(scope).to_have_value("selected")
        expect(dialog.locator(".extension-chip")).to_contain_text("Kitchen")
        reset = "inherit" if source != "manual" else "hide"
        scope.select_option(reset)
        dialog.get_by_role("button", name="Save").click()
        expect(button).to_contain_text("Use address book settings" if source != "manual" else "Nobody")
        command = calls(page, "set_contact_visibility")[-1]
        assert command["value"] == reset and command["visible_to"] == [] and command["previous_visible_to"] == ["other"]
        assert command["previous_override"] == "share" and command["previous_quick_dial"] is False
        assert not calls(page, "set_share") and not calls(page, "set_presentation")
        browser.close()


@pytest.mark.parametrize("contact", ["pizza", "mom"])
def test_stale_visibility_editor_keeps_the_original_choice_until_server_refresh(contact):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""id => {
          const sources=handlers.sources;
          handlers.sources=async()=>({...await sources(),entry_id:"pbx"});
          Object.assign(fixtures[id], {share_override:"share",shared:true,quick_dial:true});
          handlers.set_contact_visibility=async()=>{
            throw {code:"contact_changed",message:"Contacts changed. Refresh and retry."};
          };
        }""", contact)
        mount(page)
        button = page.locator(f'li[data-id="{contact}"] .visibility-button')
        button.click()
        dialog = page.get_by_role("dialog")
        # A concurrent editor hides this contact while the open dialog still shows Everyone.
        page.evaluate("""id => Object.assign(fixtures[id], {share_override:"hide",shared:false})""", contact)
        dialog.get_by_label("Also add to favorites").uncheck()
        dialog.get_by_role("button", name="Save").click()
        expect(button).to_contain_text("Nobody")
        expect(page.locator(".toast")).to_have_text("Contacts changed. Refresh and retry.")
        command, = calls(page, "set_contact_visibility")
        assert command["previous_override"] == "share" and command["previous_quick_dial"] is True
        assert command["value"] == "share" and command["quick_dial"] is False
        assert command["previous_visible_to"] == command["visible_to"] == []
        browser.close()


@pytest.mark.parametrize("action", ["create", "retain", "clear"])
def test_manual_contact_editor_preserves_and_validates_the_audience(action):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        personal_phonebook(page)
        dialog = page.get_by_role("dialog")
        save = dialog.get_by_role("button", name="Save", exact=True)
        scope = dialog.get_by_label("Who can find this in Phonebook?")
        if action == "create":
            page.get_by_role("button", name="Add contact", exact=True).click()
            dialog.get_by_label("Name", exact=True).fill("Alex")
            dialog.get_by_label("Number", exact=True).fill("020000000")
            scope.select_option("selected")
            dialog.get_by_label("Extensions", exact=True).select_option("other")
            dialog.locator(".extension-chip").click()
            expect(save).to_be_disabled()
            expect(scope).to_have_value("selected")
            dialog.get_by_label("Extensions", exact=True).select_option("other")
            expected = ["other"]
        else:
            page.get_by_role("button", name="Edit Pizza", exact=True).click()
            expect(scope).to_have_value("selected")
            expect(dialog.locator(".extension-chip")).to_contain_text("Desk")
            if action == "clear":
                scope.select_option("share")
            expected = [] if action == "clear" else ["old"]
        dialog.get_by_role("button", name="Add number").click()
        if expected:
            expect(dialog.locator(".extension-chip")).to_have_count(1)
        save.click()
        expect(dialog).to_have_count(0)
        submitted, = calls(page, "save")
        assert submitted["contact"]["visible_to"] == expected
        assert submitted["contact"]["share_override"] == "share"
        assert not submitted["contact"]["account_links"]
        browser.close()


def test_native_extension_selector_uses_the_same_confirmed_audience_as_the_html_picker():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("customElements.define('ha-selector', class extends HTMLElement {})")
        personal_phonebook(page)
        page.locator('li[data-id="pizza"] .visibility-button').click()
        dialog = page.get_by_role("dialog")
        selector = dialog.locator("ha-selector")
        expect(selector).to_have_count(1)
        options = selector.evaluate("el => el.selector.select")
        assert options["multiple"] and options["mode"] == "dropdown"
        assert [row["value"] for row in options["options"]] == ["other", "old"]
        assert selector.evaluate("el => el.value") == ["old"]

        def change(ids):
            selector.evaluate("""(el, value) =>
              el.dispatchEvent(new CustomEvent("value-changed", {detail:{value}}))""", ids)

        change([])
        save = dialog.get_by_role("button", name="Save")
        expect(save).to_be_disabled()
        expect(dialog.get_by_label("Who can find this in Phonebook?")).to_have_value("selected")
        change(["not-an-account"])
        expect(save).to_be_disabled()
        change(["other", "other"])
        assert not calls(page, "set_contact_visibility")
        save.click()
        expect(dialog).to_have_count(0)
        command, = calls(page, "set_contact_visibility")
        assert command["visible_to"] == ["other"] and command["previous_visible_to"] == ["old"]
        browser.close()


def test_account_with_no_separate_number_never_looks_like_a_hidden_extension():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 360, "height": 740})
        page.evaluate("""() => {
          const base = handlers.sources;
          handlers.sources = async () => ({...await base(), entry_id: "pbx"});
          const phone = {subentry_id:"desk", name:"Office", extension:"998", username:"desk",enabled:true};
          const person = {...fixtures.pizza, id:"office", name:"Office", display_name:"Office",
            numbers:[], shared:false, accounts:[phone], account_links:[{entry_id:"pbx",subentry_id:"desk"}]};
          handlers.list = async () => ({total:1,items:[person]});
          handlers.accounts = async () => ({entry_id:"pbx", accounts:[phone],contact:person});
        }""")
        mount(page, "it")
        row = page.get_by_role("list", name="Interni e servizi").get_by_role("listitem")
        expect(row).to_contain_text("Interno 998")
        expect(row).to_contain_text("Account SIP collegato")
        expect(row).not_to_contain_text("Nascosto")
        expect(row).not_to_contain_text("Aggiunti o importati")
        row.get_by_role("button", name="Modifica Office").click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_text("Office · 998 · desk", exact=True)).to_be_visible()
        expect(dialog.get_by_label("Abilitato", exact=True)).to_have_count(0)
        expect(dialog.get_by_label("Numero", exact=True)).to_have_count(0)
        expect(dialog.get_by_label("Chi lo trova in Rubrica?")).to_be_hidden()
        dialog.get_by_role("button", name="Scollega dalla scheda contatto").click()
        expect(dialog).to_contain_text("Per salvare una scheda separata")
        save = dialog.get_by_role("button", name="Salva", exact=True)
        expect(save).to_be_disabled()
        dialog.get_by_role("button", name="Aggiungi numero", exact=True).click()
        dialog.get_by_label("Numero", exact=True).fill("021234567")
        expect(save).to_be_enabled()
        save.click()
        page.wait_for_function("requests.some(r=>r.type.endsWith('/save'))")
        assert calls(page, "save")[0]["contact"]["account_links"] == []
        assert not calls(page, "delete")
        browser.close()


def test_quick_assignment_is_per_number_and_distinct_from_visibility():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        destination_panel(page)
        page.evaluate("""async () => {
          handlers.list = async () => ({total:1, quick_revision:'rev1', quick_accounts:[
            {subentry_id:'one', extension:'401', name:'Office', automatic:true},
            {subentry_id:'two', extension:'403', name:'Desk', automatic:false}],
            items:[{...fixtures.desk, id:'office', subentry_id:'office-id', kind:'native',
              directory_visibility:'book', display_name:'Supplier', assignments:[
                {key:'office', label:'1234', eligible:['one','two'], selected:['two']},
                {key:'cell', label:'5678', eligible:['one','two'], selected:[]}]}]});
          handlers.assign_quick = async () => ({updated:true});
          await panel.loadList();
        }""")
        row = page.locator('li[data-id="office"]')
        expect(row.locator(".quick-button")).to_have_text("1 su 2")
        row.get_by_title("Gestisci assegnazioni").click()
        dialog = page.get_by_role("dialog")
        dialog.locator(".favorites select").select_option("cell")
        dialog.get_by_role("checkbox", name="Office · 401").check()
        expect(dialog.locator(".visibility select").first).to_be_disabled()
        expect(dialog.locator(".favorites select")).to_be_disabled()
        expect(dialog.get_by_role("status")).to_contain_text("1 su 2 · Ogni stella modifica solo questo numero")
        assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        dialog.get_by_role("button", name="Salva", exact=True).click()
        expect(dialog).to_have_count(0)
        request, = calls(page, "assign_quick")
        assert request["key"] == "cell" and request["add"] == ["one"] and request["remove"] == []
        assert not calls(page, "set_destination_visibility")
        browser.close()


def test_shared_visibility_and_favorites_dialog_reviews_global_removal_per_number():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 320, "height": 720})
        page.set_default_timeout(4000)
        page.evaluate("""() => {
          const sources = handlers.sources;
          handlers.sources = async () => ({...await sources(), entry_id: "pbx"});
          const assignments = [
            {key:"home", label:"1234", automatic:true, personal_count:1, eligible:["a","b"], selected:["a","b"]},
            {key:"work", label:"5678", automatic:false, personal_count:3, eligible:["a","b"], selected:["b"]}];
          handlers.list = async () => ({total:1, quick_revision:"revision", quick_accounts:[
            {subentry_id:"a", extension:"201", name:"Office", automatic:true},
            {subentry_id:"b", extension:"202", name:"Desk", automatic:false},
            {subentry_id:"self", extension:"203", name:"Other", automatic:true}],
            items:[{...fixtures.pizza, quick_dial:true, shared_target:"home", assignments:[...assignments].reverse()}]});
          handlers.remove_all_quick = async req => {
            const row = assignments.find(row => row.key === req.key);
            Object.assign(row, {selected:[], automatic:false, personal_count:0});
            return {updated:true};
          };
        }""")
        mount(page)
        page.wait_for_function("panel.sourcesData?.entry_id")
        row = page.locator('li[data-id="pizza"]')
        expect(row.locator(".quick-button")).to_have_text("2 of 2")
        expect(row.locator('ha-icon[icon="mdi:star"]')).to_have_count(1)
        row.locator(".visibility-button").click()
        dialog = page.locator("dialog[open]").filter(has=page.locator(".favorites"))
        favorites = dialog.locator(".favorites")
        expect(favorites.get_by_role("checkbox")).to_have_count(2)
        expect(favorites.locator("select")).to_have_value("home")
        expect(favorites).not_to_contain_text("Default list")
        expect(favorites).not_to_contain_text("Personal list")
        default = dialog.locator(".visibility input[type=checkbox]")
        default.uncheck()
        expect(favorites.locator("select")).to_be_disabled()
        default.check()
        expect(favorites.locator("select")).to_be_enabled()
        remove = favorites.locator(".danger")
        remove.click()
        confirm = page.get_by_role("dialog", name="Please confirm")
        expect(confirm).to_contain_text("1234")
        expect(confirm).to_contain_text("everyone's favorites")
        confirm.get_by_role("button", name="Cancel").click()
        assert not calls(page, "remove_all_quick")
        favorites.locator("select").select_option("work")
        remove.click()
        expect(confirm).to_contain_text("5678")
        expect(confirm).to_contain_text("including hidden entries")
        expect(confirm).not_to_contain_text("default list")
        confirm.locator(".danger").click()
        expect(dialog).to_have_count(0)
        expect(page.locator(".toast")).to_contain_text("5678 · Favorites updated. · 0 of 2")
        expect(row.locator(".quick-button")).to_have_text("2 of 2")
        assert calls(page, "remove_all_quick") == [{
            "type": "voip_stack/contacts/remove_all_quick", "key": "work", "revision": "revision",
        }]
        assert not calls(page, "assign_quick") and not calls(page, "set_contact_visibility")
        row.locator(".quick-button").click()
        favorites.locator("select").select_option("work")
        expect(remove).to_be_hidden()
        expect(favorites.get_by_role("checkbox").last).not_to_be_checked()
        expect(default).to_be_checked()
        assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        browser.close()


def test_contact_star_count_updates_from_card_and_previews_one_number_before_save():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_default_timeout(4000)
        page.evaluate("""() => {
          const base = hass;
          const sources = handlers.sources;
          handlers.sources = async () => ({...await sources(), entry_id: "pbx"});
          window.hass = language => ({...base(language), connection: {
            subscribeMessage: async (cb, request) => {
              window.subscription = request;
              window.notify = cb;
              cb({revision:"rev1"});
              return () => { window.stopped = true; };
            },
          }});
          const eligible = ["a","b","c","d","e","f"];
          window.selected = eligible;
          window.revision = "rev1";
          handlers.list = async () => ({total:1, quick_revision:revision,
            quick_accounts:eligible.map(id => ({subentry_id:id, name:"Desk "+id, extension:id})),
            items:[{...fixtures.pizza, quick_dial:true, assignments:[
              {key:"work", label:"1234", automatic:true, eligible, selected}]}]});
          handlers.assign_quick = async req => {
            window.selected = selected.filter(id => !req.remove.includes(id));
            window.revision = "rev3";
            notify({revision});
            return {updated:true};
          };
        }""")
        mount(page, "it")
        row = page.locator('li[data-id="pizza"] .quick-button')
        expect(row).to_have_text("6 su 6")
        assert page.evaluate("subscription") == {"type": "voip_stack/phonebook/watch_quick"}
        page.evaluate("() => { selected = selected.slice(0,5); revision = 'rev2'; notify({revision}); }")
        expect(row).to_have_text("5 su 6")
        row.click()
        dialog = page.get_by_role("dialog")
        stars = dialog.locator(".favorites")
        expect(dialog).to_contain_text("Includi nei preferiti comuni")
        expect(dialog).to_contain_text("Le scelte di ciascun account per questi numeri hanno la precedenza")
        expect(stars.get_by_role("status")).to_contain_text("5 su 6")
        stars.get_by_role("checkbox").first.uncheck()
        expect(stars.get_by_role("status")).to_contain_text("4 su 6")
        dialog.get_by_role("button", name="Salva", exact=True).click()
        expect(row).to_have_text("4 su 6")
        assert calls(page, "assign_quick") == [{
            "type": "voip_stack/contacts/assign_quick", "revision": "rev2",
            "key": "work", "add": [], "remove": ["a"],
        }]
        assert not calls(page, "set_contact_visibility")
        page.evaluate("panel.remove()")
        assert page.evaluate("stopped")
        browser.close()
