// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/**
 * Choose where a phone sends its calls with Home Assistant's searchable list.
 *
 * The integration publishes the destinations and the saved rules together, each
 * with one opaque id. This module groups, searches and draws them. It is the
 * only place that depends on the `ha-generic-picker` element.
 */
const VERSION = new URL(import.meta.url).searchParams.get("v") || "dev";
const [{ ensureNativePicker }, { contactNumbers, telephoneAddress }, { dashboardIconFor, dashboardTypeFor, phonePresentation }] =
  await Promise.all([
    import(`./voip-stack-form.js?v=${encodeURIComponent(VERSION)}`),
    import(`./voip-stack-phonebook.js?v=${encodeURIComponent(VERSION)}`),
    import(`./voip-stack-dashboard-model.js?v=${encodeURIComponent(VERSION)}`),
  ]);

const PREFIX = "voip_stack:route:";
const ACTIONS = { contact: "forward", mobile: "number", voicemail: "voicemail" };
const PAGE = 50;
// Accounts and services use the Dashboard names and icons.
const SERVICES = { assist: "assist_pipeline", ring_group: "ring" };
const KINDS = {
  mobile: ["mdi:cellphone", "Mobile"], home: ["mdi:home", "Home"], work: ["mdi:office-building", "Work"],
  fax: ["mdi:fax", "Fax"], other: ["mdi:phone", "Other"], missing_number: ["mdi:phone-alert", "Removed number"],
  voicemail: ["mdi:voicemail", "Voicemail"], hangup: ["mdi:phone-hangup", "End the call"],
  sip: ["mdi:at", ""], manual: ["mdi:dialpad", ""],
};
const NUMBER_KINDS = { cell: "mobile", home: "home", work: "work", fax: "fax", other: "other" };

const NOTICE = { id: `${PREFIX}notice`, disabled: true };

const routeId = (kind, target) => PREFIX + JSON.stringify([kind, target]);
const plain = text => String(text ?? "").toLocaleLowerCase();
const digits = text => String(text ?? "").replace(/\D/g, "");

/** Translate a list id, or an address typed by hand, to the settings action. */
export function routeCommand(value) {
  const address = String(value ?? "").trim();
  if (!address) return { action: "none" };
  if (!address.startsWith(PREFIX)) return { action: "forward", to: address };
  const choice = address.slice(PREFIX.length);
  if (!choice.startsWith("[")) return { action: choice };
  const [kind, to] = JSON.parse(choice);
  return { action: ACTIONS[kind], to };
}

function icon(name) {
  const element = document.createElement("ha-icon");
  element.slot = "start";
  element.icon = name;
  return element;
}

function text(slot, value) {
  const element = document.createElement("span");
  element.slot = slot;
  element.textContent = value;
  return element;
}

/** Keep the rule fields of one phone aligned with one published list. */
export class RouteFields {
  constructor(pickers, { translate, phoneState, changed, save }) {
    Object.assign(this, { pickers, translate, phoneState, changed, save });
    this.answer = null;
    this.error = "";
    this.forget();
    this.getItems = (search, section) => this.items(search, section);
    for (const [field, picker] of Object.entries(pickers)) {
      Object.assign(picker, {
        useTopLabel: true, noSort: true, allowCustomValue: true,
        getItems: this.getItems, rowRenderer: item => this.row(item),
      });
      picker.addEventListener("picker-opened", () => {
        this.opened = picker;
        this.forget();
        picker.refreshItems();
      });
      picker.addEventListener("picker-closed", () => {
        if (this.opened === picker) this.opened = null;
        this.forget();
      });
      picker.addEventListener("picker-retry", () => void this.load());
      picker.addEventListener("value-changed", event => {
        event.stopPropagation();
        void this.choose(field, String(event.detail.value ?? "").trim());
      });
    }
  }

  /** Follow the card. A closed panel keeps no subscription and asks nothing. */
  sync(hass, { deviceId, open, revision, busy }) {
    this.hass = hass;
    for (const picker of Object.values(this.pickers)) picker.hass = hass;
    if (this.busy !== busy) {
      this.busy = busy;
      this.paint();
    }
    const scope = open && deviceId ? JSON.stringify([deviceId, revision]) : "";
    if (scope === this.scope) return;
    this.scope = scope;
    if (!scope) return;
    if (this.deviceId !== deviceId) {
      this.deviceId = deviceId;
      this.answer = this.pending = null;
      this.error = "";
      this.paint();
    }
    void ensureNativePicker(hass);
    void this.load();
  }

  /** Resolve after the newest request, so a save never repaints the old rule. */
  load() {
    const ticket = this.ticket = {};
    this.loading = (async () => {
      let answer = null, error = "";
      try {
        answer = await this.hass.callWS({ type: "voip_stack/phonebook/route_choices", device_id: this.deviceId });
      } catch (reason) {
        error = reason?.message || String(reason);
      }
      if (ticket !== this.ticket) return this.loading;
      if (answer) this.answer = answer;
      this.error = this.answer ? "" : error;
      this.forget();
      this.paint();
      this.opened?.refreshItems();
      this.changed();
    })();
    return this.loading;
  }

  /** Drop phonebook results and the search still on its way. */
  forget() {
    clearTimeout(this.timer);
    this.pages = new Map();
    this.wanted = null;
  }

  async choose(field, value) {
    if (this.busy || this.pending || value === (this.answer?.rules[field]?.id ?? "")) return this.paint();
    const { action, to } = routeCommand(value);
    this.pending = { field, rule: this.describe(value) };
    this.paint();
    if (await this.save({ [`${field}_action`]: action, ...(to ? { [`${field}_to`]: to } : {}) })) await this.load();
    this.pending = null;
    this.paint();
  }

  /** The chosen row, before the integration confirms the rule. */
  describe(value) {
    if (!value) return null;
    const known = this.answer?.choices.find(item => item.id === value) ||
      [...this.pages.values()].flatMap(page => page.rows).find(item => item.id === value);
    return known || { id: value, kind: value === `${PREFIX}hangup` ? "hangup" : "manual", name: value };
  }

  paint() {
    const t = this.translate;
    for (const [index, [field, picker]] of Object.entries(this.pickers).entries()) {
      const rule = this.pending?.field === field ? this.pending.rule : this.answer?.rules[field] ?? null;
      Object.assign(picker, {
        searchLabel: t("Search or type a number or SIP address"),
        customValueLabel: t("Use this number or address"),
        placeholder: t("No rule"),
        emptyLabel: t("No matching contacts."),
        sections: [["accounts", "SIP accounts"], ["numbers", "My numbers"], ["phonebook", "Phonebook"],
          ["voicemail", "Voicemail"]].map(([id, label]) => ({ id, label: t(label) })),
        loading: !this.answer && !this.error,
        // One message is enough for one failed request.
        loadError: index ? undefined : this.error || undefined,
        disabled: !this.answer || !!this.busy || !!this.pending,
        value: rule?.id ?? "",
        valueRenderer: () => this.value(rule),
      });
    }
  }

  value(rule) {
    const content = document.createDocumentFragment();
    if (!rule) return content;
    const { primary, secondary, icon: name } = this.item({ ...rule, disabled: false }, false);
    content.append(icon(name), text("headline", primary));
    if (secondary) content.append(text("supporting-text", secondary));
    return content;
  }

  row(item) {
    const row = document.createElement("ha-combo-box-item");
    // The row for a typed value comes from Home Assistant, without a named icon.
    row.append(icon(item.icon || "mdi:dialpad"), text("headline", item.primary));
    if (item.secondary) row.append(text("supporting-text", item.secondary));
    if (item.disabled) row.style.opacity = ".5";
    if (!item.divider) return row;
    const group = document.createElement("div");
    const line = document.createElement("div");
    line.style.cssText = "height:1px;margin-top:6px;background:var(--divider-color)";
    group.append(row, line);
    return group;
  }

  item(choice, live = true) {
    const t = this.translate;
    const { id, kind, name, detail, disabled } = choice;
    const phone = (choice.endpoint_id && this.phoneState(choice.endpoint_id)) || null;
    const listed = phone || { kind, type: SERVICES[kind] || kind };
    const [symbol, type] = KINDS[kind] || [dashboardIconFor(listed), kind === "contact" ? "" : dashboardTypeFor(listed)];
    let primary = name || t(type), secondary = detail || "", state = "";
    if (kind === "voicemail") {
      primary = name ? t("Voicemail for {name}").replace("{name}", () => name) : t("Voicemail");
      if (disabled) secondary = t("Voicemail is turned off for this phone");
    } else if (live && phone) {
      const presence = phonePresentation(phone, { contactTile: true });
      state = t(presence.visual === "busy" ? "Busy" : presence.label);
    } else if (live && kind !== "sip_account" && name) {
      state = t(type);
    }
    secondary = [secondary === primary ? "" : secondary, state].filter(Boolean).join(" · ");
    return { id, primary, secondary, disabled: !!disabled, icon: symbol };
  }

  items(search = "", section = "") {
    const query = search.trim();
    const wanted = plain(query), number = /[a-z@]/i.test(query) ? "" : digits(query);
    const found = item => !wanted || plain(`${item.primary} ${item.secondary}`).includes(wanted) ||
      (!!number && digits(item.secondary).includes(number));
    const rows = name => (this.answer?.choices || []).filter(choice => choice.section === name)
      .map(choice => ({ ...this.item(choice), own: !!choice.own })).filter(found);
    const mailboxes = rows("voicemail");
    if (section === "voicemail") {
      if (!wanted && mailboxes[0]?.own && mailboxes.length > 1) mailboxes[0].divider = true;
      return mailboxes;
    }
    if (section === "phonebook") return this.phonebook(query);
    const t = this.translate;
    if (section === "numbers" && !this.answer?.choices.some(choice => choice.section === section)) {
      return [{ ...NOTICE, primary: t("Link a contact to this account to use its numbers"), icon: "mdi:account-plus" }];
    }
    if (section) return rows(section);
    const hangup = this.item({ id: `${PREFIX}hangup`, kind: "hangup" });
    const result = [...mailboxes.filter(item => item.own), ...[hangup].filter(found)];
    for (const [title, list] of [["SIP accounts", rows("accounts")], ["My numbers", rows("numbers")],
      ["Voicemail", mailboxes.filter(item => !item.own)], ["Phonebook", this.phonebook(query)]]) {
      if (list.length) result.push(t(title), ...list);
    }
    return result;
  }

  /** One row per public number. Search runs in the integration, after a pause. */
  phonebook(query) {
    if (!this.opened) return [];
    const t = this.translate;
    const notice = label => ({ ...NOTICE, primary: t(label), icon: "mdi:magnify" });
    const page = this.pages.get(query);
    if (!page) {
      if (this.wanted !== query) {
        this.wanted = query;
        clearTimeout(this.timer);
        this.timer = setTimeout(() => void this.search(query), query ? 250 : 0);
      }
      return [notice("Loading...")];
    }
    if (page.failed) return [{ ...notice("Could not load contacts."), icon: "mdi:alert-circle-outline" }];
    return [...page.rows.map(choice => this.item(choice)),
      ...(page.more ? [notice("Type to search more contacts")] : [])];
  }

  async search(query, retry = true) {
    const { hass, pages } = this;
    const page = { rows: [], more: false, failed: false };
    try {
      const answer = await hass.callWS({ type: "voip_stack/phonebook/search", query, offset: 0, limit: PAGE,
        ...(this.answer?.endpoint_id ? { endpoint_id: this.answer.endpoint_id } : {}) });
      page.more = answer.total > answer.items.length;
      page.rows = answer.items.filter(row => row.metadata?.contact_source !== "internal").flatMap(row => [
        ...contactNumbers(row).map(number => ({ id: routeId("contact", number), name: row.name, detail: number,
          kind: NUMBER_KINDS[row.metadata?.number_labels?.[telephoneAddress(number)]] || "other" })),
        ...(row.sip_uri ? [{ id: routeId("contact", row.sip_uri), name: row.name, detail: row.sip_uri, kind: "sip" }] : []),
      ]);
    } catch (error) {
      if (error?.code === "phonebook_changed" && retry) {
        // The contacts changed while the integration was reading them.
        if (pages === this.pages && this.wanted === query) await this.search(query, false);
        return;
      }
      console.warn("VoIP Stack: phonebook search failed", error);
      page.failed = true;
    }
    // Another query, a new list or a closed picker no longer wants this answer.
    if (pages !== this.pages || this.wanted !== query) return;
    this.wanted = null;
    pages.set(query, page);
    this.opened?.refreshItems();
  }
}
