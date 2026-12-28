// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

const VERSION = new URL(import.meta.url).searchParams.get("v") || "dev";
const { voipStackTranslate, voipStackLanguage } = await import(`./voip-stack-i18n.js?v=${encodeURIComponent(VERSION)}`);

// Administrator view of the phone directory and its address books.
// Every number, name and error text that comes from the backend is rendered as
// text, never as markup.
const COMMAND = "voip_stack/contacts/";
const MANUAL = "manual";
const SUBENTRY = "subentry";
const DIRECTORY = "directory";
const MAILBOX_ERRORS = {
  contact_changed: "This contact has changed. Reopen it.",
  invalid_email: "Enter a valid email address.",
  smtp_unavailable: "The SMTP sender is unavailable. Check SMTP in Home Assistant.",
  voicemail_transcription_unavailable: "Set up speech recognition and a language in VoIP Stack before enabling transcription.",
  voicemail_delete_confirmation: "Disabling the mailbox permanently deletes its messages and settings.",
  voicemail_unavailable: "Check voicemail settings in VoIP Stack and try again.",
};
const AUDIENCE = {
  share: "Everyone",
  hide: "Nobody",
  selected: "Selected extensions only",
  inherit: "Use address book settings",
};

// A configuration reload renews the directory revision. Compare the full
// saved contact before accepting a new token for an open editor.
function contactBaseline(item) {
  return item && JSON.stringify({...item, revision: undefined});
}

function visibilityDraft(item, synced = false) {
  const destination = item?.directory_visibility;
  const ids = [...(item?.visible_to || [])];
  let mode = "share";
  if (ids.length) mode = "selected";
  else if (destination) mode = destination === "hidden" ? "hide" : "share";
  else if (item?.share_override === "hide") mode = "hide";
  else if (synced && item?.share_override !== "share") mode = "inherit";
  return {mode, ids, synced, destination, quick: destination ? destination === "quick" : item?.quick_dial !== false};
}

// Keep the mode explicit even when the last chip is removed. An empty
// selection must never be serialized as unrestricted visibility.
function missingAudience(state) {
  return state.mode === "selected" && !state.ids.length;
}

function visibleTo(state) {
  return state.mode === "selected" ? state.ids : [];
}
function selectionKey(item) {
  return JSON.stringify([item.source_id, item.subentry_id || item.id]);
}
const CONTACT_TYPES = {
  address_book: "Address book contact",
  sip_account: "SIP account",
  native: "Call destination",
  sip_device: "SIP device",
  automation: "Automation",
  media: "Media player",
  ring_group: "Ring group",
  conference: "Conference group",
  paging: "Paging group",
  queue: "Call queue",
  assist: "Assist",
  service: "Service",
  group: "Group",
};
const TYPE_ICONS = {
  address_book: "account", sip_account: "account-voice", native: "phone", sip_device: "phone-classic",
  automation: "robot", media: "speaker", ring_group: "phone-ring", conference: "account-group",
  paging: "bullhorn", queue: "account-clock", assist: "assistant", service: "cog", group: "account-multiple",
};
function icon(name) {
  return h("ha-icon", {icon: "mdi:" + name, "aria-hidden": "true"});
}
const CATEGORY_LABELS = {
  all: "All", phonebook: "Phonebook", extensions: "Extensions",
  all_services: "Services",
};
const EXPORT_FORMATS = {
  json: { name: "VoIP Stack JSON", mime: "application/json" },
  csv: { name: "CSV", mime: "text/csv" },
  vcf: { name: "vCard", mime: "text/vcard" },
};
const REFERENCE_STATUS = { matched: "Matched", changed: "Changed", missing: "Missing" };
const REPLACE_WARNING = "Some contacts cannot be imported. Replace still removes every existing manual contact.";
const PAGE = 100;
const MAX_PAGE = 500;
const SEARCH_DELAY = 250;
const MAX_IMPORT_BYTES = 3 * 1024 * 1024;
const PREVIEW_ROWS = 200;
const ESP_RESERVE_MAX = 56;
const INTEGRATION_URL = "/config/integrations/integration/voip_stack";
const LABELS = ["cell", "home", "work", "fax", "other"];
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

// Keep the largest centered square at zoom 1 and never scale up.
export function cropSquare(image, { zoom = 1, size = PHOTO_SIDE } = {}) {
  const side = Math.min(image.width, image.height) / Math.max(1, Number(zoom) || 1);
  const x = (image.width - side) / 2;
  const y = (image.height - side) / 2;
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
    // CardDAV exports may escape the comma after the encoding marker.
    if (comma < 0 || !/;base64\\?$/i.test(value.slice(0, comma))) return "";
    value = value.slice(comma + 1);
  } else if (!/;ENCODING=(?:b|base64)(?:[;:]|$)/i.test(params + ":")) {
    return "";
  }
  return value.replace(/\s+/g, "");
}

function photoBytes(data) {
  if (Uint8Array.fromBase64) return Uint8Array.fromBase64(data);
  // Older WebViews can fill a single typed array without materializing a list of characters.
  const binary = atob(data);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

async function shrinkPhoto(data, side) {
  let image;
  try {
    image = await readImage(new Blob([photoBytes(data)]));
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
  const lines = String(text).split(/\r\n|\n|\r/);
  const kept = [];
  let hasPhoto = false;
  for (let i = 0; i < lines.length;) {
    const first = lines[i++];
    if (/^BEGIN:VCARD\s*$/i.test(first)) hasPhoto = false;
    if (!MEDIA_PROPERTY.test(first)) {
      kept.push(first);
      continue;
    }
    const start = i;
    while (i < lines.length && /^[ \t]/.test(lines[i])) i++;
    if (!PHOTO_PROPERTY.test(first) || hasPhoto) continue;
    const data = inlinePhoto(first + lines.slice(start, i).map(line => line.slice(1)).join(""));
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

function downloadContacts(format, content) {
  const blob = new Blob([content], { type: `${EXPORT_FORMATS[format].mime};charset=utf-8` });
  const url = URL.createObjectURL(blob);
  const link = h("a", { download: `voip-stack-contacts.${format}`, href: url, hidden: true });
  document.body.append(link);
  try {
    link.click();
  } finally {
    link.remove();
    // Let the browser start reading the file before releasing it.
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
}

// Conflict, match and no-change decisions belong to the server's preview.
function importSummary(preview, mode) {
  const conflicts = new Set((preview.conflicts || []).map((entry) => entry.incoming));
  const matches = new Map((preview.duplicates || []).map((entry) => [entry.incoming?.id, entry]));
  const compare = mode === "merge" && Array.isArray(preview.unchanged);
  const unchanged = new Set(compare ? preview.unchanged : []);
  const counts = { new: 0, matches: 0, duplicates: 0, updates: 0, conflicts: 0, errors: (preview.errors || []).length };
  const rows = preview.contacts.map((contact) => {
    const match = matches.get(contact.id);
    let status;
    if (conflicts.has(contact.id)) {
      status = "Conflict";
      counts.conflicts++;
    } else if (!match) {
      status = "New";
      counts.new++;
    } else {
      counts.matches++;
      if (mode === "replace") status = "Replace";
      else if (!compare) status = "Update if changed";
      else if (unchanged.has(contact.id)) {
        status = "Duplicate";
        counts.duplicates++;
      } else {
        status = "Update";
        counts.updates++;
      }
    }
    return { contact, status, match };
  });
  return {
    rows, counts, compare,
    importable: counts.new + counts.matches - counts.duplicates,
    warnReplace: mode === "replace" && (counts.errors > 0 || counts.conflicts > 0),
  };
}

class ContactsPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.seq = { list: 0, sources: 0, preview: 0, export: 0, accounts: 0, recipients: 0 };
    this.tab = "contacts";
    this.query = "";
    this.sourceFilter = "";
    this.kindFilter = "";
    this.categoryFilter = "";
    this.sharedFilter = "";
    this.items = [];
    this.total = 0;
    this.listBusy = false;
    this.listError = "";
    this.selected = new Set();
    this.allResults = false;
    this.sourcesData = null;
    this.sourcesError = "";
    this.syncing = new Set();
    this.busyOrder = false;
    this.settingsDirty = false;
    this.resetImport();
    this.draft = null;
    this.build();
  }

  translate(text) { return voipStackTranslate(this._hass, text); }

  fmt(template, values) {
    return this.translate(template).replace(/\{(\w+)\}/g, (match, key) => (key in values ? String(values[key]) : match));
  }

  set hass(value) {
    this._hass = value;
    if (this.builtLanguage !== voipStackLanguage(value)) this.build();
    this.attach();
  }

  get hass() { return this._hass; }

  set route(value) { this._route = value; this.openLinkedAccount(); }

  set narrow(value) {
    this._narrow = value;
    if (this.searchInput) this.updateSearchHint();
  }

  set panel(value) { this._panel = value; }

  connectedCallback() {
    // On a direct page load, HA may set these before the module finishes loading.
    // Own properties shadow the setters. Replay hass last so the route is ready.
    for (const name of ["panel", "narrow", "route", "hass"]) {
      if (!Object.hasOwn(this, name)) continue;
      const value = this[name];
      delete this[name];
      this[name] = value;
    }
    this.attach();
  }

  disconnectedCallback() {
    this.stopWatchingFavorites();
    clearTimeout(this.searchTimer);
    this.accountDialog?.close();
    this.visibilityDialog?.close();
    this.editDialog.close();
    this.exportDialog.close();
    this.resetImport();
    this.connection = undefined;
    for (const kind of Object.keys(this.seq)) this.seq[kind] += 1;
  }

  attach() {
    if (!this.isConnected || !this._hass) return;
    const connection = this._hass.connection;
    if (connection === this.connection) return;
    if (this.connection) {
      this.visibilityDialog?.close();
      this.accountDialog?.close();
      this.editDialog.close();
      this.exportDialog.close();
      this.resetImport();
    }
    this.stopWatchingFavorites();
    this.connection = connection;
    this.allResults = false;
    this.selected.clear();
    this.recipientsBox.replaceChildren();
    if (this.tab === "sources") this.loadRecipients();
    this.openLinkedAccount();
    this.loadList();
    this.loadSources();
  }

  openLinkedAccount() {
    if (!this.isConnected || !this.connection) return;
    const url = new URL(location.href);
    const account = url.searchParams.get("account");
    const entryId = url.searchParams.get("entry_id");
    if (!account || !entryId || !url.pathname.endsWith("/voip-stack-contacts")) return;
    this.entryId = entryId;
    const mobile = url.searchParams.get("mobile") === "1";
    url.searchParams.delete("account");
    url.searchParams.delete("mobile");
    history.replaceState(history.state, "", url);
    this.selectTab("contacts");
    this.openAccountContact(account, { mobile });
  }

  // -- requests ----------------------------------------------------------------------

  call(name, payload = {}) {
    return this._hass.callWS({ type: COMMAND + name, ...(this.entryId ? {entry_id: this.entryId} : {}), ...payload });
  }

  begin(kind) { return ++this.seq[kind]; }

  live(kind, token, connection) {
    return this.isConnected && token === this.seq[kind] && connection === this.connection;
  }

  errorText(error) {
    if (error?.translation_key === "contact_route_conflict" && error.translation_placeholders) {
      const {field, value, kind, owner} = error.translation_placeholders;
      return this.fmt("{field} '{value}' is already used by {kind} '{owner}'.",
        {field:this.translate(field), value, kind:this.translate(kind), owner});
    }
    if (error?.code === "voicemail_unavailable") return this.translate(MAILBOX_ERRORS.voicemail_unavailable);
    const message = error?.message || error?.code || "Request failed";
    return this.translate(String(message));
  }

  filters() {
    const payload = { query: this.query };
    if (this.sourceFilter) payload.source_id = this.sourceFilter;
    if (this.kindFilter) payload.kind = this.kindFilter;
    if (this.categoryFilter) payload.category = this.categoryFilter;
    if (this.sharedFilter) payload.shared = this.sharedFilter === "shared";
    return payload;
  }

  changeFilters(delay = 0) {
    clearTimeout(this.searchTimer);
    this.say("");
    // Never append a page from the previous filter while a search is pending.
    this.items = [];
    this.total = 0;
    this.selected.clear();
    this.allResults = false;
    this.listError = "";
    if (!delay) return this.loadList();
    this.begin("list");
    this.listBusy = true;
    this.renderList();
    this.searchTimer = setTimeout(() => this.loadList(), delay);
  }

  stopWatchingFavorites() {
    this.favoriteWatch?.unsubscribe?.();
    this.favoriteWatch = null;
  }

  async watchFavorites(connection) {
    const watch = this.favoriteWatch = {};
    try {
      const unsubscribe = await connection.subscribeMessage(({revision}) => {
        if (this.favoriteWatch !== watch || this.quickRevision === revision) return;
        // A save already reloads the list. Keep the dialog's revision for conflict checks.
        if (this.visibilityDialog?.inert) return;
        if (this.listBusy) watch.pending = revision;
        else void this.loadList({keep: true});
      }, {type: "voip_stack/phonebook/watch_quick"});
      if (this.favoriteWatch === watch) watch.unsubscribe = unsubscribe;
      else unsubscribe();
    } catch {
      // Older servers only support subscriptions for individual SIP accounts.
    }
  }

  async loadList({ append = false, keep = false } = {}) {
    if (!this._hass) return;
    const token = this.begin("list");
    const connection = this.connection;
    const offset = append ? this.items.length : 0;
    const limit = keep ? Math.min(MAX_PAGE, Math.max(PAGE, this.items.length)) : PAGE;
    const payload = { ...this.filters(), offset, limit, include_quick: true };
    this.listBusy = true;
    this.renderList();
    try {
      const result = await this.call("list", payload);
      if (!this.live("list", token, connection)) return;
      if (append && (this.quickRevision !== result.quick_revision || this.visibilityRevision !== result.visibility_revision)) {
        return this.loadList({keep: true});
      }
      if (this.visibilityRevision !== result.visibility_revision) {
        this.allResults = false;
        this.selected.clear();
      }
      this.visibilityRevision = result.visibility_revision;
      const counts = result.categories;
      this.categories = counts && {
        ...counts,
        all_services: counts.all_services ?? ((counts.groups ?? 0) + (counts.automations ?? 0) + (counts.services ?? 0)),
      };
      this.kinds = result.kinds;
      this.addressBookCount = result.address_book_count;
      this.quickRevision = result.quick_revision;
      this.quickAccounts = result.quick_accounts || [];
      this.items = append ? this.items.concat(result.items) : result.items;
      this.total = result.total;
      this.listError = "";
      if (!this.allResults) {
        const present = new Set(this.items.map(selectionKey));
        this.selected = new Set([...this.selected].filter((id) => present.has(id)));
      }
    } catch (error) {
      if (!this.live("list", token, connection)) return;
      this.listError = this.errorText(error);
    }
    this.listBusy = false;
    this.renderList();
    const watch = this.favoriteWatch;
    if (watch?.pending) {
      const revision = watch.pending;
      delete watch.pending;
      if (revision !== this.quickRevision && !this.listError) return this.loadList({keep: true});
    }
    if (!watch && this.quickRevision && connection?.subscribeMessage) void this.watchFavorites(connection);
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
    // A language change rebuilds the controls. Keep the chosen file visible
    // and dismiss dialogs that would otherwise leave a pending confirmation.
    const files = this.fileInput?.files;
    this.visibilityDialog?.close();
    this.accountDialog?.close();
    this.editDialog?.close();
    this.confirmDialog?.close();
    this.exportDialog?.close();
    this.builtLanguage = voipStackLanguage(this._hass);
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
        h("h1", { textContent: t("Contacts and extensions") }),
        tablist,
        this.toast,
        this.sections.contacts, this.sections.import, this.sections.sources),
    );

    this.editDialog = h("dialog", { class: "dialog", "aria-labelledby": "edit-title" });
    this.editDialog.addEventListener("close", () => {
      if (!this.editDialog.open) {
        this.draft = null;
        this.begin("accounts");
      }
    });
    this.exportDialog = h("dialog", { class: "dialog", "aria-labelledby": "export-title" });
    root.append(this.editDialog, this.exportDialog);

    this.buildContactsTab();
    this.buildImportTab();
    if (files?.length) this.fileInput.files = files;
    this.buildSourcesTab();
    this.selectTab(this.tab);
    this.renderList();
    this.renderSources();
    this.renderImport();
  }

  selectTab(id) {
    if (this.tab !== id) this.say("");
    this.tab = id;
    for (const [name, button] of Object.entries(this.tabs)) {
      button.setAttribute("aria-selected", String(name === id));
      this.sections[name].hidden = name !== id;
    }
    if (id === "sources" && this._hass) {
      this.loadSources();
      this.loadRecipients();
    }
  }

  say(text) { this.toast.textContent = text; }

  // -- contacts tab ----------------------------------------------------------------------

  buildContactsTab() {
    const t = (text) => this.translate(text);
    this.searchInput = h("input", {class: "contact-search",
      type: "search", role: "searchbox", "aria-label": t("Search contacts"), maxlength: 200,
      title: t("Search by name, extension, number, email or label"), value: this.query, autocomplete: "off",
      oninput: () => {
        this.query = this.searchInput.value.trim();
        this.changeFilters(SEARCH_DELAY);
      },
    });
    this.kindSelect = h("select", {
      "aria-label": t("Contact type"), onchange: () => {
        this.kindFilter = this.kindSelect.value;
        this.changeFilters();
      },
    },
    h("option", { value: "", textContent: t("All types") }),
    Object.entries(CONTACT_TYPES).map(([value, name]) => h("option", { value, textContent: t(name) })));
    this.kindSelect.value = this.kindFilter;
    this.sourceSelect = h("select", {
      "aria-label": t("Source"), onchange: () => { this.sourceFilter = this.sourceSelect.value; this.changeFilters(); },
    });
    this.sharedSelect = h("select", {
      "aria-label": t("Sharing"), onchange: () => { this.sharedFilter = this.sharedSelect.value; this.changeFilters(); },
    },
    h("option", { value: "", textContent: t("All visibility settings") }),
    h("option", { value: "shared", textContent: t("Visible in the phonebook") }),
    h("option", { value: "hidden", textContent: t("Hidden from the phonebook") }));
    this.sharedSelect.value = this.sharedFilter;
    this.addButton = h("button", { type: "button", class: "primary", textContent: t("Add contact"), onclick: () => this.openEditor(null) });
    this.deleteButton = h("button", {
      type: "button", class: "danger", textContent: t("Delete selected"), disabled: true,
      onclick: () => this.deleteSelected(),
    });
    this.selectAll = h("button", {type: "button", hidden: true, onclick: () => {
      this.allResults = !this.allResults;
      this.selected.clear();
      this.renderList();
    }});
    this.bulkVisibility = h("button", {type: "button", hidden: true, "aria-haspopup": "dialog",
      onclick: () => this.openBulkVisibility()});
    this.categoryFilters = h("div", {class: "category-filters", role: "group", "aria-label": t("Contacts")});
    this.bulkSounds = null;
    this.bulkSound = h("div", {class: "bulk-sound"});
    this.quickActions = h("div", { class: "toolbar bulk-actions", hidden: true },
      ...[true, false].map(value => h("button", {
        type: "button", textContent: t(value ? "Add to favorites" : "Remove from favorites"),
        onclick: () => this.updateSelected({quick_dial: value}),
      })), this.bulkSound,
      h("small", {class: "muted", textContent: t("Shared favorites respect each account's choices for these numbers.")}));
    this.espLine = h("p", { class: "esp-line" });
    this.listBox = h("div");
    this.filterLabel = h("summary");
    this.sections.contacts.append(
      this.searchInput,
      h("div", {class: "toolbar contact-actions"}, this.addButton,
        h("a", {class: "button", href: INTEGRATION_URL, onclick: navigate,
          textContent: t("Set up a phone or service"), title: t("Open VoIP Stack settings")}),
        h("button", {type: "button", textContent: t("Export"), onclick: () => this.openExport()})),
      h("details", { class: "guide" }, h("summary", {textContent: t("Where do contacts appear?")}),
        h("p", {textContent: t("Save a name and number to recognize callers and find them in the phonebook.")}),
        h("p", {textContent: t("Open VoIP Stack to set up phones, forwarding, groups or a doorbell.")}),
        h("p", {textContent: t("Choose who can find each entry in the phonebook. Hiding a destination keeps it active for direct dialing by number or name.")}),
        h("p", {textContent: t(this.quickRevision ? "Shared favorites respect each account's choices for these numbers." : "Call without opening Phonebook. Use the Dashboard tile, the call menu or Favorites on an ESP phone.")}),
        h("p", {textContent: t("Hidden contacts still identify callers. Only administrators can browse them here.")}),
        h("strong", {textContent: t("ESP phone storage")}), this.espLine,
        h("p", {textContent: t("The estimate uses 64 slots per ESP phone. This limit only affects the phone's directory. The PBX keeps all contacts.")})),
      this.categoryFilters,
      h("details", {class: "extra filter-options", open: Boolean(this.kindFilter || this.sourceFilter || this.sharedFilter)},
        this.filterLabel, h("div", {class: "toolbar filters"}, this.kindSelect, this.sourceSelect, this.sharedSelect)),
      h("div", { class: "toolbar contact-actions" },
        this.selectAll, this.bulkVisibility, this.deleteButton),
      this.quickActions,
      this.listBox,
    );
    this.renderSourceFilter();
  }

  renderSourceFilter() {
    if (!this.sourceSelect) return;
    const t = (text) => this.translate(text);
    const options = [
      ["", t("All sources")],
      [MANUAL, t("Local phonebook")],
      ["internal", t("Internal destinations")],
      [SUBENTRY, t("Call destinations")],
      ...(this.sourcesData?.sources || []).map((source) => [source.id, source.title || source.id]),
    ];
    // Keep an active filter visible even if the source disappears on refresh.
    if (!options.some(([value]) => value === this.sourceFilter)) {
      options.push([this.sourceFilter, this.sourceSelect.selectedOptions[0]?.textContent || this.sourceFilter]);
    }
    this.sourceSelect.replaceChildren(...options.map(([value, text]) => h("option", { value, textContent: text })));
    this.sourceSelect.value = this.sourceFilter;
  }

  updateSearchHint() {
    this.searchInput.placeholder = this.categories && this._narrow ? this.translate("Search contacts") : this.searchInput.title;
  }

  renderCategories() {
    const t = text => this.translate(text);
    this.updateSearchHint();
    this.categoryFilters.replaceChildren(...Object.entries(CATEGORY_LABELS)
      .filter(([id]) => this.categories && (id === "all" || this.categories[id] > 0))
      .map(([id, label]) => {
        const category = id === "all" ? "" : id;
        return h("button", {type: "button", "data-category": id,
          "aria-pressed": String(this.categoryFilter === category),
          onclick: () => {
            this.categoryFilter = category;
            this.kindFilter = this.kindSelect.value = "";
            this.changeFilters();
          }}, t(label), h("span", {textContent: this.categories[id]}));
      }));
    this.kindSelect.replaceChildren(h("option", {value: "", textContent: t("All types")}),
      ...Object.entries(CONTACT_TYPES).filter(([id]) => !this.kinds || this.kinds[id] || id === this.kindFilter)
        .map(([value, name]) => h("option", {value, textContent: t(name)})));
    this.kindSelect.value = this.kindFilter;
    this.filterLabel.textContent = [t("Filters"), ...[this.kindSelect, this.sourceSelect, this.sharedSelect]
      .filter(field => field.value).map(field => field.selectedOptions[0].textContent)].join(" · ");
  }

  sourceLabel(item) {
    if (item.source_id === MANUAL) return this.translate("Local phonebook");
    const source = (this.sourcesData?.sources || []).find((entry) => entry.id === item.source_id);
    return source?.title || item.source_id;
  }

  accountOnly(item) {
    return item.source_id === MANUAL && item.accounts?.length && !item.numbers?.length &&
      !item.extension && !item.sip_uris?.length;
  }

  summary(item, all = false) {
    if (this.accountOnly(item) && !all) {
      return item.accounts.map(account => account.name === (item.display_name || item.name)
        ? account.extension ? `${this.translate("Extension")} ${account.extension}` : ""
        : this.accountLabel(account)).filter(Boolean).join(" · ");
    }
    const numbers = item.numbers || [];
    const preferred = numbers.find((n) => n.preferred) || numbers[0];
    return [
      all ? numbers.map((n) => n.raw).join(", ") : preferred?.raw,
      item.extension && `${this.translate("Extension")} ${item.extension}`,
      ...(item.accounts || []).map(account => this.accountLabel(account)),
      all ? item.sip_uris?.join(", ") : item.sip_uris?.[0],
    ]
      .filter(Boolean).join(" · ");
  }

  espLeftOut() { return new Set(this.sourcesData?.esp?.left_out || []); }

  renderList() {
    if (!this.listBox) return;
    const t = (text) => this.translate(text);
    this.renderCategories();
    const leftOut = this.espLeftOut();
    const rows = this.items.map((item) => this.renderRow(item, leftOut));
    const parts = [];
    if (this.listError) parts.push(h("p", { role: "alert", class: "error", textContent: this.listError }));
    if (!rows.length && !this.listBusy && !this.listError) {
      const filtered = this.query || this.sourceFilter || this.sharedFilter || this.kindFilter || this.categoryFilter;
      parts.push(h("p", { class: "notice", textContent: t(filtered
        ? "No matches. Try a different name or clear the filters."
        : "Add a contact or import a file to start your phonebook.") }));
    }
    if (rows.length) {
      const count = this.total === 1 ? t("1 contact") : this.fmt("{shown} of {total} contacts", {
        shown: this.items.length, total: this.total,
      });
      parts.push(h("p", { class: "muted", textContent: count }));
      parts.push(h("div", {class: "contact-grid column-labels"},
        ...["Name", "Number or extension", "Phonebook", "Favorites"].map(label =>
          h("span", {textContent: t(label)}))));
      const people = [], destinations = [];
      rows.forEach((element, index) => {
        const source = this.items[index].source_id;
        (source === SUBENTRY || source === DIRECTORY || this.accountOnly(this.items[index]) ? destinations : people).push(element);
      });
      for (const [heading, entries] of [["People and numbers", people], ["Extensions and services", destinations]]) {
        if (entries.length) parts.push(h("h2", {class: "directory-heading", textContent: t(heading)}),
          h("ul", { class: "list", "aria-label": t(heading) }, entries));
      }
    }
    if (this.items.length < this.total) {
      parts.push(h("button", {
        type: "button", textContent: t("Load more"), disabled: this.listBusy, onclick: () => this.loadList({ append: true }),
      }));
    }
    if (this.listBusy && !rows.length) parts.push(h("p", { class: "muted", textContent: t("Loading...") }));
    this.listBox.replaceChildren(...parts);
    this.updateSelection();
    const esp = this.sourcesData?.esp;
    this.espLine.textContent = esp ? this.espSummary(esp) : "";
  }

  updateSelection() {
    const count = this.allResults ? this.total - this.selected.size : this.selected.size;
    const onlyManual = !this.allResults && count > 0 && this.items.every(
      row => row.source_id === MANUAL || !this.selected.has(selectionKey(row)));
    this.deleteButton.hidden = !count;
    this.deleteButton.disabled = !onlyManual;
    const supportsPresentation = row => row.kind === "address_book" && this.hasPublicNumber(row);
    const entries = this.allResults
      ? this.addressBookCount - this.items.filter(row => supportsPresentation(row) && this.selected.has(selectionKey(row))).length
      : this.items.filter(row => supportsPresentation(row) && this.selected.has(selectionKey(row))).length;
    this.quickActions.hidden = !count || !this.sourcesData?.entry_id ||
      !(this.visibilityRevision ? entries > 0 : onlyManual);
    if (!this.quickActions.hidden && this.visibilityRevision && this.bulkSounds !== this.sourcesData.ringtones) {
      this.bulkSounds = this.sourcesData.ringtones;
      const picker = this.soundPicker("", () => {});
      this.bulkSound.replaceChildren(...(picker ? [picker,
        h("button", {type: "button", textContent: this.translate("Apply ringtone"),
          onclick: () => this.updateSelected({ringtone_id: picker.value})})] : []));
    }
    this.selectAll.hidden = !this.visibilityRevision || this.total < 2;
    this.selectAll.disabled = this.listBusy;
    this.selectAll.textContent = this.allResults ? this.translate("Clear selection")
      : this.fmt("Select all {count} results", {count: this.total});
    this.bulkVisibility.hidden = !this.visibilityRevision || !count;
    this.bulkVisibility.disabled = this.listBusy;
    this.bulkVisibility.textContent = this.fmt("Change visibility · {count}", {count});
  }

  espSummary(esp) {
    if (esp.shared === 0) {
      return this.fmt("ESP phone directory · {internal} internal destinations · {budget} slots available for address book contacts", esp);
    }
    return this.fmt("ESP phone directory · {internal} internal destinations · {shown} of {total} shared address book contacts fit", {
      internal: esp.internal, shown: Math.min(esp.budget, esp.shared), total: esp.shared,
    });
  }

  renderRow(item, leftOut) {
    const t = (text) => this.translate(text);
    const manual = item.source_id === MANUAL;
    const managed = item.source_id === SUBENTRY || item.source_id === DIRECTORY;
    const privateLinked = manual && item.accounts?.length && item.numbers?.length && !this.hasPublicNumber(item);
    const configurable = managed ? (item.subentry_id || item.kind === "assist") && ["quick", "book", "hidden"].includes(item.directory_visibility)
      : (this.sourcesData?.entry_id || item.visible_to?.length) && item.enabled && (!manual || this.hasPublicNumber(item));
    const hasEditor = item.source_id === SUBENTRY || (managed && (item.subentry_id || item.kind === "assist"));
    const badges = [];
    if (this.accountOnly(item)) {
      badges.push(h("span", {class: "badge kind", textContent: t("Linked SIP account")}));
    } else if (managed) {
      badges.push(h("span", { class: "badge kind", textContent: t(CONTACT_TYPES[item.kind] || item.kind) }));
      if (!hasEditor) badges.push(h("span", { class: "badge", textContent: t("Read-only") }));
    } else {
      badges.push(h("span", { class: "badge", textContent: this.sourceLabel(item) }));
      if (!manual) badges.push(h("span", { class: "badge", textContent: t("Synced") }));
    }
    if (!item.enabled) badges.push(h("span", { class: "badge", textContent: t("Disabled") }));
    if (item.duplicate_of) badges.push(h("span", { class: "badge warn", textContent: t("Duplicate") }));
    if (item.shared && !managed && leftOut.has(item.id)) badges.push(h("span", { class: "badge warn", textContent: t("Not on ESP handsets") }));
    const name = item.display_name || item.name || item.id;
    const actions = [];
    const synced = !managed && (!manual || this.sourcesData?.settings?.manual_share_mode === "caller_id_only");
    const open = favorites => this.openVisibility(item, name, synced, {configurable, favorites});
    let visibility = configurable ? this.visibilityButton(item, name, synced, open) : null;
    let quick;
    if (item.assignments?.length) {
      const summary = this.favoriteSummary(item.assignments);
      const selected = item.assignments.some(row => row.selected.length);
      quick = h("button", {type: "button", class: "quick-button", "aria-haspopup": "dialog",
        "aria-label": [t("Favorites"), name, summary].join(" · "),
        title: t("Manage assignments"), onclick: () => open(true)},
        icon(selected ? "star" : "star-outline"), summary);
    }
    if (manual) {
      actions.push(h("button", {
        type: "button", title: t("Edit"), "aria-label": this.fmt("Edit {name}", { name }),
        onclick: () => this.openEditor(item),
      }, icon("pencil-outline")));
    }
    if (item.kind === "sip_account" && item.subentry_id && this.sourcesData?.entry_id) {
      actions.push(h("button", {
        type: "button", title: t("Contact details"),
        "aria-label": `${t("Contact details")} · ${name}`,
        onclick: () => this.openAccountContact(item.subentry_id),
      }, icon("account-edit-outline")));
    } else if (hasEditor) {
      const href = item.editor_title ? `${INTEGRATION_URL}?search=${encodeURIComponent(item.editor_title)}` : INTEGRATION_URL;
      const label = t("Edit in VoIP Stack");
      actions.push(h("a", {
        class: "button", href, onclick: navigate, title: label, "aria-label": `${label} · ${name}`,
      }, icon("cog-outline")));
    } else if (!managed) {
      if (item.enabled && !configurable && !this.accountOnly(item)) {
        if (this.sourcesData && (!manual || this.hasPublicNumber(item))) visibility = this.shareSelect(item, name);
      }
      if (!manual && this.sourcesData?.entry_id) {
        const sound = this.soundPicker(item.ringtone_id, value => this.updateVisibility([item], {ringtone_id: value}));
        if (sound) actions.push(sound);
      }
    }
    const photo = item.photo_url ? h("img", { class: "avatar", src: item.photo_url, alt: "", loading: "lazy" }) : "";
    const checkbox =
      manual || (this.visibilityRevision && configurable)
        ? h("input", {
          type: "checkbox", checked: this.allResults !== this.selected.has(selectionKey(item)),
          "aria-label": this.fmt("Select {name}", { name }),
          onchange: (event) => {
            const key = selectionKey(item);
            if (event.target.checked !== this.allResults) this.selected.add(key); else this.selected.delete(key);
            this.updateSelection();
          },
        })
        : h("span", {class: "spacer"});
    return h("li", {class: "row contact-grid", "data-id": item.id},
      h("div", {class: "contact-name"}, checkbox, photo || icon(TYPE_ICONS[item.kind] || "account"),
        h("div", {class: "main"},
          h("strong", {textContent: name}),
          h("div", {class: "badges"}, badges),
          privateLinked ? h("small", {class: "muted", textContent:
            t("Linked extensions keep their own visibility and favorites settings.")}) : null,
          !manual && !managed ? h("small", {class: "muted", textContent: this.fmt("Edit names and numbers in {source}.", {source: this.sourceLabel(item)})}) : null)),
      h("span", {class: "contact-number muted", textContent: this.summary(item)}),
      h("div", {class: "contact-visibility"}, h("small", {textContent: t("Phonebook")}),
        visibility || (privateLinked ? t("Private numbers") : this.accountOnly(item) ? "" : t(item.shared ? "Everyone" : "Nobody"))),
      h("div", {class: "contact-quick"}, h("small", {textContent: t("Favorites")}),
        quick || (privateLinked || this.accountOnly(item) ? "" : t(!item.assignments && item.shared && item.quick_dial !== false
          ? "In shared favorites" : "Nobody"))),
      actions.length ? h("div", { class: "actions" }, actions) : null);
  }

  visibilityButton(item, name, synced, open) {
    const t = text => this.translate(text);
    const state = visibilityDraft(item, synced);
    const names = this.quickAccounts.filter(row => state.ids.includes(row.subentry_id)).map(row => row.name);
    const audience = names.length && names.length === state.ids.length && names.length <= 2 ? names.join(", ")
      : state.mode === "selected"
      ? state.ids.length === 1 ? t("1 extension") : this.fmt("{count} extensions", {count: state.ids.length})
      : t(AUDIENCE[state.mode]);
    const hidden = state.mode === "hide" || (state.mode === "inherit" && !item.shared);
    const detail = item.assignments ? "" : hidden ? state.destination ? t("Direct dialing only") : ""
      : t(state.quick ? "In shared favorites" : "Phonebook only");
    const status = state.mode === "inherit" && item.assignments ? t(hidden ? "Nobody" : "Everyone")
      : [audience, detail].filter(Boolean).join(" · ");
    return h("button", {
      type: "button", class: "visibility-button", "aria-haspopup": "dialog",
      "aria-label": this.fmt("Phonebook visibility for {name}", { name }) + " · " + status,
      onclick: () => open(false),
    }, icon(hidden ? "eye-off-outline" : "eye-outline"), status);
  }

  favoriteSummary(rows) {
    const eligible = new Set(rows.flatMap(row => row.eligible));
    const selected = new Set(rows.flatMap(row => row.selected));
    return eligible.size ? this.fmt("{count} of {total}", {count: selected.size, total: eligible.size})
      : this.translate("No eligible extensions.");
  }

  bulkSelection() {
    const refs = [...this.selected].map(key => {
      const [source_id, id] = JSON.parse(key);
      return {source_id, id};
    });
    return {filters: this.filters(), all_results: this.allResults, revision: this.visibilityRevision,
      [this.allResults ? "exclude" : "targets"]: refs};
  }

  async updateSelected(settings) {
    if (!this.visibilityRevision) {
      return this.updateVisibility(this.items.filter(row => row.source_id === MANUAL &&
        this.selected.has(selectionKey(row))), settings);
    }
    if (this.listBusy || this.updatingPresentation) return;
    this.updatingPresentation = true;
    const connection = this.connection;
    const payload = {...this.bulkSelection(), ...settings};
    const live = () => this.isConnected && this.connection === connection &&
      JSON.stringify({...this.bulkSelection(), ...settings}) === JSON.stringify(payload);
    try {
      const preview = await this.call("bulk_presentation", payload);
      if (!live()) return;
      const message = this.fmt("{selected} selected. Changes for {changed}. Protected or unavailable entries · {protected}.", preview);
      const action = this.translate("ringtone_id" in settings ? "Apply ringtone" :
        settings.quick_dial ? "Add to favorites" : "Remove from favorites");
      if (!await this.confirm(message, action) || !live()) return;
      await this.call("bulk_presentation", {...payload, confirmation: preview.confirmation});
      if (!live()) return;
      this.allResults = false;
      this.selected.clear();
      this.say(this.translate("Contact settings updated."));
    } catch (error) {
      if (!live()) return;
      this.say(this.errorText(error));
    } finally {
      this.updatingPresentation = false;
    }
    this.loadList({keep: true});
    this.loadSources();
  }

  openBulkVisibility() {
    if (this.visibilityDialog?.open || this.bulkVisibility.disabled) return;
    const connection = this.connection;
    const t = text => this.translate(text);
    const state = {mode: "hide", ids: [], bulk: true};
    const selection = this.bulkSelection();
    const filters = selection.filters;
    const source = filters.source_id;
    const book = source === MANUAL || this.sourcesData?.sources?.some(s => s.enabled && s.id === source);
    const wholeBook = this.allResults && book && !filters.query && !filters.category && !("shared" in filters)
      && (!filters.kind || filters.kind === "address_book");
    const dialog = this.visibilityDialog = h("dialog", {class: "dialog", "aria-labelledby": "bulk-title"});
    const future = h("input", {type: "checkbox"});
    const futureLabel = h("label", {class: "choice"}, future, t("Also apply to new contacts in this address book"));
    const review = h("button", {type: "button", class: "primary", textContent: t("Review changes")});
    const fields = this.visibilityFields(state, undefined, () => {
      review.disabled = missingAudience(state);
      futureLabel.hidden = !wholeBook || state.mode === "selected";
      if (futureLabel.hidden) future.checked = false;
    });
    dialog.append(h("h2", {id: "bulk-title", textContent: t("Change phonebook visibility")}),
      fields.node, futureLabel,
      h("p", {class: "muted", textContent: t("Favorites stay the same. Private numbers and restricted entries stay protected.")}),
      h("div", {class: "buttons"},
        h("button", {type: "button", textContent: t("Cancel"), onclick: () => dialog.close()}), review));
    dialog.onclose = () => {
      if (this.visibilityDialog === dialog) this.visibilityDialog = null;
      dialog.remove();
    };
    this.shadowRoot.append(dialog);
    dialog.showModal();
    fields.refresh();
    const live = () => dialog.open && this.isConnected && this.connection === connection;
    review.onclick = async () => {
      if (!live() || dialog.inert || review.disabled) return;
      dialog.inert = true;
      const payload = {...selection, value: state.mode, visible_to: visibleTo(state), apply_to_new: future.checked};
      try {
        const preview = await this.call("bulk_visibility", payload);
        if (!live()) return;
        let message = this.fmt("{selected} selected. Visibility changes for {changed}. Protected or unavailable entries · {protected}.", preview);
        if (future.checked) message += " " + this.fmt("This also changes the default for new contacts in {source}.",
          {source: this.sourceLabel({source_id: source})});
        if (!await this.confirm(message, t("Save")) || !live()) return;
        await this.call("bulk_visibility", {...payload, confirmation: preview.confirmation});
        if (!live()) return;
        this.allResults = false;
        this.selected.clear();
        this.say(t("Phonebook visibility updated."));
      } catch (error) {
        if (!live()) return;
        this.say(this.errorText(error));
      } finally {
        dialog.inert = false;
      }
      dialog.close();
      this.loadSources();
      this.loadList({keep: true});
    };
  }

  favoriteFields(item, name, changed, removeAll) {
    const t = text => this.translate(text);
    const rows = item.assignments;
    const accounts = this.quickAccounts;
    const target = h("select", {"aria-label": t("Number"), hidden: rows.length === 1},
      rows.map(row => h("option", {value: row.key, textContent: row.label || name})));
    if (rows.some(row => row.key === item.shared_target)) target.value = item.shared_target;
    const picker = h("div");
    const note = h("p", {class: "muted", role: "status"});
    const removeLabel = t("Remove from everyone's favorites");
    const remove = h("button", {type: "button", class: "danger", textContent: removeLabel});
    const node = h("fieldset", {class: "favorites"},
      h("legend", {textContent: t("Who has this in their favorites?")}), target, picker, note, remove);
    const refresh = () => {
      const choice = rows[target.selectedIndex];
      const eligible = new Set(choice.eligible);
      const selected = new Set(choice.selected);
      const visible = accounts.filter(account => eligible.has(account.subentry_id));
      const toggles = visible.map(account => h("input", {type: "checkbox", checked: selected.has(account.subentry_id)}));
      remove.hidden = !choice.personal_count && !choice.automatic && !selected.size;
      remove.onclick = async () => {
        const message = this.fmt("Remove {number} from everyone's favorites, including hidden entries?",
          {number: [name, choice.label].filter(Boolean).join(" · ")});
        if (await this.confirm(message, removeLabel, true)) removeAll(choice.key);
      };
      const update = () => {
        const add = [], removeIds = [];
        toggles.forEach((toggle, index) => {
          const id = visible[index].subentry_id;
          if (selected.has(id) !== toggle.checked) (toggle.checked ? add : removeIds).push(id);
        });
        const dirty = Boolean(add.length || removeIds.length);
        target.disabled = remove.disabled = dirty;
        note.textContent = visible.length ? [
          this.fmt("{count} of {total}", {count: toggles.filter(toggle => toggle.checked).length, total: visible.length}),
          t("Each star changes only this number for that account."),
        ].join(" · ") : "";
        changed(dirty ? {key: choice.key, add, remove: removeIds} : null);
      };
      picker.replaceChildren(...visible.map((account, index) => {
        const toggle = toggles[index];
        toggle.onchange = update;
        return h("label", {class: "choice"}, toggle, icon("star"), icon("star-outline"), this.accountLabel(account));
      }));
      if (!visible.length) picker.textContent = t("No eligible extensions.");
      update();
    };
    target.onchange = refresh;
    return {node, refresh};
  }

  openVisibility(item, name, synced, {configurable, favorites}) {
    if (this.visibilityDialog?.open) return;
    const t = text => this.translate(text);
    const connection = this.connection;
    const revision = this.quickRevision;
    const state = visibilityDraft(item, synced);
    const snapshot = () => JSON.stringify([state.mode, visibleTo(state), state.quick]);
    const initial = snapshot();
    const initialQuick = state.quick;
    const previous = state.destination ? {previous: state.destination} : {
      previous_override: item.share_override ?? "inherit", previous_quick_dial: state.quick,
    };
    const previousViewers = [...state.ids];
    const dialog = this.visibilityDialog = h("dialog", {class: "dialog", "aria-labelledby": "visibility-title"});
    const save = h("button", {type: "button", class: "primary", textContent: t("Save")});
    const hint = h("p", {class: "muted", textContent: t("Save or cancel your changes before switching sections.")});
    const submit = async (command, payload) => {
      if (!dialog.open || dialog.inert || this.connection !== connection) return;
      dialog.inert = true;
      this.say("");
      let feedback;
      const key = payload.key || (initialQuick !== state.quick ? item.shared_target || item.assignments?.[0]?.key : null);
      try {
        await this.call(command, payload);
        if (this.connection !== connection) return;
        const recipient = item.assignments?.find(row => row.key === key)?.label;
        feedback = [name, recipient, t(payload.key || initialQuick !== state.quick
          ? "Favorites updated." : "Visibility updated.")].filter(Boolean).join(" · ");
        this.say(feedback);
      } catch (error) {
        if (this.connection === connection) this.say(this.errorText(error));
      } finally {
        dialog.close();
        if (this.isConnected && this.connection === connection) {
          this.loadSources();
          await this.loadList({ keep: true });
          if (feedback && this.toast.textContent === feedback && !this.listError && this.connection === connection) {
            const current = this.items.find(row => selectionKey(row) === selectionKey(item));
            const rows = current?.assignments?.filter(row => !key || row.key === key);
            if (rows?.length) {
              const ids = new Set(rows.flatMap(r => r.selected));
              const retained = this.quickAccounts.filter(a => ids.has(a.subentry_id));
              const detail = key && initialQuick && !state.quick && retained.length === 1
                ? this.fmt("Still in the favorites of {name}.", {name: this.accountLabel(retained[0])}) : "";
              this.say([feedback, !key && t("Favorites"), this.favoriteSummary(rows), detail].filter(Boolean).join(" · "));
            }
          }
        }
      }
    };
    let changes;
    const update = () => {
      const modified = configurable && snapshot() !== initial;
      if (fields) fields.node.inert = fields.node.disabled = Boolean(changes);
      if (stars) stars.node.disabled = modified;
      hint.hidden = !fields || !stars || !(modified || changes);
      save.disabled = !changes && (missingAudience(state) || (Boolean(revision) && !modified));
    };
    const fields = configurable ? this.visibilityFields(state, undefined, update) : null;
    if (fields && item.assignments?.length) {
      const primary = item.assignments.find(row => row.key === item.shared_target) || item.assignments[0];
      if (primary.label) fields.shortcutLabel.append(h("small", {class: "muted", textContent: primary.label}));
    }
    const stars = item.assignments?.length ? this.favoriteFields(item, name,
      value => { changes = value; update(); }, key => submit("remove_all_quick", {key, revision})) : null;
    dialog.append(h("h2", {id: "visibility-title", textContent: name}),
      ...[fields?.node, stars?.node].filter(Boolean), hint,
      h("div", {class: "buttons"},
        h("button", {type: "button", textContent: t("Cancel"), onclick: () => dialog.close()}), save));
    dialog.oncancel = event => { if (dialog.inert) event.preventDefault(); };
    dialog.onclose = () => {
      if (this.visibilityDialog === dialog) this.visibilityDialog = null;
      dialog.remove();
    };
    this.shadowRoot.append(dialog);
    dialog.showModal();
    fields?.refresh();
    stars?.refresh();
    if (favorites) stars?.node.querySelector("select:not([hidden]),input,button:not([hidden])")?.focus();
    save.onclick = () => {
      if (save.disabled) return;
      if (changes) return submit("assign_quick", {revision, ...changes});
      const audience = {visible_to: visibleTo(state), previous_visible_to: previousViewers, ...previous};
      if (state.destination) {
        return submit("set_destination_visibility", {
          subentry_id: item.subentry_id || item.id, visibility: state.mode === "hide" ? "hidden" : state.quick ? "quick" : "book",
          ...audience,
        });
      }
      return submit("set_contact_visibility", {
        contact_id: item.id, source_id: item.source_id, value: state.mode === "selected" ? "share" : state.mode,
        quick_dial: state.quick, ...audience,
      });
    };
  }

  visibilityFields(state, accounts, changed) {
    const t = text => this.translate(text);
    const scope = h("select", {"aria-label": t("Who can find this in Phonebook?")},
      Object.entries(AUDIENCE).filter(([mode]) => (mode !== "inherit" || state.synced) &&
        (mode !== "selected" || accounts !== null || state.ids.length))
        .map(([value, label]) => h("option", {value, textContent: t(value === "selected" && this.quickRevision ? "Only selected accounts" : label)})));
    scope.value = state.mode;
    const quick = h("input", {type: "checkbox", onchange: () => { state.quick = quick.checked; changed(); }});
    const picker = h("div", {class: "extension-picker"});
    const required = h("p", {class: "error", role: "alert", textContent: t("Select at least one extension.")});
    const help = h("p", {class: "muted", textContent: t(state.destination
      ? "Hiding this destination still allows direct dialing by number or name."
      : "Hidden contacts still identify callers. Only administrators can browse them here.")});
    const shortcutLabel = h("label", {class: "choice"}, quick,
      t(this.quickRevision ? "Include in shared favorites" : "Also add to favorites"));
    const shortcut = h("div", {}, shortcutLabel,
      h("p", {class: "muted", textContent: t("Shared favorites respect each account's choices for these numbers.")}));
    const node = h("fieldset", {class: "visibility"},
      h("legend", {textContent: t("Who can find this in Phonebook?")}), scope, picker, required, help,
      !state.bulk && accounts !== null && shortcut);
    let blocked = false;
    const refresh = (disabled = blocked) => {
      blocked = disabled;
      scope.disabled = disabled && !missingAudience(state);
      scope.value = scope.disabled && state.mode !== "selected" ? "hide" : state.mode;
      picker.hidden = disabled || state.mode !== "selected";
      if (!picker.hidden && !picker.hasChildNodes()) {
        this.extensionPicker(picker, accounts, state, refresh);
      }
      required.hidden = !missingAudience(state);
      shortcut.hidden = disabled || state.mode === "hide";
      quick.disabled = shortcut.hidden;
      quick.checked = !quick.disabled && state.quick;
      help.hidden = disabled || state.mode !== "hide";
      changed();
    };
    scope.onchange = () => { state.mode = scope.value; state.changed = true; refresh(); };
    return {node, refresh, shortcutLabel};
  }

  async extensionPicker(container, accounts, state, refresh) {
    const t = text => this.translate(text);
    const connection = this.connection;
    container.textContent = t("Loading...");
    try {
      if (!accounts) accounts = (await this.call("accounts")).accounts;
    } catch (error) {
      container.replaceChildren(h("p", {role: "alert", class: "error", textContent: this.errorText(error)}),
        h("button", {type: "button", textContent: t("Try again"),
          onclick: () => this.extensionPicker(container, undefined, state, refresh)}));
      return;
    }
    if (!customElements.get("ha-selector") && globalThis.loadCardHelpers) {
      try {
        const { ensureNativeForm } = await import(`./voip-stack-form.js?v=${encodeURIComponent(VERSION)}`);
        await ensureNativeForm();
      } catch { /* The HTML controls use the same account choices. */ }
    }
    if (connection !== this.connection || !container.isConnected) return;
    const choices = new Map(accounts.map(row => [row.subentry_id,
      this.accountLabel(row) + (row.enabled === false ? " · " + t("Disabled") : "")]));
    // Removing a phone must not broaden an existing restriction.
    for (const id of state.ids) if (!choices.has(id)) choices.set(id, t("Missing phone"));
    const options = Array.from(choices, ([value, label]) => ({value, label}));
    if (!options.length) {
      container.textContent = t("No SIP accounts found.");
      return;
    }
    const label = t("Extensions");
    if (customElements.get("ha-selector")) {
      const selector = h("ha-selector");
      selector.hass = this.hass;
      selector.selector = {select: {options, multiple: true, mode: "dropdown"}};
      selector.label = label;
      selector.value = [...state.ids];
      selector.addEventListener("value-changed", event => {
        const ids = event.detail?.value;
        if (!Array.isArray(ids) || ids.some(id => !choices.has(id))) return;
        state.ids = [...new Set(ids)];
        selector.value = [...state.ids];
        refresh();
      });
      container.replaceChildren(selector);
      return;
    }
    const add = h("select", {"aria-label": label});
    const chips = h("div", {class: "toolbar"});
    const render = () => {
      add.replaceChildren(h("option", {value: "", textContent: t("Choose a SIP account")}),
        ...options.filter(row => !state.ids.includes(row.value))
          .map(row => h("option", {value: row.value, textContent: row.label})));
      add.disabled = add.options.length === 1;
      chips.replaceChildren(...state.ids.map(id => h("button", {
        type: "button", class: "extension-chip", textContent: choices.get(id) + " ×",
        "aria-label": t("Remove") + " · " + choices.get(id),
        onclick: () => { state.ids = state.ids.filter(current => current !== id); render(); add.focus(); },
      })));
      refresh();
    };
    add.onchange = () => { if (add.value) { state.ids.push(add.value); render(); } };
    container.replaceChildren(h("label", {class: "field"}, label, add), chips);
    render();
  }

  soundPicker(value, change) {
    const choices = this.sourcesData?.ringtones;
    if (!choices?.length && !value) return null;
    const t = text => this.translate(text);
    const input = h("select", { "aria-label": t("Ringtone"), onchange: () => change(input.value) },
      h("option", {value: "", textContent: t("Default ringtone")}),
      ...(choices || []).map(opt => h("option", {value: opt.value, textContent: opt.label})));
    input.value = choices?.some(c => c.value === value) ? value : "";
    return input;
  }

  async updateVisibility(items, settings) {
    if (!items.length || this.updatingPresentation) return;
    const connection = this.connection;
    this.updatingPresentation = true;
    try {
      const targets = items.map(({source_id, id}) => ({source_id, id}));
      const revision = items[0].revision;
      await this.call("set_presentation", {targets, ...settings, ...(revision ? {revision} : {})});
      if (connection === this.connection) this.selected.clear();
    } catch (error) {
      if (connection === this.connection) this.say(this.errorText(error));
    } finally {
      this.updatingPresentation = false;
      if (this.isConnected && connection === this.connection) {
        this.loadList({ keep: true });
        this.loadSources();
      }
    }
  }

  hasPublicNumber(contact) {
    return Boolean(contact.extension?.trim() || contact.sip_uris?.some(uri => uri.trim())
      || contact.numbers?.some(number => number.raw.trim() && !number.private));
  }

  shareSelect(item, name) {
    const t = (text) => this.translate(text);
    const manual = item.source_id === MANUAL;
    const visibility = () => manual ? (item.share_override === "hide" ? "hide" : "share") : item.share_override;
    const label = this.fmt("Phonebook visibility for {name}", { name });
    const select = h("select", { "aria-label": label, title: label },
      manual ? null : h("option", { value: "inherit", textContent: t("Use address book settings") }),
      h("option", { value: "share", textContent: t("Visible in the phonebook") }),
      h("option", { value: "hide", textContent: t("Hidden from the phonebook") }));
    select.value = visibility();
    select.onchange = async () => {
      const value = select.value;
      select.disabled = true;
      try {
        await this.call("set_share", { contact_id: item.id, value });
        item.share_override = value;
        this.loadList({ keep: true });
        this.loadSources();
      } catch (error) {
        select.disabled = false;
        select.value = visibility();
        this.say(this.errorText(error));
      }
    };
    return select;
  }

  async deleteSelected() {
    if (this.allResults) return;
    const rows = this.items.filter(item => this.selected.has(selectionKey(item)));
    if (rows.some(item => item.source_id !== MANUAL)) return;
    const ids = rows.map(item => item.id);
    if (!ids.length) return;
    const linked = rows.flatMap(item => item.accounts || []);
    const message = [this.fmt("Delete {count} selected contacts?", { count: ids.length })];
    if (linked.length) message.push(this.translate("Linked SIP accounts will remain. Forwarding to these numbers will stop."));
    const ok = await this.confirm(message.join(" "), this.translate("Delete"), true);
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
      // close fires asynchronously. Each confirmation owns its event even
      // when the user has already opened the next one.
      const dialog = h("dialog", { class: "dialog", "aria-label": t("Please confirm") });
      this.confirmDialog = dialog;
      this.shadowRoot.append(dialog);
      let answer = false;
      dialog.onclose = () => {
        dialog.remove();
        if (this.confirmDialog === dialog) this.confirmDialog = null;
        resolve(answer);
      };
      dialog.replaceChildren(
        h("h2", { textContent: t("Please confirm") }),
        h("p", { textContent: message }),
        h("div", { class: "buttons" },
          h("button", { type: "button", textContent: t("Cancel"), onclick: () => dialog.close() }),
          h("button", { type: "button", class: danger ? "danger" : "primary", textContent: label, onclick: () => { answer = true; dialog.close(); } })),
      );
      dialog.showModal();
    });
  }

  // -- export dialog ---------------------------------------------------------------------------

  openExport() {
    const t = (text) => this.translate(text);
    const dialog = this.exportDialog;
    const token = this.begin("export");
    const connection = this.connection;
    const filters = this.filters();
    const format = h("select", {"aria-describedby": "export-format-help"}, Object.entries(EXPORT_FORMATS).map(([value, entry]) =>
      h("option", { value, textContent: entry.name })));
    const scope = h("select", {"aria-describedby": "export-scope-help"}, ...[["all", "All matching entries"], ["contacts", "Address book contacts"],
      ["accounts", "SIP accounts"], ["services", "Other destinations"]].map(([value, name]) =>
        h("option", {value, textContent: t(name)})));
    const formatHelp = h("p", {id: "export-format-help", class: "muted", "aria-live": "polite"});
    const scopeHelp = h("p", {id: "export-scope-help", class: "muted", "aria-live": "polite"});
    const formats = {
      json: "Move contacts to another VoIP Stack installation and compare call destinations.",
      csv: "Edit contacts in a spreadsheet. Keep the ID and VoIP Stack columns to import your changes.",
      vcf: "Open this file in a contacts app on your phone or computer.",
      migration: "Include both the person and their SIP account in the filters. Review the suggested extension when you import the file.",
    };
    const scopes = {
      contacts: "Contacts with only private numbers and account links have no separate entry in the file.",
      accounts: "The file lists SIP accounts and extensions. Use a Home Assistant backup to restore the PBX.",
      services: "Groups, queues, automations, media players and other call destinations.",
    };
    const migration = h("option", {value: "migration", textContent: t("VoIP Stack JSON with extension suggestions")});
    format.append(migration);
    // Consent is specific to this download. A private-only filter still needs it.
    const includePrivate = h("input", { type: "checkbox", "aria-describedby": "export-sharing-help" });
    const sharingHelp = h("p", {id:"export-sharing-help", class:"muted"});
    const download = h("button", { type: "button", class: "primary", textContent: t("Download") });
    const status = h("p", { "aria-live": "polite" });
    const setBusy = (busy) => {
      format.disabled = scope.disabled = busy;
      migration.disabled = scope.value !== "all";
      if (migration.disabled && format.value === "migration") format.value = "json";
      formatHelp.textContent = t(formats[format.value]);
      scopeHelp.hidden = scope.value === "all";
      scopeHelp.textContent = scopeHelp.hidden ? "" : t(scopes[scope.value]);
      includePrivate.disabled = busy || filters.shared === true;
      download.disabled = busy || (filters.shared === false && !includePrivate.checked);
      sharingHelp.hidden = filters.shared === undefined || includePrivate.checked;
      sharingHelp.textContent = sharingHelp.hidden ? "" : t(filters.shared
        ? "The current filter shows only shared contacts. Clear it to include unshared contacts."
        : "The current filter shows only unshared contacts. Check the box below to download them.");
    };
    scope.onchange = includePrivate.onchange = format.onchange = () => { status.replaceChildren(); setBusy(false); };
    setBusy(false);
    download.onclick = async () => {
      const current = () => dialog.open && dialog.isConnected && this.live("export", token, connection);
      setBusy(true);
      status.textContent = t("Loading...");
      try {
        const exportFormat = format.value === "migration" ? "json" : format.value;
        const result = await this.call("export", {
          ...filters, format: exportFormat, include_private: includePrivate.checked,
          ...(scope.value !== "all" ? {scope: scope.value} : {}), ...(format.value === "migration" ? {migration: true} : {}),
        });
        if (!current()) return;
        if (result.count && result.content) {
          downloadContacts(exportFormat, result.content);
          dialog.close();
          this.say(result.count === 1 ? t("Exported 1 contact.") : this.fmt("Exported {count} contacts.", result));
        } else {
          status.textContent = t("No contacts match these export settings.");
        }
      } catch (error) {
        if (!current()) return;
        status.replaceChildren(h("span", { class: "error", role: "alert", textContent: this.errorText(error) }));
      }
      setBusy(false);
    };
    this.say("");
    dialog.replaceChildren(
      h("h2", { id: "export-title", textContent: t("Export") }),
      h("p", { textContent: t("Export all pages matching your filters. Only shared contacts are included by default.") }),
      h("label", { class: "field" }, h("span", { textContent: t("Entries to include") }), scope), scopeHelp,
      h("label", { class: "field" }, h("span", { textContent: t("Export format") }), format), formatHelp,
      sharingHelp,
      h("label", { class: "field inline" }, includePrivate, h("span", { textContent: t("Include contacts that are not shared") })),
      h("p", {class: "muted", textContent: t("Contact files can include email addresses. Importing them does not change voicemail delivery.")}),
      h("p", {class: "muted", textContent: t("Private numbers, photos and passwords are always excluded. Importing the file never links SIP accounts automatically.")}),
      status,
      h("div", { class: "buttons" },
        h("button", { type: "button", textContent: t("Cancel"), onclick: () => dialog.close() }),
        download));
    dialog.showModal();
  }

  // -- edit dialog ---------------------------------------------------------------------------

  accountLabel(account) {
    if (!account || account.missing) return this.translate("Missing phone");
    return [account.name, account.extension, account.username !== account.name && account.username !== account.extension
      ? account.username : ""].filter(Boolean).join(" · ");
  }

  async editorAccounts(payload) {
    const connection = this.connection;
    try {
      return await this.call("accounts", {...payload, include_voicemail: true});
    } catch (error) {
      // An unavailable mailbox provider must not block editing unrelated contact details.
      if (error?.code !== "voicemail_unavailable" || this.connection !== connection || !this.isConnected) throw error;
      return {...await this.call("accounts", payload), mailboxUnavailable: true};
    }
  }

  async openAccountContact(subentryId, { mobile = false, contactId, item, choices } = {}) {
    const connection = this.connection;
    const token = this.begin("accounts");
    try {
      const options = await this.editorAccounts({
        ...(subentryId ? {subentry_id: subentryId} : {}),
        ...(contactId ? {contact_id: contactId} : {}),
      });
      if (!this.live("accounts", token, connection)) return;
      const selected = options.accounts.find(row => row.subentry_id === subentryId);
      this.openEditor(options.contact || item, { ...options, selected, mobile, choices: choices || options.contacts });
    } catch (error) {
      if (!this.live("accounts", token, connection)) return;
      if (this.editDialog.open) this.renderEditor(this.errorText(error));
      else this.say(this.errorText(error));
    }
  }

  async accountForm(options) {
    const hass = this.hass;
    let opened = false;
    try {
      const {editAccount} = await import(`./voip-stack-account-form.js?v=${encodeURIComponent(VERSION)}`);
      if (this.isConnected && this.connection === hass.connection && !this.accountDialog) {
        opened = true;
        return await editAccount(this, options);
      }
    } finally {
      if (options.flowId && !opened) {
        void hass.callApi("DELETE", "config/config_entries/subentries/flow/" + options.flowId).catch(() => {});
      }
    }
    return false;
  }

  openEditor(item, options) {
    if (!options && (this.sourcesData?.entry_id || this.hass?.callApi)) {
      return this.openAccountContact("", {item, contactId: item?.id});
    }
    this.draft?.photo?.image?.close();
    this.draft = item
      ? {
        id: item.id, name: item.name, organization: item.organization || "",
        numbers: (item.numbers || []).map((n) => ({ raw: n.raw, label: n.label || "other",
          preferred: Boolean(n.preferred), number_id: n.number_id, private: Boolean(n.private) })),
        extension: item.extension || "", sip_uris: [...(item.sip_uris || [])],
        categories: [...(item.categories || [])], enabled: item.enabled !== false,
        share_override: item.share_override || "inherit",
      }
      : {
        id: "", name: options?.selected?.name || "", organization: "", numbers: [],
        extension: "", sip_uris: [], categories: [], enabled: true, share_override: "inherit",
      };
    // A photo change is sent with set_photo only when the contact is saved.
    const identity = item || options?.selected;
    this.draft.person = identity?.person || "";
    this.draft.previousPerson = this.draft.person;
    this.draft.selectedPersonId = this._hass?.states?.[this.draft.person]?.attributes?.id;
    this.draft.photo = { url: identity?.photo_url || "", source: identity?.photo_source,
      uploaded: identity?.photo_source === "custom" || Boolean(item?.photo),
      image: null, zoom: 1, remove: false, error: "" };
    const draft = this.draft;
    draft.options = options;
    draft.email = item?.email || "";
    draft.savedEmail = draft.email.trim();
    draft.mailboxes = new Map();
    draft.visibility = visibilityDraft(item, this.sourcesData?.settings?.manual_share_mode === "caller_id_only");
    draft.hadAudience = Boolean(item?.visible_to?.length);
    draft.ringtone = item?.ringtone_id || "";
    draft.revision = item?.revision;
    draft.baseline = contactBaseline(item);
    draft.links = [...(item?.account_links || [])];
    draft.previousLinks = [...draft.links];
    draft.accountIdentities = new Map(options?.accounts.map(row =>
      [row.subentry_id, row.person || ""]));
    draft.previousMobile = new Set(draft.numbers.filter(n => n.label === "cell" && n.number_id).map(n => n.number_id));

    draft.identityAccount = !item && options?.selected?.subentry_id;
    if (!draft.identityAccount) draft.original = this.contactSnapshot(draft);
    if (options?.selected && !draft.links.some(link => link.subentry_id === options.selected.subentry_id)) {
      draft.links.push({entry_id: options.entry_id, subentry_id: options.selected.subentry_id});
    }
    draft.accountMode = draft.links.length ? "link" : "contact";
    draft.accountExtension = "";
    if (draft.identityAccount) {
      draft.visibility.quick = false;
      draft.original = this.contactSnapshot(draft);
      draft.originalDetails = this.contactSnapshot(draft, false);
    }
    this.inheritIdentity(draft);
    if (options?.mobile || (!draft.numbers.length && !draft.links.length)) this.addNumber();
    this.editDialog.onclose = () => draft.photo.image?.close();
    this.renderEditor("");
    if (!this.editDialog.open) this.editDialog.showModal();
    if (options?.mobile) this.editDialog.querySelectorAll(".number-row input[type=text]").item(draft.numbers.length - 1)?.focus();
  }

  addNumber() {
    const draft = this.draft;
    draft.numbers.push({raw: "", label: "cell", preferred: false, automaticPrivacy: true});
  }

  inheritIdentity(draft) {
    if (draft.identityEdited || draft.previousPerson) return;
    const owner = draft.links.map(link => draft.options?.accounts.find(row => row.subentry_id === link.subentry_id))
      .find(row => row?.person);
    draft.person = owner?.person || "";
    draft.selectedPersonId = this._hass?.states?.[draft.person]?.attributes?.id;
  }

  async pickPhoto(file) {
    const photo = this.draft?.photo;
    if (!photo || !file) return;
    let image;
    try {
      image = await readImage(file);
    } catch {
      if (this.draft?.photo !== photo || !this.editDialog.open) return;
      photo.error = this.translate("The file could not be read as an image.");
      this.renderEditor("");
      return;
    }
    if (this.draft?.photo !== photo || !this.editDialog.open) return image.close();
    photo.image?.close();
    Object.assign(photo, { image, zoom: 1, remove: false, error: "" });
    this.renderEditor("");
  }

  identityHeader(nameField) {
    const t = (text) => this.translate(text);
    const draft = this.draft;
    const photo = draft.photo;
    const states = this._hass?.states || {};
    const attributes = states[draft.person]?.attributes;
    // Match the server's local photo sources. Never fetch a remote portrait while editing.
    const picture = attributes?.entity_picture;
    const localPicture = typeof picture === "string" &&
      (picture.startsWith("/api/image/serve/") || picture.startsWith("/local/")) ? picture : "";
    const personUrl = draft.person === draft.previousPerson && !photo.uploaded
      ? (photo.source === "person" ? photo.url : "") : localPicture;
    const folderUrl = photo.source === "folder" ? photo.url : "";
    const custom = !!photo.image || (photo.uploaded && !photo.remove);
    const automatic = personUrl
      ? this.fmt("Automatic (from {name})", {name: attributes?.friendly_name || draft.person})
      : t(folderUrl ? "Automatic (from the photo folder)" : "Automatic (no photo)");
    const url = custom ? photo.url : personUrl || folderUrl;
    let preview;
    let zoom = null;
    if (photo.image) {
      const canvas = h("canvas", { class: "photo", role: "img", "aria-label": t("Photo preview"), width: PREVIEW_SIDE, height: PREVIEW_SIDE });
      const draw = () => canvas.getContext("2d").drawImage(
        cropSquare(photo.image, { zoom: photo.zoom }), 0, 0, PREVIEW_SIDE, PREVIEW_SIDE);
      const input = h("input", {
        type: "range", min: 1, max: 4, step: 0.01, value: photo.zoom,
        oninput: () => { photo.zoom = Number(input.value); draw(); },
      });
      zoom = h("label", { class: "field" }, h("span", { textContent: t("Zoom") }), input);
      draw();
      preview = canvas;
    } else if (url) {
      preview = h("img", { class: "photo", src: url, alt: t("Photo preview") });
    } else {
      preview = h("div", {class: "photo initials", "aria-hidden": true, textContent: this.initials(draft.name)});
    }
    const file = h("input", {type: "file", hidden: true, accept: "image/*", "aria-label": t("Choose photo"),
      onchange: () => this.pickPhoto(file.files[0])});
    const mode = h("select", {class: "photo-mode", onchange: async () => {
      if (mode.value === "custom") {
        mode.value = "automatic";
        file.click();
        return;
      }
      mode.value = "custom";
      if (photo.uploaded && !await this.confirm(t("Remove the uploaded photo when you save?"), t("Remove photo"), true)) return;
      if (this.draft !== draft || !this.editDialog.open) return;
      photo.image?.close();
      Object.assign(photo, {image: null, remove: photo.uploaded, error: ""});
      this.renderEditor("");
      this.editDialog.querySelector(".photo-mode").focus();
    }}, h("option", {value: "automatic", textContent: automatic}),
      h("option", {value: "custom", textContent: t("Custom")}));
    mode.value = custom ? "custom" : "automatic";
    const ids = Object.keys(states).filter((key) => key.startsWith("person.")).sort();
    if (this.draft.person && !ids.includes(this.draft.person)) ids.push(this.draft.person);
    const person = h("select", {class: "person", onchange: () => {
      draft.identityEdited = true;
      draft.person = person.value;
      draft.selectedPersonId = states[person.value]?.attributes?.id;
      this.renderEditor("");
      this.editDialog.querySelector(".person").focus();
    } },
      h("option", { value: "", textContent: t("No person linked") }),
      ids.map((id) => {
        const label = states[id]?.attributes?.friendly_name;
        return h("option", { value: id, textContent: label ? `${label} (${id})` : id });
      }));
    person.value = this.draft.person;
    return h("div", {class: "identity"},
      h("div", {class: "identity-top"},
        h("div", {class: "photo-frame"}, preview),
        h("div", {class: "identity-fields"}, nameField,
          h("label", {class: "field"}, t("Home Assistant person"), person))),
      h("label", {class: "field"}, t("Photo"), mode), file,
      custom ? h("button", {type: "button", textContent: t("Change file"), onclick: () => file.click()}) : null,
      zoom, photo.error ? h("p", {role: "alert", class: "error", textContent: photo.error}) : null);
  }

  initials(name) {
    return name.trim().split(/\s+/).slice(0, 2).map(part => [...part][0]).join("").toUpperCase() || "?";
  }

  mailboxFields(draft, row) {
    const t = text => this.translate(text);
    const current = row.voicemail;
    const box = draft.mailboxes.get(row.subentry_id) || {
      row, enabled: current.enabled, transcribe: current.transcription_enabled,
      originalEmail: draft.savedEmail, send: current.has_recipient, toggled: false,
      delivery: "keep", sender: current.sender_id || "", remove: false,
    };
    draft.mailboxes.set(row.subentry_id, box);
    const check = (text, checked, change, disabled = false) => h("label", {class: "choice"},
      h("input", {type: "checkbox", checked, disabled, onchange: e => change(e.target.checked)}), text);
    const controls = h("div");
    box.refresh = () => {
      const email = draft.email.trim();
      const senders = draft.options.smtp_senders || [];
      const recipient = current.recipient || t("Unavailable recipient");
      // A linked mailbox may predate the contact or have a different SMTP
      // recipient. Repair a deleted link on Save without replacing a live target.
      const repair = current.recipient_missing && email && senders.length;
      const retarget = repair || box.toggled || email !== box.originalEmail;
      const legacy = current.has_recipient && !retarget && (!email || email !== current.recipient);
      const sending = box.send && (!!email || legacy);
      const senderChanged = box.sender !== (current.sender_id || "");
      box.delivery = !sending ? (current.has_recipient ? "off" : "keep")
        : legacy || (email === current.recipient && !senderChanged) ? "keep" : "contact";
      controls.replaceChildren();
      if (box.enabled) {
        controls.append(
          check(t("Send recordings by email"), sending, value => {
            box.send = value;
            box.toggled = true;
            box.remove = false;
            box.refresh();
            controls.querySelector("input")?.focus({preventScroll: true});
            this.updateConfigureLabels();
          }, !sending && (!email || !senders.length)),
          check(t("Transcribe new messages"), box.transcribe, value => {
            box.transcribe = value;
            this.updateConfigureLabels();
          }));
        if (legacy) controls.append(h("p", {class: "warn",
          textContent: this.fmt("Current recipient: {email}", {email: recipient})}));
        if (box.delivery === "off") controls.append(h("p", {class: "muted",
          textContent: t("Only email delivery stops. Voicemail stays on and keeps your messages.")}));
        if (!email && !sending) controls.append(h("p", {class: "muted",
          textContent: t("Add the contact's email address above to use it for voicemail.")}));
        if (!senders.length) controls.append(h("div", {class: "toolbar"},
          h("a", {href: "/config/integrations/add?domain=smtp", target: "_blank", rel: "noopener",
            textContent: t("Set up SMTP in Home Assistant")}),
          h("button", {type: "button", textContent: t("Refresh senders"), onclick: () => this.refreshSenders(draft)})));
        if (senders.length > 1 && sending && !legacy) {
          const selected = box.sender;
          const sender = h("select", {required: true, onchange: e => {
            box.sender = e.target.value;
            box.refresh();
            controls.querySelector("select")?.focus({preventScroll: true});
            this.updateConfigureLabels();
          }}, h("option", {value: "", textContent: t("Choose a sender")}),
            senders.map(s => h("option", {value: s.id, selected: s.id === selected, textContent: s.name})));
          controls.append(h("label", {class: "field"}, t("SMTP sender"), sender));
        }
      } else if (current.enabled) {
        controls.append(h("p", {class: "error", textContent: t("Disabling the mailbox permanently deletes its messages and settings.")}));
      }
      if (current.can_remove && current.recipient && (!box.enabled || box.delivery === "off"
          || (box.delivery === "contact" && email !== current.recipient))) {
        controls.append(check(this.fmt("Also remove {email} from SMTP", {email: recipient}), box.remove,
          value => { box.remove = value; }),
          h("p", {class: "warn", textContent: t("Before removing a recipient, check that no automations use it.")}));
      }
    };
    box.refresh();
    return h("fieldset", {class: "mailbox"},
      h("legend", {textContent: this.accountLabel(row)}),
      check(t("Voicemail"), box.enabled, value => { box.enabled = value; box.remove = false; box.refresh(); }), controls);
  }

  async refreshSenders(draft) {
    if (draft.loadingSenders || draft.saving) return;
    draft.loadingSenders = true;
    try {
      const options = await this.call("accounts", {include_voicemail: true});
      if (this.draft !== draft || !this.editDialog.open || draft.saving) return;
      draft.options.smtp_senders = options.smtp_senders || [];
      for (const box of draft.mailboxes.values()) box.refresh();
    } catch (error) {
      if (this.draft === draft && this.editDialog.open && !draft.saving) this.renderEditor(this.errorText(error));
    } finally {
      draft.loadingSenders = false;
    }
  }

  mailboxChanges(draft) {
    return [...draft.mailboxes.values()].filter(box => box.enabled !== box.row.voicemail.enabled
      || (box.enabled && (box.transcribe !== box.row.voicemail.transcription_enabled || box.delivery !== "keep")));
  }

  async checkMailboxes(draft, live) {
    const changes = this.mailboxChanges(draft);
    if (!changes.length) return true;
    const fail = code => {
      this.renderEditor(this.translate(MAILBOX_ERRORS[code]));
      return false;
    };
    let latest;
    try {
      latest = await this.call("accounts", {include_voicemail: true,
        ...(draft.id ? {contact_id: draft.id} : {})});
    } catch (error) {
      if (!live()) return false;
      if (MAILBOX_ERRORS[error?.code]) return fail(error.code);
      this.renderEditor(this.errorText(error));
      return false;
    }
    if (!live()) return false;
    if (draft.id && (!latest.contact || contactBaseline(latest.contact) !== draft.baseline)) {
      return fail("contact_changed");
    }
    for (const box of changes) {
      const row = latest.accounts.find(item => item.subentry_id === box.row.subentry_id);
      if (!row?.voicemail || row.voicemail.revision !== box.row.voicemail.revision ||
          (row.contact_id && row.contact_id !== draft.id)) return fail("contact_changed");
      if (box.enabled && box.transcribe && !row.voicemail.transcription_enabled &&
          row.voicemail.transcription_available === false) return fail("voicemail_transcription_unavailable");
    }
    if (draft.id) draft.revision = latest.contact.revision;
    return true;
  }

  async saveMailboxes(draft, live) {
    const failures = [];
    for (const box of this.mailboxChanges(draft)) {
      const row = box.row;
      const senders = draft.options.smtp_senders || [];
      const delivery = box.enabled ? box.delivery : "off";
      try {
        const result = await this.call("set_voicemail", {
          contact_id: draft.id, subentry_id: row.subentry_id, revision: row.voicemail.revision,
          enabled: box.enabled, transcription_enabled: box.enabled && box.transcribe,
          delivery, email: draft.email.trim(),
          sender_id: delivery === "contact" ? (senders.length === 1 ? senders[0].id : box.sender) : "",
          remove_previous: box.remove, confirm_delete: !box.enabled && row.voicemail.enabled,
        });
        if (!live()) return false;
        // A retry after another account or the photo fails must not repeat this operation.
        draft.options.accounts.find(account => account.subentry_id === row.subentry_id).voicemail = result.voicemail;
        draft.mailboxes.delete(row.subentry_id);
        if (result.removal_skipped) draft.removalSkipped = true;
      } catch (error) {
        if (!live()) return false;
        const reason = MAILBOX_ERRORS[error?.code];
        const message = this.fmt("Contact saved. Voicemail changes for {account} are incomplete.", {account: this.accountLabel(row)});
        failures.push(`${message} ${reason ? this.translate(reason) : this.errorText(error)}`);
      }
    }
    if (failures.length) {
      this.renderEditor(failures.join(" "));
      this.loadList({keep: true});
      return false;
    }
    return true;
  }

  accountFields(draft) {
    const options = draft.options;
    if (!options) return null;
    const t = text => this.translate(text);
    const links = draft.links;
    const accounts = options.accounts;
    const mode = (value, label) => h("label", {class: "choice"},
      h("input", {type: "radio", name: "account-mode", value, checked: draft.accountMode === value,
        onchange: () => {
          draft.accountMode = value;
          this.renderEditor("");
          this.editDialog.querySelector(".account-mode :checked")?.focus({preventScroll: true});
        }}), t(label));
    const body = [];
    if (options.mailboxUnavailable) body.push(h("p", {class: "warn", role: "status",
      textContent: t("Voicemail settings are unavailable. You can still edit the contact.")}));
    if (options.choices?.length && options.selected) {
      const choose = h("select", {onchange: () => this.openAccountContact(options.selected.subentry_id, {
        contactId: choose.value, choices: options.choices, mobile: options.mobile,
      })}, h("option", {value: "", textContent: t("New contact")}),
      options.choices.map(row => h("option", {value: row.id, textContent: [row.name, row.extension].filter(Boolean).join(" · ")})));
      choose.value = draft.id;
      body.push(h("label", {class: "field"}, t("Contact"), choose));
    }
    if (!links.length || draft.accountMode === "create") {
      body.push(h("div", {class: "account-mode"},
        !links.length && mode("contact", "Address book only"),
        mode("link", "Use an existing SIP account"),
        mode("create", "Create a new SIP account")));
    }
    if (draft.accountMode !== "contact" && draft.numbers.some(row => row.automaticPrivacy && row.private)) {
      body.push(h("p", {class: "notice", role: "status",
        textContent: t("New mobile numbers are hidden by default when linking an account. Clear the checkbox to share a number.")}));
    }
    const mobileIds = new Set(draft.numbers.filter(n => n.label === "cell" && n.raw.trim()).map(n => n.number_id));
    for (const link of links) {
      const row = accounts.find(account => account.subentry_id === link.subentry_id);
      const name = this.accountLabel(row);
      const missing = Object.entries(row?.usage || {}).reduce((count, [id, uses]) => count + (draft.enabled && mobileIds.has(id) ? 0 : uses), 0);
      body.push(h("div", {class: "linked-account"},
        h("strong", {textContent: name}),
        row && !row.enabled ? h("span", {class: "badge", textContent: t("Disabled")}) : null,
        missing ? h("p", {class: "warn", textContent: this.fmt("Forwarding rules with a missing mobile number: {count}", {count: missing})}) : null,
        h("div", {class: "toolbar"},
          row && draft.accountMode !== "create" ? h("button", {
            type: "button", "data-configure": name,
            onclick: () => this.contactChanged(draft) ? this.saveDraft(link.subentry_id) : this.configureLinked(draft, row),
          }) : null,
          h("button", {type: "button", textContent: t("Unlink from this contact"), "aria-label": `${t("Unlink from this contact")} · ${name}`,
            onclick: () => {
              draft.mailboxes.delete(link.subentry_id);
              draft.links = links.filter(value => value !== link);
              this.inheritIdentity(draft);
              if (!draft.links.length) draft.accountMode = "contact";
              this.renderEditor("");
            }}))));
    }
    if (draft.accountMode === "link") {
      const choices = accounts.filter(account => !links.some(link => link.subentry_id === account.subentry_id)
        && (!account.contact_id || account.contact_id === draft.id));
      if (choices.length) {
        const select = h("select", {onchange: () => {
          if (!select.value) return;
          links.push({entry_id: options.entry_id, subentry_id: select.value});
          this.inheritIdentity(draft);
          this.renderEditor("");
          this.editDialog.querySelector(".linked-account:last-of-type button")?.focus();
        }}, h("option", {value: "", textContent: t("Choose a SIP account")}),
        choices.map(row => h("option", {value: row.subentry_id, textContent: this.accountLabel(row)})));
        body.push(h("label", {class: "field"}, t(links.length
          ? "Link an existing account" : "Choose an existing SIP account"), select));
      } else if (!links.length) {
        body.push(h("p", {class: "muted", textContent: t("No unlinked SIP accounts are available.")}));
      }
      if (links.length) body.push(h("button", {type: "button", textContent: t("Create a new SIP account"), onclick: () => {
        draft.accountMode = "create";
        this.renderEditor("");
        this.editDialog.querySelector(".new-extension")?.focus();
      }}));
    } else if (draft.accountMode === "create") {
      const hint = h("p", {class: "muted", id: "extension-hint"});
      const explain = () => {
        const number = draft.accountExtension.trim();
        hint.textContent = /^\d+$/.test(number)
          ? this.fmt("Dial {number} to call this person.", {number})
          : t("Enter the number people will dial to call this person, for example 418.");
      };
      const extension = h("input", {class: "new-extension", type: "text", inputmode: "numeric",
        dir: "ltr", value: draft.accountExtension, "aria-describedby": "extension-hint", autocomplete: "off",
        oninput: () => { draft.accountExtension = extension.value; explain(); }});
      explain();
      body.push(h("label", {class: "field"}, t("Extension number"), extension), hint,
        h("p", {class: "muted", textContent: t("The next step shows the username and password for the phone. You can edit both before saving.")}));
    }
    const help = draft.accountMode === "create" ? ""
      : links.length ? "Set up phones and forwarding in the SIP account. Unlinking keeps the account."
      : draft.accountMode === "contact" ? "Save the contact without creating a phone account."
      : "Choose the SIP account that belongs to this person. Linking it keeps the existing phone settings.";
    return h("fieldset", {class: "accounts"}, h("legend", {textContent: t("SIP accounts")}), body,
      help ? h("p", {class: "muted", textContent: t(help)}) : null);
  }

  contactSnapshot(draft, includeIdentity = true) {
    return JSON.stringify([draft.name.trim(), draft.email.trim(), draft.organization.trim(), draft.extension.trim(), draft.sip_uris,
      draft.categories, draft.share_override, includeIdentity && draft.person,
      draft.links, draft.visibility.quick,
      draft.visibility.mode, visibleTo(draft.visibility), draft.ringtone,
      draft.numbers.filter(n => n.raw.trim()).map(n => [n.raw.trim(), n.label, n.preferred, n.number_id, n.private])]);
  }

  contactChanged(draft) {
    return (!draft.id && !draft.identityAccount) || !!draft.photo.image || draft.photo.remove || draft.original !== this.contactSnapshot(draft)
      || this.mailboxChanges(draft).length > 0;
  }

  updateConfigureLabels() {
    const text = this.translate(this.contactChanged(this.draft) ? "Save and configure SIP account" : "Configure SIP account");
    for (const button of this.editDialog.querySelectorAll("[data-configure]")) {
      button.textContent = text;
      button.setAttribute("aria-label", `${text} · ${button.dataset.configure}`);
    }
  }

  async configureLinked(draft, row) {
    if (this.editDialog.open) this.editDialog.close();
    try {
      await this.accountForm({entryId: draft.options.entry_id, subentryId: row.subentry_id,
        accountLabel: this.accountLabel(row), settingsUrl: INTEGRATION_URL + "?search=" + encodeURIComponent(row.name)});
    } catch {
      this.say(this.translate("The account editor could not be opened."));
    }
    this.loadList({ keep: true });
    this.loadSources();
  }

  renderEditor(error) {
    const t = (text) => this.translate(text);
    const draft = this.draft;
    if (!draft) return;
    const field = (label, control) => h("label", { class: "field" }, h("span", { textContent: label }), control);
    const name = h("input", { type: "text", value: draft.name, oninput: () => {
      draft.name = name.value;
      const preview = this.editDialog.querySelector(".initials");
      if (preview) preview.textContent = this.initials(name.value);
    } });
    const email = h("input", {type: "email", dir: "ltr", autocomplete: "off", maxlength: "254", value: draft.email,
      oninput: () => {
        draft.email = email.value;
        for (const box of draft.mailboxes.values()) {
          box.remove = false;
          box.refresh();
        }
        this.updateConfigureLabels();
      }});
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
    const privateOnly = h("p", {class: "muted", textContent:
      [t("All numbers are hidden. To share a number, clear its checkbox and choose who can find it in Phonebook."),
        draft.links.length && t("Linked extensions keep their own visibility and favorites settings.")].filter(Boolean).join(" ")});
    const disabledHelp = h("p", {class: "muted", textContent:
      t("Disabled contacts stay saved but no longer identify callers or appear in phone directories.")});

    const numbers = draft.numbers.map((entry, index) => {
      // Only untouched, newly added numbers follow mode and label changes.
      if (entry.automaticPrivacy) entry.private = draft.accountMode !== "contact" && entry.label === "cell";
      const labels = LABELS.includes(entry.label) ? LABELS : [...LABELS, entry.label];
      const raw = h("input", {
        type: "text", dir: "ltr", inputmode: "tel", value: entry.raw, "aria-label": t("Number"),
        placeholder: t("Number"), autocomplete: "off",
        oninput: () => { entry.raw = raw.value; },
      });
      const label = h("select", {
        "aria-label": t("Label"), onchange: () => {
          entry.label = label.value;
          if (draft.options) {
            this.renderEditor("");
            this.editDialog.querySelectorAll(".number-row select").item(index)?.focus();
          }
        },
      }, labels.map((value) => h("option", { value, textContent: LABELS.includes(value) ? t(LABEL_TEXT[value]) : value })));
      label.value = entry.label;
      const preferred = h("input", {
        type: "checkbox", name: "preferred", checked: entry.preferred, "aria-label": t("Preferred"),
        onchange: () => {
          draft.numbers.forEach((other, i) => { other.preferred = preferred.checked && i === index; });
          for (const box of this.editDialog.querySelectorAll('input[name="preferred"]')) {
            if (box !== preferred) box.checked = false;
          }
        },
      });
      const remove = h("button", {
        type: "button", textContent: t("Remove"), "aria-label": t("Remove number"),
        onclick: () => {
          draft.numbers.splice(index, 1);
          this.renderEditor("");
        },
      });
      const count = draft.links.reduce((sum, link) => sum + (draft.options?.accounts.find(
        row => row.subentry_id === link.subentry_id)?.usage?.[entry.number_id] || 0), 0);
      const privacy = h("input", {type: "checkbox", checked: entry.private,
        onchange: () => { entry.private = privacy.checked; entry.automaticPrivacy = false; }});
      return h("div", { class: "number-row" }, raw, label,
        h("label", {class: "choice"}, preferred, t("Preferred")),
        draft.options ? h("label", {class: "choice"}, privacy, t("Hide this number from Phonebook and exports")) : null, remove,
        count ? h("span", {class: "usage", textContent: this.fmt("Forwarding rules using this number: {count}", {count})}) : null);
    });

    let emptyAfterSplit = false;
    const visibility = this.visibilityFields(draft.visibility, draft.options?.accounts ?? null, () => {
      this.updateConfigureLabels();
      const empty = emptyAfterSplit || missingAudience(draft.visibility);
      for (const button of this.editDialog.querySelectorAll("[data-configure], .buttons .primary")) button.disabled = empty;
    });
    const sound = this.soundPicker(draft.ringtone, v => { draft.ringtone = v; });
    const unlinked = h("p", {class: "notice", role: "status"});
    const privacyHelp = h("p", {class: "muted", textContent: t("Hidden numbers stay out of Phonebook and exports. Caller ID and call forwarding still work.")});
    const refreshQuick = () => {
      privacyHelp.hidden = !draft.numbers.some(row => row.private && row.raw.trim());
      const blank = !draft.numbers.some(row => row.raw.trim()) && !draft.extension.trim() &&
        !draft.sip_uris.some(uri => uri.trim());
      const split = draft.previousLinks.some(old => !draft.links.some(link => link.subentry_id === old.subentry_id));
      emptyAfterSplit = split && !draft.links.length && blank && draft.accountMode === "contact";
      unlinked.hidden = !split;
      unlinked.textContent = t(emptyAfterSplit
        ? "To save this contact separately, add a number or link another account. The extension and voicemail stay active."
        : "Only the link is removed. The account, phones and voicemail stay in place.");
      const onlyPrivate = !this.hasPublicNumber(draft) && draft.numbers.some(row => row.private && row.raw.trim());
      privateOnly.hidden = !draft.enabled || !onlyPrivate;
      disabledHelp.hidden = draft.enabled;
      visibility.node.hidden = blank && draft.accountMode !== "contact";
      visibility.refresh(!draft.enabled || onlyPrivate);
    };
    this.editDialog.onchange = refreshQuick;
    this.editDialog.oninput = event => {
      if (event.target.type === "text") refreshQuick();
    };
    const errorBox = error ? h("p", {role: "alert", class: "error"}, error,
      error === t(MAILBOX_ERRORS.voicemail_transcription_unavailable)
        ? [h("br"), t("Reconfigure > Voicemail transcription"), h("br"),
          h("a", {class: "button", href: INTEGRATION_URL, target: "_blank", rel: "noopener",
            textContent: t("Open VoIP Stack settings")})] : null) : "";
    const account = draft.options?.selected;
    const title = draft.id ? t("Edit contact")
      : account && draft.links.some(link => link.subentry_id === account.subentry_id)
        ? `${t("Contact details")} · ${account.extension || this.accountLabel(account)}` : t("Add contact");
    const mailboxAccounts = draft.links
      .map(link => draft.options?.accounts.find(row => row.subentry_id === link.subentry_id))
      .filter(row => row?.voicemail);
    const accounts = this.accountFields(draft);
    const compact = mailboxAccounts.length && draft.accountMode === "link" && !accounts.querySelector(".warn,.badge");
    this.editDialog.replaceChildren(
      h("h2", { id: "edit-title", textContent: title }),
      this.identityHeader(field(t("Name"), name)),
      field(t("Email address"), email),
      mailboxAccounts.length > 1 ? h("p", {class: "muted",
        textContent: t("Changing this private address updates email delivery for all checked mailboxes. Clearing it stops email delivery.")}) : "",
      h("fieldset", {}, h("legend", { textContent: t("Numbers") }), numbers,
        numbers.length && (draft.links.length || numbers.length > 1) ? h("p", {class: "muted", textContent: t("Tap to call the preferred number. Without a preference, a single linked SIP account takes priority. Hold to choose another number. Follow Me works either way.")}) : null,
        draft.options && numbers.length ? privacyHelp : null,
        h("button", {
          type: "button", textContent: t("Add number"),
          onclick: () => { this.addNumber(); this.renderEditor(""); this.editDialog.querySelectorAll(".number-row input[type=text]").item(draft.numbers.length - 1)?.focus(); },
        })),
      compact ? h("details", {class: "extra", open: !!draft.linksOpen,
        ontoggle: event => { draft.linksOpen = event.target.open; }},
        h("summary", {textContent: t("SIP accounts")}), accounts) : accounts || "", unlinked,
      ...mailboxAccounts.map(row => this.mailboxFields(draft, row)),
      visibility.node, privateOnly, disabledHelp,
      h("details", {class: "extra", open: draft.moreOpen ?? (!draft.options || !!(draft.organization || draft.categories.length || draft.ringtone)),
        ontoggle: event => { draft.moreOpen = event.target.open; }},
        h("summary", {textContent: t("More contact details")}),
        field(t("Organization"), organization), field(t("Labels (comma separated)"), categories),
        ...(sound ? [field(t("Ringtone"), sound),
          h("p", {class: "muted", textContent: t("Use this sound when this person calls.")})] : []),
        (draft.links.length || draft.accountMode === "create") && !extension.value && !sip.value ? null :
        h("details", {class: "extra", open: draft.routeOpen ?? !!(extension.value || sip.value),
        ontoggle: event => { draft.routeOpen = event.target.open; }},
        h("summary", {textContent: t("Short number or SIP address")}),
        h("p", {class: "muted", textContent: t(draft.accountMode === "contact"
          ? "Optional. Assign a short number to call this contact or enter a SIP address. This does not create an account."
          : "Leave these two fields empty unless the contact needs a separate route. Set each account's extension in its own settings.")}),
        field(t("Extension"), extension), field(t("SIP URI"), sip))),
      errorBox,
      h("div", { class: "buttons" },
        h("button", { type: "button", textContent: t("Cancel"), onclick: () => this.editDialog.close() }),
        h("button", { type: "button", class: "primary", textContent: t(draft.accountMode === "create" ? "Review phone login" : "Save"), onclick: () => this.saveDraft() })),
    );
    refreshQuick();
    if (error) this.editDialog.querySelector('[role="alert"]')?.scrollIntoView({block: "nearest"});
  }

  async saveDraft(configureAccount) {
    const draft = this.draft;
    if (!draft || draft.saving) return;
    if (!this.editDialog.querySelector('input[type="email"]').reportValidity()) return;
    const sender = this.editDialog.querySelector(".mailbox select:invalid");
    if (sender && !sender.reportValidity()) return;
    if (!draft.options?.smtp_senders?.length && this.mailboxChanges(draft).some(box => box.enabled && box.delivery === "contact")) {
      this.renderEditor(this.translate(MAILBOX_ERRORS.smtp_unavailable));
      return;
    }
    if (missingAudience(draft.visibility)) return;
    if (draft.accountMode === "link" && !draft.links.length) {
      this.renderEditor(this.translate("Choose a SIP account"));
      return;
    }
    if (draft.accountMode === "create" && !/^\d+$/.test(draft.accountExtension.trim())) {
      this.renderEditor(this.translate("Enter a numeric extension for the SIP account."));
      return;
    }
    draft.saving = true;
    const connection = this.connection;
    const live = () => this.editDialog.open && this.draft === draft && this.connection === connection;
    this.editDialog.inert = true;
    try {
      const active = new Set(draft.numbers.filter(n => draft.enabled && n.label === "cell" && n.raw.trim()).map(n => n.number_id));
      const lost = draft.previousLinks.reduce((count, link) => {
        const row = draft.options?.accounts.find(account => account.subentry_id === link.subentry_id);
        const kept = draft.links.some(other => other.subentry_id === link.subentry_id);
        return count + Object.entries(row?.usage || {}).reduce((sum, [id, uses]) =>
          sum + (draft.previousMobile.has(id) && (!kept || !active.has(id)) ? uses : 0), 0);
      }, 0);
      if (lost && (!await this.confirm(this.fmt("This will leave {count} forwarding rules without a mobile number.", {count: lost}),
        this.translate("Continue"), true) || !live())) return;
      const disabling = this.mailboxChanges(draft).filter(box => !box.enabled);
      if (disabling.length && (!await this.confirm(this.fmt(
        "Disable voicemail for {accounts}? This permanently deletes all messages, settings and PINs for these mailboxes.",
        {accounts: disabling.map(box => this.accountLabel(box.row)).join(", ")}),
        this.translate("Disable voicemail"), true) || !live())) return;
      await this.saveContact(draft, live, configureAccount);
    } finally {
      draft.saving = false;
      this.editDialog.inert = false;
    }
  }

  async saveContact(draft, live, configureAccount) {
    const hass = this.hass;
    const contact = {
      name: draft.name.trim(),
      email: draft.email.trim(),
      person: draft.person,
      organization: draft.organization.trim(),
      numbers: draft.numbers
        .filter((n) => n.raw.trim())
        .map((n) => ({ raw: n.raw.trim(), label: n.label, preferred: n.preferred,
          ...(draft.options ? {number_id: n.number_id || "", private: n.private} : {}) })),
      extension: draft.extension.trim(),
      sip_uris: draft.sip_uris.map((uri) => uri.trim()).filter(Boolean),
      categories: draft.categories,
      enabled: draft.enabled,
      share_override: draft.visibility.mode === "selected" ? "share"
        : draft.visibility.changed ? draft.visibility.mode : draft.share_override,
      ...(draft.hadAudience || visibleTo(draft.visibility).length ? {visible_to: visibleTo(draft.visibility)} : {}),
      ...(draft.options ? {account_links: draft.links, quick_dial: draft.visibility.quick, ringtone_id: draft.ringtone} : {}),
    };
    if (draft.id) contact.id = draft.id;
    const standalone = draft.identityAccount && !draft.id &&
      draft.links.some(link => link.subentry_id === draft.identityAccount);
    const identityOnly = standalone && draft.accountMode === "link" && !draft.photo.image &&
      draft.originalDetails === this.contactSnapshot(draft, false) && !this.mailboxChanges(draft).length;
    // Only newly linked accounts can transfer an independently edited identity.
    const added = draft.links.map(link => link.subentry_id)
      .filter(id => !draft.previousLinks.some(old => old.subentry_id === id));
    const previous = Object.fromEntries(added.map(id => [id, draft.accountIdentities.get(id)]));
    const conflict = added.some(id => previous[id] && previous[id] !== draft.person &&
      (!standalone || id !== draft.identityAccount || draft.links.length > 1));
    if (conflict) {
      const message = draft.person ? this.fmt(
        "Use {name} for all linked SIP accounts? This replaces their previous person assignments.",
        {name: this._hass?.states?.[draft.person]?.attributes?.friendly_name || draft.person})
        : this.translate("Remove person assignments from all linked SIP accounts?");
      if (!await this.confirm(message, this.translate("Continue")) || !live()) return;
    }
    let saved;
    try {
      if (!await this.checkMailboxes(draft, live) || !live()) return;
      const result = await this.call("save", { contact,
        ...(added.length ? {previous_identities: previous} : {}),
        ...(standalone ? {identity_account_id: draft.identityAccount} : {}),
        ...(identityOnly ? {identity_only: true} : {}),
        ...(conflict ? {confirm_person_change: true} : {}),
        ...(draft.id || standalone ? {previous_person: draft.previousPerson} : {}),
        ...(draft.revision ? {previous_revision: draft.revision} : {}),
        ...(draft.selectedPersonId ? { selected_person_id: draft.selectedPersonId } : {}),
        ...(draft.accountMode === "create" ? {create_account: {extension: draft.accountExtension.trim()}} : {}),
      });
      if (!live()) {
        if (result?.flow_id) void hass.callApi("DELETE", "config/config_entries/subentries/flow/" + result.flow_id).catch(() => {});
        return;
      }
      if (result?.flow_id) {
        if (!await this.accountForm({flowId: result.flow_id}) || !live()) return;
        draft.id = result.contact_id;
        draft.accountMode = "link";
        const refreshed = await this.editorAccounts({contact_id: draft.id});
        if (!live()) return;
        draft.options = refreshed;
        saved = refreshed.contact;
        draft.links = saved.account_links;
      } else {
        saved = result?.contact;
      }
    } catch (error) {
      if (!live()) return;
      if (error?.code === "contact_changed") this.loadList({ keep: true });
      this.renderEditor(error?.code === "invalid_email" ? this.translate(MAILBOX_ERRORS.invalid_email) : this.errorText(error));
      return;
    }
    // A retry after a failed photo upload updates this contact, never adds another.
    draft.id = saved?.id || draft.id;
    draft.revision = saved?.revision;
    draft.baseline = contactBaseline(saved);
    if (saved?.numbers) draft.numbers = saved.numbers;
    draft.previousPerson = contact.person;
    draft.previousLinks = [...draft.links];
    // Pending edits retain their own baseline until each account is saved.
    draft.savedEmail = contact.email;
    if (!await this.saveMailboxes(draft, live)) return;
    const photo = draft.photo;
    if (photo.image || photo.remove) {
      const data = photo.image
        ? jpegBase64(cropSquare(photo.image, { zoom: photo.zoom }))
        : null;
      try {
        await this.call("set_photo", { contact_id: draft.id, data });
      } catch (error) {
        if (!live()) return;
        this.renderEditor(`${this.translate("The contact was saved, but the photo was not.")} ${this.errorText(error)}`);
        this.loadList({ keep: true });
        return;
      }
    }
    if (!live()) return;
    this.editDialog.close();
    this.say(this.translate(draft.removalSkipped
      ? "Contact saved. The previous recipient was kept in SMTP." : "Contact saved."));
    if (configureAccount) {
      const row = draft.options.accounts.find(account => account.subentry_id === configureAccount);
      if (row) return this.configureLinked(draft, row);
    }
    this.loadList({ keep: true });
    this.loadSources();
  }

  // -- import tab -------------------------------------------------------------------------------

  resetImport() {
    // A previous connection's file or confirmation cannot authorize a write.
    this.begin("preview");
    this.imp = {
      mode: "merge", format: "", content: "", name: "", preview: null,
      error: "", notice: "", busy: false, committing: false, result: null, publish: true, quick: false,
    };
    this.confirmDialog?.close();
    if (this.fileInput) this.fileInput.value = "";
    this.renderImport();
  }

  buildImportTab() {
    const t = (text) => this.translate(text);
    this.fileInput = h("input", {
      type: "file", accept: ".vcf,.csv,.json,text/vcard,text/csv,application/json", onchange: () => this.pickFile(),
    });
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
      h("span", {}, h("strong", { textContent: t(label) }), h("br"), h("span", { class: "muted", textContent: t(hint) })));
    this.importBox = h("div");
    this.sections.import.append(
      h("p", { textContent: t("Choose a vCard (.vcf), CSV or VoIP Stack JSON file to preview it before importing.") }),
      h("label", { class: "field" }, h("span", { textContent: t("Contact file") }), this.fileInput),
      h("details", {}, h("summary", {textContent: t("File formats and limits")}),
        h("p", {class: "muted", textContent: t("Use a CSV from VoIP Stack, Google Contacts or Outlook. Each file can contain up to 5,000 entries and 3 MiB of data.")}),
        h("p", {class: "muted", textContent: t("VoIP Stack resizes embedded vCard photos and removes logos, sounds and keys.")})),
      h("fieldset", {}, h("legend", { textContent: t("Import mode") }),
        mode("merge", "Merge", "Add new contacts, update matches and keep contacts missing from the file."),
        mode("replace", "Replace manual contacts", "Remove every contact added or imported here, then import this file.")),
      h("p", {class:"muted", textContent:t("Synced address books and SIP accounts stay unchanged.")}),
      this.importBox,
    );
  }

  async pickFile() {
    if (this.imp.committing) return;
    const file = this.fileInput.files?.[0];
    // Choosing or clearing a file invalidates every earlier read and preview
    // immediately, even while the next file is still being read.
    const token = this.begin("preview");
    const connection = this.connection;
    Object.assign(this.imp, {
      preview: null, result: null, error: "", notice: "", format: "", content: "", name: "", busy: Boolean(file), publish: true, quick: false,
    });
    this.renderImport();
    if (!file) return;
    const format = /\.json$/i.test(file.name) ? "json" : /\.csv$/i.test(file.name) ? "csv" : "vcf";
    if (format !== "vcf" && file.size > MAX_IMPORT_BYTES) return this.rejectLargeFile();
    let content;
    try {
      content = await file.text();
      if (!this.live("preview", token, connection)) return;
      if (format === "vcf") {
        const shrunk = await shrinkVcardPhotos(content);
        if (!this.live("preview", token, connection)) return;
        if (utf8Size(shrunk) <= MAX_IMPORT_BYTES) {
          content = shrunk;
        } else {
          content = stripVcardMedia(content);
          this.imp.notice = this.translate("Photos are left out: with them the file is larger than 3 MiB.");
        }
      }
    } catch {
      if (!this.live("preview", token, connection)) return;
      this.imp.busy = false;
      this.imp.error = this.translate("The file could not be read.");
      this.fileInput.value = "";
      this.renderImport();
      return;
    }
    if (utf8Size(content) > MAX_IMPORT_BYTES) return this.rejectLargeFile();
    Object.assign(this.imp, { format, content, name: file.name });
    this.runPreview();
  }

  rejectLargeFile() {
    this.imp.busy = false;
    this.imp.error = this.translate("The file is larger than 3 MiB, even without embedded photos. Split it into smaller files.");
    this.fileInput.value = "";
    this.renderImport();
  }

  setMode(mode) {
    if (this.imp.busy) return;
    this.imp.mode = mode;
    if (this.imp.content) this.runPreview();
    else this.renderImport();
  }

  async runPreview(warning = "") {
    const token = this.begin("preview");
    const connection = this.connection;
    const { format, content, mode } = this.imp;
    this.imp.busy = true;
    this.imp.error = warning;
    this.imp.preview = null;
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

  renderImport() {
    if (!this.importBox) return;
    const t = (text) => this.translate(text);
    const { preview, error, busy, result, notice } = this.imp;
    this.fileInput.disabled = this.imp.committing;
    for (const radio of this.modeRadios || []) {
      radio.disabled = busy;
      radio.checked = radio.value === this.imp.mode;
    }
    const parts = [];
    if (this.imp.mode === "replace" && !result) {
      parts.push(h("p", {class:"notice warn", textContent:t("Replacing contacts also removes their private numbers and links to SIP accounts. Check your forwarding rules first.")}));
    }
    if (error) parts.push(h("p", { role: "alert", class: "error", textContent: error }));
    if (notice && !error) parts.push(h("p", { role: "status", class: "notice", textContent: notice }));
    if (busy) parts.push(h("p", { class: "muted", textContent: t("Loading...") }));
    if (preview) parts.push(...this.renderPreview(preview));
    if (result) parts.push(this.renderResult(result));
    this.importBox.replaceChildren(...parts);
  }

  importVisibility() {
    const t = text => this.translate(text);
    const quickHelp = h("p", {id:"import-quick-help", class:"muted", "aria-live":"polite"});
    const visible = h("input", {type:"checkbox", checked:this.imp.publish, disabled:this.imp.busy,
      "aria-describedby":"import-sharing-help"});
    const quick = h("input", {type:"checkbox", checked:this.imp.quick, "aria-describedby":"import-quick-help"});
    const shortcut = h("label", {class:"choice"}, quick, t("Also add to favorites"));
    const update = () => {
      shortcut.hidden = !visible.checked;
      this.imp.publish = visible.checked;
      if (!visible.checked) quick.checked = false;
      quick.disabled = this.imp.busy || !visible.checked;
      this.imp.quick = quick.checked;
      quickHelp.hidden = !visible.checked;
      quickHelp.textContent = t(quick.checked
        ? "Each new contact gets its own Dashboard tile and a place in the call menu and ESP favorites."
        : "Leave this off to find contacts in Phonebook without adding a Dashboard tile for each one.");
    };
    visible.onchange = quick.onchange = update;
    update();
    return h("fieldset", {class:"import-visibility"},
      h("legend", {textContent:t(this.imp.mode === "replace" ? "Contacts from the file" : "New contacts")}),
      h("label", {class:"choice"}, visible, t("List the new contacts in everyone's phonebook")),
      h("p", {id:"import-sharing-help", class:"muted", textContent:t("When off, only administrators can browse these contacts. Caller identification still works.")}),
      shortcut, quickHelp);
  }

  renderPreview(preview) {
    const t = (text) => this.translate(text);
    const report = importSummary(preview, this.imp.mode);
    const { counts } = report;
    const summary = report.compare
      ? "New {new} · Updates {updates} · Duplicates {duplicates} · Conflicts {conflicts} · Errors {errors}"
      : "New {new} · Matches {matches} · Conflicts {conflicts} · Errors {errors}";
    const parts = [h("h2", {textContent:t("Preview")}),
      h("p", { "aria-live": "polite", textContent: this.fmt(summary, counts) })];
    if (this.imp.mode === "merge" && counts.matches) {
      parts.push(h("p", {class:"muted", textContent:t("Matches use the contact ID or the same name and phone number. Existing contacts keep their visibility, favorites, private numbers and account links.")}));
    }
    if (preview.visibility_options && report.importable && (counts.new || this.imp.mode === "replace")) {
      parts.push(this.importVisibility());
    }
    if (!report.importable && !counts.conflicts && !counts.errors && !preview.references?.length && !preview.suggestions?.length) {
      parts.push(h("p", {class:"muted", textContent:t("No changes to import.")}));
    }
    if (report.warnReplace && report.importable) {
      parts.push(h("p", { class: "notice warn", textContent: t(REPLACE_WARNING) }));
    }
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
        h("ul", {}, preview.errors.map((text) => h("li", { textContent: t(text) })))));
    }
    if (report.rows.length) {
      parts.push(this.previewTable("Manual", report.rows, ({ contact, status, match }) =>
        h("tr", {},
          h("td", { textContent: contact.name || contact.organization || contact.id }),
          h("td", { dir: "ltr", textContent: this.summary(contact, true) }),
          h("td", {},
            h("span", { class: status === "Conflict" ? "badge warn" : "badge", textContent: t(status) }),
            match?.existing_name ? h("div", { class: "muted", textContent: match.existing_name }) : null))));
    }
    if (preview.references?.length) {
      const totals = { matched: 0, changed: 0, missing: 0 };
      for (const reference of preview.references) totals[reference.status]++;
      parts.push(
        h("h2", { textContent: t("Managed destinations") }),
        h("p", { class: "muted", textContent: t("Import only changes manual contacts. VoIP Stack JSON can also restore missing media and automation destinations separately.") }),
        h("p", { textContent: this.fmt("Matched {matched} · Changed {changed} · Missing {missing}", totals) }),
        this.previewTable("Managed destinations", preview.references, (item) => this.renderReference(item, preview)));
    }
    if (preview.suggestions?.length) {
      parts.push(h("p", {class: "notice", textContent: t("Review the suggested extensions separately. No account is created or linked automatically.")}));
      if (!report.importable) parts.push(this.suggestions(preview.suggestions));
    }
    let label = t("Import");
    if (counts.conflicts === 1) label = t("Import without 1 conflicting contact");
    if (counts.conflicts > 1) label = this.fmt("Import without {count} conflicting contacts", { count: counts.conflicts });
    parts.push(h("button", {
      type: "button", class: "primary", textContent: label, disabled: this.imp.busy || !report.importable,
      onclick: () => this.commitImport(preview, report),
    }));
    return parts;
  }

  renderReference(item, preview) {
    const t = (text) => this.translate(text);
    const settings = item.record?.settings || {};
    const details = [
      this.summary(item, true),
      settings.media_player,
      settings.timeout != null && this.fmt("Timeout {seconds} s", { seconds: settings.timeout }),
      settings.fallback_destination && this.fmt("Fallback destination {destination}", { destination: settings.fallback_destination }),
    ].filter(Boolean);
    const canCreate = this.imp.format === "json" && item.can_create === true && item.status === "missing" &&
      ["automation", "media"].includes(item.kind) && item.record?.kind === item.kind;
    return h("tr", {},
      h("td", {}, item.name, h("div", { class: "muted", textContent: t(CONTACT_TYPES[item.kind] || item.kind) })),
      h("td", {}, details.map((detail) => h("div", { dir: "auto", textContent: detail }))),
      h("td", {},
        h("span", {
          class: item.status === "matched" ? "badge ok" : "badge warn",
          textContent: t(REFERENCE_STATUS[item.status] || item.status),
        }),
        canCreate ? h("button", {
          type: "button", textContent: t("Add call destination"), disabled: this.imp.busy,
          "aria-label": `${t("Add call destination")} ${item.name}`,
          onclick: () => this.createDestination(item, preview),
        }) : null));
  }

  async createDestination(item, preview) {
    const imp = this.imp;
    if (imp.busy || imp.preview !== preview) return;
    imp.busy = imp.committing = true;
    imp.error = imp.notice = "";
    this.renderImport();
    const ok = await this.confirm(
      this.fmt("Create {name} in VoIP Stack? This adds the call destination only. Set up any Home Assistant automation separately.", { name: item.name }),
      this.translate("Add call destination"),
    );
    if (imp !== this.imp) return;
    if (ok) {
      try {
        await this.call("create_destination", { reference: item.record });
        if (imp !== this.imp) return;
        this.loadList({ keep: true });
        this.loadSources();
        imp.notice = this.translate("Call destination added.");
        imp.committing = false;
        return this.runPreview();
      } catch (error) {
        if (imp !== this.imp) return;
        imp.error = this.errorText(error);
      }
    }
    imp.busy = imp.committing = false;
    this.renderImport();
  }

  previewTable(label, rows, renderRow) {
    const t = (text) => this.translate(text);
    const body = h("tbody");
    const columns = ["Name", "Destination", "Status"].map((name) => h("th", { scope: "col", textContent: t(name) }));
    const progress = h("span", { class: "muted" });
    const more = h("button", { type: "button", disabled: this.imp.busy, textContent: t("Load more") });
    const footer = h("div", { class: "toolbar" }, progress, more);
    let shown = 0;
    const append = () => {
      const page = rows.slice(shown, shown + PREVIEW_ROWS);
      body.append(...page.map(renderRow));
      shown += page.length;
      footer.hidden = shown === rows.length;
      progress.textContent = this.fmt("Showing the first {shown} of {total} contacts.", { shown, total: rows.length });
    };
    more.onclick = append;
    append();
    return h("div", { class: "table-wrap" },
      h("table", { "aria-label": t(label) }, h("thead", {}, h("tr", {}, columns)), body), footer);
  }

  suggestions(entries) {
    const t = text => this.translate(text);
    return this.previewTable("Suggested extensions", entries, hint => h("tr", {},
      h("td", {textContent: hint.name}), h("td", {textContent: hint.extension}),
      h("td", {}, h("button", {type: "button", textContent: t("Review account"),
        onclick: () => this.reviewAccount(hint)}))));
  }

  async reviewAccount(hint) {
    const token = this.begin("accounts");
    const connection = this.connection;
    const imp = this.imp;
    try {
      const options = await this.editorAccounts(hint.contact ? {contact_id: hint.contact} : {});
      if (!this.live("accounts", token, connection) || imp !== this.imp) return;
      if (hint.contact && options.contact?.id !== hint.contact) throw new Error("This contact has changed. Reopen it.");
      const taken = options.accounts.find(a => a.extension === hint.extension);
      this.openEditor(options.contact, options);
      const draft = this.draft;
      if (!options.contact) draft.name = hint.name;
      if (!taken) {
        draft.accountMode = "create";
        draft.accountExtension = hint.extension;
      } else if (!taken.contact_id && !draft.links.length) {
        draft.accountMode = "link";
      }
      this.renderEditor("");
      this.editDialog.querySelector("h2").after(h("p", {class: "notice", textContent: taken
        ? this.fmt("Extension {number} is already assigned to {name}. Check the account before linking.", {
          number: hint.extension, name: taken.name})
        : this.fmt("Suggested extension {number}. You can create it or choose another account.", {number: hint.extension})}));
    } catch (error) {
      if (this.live("accounts", token, connection)) this.say(this.errorText(error));
    }
  }

  renderResult(result) {
    const parts = [h("p", { textContent: this.fmt("Added {added}, updated {updated}, removed {removed}.", result) })];
    if ((result.skipped || []).length) {
      const label = result.skipped.length === 1
        ? this.translate("Skipped 1 conflicting contact") + " ·"
        : this.fmt("Skipped {count} conflicting contacts:", { count: result.skipped.length });
      parts.push(h("p", { textContent: `${label} ${result.skipped.join(", ")}` }));
    }
    if (result.suggestions?.length) parts.push(this.suggestions(result.suggestions));
    return h("div", { role: "status" }, parts);
  }

  async commitImport(preview, report) {
    const imp = this.imp;
    if (!preview || imp.preview !== preview || imp.busy || !report.importable) return;
    const t = (text) => this.translate(text);
    imp.busy = imp.committing = true;
    imp.error = "";
    this.renderImport();
    const release = () => { imp.busy = imp.committing = false; this.renderImport(); };
    if (imp.mode === "replace") {
      let existing;
      try {
        existing = (await this.call("list", { source_id: MANUAL, offset: 0, limit: 1 })).total;
      } catch (error) {
        if (imp !== this.imp) return;
        imp.error = this.errorText(error);
        release();
        return;
      }
      if (imp !== this.imp) return;
      const ok = await this.confirm(
        (report.warnReplace ? t(REPLACE_WARNING) + " " : "") +
        this.fmt("Replace mode removes {count} existing manual contacts and imports the contacts in this file. Continue?", { count: existing })
          + (this.sourcesData?.entry_id ? " " + t("This also removes their private numbers and account links.") : ""),
        t("Replace"), true,
      );
      if (imp !== this.imp) return;
      if (!ok) { release(); return; }
    }
    const payload = { contacts: preview.contacts, mode: imp.mode };
    if (preview.visibility_options) Object.assign(payload, {publish: imp.publish, quick_dial: imp.publish && imp.quick});
    if (preview.revision != null) payload.revision = preview.revision;
    if (report.counts.conflicts) payload.skip_conflicts = true;
    try {
      const result = await this.call("import_commit", payload);
      if (imp !== this.imp) return;
      if (preview.suggestions) result.suggestions = preview.suggestions;
      // An in-flight preview of the file just imported must not come back.
      this.begin("preview");
      Object.assign(imp, { preview: null, content: "", name: "", error: "", notice: "", result });
      this.fileInput.value = "";
      this.loadList({ keep: true });
      this.loadSources();
    } catch (error) {
      if (imp !== this.imp) return;
      imp.error = this.errorText(error);
      if (error?.code === "namespace_conflict" || error?.code === "preview_changed") {
        imp.committing = false;
        // Reconfirm the refreshed preview explicitly, including in replace mode.
        return this.runPreview(imp.error);
      }
    }
    release();
  }

  // -- sources tab -------------------------------------------------------------------------------

  buildSourcesTab() {
    const t = (text) => this.translate(text);
    this.espBox = h("div", { class: "notice" });
    this.sourcesBox = h("div");
    this.recipientsBox = h("div");
    this.homeRegion = h("input", { type: "text", dir: "ltr", maxlength: "8", autocomplete: "off",
      "aria-describedby": "region-hint", oninput: () => { this.settingsDirty = true; } });
    this.photoFolder = h("input", { type: "text", dir: "ltr", maxlength: "64", autocomplete: "off", "aria-describedby": "folder-hint",
      oninput: () => { this.settingsDirty = true; } });
    this.espReserve = h("input", {
      type: "number", min: "0", max: String(ESP_RESERVE_MAX), step: "1", "aria-describedby": "reserve-hint",
      oninput: () => { this.settingsDirty = true; },
    });
    this.settingsNote = h("p", { class: "muted", "aria-live": "polite" });
    this.sections.sources.append(
      h("h2", { textContent: t("CardDAV address books") }),
      h("p", { textContent: t("A source is an address book that VoIP Stack reads from a CardDAV server. Edit names and numbers in the original address book, then choose Sync now.") }),
      h("div", { class: "toolbar" },
        h("a", { class: "button", href: INTEGRATION_URL, onclick: navigate, textContent: t("Add address book") }),
        h("span", { class: "muted", textContent: t("Add and edit connections in VoIP Stack settings.") })),
      this.sourcesBox,
      this.recipientsBox,
      h("form", {
        class: "settings",
        onsubmit: (event) => { event.preventDefault(); this.saveSettings(); },
      },
      h("h2", { textContent: t("Settings") }),
      h("label", { class: "field" }, h("span", { textContent: t("Home region") }), this.homeRegion),
      h("p", { id: "region-hint", class: "muted", textContent: t("Use a two-letter country code such as IT or DE to match callers without an international prefix. Dialed numbers stay unchanged.") }),
      h("label", { class: "field" }, h("span", { textContent: t("Local photo folder") }), this.photoFolder),
      h("p", { id: "folder-hint", class: "muted", textContent: t("For example, enter photos and put 205.jpg in config/voip_stack/photos for extension 205. A unique name also works. Leave blank to disable.") }),
      h("label", { class: "field" }, h("span", { textContent: t("ESP static contact reserve") }), this.espReserve),
      h("p", { id: "reserve-hint", class: "muted", textContent: this.fmt("Set aside 0 to {max} slots for contacts stored in the ESP firmware. A larger reserve leaves less room for shared contacts.", { max: ESP_RESERVE_MAX }) }),
      this.espBox,
      h("button", { type: "submit", class: "primary", textContent: t("Save settings") }),
      this.settingsNote),
    );
  }

  async loadRecipients() {
    const token = this.begin("recipients");
    const connection = this.connection;
    const live = () => this.live("recipients", token, connection);
    const t = text => this.translate(text);
    const remove = async (recipient, button) => {
      if (!await this.confirm(this.fmt("Remove {email} from SMTP? Check that no automations use this recipient.",
        {email: recipient.email}), t("Remove from SMTP"), true) || !live()) return;
      button.disabled = true;
      try {
        await this.call("remove_recipient", {recipient_id: recipient.id});
      } catch (error) {
        if (live()) this.say(error?.code === "contact_changed" ? t("Contacts changed. Refresh and retry.") : this.errorText(error));
      }
      if (live()) this.loadRecipients();
    };
    try {
      const {unused_recipients: unused} = await this.call("accounts", {include_voicemail: true});
      if (!live()) return;
      const open = this.recipientsBox.querySelector("details")?.open;
      this.recipientsBox.replaceChildren();
      if (!unused?.length) return;
      this.recipientsBox.append(h("details", {class: "extra", open},
        h("summary", {textContent: t("SMTP recipients no longer used by voicemail")}),
        unused.map(recipient => h("div", {class: "toolbar"},
          h("span", {textContent: [recipient.name, recipient.email].filter(Boolean).join(" · ")}),
          h("button", {type: "button", class: "danger", textContent: t("Remove from SMTP"),
            "aria-label": `${t("Remove from SMTP")} · ${recipient.email}`,
            onclick: e => remove(recipient, e.currentTarget)})))));
    } catch (error) {
      if (live()) this.recipientsBox.replaceChildren(h("p", {class: "error", textContent: this.errorText(error)}));
    }
  }

  renderSources() {
    if (!this.sourcesBox) return;
    const t = (text) => this.translate(text);
    const data = this.sourcesData;
    if (!data) {
      this.espBox.hidden = true;
      this.sourcesBox.replaceChildren(this.sourcesError
        ? h("p", { role: "alert", class: "error", textContent: this.sourcesError })
        : h("p", { class: "muted", textContent: t("Loading...") }));
      return;
    }
    const esp = data.esp;
    const warnings = data.warnings || [];
    const warning = (code) => h("p", { class: "warn", textContent: t(WARNINGS[code] || code) });
    this.espBox.hidden = !esp;
    if (esp) this.espBox.replaceChildren(
      h("strong", { textContent: this.espSummary(esp) }),
      h("p", { class: "muted", textContent: this.fmt("{budget} slots for address book contacts · {reserve} reserved for static contacts", esp) }),
      h("p", { textContent: t("The estimate uses 64 slots per ESP phone. This limit only affects the phone's directory. The PBX keeps all contacts.") }),
      ...(esp.left_out?.length ? [h("p", { class: "muted", textContent: this.fmt("{count} shared address book contacts exceed the ESP limit.", { count: esp.left_out.length }) })] : []),
      ...warnings.filter((code) => code === "esp_budget_exhausted").map(warning),
    );
    const sources = data.sources;
    this.sourcesBox.replaceChildren(
      sources.length > 1 && h("p", { textContent: t("Use ↑ and ↓ to change the order. For the same caller number, manual contacts take priority, then address books from top to bottom.") }),
      sources.length ? h("ul", { class: "list" }, sources.map((source, index) => this.renderSource(source, index, sources))) : h("p", { class: "muted", textContent: t("No address books") }),
      h("p", { class: "muted", textContent: this.fmt("{count} address book contacts are shared with desk phones.", { count: data.shared_count }) }),
      ...warnings.filter((code) => !esp || code !== "esp_budget_exhausted").map(warning),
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
      status.count === 1 ? t("1 contact") : this.fmt("{count} contacts", { count: status.count ?? 0 }),
      status.last_success ? this.fmt("Last sync {time}", { time: this.when(status.last_success) }) : t("Never synced"),
    ].filter(Boolean).join(" · ");
    return h("li", { class: "row", "data-id": source.id },
      h("div", { class: "main" },
        h("strong", { textContent: source.title || source.id }),
        h("span", { class: "muted", textContent: detail }),
        h("div", { class: "badges" },
          sources.length > 1 && h("span", { class: "badge", textContent: this.fmt("Priority {position}", { position: index + 1 }) }),
          h("span", { class: state === "error" ? "badge warn" : "badge", textContent: t(STATES[state] || state || "Idle") }),
          h("span", { class: "badge", textContent: t(SHARING[source.share_mode] || source.share_mode) }),
          source.share_mode === "categories" && source.share_categories?.length > 0 &&
            h("span", { class: "muted", textContent: source.share_categories.join(", ") })),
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
  :host { display:block; box-sizing:border-box; padding:clamp(12px, 3vw, 24px); color:var(--primary-text-color) }
  main { max-width:64rem; margin:auto; container-type:inline-size }
  [hidden] { display:none!important }
  p, li { overflow-wrap:anywhere }
  h1 { margin:0 0 16px }
  h2 { margin:16px 0 8px }
  input, select { box-sizing:border-box; padding:10px; font:inherit; color:inherit; background:var(--card-background-color, transparent); border:1px solid var(--divider-color, #888); border-radius:6px }
  input, select, button, a.button { min-width:0; max-width:100% }
  input[type=checkbox], input[type=radio] { flex:none; width:20px; height:20px; padding:0; margin:0 }
  button, a.button { display:inline-flex; align-items:center; box-sizing:border-box; min-height:44px; padding:0 16px; font:inherit; cursor:pointer; color:inherit; text-decoration:none; background:var(--card-background-color, transparent); border:1px solid var(--divider-color, #888); border-radius:6px }
  button:disabled { opacity:.5; cursor:default }
  button.primary { background:var(--primary-color); color:var(--text-primary-color, #fff); border-color:var(--primary-color) }
  button.danger { color:var(--error-color, #b00020) }
  [role=tablist] { display:flex; gap:8px; margin-bottom:16px; border-bottom:1px solid var(--divider-color, #888) }
  .tab { border:0; border-bottom:3px solid transparent; border-radius:0; background:none }
  .tab[aria-selected=true] { border-bottom-color:var(--primary-color); font-weight:600 }
  .contact-search { width:100%; min-height:44px }
  .contact-search::placeholder { color:var(--secondary-text-color); opacity:1 }
  .category-filters { display:flex; gap:6px; flex-wrap:wrap; margin-block:12px }
  .category-filters:empty, .bulk-sound:empty { display:none }
  .category-filters button { justify-content:space-between; flex:auto; gap:8px; padding:6px 10px; text-align:start; overflow-wrap:anywhere }
  .category-filters button[aria-pressed=true] { border-color:var(--primary-color); background:color-mix(in srgb,var(--primary-color) 12%,transparent); font-weight:600 }
  .category-filters span { font-variant-numeric:tabular-nums; color:var(--secondary-text-color) }
  .bulk-sound { display:flex; gap:8px; flex-wrap:wrap; max-width:100% }
  .bulk-actions small { flex:1 1 100% }
  .guide, .extra { border-bottom:1px solid var(--divider-color,#888); margin-block:6px }
  summary { cursor:pointer; padding-block:12px; font-weight:500; overflow-wrap:anywhere }
  .guide p, .dialog p { margin:4px 0 10px; font-size:.94em; line-height:1.4 }
  .directory-heading { font-size:1.05rem; font-weight:600 }
  .row .actions { min-width:0; max-width:55% }
  .row .actions > * { min-width:0; overflow-wrap:anywhere }
  .row .actions select { text-overflow:ellipsis }
  .toolbar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:8px 0 }
  .filters select { flex:1 1 11rem }
  .list { list-style:none; margin:8px 0; padding:0 }
  .row { display:flex; gap:12px; align-items:center; padding:10px 0; border-bottom:1px solid var(--divider-color, #888) }
  .avatar { width:40px; height:40px; border-radius:50%; object-fit:cover; flex:none }
  .identity-top { display:grid; grid-template-columns:min(34%,8.5rem) minmax(0,1fr); gap:12px; margin-block:8px }
  .identity-fields { display:grid; gap:8px; min-width:0 }
  .identity-fields .field { margin:0; min-width:0; overflow-wrap:anywhere }
  .photo-frame { position:relative }
  .photo { position:absolute; inset:0; width:100%; height:100%; border-radius:12px; object-fit:contain }
  .initials {
    display:grid; place-items:center; box-sizing:border-box; font-size:1.6rem; font-weight:500;
    background:color-mix(in srgb,var(--primary-color,#039be5) 14%,var(--card-background-color,Canvas));
    border:1px solid color-mix(in srgb,var(--primary-color,#039be5) 32%,transparent);
  }
  .identity .field :is(input, select) { width:100%; min-width:0; box-sizing:border-box }
  .row .main { flex:1; display:flex; flex-direction:column; gap:4px; min-width:0; overflow-wrap:anywhere }
  .row .actions { display:flex; flex-wrap:wrap; gap:8px; align-items:center }
  .contact-grid {
    display:grid; grid-template-columns:minmax(0,1.45fr) repeat(3,minmax(0,1fr)) minmax(100px,.65fr); gap:10px;
    align-items:center; overflow-wrap:anywhere;
  }
  .column-labels { padding-block:8px; font-size:.9em; font-weight:600; color:var(--secondary-text-color);
    border-bottom:1px solid var(--divider-color,#888) }
  .contact-name { display:flex; align-items:center; gap:8px }
  .contact-grid > * { min-width:0 }
  .contact-grid .actions { max-width:100%; gap:4px }
  .contact-grid :is(button, a.button, select), .bulk-actions button { padding:6px 10px; overflow-wrap:anywhere; text-align:start }
  .contact-grid :is(.contact-quick, .contact-visibility) > small { display:none; color:var(--secondary-text-color) }
  ha-icon { flex:none; --mdc-icon-size:20px; width:20px; height:20px }
  ha-icon[icon="mdi:star"] { color:var(--amber-color,#e4a300) }
  .contact-grid :is(.quick-button,.visibility-button) { width:100%; gap:6px; justify-content:center }
  .contact-grid .actions :is(button,a.button) { justify-content:center; width:44px; border:0 }
  .contact-grid .badges .badge:first-child { border:0; color:var(--secondary-text-color); padding-inline:0 }
  .favorites .choice { align-items:center; min-height:40px; cursor:pointer }
  .favorites .choice input { position:absolute; opacity:0; z-index:1; cursor:pointer }
  .favorites .choice:focus-within { outline:2px solid var(--primary-color) }
  .favorites .choice:has(:checked) ha-icon[icon="mdi:star-outline"],
  .favorites .choice:has(:not(:checked)[type=checkbox]) ha-icon[icon="mdi:star"] { display:none }
  .dialog fieldset:disabled { opacity:.65 }
  .favorites .choice small { margin-inline-start:auto; text-align:end }
  .favorites select { width:100% }
  .favorites p:empty { display:none }
  .spacer { display:inline-block; width:20px; flex:none }
  .badges { display:flex; flex-wrap:wrap; gap:6px }
  .badge { display:inline-block; padding:2px 8px; font-size:.85em; border:1px solid var(--divider-color, #888); border-radius:12px }
  .badge.ok { border-color:var(--success-color, #2e7d32); color:var(--success-color, #2e7d32) }
  .badge.warn { border-color:var(--warning-color, #ed6c02); color:var(--warning-color, #ed6c02) }
  .muted { color:var(--secondary-text-color) }
  .error { color:var(--error-color, #b00020) }
  .warn { color:var(--warning-color, #ed6c02) }
  .notice { margin:8px 0; padding:8px 12px; border:1px solid var(--divider-color, #888); border-radius:6px }
  .toast { margin:0 0 8px }
  .field { display:flex; flex-direction:column; gap:4px; margin:8px 0 }
  .field.inline { flex-direction:row; align-items:center; gap:8px }
  .import-visibility { padding:8px 14px; border:1px solid var(--divider-color, #888); border-radius:8px }
  .import-visibility .choice { font-weight:500; align-items:center; min-height:32px; margin:4px 0 }
  .import-visibility p { margin:0 0 10px 28px; font-size:.94em }
  .choice { display:flex; gap:8px; align-items:flex-start; margin:6px 0 }
  fieldset { min-width:0; border:1px solid var(--divider-color, #888); border-radius:6px; margin:8px 0 }
  .number-row { display:flex; gap:6px 12px; align-items:center; flex-wrap:wrap; margin:6px 0 }
  .number-row input[type=text] { flex:1 1 11rem; min-width:0 }
  .number-row + .number-row, .linked-account + .linked-account { border-top:1px solid var(--divider-color, #888); padding-top:10px }
  .number-row .choice { align-items:center; min-height:40px; margin:0 }
  .usage { flex-basis:100%; color:var(--secondary-text-color) }
  .linked-account, .accounts, label, legend { overflow-wrap:anywhere; min-width:0 }
  .linked-account .muted { margin:4px 0 }
  .mailbox .choice, .account-mode .choice { align-items:center; min-height:36px }
  .account-mode .choice { margin:2px 0; cursor:pointer }
  .account-mode .choice:has(:checked) { font-weight:500 }
  .mailbox > .choice { font-weight:500 }
  .mailbox > div { margin-inline-start:28px }
  .mailbox a { color:var(--primary-color,LinkText) }
  .mailbox .toolbar, .extra .toolbar { overflow-wrap:anywhere }
  .dialog :is(input, select, button, legend) { max-width:100% }
  .dialog :is(button, select) { min-height:42px; overflow-wrap:anywhere }
  .dialog .toolbar button { flex:1 1 auto }
  .dialog .visibility .choice { margin-block:10px; align-items:center }
  .dialog .visibility .choice small { margin-inline-start:auto; text-align:end }
  .dialog .visibility select { width:100% }
  .dialog .visibility ha-selector { display:block; min-width:0; margin-top:12px }
  .dialog .extension-chip { padding:6px 12px; border-radius:20px; text-align:start }
  .dialog .visibility p { margin-block:8px }
  .dialog h2 { overflow-wrap:anywhere }
  .dialog .buttons { position:sticky; bottom:-16px; background:var(--card-background-color,Canvas); padding-block:10px; border-top:1px solid var(--divider-color,#888) }
  .dialog { scroll-padding-bottom:72px }
  .dialog.account-dialog { max-width:42rem }
  .dialog ha-form { display:block; min-width:0 }
  .table-wrap { overflow-x:auto; margin:8px 0 }
  table { width:100%; table-layout:fixed; border-collapse:collapse }
  th, td { overflow-wrap:anywhere; padding:6px 8px; text-align:start; vertical-align:top; border-bottom:1px solid var(--divider-color, #888) }
  td button { display:flex; margin-top:6px; padding:4px 8px }
  .dialog { box-sizing:border-box; max-width:34rem; width:calc(100% - 24px); color:var(--primary-text-color); background:var(--card-background-color, Canvas); border:1px solid var(--divider-color, #888); border-radius:8px }
  .buttons { display:flex; flex-wrap:wrap; justify-content:flex-end; gap:8px; margin-top:16px }
  .settings { margin-top:24px }
  @container (max-width:42rem) {
    .tab { justify-content:center; padding:0 4px; flex:auto; overflow-wrap:anywhere }
    .filters select { flex-basis:9rem }
    .row { flex-wrap:wrap; gap:8px }
    .row .actions { flex-basis:100%; justify-content:flex-end; max-width:100% }
    .category-filters { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,8.5rem),1fr)) }
    .category-filters button { padding-inline:8px }
    .column-labels { display:none }
    .row.contact-grid { grid-template-columns:repeat(2,minmax(0,1fr)); gap:6px 8px; align-items:start; padding-block:12px }
    .contact-grid :is(.contact-name,.contact-number) { grid-column:1/-1 }
    .contact-grid:has(.actions):not(:has(.actions select)) .contact-name { grid-row:1; padding-inline-end:52px; min-height:44px }
    .contact-grid:has(.actions > :nth-child(2)) .contact-name { padding-inline-end:100px }
    .contact-grid .actions:not(:has(select)) { grid-column:2; grid-row:1; display:flex; justify-self:end; width:auto }
    .contact-grid .actions:has(select) { grid-column:1/-1 }
    .contact-actions > :last-child:nth-child(3):not([hidden]) { grid-column:1/-1 }
    .contact-grid .contact-name .main { flex-flow:row wrap; gap:4px 8px; align-items:center }
    .contact-grid .actions { display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,8rem),1fr)); width:100% }
    .contact-grid .actions :is(button,a,select) { justify-content:center; text-align:center; width:100% }
    .contact-grid :is(.contact-quick, .contact-visibility) > small { display:block; margin-bottom:4px }
    .spacer { display:none }
    th, td { padding:6px 3px }
    td .badge { padding:2px 4px }
    td button { font-size:.9em; padding-inline:3px }
  }
  @container (max-width:32rem) {
    .contact-actions { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); align-items:stretch }
    .contact-actions > :is(button, a.button) { justify-content:center; text-align:center; overflow-wrap:anywhere; padding:5px 6px; font-size:.94em }
    th { font-size:.9em }
    td .muted { font-size:.88em }
    th:first-child { width:27% }
    th:nth-child(2) { width:36% }
  }
  @media (max-width:32rem) {
    .number-row { flex-wrap:wrap }
    .number-row input[type=text] { flex-basis:100% }
  }
`;

if (!customElements.get("voip-stack-contacts")) {
  customElements.define("voip-stack-contacts", ContactsPanel);
}
