"""Contact selections cross pages without sending the whole address book."""

import pytest
from .test_contacts_panel_browser import open_panel, mount, calls

pytestmark = [pytest.mark.browser_real, pytest.mark.js_runtime]


def test_bulk_visibility_sends_a_filter_plus_exclusions_and_confirms_counts():
    from playwright.sync_api import expect, sync_playwright
    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width":320,"height":700})
        page.evaluate("""() => {
            const sources=handlers.sources;
            handlers.sources=async()=>({...await sources(),entry_id:"pbx"});
            handlers.list=async req=>({visibility_revision:"current",total:903,
              items:[fixtures.mom,{...fixtures.mom,id:"next",name:"Next",display_name:"Next"}]});
            handlers.bulk_visibility=async req=>({selected:902,changed:902,protected:0,confirmation:"reviewed"});
        }""")
        mount(page)
        page.wait_for_function("panel.sourcesData?.entry_id === 'pbx'")
        page.get_by_role("combobox",name="Source",exact=True).select_option("src1")
        page.get_by_role("button",name="Select all 903 results").click()
        page.get_by_role("checkbox",name="Select Mom").uncheck()
        expect(page.get_by_role("button",name="Delete selected")).to_be_disabled()
        page.get_by_role("button",name="Change visibility · 902").click()
        dialog=page.get_by_role("dialog",name="Change phonebook visibility")
        dialog.get_by_role("combobox").select_option("share")
        dialog.get_by_role("checkbox",name="Also apply to new contacts in this address book").check()
        dialog.get_by_role("button",name="Review changes").click()
        confirm=page.get_by_role("dialog",name="Please confirm")
        expect(confirm).to_contain_text("902 selected")
        expect(confirm).to_contain_text("Family")
        assert len(calls(page,"bulk_visibility"))==1
        confirm.get_by_role("button",name="Cancel").click()
        expect(dialog).to_be_visible()
        dialog.get_by_role("button",name="Review changes").click()
        confirm.get_by_role("button",name="Save").click()
        expect(dialog).to_have_count(0)
        first, again, saved=calls(page,"bulk_visibility")
        assert first==again and saved=={**first,"confirmation":"reviewed"}
        assert first["filters"]=={"query":"","source_id":"src1"} and first["all_results"]
        assert first["exclude"]==[{"source_id":"src1","id":"mom"}] and "targets" not in first
        assert first["value"]=="share" and first["apply_to_new"]
        page.get_by_role("combobox",name="Source",exact=True).select_option("internal")
        page.get_by_role("button",name="Select all 903 results").click()
        page.get_by_role("button",name="Change visibility · 903").click()
        expect(dialog.get_by_text("Also apply to new contacts in this address book")).to_be_hidden()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()
