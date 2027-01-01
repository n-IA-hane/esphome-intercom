// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/** The favorites of one account, in the order the server lists them for its phones. */
const VERSION = new URL(import.meta.url).searchParams.get("v") || "dev";
const { publicDialTarget, publicDisplayName, publicDisplayAddress } =
  await import(`./voip-stack-card-model.js?v=${encodeURIComponent(VERSION)}`);

const PAGE = 50;

// Both the sensor and account projection distinguish address book records
// and configured destinations from system entries and monitored phones.
export function inPhonebook(row) {
  return row?.enabled !== false && !!(row?.metadata?.contact_source ||
    row?.metadata?.directory_destination || row?.metadata?.quick_dial === false);
}

function isPhone(row) {
  return ["sip_account", "browser", "esphome"].includes(row.metadata?.endpoint_kind);
}

function isInternal(row) {
  const source = row.metadata?.contact_source;
  return source === "internal" || (!source && (inPhonebook(row) || isPhone(row)));
}

// Each mounted phone owns one request at a time. A Dashboard also supplies
// its embedded phone, so transfer and direct calls see one account snapshot.
export class AccountDirectory {
  constructor(changed) {
    this.changed = changed;
    this.disconnected = () => { this.offline = true; this.release(); changed(); };
    this.ready = () => { this.offline = false; this.release(); changed(); };
  }

  release() {
    const previous = this.scope;
    this.scope = null;
    clearTimeout(previous?.undoTimer);
    previous?.unsubscribe?.();
  }

  reset() {
    this.connection?.removeEventListener?.("disconnected", this.disconnected);
    this.connection?.removeEventListener?.("ready", this.ready);
    this.release();
    this.connection = null;
    this.offline = false;
  }

  // Favorites and private rows belong to one account. The same destination
  // stays available when that account's list is refreshed.
  static offers(scope, target) {
    if (target?.quickKey) return !!scope?.quick?.items.some(item => item.key === target.quickKey);
    return !!target?.id && !!scope?.contacts.some(row => row.id === target.id);
  }

  static bookRows(rows, scope) {
    return rows.filter(row => row && isPhone(row)
      ? scope?.quick && row.enabled !== false && (row.metadata.endpoint_id || row.id) !== scope.endpoint
      : inPhonebook(row)).map(row => scope?.links?.has(row.id) && isPhone(row)
        ? {...row, metadata:{...row.metadata, linked_contact_id:scope.links.get(row.id)}} : row);
  }

  // Photos are scoped to this account's favorites, never the public roster.
  static favoritePhotos(quick) {
    return new Map((quick?.items || []).filter(item => item.kind === "contact" && item.photo_url)
      .map(item => [item.id, item.photo_url]));
  }

  // Resolve only published rows. A number is an explicit choice, even when
  // the contact also has a primary number, an extension or a SIP address.
  static ordered(rows, quick) {
    if (!quick) return null;
    const allowed = new Map(rows.map(row => [row.id, row]));
    const ordered = [];
    for (const item of quick.items) {
      const source = allowed.get(item.id);
      if (!source || source.enabled === false) continue;
      const phone = item.kind === "sip_account";
      if (phone && !isPhone(source)) continue;
      const row = {...source, quickKey:item.key, quickLabel:item.label, quickPhone:phone};
      if (phone) row.endpoint_id = item.endpoint_id || source.metadata.endpoint_id || source.id;
      if (!isInternal(source) && item.number) {
        if (!contactNumbers(source).some(value => routeKey(value) === routeKey(item.number))) continue;
        Object.assign(row, {number:item.number, extension:"", sip_uri:""});
      }
      ordered.push(row);
    }
    return ordered;
  }

  sync(hass, version, endpoint) {
    if (version == null || !endpoint || !hass?.callWS) { this.reset(); return null; }
    if (this.connection !== hass.connection) {
      this.reset();
      this.connection = hass.connection;
      this.connection?.addEventListener?.("disconnected", this.disconnected);
      this.connection?.addEventListener?.("ready", this.ready);
    }
    if (this.offline || this.connection?.connected === false) {
      this.release();
      return null;
    }
    const user = hass.user?.id;
    if (this.scope?.endpoint !== endpoint || this.scope.user !== user) {
      this.release();
      this.scope = this.account({endpoint, user, connection:hass.connection});
    }
    if (this.scope.version !== version) {
      // A phone registered or a contact changed. Keep the rows on screen
      // until the new list of the same account replaces them.
      this.scope.version = version;
      void this.load(hass, this.scope, version);
    }
    return this.scope;
  }

  account(identity) {
    const scope = {...identity, contacts:[]};
    scope.revoke = () => {
      if (this.scope !== scope) return;
      this.release();
      this.scope = Object.assign(this.account(identity), {version:scope.version, ready:false});
      this.changed();
    };
    return scope;
  }

  async load(hass, scope, version) {
    let response;
    try {
      response = await hass.callWS({type:"voip_stack/phonebook/for_account", endpoint_id:scope.endpoint, include_quick:true});
    } catch { /* Leave only the common sensor rows available. */ }
    if (scope !== this.scope || version !== scope.version) return;
    const ready = response?.account_directory === version && Array.isArray(response?.contacts);
    if (!ready && scope.ready) {
      // A newer list is already on its way. Without an answer, the account
      // can no longer be confirmed.
      if (!response) scope.revoke();
      return;
    }
    scope.ready = ready;
    scope.contacts = ready ? response.contacts.filter(row => row && row.enabled !== false) : [];
    scope.links = ready && response.links ? new Map(Object.entries(response.links)) : undefined;
    const quick = ready && Array.isArray(response.quick?.items) ? response.quick : undefined;
    if (!scope.busy && JSON.stringify(quick) !== JSON.stringify(scope.quick)) {
      clearTimeout(scope.undoTimer);
      scope.undo = null;
      scope.quick = quick;
    }
    if (scope.quick && !scope.changeQuick) {
      scope.changeQuick = (action, keys, t) => this.changeQuick(hass, scope, action, keys, t);
      if (scope.connection?.subscribeMessage) void this.watch(hass, scope);
    }
    this.changed();
  }

  async watch(hass, scope) {
    try {
      const unsubscribe = await scope.connection.subscribeMessage(({revision}) => {
        if (scope !== this.scope || revision === scope.quick.revision) return;
        if (scope.busy) scope.pendingRevision = revision;
        else void this.refreshQuick(hass, scope);
      }, {type:"voip_stack/phonebook/watch_quick", endpoint_id:scope.endpoint});
      if (this.scope === scope) scope.unsubscribe = unsubscribe;
      else unsubscribe();
    } catch (error) {
      if (error?.code === "unauthorized" || error?.code === "not_loaded") scope.revoke();
    }
  }

  async refreshQuick(hass, scope) {
    const request = scope.refresh = {};
    let response;
    try {
      response = await hass.callWS({type:"voip_stack/phonebook/for_account",
        endpoint_id:scope.endpoint, include_quick:true});
    } catch { /* Revoke a scope that can no longer be confirmed. */ }
    if (this.scope !== scope || scope.refresh !== request) return;
    scope.refresh = null;
    if (response?.account_directory !== scope.version || !Array.isArray(response.quick?.items)) {
      scope.revoke();
      return;
    }
    clearTimeout(scope.undoTimer);
    scope.undo = null;
    scope.quick = response.quick;
    this.changed();
  }

  async changeQuick(hass, scope, action, keys, t) {
    if (scope !== this.scope || scope.busy || scope.refresh) return;
    const previous = scope.quick;
    const deadline = Date.now() + 20000;
    scope.busy = true;
    scope.error = "";
    this.changed();
    try {
      const {quick} = await hass.callWS({type:"voip_stack/phonebook/set_quick", endpoint_id:scope.endpoint,
        revision:previous.revision, action, keys});
      if (scope !== this.scope) return;
      scope.quick = quick;
      clearTimeout(scope.undoTimer);
      scope.undo = null;
      if (action === "add" || action === "remove") {
        // Leave time for the return trip inside the server's 30-second window.
        const undo = () => {
          if (scope.undo === undo && scope.quick === quick && Date.now() < deadline) {
            void this.changeQuick(hass, scope, previous.custom ? "undo" : "reset", [], t);
          }
        };
        if (Date.now() < deadline) {
          scope.undo = undo;
          scope.undoTimer = setTimeout(() => {
            if (scope !== this.scope || scope.undo !== undo) return;
            scope.undo = null;
            this.changed();
          }, deadline - Date.now());
        }
      }
    } catch (error) {
      if (scope !== this.scope) return;
      if (["unauthorized","not_loaded"].includes(error?.code)) { scope.revoke(); return; }
      const conflict = error?.code === "phonebook_changed";
      scope.error = conflict ? "Contacts changed. Refresh and retry." : "Could not save favorites. Try again.";
      if (conflict) await this.refreshQuick(hass, scope);
    } finally {
      scope.busy = false;
      if (scope === this.scope) {
        if (scope.pendingRevision && scope.pendingRevision !== scope.quick.revision) void this.refreshQuick(hass, scope);
        scope.pendingRevision = null;
        this.changed();
      }
    }
  }
}

function element(tag, className = "", text) {
  const node = document.createElement(tag);
  node.className = className;
  if (text) node.textContent = text;
  if (tag === "button") node.type = "button";
  return node;
}

function favoritesTitle(account, t) {
  return account.name ? t("Favorites of {name}").replace("{name}", () => account.name) : t("Favorites");
}

function favoritesNotice(account, t) {
  const notice = element("div", "favorites-notice");
  notice.setAttribute("role", "status");
  if (account.undo) {
    const undo = element("button", "", t("Undo"));
    undo.onclick = account.undo;
    undo.disabled = !!account.busy;
    notice.append(t("Favorites updated."), " ", undo);
  } else {
    notice.textContent = t("Each star changes only this number for that account.");
  }
  return notice;
}

// Both gears use the settings panel of the mounted phone. Keep its controls
// in place through unrelated HA updates and build the list only when opened.
export function renderQuickContacts(panel, account, t, browse) {
  const quick = account?.quick;
  panel.hidden = !quick;
  if (!quick) {
    if (panel.quick) {
      panel.replaceChildren();
      panel.quick = panel.ontoggle = null;
      panel.open = false;
    }
    return;
  }
  if (panel.quick !== quick) {
    // A watch update can arrive while a different client is editing the list.
    // Never submit an old order against a newer revision.
    if (!panel.inert && panel.querySelector(".quick-order:not([hidden])")) {
      account.error = "Contacts changed. Refresh and retry.";
    }
    panel.quick = quick;
    const summary = element("summary", "", favoritesTitle(account, t));
    const note = element("p", "", t("All phones on this SIP account share these favorites."));
    const add = element("button", "", t("Add to favorites"));
    add.onclick = browse;
    const error = element("p");
    error.setAttribute("role", "alert");
    const list = element("ol");
    const changes = element("div", "quick-order");
    const cancel = element("button", "", t("Cancel"));
    const save = element("button", "", t("Save"));
    changes.append(cancel, save);
    changes.hidden = true;
    const notice = favoritesNotice(account, t);
    panel.replaceChildren(summary, note, notice, add, error, list, changes);
    panel.ontoggle = () => {
      if (!panel.open || list.childElementCount) return;
      // Reorder only the displayed rows. Dialing continues to use the last
      // confirmed account list until the single replacement succeeds.
      const update = () => {
        const rows = [...list.children];
        const dirty = rows.some((row, i) => row.quickKey !== quick.items[i].key);
        changes.hidden = !dirty;
        add.disabled = dirty;
        notice.inert = dirty;
        for (const row of rows) {
          row.up.disabled = !row.previousElementSibling;
          row.down.disabled = !row.nextElementSibling;
          row.removeButton.disabled = dirty;
        }
        account.error = error.textContent = "";
      };
      const move = (row, target) => {
        if (!target || row === target || account.quick !== quick || account.busy) return;
        const down = row.compareDocumentPosition(target) & Node.DOCUMENT_POSITION_FOLLOWING;
        const focused = panel.getRootNode().activeElement;
        list.insertBefore(row, down ? target.nextElementSibling : target);
        update();
        if (focused && row.contains(focused)) {
          (focused.disabled ? (down ? row.up : row.down) : focused).focus({preventScroll:true});
        }
      };
      quick.items.forEach((item, index) => {
        const row = element("li");
        row.quickKey = item.key;
        const name = [item.name, item.label].filter(Boolean).join(" · ");
        const action = (label, icon, run, disabled = false) => {
          const button = element("button", "", icon);
          button.title = t(label);
          button.setAttribute("aria-label", button.title + " · " + name);
          button.disabled = disabled;
          button.onclick = run;
          row.append(button);
          return button;
        };
        const grip = element("div", "quick-handle", "☰");
        grip.title = t("Drag to reorder");
        grip.setAttribute("aria-hidden", "true");
        grip.onpointerdown = event => {
          if (!event.isPrimary || event.button || account.busy) return;
          grip.setPointerCapture(event.pointerId);
          let target = row;
          grip.onpointermove = pointer => {
            const hit = panel.getRootNode().elementFromPoint(pointer.clientX, pointer.clientY)?.closest("li");
            if (hit?.parentElement !== list || hit === target) return;
            target.classList.remove("drop");
            target = hit;
            target.classList.add("drop");
          };
          grip.onpointerup = () => {
            target.classList.remove("drop");
            move(row, target);
          };
          grip.onlostpointercapture = () => {
            target.classList.remove("drop");
            grip.onpointermove = grip.onpointerup = null;
          };
        };
        row.append(grip, element("span", "", name));
        row.up = action("Move up", "↑", () => move(row, row.previousElementSibling), index === 0);
        row.down = action("Move down", "↓", () => move(row, row.nextElementSibling), index === quick.items.length - 1);
        row.removeButton = action("Remove from favorites", "×", () => account.changeQuick("remove", [item.key], t));
        list.append(row);
      });
      const original = [...list.children];
      cancel.onclick = () => {
        list.replaceChildren(...original);
        update();
      };
      save.onclick = () => {
        if (!panel.isConnected || panel.quick !== quick || account.quick !== quick || changes.hidden) return;
        void account.changeQuick("replace", Array.from(list.children, row => row.quickKey), t);
      };
    };
    if (panel.open) panel.ontoggle();
  }
  panel.inert = !!account.busy;
  panel.querySelector("[role=alert]").textContent = account.error ? t(account.error) : "";
}

export function contactNumbers(row) {
  const extra = row.metadata?.contact_numbers;
  return [...new Set([row.number, ...(Array.isArray(extra) ? extra : [])]
    .map(number => String(number ?? "").trim()).filter(Boolean))];
}

// An external number's optional extension remains searchable. Only a SIP
// destination can route that extension to the contact (see _route_ha_entry).
export function dialableExtension(row) {
  if (row.metadata?.contact_source === "manual" && row.number &&
      !row.sip_uri && !row.address && !row.host) return "";
  return String(row.extension ?? "").trim();
}

export function phonebookFields(row) {
  return [row.id, publicDisplayName(row), row.extension, dialableExtension(row), contactNumbers(row),
    row.metadata?.organization, row.metadata?.categories, row.sip_uri, row.metadata?.linked_contact_id,
    row.metadata?.linked_account_id, row.metadata?.number_labels, publicDialTarget(row)];
}

// The sensor can retain formatting from an imported file. Search returns
// dialable strings. Keep the leading plus and feature codes on both paths.
export function telephoneAddress(raw) {
  const text = String(raw ?? "");
  if (/^\s*sips?:/i.test(text) || text.includes("@")) return "";
  const digits = text.replace(/[^\d*#]/g, "");
  return digits && (/^[\s(]*\+/.test(text) ? "+" : "") + digits;
}

const NUMBER_LABELS = {cell:"Mobile", home:"Home", work:"Work", fax:"Fax", other:"Other"};

export function numberLabel(row, address, t) {
  const kind = row.metadata?.number_labels?.[telephoneAddress(address)];
  return Object.hasOwn(NUMBER_LABELS, kind) ? t(NUMBER_LABELS[kind]) : "";
}

function routeKey(address) {
  if (!/^sips?:/i.test(address)) return telephoneAddress(address) || address;
  // The directory removes credentials, headers and private parameters. Keep
  // the public transport and user parameters when checking for a changed URI.
  const host = address.slice(address.lastIndexOf("@") + 1).split("?")[0];
  const parameters = host.split(";").slice(1).filter(part => /^(transport|user)(=|$)/i.test(part));
  const display = publicDisplayAddress(address);
  return display ? [display, ...parameters].join(";") : address;
}

// Keep the selected route distinct from the label, even for a contact with
// both an extension and multiple numbers. Never put full SIP URIs in the DOM.
function destinations(row) {
  if (isInternal(row)) return [publicDialTarget(row)].filter(Boolean);
  const numbers = contactNumbers(row);
  return [...new Set([dialableExtension(row), ...numbers, row.sip_uri].filter(Boolean).map(String))];
}

export function stillListed(rows, choice, deposit) {
  const row = rows?.find(entry => entry.id === choice?.id && entry.enabled !== false);
  if (!row || isInternal(row) !== !!choice.internal) return false;
  const address = publicDialTarget(choice);
  if (choice.deposit) return isPhone(row) && address === deposit?.(row);
  if (choice.internal) return address === publicDialTarget(row);
  return destinations(row).some(value => routeKey(value) === routeKey(address));
}

export function groupPhonebook(rows) {
  const people = new Map(rows.filter(row => row.enabled !== false && ["manual", "imported"].includes(row.metadata?.contact_source))
    .map(row => [row.id, []]));
  const lines = new Map(rows.filter(row => row.enabled !== false && isPhone(row) &&
    !row.metadata?.linked_account_id).map(row => [row.id, []]));
  const visible = rows.filter(row => {
    const accounts = people.get(row.metadata?.linked_contact_id) || lines.get(row.metadata?.linked_account_id);
    if (!accounts || !isPhone(row) || row.enabled === false) return true;
    accounts.push(row);
    return false;
  });
  return visible.map(row => {
    const accounts = people.get(row.id) || lines.get(row.id);
    return accounts?.length ? {...row, metadata:{...row.metadata, linked_accounts:accounts}} : row;
  });
}

// Find alternatives only in the current account's visible phonebook.
export function favoriteOptions(rows, id, deposit) {
  const group = groupPhonebook(rows).find(row => row.id === id ||
    row.metadata?.linked_accounts?.some(line => line.id === id));
  if (!group) return null;
  if (isPhone(group) && deposit?.(group)) return group;
  return destinations(group).length + (group.metadata?.linked_accounts?.length || 0) > 1 ? group : null;
}

// A phone is dialed by its SIP username. People know it by its extension.
function shownAddress(row, address) {
  return publicDisplayAddress(isPhone(row) && row.extension ? String(row.extension) : address);
}

export function accountLabel(row) {
  const name = publicDisplayAddress(publicDisplayName(row));
  return row.extension ? name + " (" + row.extension + ")" : name;
}

export function localPhonebookPage(rows, query, offset) {
  rows = groupPhonebook(rows);
  const text = query.trim().toLowerCase();
  const digits = text.replace(/\D/g, "");
  const matches = text ? rows.filter(row => {
    const meta = row.metadata || {};
    const values = [publicDisplayName(row), meta.organization, ...(Array.isArray(meta.categories) ? meta.categories : []),
      row.extension, ...contactNumbers(row), row.sip_uri,
      ...(meta.linked_accounts || []).flatMap(a => [publicDisplayName(a), publicDialTarget(a), a.extension])
    ].map(publicDisplayAddress);
    return values.some(value => value.toLowerCase().includes(text) ||
      (digits && value.replace(/\D/g, "").includes(digits)));
  }) : rows;
  const start = Math.min(offset, Math.max(0, Math.floor((matches.length - 1) / PAGE) * PAGE));
  return { items: matches.slice(start, start + PAGE), total: matches.length, offset: start };
}

export const phonebookStyles = `
  .directory-search { display:block; width:100%; min-width:0; flex:none; box-sizing:border-box;
    background:color-mix(in srgb,currentColor 5%,transparent); color:inherit; font:inherit;
    border:1px solid var(--divider-color,#8886); border-radius:12px; padding:11px 13px; font-size:16px; }
  .directory-search::placeholder { color:var(--secondary-text-color,#888); opacity:1; }
  .directory-pager { display:flex; gap:4px; justify-content:space-between; align-items:center;
    padding-block:6px; flex:none; font-size:14px; color:var(--secondary-text-color,inherit); }
  .directory-pager[hidden] { display:none; }
  .directory-pager button, .phonebook-picker button { background:none; color:inherit; font:inherit; border:0;
    border-radius:10px; cursor:pointer; padding:0; min-height:44px; min-width:44px; }
  .directory-pager button, .phonebook-picker .directory-close { font-size:24px; }
  .directory-pager button:disabled { opacity:.4; cursor:default; }
  .directory-pager:dir(rtl) button { transform:scaleX(-1); }
  .phonebook-picker button:enabled:hover,.directory-pager button:enabled:hover {
    background:color-mix(in srgb,var(--primary-color,#4895ee) 13%,transparent); }
  .phonebook-picker button:focus-visible,.directory-pager button:focus-visible,.directory-search:focus-visible {
    outline:2px solid var(--primary-color,#4895ee); outline-offset:-2px; }
`;

export function phonebookControls(t, change) {
  const search = element("input", "directory-search");
  search.type = "search";
  search.autocomplete = "off";
  search.maxLength = 200;
  search.placeholder = t("Name, number, organization or category");
  search.setAttribute("aria-label", t("Search contacts"));
  search.oninput = () => change(search.value, 0);
  const pager = element("div", "directory-pager");
  const previous = element("button", "", "‹");
  const next = element("button", "", "›");
  previous.setAttribute("aria-label", t("Previous"));
  next.setAttribute("aria-label", t("Next"));
  const count = element("span", "directory-count");
  count.setAttribute("role", "status");
  pager.append(previous, count, next);
  pager.hidden = true;
  return { search, pager, update(offset, total) {
    pager.hidden = total <= PAGE;
    previous.disabled = !offset;
    next.disabled = offset + PAGE >= total;
    previous.onclick = () => change(search.value, offset - PAGE);
    next.onclick = () => change(search.value, offset + PAGE);
    count.textContent = t("{shown} of {total} contacts")
      .replace("{shown}", `${offset + 1}-${Math.min(offset + PAGE, total)}`).replace("{total}", total);
  }};
}

const pickerStyles = `
  dialog.phonebook-picker[open] { display:flex; flex-direction:column; box-sizing:border-box;
    width:min(510px,calc(100vw - 20px)); height:min(660px,90dvh); max-height:90dvh;
    overflow:hidden; padding:12px 18px 6px; border:1px solid var(--divider-color,#8886);
    border-radius:18px; color:var(--primary-text-color,var(--dash-ink,CanvasText)); font:inherit;
    background:var(--card-background-color,var(--primary-background-color,var(--dash-surface,Canvas)));
    box-shadow:0 12px 65px #0004; }
  .phonebook-picker::backdrop { background:#08162880; backdrop-filter:blur(3px); }
  .directory-heading { display:flex; justify-content:space-between; align-items:center; gap:10px; flex:none; }
  .directory-heading h2 { font-size:21px; margin:0; }
  .directory-hint { color:var(--secondary-text-color,inherit); margin:0 0 10px; font-size:14px; }
  .directory-list { flex:auto; min-height:0; overflow:auto; overscroll-behavior:contain;
    margin:10px -8px 0; padding-bottom:6px; }
  .directory-entry + .directory-entry { border-top:1px solid var(--divider-color,#8885); }
  .directory-entry .directory-numbers[hidden] { display:none; }
  .phonebook-picker .directory-entry button { display:flex; align-items:center; width:100%;
    padding:10px 8px; gap:12px; text-align:start; line-height:1.35; overflow-wrap:anywhere; }
  .directory-copy { flex:1; min-width:0; }
  .directory-copy strong,.directory-copy small { display:block; }
  .directory-copy small { font-size:14px; color:var(--secondary-text-color,inherit); margin-top:3px; }
  .directory-entry button[aria-expanded]::after { content:"›"; font-size:24px; color:var(--primary-color,#4895ee); }
  .directory-entry button:dir(rtl)::after { transform:scaleX(-1); }
  .directory-entry button[aria-expanded=true]::after { transform:rotate(90deg); }
  .directory-numbers { padding-inline-start:24px; color:var(--primary-color,#4895ee); }
  .directory-number { justify-content:space-between; }
  .directory-option { display:flex; align-items:center; }
  .directory-option > :first-child { min-width:0; flex:1; }
  .phonebook-picker .directory-entry .directory-star { width:44px; flex:none; padding:0;
    justify-content:center; font-size:26px; color:var(--primary-color,#4895ee); }
  .directory-entry ha-icon { flex:none; color:var(--primary-color,#4895ee); --mdc-icon-size:21px; }
  .directory-context { overflow:auto; max-height:32%; flex:none; overflow-wrap:anywhere; font-size:14px; }
  .directory-context .favorites-notice { margin-block:4px; }
  .directory-context button { font-weight:600; color:var(--primary-color,#4895ee); }
  .phonebook-picker .directory-entry .directory-star[aria-pressed=true] { color:var(--warning-color,#bf7200); }
  .directory-error { color:var(--error-color,#c82e39); }
  .directory-status { padding:8px; }
`;

export function openPhonebook({root, hass, t, rows, current, choose, direct = false, transfer = false, excluded, release, account, favorite, deposit}) {
  const dialog = element("dialog", "phonebook-picker");
  const title = favorite ? publicDisplayAddress(publicDisplayName(favorite)) : t("Phonebook");
  dialog.setAttribute("aria-label", title);
  const style = element("style", "", phonebookStyles + pickerStyles);
  const header = element("div", "directory-heading");
  const close = element("button", "directory-close", "×");
  close.setAttribute("aria-label", t("Close"));
  close.onclick = () => dialog.close();
  header.append(element("h2", "", title), close);
  const list = element("div", "directory-list");
  let generation = 0;
  let published = rows();
  const index = entries => new Map(entries.map(row => [row.id, row]));
  let allowed = index(published);
  let pageOffset = 0;
  let timer;
  const stars = new Map();
  let starState;
  const context = element("div", "directory-context");
  const error = element("div", "directory-error");
  error.setAttribute("role", "alert");
  function refreshStars(force = false) {
    if (!account?.quick) return;
    if (!force && starState?.quick === account.quick && starState.busy === account.busy &&
        starState.undo === account.undo && starState.error === account.error) return;
    starState = {quick:account.quick, busy:account.busy, undo:account.undo, error:account.error};
    context.replaceChildren(element("strong", "", favoritesTitle(account, t)), favoritesNotice(account, t), error);
    error.textContent = account.error ? t(account.error) : "";
    const saved = new Set(account.quick.items.map(item => item.key));
    for (const [star, {key, label}] of stars) {
      const selected = saved.has(key);
      star.textContent = selected ? "★" : "☆";
      star.disabled = !!account.busy;
      star.setAttribute("aria-pressed", String(selected));
      star.setAttribute("aria-label", t(selected ? "Remove from favorites" : "Add to favorites") + " · " + label);
    }
  }
  // Only legacy sensors omit the account scope. A pending or revoked scope
  // permits local search of common entries, never an unscoped request.
  const endpoint = account?.endpoint;
  let local = !hass.callWS || (account !== undefined && !account?.ready);
  const active = () => dialog.open && dialog.isConnected && current();
  const select = (row, address, request, message = false) => {
    if (!active() || generation !== request) return;
    const target = {id: row.id, kind: "contact", name: publicDisplayAddress(publicDisplayName(row)),
      internal: isInternal(row), ...(message && {deposit:true}),
      label: shownAddress(row, address),
      ...(/^sips?:/i.test(address) ? {sip_uri:address} : {number:address})};
    if (!stillListed(rows(), target, deposit)) {
      if (favorite) return dialog.close();
      change(controls.search.value, 0);
      return;
    }
    dialog.close();
    choose(target);
  };

  function append(row, request, choices) {
    const options = [];
    for (const link of row.metadata?.linked_accounts || []) {
      const source = allowed.get(link.id);
      if (!source || !isPhone(source) || source.enabled === false ||
          String(source.extension || "") !== String(link.extension || "")) continue;
      const address = publicDialTarget(source);
      if (address && !excluded?.has(address.toLowerCase())) options.push({source, address, choices:link.quick_choices, text:accountLabel(source)});
    }
    for (const address of destinations(row)) {
      if (excluded?.has(address.toLowerCase())) continue;
      const kind = numberLabel(row, address, t);
      const text = (kind ? kind + " · " : "") + shownAddress(row, address);
      if (isPhone(row) && options.length) options.unshift({source:row, address, choices, text:accountLabel(row)});
      else options.push({source:row, address, choices, text});
    }
    if (favorite && deposit) {
      const lines = options.filter(option => isPhone(option.source));
      for (const {source} of lines) {
        const address = deposit(source);
        if (!address) continue;
        const text = [t("Leave a message"), lines.length > 1 && accountLabel(source)].filter(Boolean).join(" · ");
        options.push({source, address, text, message:true});
      }
    }
    if (!options.length || row.enabled === false) return;
    const entry = element("div", "directory-entry");
    const button = element("button", "directory-person");
    const copy = element("span", "directory-copy");
    const name = publicDisplayAddress(publicDisplayName(row));
    copy.append(element("strong", "", name));
    const label = options.map(option => option.text).join(" · ");
    const detail = [row.metadata?.organization, label !== name && label].filter(Boolean).join(" · ");
    if (detail) copy.append(element("small", "", detail));
    button.append(copy);
    function optionLine(control, {source, address, choices, message}) {
      if (!choose) control.disabled = true;
      else {
        const icon = element("ha-icon");
        icon.setAttribute("aria-hidden", "true");
        icon.setAttribute("icon", message ? "mdi:voicemail" : direct ? "mdi:phone" : transfer ? "mdi:arrow-right-bold" : "mdi:check");
        control.append(icon);
      }
      const choice = account?.quick && choices?.find(item => isInternal(source) ||
        (item.number ? routeKey(item.number) === routeKey(address) : address === (dialableExtension(source) || source.sip_uri)));
      if (!choice) return control;
      const line = element("div", "directory-option");
      const star = element("button", "directory-star");
      stars.set(star, {key:choice.key, label:[name, choice.label].filter(Boolean).join(" · ")});
      star.onclick = () => {
        if (!active() || generation !== request) return;
        const remove = account.quick.items.some(item => item.key === choice.key);
        void account.changeQuick(remove ? "remove" : "add", [choice.key], t);
      };
      line.append(control, star);
      return line;
    }
    if (options.length === 1) {
      entry.append(optionLine(button, options[0]));
      button.onclick = () => select(options[0].source, options[0].address, request);
    } else {
      if (!favorite) entry.append(button);
      const numbers = element("div", "directory-numbers");
      numbers.setAttribute("role", "group");
      numbers.setAttribute("aria-label", t("Choose a number"));
      numbers.hidden = !favorite;
      for (const route of options) {
        const option = element("button", "directory-number", route.text);
        option.onclick = () => select(route.source, route.address, request, route.message);
        numbers.append(optionLine(option, route));
      }
      button.setAttribute("aria-expanded", "false");
      button.onclick = () => {
        numbers.hidden = !numbers.hidden;
        button.setAttribute("aria-expanded", String(!numbers.hidden));
        if (!numbers.hidden) numbers.scrollIntoView({block:"nearest"});
      };
      entry.append(numbers);
    }
    list.append(entry);
  }

  async function load(query, offset, request) {
    if (!active() || request !== generation) return;
    let page;
    if (!local) {
      try {
        page = await hass.callWS({type:"voip_stack/phonebook/search", query, offset, limit:PAGE,
          ...(endpoint ? {endpoint_id:endpoint} : {}), ...(account?.quick ? {include_quick:true} : {})});
      } catch (error) {
        if (!active() || request !== generation) return;
        if (account?.ready) { account.revoke(); return; }
        if (error?.code === "unknown_command") local = true;
        else {
          const retry = element("button", "", t("Try again"));
          retry.onclick = () => change(query, offset);
          list.replaceChildren(element("div", "directory-status", t("Could not load contacts.")), retry);
          return;
        }
      }
    }
    if (!active() || request !== generation) return;
    if (local) {
      page = localPhonebookPage(rows(), query, offset);
      offset = page.offset;
    }
    if (offset && offset >= page.total) { change(query, 0); return; }
    list.replaceChildren();
    // A reply may describe the previous directory while HA updates its sensor.
    for (const row of page.items) {
      const source = allowed.get(row.id);
      if (!source || isInternal(source) !== isInternal(row)) continue;
      if (isInternal(row)) {
        // Search strips private URI parameters. Use the same complete route
        // as a shortcut, only while the published destination still agrees.
        const address = publicDialTarget(row);
        const publishedAddress = publicDialTarget(source);
        if (isPhone(source) ? String(row.extension || "") !== String(source.extension || "") : address !== publishedAddress &&
            (!/^sips?:/i.test(address) || routeKey(address) !== routeKey(publishedAddress))) continue;
        const links = isPhone(source) && row.metadata?.linked_accounts;
        append(links ? {...source, metadata:{...source.metadata, linked_accounts:links}} : source, request, row.quick_choices);
      } else append(row, request, row.quick_choices);
    }
    refreshStars(true);
    pageOffset = offset;
    if (!list.childElementCount) list.append(element("div", "directory-status", t("No matching contacts.")));
    controls.update(offset, page.total);
    list.scrollTop = 0;
  }

  function change(query, offset) {
    clearTimeout(timer);
    const request = ++generation;
    stars.clear();
    controls.pager.hidden = true;
    list.replaceChildren(element("div", "directory-status", t("Loading...")));
    timer = setTimeout(() => load(query.trim(), offset, request), query ? 150 : 0);
  }

  const controls = phonebookControls(t, change);
  if (matchMedia("(max-width: 480px)").matches) {
    controls.search.title = controls.search.placeholder;
    controls.search.placeholder = t("Search contacts");
  }
  controls.search.autofocus = true;
  dialog.append(style, header);
  if (favorite) dialog.append(element("p", "directory-hint", t("Choose a number")));
  else if (choose) dialog.append(element("p", "directory-hint", t(direct ? "Select a contact to call." :
    transfer ? "Select a transfer destination." : "Select a contact, then press Call.")));
  if (account?.quick) {
    if (!choose) dialog.append(element("p", "directory-hint", t("Use the stars to add or remove a number.")));
    dialog.append(context);
  }
  if (favorite) dialog.append(list);
  else dialog.append(controls.search, list, controls.pager);
  const picker = { close: () => dialog.close(), check: () => {
    if (!active()) { dialog.close(); return; }
    refreshStars();
    const next = rows();
    if (published === next) return;
    const changed = published.length !== next.length || next.some((item, i) =>
      publicDialTarget(item) !== publicDialTarget(published[i]) || isInternal(item) !== isInternal(published[i]) ||
      JSON.stringify(phonebookFields(item)) !== JSON.stringify(phonebookFields(published[i])));
    published = next;
    allowed = index(next);
    if (changed && favorite) dialog.close();
    else if (changed) change(controls.search.value, pageOffset);
  }};
  dialog.onclose = () => { clearTimeout(timer); dialog.remove(); release(picker); };
  root.append(dialog);
  dialog.showModal();
  if (favorite) append(favorite, generation);
  else change("", 0);
  return picker;
}
