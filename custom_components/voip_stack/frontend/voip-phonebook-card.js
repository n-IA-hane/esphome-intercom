// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

const PHONEBOOK_MODULE_VERSION = (() => {
  try { return new URL(import.meta.url).searchParams.get("v") || "dev"; }
  catch (_) { return "dev"; }
})();
const { voipStackTranslate } = await import(`./voip-stack-i18n.js?v=${encodeURIComponent(PHONEBOOK_MODULE_VERSION)}`);

const { publicDialTarget, publicDisplayName, publicDisplayAddress } = await import(`./voip-stack-card-model.js?v=${encodeURIComponent(PHONEBOOK_MODULE_VERSION)}`);
const { VoipEntityIds } = await import(`./voip-stack-entity-ids.js?v=${encodeURIComponent(PHONEBOOK_MODULE_VERSION)}`);
const { installWheelScrollHandoff } = await import(`./voip-stack-card-view.js?v=${encodeURIComponent(PHONEBOOK_MODULE_VERSION)}`);
const { AccountDirectory, accountLabel, groupPhonebook, localPhonebookPage, contactNumbers, numberLabel, telephoneAddress, dialableExtension, phonebookControls, phonebookStyles, openPhonebook, stillListed, inPhonebook, phonebookFields, renderQuickContacts } =
  await import(`./voip-stack-phonebook.js?v=${encodeURIComponent(PHONEBOOK_MODULE_VERSION)}`);
export { AccountDirectory, openPhonebook, stillListed, dialableExtension, inPhonebook, renderQuickContacts };

class VoipPhonebookView extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._sharedEntityIds = new VoipEntityIds();
    this._hass = null;
    this._lastRoster = null;
    this._resizeObserver = new ResizeObserver(() => this._measure());
  }

  connectedCallback() { this._observe(); }
  disconnectedCallback() { this._resizeObserver.disconnect(); }

  _observe() {
    const card = this.shadowRoot?.querySelector("ha-card");
    if (card) {
      this._resizeObserver.disconnect();
      this._resizeObserver.observe(card);
      this._measure();
    }
  }

  _measure() {
    const card = this.shadowRoot?.querySelector("ha-card");
    if (!card) return;
    card.classList.toggle("narrow", card.clientWidth < 420);
    card.classList.toggle("wide", card.clientWidth >= 560);
    card.classList.toggle("short", card.clientHeight < 300);
  }

  static _assertConfig(config) {
    const entity = config?.entity;
    if (!entity) return;
    if (typeof entity !== "string" || !entity.startsWith("sensor.")) {
      throw new Error("VoIP Phonebook requires a sensor entity");
    }
  }

  setConfig(config) {
    VoipPhonebookView._assertConfig(config);
    if (this._config.entity !== config.entity) this._page = null;
    this._config = { ...config };
    this._lastRoster = null;
    this._render();
  }

  set hass(hass) {
    if (this._hass?.language !== hass?.language) this._lastRoster = null;
    this._hass = hass;
    if (!this._config.entity) {
      this._sharedEntityIds.update(hass, () => this._render());
    }
    this._render();
  }

  _contacts(raw) {
    if (!raw) return [];
    try {
      const parsed = typeof raw === "string" ? JSON.parse(raw) : raw;
      const contacts = Array.isArray(parsed) ? parsed : parsed?.contacts || parsed?.entries || [];
      return contacts
        .filter((contact) => contact && (this._config.show_disabled || contact.enabled !== false))
        .sort((a, b) => this._name(a).localeCompare(this._name(b), undefined, { sensitivity: "base" }));
    } catch (_) {
      return [];
    }
  }

  _name(contact) {
    return publicDisplayAddress(publicDisplayName(contact)) || voipStackTranslate(this._hass, "Unnamed");
  }

  _appendContact(list, contact) {
    const row = document.createElement("div");
    row.className = "contact";

    row.setAttribute("role", "listitem");
    const heading = document.createElement("div");
    heading.className = "contact-heading";
    const icon = document.createElement("ha-icon");
    icon.setAttribute("icon", contact.number ? "mdi:phone-classic" : "mdi:account-voice");
    const name = document.createElement("span");
    name.className = "contact-name";
    name.textContent = this._name(contact);
    heading.append(icon, name);
    row.appendChild(heading);

    const details = document.createElement("div");
    details.className = "details";
    const linked = contact.metadata?.linked_accounts || [];
    const lineGroup = linked.length && !contact.metadata?.contact_source;
    for (const account of lineGroup ? [contact, ...linked] : linked) {
      const route = document.createElement("div");
      const login = publicDisplayAddress(publicDialTarget(account));
      const label = accountLabel(account);
      route.textContent = "↳ " + label + (!account.extension && login && login !== label ? " · " + login : "");
      details.appendChild(route);
    }
    const dialExtension = !lineGroup && dialableExtension(contact);
    if (dialExtension) {
      const extension = document.createElement("div");
      const arrow = document.createElement("span");
      arrow.className = "arrow";
      arrow.textContent = "↳";
      const label = document.createElement("span");
      label.textContent = voipStackTranslate(this._hass, "Extension:");
      const value = document.createElement("code");
      value.textContent = dialExtension;
      extension.append(arrow, label, value);
      details.appendChild(extension);
    }
    for (const raw of contactNumbers(contact)) {
      const number = document.createElement("div");
      const arrow = document.createElement("span");
      arrow.className = "arrow";
      arrow.textContent = "↳";
      const label = document.createElement("span");
      const kind = numberLabel(contact, raw, text => voipStackTranslate(this._hass, text));
      label.textContent = kind || voipStackTranslate(this._hass, "Number:");
      // A SIP address in an imported number field is not a telephone number.
      const digits = telephoneAddress(raw);
      const link = document.createElement(digits ? "a" : "span");
      if (digits) {
        // A literal # starts a URI fragment and would truncate the dial string.
        link.href = `tel:${digits.replaceAll("#", "%23")}`;
        link.contactId = contact.id || this._name(contact);
      }
      link.textContent = publicDisplayAddress(raw);
      number.append(arrow, label, link);
      details.appendChild(number);
    }
    if (details.childElementCount) row.appendChild(details);
    list.appendChild(row);
  }

  _render() {
    const entity = this._config.entity || this._sharedEntityIds.phonebook;
    const raw = this._hass?.states?.[entity]?.attributes?.roster_json || "";
    if (raw === this._lastRoster) return;
    this._lastRoster = raw;
    const contacts = this._contacts(raw);
    // Registration updates can change metadata without changing a single row.
    // Older roster-only sensors keep their existing continuous list. A
    // configured sensor is always searched locally, never through the PBX.
    const browse = this._config.entity || contacts.some(inPhonebook);
    const visible = JSON.stringify([this._hass?.language, this._config, browse,
      contacts.map(phonebookFields)]);
    if (visible === this._lastVisible) return;
    this._lastVisible = visible;

    const previous = this.shadowRoot.querySelector(".list");
    const scrollTop = previous?.scrollTop || 0;
    const focused = this.shadowRoot.activeElement;
    this.shadowRoot.replaceChildren();

    const style = document.createElement("style");
    style.textContent = `
      ${phonebookStyles}
      :host { display: block; height: 100%; min-height: 0; }
      ha-card {
        box-sizing: border-box;
        display: flex;
        flex-direction: column;
        height: 100%;
        /* Sections supply the exact height. In Masonry cap the natural
           content height at the same seven rows as getGridOptions(). */
        min-height: 100%;
        max-height: calc(7 * var(--ha-section-grid-row-height, 56px) + 6 * var(--ha-section-grid-row-gap, 8px));
        overflow: hidden;
      }
      .header {
        flex: 0 0 auto;
        margin: 18px 18px 10px;
        font-size: 1.35rem;
        font-weight: 500;
        line-height: 1.25;
        text-align: center;
        overflow-wrap: anywhere;
        overflow: hidden;
        display: -webkit-box;
        -webkit-box-orient: vertical;
        -webkit-line-clamp: 2;
      }
      .header[hidden] { display: none; }
      .directory-search { width:calc(100% - 24px); margin:6px 12px; }
      .directory-pager { margin-inline:10px; }
      ha-card.short .directory-search { padding:5px 8px; margin-block:2px; }
      ha-card.short .directory-pager { padding-block:0; }
      ha-card.narrow .directory-count { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
      .list {
        flex: 1 1 auto;
        min-height: 0;
        overflow-x: hidden;
        overflow-y: auto;
        padding: 4px 18px 16px;
        scrollbar-gutter: stable;
      }
      .contact { padding: 8px 0; }
      .contact + .contact { border-top: 1px solid var(--divider-color); }
      .contact-heading { display: flex; align-items: center; gap: 8px; min-width: 0; }
      .contact-heading ha-icon { --mdc-icon-size: 22px; flex: 0 0 auto; }
      .contact-name { overflow: hidden; font-weight: 600; text-overflow: ellipsis; white-space: nowrap; }
      .details { margin: 5px 0 0 30px; color: var(--secondary-text-color); font-size: .9rem; }
      .details > div {
        display: flex; flex-wrap: wrap; align-items: baseline; column-gap: 6px;
        min-width: 0; padding: 2px 0; overflow-wrap: anywhere;
      }
      .arrow { color: var(--secondary-text-color); }
      code {
        color: var(--primary-text-color);
        background: transparent;
        padding: 0;
        font-family: inherit;
      }
      a { color: var(--primary-color); text-decoration: none; }
      a:hover { text-decoration: underline; }
      .empty { color: var(--secondary-text-color); font-style: italic; padding: 12px 0; }
      ha-card.wide .list {
        display: grid;
        grid-template-columns: repeat(2, minmax(0, 1fr));
        align-content: start;
        column-gap: 24px;
      }
      ha-card.wide .contact:nth-child(2) { border-top: 0; }
      ha-card.short .header { margin: 10px 14px 6px; font-size: 1.1rem; }
      ha-card.short .list { padding: 2px 14px 10px; }
      ha-card.short .contact { padding: 4px 0; }
      ha-card.short .details { margin-top: 2px; }
      ha-card.narrow .details { margin-left: clamp(0px, 100% - 180px, 26px); }
    `;

    const card = document.createElement("ha-card");
    const configuredTitle = String(
      Object.hasOwn(this._config, "title")
        ? this._config.title || ""
        : voipStackTranslate(this._hass, "VoIP Phonebook"),
    ).trim();
    if (configuredTitle) {
      const title = document.createElement("div");
      title.className = "header";
      title.textContent = configuredTitle;
      title.title = configuredTitle;
      card.appendChild(title);
    }

    const list = document.createElement("div");
    list.className = "list";
    installWheelScrollHandoff(list);
    list.setAttribute("role", "list");
    list.setAttribute("aria-label", configuredTitle || voipStackTranslate(this._hass, "VoIP phonebook"));
    list.tabIndex = 0;
    const t = text => voipStackTranslate(this._hass, text);
    const show = (query, offset) => {
      const page = controls ? localPhonebookPage(contacts, query, offset) : {items:groupPhonebook(contacts)};
      list.replaceChildren();
      if (!page.items.length) {
        const empty = document.createElement("div");
        empty.className = "empty";
        empty.textContent = query ? t("No matching contacts.") : this._config.empty_text || t("No contacts available.");
        list.appendChild(empty);
      } else {
        page.items.forEach(contact => this._appendContact(list, contact));
      }
      if (controls) {
        this._page = {query, offset:page.offset};
        controls.update(page.offset, page.total);
      }
      list.scrollTop = 0;
    };
    const controls = browse && contacts.length ? phonebookControls(t, show) : null;
    if (controls) {
      controls.search.placeholder = t("Search contacts");
      controls.search.value = this._page?.query || "";
      card.append(controls.search, list, controls.pager);
    } else card.appendChild(list);
    show(controls?.search.value || "", this._page?.offset || 0);
    this.shadowRoot.append(style, card);
    this._observe();
    if (controls && focused?.classList.contains("directory-search")) {
      controls.search.focus({preventScroll:true});
      controls.search.setSelectionRange(focused.selectionStart, focused.selectionEnd);
    } else if (focused) {
      const sameNumber = focused.href && [...list.querySelectorAll("a")].find(link =>
        link.contactId === focused.contactId && link.href === focused.href);
      (sameNumber || list).focus({ preventScroll: true });
    }
    list.scrollTop = scrollTop;
  }
}

if (!customElements.get("voip-stack-phonebook-view")) {
  customElements.define("voip-stack-phonebook-view", VoipPhonebookView);
}
