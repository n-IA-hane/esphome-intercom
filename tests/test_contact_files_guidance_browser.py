"""Guidance follows the selected operation without changing import/export consent."""

import pytest

from .test_contacts_panel_browser import anna, calls, mount, open_panel, pick_json

pytestmark = [pytest.mark.browser_real, pytest.mark.js_runtime]


@pytest.fixture
def files_page():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 320, "height": 720})
        page.set_default_timeout(4000)
        page.evaluate("""() => {
            const source = handlers.sources;
            handlers.sources = async () => ({...await source(), entry_id:"pbx"});
        }""")
        try:
            yield page
        finally:
            browser.close()


def test_import_explains_the_destructive_choice_before_file_selection(files_page):
    page = files_page
    mount(page)
    page.get_by_role("tab", name="Import", exact=True).click()
    panel = page.get_by_role("tabpanel")
    assert "preview it before importing" in panel.inner_text()
    assert "Synced address books and SIP accounts stay unchanged." in panel.inner_text()
    assert "5,000" not in panel.inner_text()
    panel.get_by_text("File formats and limits").click()
    assert "5,000 entries and 3 MiB" in panel.inner_text()
    assert "Google Contacts" in panel.inner_text()
    warning = panel.get_by_text("Check your forwarding rules first.", exact=False)
    assert not warning.is_visible()
    panel.get_by_label("Replace manual contacts").check()
    assert warning.is_visible()
    panel.get_by_label("Merge").check()
    assert not warning.is_visible()
    assert not calls(page, "import_preview") and not calls(page, "import_commit")


def test_first_import_in_italian_explains_a_large_phonebook_without_adding_shortcuts(files_page):
    page = files_page
    page.evaluate("""person => {
      const contacts = Array.from({length:900}, (_, i) => ({...person, id:'contact'+i, name:'Anna '+i}));
      handlers.import_preview = async () => ({contacts, unchanged:[], visibility_options:true});
    }""", anna())
    mount(page, "it")
    page.get_by_role("tab", name="Importa", exact=True).click()
    panel = page.get_by_role("tabpanel")
    panel.get_by_label("File dei contatti").set_input_files(
        files=[{"name":"rubrica.csv", "mimeType":"text/csv", "buffer":b"Name,Phone\nAnna,+391111\n"}])
    panel.get_by_role("heading", name="Anteprima", exact=True).wait_for()
    assert "Nuovi 900" in panel.inner_text()
    assert panel.locator("tbody tr").count() == 200
    quick = panel.get_by_label("Aggiungi anche ai preferiti")
    visible = panel.get_by_label("Mostra i nuovi contatti nella rubrica di tutti")
    assert visible.is_checked() and not quick.is_checked()
    assert "cercare i contatti in Rubrica" in panel.inner_text()
    quick.check()
    assert "cercare i contatti in Rubrica" not in panel.inner_text()
    assert panel.locator("#import-quick-help").is_visible()
    visible.uncheck()
    assert not quick.is_checked() and quick.is_disabled()
    assert not panel.locator("#import-quick-help").is_visible()
    assert panel.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert not calls(page, "import_commit")


def test_existing_matches_keep_their_visibility_until_replace_is_confirmed(files_page):
    page = files_page
    page.evaluate("""person => {
      handlers.import_preview = async () => ({
        contacts:[person], duplicates:[{incoming:person, existing_name:'Anna'}],
        visibility_options:true, unchanged:[person.id],
      });
    }""", anna())
    mount(page)
    page.get_by_role("tab", name="Import", exact=True).click()
    pick_json(page)
    panel = page.get_by_role("tabpanel")
    panel.get_by_text("No changes to import.", exact=True).wait_for()
    assert "private numbers and account links" in panel.inner_text()
    assert not panel.locator(".import-visibility").count()
    assert panel.get_by_role("button", name="Import", exact=True).is_disabled()
    panel.get_by_label("Replace manual contacts").check()
    panel.get_by_role("group", name="Contacts from the file").wait_for()
    panel.get_by_role("button", name="Import", exact=True).click()
    confirm = page.get_by_role("dialog")
    assert "private numbers and account links" in confirm.inner_text()
    confirm.get_by_role("button", name="Cancel", exact=True).click()
    assert not calls(page, "import_commit")


def test_export_guidance_matches_format_scope_and_migration_limits(files_page):
    page = files_page
    mount(page)
    page.get_by_role("button", name="Export", exact=True).click()
    dialog = page.get_by_role("dialog")
    fmt = dialog.get_by_role("combobox", name="Export format", exact=True)
    scope = dialog.get_by_role("combobox", name="Entries to include", exact=True)
    for value, hint in (("json", "compare call destinations"), ("csv", "spreadsheet"),
                        ("vcf", "contacts app"), ("migration", "suggested extension")):
        fmt.select_option(value)
        assert hint in dialog.inner_text()
        assert "Private numbers, photos and passwords are always excluded." in dialog.inner_text()
    for value, hint in (("accounts", "Home Assistant backup"), ("services", "Groups, queues"),
                        ("contacts", "no separate entry")):
        scope.select_option(value)
        assert hint in dialog.inner_text()
        assert fmt.input_value() == "json"
        assert "suggested extension" not in dialog.inner_text()
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert not calls(page, "export")


@pytest.mark.parametrize("shared", [True, False])
def test_export_explains_why_a_filter_restricts_the_download(files_page, shared):
    page = files_page
    mount(page)
    page.locator(".filter-options summary").click()
    page.get_by_role("combobox", name="Sharing").select_option("shared" if shared else "hidden")
    page.get_by_role("button", name="Export", exact=True).click()
    dialog = page.get_by_role("dialog")
    consent = dialog.get_by_role("checkbox")
    download = dialog.get_by_role("button", name="Download")
    assert not consent.is_checked()
    if shared:
        assert "Clear it to include unshared contacts." in dialog.inner_text()
        assert consent.is_disabled() and download.is_enabled()
    else:
        assert "Check the box below" in dialog.inner_text()
        assert download.is_disabled()
        consent.check()
        assert "Check the box below" not in dialog.inner_text()
        assert download.is_enabled()
    assert not calls(page, "export")
