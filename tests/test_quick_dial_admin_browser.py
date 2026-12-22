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
        handlers.list = async () => ({total: 2, items: [
            {...fixtures.desk, id: "office", subentry_id: "office-id", kind: "native",
             display_name: "Annunci ufficio", extension: "7998", directory_visibility: mode,
             shared: mode !== "hidden"},
            {...fixtures.desk, source_id: "directory", subentry_id: "", kind: "service"}
        ]});
        handlers.set_destination_visibility = async req => { window.mode = req.visibility; return {}; };
    }""")
    mount(page, "it")
    page.wait_for_function("panel.sourcesData && panel.items.length === 2")
    return page.locator('li[data-id="office"]')


def test_internal_destination_visibility_follows_the_server_in_all_languages():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        row = destination_panel(page)
        chooser = row.get_by_role("combobox")
        for language, direct in (
            ("en", "Direct dialing only"), ("fr-FR", "Composition directe uniquement"),
            ("ar", "الاتصال المباشر فقط"), ("de-DE", "Nur Direktwahl"),
            ("cs-CZ", "Jen přímá volba"), ("pt-BR", "Somente discagem direta"),
            ("it-IT", "Solo composizione diretta"),
        ):
            page.evaluate("language => panel.hass = {...panel.hass, language}", language)
            expect(chooser).to_have_value("quick")
            expect(chooser.locator('option[value="hidden"]')).to_have_text(direct)
            page.locator(".guide summary").click()
            expect(page.locator(".guide")).to_contain_text(direct)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        expect(row).to_contain_text("Numero del centralino")
        expect(row).to_contain_text("7998")
        expect(row.get_by_text("Visibile in rubrica", exact=True)).to_have_count(0)
        other = page.locator('li[data-id="desk"]')
        expect(other.get_by_role("combobox")).to_have_count(0)
        expect(other).to_contain_text("Visibile in rubrica")
        expect(page.locator(".guide")).to_contain_text("La visibilità cambia per tutti")
        assert chooser.locator("option").all_text_contents() == [
            "Rubrica e destinazioni rapide", "Solo in rubrica", "Solo composizione diretta",
        ]
        previous = "quick"
        for value in ("book", "hidden", "quick"):
            chooser.select_option(value)
            page.wait_for_function("v => panel.items[0].directory_visibility === v", arg=value)
            expect(chooser).to_have_value(value)
            assert calls(page, "set_destination_visibility")[-1] == {
                "type": "voip_stack/contacts/set_destination_visibility", "subentry_id": "office-id",
                "visibility": value, "previous": previous,
            }
            previous = value
        assert not calls(page, "set_share") and not calls(page, "set_presentation")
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
                throw new Error("Destination changed");
            };
        }""")
        chooser = row.get_by_role("combobox")
        chooser.select_option("hidden")
        page.evaluate("panel.renderList()")
        expect(chooser).to_be_disabled()
        expect(chooser).to_have_value("hidden")
        page.evaluate("finishChange()")
        expect(chooser).to_have_value("book")
        expect(chooser).to_be_enabled()
        expect(page.locator(".toast")).to_have_text("Destination changed")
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
        visible = panel.get_by_label("Visible in cards and phone directories")
        pinned = panel.get_by_label("Show in quick dial")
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
        page.get_by_role("button", name="Rimuovi dalle destinazioni rapide").click()
        page.wait_for_function("requests.some(r=>r.type.endsWith('/set_presentation'))")
        (bulk,) = calls(page, "set_presentation")
        assert (
            bulk["targets"] == [{"source_id": "manual", "id": "pizza"}]
            and bulk["quick_dial"] is False
        )
        page.get_by_role("listitem").filter(has_text="Pizza").get_by_role(
            "button"
        ).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("Mostra tra le destinazioni rapide").uncheck()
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
        expect(dialog.get_by_label("New account extension")).to_have_value("418")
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
        assert row.locator("option").all_text_contents() == ["Visibile in rubrica", "Nascosto dalla rubrica"]
        synced = page.locator('li[data-id="mom"]')
        assert synced.locator("option").first.inner_text() == "Come nella rubrica di origine"
        page.get_by_role("button", name="Aggiungi contatto", exact=True).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("Nome", exact=True).fill("Alex")
        dialog.get_by_label("Numero", exact=True).fill("020000000")
        visible = dialog.get_by_label("Mostra nelle card e nelle rubriche dei telefoni")
        quick = dialog.get_by_label("Mostra tra le destinazioni rapide")
        private = dialog.get_by_label("Numero privato", exact=True)
        visible.uncheck()
        expect(quick).to_be_disabled()
        expect(dialog).to_contain_text("Anche per i contatti nascosti")
        visible.check()
        private.check()
        expect(visible).to_be_disabled()
        expect(visible).not_to_be_checked()
        expect(quick).to_be_disabled()
        private.uncheck()
        expect(visible).to_be_checked()
        quick.uncheck()
        dialog.get_by_role("button", name="Salva", exact=True).click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/save'))")
        saved, = calls(page, "save")
        assert "create_account" not in saved and saved["contact"]["account_links"] == []
        assert saved["contact"]["share_override"] == "share" and not saved["contact"]["quick_dial"]
        browser.close()
