"""The public VoIP card in phonebook mode, including the native editor boundary."""

import pytest

from .test_frontend_popup_browser import BOOTSTRAP, popup_page as popup_page

pytestmark = [pytest.mark.js_runtime, pytest.mark.browser_real]


@pytest.fixture
def phonebook(popup_page):
    page = popup_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    # HA uses standards mode. Quirks mode stretches Masonry to the viewport.
    page.route("http://phone.test/phonebook", lambda route: route.fulfill(
        content_type="text/html", body="<!doctype html><html><body></body></html>"))
    page.goto("http://phone.test/phonebook")
    page.evaluate(BOOTSTRAP)
    assert page.evaluate("document.compatMode") == "CSS1Compat"
    page.evaluate("""async () => {
      await import('/voip-stack-card.js');
      window.sensor = contacts => ({attributes:{roster_json:JSON.stringify({version:2,contacts})}});
      window.people = Array.from({length:80}, (_,i) => ({
        id:'id-'+i, name:'Office '+String(i).padStart(2,'0'), number:'+1 555 010'+i,
      }));
      // Chrome can collect a promise that only an animation frame refers to. The page keeps it.
      window.update = patch => window.drawn = (async () => {
        hass = {...hass,...patch};
        card.hass = hass;
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      })();
      hass.states = {
        'sensor.shared':sensor(people),
        'sensor.team':sensor([{id:'a',name:'Desk',extension:'0042'},
          {id:'b',name:'Desk',extension:'101',enabled:false}]),
      };
      const request = hass.connection.sendMessagePromise;
      hass.connection.sendMessagePromise = async msg => msg.type === 'voip_stack/list_devices'
        ? {devices:[],entity_ids:{phonebook:'sensor.shared'}} : request(msg);
      window.holder = document.createElement('main');
      holder.style.cssText = 'width:360px;height:440px';
      document.body.append(holder);
      window.mount = async config => {
        window.card = document.createElement('voip-stack-card');
        card.style.cssText = 'display:block;height:100%';
        card.setConfig({type:'custom:voip-stack-card',mode:'phonebook',...config});
        card.hass = hass;
        holder.replaceChildren(card);
        await update({});
      };
      window.view = () => card.shadowRoot.querySelector('voip-stack-phonebook-view').shadowRoot;
      window.list = () => view().querySelector('[role=list]');
    }""")
    yield page
    assert not errors
    assert page.evaluate("!services.length && !mics && !contexts")


def test_saved_sensor_title_and_disabled_rows_survive_mount_and_language_change(phonebook):
    page = phonebook
    page.evaluate("""() => mount({title:'Support',entity:'sensor.team',show_disabled:true,
        empty_text:'No team members'})""")
    for language in ("en", "it"):
        page.evaluate("language => update({language})", language)
        assert page.get_by_role("list", name="Support").count() == 1
        assert page.locator("code").all_text_contents() == ["0042", "101"]
    assert page.get_by_text("Interno:", exact=True).count() == 2
    page.evaluate("() => update({states:{...hass.states,'sensor.team':sensor([])}})")
    assert page.get_by_text("No team members").count() == 1
    page.evaluate("() => mount({entity:'sensor.team'})")
    assert page.get_by_role("list", name="Rubrica VoIP").count() == 1
    page.evaluate("() => card.setConfig({...card.config,title:'Custom'})")
    assert page.get_by_text("Nessun contatto disponibile.").count() == 1


def test_editor_empty_title_does_not_restore_the_previous_phone_name(phonebook):
    page = phonebook
    saved = page.evaluate("""async () => {
      const editor = await customElements.get('voip-stack-card').getConfigElement();
      editor.setConfig({type:'custom:voip-stack-card',mode:'sip_account',name:'Office',device_id:'old'});
      editor.hass = hass;
      document.body.append(editor);
      const form = editor.querySelector('ha-form');
      const change = patch => form.dispatchEvent(new CustomEvent('value-changed',
        {detail:{value:{...form.data,...patch}}}));
      let config;
      editor.addEventListener('config-changed', e => { config = e.detail.config; });
      change({mode:'phonebook'});
      change({title:''});
      editor.setConfig(config);
      await mount(config);
      return {config,title:form.data.title};
    }""")
    assert saved["title"] == ""
    assert saved["config"]["name"] == "Office"
    assert "device_id" not in saved["config"]
    assert page.locator(".header").count() == 0
    assert page.get_by_role("list", name="VoIP phonebook").count() == 1


def test_registration_and_registry_updates_preserve_the_reading_position(phonebook):
    page = phonebook
    page.evaluate("() => mount({})")
    original = page.evaluate("""() => {
      const link = list().querySelectorAll('a')[40];
      link.focus();
      window.reading = () => [list().scrollTop,view().activeElement?.textContent];
      return reading();
    }""")
    assert original[0] > 0
    assert original[1] == "+1 555 01040"
    page.evaluate("() => update({entities:{'sensor.unrelated':{}}})")
    assert page.evaluate("reading()") == original
    page.evaluate("""() => {
      people[0].metadata = {registered:false};
      return update({states:{'sensor.shared':sensor(people)}});
    }""")
    assert page.evaluate("reading()") == original
    page.evaluate("""() => {
      people.at(-1).name = 'Warehouse';
      return update({states:{'sensor.shared':sensor(people)}});
    }""")
    assert page.get_by_text("Warehouse").count() == 1
    assert page.evaluate("reading()") == original
    page.evaluate("() => update({language:'it'})")
    assert page.get_by_role("list", name="Rubrica VoIP").count() == 1
    assert page.evaluate("reading()") == original
    page.evaluate("""() => {
      people[40].number = '+1 555 99999';
      return update({states:{'sensor.shared':sensor(people)}});
    }""")
    assert page.evaluate("view().activeElement === list()")
    page.evaluate("() => update({states:{}})")
    assert page.get_by_role("listitem").count() == 0


def test_telephone_links_keep_the_complete_dial_string(phonebook):
    page = phonebook
    page.evaluate("""async () => {
      hass.states['sensor.shared'] = sensor([{name:'Feature',number:'*21*123#'},
        {name:'External',number:'(+39) 06 5550-0100'}, {name:'Invalid',number:'---'}]);
      await mount({});
    }""")
    assert page.locator("a[href]").evaluate_all(
        "links => links.map(a => [a.protocol,decodeURIComponent(a.pathname),a.hash])"
    ) == [["tel:", "+390655500100", ""], ["tel:", "*21*123#", ""]]
    assert page.get_by_text("---", exact=True).count() == 1


def test_sip_addresses_are_never_converted_to_telephone_numbers(phonebook):
    page = phonebook
    page.evaluate("""async () => {
      hass.states['sensor.shared'] = sensor([
        {id:'office',name:'Office',number:'sip:210@pbx42.example.test:5060;transport=tcp'},
        {id:'desk',sip_uri:'sips:desk@example.test?subject=private'},
      ]);
      await mount({});
    }""")
    assert page.get_by_role("link").count() == 0
    assert page.get_by_text("sip:210@pbx42.example.test:5060", exact=True).count() == 1
    assert page.get_by_text("sips:desk@example.test", exact=True).count() == 1


def test_phonebook_fits_sections_and_keeps_masonry_scrollable(phonebook):
    page = phonebook
    page.evaluate("""async () => {
      people[0].extension = '0042';
      people[0].number = '+390655501234567';
      hass.states['sensor.shared'] = sensor(people);
      await mount({});
    }""")
    for width, height in ((128, 184), (196, 184), (360, 440), (400, 504), (360, None)):
        box = page.evaluate("""async ([width,height]) => {
          holder.style.width = width+'px';
          holder.style.height = height ? height+'px' : 'auto';
          await update({});
          const root = list(), rect = root.getBoundingClientRect();
          return {
            height:view().querySelector('ha-card').offsetHeight,
            scrollable:root.scrollHeight > root.clientHeight,
            fits:[...root.querySelectorAll('code,a')].every(node =>
              node.getBoundingClientRect().right <= rect.left + root.clientWidth + 1),
          };
        }""", [width, height])
        assert box == {"height": height or 440, "scrollable": True, "fits": True}
    page.evaluate("""async () => {
      holder.style.cssText = 'width:128px;height:184px';
      card.setConfig({...card.config,title:'Phonebook of the technical support team and the night shift'});
      await update({});
    }""")
    # Padding inside a line-clamped box can expose fragments of the third line.
    assert page.evaluate("""() => {
      const header = view().querySelector('.header');
      return header.clientHeight <= 2 * parseFloat(getComputedStyle(header).lineHeight) + 1;
    }""")
    assert page.evaluate("""() => list().clientHeight >= list().querySelector('.contact-heading').offsetHeight &&
        list().getBoundingClientRect().bottom <= view().querySelector('ha-card').getBoundingClientRect().bottom""")


def test_wheel_at_the_end_reaches_the_outer_scroll_area(phonebook):
    page = phonebook
    page.evaluate("""async () => {
      await mount({});
      window.pane = document.createElement('section');
      pane.style.cssText = 'width:380px;height:470px;overflow:auto';
      const tail = document.createElement('div');
      tail.style.height = '1000px';
      document.body.append(pane);
      pane.append(holder,tail);
      list().scrollTop = list().scrollHeight;
    }""")
    page.mouse.move(160, 280)
    page.mouse.wheel(0, 120)
    page.wait_for_function("pane.scrollTop > 0")
    assert page.evaluate("window.scrollY") == 0
