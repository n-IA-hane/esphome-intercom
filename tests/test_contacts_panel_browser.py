"""The admin Contacts panel: directory, editing, import, export and sources."""

from pathlib import Path
import shutil

import pytest

pytestmark = [pytest.mark.browser_real, pytest.mark.js_runtime]

ASSETS = Path(__file__).resolve().parents[1] / "custom_components/voip_stack/frontend"

# One scripted backend. Tests replace single handlers; every request is recorded.
STUB = """
window.requests = [];
const number = (raw) => ({raw, e164: raw, label: 'cell', preferred: true});
const pizza = {id: 'pizza', source_id: 'manual', name: 'Pizza', organization: '',
    numbers: [number('+391234')], sip_uris: [], extension: '', categories: ['food'],
    share_override: 'inherit', enabled: true, remote_uid: '', remote_etag: '',
    display_name: 'Pizza', shared: true, kind: 'address_book', duplicate_of: ''};
const mom = {id: 'mom', source_id: 'src1', name: 'Mom', organization: '',
    numbers: [number('+395678')], sip_uris: [], extension: '', categories: [],
    share_override: 'inherit', enabled: true, remote_uid: 'u1', remote_etag: 'e1',
    display_name: 'Mom', shared: false, kind: 'address_book', duplicate_of: ''};
const desk = {id: 'desk', source_id: 'subentry', name: 'Desk', organization: '',
    numbers: [], sip_uris: [], extension: '201', categories: [],
    share_override: 'inherit', enabled: true, remote_uid: '', remote_etag: '',
    display_name: 'Desk', shared: true, kind: 'sip_device', duplicate_of: '', subentry_id: 'sub1'};
window.fixtures = {pizza, mom, desk, number};
const sources = () => ({
    sources: [
        {id: 'src1', title: 'Family', host: 'dav.example', collections: ['family'],
         share_mode: 'caller_id_only', share_categories: [], interval_minutes: 60,
         enabled: true, precedence: 0,
         status: {source_id: 'src1', state: 'idle', last_success: '2026-12-09T10:00:00+00:00',
                  last_error: '', count: 12, next_sync: null}},
        {id: 'src2', title: 'Work', host: 'work.example', collections: [],
         share_mode: 'all', share_categories: [], interval_minutes: 30,
         enabled: true, precedence: 1,
         status: {source_id: 'src2', state: 'error', last_success: null,
                  last_error: 'Login rejected', count: 0, next_sync: null}},
    ],
    settings: {home_region: 'IT', esp_reserve: 8},
    shared_count: 50,
    esp: {reserve: 8, budget: 56, over: [{name: 'Office', total: 60}]},
    warnings: ['desk_phone_result_limit'],
});
window.handlers = {
    list: async (req) => ({items: req.query ? [pizza] : [pizza, mom, desk], total: req.query ? 1 : 3}),
    save: async (req) => ({contact: req.contact}),
    delete: async (req) => ({removed: req.ids.length}),
    import_preview: async () => ({contacts: [], duplicates: [], conflicts: [], errors: []}),
    import_commit: async () => ({added: 0, updated: 0, removed: 0, skipped: []}),
    sources: async () => sources(),
    sync_now: async (req) => ({status: {source_id: req.source_id, state: 'idle',
        last_success: '2026-12-09T11:00:00+00:00', last_error: '', count: 13, next_sync: null}}),
    reorder_sources: async () => ({}),
    settings: async (req) => ({settings: {home_region: req.home_region ?? 'IT', esp_reserve: req.esp_reserve ?? 8}}),
};
window.hass = (language) => ({language, connection: {}, callWS: async (req) => {
    window.requests.push(req);
    return window.handlers[req.type.replace('voip_stack/contacts/', '')](req);
}});
"""


def open_panel(runner, language="en"):
    browser = runner.chromium.launch(executable_path=shutil.which("chromium"), headless=True)
    page = browser.new_context().new_page()

    def serve(route):
        name = route.request.url.rsplit("/", 1)[-1].partition("?")[0]
        if name in {"voip-stack-contacts.js", "voip-stack-i18n.js", "voip-stack-account-form.js", "voip-stack-form.js"}:
            route.fulfill(content_type="text/javascript", body=(ASSETS / name).read_text())
        else:
            route.fulfill(content_type="text/html", body="<html></html>")

    page.route("http://localhost/**", serve)
    page.goto("http://localhost/")
    page.evaluate(STUB)
    return browser, page


def mount(page, language="en", *, delayed_module=False):
    page.evaluate(
        """async ({language, delayed}) => {
            const load = () => import('/voip-stack-contacts.js?v=contacts-test');
            if (!delayed) await load();
            window.panel = document.createElement('voip-stack-contacts');
            if (delayed) document.body.append(panel);
            panel.hass = hass(language);
            panel.route = {path: '/voip-stack-contacts'};
            panel.narrow = true;
            panel.panel = {url_path: 'voip-stack-contacts'};
            if (delayed) await load();
            else document.body.append(panel);
        }""",
        {"language": language, "delayed": delayed_module},
    )


def calls(page, name):
    return page.evaluate(
        "(name) => requests.filter(r => r.type === 'voip_stack/contacts/' + name)", name
    )


def linked_panel(page, *, deep=False, language="en", delayed_module=False):
    page.set_default_timeout(4000)
    page.set_viewport_size({"width": 320, "height": 720})
    page.evaluate("""deep => {
      if (deep) history.replaceState(null, "", "/voip-stack-contacts?entry_id=pbx&account=desk&mobile=1");
      window.accounts = [
        {entry_id:"pbx", subentry_id:"desk", name:"Office", extension:"201", username:"desk", enabled:true,
          usage:{second:2, missing:1}},
        {entry_id:"pbx", subentry_id:"home", name:"Living room", extension:"202", username:"home", enabled:true,usage:{}},
      ];
      const source = handlers.sources;
      handlers.sources = async () => ({...await source(), entry_id:"pbx"});
      handlers.list = async () => ({total:1,items:[{...fixtures.desk, name:"Office", display_name:"Office",
        kind:"sip_account", subentry_id:"desk", source_id:"directory"}]});
      window.person = deep ? {...fixtures.pizza,id:"alex",name:"Alex",numbers:[
        {raw:"03111111",label:"cell",private:true,preferred:true,number_id:"second"}],
        account_links:[{entry_id:"pbx",subentry_id:"desk"}]} : null;
      handlers.accounts = async req => ({entry_id:"pbx", accounts, contact:person});
    }""", deep)
    mount(page, language, delayed_module=delayed_module)
    page.wait_for_function("panel.sourcesData?.entry_id === 'pbx'")


def test_reload_with_panel_properties_set_before_the_module_loads():
    """HA can populate a connected element before its custom element definition arrives."""
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        mount(page, "it", delayed_module=True)
        assert len(calls(page, "list")) == len(calls(page, "sources")) == 1
        expect(page.get_by_role("tab", name="Importa")).to_be_visible()
        expect(page.get_by_role("listitem")).to_have_count(3)

        # HA pushes state changes frequently while retaining the same connection.
        page.evaluate("panel.hass = {...panel.hass, language:'en'}")
        expect(page.get_by_role("tab", name="Import", exact=True)).to_be_visible()
        assert len(calls(page, "list")) == len(calls(page, "sources")) == 1
        page.evaluate("panel.hass = hass('it')")
        expect(page.get_by_role("tab", name="Importa")).to_be_visible()
        assert len(calls(page, "list")) == len(calls(page, "sources")) == 2
        page.evaluate("panel.remove(); document.body.append(panel)")
        expect(page.get_by_role("listitem")).to_have_count(3)
        assert len(calls(page, "list")) == len(calls(page, "sources")) == 3
        browser.close()


def test_link_accounts_from_an_existing_phone_without_creating_a_second_account():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page)
        page.get_by_role("button", name="Contact details · Office").click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_label("Name", exact=True)).to_have_value("Office")
        dialog.get_by_label("Link an existing account").select_option("home")
        expect(dialog.get_by_text("Living room · 202 · home", exact=True)).to_be_visible()
        expect(dialog.get_by_label("Number", exact=True)).to_have_count(0)
        dialog.get_by_role("button", name="Add number").click()
        dialog.get_by_label("Number", exact=True).fill("03333333")
        expect(dialog.get_by_label("Hide this number from Phonebook and exports")).to_be_checked()
        assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
        dialog.get_by_role("button", name="Save", exact=True).click()
        expect(dialog).to_have_count(0)
        saved, = calls(page, "save")
        assert saved["previous_identities"] == {"desk": "", "home": ""}
        assert saved["contact"]["account_links"] == [
            {"entry_id": "pbx", "subentry_id": identity} for identity in ("desk", "home")
        ]
        assert saved["contact"]["numbers"][0]["private"] is True
        assert "create_account" not in saved and "password" not in str(saved)
        browser.close()


@pytest.mark.parametrize("delayed_module", [False, True])
def test_account_link_opens_the_right_contact_and_marks_orphaned_rules_once(delayed_module):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page, deep=True, delayed_module=delayed_module)
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_label("Name", exact=True)).to_have_value("Alex")
        numbers = dialog.get_by_label("Number", exact=True)
        expect(numbers).to_have_count(2)
        expect(numbers.last).to_be_focused()
        expect(dialog.get_by_text("Forwarding rules using this number: 2")).to_be_visible()
        expect(dialog.get_by_text("Forwarding rules with a missing number: 1")).to_be_visible()
        assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
        numbers.last.fill("03222222")
        dialog.get_by_role("button", name="Remove number", exact=True).first.click()
        expect(dialog.get_by_text("Forwarding rules with a missing number: 3")).to_be_visible()
        dialog.get_by_role("button", name="Cancel").click()
        page.evaluate("panel.route = {path:'/voip-stack-contacts'}")
        expect(dialog).to_have_count(0)
        assert len(calls(page, "accounts")) == 1 and not calls(page, "save")
        assert "account=" not in page.url and "mobile=" not in page.url
        browser.close()


@pytest.mark.parametrize("link", [False, True])
def test_switching_away_from_a_new_extension_never_creates_an_account(link):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page)
        page.get_by_role("button", name="Add contact").click()
        edit = page.get_by_role("dialog", name="Add contact")
        edit.get_by_label("Name", exact=True).fill("Alex")
        edit.get_by_label("Number", exact=True).fill("020000000")
        choices = edit.get_by_role("group", name="SIP accounts", exact=True)
        only = choices.get_by_role("radio", name="Address book only", exact=True)
        existing = choices.get_by_role("radio", name="Use an existing SIP account", exact=True)
        create = choices.get_by_role("radio", name="Create a new SIP account", exact=True)
        expect(only).to_be_checked()
        expect(existing).to_be_visible()
        create.check()
        extension = edit.get_by_label("Extension number", exact=True)
        extension.fill("451")
        existing.check()
        expect(extension).to_have_count(0)
        picker = edit.get_by_label("Choose an existing SIP account")
        expect(picker).to_be_visible()
        if link:
            picker.select_option("home")
            expect(edit.get_by_text("Living room · 202 · home", exact=True)).to_be_visible()
        else:
            only.check()
            expect(picker).to_have_count(0)
            expect(only).to_be_checked()
        expect(edit.get_by_role("button", name="Review phone login")).to_have_count(0)
        assert not calls(page, "save")
        edit.get_by_role("button", name="Save", exact=True).click()
        expect(edit).to_have_count(0)
        saved, = calls(page, "save")
        assert "create_account" not in saved
        assert saved["contact"]["account_links"] == ([{"entry_id": "pbx", "subentry_id": "home"}] if link else [])
        assert saved["contact"]["numbers"][0]["raw"] == "020000000"
        browser.close()


def test_contact_account_form_uses_only_the_native_subentry_api_and_can_cancel():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page)
        page.evaluate("""() => {
          window.nativeCalls=[];
          // Only HA's form host and HTTP boundary are controlled.
          customElements.define('ha-form',class extends HTMLElement {
            set schema(value){this.textContent=value.map(field=>this.computeLabel(field)).join(' ')}
          });
          handlers.save = async req => {
            window.pending=req.contact;
            return {flow_id:'create-desk',contact_id:'desk-profile'};
          };
          panel.hass.callApi=async(method,url,data)=>{
            nativeCalls.push({method,url});
            if(method==='GET')return {flow_id:'create-desk',type:'form',step_id:'sip_account',
              handler:['pbx','phone'],data_schema:[
                {name:'extension',default:'451'},{name:'username',default:'451'},
                {name:'routing',type:'expandable',schema:[]},
                {name:'membership',type:'expandable',schema:[]},
              ]};
            if(method==='DELETE')return {};
            if(data.username!=='451')throw Error('wrong login');
            person={...pending,id:'desk-profile',account_links:[{entry_id:'pbx',subentry_id:'desk'}]};
            return {type:'create_entry'};
          };
        }""")
        page.get_by_role("button", name="Add contact").click()
        edit = page.get_by_role("dialog", name="Add contact")
        edit.get_by_label("Name", exact=True).fill("Office")
        edit.get_by_role("radio", name="Create a new SIP account", exact=True).check()
        expect(edit.get_by_text("Enter the number people will dial to call this person, for example 418.")).to_be_visible()
        extension = edit.get_by_label("Extension number", exact=True)
        extension.fill("451")
        expect(edit.get_by_text("Dial 451 to call this person.")).to_be_visible()
        assert not calls(page, "save") and not page.evaluate("nativeCalls")
        review = edit.get_by_role("button", name="Review phone login", exact=True)
        review.click()
        account = page.get_by_role("dialog", name="SIP account")
        expect(account.locator("ha-form")).to_contain_text("routing membership")
        account.get_by_role("button", name="Cancel").click()
        expect(page.locator("dialog.account-dialog")).to_have_count(0)
        expect(edit).to_be_visible()
        expect(extension).to_have_value("451")
        assert [c["method"] for c in page.evaluate("nativeCalls")] == ["GET", "DELETE"]
        review.click()
        account.get_by_role("button", name="Save").click()
        expect(page.get_by_text("Contact saved.")).to_be_visible()
        assert [c["method"] for c in page.evaluate("nativeCalls")] == ["GET", "DELETE", "GET", "POST"]
        assert all(c["url"] == "config/config_entries/subentries/flow/create-desk" for c in page.evaluate("nativeCalls"))
        assert all(c["create_account"] == {"extension": "451"} and "password" not in str(c)
                   for c in calls(page, "save"))
        browser.close()


def test_linked_account_password_stays_in_the_native_edit_flow():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page, deep=True)
        page.evaluate("""() => {
          customElements.define('ha-form', class extends HTMLElement {});
          window.nativeCalls = [];
          const flow = 'config/config_entries/subentries/flow';
          let saved, step;
          window.hasSavedPassword = form => form.schema[0].selector.text.type === 'password'
            && form.schema[0].default === '' && form.data.password === saved;
          panel.hass.callApi = async (method, url, data) => {
            if (method === 'POST' && url === flow) {
              if (data.handler.join('/') !== 'pbx/phone' || data.subentry_id !== 'desk') throw Error();
              nativeCalls.push('open');
              saved = ' ' + crypto.randomUUID() + ' ';
              step = {type:'form', flow_id:'edit-desk', step_id:'sip_account', handler:data.handler,
                data_schema:[{name:'password', selector:{text:{type:'password'}}, default:'',
                              description:{suggested_value:saved}}]};
              return step;
            }
            if (url !== flow + '/edit-desk') throw Error();
            if (method === 'DELETE') {
              nativeCalls.push('cancel');
              return {};
            }
            if (method !== 'POST' || data.password !== '') throw Error();
            nativeCalls.push('blank');
            if (step.errors) return {type:'abort', reason:'account_changed'};
            step = {...step, errors:{base:'phone_alias_conflict'}};
            return step;
          };
        }""")
        configure = page.get_by_role("button", name="Configure SIP account · Office")
        configure.click()
        account = page.locator("dialog.account-dialog")
        form = account.locator("ha-form")
        assert form.evaluate("el => hasSavedPassword(el)")
        account.get_by_role("button", name="Cancel").click()
        expect(account).to_have_count(0)
        assert page.evaluate("nativeCalls") == ["open", "cancel"]

        page.get_by_role("button", name="Contact details · Office").click()
        configure.click()
        assert form.evaluate("el => hasSavedPassword(el)")
        form.evaluate("el => el.dispatchEvent(new CustomEvent('value-changed', {detail:{value:{password:''}}}))")
        account.get_by_role("button", name="Save").click()
        expect(account.get_by_role("alert")).to_have_text("phone_alias_conflict")
        assert form.evaluate("el => el.data.password === ''")
        account.get_by_role("button", name="Save").click()
        expect(form).to_have_count(0)
        expect(account.get_by_role("alert")).to_have_text("The account could not be saved.")
        expect(account.get_by_role("button", name="Save")).to_be_disabled()
        account.get_by_role("button", name="Cancel").click()
        expect(account).to_have_count(0)
        assert page.evaluate("nativeCalls") == ["open", "cancel", "open", "blank", "blank"]
        assert page.evaluate("!JSON.stringify(requests).includes('password')")
        browser.close()


def test_direct_panel_load_can_finish_native_creation_without_lovelace():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page, language="it")
        page.evaluate("""() => {
          window.submitted = false;
          handlers.save = async req => {
            window.pending = req.contact;
            return {flow_id:'cold', contact_id:'profile'};
          };
          panel.hass.loadBackendTranslation = async () => {
            await Promise.resolve();
            panel.hass = {...panel.hass,localize:key => ({
              name:'Nome account',username:'Utente SIP',password:'Password SIP',
              phone_alias_conflict:'Questo alias è già in uso.',extension:'Interno'
            })[key.split('.').at(-1)]};
          };
          const step={flow_id:'cold',type:'form',step_id:'sip_account',
              data_schema:[
                {name:'name',selector:{text:{}},default:'Studio'},
                {name:'extension',selector:{text:{}},default:'207'},
                {name:'person',selector:{entity:{domain:'person'}},description:{suggested_value:'person.office'}},
                {name:'username',selector:{text:{}},default:'207'},
                {name:'password',selector:{text:{type:'password'}},default:crypto.randomUUID()},
              ]};
          panel.hass.callApi = async (method,url,data) => {
            if(method==='GET')return step;
            if(method==='POST'){
              if(data.username==='taken')return {...step,errors:{base:'phone_alias_conflict'}};
              submitted = data.username==='studio' && Boolean(data.password) && data.person==='person.office';
              person = {...pending,id:'profile',account_links:[{entry_id:'pbx',subentry_id:'desk'}]};
              return {type:'create_entry'};
            }
            return {};
          };
        }""")
        page.get_by_role("button", name="Aggiungi contatto").click()
        edit = page.get_by_role("dialog", name="Aggiungi contatto")
        edit.get_by_label("Nome", exact=True).fill("Studio")
        choices = edit.get_by_role("group", name="Account SIP", exact=True)
        expect(choices.get_by_role("radio", name="Solo rubrica", exact=True)).to_be_checked()
        expect(choices.get_by_role("radio", name="Collega un account SIP esistente", exact=True)).to_be_visible()
        choices.get_by_role("radio", name="Crea un nuovo account SIP", exact=True).check()
        edit.get_by_label("Numero interno", exact=True).fill("207")
        expect(edit.get_by_text("Per chiamare questa persona, componi 207.")).to_be_visible()
        expect(edit.get_by_label("Nascondi questo numero in rubrica e nei file esportati")).to_be_checked()
        assert edit.evaluate("node => node.scrollWidth <= node.clientWidth")
        edit.get_by_role("button", name="Rivedi nome utente e password", exact=True).click()
        account = page.get_by_role("dialog", name="Account SIP")
        expect(account.get_by_label("Utente SIP")).to_have_value("207")
        assert account.locator('input[type="password"]').evaluate("el=>Boolean(el.value)")
        account.get_by_label("Utente SIP").fill("taken")
        account.get_by_role("button", name="Salva").click()
        expect(account.get_by_role("alert")).to_have_text("Questo alias è già in uso.", timeout=1500)
        expect(account.get_by_label("Utente SIP")).to_have_value("taken")
        account.get_by_label("Utente SIP").fill("studio")
        account.get_by_role("button", name="Salva").click()
        expect(page.get_by_text("Contatto salvato.")).to_be_visible()
        assert page.evaluate("submitted") and "password" not in str(calls(page, "save"))
        browser.close()


def test_forwarding_warning_can_cancel_before_a_number_is_removed():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page, deep=True)
        edit = page.get_by_role("dialog", name="Edit contact")
        edit.get_by_role("button", name="Remove number").first.click()
        edit.get_by_role("button", name="Save", exact=True).click()
        warning = page.get_by_role("dialog", name="Please confirm")
        expect(warning).to_contain_text("2 forwarding rules")
        warning.get_by_role("button", name="Cancel").click()
        assert calls(page, "save") == []
        expect(edit).to_be_visible()
        edit.get_by_role("button", name="Save", exact=True).click()
        warning.get_by_role("button", name="Continue").click()
        expect(edit).to_have_count(0)
        assert calls(page, "save")[0]["contact"]["numbers"] == []
        browser.close()


@pytest.mark.parametrize("language,action,save,name_error", [
    ("en", "Enable this contact", "Save", "Enter a name."),
    ("it", "Abilita questo contatto", "Salva", "Inserisci un nome."),
])
def test_a_disabled_contact_can_be_enabled_and_errors_are_translated(language, action, save, name_error):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner, language)
        page.evaluate("fixtures.pizza.enabled = false")
        mount(page, language)
        row = page.get_by_role("listitem").filter(has_text="Pizza")
        row.get_by_role("button").first.click()
        dialog = page.get_by_role("dialog")
        enable = dialog.get_by_role("button", name=action, exact=True)
        # Saving something else never enables the contact by itself.
        dialog.get_by_role("button", name=save, exact=True).click()
        expect(dialog).to_have_count(0)
        assert calls(page, "save")[0]["contact"]["enabled"] is False
        row.get_by_role("button").first.click()
        enable.click()
        expect(enable).not_to_be_visible()
        page.evaluate("() => { handlers.save = async () => { throw {code: 'invalid_contact', message: 'Enter a name.'}; }; }")
        dialog.get_by_role("button", name=save, exact=True).click()
        expect(dialog.get_by_role("alert")).to_contain_text(name_error)
        assert calls(page, "save")[1]["contact"]["enabled"] is True
        # The choice survives a refused save, and an enabled contact has no such action.
        expect(enable).not_to_be_visible()
        browser.close()


def test_search_and_edit():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        mount(page)
        rows = page.get_by_role("listitem")
        expect(rows).to_have_count(3)

        # A synced row has nothing to edit here. Subentry rows link to the editor.
        mom = rows.filter(has_text="Mom")
        expect(mom.get_by_role("combobox")).to_have_count(0)
        expect(mom.get_by_role("button")).to_have_count(0)
        expect(mom.get_by_role("checkbox")).to_have_count(0)
        desk = rows.filter(has_text="Desk")
        expect(desk).to_contain_text("SIP device")
        link = desk.get_by_role("link", name="Edit")
        expect(link).to_have_attribute("href", "/config/integrations/integration/voip_stack")
        expect(page.get_by_role("link", name="Set up a phone or service")).to_have_attribute(
            "href", "/config/integrations/integration/voip_stack"
        )

        # Typing "pi" sends one debounced request, never one for "p".
        before = len(calls(page, "list"))
        page.get_by_role("searchbox", name="Search contacts").press_sequentially("pi")
        expect(rows).to_have_count(1)
        queries = [r["query"] for r in calls(page, "list")[before:]]
        assert queries == ["pi"]
        assert calls(page, "list")[-1]["offset"] == 0
        assert calls(page, "list")[-1]["limit"] == 100

        # Edit Pizza: change the number and save.
        rows.filter(has_text="Pizza").get_by_role("button", name="Edit").click()
        dialog = page.get_by_role("dialog")
        number = dialog.get_by_label("Number", exact=True)
        number.fill("+399999")
        dialog.get_by_role("button", name="Save").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/save'))")
        saved = calls(page, "save")[0]["contact"]
        assert saved["id"] == "pizza"
        assert saved["name"] == "Pizza"
        assert saved["numbers"] == [{"raw": "+399999", "label": "cell", "preferred": True}]
        assert saved["categories"] == ["food"]
        assert saved["enabled"] is True and saved["share_override"] == "inherit"
        expect(dialog).to_have_count(0)
        browser.close()


def test_delete_selected_manual_contacts_only():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        mount(page)
        rows = page.get_by_role("listitem")
        expect(rows).to_have_count(3)
        expect(rows.filter(has_text="Desk").get_by_role("checkbox")).to_have_count(0)
        delete = page.get_by_role("button", name="Delete selected")
        expect(delete).to_be_hidden()
        rows.filter(has_text="Pizza").get_by_role("checkbox").check()
        expect(delete).to_be_enabled()
        delete.click()
        page.get_by_role("dialog").get_by_role("button", name="Delete").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/delete'))")
        assert calls(page, "delete")[0]["ids"] == ["pizza"]
        browser.close()


def test_directory_owners_and_extension_filters_on_a_narrow_screen():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 320, "height": 640})
        page.evaluate("""() => {
            const {desk, mom, pizza} = fixtures;
            const kinds = ['sip_account', 'ring_group', 'conference', 'paging', 'queue', 'assist', 'service', 'group'];
            const rows = kinds.map((kind, i) => ({
                ...desk, kind, id: 'destination' + i, source_id: 'directory',
                display_name: i === 0 ? 'Kitchen' : 'Route ' + i,
                extension: '00' + (21 + i), sip_uris: ['sip:' + 'desk'.repeat(20) + '@example.test'],
                subentry_id: ['assist', 'service'].includes(kind) ? '' : 'sub' + i,
                editor_title: ['assist', 'service'].includes(kind) ? '' : 'Caffè & A+B #1',
            }));
            rows.push(pizza, mom, {...desk, editor_title: 'Desk 201'});
            handlers.list = async req => {
                const items = rows.filter(row => (!req.kind || row.kind === req.kind)
                    && (!req.source_id || row.source_id === req.source_id
                        || (req.source_id === 'internal' && ['directory', 'subentry'].includes(row.source_id)))
                    && (req.shared == null || req.shared === row.shared)
                    && (!req.query || row.extension.includes(req.query)));
                return {items, total: items.length};
            };
        }""")
        mount(page)
        rows = page.get_by_role("listitem")
        expect(rows).to_have_count(11)
        assert "kind" not in calls(page, "list")[0]
        integration = "/config/integrations/integration/voip_stack"
        for index, label in enumerate(["SIP account", "Ring group", "Conference group", "Paging group",
                                       "Call queue", "Assist", "Service", "Group"]):
            row = page.locator(f'li[data-id="destination{index}"]')
            expect(row).to_contain_text(label)
            expect(row.locator("select, input, button")).to_have_count(0)
            if label == "Service":
                expect(row.get_by_role("link")).to_have_count(0)
                expect(row).to_contain_text("Read-only")
            else:
                url = integration if label == "Assist" else integration + "?search=Caff%C3%A8%20%26%20A%2BB%20%231"
                expect(row.get_by_role("link")).to_have_attribute("href", url)
                expect(row.get_by_role("link")).to_have_attribute("title", "Edit in VoIP Stack")
                expect(row).not_to_contain_text("Read-only")
        expect(rows.filter(has_text="Mom")).to_contain_text("Synced")
        expect(page.get_by_role("link", name="Edit in VoIP Stack · Desk")).to_have_attribute(
            "href", integration + "?search=Desk%20201"
        )
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.locator(".filter-options summary").click()
        page.get_by_role("combobox", name="Source", exact=True).select_option(label="Internal destinations")
        expect(rows).to_have_count(9)
        page.get_by_role("combobox", name="Sharing").select_option("shared")
        types = page.get_by_role("combobox", name="Contact type")
        types.select_option("sip_account")
        search = page.get_by_role("searchbox")
        expect(search).to_have_attribute("placeholder", "Search by name, extension, number, email or label")
        search.fill("0021")
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text("Extension 0021")
        assert calls(page, "list")[-1] == {
            "type": "voip_stack/contacts/list", "query": "0021", "kind": "sip_account",
            "source_id": "internal", "shared": True, "offset": 0, "limit": 100, "include_quick": True,
        }
        types.select_option("")
        assert "kind" not in calls(page, "list")[-1]
        rows.first.get_by_role("link").click()
        assert page.evaluate("location.pathname + location.search") == integration + "?search=Caff%C3%A8%20%26%20A%2BB%20%231"
        browser.close()


def test_export_downloads_all_filtered_pages_in_each_format_with_per_download_consent():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""() => {
            handlers.list = async () => ({items: [fixtures.pizza], total: 140});
            handlers.export = async req => ({content: req.format + ' · Caffè', count: 140});
        }""")
        mount(page)
        expect(page.get_by_role("button", name="Load more")).to_be_visible()
        expect(page.get_by_text("1 of 140 contacts", exact=True)).to_be_visible()
        page.locator(".filter-options summary").click()
        page.get_by_role("combobox", name="Source", exact=True).select_option("manual")
        page.get_by_role("combobox", name="Contact type").select_option("address_book")
        page.get_by_role("searchbox").fill("caffè")
        dialog = page.get_by_role("dialog")
        private = dialog.get_by_role("checkbox", name="Include contacts that are not shared")
        for fmt, sharing, consent in [("json", "", False), ("csv", "hidden", True), ("vcf", "shared", False)]:
            page.get_by_role("combobox", name="Sharing").select_option(sharing)
            expect(page.get_by_text("Exported 140 contacts.")).to_have_count(0)
            page.get_by_role("button", name="Export").click()
            expect(dialog).to_contain_text("all pages matching your filters")
            dialog.get_by_label("Export format").select_option(fmt)
            expect(private).not_to_be_checked()
            download = dialog.get_by_role("button", name="Download")
            if sharing == "hidden":
                expect(download).to_be_disabled()
                private.check()
            elif sharing == "shared":
                expect(private).to_be_disabled()
            with page.expect_download() as started:
                download.click()
            file = started.value
            assert file.suggested_filename == f"voip-stack-contacts.{fmt}"
            assert file.path().read_text() == f"{fmt} · Caffè"
            assert calls(page, "export")[-1] == {
                "type": "voip_stack/contacts/export", "query": "caffè", "kind": "address_book",
                "source_id": "manual", "format": fmt, "include_private": consent,
                **({"shared": sharing == "shared"} if sharing else {}),
            }
            expect(dialog).to_have_count(0)
            expect(page.get_by_text("Exported 140 contacts.")).to_be_visible()
        page.get_by_role("tab", name="Import").click()
        expect(page.get_by_text("Exported 140 contacts.")).to_have_count(0)
        browser.close()


def test_singular_contact_count_export_and_source():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""() => {
            const sources = handlers.sources;
            handlers.sources = async () => {
                const data = await sources();
                data.sources[0].status.count = 1;
                return data;
            };
            handlers.export = async () => ({content: 'Pizza', count: 1});
        }""")
        mount(page)
        page.get_by_role("searchbox").fill("Pizza")
        expect(page.get_by_text("1 contact", exact=True)).to_be_visible()
        page.get_by_role("button", name="Export").click()
        with page.expect_download():
            page.get_by_role("button", name="Download").click()
        expect(page.get_by_text("Exported 1 contact.", exact=True)).to_be_visible()
        page.get_by_role("tab", name="Sources").click()
        expect(page.get_by_text("Exported 1 contact.", exact=True)).to_have_count(0)
        expect(page.get_by_role("listitem").filter(has_text="Family")).to_contain_text(" · 1 contact · ")
        browser.close()


def test_where_contacts_appear_explains_the_favorites_of_esp_phones_in_italian():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 360, "height": 740})
        page.evaluate("""() => {
            const previous = handlers.sources;
            handlers.sources = async () => ({...await previous(), shared_count: 0,
                esp: {reserve: 8, budget: 56, over: []}, warnings: []});
            handlers.list = async () => ({items: Array.from({length: 12}, (_, i) => ({
                ...fixtures.desk, id: 'desk' + i, display_name: 'Desk ' + i,
                source_id: 'directory', kind: 'sip_account', extension: String(100 + i),
            })), total: 12});
        }""")
        mount(page, "it")
        panel = page.get_by_role("tabpanel")
        expect(panel.get_by_role("listitem")).to_have_count(12)
        expect(panel.get_by_role("listitem").get_by_text("Visibile in rubrica", exact=True)).to_have_count(0)
        expect(panel.locator(".contact-visibility")).to_have_count(12)
        panel.get_by_text("Dove vedo i contatti?").click()
        expect(panel).to_contain_text("I telefoni ESP mostrano i primi 56 preferiti del loro account.")
        expect(panel).not_to_contain_text("I suoi telefoni ESP non mostrano gli ultimi")
        expect(panel.get_by_role("link", name="Modifica in VoIP Stack · Desk 0")).to_be_visible()
        page.locator(".filter-options summary").click()
        panel.get_by_role("combobox", name="Tipo di contatto").select_option("sip_account")
        panel.get_by_role("button", name="Esporta").click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_role("button", name="Scarica")).to_be_enabled()
        expect(dialog.get_by_role("checkbox", name="Includi i contatti non condivisi")).not_to_be_checked()
        browser.close()


def test_empty_failed_and_cancelled_exports_never_download():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""() => {
            window.downloads = [];
            document.addEventListener('click', event => {
                if (event.target.download) downloads.push(event.target.download);
            });
            handlers.export = async () => ({count: 0, content: 'Name,Number'});
        }""")
        mount(page)
        page.get_by_role("button", name="Export").click()
        dialog = page.get_by_role("dialog")
        submit = dialog.get_by_role("button", name="Download")
        submit.click()
        expect(dialog).to_contain_text("No contacts match these export settings.")
        page.evaluate("""() => { handlers.export = async () => { throw {message: 'Export failed'}; }; }""")
        submit.click()
        expect(dialog.get_by_role("alert")).to_have_text("Export failed")
        page.evaluate("""() => {
            handlers.export = () => new Promise(resolve => {
                window.releaseExport = () => resolve({count: 1, content: 'late'});
            });
        }""")
        dialog.get_by_role("checkbox").check()
        submit.click()
        expect(submit).to_be_disabled()
        dialog.get_by_role("button", name="Cancel").click()
        page.get_by_role("button", name="Export").click()
        expect(dialog.get_by_role("checkbox")).not_to_be_checked()
        page.evaluate("releaseExport()")
        expect(dialog).to_be_visible()
        assert page.evaluate("downloads") == []
        browser.close()


def test_stale_list_response_is_discarded_and_load_more_pages():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate(
            """() => {
                const {pizza, mom} = fixtures;
                handlers.list = async (req) => {
                    if (req.query === 'slow') {
                        await new Promise(resolve => { window.releaseSlow = resolve; });
                        return {items: [mom], total: 1};
                    }
                    if (req.query === 'fast') return {items: [pizza], total: 1};
                    const total = 150;
                    const items = Array.from({length: Math.min(req.limit, total - req.offset)},
                        (_, i) => ({...pizza, id: 'c' + (req.offset + i), name: 'Contact ' + (req.offset + i),
                                    display_name: 'Contact ' + (req.offset + i)}));
                    return {items, total};
                };
            }"""
        )
        mount(page)
        rows = page.get_by_role("listitem")
        expect(rows).to_have_count(100)
        page.get_by_role("button", name="Load more").click()
        expect(rows).to_have_count(150)
        assert calls(page, "list")[-1]["offset"] == 100
        expect(page.get_by_role("button", name="Load more")).to_have_count(0)

        search = page.get_by_role("searchbox", name="Search contacts")
        search.fill("slow")
        page.wait_for_function("requests.some(r => r.query === 'slow')")
        search.fill("fast")
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text("Pizza")
        page.evaluate("releaseSlow()")
        page.wait_for_timeout(200)
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text("Pizza")
        browser.close()


VCF = (
    "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Anna\r\nTEL:+391111\r\n"
    "PHOTO;ENCODING=b;TYPE=JPEG:AAAAAAAAAAAAAAAAAAAA\r\n BBBBBBBBBBBBBBBBBBBB\r\n"
    " CCCCCCCCCCCCCCCCCCCC\r\nKEY;TYPE=PGP:SECRETKEY\r\n"
    "item1.LOGO;VALUE=uri:http://example.test/logo.png\r\nNOTE:keep me\r\nEND:VCARD\r\n"
)


def anna():
    return {
        "id": "anna", "source_id": "manual", "name": "Anna", "organization": "",
        "numbers": [{"raw": "+391111", "e164": "+391111", "label": "cell", "preferred": True}],
        "sip_uris": [], "extension": "", "categories": [], "share_override": "inherit",
        "enabled": True, "remote_uid": "", "remote_etag": "",
    }


def pick_json(page, name="contacts.json", content=b'{"format":"voip_stack.contacts","version":1}'):
    page.get_by_label("Contact file").set_input_files(
        files=[{"name": name, "mimeType": "application/json", "buffer": content}]
    )


def test_json_import_preview_keeps_manual_changes_distinct_from_managed_references():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 320, "height": 640})
        page.evaluate("""anna => {
            const update = {...anna, id: 'alice', name: 'Alice', extension: '0011',
                sip_uris: ['sip:first@example.test', 'sip:second@example.test']};
            const duplicate = {...anna, id: 'bob', name: 'Bob'};
            const conflict = {...anna, id: 'c', name: 'Casey', extension: '200'};
            window.preview = {
                contacts: [anna, update, duplicate, conflict],
                duplicates: [{incoming: update, existing_id: 'a', existing_name: 'Alice Smith'},
                             {incoming: duplicate, existing_id: 'bob', existing_name: 'Bob'}],
                conflicts: [{incoming: 'c', name: 'Casey', field: 'extension', with: 'Reception'}],
                unchanged: ['bob'], errors: ['Incomplete contact'], revision: 'r1',
                references: [
                    {kind: 'sip_account', name: 'Reception', extension: '200', status: 'matched'},
                    {kind: 'queue', name: 'Support', extension: '710', status: 'changed'},
                    {kind: 'address_book', name: 'From sync', extension: '', status: 'missing'},
                ],
            };
            handlers.import_preview = async () => preview;
        }""", anna())
        mount(page)
        page.get_by_role("tab", name="Import").click()
        expect(page.get_by_label("Contact file")).to_have_attribute(
            "accept", ".vcf,.csv,.json,text/vcard,text/csv,application/json"
        )
        content = b'{"format":"voip_stack.contacts","version":1,"contacts":[],"references":[]}'
        pick_json(page, name="PHONEBOOK.JSON", content=content)
        panel = page.get_by_role("tabpanel")
        expect(panel).to_contain_text("New 1 · Updates 1 · Duplicates 1 · Conflicts 1 · Errors 1")
        assert calls(page, "import_preview") == [{
            "type": "voip_stack/contacts/import_preview", "format": "json",
            "content": content.decode(), "mode": "merge",
        }]
        manual = page.get_by_role("table", name="Manual")
        expect(manual.get_by_role("row").filter(has_text="Anna")).to_contain_text("New")
        update = manual.get_by_role("row").filter(has_text="Alice")
        for token in ("Update", "Alice Smith", "Extension 0011", "sip:first@example.test", "sip:second@example.test"):
            expect(update).to_contain_text(token)
        expect(manual.get_by_role("row").filter(has_text="Bob")).to_contain_text("Duplicate")
        expect(manual.get_by_role("row").filter(has_text="Casey")).to_contain_text("Conflict")
        expect(panel).to_contain_text("Matched 1 · Changed 1 · Missing 1")
        managed = page.get_by_role("table", name="Managed destinations")
        expect(managed).to_contain_text("Reception")
        expect(managed).to_contain_text("Call queue")
        expect(managed).to_contain_text("Extension 710")
        expect(managed).to_contain_text("From sync")
        expect(managed.get_by_role("button")).to_have_count(0)
        assert page.evaluate("""() => document.documentElement.scrollWidth <= innerWidth &&
            Array.from(panel.shadowRoot.querySelectorAll('.table-wrap')).every(el => el.scrollWidth <= el.clientWidth)""")
        page.get_by_role("button", name="Import without 1 conflicting contact", exact=True).click()
        expect(page.get_by_role("status")).to_contain_text("Added")
        assert calls(page, "import_commit") == [{
            "type": "voip_stack/contacts/import_commit", "mode": "merge", "revision": "r1",
            "contacts": page.evaluate("preview.contacts"), "skip_conflicts": True,
        }]
        assert not calls(page, "create_destination")
        browser.close()


def test_import_updates_a_stale_preview_and_waits_for_explicit_confirmation():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""anna => {
            let revision = 0;
            handlers.import_preview = async () => ({
                contacts: [anna], duplicates: revision ? [{incoming: anna, existing_name: 'Previous name'}] : [],
                unchanged: [], conflicts: [], errors: [], revision: 'r' + (++revision),
            });
            handlers.import_commit = async req => {
                if (req.revision === 'r1') throw {
                    code: 'preview_changed', message: 'Contacts changed. Review the new preview before importing.'
                };
                return {added: 0, updated: 1, removed: 0};
            };
        }""", anna())
        mount(page)
        page.get_by_role("tab", name="Import").click()
        pick_json(page)
        submit = page.get_by_role("button", name="Import", exact=True)
        expect(page.get_by_role("table")).to_contain_text("New")
        submit.click()
        expect(page.get_by_role("alert")).to_contain_text("Review the new preview")
        expect(page.get_by_role("table")).to_contain_text("Update")
        expect(page.get_by_role("table")).to_contain_text("Previous name")
        assert len(calls(page, "import_preview")) == 2
        assert len(calls(page, "import_commit")) == 1
        submit.click()
        expect(page.get_by_role("status")).to_contain_text("updated 1")
        assert [req["revision"] for req in calls(page, "import_commit")] == ["r1", "r2"]
        browser.close()


def test_only_separately_confirmed_missing_json_destinations_can_be_created():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_viewport_size({"width": 320, "height": 640})
        page.evaluate("""() => {
            const welcome = {id: 'welcome', source: 'subentry', kind: 'automation', name: 'Welcome',
                extension: '301', enabled: true, settings: {timeout: 30, fallback_destination: 'Reception'}};
            const speaker = {id: 'office', source: 'subentry', kind: 'media', name: 'Office',
                extension: '302', enabled: true, settings: {media_player: 'media_player.speaker'}};
            window.records = [welcome, speaker];
            const created = new Set();
            handlers.import_preview = async () => ({
                contacts: [], duplicates: [], conflicts: [], errors: [],
                references: [
                    ...records.map(record => ({
                        kind: record.kind, name: record.name, extension: record.extension,
                        status: created.has(record.id) ? 'matched' : 'missing', can_create: true, record
                    })),
                    {name: 'Existing', kind: 'media', status: 'changed', can_create: true, record: speaker},
                    {name: 'Missing owner', kind: 'sip_account', status: 'missing', can_create: true,
                        record: {kind: 'sip_account'}},
                    {name: 'Unresolved', kind: 'automation', status: 'missing', record: welcome},
                ],
            });
            let attempts = 0;
            handlers.create_destination = async req => {
                if (!attempts++) throw {message: 'Destination already in use'};
                created.add(req.reference.id);
                return {};
            };
        }""")
        mount(page)
        page.get_by_role("tab", name="Import").click()
        pick_json(page)
        managed = page.get_by_role("table", name="Managed destinations")
        expect(managed.get_by_role("button")).to_have_count(2)
        expect(managed).to_contain_text("Timeout 30 s")
        expect(managed).to_contain_text("Fallback destination Reception")
        expect(managed).to_contain_text("media_player.speaker")
        expect(page.get_by_role("button", name="Import", exact=True)).to_be_disabled()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        add = managed.get_by_role("button", name="Add call destination Welcome")
        add.click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("Create Welcome in VoIP Stack?")
        expect(dialog).to_contain_text("Set up any Home Assistant automation separately.")
        dialog.get_by_role("button", name="Cancel").click()
        assert not calls(page, "create_destination")
        add.click()
        dialog.get_by_role("button", name="Add call destination").click()
        expect(page.get_by_role("alert")).to_contain_text("Destination already in use")
        expect(add).to_be_enabled()
        for name in ("Welcome", "Office"):
            managed.get_by_role("button", name=f"Add call destination {name}").click()
            dialog.get_by_role("button", name="Add call destination").click()
            expect(managed.get_by_role("row").filter(has_text=name)).to_contain_text("Matched")
            expect(page.get_by_role("status")).to_contain_text("Call destination added.")
        expect(managed.get_by_role("button")).to_have_count(0)
        records = page.evaluate("records")
        assert [req["reference"] for req in calls(page, "create_destination")] == [records[0], *records]
        assert len(calls(page, "import_preview")) == len(calls(page, "list")) == len(calls(page, "sources")) == 3
        page.get_by_label("Replace manual contacts").check()
        expect(page.get_by_role("button", name="Import", exact=True)).to_be_disabled()
        assert not calls(page, "import_commit")
        browser.close()


def test_old_file_reads_previews_and_connections_cannot_replace_the_latest_import():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""anna => {
            const read = File.prototype.text;
            File.prototype.text = function () {
                if (this.name === 'slow-read.json') {
                    return new Promise(resolve => { window.releaseRead = () => resolve('stale read'); });
                }
                return read.call(this);
            };
            handlers.import_preview = async req => {
                if (req.content === 'stale preview') {
                    await new Promise(resolve => { window.releasePreview = resolve; });
                }
                return {contacts: [{...anna, name: req.content}], duplicates: [], conflicts: [], errors: []};
            };
        }""", anna())
        mount(page)
        page.get_by_role("tab", name="Import").click()
        pick_json(page, "slow-read.json")
        page.wait_for_function("typeof window.releaseRead === 'function'")
        pick_json(page, content=b"stale preview")
        page.wait_for_function("typeof window.releasePreview === 'function'")
        pick_json(page, content=b"Latest")
        expect(page.get_by_role("table")).to_contain_text("Latest")
        page.evaluate("releaseRead(); releasePreview()")
        expect(page.get_by_role("table")).to_contain_text("Latest")
        assert [r["content"] for r in calls(page, "import_preview")] == ["stale preview", "Latest"]
        page.get_by_role("button", name="Import", exact=True).click()
        assert calls(page, "import_commit")[0]["contacts"][0]["name"] == "Latest"
        pick_json(page, content=b"stale preview")
        page.wait_for_function("requests.filter(r => r.content === 'stale preview').length === 2")
        page.evaluate("panel.hass = hass('en'); releasePreview()")
        expect(page.get_by_role("table")).to_have_count(0)
        expect(page.get_by_role("button", name="Import", exact=True)).to_have_count(0)
        expect(page.get_by_label("Merge")).to_be_enabled()
        browser.close()


def test_protected_references_are_reviewable_beyond_the_first_200_and_creation_is_json_only():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""() => {
            const references = Array.from({length: 200}, (_, i) => ({
                kind: 'sip_account', name: 'Account ' + i, extension: String(i), status: 'matched',
            }));
            references.push({kind: 'media', name: 'Last speaker', extension: '501', status: 'missing',
                can_create: true, record: {kind: 'media', settings: {media_player: 'media_player.west'}}});
            handlers.import_preview = async () => ({
                contacts: [], references, conflicts: [], duplicates: [], errors: []
            });
        }""")
        mount(page)
        page.get_by_role("tab", name="Import").click()
        for fmt, mime in (("vcf", "text/vcard"), ("csv", "text/csv"), ("json", "application/json")):
            page.get_by_label("Contact file").set_input_files(
                files=[{"name": f"contacts.{fmt}", "mimeType": mime, "buffer": b"contacts"}]
            )
            managed = page.get_by_role("table", name="Managed destinations")
            expect(page.get_by_text("Showing the first 200 of 201 contacts.")).to_be_visible()
            expect(managed).not_to_contain_text("Last speaker")
            page.get_by_role("button", name="Load more").click()
            expect(managed).to_contain_text("Last speaker")
            expect(managed.get_by_role("button")).to_have_count(1 if fmt == "json" else 0)
            expect(page.get_by_role("button", name="Import", exact=True)).to_be_disabled()
        assert not calls(page, "import_commit") and not calls(page, "create_destination")
        browser.close()


def test_import_strips_media_previews_and_commits_merge():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate(
            "(anna) => { handlers.import_preview = async () => ({contacts: [anna], duplicates: [], conflicts: [], errors: ['skipped Bob: no name or no number']}); "
            "handlers.import_commit = async () => ({added: 1, updated: 0, removed: 0, skipped: []}); }",
            anna(),
        )
        mount(page)
        page.get_by_role("tab", name="Import").click()
        page.set_input_files(
            "input[type=file]",
            files=[{"name": "people.vcf", "mimeType": "text/vcard", "buffer": VCF.encode()}],
        )
        expect(page.get_by_role("table")).to_contain_text("Anna")
        expect(page.get_by_text("skipped Bob: no name or no number")).to_be_visible()
        preview = calls(page, "import_preview")[-1]
        assert preview["format"] == "vcf"
        assert preview["mode"] == "merge"
        for removed in ("PHOTO", "LOGO", "KEY", "AAAA", "BBBB", "CCCC", "SECRETKEY"):
            assert removed not in preview["content"]
        assert "FN:Anna" in preview["content"] and "NOTE:keep me" in preview["content"]

        page.get_by_role("button", name="Import", exact=True).click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/import_commit'))")
        commit = calls(page, "import_commit")[0]
        assert commit["mode"] == "merge"
        assert commit["contacts"] == [anna()]
        assert "skip_conflicts" not in commit
        expect(page.get_by_role("status")).to_contain_text("Added 1")
        browser.close()


def test_import_csv_format_and_oversize_file_is_refused_locally():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        mount(page)
        page.get_by_role("tab", name="Import").click()
        big = "BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Big\r\nNOTE:" + "x" * (3 * 1024 * 1024 + 10) + "\r\nEND:VCARD\r\n"
        page.set_input_files(
            "input[type=file]", files=[{"name": "big.vcf", "mimeType": "text/vcard", "buffer": big.encode()}]
        )
        expect(page.get_by_role("alert")).to_contain_text("3 MiB")
        assert calls(page, "import_preview") == []
        page.set_input_files(
            "input[type=file]",
            files=[{"name": "people.csv", "mimeType": "text/csv", "buffer": b"Name,Phone\nAnna,+391111\n"}],
        )
        page.wait_for_function("requests.some(r => r.type.endsWith('/import_preview'))")
        assert calls(page, "import_preview")[0]["format"] == "csv"
        browser.close()


def test_import_conflicts_skip_and_replace_confirmation():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate(
            """(anna) => {
                const bob = {...anna, id: 'bob', name: 'Bob'};
                handlers.import_preview = async (req) => ({
                    contacts: [anna, bob], duplicates: [],
                    conflicts: [{incoming: 'bob', name: 'Bob', field: 'extension', with: 'account:200'}],
                    errors: []});
                handlers.import_commit = async () => ({added: 1, updated: 0, removed: 4, skipped: ['Bob']});
                handlers.list = async (req) => ({items: [], total: req.source_id === 'manual' ? 4 : 0});
            }""",
            anna(),
        )
        mount(page)
        page.get_by_role("tab", name="Import").click()
        page.set_input_files(
            "input[type=file]",
            files=[{"name": "people.vcf", "mimeType": "text/vcard", "buffer": VCF.encode()}],
        )
        panel = page.get_by_role("tabpanel")
        expect(panel.get_by_text("extension", exact=False).first).to_be_visible()
        expect(panel.get_by_text("account:200", exact=False).first).to_be_visible()
        commit = page.get_by_role("button", name="Import without 1 conflicting contact", exact=True)
        expect(commit).to_be_visible()

        # Replace mode asks again for a preview and then for confirmation with the count.
        page.get_by_label("Replace manual contacts").check()
        page.wait_for_function("requests.filter(r => r.type.endsWith('/import_preview')).length === 2")
        assert calls(page, "import_preview")[-1]["mode"] == "replace"
        expect(panel).to_contain_text("Replace still removes every existing manual contact.")
        commit.click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_contain_text("4 existing manual contacts")
        expect(dialog).to_contain_text("Some contacts cannot be imported.")
        dialog.get_by_role("button", name="Cancel").click()
        assert calls(page, "import_commit") == []

        commit.click()
        page.get_by_role("dialog").get_by_role("button", name="Replace").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/import_commit'))")
        sent = calls(page, "import_commit")[0]
        assert sent["mode"] == "replace" and sent["skip_conflicts"] is True
        assert len(sent["contacts"]) == 2
        expect(page.get_by_role("status")).to_contain_text("Skipped 1 conflicting contact · Bob")
        browser.close()


def test_multiple_conflicts_keep_plural_import_button_and_result():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""anna => {
            const skipped = ['Bob', 'Casey'];
            handlers.import_preview = async () => ({
                contacts: [anna, ...skipped.map(name => ({...anna, name, id: name}))],
                conflicts: skipped.map(name => ({incoming: name, name, field: 'extension', with: 'Reception'})),
                duplicates: [], errors: [],
            });
            handlers.import_commit = async () => ({added: 1, updated: 0, removed: 0, skipped});
        }""", anna())
        mount(page)
        page.get_by_role("tab", name="Import").click()
        pick_json(page)
        page.get_by_role("button", name="Import without 2 conflicting contacts", exact=True).click()
        expect(page.get_by_role("status")).to_contain_text("Skipped 2 conflicting contacts: Bob, Casey")
        page.get_by_role("tab", name="Contacts").click()
        page.get_by_role("tab", name="Import").click()
        expect(page.get_by_role("status")).to_contain_text("Skipped 2 conflicting contacts: Bob, Casey")
        browser.close()


def test_sources_tab_esp_summary_sync_reorder_and_settings():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        mount(page)
        page.get_by_role("tab", name="Sources").click()
        panel = page.get_by_role("tabpanel")
        expect(panel).to_contain_text("ESP phones show the first 56 favorites of their account.")
        expect(panel).to_contain_text("Office has 60 favorites. Its ESP phones leave out the last ones.")
        expect(panel.get_by_text("More than 256 address book contacts are shared")).to_be_visible()
        family = page.get_by_role("listitem").filter(has_text="Family")
        expect(family).to_contain_text("dav.example")
        expect(page.get_by_role("listitem").filter(has_text="Work")).to_contain_text("Login rejected")
        expect(family.get_by_role("link", name="Edit")).to_have_attribute(
            "href", "/config/integrations/integration/voip_stack"
        )
        expect(page.get_by_role("link", name="Add address book")).to_be_visible()
        # With one address book and no reserve the two optional lines leave no trace.
        page.evaluate("""() => {
            const {sources, esp} = panel.sourcesData;
            panel.renderSources.call(Object.assign(Object.create(panel), {
                sourcesData: {...panel.sourcesData, sources: sources.slice(0, 1), esp: {...esp, reserve: 0, over: []}}}));
        }""")
        expect(panel).not_to_contain_text("more slots are kept")
        assert page.evaluate("[panel.espBox.childNodes.length, panel.sourcesBox.firstChild.nodeType]") == [1, 1]
        page.evaluate("panel.renderSources()")

        family.get_by_role("button", name="Sync now").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/sync_now'))")
        assert calls(page, "sync_now")[0]["source_id"] == "src1"

        page.get_by_role("listitem").filter(has_text="Work").get_by_role("button", name="Move up").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/reorder_sources'))")
        assert calls(page, "reorder_sources")[0]["source_ids"] == ["src2", "src1"]

        page.get_by_label("Home region").fill("DE")
        page.get_by_label("ESP static contact reserve").fill("12")
        page.get_by_role("button", name="Save settings").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/settings'))")
        sent = calls(page, "settings")[0]
        assert sent["home_region"] == "DE" and sent["esp_reserve"] == 12
        browser.close()


def test_panel_is_translated_and_failed_calls_are_shown():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate(
            "() => { handlers.list = async () => { throw {code: 'not_loaded', message: 'VoIP Stack is not loaded'}; }; }"
        )
        mount(page, "it")
        expect(page.get_by_role("tab", name="Importa")).to_be_visible()
        expect(page.get_by_role("alert")).to_contain_text("VoIP Stack is not loaded")
        page.evaluate("panel.remove()")
        browser.close()


def test_contact_names_render_as_text_not_markup():
    from playwright.sync_api import expect, sync_playwright

    evil = "<img src=x onerror=window.pwned=1>"
    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate(
            """(evil) => { const {pizza} = fixtures;
                handlers.list = async () => ({items: [{...pizza, name: evil, display_name: evil}], total: 1}); }""",
            evil,
        )
        mount(page)
        row = page.get_by_role("listitem")
        expect(row).to_contain_text(evil)
        expect(row.locator("img")).to_have_count(0)
        page.wait_for_timeout(200)
        assert page.evaluate("window.pwned") is None
        browser.close()


def test_stale_sources_response_is_ignored():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate(
            """() => {
                const original = handlers.sources;
                let n = 0;
                handlers.sources = async () => {
                    const data = await original();
                    n += 1;
                    if (n === 1) {
                        await new Promise(resolve => { window.releaseFirst = resolve; });
                        data.sources[0].title = 'Stale';
                    } else data.sources[0].title = 'Fresh';
                    return data;
                };
            }"""
        )
        mount(page)
        page.get_by_role("tab", name="Sources").click()
        rows = page.get_by_role("listitem")
        expect(rows.first).to_contain_text("Fresh")
        page.evaluate("releaseFirst()")
        page.wait_for_timeout(200)
        expect(rows.first).to_contain_text("Fresh")
        expect(page.get_by_role("tabpanel")).not_to_contain_text("Stale")
        browser.close()


def test_in_flight_preview_cannot_restore_an_imported_file():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate(
            """(anna) => {
                handlers.import_preview = async () => ({contacts: [anna], duplicates: [], conflicts: [], errors: []});
                handlers.import_commit = async () => {
                    await new Promise(resolve => { window.releaseCommit = resolve; });
                    return {added: 1, updated: 0, removed: 0, skipped: []};
                };
            }""",
            anna(),
        )
        mount(page)
        page.get_by_role("tab", name="Import").click()
        page.set_input_files(
            "input[type=file]",
            files=[{"name": "people.vcf", "mimeType": "text/vcard", "buffer": VCF.encode()}],
        )
        button = page.get_by_role("button", name="Import", exact=True)
        expect(button).to_be_enabled()
        button.click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/import_commit'))")
        # While the commit runs the mode cannot change.
        for radio in page.get_by_role("radio").all():
            expect(radio).to_be_disabled()
        # A preview started meanwhile is held, then answered after the commit.
        page.evaluate(
            """(anna) => {
                handlers.import_preview = async () => {
                    await new Promise(resolve => { window.releasePreview = resolve; });
                    return {contacts: [anna], duplicates: [], conflicts: [], errors: []};
                };
                panel.imp.content = panel.imp.content || 'x';
                window.late = panel.runPreview();
            }""",
            anna(),
        )
        page.evaluate("releaseCommit()")
        expect(page.get_by_role("status")).to_contain_text("Added 1")
        page.evaluate("releasePreview()")
        page.evaluate("late")
        expect(page.get_by_role("button", name="Import", exact=True)).to_have_count(0)
        expect(page.get_by_role("table")).to_have_count(0)
        for radio in page.get_by_role("radio").all():
            expect(radio).to_be_enabled()
        browser.close()


# -- photos -------------------------------------------------------------------------------------


def image_bytes(size, fmt="PNG", noise=False, color=(200, 80, 40)):
    import io
    import os

    from PIL import Image

    image = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3)) if noise else Image.new("RGB", size, color)
    out = io.BytesIO()
    image.save(out, format=fmt, quality=95)
    return out.getvalue()


def decoded_image(data):
    import base64
    import io

    from PIL import Image

    image = Image.open(io.BytesIO(base64.b64decode(data)))
    image.load()
    return image


def vcard_properties(content):
    """Separate names and parameters from values after unfolding vCard lines."""
    unfolded = content.replace("\r\n ", "").replace("\r\n\t", "")
    for line in unfolded.split("\r\n"):
        if not line:
            continue
        header, separator, value = line.partition(":")
        assert separator
        field, _, parameters = header.partition(";")
        yield field.rsplit(".", 1)[-1].upper(), parameters.upper(), value


def test_vcard_property_names_are_independent_of_photo_bytes():
    content = ("PHOTO;ENCODING=b;TYPE=JPEG:AAAA\r\n LOGOBBBB\r\n"
               "item1.loGO;VALUE=uri:https://example.test/logo.png\r\nLOGO:icon\r\n")
    assert list(vcard_properties(content)) == [
        ("PHOTO", "ENCODING=B;TYPE=JPEG", "AAAALOGOBBBB"),
        ("LOGO", "VALUE=URI", "https://example.test/logo.png"),
        ("LOGO", "", "icon"),
    ]


def with_photo(page, photo_url="/api/voip_stack/contact_photo/token/" + "a" * 40 + ".jpg"):
    page.evaluate(
        """(url) => { const {pizza, mom} = fixtures;
            handlers.list = async () => ({items: [{...pizza, photo: 'a'.repeat(40), photo_url: url}, mom], total: 2});
            handlers.set_photo = async (req) => ({contact: {...pizza, photo: req.data ? 'b'.repeat(40) : '',
                                                            photo_url: req.data ? url : ''}}); }""",
        photo_url,
    )


def test_list_shows_photo_thumbnail():
    from playwright.sync_api import expect, sync_playwright

    url = "/api/voip_stack/contact_photo/token/" + "a" * 40 + ".jpg"
    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        with_photo(page, url)
        mount(page)
        rows = page.get_by_role("listitem")
        expect(rows).to_have_count(2)
        expect(rows.filter(has_text="Pizza").locator("img")).to_have_attribute("src", url)
        expect(rows.filter(has_text="Mom").locator("img")).to_have_count(0)
        browser.close()


@pytest.mark.parametrize("selected", ["person.two", ""])
def test_standalone_account_identity_does_not_create_a_manual_card(selected):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page)
        page.evaluate("""async () => {
            accounts[0].name = 'Casa';
            handlers.list = async () => ({total:1,items:[{...fixtures.desk, name:'Casa', display_name:'Casa',
              kind:'sip_account', subentry_id:'desk', source_id:'directory'}]});
            panel.hass.states = {
              'person.one': {attributes: {friendly_name: 'Alex', id: 'one'}},
              'person.two': {attributes: {friendly_name: 'Kim', id: 'two', entity_picture: '/local/kim.jpg'}},
            };
            Object.assign(accounts[0], {person:'person.one',
              photo_source:'folder', photo_url:'/folder.jpg'});
            await panel.loadList();
        }""")
        expect(page.get_by_role("listitem").get_by_role("link")).to_have_count(0)
        page.get_by_role("button", name="Contact details · Casa").click()
        edit = page.get_by_role("dialog")
        expect(edit.get_by_label("SIP URI")).to_have_count(0)
        expect(edit.locator(".identity .photo")).to_have_count(1)
        expect(edit.locator(".photo-mode option:checked")).to_have_text("Automatic (from the photo folder)")
        expect(edit.locator(".photo")).to_have_attribute("src", "/folder.jpg")
        person = edit.get_by_label("Home Assistant person")
        expect(person).to_have_value("person.one")
        for width in (320, 390, 1024):
            page.set_viewport_size({"width":width, "height":820})
            preview = edit.locator(".identity .photo").bounding_box()
            name = edit.get_by_label("Name", exact=True).bounding_box()
            selector = person.bounding_box()
            photo = edit.locator(".photo-mode").bounding_box()
            email = edit.get_by_label("Email address", exact=True).bounding_box()
            assert name["x"] == selector["x"] > preview["x"]
            assert selector["y"] + selector["height"] <= preview["y"] + preview["height"] + 1
            assert photo["y"] >= preview["y"] + preview["height"]
            assert photo["x"] == email["x"] == preview["x"]
            assert edit.evaluate("node => node.scrollWidth <= node.clientWidth")
        expect(edit.locator(".identity input[type=checkbox]")).to_have_count(0)
        person.select_option(selected)
        expect(edit.locator(".identity input[type=checkbox]")).to_have_count(0)
        if selected:
            expect(edit.locator(".photo-mode option:checked")).to_have_text("Automatic (from Kim)")
            expect(edit.locator(".photo")).to_have_attribute("src", "/local/kim.jpg")
        else:
            expect(edit.locator(".photo")).to_have_attribute("src", "/folder.jpg")
        assert edit.evaluate("node => node.scrollWidth <= node.clientWidth")
        edit.get_by_role("button", name="Save", exact=True).click()
        expect(edit).to_have_count(0)
        request, = calls(page, "save")
        assert request["identity_account_id"] == "desk" and request["identity_only"]
        assert request["previous_identities"] == {"desk": "person.one"}
        assert request["previous_person"] == "person.one"
        assert request["contact"]["person"] == selected
        assert "allow_presence" not in request["contact"] and "previous_allow_presence" not in request
        if selected:
            assert request["selected_person_id"] == "two"
        else:
            assert "selected_person_id" not in request
        assert not calls(page, "set_photo")
        browser.close()


@pytest.mark.parametrize("other_person", ["person.one", "person.two"])
def test_linking_accounts_requires_confirmation_only_for_different_people(other_person):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page)
        page.evaluate("""other => {
            panel.hass.states = {
              'person.one': {attributes: {friendly_name: 'Alex', id: 'one'}},
              'person.two': {attributes: {friendly_name: 'Kim', id: 'two'}},
            };
            accounts[0].person = 'person.one';
            accounts[1].person = other;
        }""", other_person)
        page.get_by_role("button", name="Contact details · Office").click()
        edit = page.get_by_role("dialog", name="Contact details · 201")
        edit.get_by_label("Link an existing account").select_option("home")
        save = edit.get_by_role("button", name="Save", exact=True)
        save.click()
        conflict = other_person != "person.one"
        if conflict:
            confirm = page.get_by_role("dialog", name="Please confirm")
            expect(confirm).to_contain_text("Use Alex for all linked SIP accounts?")
            confirm.get_by_role("button", name="Cancel").click()
            assert not calls(page, "save")
            save.click()
            confirm.get_by_role("button", name="Continue").click()
        expect(edit).to_have_count(0)
        request, = calls(page, "save")
        assert request["identity_account_id"] == "desk" and "identity_only" not in request
        assert request.get("confirm_person_change", False) is conflict
        assert request["previous_identities"] == {"desk": "person.one", "home": other_person}
        browser.close()


def test_link_person_by_entity_and_set_local_photo_folder():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""() => {
            const {pizza, desk} = fixtures;
            handlers.list = async () => ({items: [{...pizza, shared: false, person: 'person.one', photo_url: '/local-preview'},
                {...desk, kind: 'media'}], total: 2});
            const previousSources = handlers.sources;
            handlers.sources = async () => ({...await previousSources(), shared_count: 0,
                esp: {reserve: 0, budget: 64, over: []}, warnings: []});
        }""")
        mount(page)
        page.evaluate("""() => { panel.hass.states = {
            'person.one': {attributes: {friendly_name: 'Alex', id: 'one'}},
            'person.two': {attributes: {friendly_name: 'Alex', id: 'two', entity_picture: 'https://example.test/portrait'}},
            'switch.other': {attributes: {friendly_name: 'Other'}}
        }; }""")
        expect(page.get_by_role("listitem").filter(has_text="Desk")).to_contain_text("Media player")
        panel = page.get_by_role("tabpanel")
        expect(panel).to_contain_text("ESP phones show the first 64 favorites of their account.")
        page.get_by_role("listitem").filter(has_text="Pizza").get_by_role("button", name="Edit").click()
        dialog = page.get_by_role("dialog")
        people = dialog.get_by_label("Home Assistant person")
        expect(people).to_have_value("person.one")
        expect(people.locator("option")).to_have_count(3)
        expect(dialog.get_by_role("button", name="Remove photo")).to_have_count(0)
        people.select_option("person.two")
        expect(dialog.locator(".photo-mode option:checked")).to_have_text("Automatic (no photo)")
        expect(dialog.locator(".initials")).to_have_text("P")
        dialog.get_by_role("button", name="Save").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/save'))")
        request = calls(page, "save")[0]
        assert request["contact"]["person"] == "person.two"
        assert request["previous_person"] == "person.one" and request["selected_person_id"] == "two"
        assert not calls(page, "set_photo")
        page.get_by_role("tab", name="Sources").click()
        page.get_by_label("Local photo folder").fill("portraits")
        page.get_by_role("button", name="Save settings").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/settings'))")
        assert calls(page, "settings")[0]["photo_folder"] == "portraits"
        browser.close()


def test_stale_person_save_keeps_the_editor_open_and_skips_photo_changes():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        with_photo(page)
        page.evaluate("""() => {
            handlers.save = async () => { throw {
                code: 'contact_changed', message: 'The person assignment changed. Reopen the editor and try again.'
            }; };
        }""")
        mount(page)
        page.evaluate("""() => { panel.hass.states = {'person.one': { attributes: { id: 'original' } }}; }""")
        page.get_by_role("listitem").filter(has_text="Pizza").get_by_role("button", name="Edit").click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("Home Assistant person").select_option("person.one")
        page.evaluate("""() => { panel.hass.states = {'person.one': { attributes: { id: 'replacement' } }}; }""")
        dialog.get_by_role("combobox", name="Photo", exact=True).select_option("automatic")
        page.get_by_role("dialog", name="Please confirm").get_by_role("button", name="Remove photo").click()
        dialog.get_by_role("button", name="Save").click()
        expect(dialog.get_by_role("alert")).to_contain_text("Reopen the editor")
        assert calls(page, "save")[0]["selected_person_id"] == "original"
        assert not calls(page, "set_photo")
        browser.close()


def test_editor_uploads_cropped_photo():
    import io

    from PIL import Image
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("() => { handlers.set_photo = async (req) => ({contact: {...fixtures.pizza, photo: 'b'.repeat(40)}}); }")
        mount(page)
        page.get_by_role("listitem").filter(has_text="Pizza").get_by_role("button", name="Edit").click()
        dialog = page.get_by_role("dialog")
        with page.expect_file_chooser(timeout=3000) as picker:
            dialog.get_by_role("combobox", name="Photo", exact=True).select_option("custom")
        face = Image.new("RGB", (800, 600), "red")
        face.paste("lime", (250, 150, 550, 450))
        data = io.BytesIO()
        face.save(data, format="PNG")
        picker.value.set_files(
            files=[{"name": "face.png", "mimeType": "image/png", "buffer": data.getvalue()}])
        expect(dialog.get_by_role("button", name="Change file")).to_be_visible()
        expect(dialog.locator(".identity .photo")).to_have_count(1)
        expect(dialog.get_by_role("img", name="Photo preview")).to_be_visible()
        expect(dialog.get_by_role("slider")).to_have_count(1)
        preview = dialog.locator(".identity canvas")
        sample = "el => Array.from(el.getContext('2d').getImageData(10,10,1,1).data)"
        assert preview.evaluate(sample) == [255, 0, 0, 255]
        dialog.get_by_label("Zoom").fill("2")
        assert preview.evaluate(sample) == [0, 255, 0, 255]
        assert calls(page, "set_photo") == []  # nothing is uploaded before Save
        dialog.get_by_role("button", name="Save").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/set_photo'))")
        expect(dialog).to_have_count(0)
        order = page.evaluate("requests.map(r => r.type.replace('voip_stack/contacts/', ''))")
        assert order.index("save") < order.index("set_photo")
        assert "photo" not in calls(page, "save")[0]["contact"]
        request = calls(page, "set_photo")[0]
        assert request["contact_id"] == "pizza"
        photo = decoded_image(request["data"])
        assert photo.format == "JPEG" and photo.width == photo.height <= 512
        assert photo.getchannel("G").getextrema()[0] > 245
        assert photo.width == 300  # zoom 2 on the 600 px short side, never scaled up
        browser.close()


def test_editor_photo_for_a_new_contact_uses_the_saved_id():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("""() => {
            handlers.save = async (req) => ({contact: {...req.contact, id: 'new_one', source_id: 'manual'}});
            handlers.set_photo = async (req) => ({contact: {...fixtures.pizza, id: req.contact_id}}); }""")
        mount(page)
        page.get_by_role("button", name="Add contact").click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("Name", exact=True).fill("New One")
        dialog.get_by_label("Number", exact=True).fill("+391000")
        dialog.get_by_label("Choose photo").set_input_files(
            files=[{"name": "face.jpg", "mimeType": "image/jpeg", "buffer": image_bytes((1600, 1600), "JPEG")}])
        dialog.get_by_role("button", name="Save").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/set_photo'))")
        request = calls(page, "set_photo")[0]
        assert request["contact_id"] == "new_one"
        assert decoded_image(request["data"]).size == (512, 512)
        browser.close()


def test_immediate_photo_retry_ignores_previous_dialog_close():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        with_photo(page)
        mount(page)
        page.get_by_role("listitem").filter(has_text="Pizza").get_by_role("button", name="Edit").click()
        # Reopen before the browser delivers the first asynchronous close event.
        page.evaluate("""() => {
            const mode = panel.editDialog.querySelector(".photo-mode");
            const retry = () => {
                mode.value = "automatic";
                mode.dispatchEvent(new Event("change"));
            };
            retry();
            panel.confirmDialog.querySelector("button").click();
            retry();
        }""")
        page.get_by_role("dialog", name="Please confirm").get_by_role("button", name="Remove photo").click()
        expect(page.get_by_role("dialog").locator(".initials")).to_have_text("P")
        assert calls(page, "set_photo") == []
        browser.close()


def test_editor_removes_photo_only_on_save():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        with_photo(page)
        mount(page)
        rows = page.get_by_role("listitem")
        rows.filter(has_text="Pizza").get_by_role("button", name="Edit").click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_role("img", name="Photo preview")).to_be_visible()
        dialog.get_by_role("combobox", name="Photo", exact=True).select_option("automatic")
        page.get_by_role("dialog", name="Please confirm").get_by_role("button", name="Cancel").click()
        expect(dialog.locator(".photo-mode")).to_have_value("custom")
        expect(dialog.get_by_role("img", name="Photo preview")).to_be_visible()
        dialog.get_by_role("combobox", name="Photo", exact=True).select_option("automatic")
        page.get_by_role("dialog", name="Please confirm").get_by_role("button", name="Remove photo").click()
        expect(dialog.get_by_role("img", name="Photo preview")).to_have_count(0)
        expect(dialog.locator(".initials")).to_have_text("P")
        dialog.get_by_label("Name", exact=True).fill("Alex Green")
        expect(dialog.locator(".initials")).to_have_text("AG")
        dialog.get_by_role("button", name="Cancel").click()
        assert calls(page, "set_photo") == []

        rows.filter(has_text="Pizza").get_by_role("button", name="Edit").click()
        dialog.get_by_role("combobox", name="Photo", exact=True).select_option("automatic")
        page.get_by_role("dialog", name="Please confirm").get_by_role("button", name="Remove photo").click()
        dialog.get_by_role("button", name="Save").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/set_photo'))")
        assert calls(page, "set_photo") == [
            {"type": "voip_stack/contacts/set_photo", "contact_id": "pizza", "data": None}]
        browser.close()


def test_editor_refuses_a_file_that_is_not_an_image():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        mount(page)
        page.get_by_role("listitem").filter(has_text="Pizza").get_by_role("button", name="Edit").click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("Choose photo").set_input_files(
            files=[{"name": "notes.png", "mimeType": "image/png", "buffer": b"not an image"}])
        expect(dialog.get_by_role("alert")).to_contain_text("could not be read as an image")
        dialog.get_by_role("button", name="Save").click()
        page.wait_for_function("requests.some(r => r.type.endsWith('/save'))")
        assert calls(page, "set_photo") == []
        browser.close()


@pytest.mark.parametrize("header", [";base64,", r"\;base64\,"])
def test_import_keeps_shrunk_vcard_photo(header):
    import base64

    from playwright.sync_api import expect, sync_playwright

    photo = base64.b64encode(image_bytes((2000, 2000), noise=True)).decode()
    folded = "\r\n ".join(photo[i:i + 74] for i in range(0, len(photo), 74))
    vcf = ("BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Anna\r\nTEL:+391111\r\n"
           f"PHOTO;ENCODING=b;TYPE=PNG:{folded}\r\nLOGO;ENCODING=b;TYPE=PNG:{photo[:400]}\r\nEND:VCARD\r\n"
           "BEGIN:VCARD\r\nVERSION:4.0\r\nFN:Bruno\r\nTEL:+392222\r\n"
           f"PHOTO:data:image/png{header}{base64.b64encode(image_bytes((40, 80))).decode()}\r\n"
           "END:VCARD\r\n")
    assert len(vcf.encode()) > 3 * 1024 * 1024
    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("(anna) => { handlers.import_preview = async () => ({contacts: [anna], duplicates: [], conflicts: [], errors: []}); }", anna())
        mount(page)
        page.get_by_role("tab", name="Import").click()
        page.set_input_files("input[accept*='.vcf']",
                             files=[{"name": "people.vcf", "mimeType": "text/vcard", "buffer": vcf.encode()}])
        expect(page.get_by_role("table")).to_contain_text("Anna")
        content = calls(page, "import_preview")[-1]["content"]
        assert len(content.encode()) < 3 * 1024 * 1024
        fields = list(vcard_properties(content))
        assert all(name != "LOGO" for name, _, _ in fields)
        photos = []
        for name, parameters, value in fields:
            if name == "PHOTO":
                assert set(parameters.split(";")) == {"ENCODING=B", "TYPE=JPEG"}
                photos.append(decoded_image(value))
        assert [(p.format, p.size) for p in photos] == [("JPEG", (256, 256)), ("JPEG", (40, 40))]
        assert all(len(line.encode()) <= 75 for line in content.split("\r\n"))
        browser.close()


def test_import_leaves_photos_out_when_the_file_stays_too_large():
    import base64

    from playwright.sync_api import expect, sync_playwright

    cards = []
    for index in range(80):
        photo = base64.b64encode(image_bytes((300, 300), "JPEG", noise=True)).decode()
        cards.append(f"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:Person {index}\r\nTEL:+39{index:06d}\r\n"
                     f"PHOTO;ENCODING=b;TYPE=JPEG:{photo}\r\nEND:VCARD\r\n")
    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.evaluate("(anna) => { handlers.import_preview = async () => ({contacts: [anna], duplicates: [], conflicts: [], errors: []}); }", anna())
        mount(page)
        page.get_by_role("tab", name="Import").click()
        page.set_input_files("input[accept*='.vcf']",
                             files=[{"name": "people.vcf", "mimeType": "text/vcard", "buffer": "".join(cards).encode()}])
        expect(page.get_by_role("table")).to_contain_text("Anna")
        expect(page.get_by_text("Photos are left out")).to_be_visible()
        content = calls(page, "import_preview")[-1]["content"]
        assert "PHOTO" not in content and content.count("BEGIN:VCARD") == 80
        browser.close()


@pytest.mark.parametrize("language", ["en", "it", "fr", "de", "cs", "pt-BR", "ar"])
def test_account_form_first_open_uses_loaded_native_translations(language):
    """HA replaces hass while the cold subentry and selector catalogs load."""
    import json
    from playwright.sync_api import sync_playwright

    translations = json.loads((ASSETS.parent / "translations" / f"{language}.json").read_text())
    phone = translations["config_subentries"]["phone"]
    step = phone["step"]["sip_account"]
    section = step["sections"]["settings"]
    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page, language=language)
        page.evaluate("""catalog => {
          customElements.define('ha-form', class extends HTMLElement {});
          const initial = panel.hass;
          const localize = (key, values={}) => {
            const text = key.split('.').reduce((result, part) => result?.[part], {component:{voip_stack:catalog}});
            return text?.replace(/[{](\\w+)[}]/g, (_, tag) => values[tag]) || '';
          };
          initial.localize = () => '';
          initial.loadBackendTranslation = async (category, domain) => {
            if (domain !== 'voip_stack' || !['selector','config_subentries'].includes(category)) throw Error();
            await Promise.resolve();
            panel.hass = {...initial, localize};
            return keyAndValues(category);
          };
          function keyAndValues(category) {
            return (key, values) => key.startsWith('component.voip_stack.' + category + '.') ? localize(key, values) : '';
          }
          initial.callApi = async method => {
            if(method==='DELETE')return {};
            return {type:'form', flow_id:'office-test', step_id:'sip_account',handler:['pbx','phone'],
              description_placeholders:{voicemail_delivery:'SalesMail',voicemail_contacts_url:'/voip-stack-contacts',
                shared_identity:'Office, Studio'},
              data_schema:[{name:'name'}, {name:'extension'}, {name:'physical_bindings'},
                {name:'settings',type:'expandable',schema:[{name:'voicemail_email_enabled'}]}, {name:'person'}]};
          };
          void panel.accountForm({entryId:'pbx', subentryId:'desk', accountLabel:'Office'});
        }""", {"config_subentries": {"phone": phone}, "selector": translations["selector"]})
        form = page.locator("dialog.account-dialog ha-form")
        actual = form.evaluate("""form => {
          const settings=form.schema[3], nested=settings.schema[0], options={path:[settings.name]};
          return {labels:form.schema.map(field=>form.computeLabel(field)), helper:form.computeHelper(form.schema[1]),
            section:form.computeHelper(settings), nested:form.computeLabel(nested,{},options),
            sharing:form.computeHelper(form.schema[4]),
            note:form.computeHelper(nested,options), error:form.computeError('phone_alias_conflict'),
            selector:form.localizeValue('phone_route.options.voicemail'), current:form.hass===panel.hass};
        }""")
        assert "Office, Studio" in actual["sharing"]
        assert actual == {
            "labels": [step["data"][key] for key in ("name", "extension", "physical_bindings")]
            + [section["name"], step["data"]["person"]],
            "sharing": step["data_description"]["person"].format(shared_identity="Office, Studio"),
            "helper": step["data_description"]["extension"],
            "section": section["description"],
            "nested": section["data"]["voicemail_email_enabled"],
            "note": section["data_description"]["voicemail_email_enabled"].format(
                voicemail_delivery="SalesMail", voicemail_contacts_url="/voip-stack-contacts"),
            "error": phone["error"]["phone_alias_conflict"],
            "selector": translations["selector"]["phone_route"]["options"]["voicemail"],
            "current": True,
        }
        page.locator("dialog.account-dialog").press("Escape")
        browser.close()


def test_casa_standalone_sip_account_saves_public_preferred_mobile_and_email_without_person():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        page.set_default_timeout(4000)
        page.set_viewport_size({"width": 390, "height": 844})
        page.evaluate("""() => {
          const account = {entry_id:"pbx", subentry_id:"account-7", name:"Casa", username:"casa",
            extension:"401", enabled:true, person:"", usage:{}};
          const source = handlers.sources;
          handlers.sources = async () => ({...await source(), entry_id:"pbx"});
          let saved = null;
          // The unfiltered panel groups the linked SIP account under the saved manual contact.
          handlers.list = async () => ({total:1, items:[saved
            ? {...saved, display_name:saved.name, kind:"address_book", shared:true, accounts:[account]}
            : {...fixtures.desk, ...account, id:"sip-casa", display_name:"Casa", kind:"sip_account",
               source_id:"directory"}]});
          handlers.accounts = async req => ({
            entry_id:"pbx", accounts:[account], ...(saved ? {} : {contacts:[]}),
            contact:saved && req.contact_id === saved.id ? structuredClone(saved) : null,
          });
          handlers.save = async req => {
            saved = {...structuredClone(req.contact), id:"contact-9", revision:"v1", source_id:"manual"};
            saved.numbers[0].number_id = "number-3";
            account.contact_id = saved.id;
            return {contact:structuredClone(saved)};
          };
        }""")
        mount(page, "it")
        open_details = page.get_by_role("button", name="Scheda contatto · Casa", exact=True)
        open_details.click()
        dialog = page.get_by_role("dialog")
        person = dialog.get_by_label("Persona di Home Assistant")
        email = dialog.get_by_label("Indirizzo email", exact=True)
        number = dialog.get_by_label("Numero", exact=True)
        preferred = dialog.get_by_role("checkbox", name="Preferito")
        hidden = dialog.get_by_label("Nascondi questo numero in rubrica e nei file esportati")
        expect(dialog.get_by_label("Nome", exact=True)).to_have_value("Casa")
        expect(dialog.get_by_text("Casa · 401 · casa", exact=True)).to_be_visible()
        expect(person).to_have_value("")
        expect(number).to_have_count(0)
        email.fill("casa@example.invalid")
        dialog.get_by_role("button", name="Aggiungi numero").click()
        number.fill("+12025550123")
        expect(dialog.get_by_label("Etichetta", exact=True)).to_have_value("cell")
        expect(preferred).not_to_be_checked()
        preferred.check()
        preferred.uncheck()
        expect(preferred).not_to_be_checked()
        preferred.check()
        expect(hidden).to_be_checked()
        hidden.uncheck()
        dialog.get_by_role("button", name="Salva", exact=True).click()
        expect(dialog).to_have_count(0)
        expect(page.locator(".toast")).to_have_text("Contatto salvato.")
        assert calls(page, "save") == [{
            "type": "voip_stack/contacts/save", "identity_account_id": "account-7",
            "previous_person": "", "previous_identities": {"account-7": ""},
            "contact": {
                "name": "Casa", "email": "casa@example.invalid", "person": "", "organization": "",
                "numbers": [{"raw": "+12025550123", "label": "cell", "preferred": True,
                             "number_id": "", "private": False}],
                "account_links": [{"entry_id": "pbx", "subentry_id": "account-7"}],
                "extension": "", "sip_uris": [], "categories": [], "enabled": True,
                "share_override": "inherit", "ringtone_id": "",
            },
        }]
        page.get_by_role("button", name="Modifica Casa", exact=True).click()
        expect(open_details).to_have_count(0)
        expect(email).to_have_value("casa@example.invalid")
        expect(number).to_have_value("+12025550123")
        expect(preferred).to_be_checked()
        expect(hidden).not_to_be_checked()
        expect(person).to_have_value("")
        expect(dialog.get_by_text("Casa · 401 · casa", exact=True)).to_be_visible()
        assert calls(page, "accounts") == [{
            "type": "voip_stack/contacts/accounts", "subentry_id": "account-7", "include_voicemail": True,
        }, {
            "type": "voip_stack/contacts/accounts", "contact_id": "contact-9", "include_voicemail": True,
        }]
        browser.close()


def test_route_conflict_shows_the_field_and_its_owner_in_italian():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        mount(page, "it")
        page.wait_for_function("window.panel && panel.hass")
        text = page.evaluate("""() => panel.errorText({code:'namespace_conflict',
            translation_key:'contact_route_conflict', translation_placeholders:{
                field:'Extension', value:'101', kind:'SIP account', owner:'Studio'}})""")
        assert text == "Interno '101' è già in uso da Account SIP 'Studio'."
        browser.close()


def test_unlink_before_save_restores_only_automatic_mobile_privacy():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page)
        page.get_by_role("button", name="Add contact").click()
        edit = page.get_by_role("dialog")
        edit.get_by_label("Name", exact=True).fill("Mario")
        numbers = edit.get_by_label("Number", exact=True)
        privacy = edit.get_by_label("Hide this number from Phonebook and exports")
        numbers.first.fill("03111111")
        for value in ("03222222", "03333333"):
            edit.get_by_role("button", name="Add number").click()
            numbers.last.fill(value)
        privacy.nth(1).check()
        edit.get_by_role("radio", name="Use an existing SIP account").check()
        expect(privacy.first).to_be_checked()
        privacy.last.uncheck()
        edit.get_by_label("Choose an existing SIP account").select_option("home")
        edit.get_by_role("button", name="Unlink from this contact").click()
        expect(privacy.first).not_to_be_checked()
        expect(privacy.nth(1)).to_be_checked()
        expect(privacy.last).not_to_be_checked()
        edit.get_by_role("radio", name="Use an existing SIP account").check()
        expect(privacy.last).not_to_be_checked()
        expect(edit.locator(".accounts").get_by_text("New mobile numbers are hidden", exact=False)).to_be_visible()
        edit.get_by_role("radio", name="Address book only").check()
        edit.get_by_role("button", name="Save", exact=True).click()
        expect(edit).to_have_count(0)
        saved, = calls(page, "save")
        assert [row["private"] for row in saved["contact"]["numbers"]] == [False, True, False]
        browser.close()


def test_linked_extension_favorites_are_separate_from_saved_private_numbers():
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runner:
        browser, page = open_panel(runner)
        linked_panel(page)
        page.evaluate("""async () => {
          person = {...fixtures.pizza, name:'Mario', display_name:'Mario', shared:false,
            numbers:[{raw:'03111111', label:'cell', private:true, preferred:true}],
            account_links:[{entry_id:'pbx', subentry_id:'home'}]};
          handlers.list = async () => ({total:1, items:[{...person, accounts:[accounts[1]],
            assignments:[{label:'SIP · Living room',key:'linked',selected:['desk'],eligible:['desk']}]}]});
          await panel.loadList();
        }""")
        row = page.get_by_role("listitem").filter(has_text="Mario")
        expect(row.locator(".contact-visibility")).to_contain_text("Private numbers")
        expect(row.get_by_text("Linked extensions keep their own visibility and favorites settings.")).to_be_visible()
        expect(row.get_by_role("button", name="Favorites · Mario · 1 of 1")).to_be_visible()
        expect(row).not_to_contain_text("Nobody")
        page.evaluate("panel.items[0].assignments = []; panel.renderList()")
        expect(row).not_to_contain_text("Nobody")
        row.get_by_role("button", name="Edit Mario").click()
        edit = page.get_by_role("dialog")
        edit.get_by_role("button", name="Unlink from this contact").click()
        expect(edit.get_by_label("Hide this number from Phonebook and exports")).to_be_checked()
        browser.close()
