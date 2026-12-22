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
