// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

import { voipStackTranslate } from "./voip-stack-i18n.js";

// Admin panel for the address book: contacts, import and address-book sources.
// Every number, name and error text that comes from the backend is rendered as
// text, never as markup.
const COMMAND = "voip_stack/contacts/";
const MANUAL = "manual";
const SUBENTRY = "subentry";
const PAGE = 100;
const MAX_PAGE = 500;
const SEARCH_DELAY = 250;
const MAX_IMPORT_BYTES = 3 * 1024 * 1024;
const PREVIEW_ROWS = 200;
const ESP_RESERVE_MAX = 56;
const INTEGRATION_URL = "/config/integrations/integration/voip_stack";
const LABELS = ["cell", "home", "work", "fax", "other"];
const OVERRIDES = ["inherit", "share", "hide"];
// A vCard line that starts one of the embedded binary properties.
const MEDIA_PROPERTY = /^(?:[A-Za-z0-9-]+\.)?(?:PHOTO|LOGO|SOUND|KEY)[;:]/i;
const PHOTO_PROPERTY = /^(?:[A-Za-z0-9-]+\.)?PHOTO[;:]/i;
// A photo upload is a square JPEG of at most this many pixels a side. The
// server keeps 256 x 256, so an import never sends more than that.
const PHOTO_SIDE = 512;
const IMPORT_PHOTO_SIDE = 256;
const PHOTO_QUALITY = 0.9;
const PREVIEW_SIDE = 160;

// Embedded photos, logos, sounds and keys can be megabytes. This drops them
// all, folded continuation lines included.
export function stripVcardMedia(text) {
  const kept = [];
  let skipping = false;
  for (const line of String(text).split(/\r\n|\n|\r/)) {
    if (skipping && /^[ \t]/.test(line)) continue;
    skipping = MEDIA_PROPERTY.test(line);
    if (!skipping) kept.push(line);
  }
  return kept.join("\r\n");
}

export function utf8Size(text) {
  return new TextEncoder().encode(text).length;
}

const unit = (value) => Math.max(-1, Math.min(1, Number(value) || 0));

// The square part of `image` to keep: `zoom` 1 is the largest centered square,
// `offsetX`/`offsetY` move it from -1 (left/top edge) to 1 (right/bottom edge).
// The result is at most `size` pixels a side and never scaled up.
export function cropSquare(image, { zoom = 1, offsetX = 0, offsetY = 0, size = PHOTO_SIDE } = {}) {
  const side = Math.min(image.width, image.height) / Math.max(1, Number(zoom) || 1);
  const x = ((image.width - side) / 2) * (1 + unit(offsetX));
  const y = ((image.height - side) / 2) * (1 + unit(offsetY));
  const out = Math.max(1, Math.round(Math.min(size, side)));
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = out;
  const context = canvas.getContext("2d");
  // Transparency becomes white, as on the server.
  context.fillStyle = "#fff";
  context.fillRect(0, 0, out, out);
  context.imageSmoothingQuality = "high";
  context.drawImage(image, x, y, side, side, 0, 0, out, out);
  return canvas;
}

function jpegBase64(canvas) {
  return canvas.toDataURL("image/jpeg", PHOTO_QUALITY).split(",")[1];
}

async function readImage(blob) {
  return createImageBitmap(blob, { imageOrientation: "from-image" });
}

// The base64 data of an inline vCard PHOTO, or "" for a URL or no data.
function inlinePhoto(line) {
  const colon = line.indexOf(":");
  const params = line.slice(0, colon);
  let value = line.slice(colon + 1).trim();
  if (/^data:/i.test(value)) {
    const comma = value.indexOf(",");
    if (comma < 0 || !/;base64$/i.test(value.slice(0, comma))) return "";
    value = value.slice(comma + 1);
  } else if (!/;ENCODING=(?:b|base64)(?:[;:]|$)/i.test(params + ":")) {
    return "";
  }
  return value.replace(/\s+/g, "");
}

async function shrinkPhoto(data, side) {
  let image;
  try {
    const bytes = Uint8Array.from(atob(data), (char) => char.charCodeAt(0));
    image = await readImage(new Blob([bytes]));
    return jpegBase64(cropSquare(image, { size: side }));
  } catch {
    return "";
  } finally {
    image?.close();
  }
}

// Keeps the first inline photo of each card as a small square JPEG, folded at
// 75 octets. A photo by URL, one the browser cannot decode, and all logos,
// sounds and keys are dropped. Every other line is kept as it was.
export async function shrinkVcardPhotos(text, { maxSide = IMPORT_PHOTO_SIDE } = {}) {
  const properties = [];
  for (const line of String(text).split(/\r\n|\n|\r/)) {
    if (/^[ \t]/.test(line) && properties.length) properties.at(-1).push(line);
    else properties.push([line]);
  }
  const kept = [];
  let hasPhoto = false;
  for (const lines of properties) {
    const first = lines[0];
    if (/^BEGIN:VCARD\s*$/i.test(first)) hasPhoto = false;
    if (!MEDIA_PROPERTY.test(first)) {
      kept.push(...lines);
      continue;
    }
    if (!PHOTO_PROPERTY.test(first) || hasPhoto) continue;
    const data = inlinePhoto(lines[0] + lines.slice(1).map((line) => line.slice(1)).join(""));
    const jpeg = data ? await shrinkPhoto(data, maxSide) : "";
    if (!jpeg) continue;
    hasPhoto = true;
    const photo = "PHOTO;ENCODING=b;TYPE=JPEG:" + jpeg;
    kept.push(photo.slice(0, 75));
    for (let index = 75; index < photo.length; index += 74) kept.push(" " + photo.slice(index, index + 74));
  }
  return kept.join("\r\n");
}

function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node[key] = value;
    else if (["value", "checked", "disabled", "hidden", "selected", "textContent"].includes(key)) node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === undefined || child === null || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function navigate(event) {
  // Let the browser handle new-tab clicks; otherwise stay inside the HA frontend.
  if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  history.pushState(null, "", event.currentTarget.getAttribute("href"));
  window.dispatchEvent(new CustomEvent("location-changed", { detail: { replace: false } }));
}

class ContactsPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.seq = { list: 0, sources: 0, preview: 0 };
    this.tab = "contacts";
    this.query = "";
    this.sourceFilter = "";
    this.sharedFilter = "";
    this.items = [];
    this.total = 0;
    this.listBusy = false;
    this.listError = "";
    this.selected = new Set();
    this.sourcesData = null;
    this.sourcesError = "";
    this.syncing = new Set();
    this.busyOrder = false;
    this.settingsDirty = false;
    this.settingsMessage = "";
    this.imp = { mode: "merge", format: "", content: "", name: "", preview: null, error: "", notice: "", busy: false, result: null };
    this.draft = null;
    this.build();
  }

  translate(text) { return voipStackTranslate(this._hass, text); }

  fmt(template, values) {
    return this.translate(template).replace(/\{(\w+)\}/g, (match, key) => (key in values ? String(values[key]) : match));
  }

  set hass(value) {
    this._hass = value;
    if (this.builtLanguage !== value?.language) this.build();
    this.attach();
  }

  get hass() { return this._hass; }

  set route(value) { this._route = value; }

  set narrow(value) { this._narrow = value; }

  set panel(value) { this._panel = value; }

  connectedCallback() { this.attach(); }

  disconnectedCallback() {
    clearTimeout(this.searchTimer);
    this.connection = undefined;
    for (const kind of Object.keys(this.seq)) this.seq[kind] += 1;
  }

  attach() {
    if (!this.isConnected || !this._hass) return;
    const connection = this._hass.connection;
    if (connection === this.connection) return;
    this.connection = connection;
    this.loadList();
    this.loadSources();
  }

  // -- requests ----------------------------------------------------------------------

  call(name, payload = {}) {
    return this._hass.callWS({ type: COMMAND + name, ...payload });
  }

  begin(kind) { return ++this.seq[kind]; }

  live(kind, token, connection) {
    return this.isConnected && token === this.seq[kind] && connection === this.connection;
  }

  errorText(error) {
    const message = error?.message || error?.code || "Request failed";
    return this.translate(String(message));
  }

  async loadList({ append = false, keep = false } = {}) {
    if (!this._hass) return;
    const token = this.begin("list");
    const connection = this.connection;
    const offset = append ? this.items.length : 0;
    const limit = keep ? Math.min(MAX_PAGE, Math.max(PAGE, this.items.length)) : PAGE;
    const payload = { query: this.query, offset, limit };
    if (this.sourceFilter) payload.source_id = this.sourceFilter;
    if (this.sharedFilter) payload.shared = this.sharedFilter === "shared";
    this.listBusy = true;
    this.renderList();
    try {
      const result = await this.call("list", payload);
      if (!this.live("list", token, connection)) return;
      this.items = append ? this.items.concat(result.items) : result.items;
      this.total = result.total;
      this.listError = "";
      const present = new Set(this.items.map((item) => item.id));
      this.selected = new Set([...this.selected].filter((id) => present.has(id)));
    } catch (error) {
      if (!this.live("list", token, connection)) return;
      this.listError = this.errorText(error);
    }
    this.listBusy = false;
    this.renderList();
  }

  async loadSources() {
    if (!this._hass) return;
    const token = this.begin("sources");
    const connection = this.connection;
    try {
      const result = await this.call("sources");
      if (!this.live("sources", token, connection)) return;
      this.sourcesData = result;
      this.sourcesError = "";
    } catch (error) {
      if (!this.live("sources", token, connection)) return;
      this.sourcesError = this.errorText(error);
    }
    this.renderSources();
    this.renderSourceFilter();
    this.renderList();
  }

  // -- skeleton ----------------------------------------------------------------------------

  build() {
    const t = (text) => this.translate(text);
    this.builtLanguage = this._hass?.language;
    const root = this.shadowRoot;
    root.replaceChildren();
    root.append(h("style", { textContent: STYLE }));

    this.tabs = {};
    this.sections = {};
    const tablist = h("div", { role: "tablist", "aria-label": t("Contacts") });
    for (const [id, label] of [["contacts", "Contacts"], ["import", "Import"], ["sources", "Sources"]]) {
      this.tabs[id] = h("button", {
        type: "button", role: "tab", class: "tab", textContent: t(label),
        onclick: () => this.selectTab(id),
      });
      tablist.append(this.tabs[id]);
      this.sections[id] = h("section", { role: "tabpanel", hidden: true });
    }

    this.toast = h("p", { "aria-live": "polite", class: "toast" });
    root.append(
      h("main", {},
        h("h1", { textContent: t("Contacts") }),
        tablist,
        this.toast,
        this.sections.contacts, this.sections.import, this.sections.sources),
    );

    this.editDialog = h("dialog", { class: "dialog", "aria-labelledby": "edit-title" });
    this.editDialog.addEventListener("close", () => { this.draft = null; });
    this.confirmDialog = h("dialog", { class: "dialog", "aria-labelledby": "confirm-title" });
    root.append(this.editDialog, this.confirmDialog);

    this.buildContactsTab();
    this.buildImportTab();
    this.buildSourcesTab();
    this.selectTab(this.tab);
    this.renderList();
    this.renderSources();
    this.renderImport();
  }

  selectTab(id) {
    this.tab = id;
    for (const [name, button] of Object.entries(this.tabs)) {
      button.setAttribute("aria-selected", String(name === id));
      this.sections[name].hidden = name !== id;
    }
    if (id === "sources" && this._hass) this.loadSources();
  }

  say(text) { this.toast.textContent = text; }

  // -- contacts tab ----------------------------------------------------------------------

  buildContactsTab() {
    const t = (text) => this.translate(text);
    this.searchInput = h("input", {
      type: "search", role: "searchbox", "aria-label": t("Search contacts"),
      placeholder: t("Search by name, number or category"), value: this.query, autocomplete: "off",
      oninput: () => {
        this.query = this.searchInput.value.trim();
        clearTimeout(this.searchTimer);
        this.searchTimer = setTimeout(() => this.loadList(), SEARCH_DELAY);
      },
    });
    this.sourceSelect = h("select", {
      "aria-label": t("Source"), onchange: () => { this.sourceFilter = this.sourceSelect.value; this.loadList(); },
    });
    this.sharedSelect = h("select", {
      "aria-label": t("Sharing"), onchange: () => { this.sharedFilter = this.sharedSelect.value; this.loadList(); },
    },
    h("option", { value: "", textContent: t("Shared and not shared") }),
    h("option", { value: "shared", textContent: t("Shared") }),
    h("option", { value: "hidden", textContent: t("Not shared") }));
    this.sharedSelect.value = this.sharedFilter;
    this.addButton = h("button", { type: "button", textContent: t("Add contact"), onclick: () => this.openEditor(null) });
    this.deleteButton = h("button", {
      type: "button", class: "danger", textContent: t("Delete selected"), disabled: true,
      onclick: () => this.deleteSelected(),
    });
    this.espLine = h("p", { class: "muted esp-line" });
    this.listBox = h("div");
    this.sections.contacts.append(
      h("div", { class: "toolbar" },
        this.searchInput, this.sourceSelect, this.sharedSelect),
      h("div", { class: "toolbar" },
        this.addButton,
        h("a", { class: "button", href: INTEGRATION_URL, onclick: navigate, textContent: t("Add call destination") }),
        this.deleteButton),
      this.espLine,
      this.listBox,
    );
    this.renderSourceFilter();
  }

  renderSourceFilter() {
    if (!this.sourceSelect) return;
    const t = (text) => this.translate(text);
    const options = [
      ["", t("All sources")],
      [MANUAL, t("Manual")],
      [SUBENTRY, t("Integration contacts")],
      ...(this.sourcesData?.sources || []).map((source) => [source.id, source.title || source.id]),
    ];
    this.sourceSelect.replaceChildren(...options.map(([value, text]) => h("option", { value, textContent: text })));
    this.sourceSelect.value = options.some(([value]) => value === this.sourceFilter) ? this.sourceFilter : "";
  }

  sourceLabel(item) {
    if (item.source_id === MANUAL) return this.translate("Manual");
    if (item.source_id === SUBENTRY && item.kind === "native") return this.translate("Integration contacts");
    if (item.source_id === SUBENTRY && item.kind === "media") return this.translate("Media player");
    if (item.source_id === SUBENTRY) return this.translate(item.kind === "automation" ? "Automation" : "SIP device");
    const source = (this.sourcesData?.sources || []).find((entry) => entry.id === item.source_id);
    return source?.title || item.source_id;
  }

  summary(item) {
    const preferred = (item.numbers || []).find((n) => n.preferred) || (item.numbers || [])[0];
    return [preferred?.raw, item.extension && `${this.translate("Extension")} ${item.extension}`, item.sip_uris?.[0]]
      .filter(Boolean).join(" · ");
  }

  espLeftOut() { return new Set(this.sourcesData?.esp?.left_out || []); }

  renderList() {
    if (!this.listBox) return;
    const t = (text) => this.translate(text);
    const leftOut = this.espLeftOut();
    const rows = this.items.map((item) => this.renderRow(item, leftOut));
    const parts = [];
    if (this.listError) parts.push(h("p", { role: "alert", class: "error", textContent: this.listError }));
    if (!rows.length && !this.listBusy && !this.listError) parts.push(h("p", { class: "muted", textContent: t("No contacts") }));
    if (rows.length) {
      parts.push(h("p", { class: "muted", textContent: this.fmt("{shown} of {total} contacts", { shown: this.items.length, total: this.total }) }));
      parts.push(h("ul", { class: "list" }, rows));
    }
    if (this.items.length < this.total) {
      parts.push(h("button", {
        type: "button", textContent: t("Load more"), disabled: this.listBusy, onclick: () => this.loadList({ append: true }),
      }));
    }
    if (this.listBusy && !rows.length) parts.push(h("p", { class: "muted", textContent: t("Loading...") }));
    this.listBox.replaceChildren(...parts);
    this.deleteButton.disabled = this.selected.size === 0;
    const esp = this.sourcesData?.esp;
    this.espLine.textContent = esp ? this.espSummary(esp) : "";
  }

  espSummary(esp) {
    const shown = Math.min(esp.budget, esp.shared);
    const count = esp.shared
      ? this.fmt("ESP phones have room for {shown} of {total} shared address book contacts.", { shown, total: esp.shared })
      : this.translate("No address book contacts are shared with ESP phones.");
    return count + " " + this.translate("Only manual, imported and synced contacts count here. Internal destinations are separate.");
  }

  renderRow(item, leftOut) {
    const t = (text) => this.translate(text);
    const manual = item.source_id === MANUAL;
    const subentry = item.source_id === SUBENTRY;
    const badges = subentry ? [] : [h("span", { class: "badge", textContent: this.sourceLabel(item) })];
    if (subentry) badges.push(h("span", { class: "badge kind", textContent: this.sourceLabel(item) }));
    badges.push(h("span", { class: item.shared ? "badge ok" : "badge", textContent: t(item.shared ? "Shared" : "Not shared") }));
    if (!item.enabled) badges.push(h("span", { class: "badge", textContent: t("Disabled") }));
    if (item.duplicate_of) badges.push(h("span", { class: "badge warn", textContent: t("Duplicate") }));
    if (item.shared && !subentry && leftOut.has(item.id)) badges.push(h("span", { class: "badge warn", textContent: t("Not on ESP handsets") }));
    const name = item.display_name || item.name || item.id;
    const actions = [];
    if (manual) {
      actions.push(h("button", {
        type: "button", textContent: t("Edit"), "aria-label": this.fmt("Edit {name}", { name }),
        onclick: () => this.openEditor(item),
      }));
    }
    if (subentry) {
      actions.push(h("a", {
        class: "button", href: INTEGRATION_URL, onclick: navigate, textContent: t("Edit"),
        "aria-label": this.fmt("Edit {name}", { name }),
      }));
    } else {
      actions.push(this.shareSelect(item, name));
    }
    const photo = item.photo_url ? h("img", { class: "avatar", src: item.photo_url, alt: "", loading: "lazy" }) : "";
    return h("li", { class: "row", "data-id": item.id },
      manual
        ? h("input", {
          type: "checkbox", checked: this.selected.has(item.id), "aria-label": this.fmt("Select {name}", { name }),
          onchange: (event) => {
            if (event.target.checked) this.selected.add(item.id); else this.selected.delete(item.id);
            this.deleteButton.disabled = this.selected.size === 0;
          },
        })
        : h("span", { class: "spacer" }),
      photo,
      h("div", { class: "main" },
        h("strong", { textContent: name }),
        h("span", { class: "muted", textContent: this.summary(item) }),
        h("div", { class: "badges" }, badges)),
      h("div", { class: "actions" }, actions));
  }

  shareSelect(item, name) {
    const t = (text) => this.translate(text);
    const select = h("select", { "aria-label": this.fmt("Share override for {name}", { name }), title: name },
      h("option", { value: "inherit", textContent: t("Inherit") }),
      h("option", { value: "share", textContent: t("Share") }),
      h("option", { value: "hide", textContent: t("Hide") }));
    select.value = item.share_override;
    select.onchange = async () => {
      const value = select.value;
      try {
        await this.call("set_share", { contact_id: item.id, value });
        item.share_override = value;
        this.loadList({ keep: true });
        this.loadSources();
      } catch (error) {
        select.value = item.share_override;
        this.say(this.errorText(error));
      }
    };
    return select;
  }

  async deleteSelected() {
    const ids = [...this.selected];
    if (!ids.length) return;
    const ok = await this.confirm(
      this.fmt("Delete {count} selected contacts?", { count: ids.length }), this.translate("Delete"), true,
    );
    if (!ok) return;
    try {
      const result = await this.call("delete", { ids });
      this.selected.clear();
      this.say(this.fmt("Deleted {count} contacts.", { count: result.removed }));
      this.loadList({ keep: true });
      this.loadSources();
    } catch (error) {
      this.say(this.errorText(error));
    }
  }

  confirm(message, label, danger = false) {
    const t = (text) => this.translate(text);
    return new Promise((resolve) => {
      const dialog = this.confirmDialog;
      let answer = false;
      dialog.onclose = () => { dialog.onclose = null; resolve(answer); };
      dialog.replaceChildren(
        h("h2", { id: "confirm-title", textContent: t("Please confirm") }),
        h("p", { textContent: message }),
        h("div", { class: "buttons" },
          h("button", { type: "button", textContent: t("Cancel"), onclick: () => dialog.close() }),
          h("button", { type: "button", class: danger ? "danger" : "primary", textContent: label, onclick: () => { answer = true; dialog.close(); } })),
      );
      dialog.showModal();
    });
  }

  // -- edit dialog ---------------------------------------------------------------------------

  openEditor(item) {
    this.draft = item
      ? {
        id: item.id, name: item.name, organization: item.organization || "",
        numbers: (item.numbers || []).map((n) => ({ raw: n.raw, label: n.label || "other", preferred: Boolean(n.preferred) })),
        extension: item.extension || "", sip_uris: [...(item.sip_uris || [])],
        categories: [...(item.categories || [])], enabled: item.enabled !== false,
        share_override: item.share_override || "inherit",
      }
      : {
        id: "", name: "", organization: "", numbers: [{ raw: "", label: "cell", preferred: true }],
        extension: "", sip_uris: [], categories: [], enabled: true, share_override: "inherit",
      };
    // A photo change is sent with set_photo only when the contact is saved.
    this.draft.person = item?.person || "";
    this.draft.previousPerson = this.draft.person;
    this.draft.selectedPersonId = this._hass?.states?.[this.draft.person]?.attributes?.id;
    this.draft.photo = { url: item?.photo_url || "", uploaded: Boolean(item?.photo),
      image: null, zoom: 1, x: 0, y: 0, remove: false, error: "" };
    if (!this.draft.numbers.length) this.draft.numbers.push({ raw: "", label: "cell", preferred: true });
    const draft = this.draft;
    this.editDialog.onclose = () => draft.photo.image?.close();
    this.renderEditor("");
    this.editDialog.showModal();
  }

  async pickPhoto(file) {
    const photo = this.draft?.photo;
    if (!photo || !file) return;
    let image;
    try {
      image = await readImage(file);
    } catch {
      photo.error = this.translate("The file could not be read as an image.");
      this.renderEditor("");
      return;
    }
    photo.image?.close();
    Object.assign(photo, { image, zoom: 1, x: 0, y: 0, remove: false, error: "" });
    this.renderEditor("");
  }

  photoField() {
    const t = (text) => this.translate(text);
    const photo = this.draft.photo;
    const parts = [];
    if (photo.image) {
      const canvas = h("canvas", { class: "photo", role: "img", "aria-label": t("Photo preview"), width: PREVIEW_SIDE, height: PREVIEW_SIDE });
      const draw = () => canvas.getContext("2d").drawImage(
        cropSquare(photo.image, { zoom: photo.zoom, offsetX: photo.x, offsetY: photo.y }), 0, 0, PREVIEW_SIDE, PREVIEW_SIDE);
      const slider = (label, key, min, max) => {
        const input = h("input", {
          type: "range", min, max, step: 0.01, value: photo[key], "aria-label": t(label),
          oninput: () => { photo[key] = Number(input.value); draw(); },
        });
        return h("label", { class: "field" }, h("span", { textContent: t(label) }), input);
      };
      draw();
      parts.push(canvas, slider("Zoom", "zoom", 1, 4), slider("Horizontal position", "x", -1, 1),
        slider("Vertical position", "y", -1, 1));
    } else if (photo.url) {
      parts.push(h("img", { class: "photo", src: photo.url, alt: t("Photo preview") }));
    }
    const input = h("input", {
      type: "file", accept: "image/*", "aria-label": t("Choose photo"),
      onchange: () => this.pickPhoto(input.files?.[0]),
    });
    parts.push(input);
    if (photo.image || (photo.url && photo.uploaded)) {
      parts.push(h("button", {
        type: "button", textContent: t("Remove photo"),
        onclick: () => {
          photo.image?.close();
          Object.assign(photo, { image: null, url: "", remove: photo.uploaded, error: "" });
          this.renderEditor("");
        },
      }));
    }
    const states = this._hass?.states || {};
    const ids = Object.keys(states).filter((key) => key.startsWith("person.")).sort();
    if (this.draft.person && !ids.includes(this.draft.person)) ids.push(this.draft.person);
    const person = h("select", { onchange: () => {
      this.draft.person = person.value;
      this.draft.selectedPersonId = states[person.value]?.attributes?.id;
    } },
      h("option", { value: "", textContent: t("No person linked") }),
      ids.map((id) => {
        const label = states[id]?.attributes?.friendly_name;
        return h("option", { value: id, textContent: label ? `${label} (${id})` : id });
      }));
    person.value = this.draft.person;
    parts.push(h("label", { class: "field" }, h("span", { textContent: t("Photo from person") }), person));
    if (photo.error) parts.push(h("p", { role: "alert", class: "error", textContent: photo.error }));
    return h("fieldset", { class: "photo-field" }, h("legend", { textContent: t("Photo") }), parts);
  }

  renderEditor(error) {
    const t = (text) => this.translate(text);
    const draft = this.draft;
    if (!draft) return;
    const field = (label, control) => h("label", { class: "field" }, h("span", { textContent: label }), control);
    const name = h("input", { type: "text", value: draft.name, oninput: () => { draft.name = name.value; } });
    const organization = h("input", { type: "text", value: draft.organization, oninput: () => { draft.organization = organization.value; } });
    const extension = h("input", { type: "text", value: draft.extension, dir: "ltr", oninput: () => { draft.extension = extension.value; } });
    const sip = h("input", {
      type: "text", dir: "ltr", value: draft.sip_uris[0] || "", placeholder: "sip:name@example.com",
      oninput: () => { draft.sip_uris = [sip.value, ...draft.sip_uris.slice(1)]; },
    });
    const categories = h("input", {
      type: "text", value: draft.categories.join(", "),
      oninput: () => { draft.categories = categories.value.split(",").map((c) => c.trim()).filter(Boolean); },
    });
    const enabled = h("input", { type: "checkbox", checked: draft.enabled, onchange: () => { draft.enabled = enabled.checked; } });
    const share = h("select", { onchange: () => { draft.share_override = share.value; } },
      OVERRIDES.map((value) => h("option", { value, textContent: t({ inherit: "Inherit", share: "Share", hide: "Hide" }[value]) })));
    share.value = draft.share_override;

    const numbers = draft.numbers.map((entry, index) => {
      const labels = LABELS.includes(entry.label) ? LABELS : [...LABELS, entry.label];
      const raw = h("input", {
        type: "text", dir: "ltr", value: entry.raw, "aria-label": t("Number"), autocomplete: "off",
        oninput: () => { entry.raw = raw.value; },
      });
      const label = h("select", {
        "aria-label": t("Label"), onchange: () => { entry.label = label.value; },
      }, labels.map((value) => h("option", { value, textContent: LABELS.includes(value) ? t(LABEL_TEXT[value]) : value })));
      label.value = entry.label;
      const preferred = h("input", {
        type: "radio", name: "preferred", checked: entry.preferred, "aria-label": t("Preferred"),
        onchange: () => { draft.numbers.forEach((other, i) => { other.preferred = i === index; }); },
      });
      const remove = h("button", {
        type: "button", textContent: t("Remove"), "aria-label": t("Remove number"),
        onclick: () => {
          draft.numbers.splice(index, 1);
          if (draft.numbers.length && !draft.numbers.some((n) => n.preferred)) draft.numbers[0].preferred = true;
          this.renderEditor("");
        },
      });
      return h("div", { class: "number-row" }, raw, label, preferred, remove);
    });

    const errorBox = error ? h("p", { role: "alert", class: "error", textContent: error }) : "";
    this.editDialog.replaceChildren(
      h("h2", { id: "edit-title", textContent: t(draft.id ? "Edit contact" : "Add contact") }),
      this.photoField(),
      field(t("Name"), name),
      field(t("Organization"), organization),
      h("fieldset", {}, h("legend", { textContent: t("Numbers") }), numbers,
        h("button", {
          type: "button", textContent: t("Add number"),
          onclick: () => { draft.numbers.push({ raw: "", label: "cell", preferred: !draft.numbers.length }); this.renderEditor(""); },
        })),
      field(t("Extension"), extension),
      field(t("SIP URI"), sip),
      field(t("Categories (comma separated)"), categories),
      h("label", { class: "field inline" }, enabled, h("span", { textContent: t("Enabled") })),
      field(t("Share override"), share),
      errorBox,
      h("div", { class: "buttons" },
        h("button", { type: "button", textContent: t("Cancel"), onclick: () => this.editDialog.close() }),
        h("button", { type: "button", class: "primary", textContent: t("Save"), onclick: () => this.saveDraft() })),
    );
  }

  async saveDraft() {
    const draft = this.draft;
    if (!draft) return;
    const contact = {
      name: draft.name.trim(),
      person: draft.person,
      organization: draft.organization.trim(),
      numbers: draft.numbers
        .filter((n) => n.raw.trim())
        .map((n) => ({ raw: n.raw.trim(), label: n.label, preferred: n.preferred })),
      extension: draft.extension.trim(),
      sip_uris: draft.sip_uris.map((uri) => uri.trim()).filter(Boolean),
      categories: draft.categories,
      enabled: draft.enabled,
      share_override: draft.share_override,
    };
    if (draft.id) contact.id = draft.id;
    let saved;
    try {
      saved = (await this.call("save", { contact,
        ...(draft.id ? { previous_person: draft.previousPerson } : {}),
        ...(draft.selectedPersonId ? { selected_person_id: draft.selectedPersonId } : {}),
      }))?.contact;
    } catch (error) {
      if (error?.code === "contact_changed") this.loadList({ keep: true });
      this.renderEditor(this.errorText(error));
      return;
    }
    // A retry after a failed photo upload updates this contact, never adds another.
    draft.id = saved?.id || draft.id;
    draft.previousPerson = contact.person;
    const photo = draft.photo;
    if (photo.image || photo.remove) {
      const data = photo.image
        ? jpegBase64(cropSquare(photo.image, { zoom: photo.zoom, offsetX: photo.x, offsetY: photo.y }))
        : null;
      try {
        await this.call("set_photo", { contact_id: draft.id, data });
      } catch (error) {
        this.renderEditor(`${this.translate("The contact was saved, but the photo was not.")} ${this.errorText(error)}`);
        this.loadList({ keep: true });
        return;
      }
    }
    this.editDialog.close();
    this.say(this.translate("Contact saved."));
    this.loadList({ keep: true });
    this.loadSources();
  }

  // -- import tab -------------------------------------------------------------------------------

  buildImportTab() {
    const t = (text) => this.translate(text);
    this.fileInput = h("input", { type: "file", accept: ".vcf,.csv,text/vcard,text/csv", onchange: () => this.pickFile() });
    this.modeRadios = [];
    const mode = (value, label, hint) => h("label", { class: "choice" },
      (() => {
        const radio = h("input", {
          type: "radio", name: "import-mode", value, checked: this.imp.mode === value,
          disabled: this.imp.busy, onchange: () => this.setMode(value),
        });
        this.modeRadios.push(radio);
        return radio;
      })(),
      h("span", {}, h("strong", { textContent: t(label) }), " ", h("span", { class: "muted", textContent: t(hint) })));
    this.importBox = h("div");
    this.sections.import.append(
      h("p", { class: "muted", textContent: t("Choose a .vcf or .csv file. Embedded photos are made smaller; logos, sounds and keys are removed before upload.") }),
      h("label", { class: "field" }, h("span", { textContent: t("Contact file") }), this.fileInput),
      h("fieldset", {}, h("legend", { textContent: t("Import mode") }),
        mode("merge", "Merge", "Update contacts that match by UID, else by name plus number, and add the rest."),
        mode("replace", "Replace manual contacts", "Only contacts added or imported in this panel are replaced.")),
      this.importBox,
    );
  }

  async pickFile() {
    const file = this.fileInput.files?.[0];
    this.imp.preview = null;
    this.imp.result = null;
    this.imp.error = "";
    this.imp.notice = "";
    this.imp.content = "";
    const pick = this.pickToken = (this.pickToken || 0) + 1;
    if (!file) { this.renderImport(); return; }
    const format = /\.csv$/i.test(file.name) ? "csv" : "vcf";
    let content;
    try {
      content = await file.text();
    } catch {
      this.imp.error = this.translate("The file could not be read.");
      this.renderImport();
      return;
    }
    if (format === "vcf") {
      const plain = stripVcardMedia(content);
      this.imp.busy = true;
      this.renderImport();
      const shrunk = await shrinkVcardPhotos(content);
      this.imp.busy = false;
      if (pick !== this.pickToken) return;
      content = utf8Size(shrunk) <= MAX_IMPORT_BYTES ? shrunk : plain;
      if (content !== shrunk) this.imp.notice = this.translate("Photos are left out: with them the file is larger than 3 MiB.");
    }
    if (utf8Size(content) > MAX_IMPORT_BYTES) {
      this.imp.error = this.translate("The file is larger than 3 MiB, even without embedded photos. Split it into smaller files.");
      this.fileInput.value = "";
      this.renderImport();
      return;
    }
    Object.assign(this.imp, { format, content, name: file.name });
    this.runPreview();
  }

  setMode(mode) {
    if (this.imp.busy) return;
    this.imp.mode = mode;
    if (this.imp.content) this.runPreview();
  }

  async runPreview() {
    const token = this.begin("preview");
    const connection = this.connection;
    const { format, content, mode } = this.imp;
    this.imp.busy = true;
    this.imp.error = "";
    this.renderImport();
    try {
      const preview = await this.call("import_preview", { format, content, mode });
      if (!this.live("preview", token, connection)) return;
      this.imp.preview = preview;
    } catch (error) {
      if (!this.live("preview", token, connection)) return;
      this.imp.preview = null;
      this.imp.error = this.errorText(error);
    }
    this.imp.busy = false;
    this.renderImport();
  }

  conflictIds() {
    return new Set((this.imp.preview?.conflicts || []).map((conflict) => conflict.incoming));
  }

  renderImport() {
    if (!this.importBox) return;
    const t = (text) => this.translate(text);
    const { preview, error, busy, result, notice } = this.imp;
    for (const radio of this.modeRadios || []) {
      radio.disabled = busy;
      radio.checked = radio.value === this.imp.mode;
    }
    const parts = [];
    if (error) parts.push(h("p", { role: "alert", class: "error", textContent: error }));
    if (notice && !error) parts.push(h("p", { role: "status", class: "notice", textContent: notice }));
    if (busy) parts.push(h("p", { class: "muted", textContent: t("Loading...") }));
    if (preview) parts.push(...this.renderPreview(preview));
    if (result) parts.push(this.renderResult(result));
    this.importBox.replaceChildren(...parts);
  }

  renderPreview(preview) {
    const t = (text) => this.translate(text);
    const conflicting = this.conflictIds();
    const duplicates = new Set((preview.duplicates || []).map((entry) => entry.incoming?.id));
    const parts = [h("p", {
      textContent: this.fmt("{count} contacts found: {duplicates} match existing contacts, {conflicts} conflict with existing routes, {errors} errors.", {
        count: preview.contacts.length, duplicates: duplicates.size, conflicts: conflicting.size, errors: (preview.errors || []).length,
      }),
    })];
    if ((preview.conflicts || []).length) {
      parts.push(h("div", { class: "notice" },
        h("strong", { textContent: t("Conflicts with existing routes") }),
        h("ul", {}, preview.conflicts.map((conflict) => h("li", {
          textContent: this.fmt("{name}: {field} is already used by {owner}", {
            name: conflict.name || conflict.incoming, field: conflict.field, owner: conflict.with || t("an existing route"),
          }),
        })))));
    }
    if ((preview.errors || []).length) {
      parts.push(h("div", { class: "notice" },
        h("strong", { textContent: t("Problems in the file") }),
        h("ul", {}, preview.errors.map((text) => h("li", { textContent: text })))));
    }
    if (preview.contacts.length) {
      const shown = preview.contacts.slice(0, PREVIEW_ROWS);
      parts.push(h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ["Name", "Numbers", "Status"].map((text) => h("th", { scope: "col", textContent: t(text) })))),
        h("tbody", {}, shown.map((contact) => {
          const status = conflicting.has(contact.id) ? "Conflict" : duplicates.has(contact.id) ? "Duplicate" : "New";
          return h("tr", {},
            h("td", { textContent: contact.name || contact.organization || contact.id }),
            h("td", { dir: "ltr", textContent: (contact.numbers || []).map((n) => n.raw).join(", ") }),
            h("td", {}, h("span", { class: status === "New" ? "badge ok" : "badge warn", textContent: t(status) })));
        })))));
      if (preview.contacts.length > shown.length) {
        parts.push(h("p", { class: "muted", textContent: this.fmt("Showing the first {shown} of {total} contacts.", { shown: shown.length, total: preview.contacts.length }) }));
      }
    }
    const importable = preview.contacts.length - conflicting.size;
    const label = conflicting.size
      ? this.fmt("Import without {count} conflicting contacts", { count: conflicting.size })
      : t("Import");
    parts.push(h("button", {
      type: "button", class: "primary", textContent: label, disabled: this.imp.busy || importable <= 0,
      onclick: () => this.commitImport(),
    }));
    return parts;
  }

  renderResult(result) {
    const parts = [h("p", { textContent: this.fmt("Added {added}, updated {updated}, removed {removed}.", result) })];
    if ((result.skipped || []).length) {
      parts.push(h("p", {
        textContent: `${this.fmt("Skipped {count} conflicting contacts:", { count: result.skipped.length })} ${result.skipped.join(", ")}`,
      }));
    }
    return h("div", { role: "status" }, parts);
  }

  async commitImport() {
    const imp = this.imp;
    if (!imp.preview || imp.busy) return;
    const t = (text) => this.translate(text);
    imp.busy = true;
    this.renderImport();
    const release = () => { imp.busy = false; this.renderImport(); };
    if (imp.mode === "replace") {
      let existing;
      try {
        existing = (await this.call("list", { source_id: MANUAL, offset: 0, limit: 1 })).total;
      } catch (error) {
        imp.error = this.errorText(error);
        release();
        return;
      }
      const ok = await this.confirm(
        this.fmt("Replace mode removes {count} existing manual contacts and imports the contacts in this file. Continue?", { count: existing }),
        t("Replace"), true,
      );
      if (!ok) { release(); return; }
    }
    const payload = { contacts: imp.preview.contacts, mode: imp.mode };
    if (this.conflictIds().size) payload.skip_conflicts = true;
    try {
      const result = await this.call("import_commit", payload);
      // An in-flight preview of the file just imported must not come back.
      this.begin("preview");
      Object.assign(imp, { preview: null, content: "", name: "", error: "", result });
      this.fileInput.value = "";
      this.loadList({ keep: true });
      this.loadSources();
    } catch (error) {
      imp.error = this.errorText(error);
      imp.busy = false;
      // A conflict that appeared after the preview: show the current ones.
      this.renderImport();
      if (error?.code === "namespace_conflict") this.runPreview();
      return;
    }
    release();
  }

  // -- sources tab -------------------------------------------------------------------------------

  buildSourcesTab() {
    const t = (text) => this.translate(text);
    this.espBox = h("div", { class: "notice" });
    this.sourcesBox = h("div");
    this.homeRegion = h("input", { type: "text", dir: "ltr", maxlength: "8", autocomplete: "off", oninput: () => { this.settingsDirty = true; } });
    this.photoFolder = h("input", { type: "text", dir: "ltr", maxlength: "64", autocomplete: "off",
      oninput: () => { this.settingsDirty = true; } });
    this.espReserve = h("input", {
      type: "number", min: "0", max: String(ESP_RESERVE_MAX), step: "1", oninput: () => { this.settingsDirty = true; },
    });
    this.settingsNote = h("p", { class: "muted", "aria-live": "polite" });
    this.sections.sources.append(
      this.espBox,
      h("div", { class: "toolbar" },
        h("a", { class: "button", href: INTEGRATION_URL, onclick: navigate, textContent: t("Add address book") })),
      this.sourcesBox,
      h("form", {
        class: "settings",
        onsubmit: (event) => { event.preventDefault(); this.saveSettings(); },
      },
      h("h2", { textContent: t("Settings") }),
      h("label", { class: "field" }, h("span", { textContent: t("Home region") }), this.homeRegion),
      h("label", { class: "field" }, h("span", { textContent: t("Local photo folder") }), this.photoFolder),
      h("p", { class: "muted", textContent: t("Optional folder under config/voip_stack for address book contacts and SIP accounts. Use a number or a unique name as the filename.") }),
      h("label", { class: "field" }, h("span", { textContent: t("ESP static contact reserve") }), this.espReserve),
      h("p", { class: "muted", textContent: this.fmt("Contacts kept free for static ESP contacts, from 0 to {max}.", { max: ESP_RESERVE_MAX }) }),
      h("button", { type: "submit", class: "primary", textContent: t("Save settings") }),
      this.settingsNote),
    );
  }

  renderSources() {
    if (!this.sourcesBox) return;
    const t = (text) => this.translate(text);
    const data = this.sourcesData;
    if (!data) {
      this.espBox.replaceChildren(this.sourcesError ? h("p", { role: "alert", class: "error", textContent: this.sourcesError }) : "");
      this.sourcesBox.replaceChildren(h("p", { class: "muted", textContent: this.sourcesError ? "" : t("Loading...") }));
      return;
    }
    const esp = data.esp || {};
    const warnings = (data.warnings || []).map((code) => h("p", { class: "warn", textContent: t(WARNINGS[code] || code) }));
    this.espBox.replaceChildren(
      h("p", { textContent: this.espSummary(esp) }),
      h("p", { class: "muted", textContent: this.fmt("{count} address book contacts are shared with desk phones.", { count: data.shared_count }) }),
      ...(esp.left_out?.length ? [h("p", { class: "muted", textContent: this.fmt("{count} shared address book contacts exceed the ESP limit.", { count: esp.left_out.length }) })] : []),
      ...warnings,
    );
    const sources = data.sources;
    this.sourcesBox.replaceChildren(
      sources.length ? h("ul", { class: "list" }, sources.map((source, index) => this.renderSource(source, index, sources))) : h("p", { class: "muted", textContent: t("No address books") }),
    );
    if (!this.settingsDirty) {
      this.homeRegion.value = data.settings?.home_region ?? "";
      this.photoFolder.value = data.settings?.photo_folder ?? "";
      this.espReserve.value = data.settings?.esp_reserve ?? "";
    }
  }

  renderSource(source, index, sources) {
    const t = (text) => this.translate(text);
    const status = source.status || {};
    const state = !source.enabled ? "disabled" : status.state;
    const syncing = this.syncing.has(source.id) || state === "syncing";
    const detail = [
      source.host,
      ...(source.collections?.length ? [source.collections.join(", ")] : []),
      this.fmt("{count} contacts", { count: status.count ?? 0 }),
      status.last_success ? this.fmt("Last sync {time}", { time: this.when(status.last_success) }) : t("Never synced"),
    ].filter(Boolean).join(" · ");
    return h("li", { class: "row", "data-id": source.id },
      h("div", { class: "main" },
        h("strong", { textContent: source.title || source.id }),
        h("span", { class: "muted", textContent: detail }),
        h("div", { class: "badges" },
          h("span", { class: state === "error" ? "badge warn" : "badge", textContent: t(STATES[state] || state || "Idle") }),
          h("span", { class: "badge", textContent: t(SHARING[source.share_mode] || source.share_mode) })),
        status.last_error ? h("span", { class: "error", textContent: status.last_error }) : ""),
      h("div", { class: "actions" },
        h("button", {
          type: "button", textContent: t("Sync now"), disabled: syncing || !source.enabled,
          onclick: () => this.syncNow(source.id),
        }),
        h("a", { class: "button", href: INTEGRATION_URL, onclick: navigate, textContent: t("Edit"), "aria-label": this.fmt("Edit {name}", { name: source.title || source.id }) }),
        h("a", {
          class: "button", href: INTEGRATION_URL, onclick: navigate,
          textContent: t(source.enabled ? "Disable" : "Enable"),
          "aria-label": this.fmt(source.enabled ? "Disable {name}" : "Enable {name}", { name: source.title || source.id }),
        }),
        h("button", {
          type: "button", textContent: "↑", "aria-label": t("Move up"), disabled: this.busyOrder || index === 0,
          onclick: () => this.move(sources, index, -1),
        }),
        h("button", {
          type: "button", textContent: "↓", "aria-label": t("Move down"), disabled: this.busyOrder || index === sources.length - 1,
          onclick: () => this.move(sources, index, 1),
        })));
  }

  when(stamp) {
    const date = new Date(stamp);
    return Number.isNaN(date.getTime()) ? String(stamp) : date.toLocaleString(this._hass?.language);
  }

  async syncNow(id) {
    this.syncing.add(id);
    this.renderSources();
    const connection = this.connection;
    try {
      const { status } = await this.call("sync_now", { source_id: id });
      const source = this.sourcesData?.sources.find((entry) => entry.id === id);
      if (source && connection === this.connection) source.status = status;
    } catch (error) {
      this.say(this.errorText(error));
    }
    this.syncing.delete(id);
    if (connection !== this.connection) return;
    this.renderSources();
    this.loadList({ keep: true });
    this.loadSources();
  }

  async move(sources, index, delta) {
    const order = sources.map((source) => source.id);
    const [moved] = order.splice(index, 1);
    order.splice(index + delta, 0, moved);
    this.busyOrder = true;
    this.renderSources();
    const connection = this.connection;
    try {
      await this.call("reorder_sources", { source_ids: order });
    } catch (error) {
      this.say(this.errorText(error));
    }
    this.busyOrder = false;
    if (connection !== this.connection) return;
    await this.loadSources();
    this.loadList({ keep: true });
  }

  async saveSettings() {
    const reserve = Number.parseInt(this.espReserve.value, 10);
    if (!Number.isInteger(reserve) || reserve < 0 || reserve > ESP_RESERVE_MAX) {
      this.settingsNote.textContent = this.fmt("Enter a reserve from 0 to {max}.", { max: ESP_RESERVE_MAX });
      return;
    }
    try {
      const { settings } = await this.call("settings", { home_region: this.homeRegion.value.trim(),
        esp_reserve: reserve, photo_folder: this.photoFolder.value.trim() });
      this.settingsDirty = false;
      this.settingsNote.textContent = this.translate("Settings saved.");
      this.sourcesData = { ...this.sourcesData, settings };
      this.loadSources();
      this.loadList({ keep: true });
    } catch (error) {
      this.settingsNote.textContent = this.errorText(error);
    }
  }
}

const LABEL_TEXT = { cell: "Mobile", home: "Home", work: "Work", fax: "Fax", other: "Other" };
const STATES = { idle: "Idle", syncing: "Syncing", error: "Error", disabled: "Disabled" };
const SHARING = {
  all: "Shared with phones",
  caller_id_only: "Caller ID only",
  categories: "Shared by category",
};
const WARNINGS = {
  desk_phone_result_limit: "More than 256 address book contacts are shared. Some desk phones show only the first 256 results.",
  esp_budget_exhausted: "Internal destinations already fill the ESP phone directory. No address book contacts fit.",
};

const STYLE = `
  :host { display:block; padding:24px; color:var(--primary-text-color) }
  main { max-width:64rem; margin:auto }
  h1 { margin:0 0 16px }
  h2 { margin:16px 0 8px }
  input, select { box-sizing:border-box; padding:10px; font:inherit; color:inherit; background:var(--card-background-color, transparent); border:1px solid var(--divider-color, #888); border-radius:6px }
  input[type=checkbox], input[type=radio] { width:20px; height:20px; padding:0; margin:0 }
  button, a.button { display:inline-flex; align-items:center; box-sizing:border-box; min-height:44px; padding:0 16px; font:inherit; cursor:pointer; color:inherit; text-decoration:none; background:var(--card-background-color, transparent); border:1px solid var(--divider-color, #888); border-radius:6px }
  button:disabled { opacity:.5; cursor:default }
  button.primary { background:var(--primary-color); color:var(--text-primary-color, #fff); border-color:var(--primary-color) }
  button.danger { color:var(--error-color, #b00020) }
  [role=tablist] { display:flex; gap:8px; margin-bottom:16px; border-bottom:1px solid var(--divider-color, #888) }
  .tab { border:0; border-bottom:3px solid transparent; border-radius:0; background:none }
  .tab[aria-selected=true] { border-bottom-color:var(--primary-color); font-weight:600 }
  .toolbar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:8px 0 }
  .toolbar input[type=search] { flex:1 1 16rem }
  .list { list-style:none; margin:8px 0; padding:0 }
  .row { display:flex; gap:12px; align-items:center; padding:10px 0; border-bottom:1px solid var(--divider-color, #888) }
  .avatar { width:40px; height:40px; border-radius:50%; object-fit:cover; flex:none }
  .photo { width:160px; height:160px; border-radius:8px; object-fit:cover; display:block }
  .photo-field { display:flex; flex-direction:column; gap:6px; align-items:flex-start }
  .row .main { flex:1; display:flex; flex-direction:column; gap:4px; min-width:0; overflow-wrap:anywhere }
  .row .actions { display:flex; flex-wrap:wrap; gap:8px; align-items:center }
  .spacer { display:inline-block; width:20px; flex:none }
  .badges { display:flex; flex-wrap:wrap; gap:6px }
  .badge { padding:2px 8px; font-size:.85em; border:1px solid var(--divider-color, #888); border-radius:12px }
  .badge.ok { border-color:var(--success-color, #2e7d32); color:var(--success-color, #2e7d32) }
  .badge.warn { border-color:var(--warning-color, #ed6c02); color:var(--warning-color, #ed6c02) }
  .muted { color:var(--secondary-text-color) }
  .error { color:var(--error-color, #b00020) }
  .warn { color:var(--warning-color, #ed6c02) }
  .notice { margin:8px 0; padding:8px 12px; border:1px solid var(--divider-color, #888); border-radius:6px }
  .toast { min-height:1.4em; margin:0 0 8px }
  .field { display:flex; flex-direction:column; gap:4px; margin:8px 0 }
  .field.inline { flex-direction:row; align-items:center; gap:8px }
  .choice { display:flex; gap:8px; align-items:flex-start; margin:6px 0 }
  fieldset { border:1px solid var(--divider-color, #888); border-radius:6px; margin:8px 0 }
  .number-row { display:flex; gap:8px; align-items:center; margin:6px 0 }
  .number-row input[type=text] { flex:1; min-width:0 }
  .table-wrap { overflow-x:auto; margin:8px 0 }
  table { width:100%; border-collapse:collapse }
  th, td { padding:6px 8px; text-align:start; border-bottom:1px solid var(--divider-color, #888) }
  .dialog { max-width:34rem; width:calc(100% - 32px); color:var(--primary-text-color); background:var(--card-background-color, Canvas); border:1px solid var(--divider-color, #888); border-radius:8px }
  .buttons { display:flex; justify-content:flex-end; gap:8px; margin-top:16px }
  .settings { margin-top:24px }
`;

if (!customElements.get("voip-stack-contacts")) {
  customElements.define("voip-stack-contacts", ContactsPanel);
}
