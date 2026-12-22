"""Source priority and phone capacity in the actual Contacts panel."""

import pytest

from .test_contacts_panel_browser import mount, open_panel

pytestmark = [pytest.mark.browser_real, pytest.mark.js_runtime]


def test_sources_explain_priority_and_keep_the_esp_estimate_separate_on_mobile():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 320, "height": 720})
        page.evaluate("""() => {
            const previous = handlers.sources;
            handlers.sources = async () => {
                const data = await previous();
                data.shared_count = 73;
                data.warnings = [];
                data.sources[0].share_mode = "categories";
                data.sources[0].share_categories = ["Suppliers", "Sales"];
                return data;
            };
        }""")
        mount(page)
        page.get_by_role("tab", name="Sources").click()
        panel = page.get_by_role("tabpanel")
        expect(panel).to_contain_text("original address book")
        family = panel.get_by_role("listitem").filter(has_text="Family")
        expect(family).to_contain_text("Priority 1")
        expect(family).to_contain_text("Suppliers, Sales")
        expect(panel).to_contain_text("73 address book contacts are shared with desk phones.")
        expect(panel).to_contain_text("36 of 50 shared address book contacts fit")
        expect(panel).to_contain_text("14 shared address book contacts exceed the ESP limit.")
        for label, example in (("Home region", "IT"), ("Local photo folder", "205.jpg"),
                               ("ESP static contact reserve", "56")):
            control = page.get_by_label(label)
            assert example in control.evaluate(
                "e => e.getRootNode().getElementById(e.getAttribute('aria-describedby')).textContent"
            )
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        browser.close()
