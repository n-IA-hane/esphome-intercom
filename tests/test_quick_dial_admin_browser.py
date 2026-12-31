"""Who finds an entry in Phonebook and who has it among the favorites, from one dialog."""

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
        window.mode = "visible";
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
            ("en", "Only selected accounts"), ("fr-FR", "Comptes sélectionnés uniquement"),
            ("ar", "الحسابات المحددة فقط"), ("de-DE", "Nur ausgewählte Konten"),
            ("cs-CZ", "Pouze vybrané účty"), ("pt-BR", "Somente contas selecionadas"),
            ("it-IT", "Solo alcuni account"),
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
        previous = "visible"
        for value in ("hidden", "visible"):
            button.click()
            scope = dialog.get_by_label("Chi lo trova in Rubrica?")
            assert scope.locator("option").all_text_contents() == ["Tutti", "Nessuno", "Solo alcuni account"]
            save = dialog.get_by_role("button", name="Salva")
            expect(save).to_be_disabled()
            scope.select_option("hide" if value == "hidden" else "share")
            if value == "hidden":
                expect(dialog).to_contain_text("digitando il numero o il nome")
            save.click()
            page.wait_for_function("v => panel.items[0].directory_visibility === v", arg=value)
            expect(button).to_have_text("Nessuno" if value == "hidden" else "Tutti")
            assert calls(page, "set_destination_visibility")[-1] == {
                "type": "voip_stack/contacts/set_destination_visibility", "subentry_id": "office-id",
                "visibility": value, "previous": previous, "visible_to": [], "previous_visible_to": [],
                "favorites": [],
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
        save.click()
        expect(button).to_contain_text("1 interno")
        assert calls(page, "set_destination_visibility")[-1] == {
            "type":"voip_stack/contacts/set_destination_visibility", "subentry_id":"office-id",
            "previous":"visible", "visibility":"visible", "previous_visible_to":["one","two"], "visible_to":["two"],
            "favorites":[],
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
                window.viewers = ["two"];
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
        expect(button).to_have_text("1 interno")
        expect(button).to_be_enabled()
        expect(page.locator(".toast")).to_have_text("I contatti sono cambiati. Aggiorna e riprova.")
        browser.close()


@pytest.mark.parametrize("visibility", [False, True])
def test_imported_contacts_can_be_listed_and_never_become_favorites(visibility):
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
        expect(visible).to_be_checked()
        expect(panel).to_contain_text("Caller identification still works")
        expect(panel).to_contain_text("Imported contacts are not favorites")
        visible.set_checked(visibility)
        assert panel.evaluate("el=>el.scrollWidth <= el.clientWidth")
        panel.get_by_role("button", name="Import", exact=True).click()
        page.wait_for_function("requests.some(r=>r.type.endsWith('/import_commit'))")
        assert calls(page, "import_commit") == [
            {
                "type": "voip_stack/contacts/import_commit",
                "mode": "merge",
                "contacts": [anna()],
                "publish": visibility,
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


@pytest.mark.parametrize("favorite", [True, False])
def test_bulk_stars_ask_for_the_accounts_and_confirm_the_result(favorite):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 360, "height": 740})
        page.evaluate("""() => {
          const sources=handlers.sources, list=handlers.list;
          handlers.sources=async()=>({...await sources(),entry_id:"pbx"});
          handlers.list=async req=>({...await list(req),visibility_revision:"rows",quick_revision:"stars",
            quick_accounts:[{subentry_id:"a",name:"Studio",extension:"201"},{subentry_id:"b",name:"Desk",extension:"202"}]});
          handlers.bulk_presentation=async()=>({selected:1,changed:1,protected:0,confirmation:"seen"});
        }""")
        mount(page, "it")
        page.wait_for_function("panel.sourcesData?.entry_id && panel.quickRevision")
        page.get_by_role("listitem").filter(has_text="Pizza").get_by_role("checkbox").check()
        page.get_by_role("button", name="Aggiungi ai preferiti" if favorite else "Rimuovi dai preferiti").click()
        dialog = page.get_by_role("dialog")
        everyone = dialog.get_by_role("checkbox", name="Tutti gli account")
        review = dialog.get_by_role("button", name="Controlla le modifiche")
        expect(everyone).to_be_checked()
        everyone.uncheck()
        expect(review).to_be_disabled()
        dialog.get_by_role("checkbox", name="Desk 202").check()
        expect(everyone).to_have_js_property("indeterminate", True)
        expect(dialog).to_contain_text("1 su 2")
        assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        assert not calls(page, "bulk_presentation")
        review.click()
        confirm = page.get_by_role("dialog")
        expect(confirm).to_contain_text("1")
        confirm.get_by_role("button", name="preferiti").click()
        expect(page.locator("dialog[open]")).to_have_count(0)
        payload = {"type": "voip_stack/contacts/bulk_presentation", "filters": {}, "all_results": False,
                   "revision": "rows", "targets": [{"source_id": "manual", "id": "pizza"}],
                   "favorite": favorite, "accounts": ["b"]}
        page.wait_for_function("requests.filter(r => r.type.endsWith('/bulk_presentation')).length === 2")
        preview, saved = calls(page, "bulk_presentation")
        assert {**preview, "filters": {}} == payload
        assert {**saved, "filters": {}} == {**payload, "confirmation": "seen"}
        browser.close()


def test_choosing_a_ringtone_in_the_editor_leaves_the_stars_alone():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""() => {
          const original=handlers.sources;
          handlers.sources=async()=>({...await original(),entry_id:"pbx",ringtones:[{value:"ring1",label:"Amber"}]});
          handlers.accounts=async()=>({entry_id:"pbx",accounts:[],contact:fixtures.pizza});
        }""")
        mount(page, "it")
        page.wait_for_function("panel.sourcesData?.entry_id === 'pbx'")
        page.get_by_role("listitem").filter(has_text="Pizza").get_by_role("button", name="Modifica Pizza").click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("Suoneria", exact=True).select_option("ring1")
        dialog.get_by_role("button", name="Salva", exact=True).click()
        expect(dialog).to_have_count(0)
        (saved,) = calls(page, "save")
        assert saved["contact"]["ringtone_id"] == "ring1"
        assert "quick_dial" not in saved["contact"] and "favorites" not in saved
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


def test_visibility_is_independent_of_favorites_and_account_creation():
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
        assert dialog.locator("option").all_text_contents() == ["Tutti", "Nessuno", "Solo alcuni account"]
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
        expect(dialog).to_contain_text("Un nuovo contatto parte tra i preferiti di tutti gli account")
        private = dialog.get_by_label("Nascondi questo numero in rubrica e nei file esportati", exact=True)
        visible.select_option("hide")
        expect(dialog).to_contain_text("Anche per i contatti nascosti")
        visible.select_option("share")
        private.check()
        expect(dialog.get_by_text("Tutti i numeri sono nascosti.", exact=False)).to_be_visible()
        expect(dialog).to_contain_text("I numeri nascosti non compaiono in rubrica o nei file esportati. Il centralino continua a riconoscere chi chiama e a inoltrare le chiamate a questi numeri.")
        expect(visible).to_be_disabled()
        private.uncheck()
        expect(dialog.get_by_text("I numeri nascosti non compaiono", exact=False)).to_be_hidden()
        expect(dialog.get_by_text("Tutti i numeri sono nascosti.", exact=False)).to_be_hidden()
        expect(visible).to_be_enabled()
        expect(visible).to_have_value("share")
        dialog.get_by_role("button", name="Salva", exact=True).click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/save'))")
        saved, = calls(page, "save")
        assert "create_account" not in saved and saved["contact"]["account_links"] == []
        assert saved["contact"]["share_override"] == "share" and "quick_dial" not in saved["contact"]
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
        handlers.accounts = async req => ({entry_id: "pbx", accounts: [
            {subentry_id: "other", name: "Kitchen", extension: "201", username: "kitchen", contact_id: "mom"},
            {subentry_id: "old", name: "Desk", extension: "202", username: "desk", enabled: false},
        ], contact: req.contact_id ? fixtures.pizza : null});
        handlers.set_contact_visibility = async req => {
          Object.assign(req.contact_id === "mom" ? fixtures.mom : fixtures.pizza, {
            visible_to: req.visible_to, share_override: req.value,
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
            dialog.locator(".extension-chip").click()
        else:
            expect(scope).to_have_value("inherit")
            scope.select_option("selected")
        add = dialog.get_by_label("Extensions", exact=True)
        expect(add).to_contain_text("Kitchen")
        add.select_option("other")
        assert not calls(page, "set_contact_visibility")
        dialog.get_by_role("button", name="Save").click()
        expect(button).to_contain_text("1 extension")
        assert calls(page, "set_contact_visibility") == [{
            "type": "voip_stack/contacts/set_contact_visibility", "contact_id": contact, "source_id": source,
            "value": "share", "visible_to": ["other"], "favorites": [],
            "previous_visible_to": ["old"] if source == "manual" else [],
            "previous_override": "share" if source == "manual" else "inherit",
        }]
        button.click()
        expect(scope).to_have_value("selected")
        expect(dialog.locator(".extension-chip")).to_contain_text("Kitchen")
        reset = "inherit" if source != "manual" else "hide"
        scope.select_option(reset)
        dialog.get_by_role("button", name="Save").click()
        expect(button).to_have_text("Nobody")
        command = calls(page, "set_contact_visibility")[-1]
        assert command["value"] == reset and command["visible_to"] == [] and command["previous_visible_to"] == ["other"]
        assert command["previous_override"] == "share"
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
          Object.assign(fixtures[id], {share_override:"share",shared:true,visible_to:["a"]});
          handlers.set_contact_visibility=async()=>{
            throw {code:"contact_changed",message:"Contacts changed. Refresh and retry."};
          };
        }""", contact)
        mount(page)
        button = page.locator(f'li[data-id="{contact}"] .visibility-button')
        button.click()
        dialog = page.get_by_role("dialog")
        # A concurrent editor hides this contact while the open dialog still shows one account.
        page.evaluate("""id => Object.assign(fixtures[id], {share_override:"hide",shared:false,visible_to:[]})""", contact)
        dialog.get_by_role("combobox").first.select_option("share")
        dialog.get_by_role("button", name="Save").click()
        expect(button).to_contain_text("Nobody")
        expect(page.locator(".toast")).to_have_text("Contacts changed. Refresh and retry.")
        command, = calls(page, "set_contact_visibility")
        assert command["previous_override"] == command["value"] == "share"
        assert command["previous_visible_to"] == ["a"] and command["visible_to"] == []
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


def favorites_panel(page, item, language="en"):
    """One row, three accounts, and a server that keeps what the panel saves."""
    page.set_default_timeout(4000)
    page.evaluate("""item => {
      const sources = handlers.sources;
      handlers.sources = async () => ({...await sources(), entry_id: "pbx"});
      window.row = {...fixtures.pizza, ...item};
      handlers.accounts = async () => ({entry_id: "pbx", accounts: [
        {subentry_id:"a", name:"Studio", extension:"201", username:"studio", enabled:true},
        {subentry_id:"b", name:"Desk", extension:"202", username:"desk", enabled:true},
        {subentry_id:"c", name:"Kitchen", extension:"203", username:"kitchen", enabled:true}]});
      window.revision = 1;
      const save = async ({favorites}) => {
        for (const change of favorites) {
          const kept = row.assignments.find(entry => entry.key === change.key);
          kept.selected = [...kept.selected.filter(id => !change.remove.includes(id)), ...change.add];
        }
        window.revision += 1;
        return {};
      };
      handlers.list = async () => ({total:1, quick_revision:"r"+revision, visibility_revision:"v"+revision,
        quick_accounts:[{subentry_id:"a", name:"Studio", extension:"201"}, {subentry_id:"b", name:"Desk", extension:"202"},
          {subentry_id:"c", name:"Kitchen", extension:"203"}], items:[structuredClone(row)]});
      handlers.assign_quick = save;
      handlers.set_contact_visibility = async request => {
        Object.assign(row, {share_override:request.value, visible_to:request.visible_to, shared:request.value === "share"});
        return save(request);
      };
      handlers.set_destination_visibility = async request => {
        Object.assign(row, {directory_visibility:request.visibility, visible_to:request.visible_to});
        return save(request);
      };
    }""", item)
    mount(page, language)
    page.wait_for_function("panel.sourcesData?.entry_id && panel.items.length === 1")
    return page.locator("li.row"), page.get_by_role("dialog")


def test_stars_of_two_numbers_and_the_audience_are_saved_together():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 320, "height": 720})
        everyone = ["a", "b", "c"]
        row, dialog = favorites_panel(page, {"share_override": "share", "assignments": [
            {"key": "cell", "label": "5678", "eligible": everyone, "selected": everyone},
            {"key": "work", "label": "1234", "eligible": everyone, "selected": ["b"]}]})
        expect(row.locator(".quick-button")).to_have_text("3 of 3")
        row.locator(".quick-button").click()
        number = dialog.get_by_label("Number in favorites")
        everybody = dialog.get_by_role("checkbox", name="All accounts")

        def star(name):
            return dialog.get_by_role("checkbox", name=name)

        save = dialog.get_by_role("button", name="Save", exact=True)
        expect(number).to_be_focused()
        expect(everybody).to_be_checked()
        expect(save).to_be_disabled()
        # Cancelling the only change leaves nothing to save.
        star("Studio 201").uncheck()
        expect(everybody).to_have_js_property("indeterminate", True)
        expect(dialog.locator('ha-icon[icon="mdi:star-half-full"]').first).to_be_visible()
        expect(save).to_be_enabled()
        star("Studio 201").check()
        expect(save).to_be_disabled()
        star("Studio 201").uncheck()
        number.select_option("work")
        expect(star("Studio 201")).not_to_be_checked()
        expect(star("Desk 202")).to_be_checked()
        everybody.click()
        expect(star("Kitchen 203")).to_be_checked()
        # Narrowing the audience drops the stars nobody could use, not the rest.
        dialog.get_by_label("Who can find this in Phonebook?").select_option("selected")
        expect(save).to_be_disabled()
        expect(dialog.locator(".stars")).to_have_count(0)
        dialog.get_by_label("Extensions", exact=True).select_option("a")
        expect(dialog.locator(".stars label")).to_have_count(2)
        expect(star("Studio 201")).to_be_checked()
        assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth + 1")
        assert not calls(page, "assign_quick") and not calls(page, "set_contact_visibility")
        save.click()
        expect(dialog).to_have_count(0)
        assert calls(page, "set_contact_visibility") == [{
            "type": "voip_stack/contacts/set_contact_visibility", "contact_id": "pizza", "source_id": "manual",
            "value": "share", "previous_override": "share", "visible_to": ["a"], "previous_visible_to": [],
            "favorites": [{"key": "cell", "add": [], "remove": ["a"]}, {"key": "work", "add": ["a"], "remove": []}],
        }]
        assert not calls(page, "assign_quick")
        browser.close()


def test_a_linked_person_opens_on_the_number_that_holds_the_stars():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        everyone = ["a", "b", "c"]
        person = {"numbers": [{"raw": "+39 333 000 5678", "e164": "+393330005678", "label": "cell"},
                              {"raw": "055 1234", "e164": "", "label": "work"}],
                  "account_links": [{"entry_id": "pbx", "subentry_id": "a"}],
                  "assignments": [{"key": "cell", "label": "+393330005678", "eligible": everyone, "selected": []},
                                  {"key": "work", "label": "0551234", "eligible": everyone, "selected": []},
                                  {"key": "phone", "label": "SIP · Studio · 201", "eligible": ["b", "c"],
                                   "selected": ["b", "c"], "linked": True}]}
        row, dialog = favorites_panel(page, person)
        # Studio is this person, so it is not missing from the count.
        expect(row.locator(".quick-button")).to_have_text("2 of 2")
        expect(row.locator(".quick-button ha-icon")).to_have_attribute("icon", "mdi:star")
        row.locator(".quick-button").click()
        number = dialog.get_by_label("Number in favorites")
        expect(number.locator("option")).to_have_text(
            ["SIP · Studio · 201", "Mobile · +39 333 000 5678", "Work · 055 1234"])
        expect(number).to_have_value("phone")
        expect(dialog.get_by_role("checkbox", name="All accounts")).to_be_checked()
        expect(dialog.locator(".stars label")).to_have_count(3)
        # Their own account can still keep the mobile number.
        number.select_option("cell")
        dialog.get_by_role("checkbox", name="Studio 201").check()
        dialog.get_by_role("button", name="Save", exact=True).click()
        expect(dialog).to_have_count(0)
        expect(row.locator(".quick-button")).to_have_text("3 of 3")
        assert calls(page, "assign_quick")[-1]["favorites"] == [{"key": "cell", "add": ["a"], "remove": []}]
        # A star on one of the numbers wins over an extension nobody keeps.
        page.evaluate("() => { row.assignments[2].selected = []; return panel.loadList(); }")
        row.locator(".quick-button").click()
        expect(number).to_have_value("cell")
        browser.close()


def test_a_star_on_one_number_never_touches_the_audience():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        row, dialog = favorites_panel(page, {"assignments": [
            {"key": "home", "label": "1234", "eligible": ["a", "b"], "selected": ["b"]},
            {"key": "cell", "label": "5678", "eligible": ["a", "b"], "selected": ["c"]}]}, "it")
        # The star Kitchen kept from before waits outside the count.
        expect(row.locator(".quick-button")).to_have_text("1 su 2")
        expect(row.locator(".quick-button ha-icon")).to_have_attribute("icon", "mdi:star-half-full")
        row.get_by_title("Gestisci assegnazioni").click()
        dialog.get_by_label("Numero tra i preferiti").select_option("cell")
        # Kitchen cannot see this number, so it has no star to offer.
        expect(dialog.get_by_role("checkbox")).to_have_count(3)
        dialog.get_by_role("checkbox", name="Studio 201").check()
        dialog.get_by_role("button", name="Salva", exact=True).click()
        expect(dialog).to_have_count(0)
        expect(page.locator(".toast")).to_have_text("Pizza · Preferiti aggiornati.")
        expect(row.locator(".quick-button")).to_have_text("2 su 2")
        assert calls(page, "assign_quick") == [{"type": "voip_stack/contacts/assign_quick", "revision": "r1",
                                                "favorites": [{"key": "cell", "add": ["a"], "remove": []}]}]
        assert not calls(page, "set_contact_visibility")
        browser.close()


def test_hiding_an_entry_keeps_its_stars_for_later():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        row, dialog = favorites_panel(page, {
            "source_id": "directory", "kind": "queue", "subentry_id": "sales", "directory_visibility": "visible",
            "assignments": [{"key": "queue", "label": "600", "eligible": ["a", "b", "c"], "selected": ["a", "c"]}]})
        row.locator(".visibility-button").click()
        scope = dialog.get_by_label("Who can find this in Phonebook?")
        save = dialog.get_by_role("button", name="Save", exact=True)
        dialog.get_by_role("checkbox", name="Desk 202").check()
        scope.select_option("hide")
        expect(dialog).to_contain_text("Its stars return when you show it again")
        expect(dialog.get_by_role("checkbox")).to_have_count(0)
        save.click()
        expect(dialog).to_have_count(0)
        command, = calls(page, "set_destination_visibility")
        assert command["visibility"] == "hidden" and command["favorites"] == []
        # Shown again, the same two accounts have it back and a third can join in the same save.
        page.evaluate("() => { row.assignments[0].eligible = []; return panel.loadList(); }")
        row.locator(".visibility-button").click()
        scope.select_option("share")
        expect(dialog.get_by_role("checkbox", name="Studio 201")).to_be_checked()
        expect(dialog.get_by_role("checkbox", name="Desk 202")).not_to_be_checked()
        dialog.get_by_role("checkbox", name="All accounts").click()
        save.click()
        expect(dialog).to_have_count(0)
        command = calls(page, "set_destination_visibility")[-1]
        assert command["visibility"] == "visible" and command["previous"] == "hidden"
        assert command["favorites"] == [{"key": "queue", "add": ["b"], "remove": []}]
        browser.close()


def test_an_extension_never_offers_a_star_to_itself():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        row, dialog = favorites_panel(page, {
            "source_id": "subentry", "kind": "sip_account", "subentry_id": "a", "directory_visibility": "hidden",
            "assignments": [{"key": "phone", "label": "201", "eligible": [], "selected": ["b"]}]})
        row.locator(".visibility-button").click()
        dialog.get_by_label("Who can find this in Phonebook?").select_option("share")
        expect(dialog.get_by_role("checkbox")).to_have_count(3)
        expect(dialog.get_by_role("checkbox", name="Studio 201")).to_have_count(0)
        expect(dialog.get_by_role("checkbox", name="Desk 202")).to_be_checked()
        browser.close()


def test_a_synced_contact_offers_stars_only_when_its_address_book_lists_it():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""() => {
          const sources = handlers.sources;
          handlers.sources = async () => {
            const data = await sources();
            return {...data, sources: data.sources.map(row => row.id === "src1"
              ? {...row, share_mode:"categories", share_categories:["Clients"]} : row)};
          };
        }""")
        for categories, stars in ((["clients"], 4), (["family"], 0)):
            page.evaluate("panel?.remove()") if stars == 0 else None
            row, dialog = favorites_panel(page, {
                "source_id": "src1", "id": "mom", "share_override": "hide", "shared": False, "categories": categories,
                "assignments": [{"key": "cell", "label": "1234", "eligible": [], "selected": []}]})
            row.locator(".visibility-button").click()
            expect(dialog.get_by_role("checkbox")).to_have_count(0)
            dialog.get_by_label("Who can find this in Phonebook?").select_option("inherit")
            expect(dialog.get_by_role("checkbox")).to_have_count(stars)
            dialog.get_by_role("button", name="Cancel").click()
        browser.close()


def test_contact_star_count_follows_the_card_and_saves_against_the_latest_list():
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
            items:[{...fixtures.pizza, assignments:[{key:"work", label:"1234", eligible, selected}]}]});
          handlers.assign_quick = async req => {
            window.selected = selected.filter(id => !req.favorites[0].remove.includes(id));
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
        expect(stars).to_contain_text("5 su 6")
        stars.get_by_role("checkbox", name="Desk a").uncheck()
        expect(stars).to_contain_text("4 su 6")
        dialog.get_by_role("button", name="Salva", exact=True).click()
        expect(row).to_have_text("4 su 6")
        assert calls(page, "assign_quick") == [{
            "type": "voip_stack/contacts/assign_quick", "revision": "rev2",
            "favorites": [{"key": "work", "add": [], "remove": ["a"]}],
        }]
        assert not calls(page, "set_contact_visibility")
        page.evaluate("panel.remove()")
        assert page.evaluate("stopped")
        browser.close()
