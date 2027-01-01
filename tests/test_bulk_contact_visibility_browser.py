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
        page.locator(".filter-options summary").click()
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


def test_full_category_counts_separate_controls_and_bulk_actions_on_mobile_and_desktop():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_default_timeout(5000)
        page.evaluate("""() => {
            const sources = handlers.sources;
            handlers.sources = async () => ({...await sources(), entry_id: "pbx",
              ringtones: [{value: "chime", label: "Chime"}]});
            handlers.list = async req => {
              const book = {...fixtures.pizza, visible_to: ["a", "b"], assignments: [
                {key: "x", eligible: ["a", "b"], selected: ["b"]}]};
              const queue = {...fixtures.desk, kind: "queue", source_id: "directory", directory_visibility: "visible"};
              const groups = req.category === "all_services" || req.kind === "queue";
              return {visibility_revision: "current", quick_revision: "revision",
                categories: {all: 904, phonebook: 903, groups: 1}, kinds: groups ? {queue: 1} : {address_book: 903, queue: 1},
                quick_accounts: [{subentry_id: "a", name: "John"}, {subentry_id: "b", name: "Alex"}],
                address_book_count: groups ? 0 : 903, items: groups ? [queue] : [book],
                total: groups ? 1 : req.category ? 903 : 904};
            };
            handlers.bulk_presentation = async () => ({selected: 902, changed: 901, protected: 1, confirmation: "confirmed"});
        }""")
        mount(page)
        page.wait_for_function("panel.sourcesData?.entry_id === 'pbx'")
        categories = page.locator(".category-filters")
        expect(categories.get_by_role("button")).to_have_count(3)
        expect(categories.locator('[data-category="phonebook"] span')).to_have_text("903")
        expect(categories.locator('[data-category="all_services"] span')).to_have_text("1")
        expect(categories.locator('[data-category="automations"]')).to_have_count(0)
        row = page.locator('li[data-id="pizza"]')
        expect(row.locator(".contact-visibility button")).to_have_text("John, Alex")
        expect(row.locator(".contact-quick button")).to_have_text("1 of 2")
        for language in ("it", "fr", "de", "ar", "pt-BR", "cs", "en"):
            page.evaluate("language => panel.hass = {...panel.hass, language}", language)
            for width in (320, 1250):
                page.set_viewport_size({"width":width, "height":780})
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                if width == 320:
                    expect(page.locator(".column-labels")).to_be_hidden()
                    expect(row.locator(".contact-visibility small")).to_be_visible()
                    expect(row.locator(".contact-quick small")).to_be_visible()
                else:
                    expect(page.locator(".column-labels")).to_be_visible()
                    assert row.evaluate("""el => {
                      const columns = [...el.children].map(c => c.getBoundingClientRect());
                      const labels = [...panel.shadowRoot.querySelectorAll('.column-labels span')];
                      return labels.every((label, index) =>
                        Math.abs(label.getBoundingClientRect().x - columns[index].x) < 1);
                    }""")
        page.set_viewport_size({"width":320,"height":700})
        categories.locator('[data-category="all_services"]').click()
        expect(page.locator('li[data-id="desk"]')).to_be_visible()
        assert calls(page,"list")[-1]["category"] == "all_services"
        page.locator(".filter-options summary").click()
        expect(page.get_by_role("combobox", name="Contact type").locator("option")).to_have_count(2)
        page.get_by_role("combobox", name="Contact type").select_option("queue")
        assert calls(page, "list")[-1]["category"] == "all_services"
        assert calls(page, "list")[-1]["kind"] == "queue"
        categories.locator('[data-category="phonebook"]').click()
        for label in ("Remove from favorites", "Apply ringtone"):
            page.get_by_role("button", name="Select all 903 results").click()
            page.get_by_role("checkbox", name="Select Pizza").uncheck()
            toolbar = page.locator(".bulk-actions")
            expect(toolbar).to_be_visible()
            if label == "Apply ringtone":
                toolbar.get_by_role("combobox", name="Ringtone").select_option("chime")
            toolbar.get_by_role("button", name=label).click()
            if label == "Remove from favorites":
                stars = page.get_by_role("dialog", name=label)
                stars.get_by_role("checkbox", name="John").uncheck()
                stars.get_by_role("button", name="Review changes").click()
            dialog = page.get_by_role("dialog", name="Please confirm")
            expect(dialog).to_contain_text("902 selected")
            dialog.get_by_role("button", name=label).click()
            expect(toolbar).to_be_hidden()
        preview, saved, tone, confirmed = calls(page, "bulk_presentation")
        assert saved == {**preview, "confirmation":"confirmed"}
        assert confirmed == {**tone, "confirmation":"confirmed"}
        assert preview["favorite"] is False and preview["accounts"] == ["b"] and tone["ringtone_id"] == "chime"
        for payload in (preview, tone):
            assert payload["all_results"] and payload["filters"] == {"query":"", "category":"phonebook"}
            assert payload["exclude"] == [{"source_id":"manual", "id":"pizza"}]
            assert "targets" not in payload and "visible_to" not in payload
        assert not calls(page, "bulk_visibility")
        browser.close()


def test_ticked_contacts_and_more_results_survive_a_changed_list():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""() => {
            window.version = 1;
            window.people = Array.from({length: 260}, (_, i) => ({...fixtures.mom, source_id: "manual",
              id: "p" + i, name: "Person " + i, display_name: "Person " + i}));
            handlers.list = async req => ({visibility_revision: "v" + version, quick_revision: "stars",
              total: people.length, items: people.slice(req.offset, req.offset + req.limit)});
        }""")
        mount(page)
        rows = page.locator('li[data-id^="p"]')
        expect(rows).to_have_count(100)
        for name in ("Person 1", "Person 2"):
            page.get_by_role("checkbox", name="Select " + name, exact=True).check()
        # An address book finished syncing and one ticked contact is gone.
        page.evaluate("version = 2; people.splice(2, 1)")
        page.get_by_role("button", name="Load more").click()
        expect(rows).to_have_count(200)
        expect(page.get_by_role("checkbox", name="Select Person 1", exact=True)).to_be_checked()
        assert page.evaluate("[...panel.selected].length") == 1
        browser.close()
