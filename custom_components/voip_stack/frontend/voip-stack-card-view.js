// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/**
 * Static DOM builders for the VoIP Stack card.
 *
 * Dynamic values are assigned through textContent and element properties.
 * The style blocks contain no user-controlled data.
 */

export const OUTDATED_CARD = "An older version of this card is open. Refresh the page or clear the frontend cache.";

const CONTACT_PHOTO = /^\/api\/voip_stack\/contact_photo\/[\w-]+\/[\w-]+\.jpg$/;
export const destinationPortraits = typeof HTMLSelectedContentElement !== "undefined" &&
  CSS.supports("appearance", "base-select");
const VERSION = encodeURIComponent(new URL(import.meta.url).searchParams.get("v") || "dev");
const [{ dashboardIconFor }, { OutgoingLine }] = await Promise.all([
  import(`./voip-stack-dashboard-model.js?v=${VERSION}`),
  import(`./voip-stack-outgoing-line.js?v=${VERSION}`),
]);
export { dashboardIconFor };

export function destinationPhoto(url) {
  return CONTACT_PHOTO.test(url) ? url : "";
}

// The native select clones the chosen option into <selectedcontent>. A failed
// photo leaves the same icon visible in both places, without event handlers.
export function decorateDestination(option, target) {
  const badge = document.createElement("span");
  badge.className = "destination-avatar";
  badge.setAttribute("aria-hidden", "true");
  const icon = document.createElement("ha-icon");
  icon.setAttribute("icon", option.dataset.phonebook ? "mdi:book-search-outline" : target?.icon || "mdi:contacts");
  badge.append(icon);
  if (target?.portrait) badge.style.setProperty("--portrait", `url("${target.portrait}")`);
  if (target?.quickLabel) {
    const number = document.createElement("span");
    number.className = "destination-number";
    number.textContent = target.quickLabel;
    option.setAttribute("aria-label", option.textContent);
    option.replaceChildren(badge, target.name + " ", number);
  } else option.prepend(badge);
}

/** One button per favorite: a tap calls it, without a separate selection. */
export function renderFavoriteButtons(root, targets, { disabled, label, empty, onCall }) {
  const names = targets.map(target => target.name);
  const key = JSON.stringify([label, targets.length ? "" : empty, targets.map(target => [target.id, target.quickKey,
    target.name, target.quickLabel, target.portrait, target.icon])]);
  if (root.dataset.rows !== key) {
    root.dataset.rows = key;
    if (!targets.length) root.textContent = empty;
    else root.replaceChildren(...targets.map(target => {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = target.name;
      decorateDestination(button, target);
      // Two numbers of one person need their number to tell them apart.
      button.classList.toggle("numbered", names.indexOf(target.name) !== names.lastIndexOf(target.name));
      button.setAttribute("aria-label", [label, target.name, target.quickLabel].filter(Boolean).join(" "));
      return button;
    }));
  }
  targets.forEach((target, index) => {
    root.children[index].disabled = disabled;
    root.children[index].onclick = () => onCall(target);
  });
}

export function installWheelScrollHandoff(scroller) {
  scroller.addEventListener("wheel", (event) => {
    if (event.ctrlKey || !event.deltaY) return;
    // Let nested scroll panels consume the wheel before handing it to HA.
    for (const node of event.composedPath()) {
      if (node === scroller) break;
      if (node instanceof HTMLElement && node.scrollHeight > node.clientHeight &&
          ["auto", "scroll"].includes(getComputedStyle(node).overflowY)) return;
    }
    const scale = event.deltaMode === WheelEvent.DOM_DELTA_LINE
      ? 16
      : event.deltaMode === WheelEvent.DOM_DELTA_PAGE
        ? window.innerHeight
        : 1;
    const delta = event.deltaY * scale;
    const maxScroll = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
    const available = delta > 0 ? maxScroll - scroller.scrollTop : scroller.scrollTop;
    const requested = Math.abs(delta);
    if (requested <= available + 0.5) return;

    // The Dashboard can own the scroll surface outside this embedded card.
    // Let the browser chain to a scrollable composed ancestor before falling
    // back to the document for a standalone card at its boundary.
    const path = event.composedPath();
    for (let index = path.indexOf(scroller) + 1; index < path.length; index++) {
      const node = path[index];
      if (!(node instanceof HTMLElement) ||
          !["auto", "scroll"].includes(getComputedStyle(node).overflowY)) continue;
      const extent = Math.max(0, node.scrollHeight - node.clientHeight);
      if (delta > 0 ? node.scrollTop < extent : node.scrollTop > 0) return;
    }

    const consumed = Math.max(0, available);
    scroller.scrollTop = delta > 0 ? maxScroll : 0;
    const remainder = Math.max(0, requested - consumed) * Math.sign(delta);
    if (remainder) window.scrollBy(0, remainder);
    event.preventDefault();
  }, { passive: false });
}

/** Saved messages keep the icon available. Only unread messages get a badge. */
export function renderMailboxIndicator(button, counter, available, unread) {
  button.hidden = !available;
  const count = Number(unread);
  const value = available && Number.isSafeInteger(count) && count > 0 ? count : 0;
  if (counter) {
    counter.hidden = !value;
    counter.textContent = value ? String(value) : "";
  }
  return value;
}

function mailboxButton(label, icon, handler, caption = "") {
  const button = document.createElement("button");
  button.type = "button";
  button.title = label;
  button.setAttribute("aria-label", label);
  const glyph = document.createElement("ha-icon");
  glyph.setAttribute("icon", icon);
  glyph.setAttribute("aria-hidden", "true");
  button.append(glyph);
  if (caption) button.append(caption);
  button.onclick = handler;
  return button;
}

function mailboxToolbar(translate, onBack) {
  const toolbar = document.createElement("div");
  toolbar.className = "mailbox-reader-tools";
  const back = mailboxButton(translate("Return"), "mdi:arrow-left", onBack, translate("Return"));
  toolbar.append(back);
  return { toolbar, back };
}

function mailboxCaller(message, translate) {
  const name = message.caller_name || message.caller || message.caller_number || translate("Unknown");
  return message.caller_number && message.caller_number !== name ? name + " · " + message.caller_number : name;
}

export function buildMailboxList(messages, language, translate, { busy, onBack, onOpen, onPlay }) {
  const page = document.createElement("section");
  page.className = "mailbox-reader mailbox-list";
  const { toolbar, back } = mailboxToolbar(translate, onBack);
  const heading = document.createElement("h3");
  heading.textContent = translate("Voicemail");
  toolbar.append(heading);
  const list = document.createElement("div");
  list.className = "mailbox-rows";
  page.append(toolbar, list);
  const clock = new Intl.DateTimeFormat(language, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  for (const message of messages) {
    const row = document.createElement("div");
    row.className = "mailbox-item";
    const caller = mailboxCaller(message, translate);
    const date = new Date(message.created_at * 1000);
    const valid = Number.isFinite(date.getTime());
    const label = valid ? `${caller}, ${date.toLocaleString(language)}` : caller;
    const transcript = message.transcription?.status === "complete" && message.transcription.text;
    const open = document.createElement("button");
    open.type = "button";
    open.className = "mailbox-preview";
    open.dataset.messageId = message.id;
    open.disabled = busy;
    open.setAttribute("aria-label", `${translate(transcript ? "Read transcript" : "Voicemail")}: ${label}`);
    open.title = label;
    open.onclick = () => onOpen(message, !!transcript);
    const meta = document.createElement("span");
    meta.className = "mailbox-meta";
    if (!message.read) meta.classList.add("unread");
    if (valid) {
      const time = document.createElement("time");
      time.dateTime = date.toISOString();
      time.textContent = clock.format(date);
      meta.append(time);
    }
    const sender = document.createElement("bdi");
    sender.textContent = caller;
    meta.append(sender);
    open.append(meta);
    if (transcript) {
      const preview = document.createElement("span");
      preview.className = "mailbox-excerpt";
      preview.dir = "auto";
      preview.textContent = transcript;
      open.append(preview);
    }
    const play = mailboxButton(`${translate("Listen")}: ${label}`, "mdi:play", () => onPlay(message));
    play.className = "mailbox-play";
    play.disabled = busy;
    row.append(open, play);
    list.append(row);
  }
  return { page, list, back };
}

// Keep the reader in the same card and tab order. Only the transcript body
// scrolls, so both navigation and deletion stay reachable on short cards.
export function buildMailboxReader(message, language, translate, onBack, onDelete, onPlay) {
  const article = document.createElement("article");
  article.className = "mailbox-reader";
  article.setAttribute("aria-labelledby", "voip-message-caller");
  const { toolbar, back } = mailboxToolbar(translate, onBack);
  back.title = translate("Back to messages");
  const remove = mailboxButton(translate("Delete"), "mdi:delete-outline", onDelete, translate("Delete"));
  remove.className = "mailbox-delete";
  toolbar.append(remove);
  const sender = document.createElement("h3");
  sender.id = "voip-message-caller";
  sender.dir = "auto";
  sender.textContent = mailboxCaller(message, translate);
  const time = document.createElement("time");
  const date = new Date(message.created_at * 1000);
  if (Number.isFinite(date.getTime())) {
    time.dateTime = date.toISOString();
    time.textContent = date.toLocaleString(language);
  }
  const body = document.createElement("p");
  body.tabIndex = 0;
  body.dir = "auto";
  body.textContent = message.transcription?.text ||
    (message.transcription?.status === "failed" ? translate("Transcription unavailable") : "");
  const play = mailboxButton(translate("Listen"), "mdi:play", onPlay, translate("Listen"));
  play.className = "mailbox-play";
  article.append(toolbar, sender, time);
  if (body.textContent) article.append(body);
  if (!message.transcription?.text) article.append(play);
  return { article, message, back, remove, play };
}

function buildMembershipControls(id, title, translate) {
  const row = document.createElement("div");
  row.className = "account-group-row";
  const label = document.createElement("span");
  label.id = `${id}-label`;
  label.textContent = translate(title);
  const root = document.createElement("details");
  root.id = id;
  root.className = "membership-choice";
  root.setAttribute("role", "group");
  root.setAttribute("aria-labelledby", label.id);
  const summary = document.createElement("summary");
  summary.textContent = translate("Choose groups");
  const options = document.createElement("div");
  options.className = "membership-options";
  root.append(summary, options);
  const empty = document.createElement("span");
  empty.className = "membership-empty";
  empty.hidden = true;
  row.append(label, root, empty);
  return { row, root, summary, options, empty };
}

function buildMediaDeviceControls(prefix, translate = (value) => value) {
  const root = document.createElement("section");
  root.className = "media-device-controls";
  const heading = document.createElement("div");
  heading.className = "media-device-heading";
  heading.textContent = translate("Media devices");
  root.appendChild(heading);

  const rows = {};
  for (const [kind, label] of [
    ["audioinput", "Microphone"],
    ["audiooutput", "Speaker"],
    ["videoinput", "Camera"],
  ]) {
    const row = document.createElement("label");
    row.className = "media-device-row";
    row.htmlFor = `${prefix}-${kind}`;
    const text = document.createElement("span");
    text.textContent = translate(label);
    const select = document.createElement("select");
    select.id = `${prefix}-${kind}`;
    select.dataset.kind = kind;
    row.appendChild(text);
    row.appendChild(select);
    root.appendChild(row);
    rows[kind] = { row, select };
  }

  const codecRow = document.createElement("label");
  codecRow.className = "media-device-row";
  codecRow.htmlFor = `${prefix}-audio-codec`;
  const codecLabel = document.createElement("span");
  codecLabel.textContent = translate("Audio codec");
  const codec = document.createElement("select");
  codec.id = codecRow.htmlFor;
  for (const [value, label] of [["pcm", "PCM 48 kHz"], ["opus", "Opus 48 kHz"]]) {
    const option = document.createElement("option");
    option.value = value;
    option.textContent = label;
    codec.appendChild(option);
  }
  codecRow.append(codecLabel, codec);
  root.appendChild(codecRow);

  const actions = document.createElement("div");
  actions.className = "media-device-actions";
  const accessBtn = document.createElement("button");
  accessBtn.type = "button";
  accessBtn.textContent = translate("Allow media access");
  const cycleCameraBtn = document.createElement("button");
  cycleCameraBtn.type = "button";
  cycleCameraBtn.textContent = translate("Switch camera");
  actions.appendChild(accessBtn);
  actions.appendChild(cycleCameraBtn);
  root.appendChild(actions);

  const status = document.createElement("div");
  status.className = "media-device-status";
  status.setAttribute("role", "status");
  root.appendChild(status);
  return { root, rows, codec, accessBtn, cycleCameraBtn, status, optionsKey: "" };
}

export function buildMainCardSkeleton(cardVersion) {
    const translate = (value) => this._t ? this._t(value) : value;
    const root = this.shadowRoot;
    root.replaceChildren();
    this._accountTargetOptionsKey = null;

    const style = document.createElement("style");
    style.textContent = `
      :host {
        display: block;
        box-sizing: border-box;
        width: 100%;
        max-width: 100%;
        min-width: 0;
        height: 100%;
        min-height: 0;
        overflow: visible;
        --voip-stack-card-surface: var(--ha-card-background, var(--card-background-color, white));
        --voip-control-surface: transparent;
        --voip-control-hover-surface: var(--secondary-background-color, rgba(127, 127, 127, 0.12));
      }
      .card {
        box-sizing: border-box;
        display: flex;
        flex-direction: column;
        height: 100%;
        width: 100%;
        max-width: 100%;
        min-width: 0;
        min-height: 0;
        overflow-x: hidden;
        overflow-y: auto;
        /* Let wheel/touchpad scrolling chain back to the HA dashboard when
         * this card has no remaining vertical overflow. Interactive controls
         * still receive their normal pointer/click events. */
        overscroll-behavior-y: auto;
        padding: var(--voip-fluid-space, 16px);
        position: relative;
        isolation: isolate;
        /* Native ha-card transitions include padding. Keep responsive geometry
         * immediate so the first gesture sees the final scroll surface. */
        transition-property: background-color, border-color, box-shadow, color;
      }
      .card:not(.video-active) { scrollbar-gutter: stable; }
      /* :where() keeps this generic stacking rule below state-specific
       * positioning in the cascade. Chained :not(.class) selectors otherwise
       * contribute three class weights and can pin the video call bar back
       * into normal flex flow instead of its absolute bottom layer. */
      .card > :where(:not(.video-canvas):not(.native-camera):not(.video-shade)) {
        position: relative;
        z-index: 2;
      }
      .video-canvas {
        position: absolute; inset: 0; z-index: 0; width: 100%; height: 100%;
        max-width: 100%; max-height: 100%; object-fit: contain; object-position: center; background: #000;
        border-radius: inherit; pointer-events: none;
      }
      /* Center the complete decoded frame above the actual call controls. */
      .video-active:not(.settings-open) .video-canvas {
        height: max(0px, calc(100% - var(--voip-video-controls-height, 0px)));
      }
      .native-camera {
        position: absolute; inset: 0; z-index: 0; width: 100%; height: 100%;
        overflow: hidden; background: #000; border-radius: inherit;
        pointer-events: none;
      }
      .native-camera > .native-camera-card {
        display: block; width: 100%; height: 100%; margin: 0;
      }
      .video-canvas[hidden], .native-camera[hidden], .video-shade[hidden] { display: none; }
      .video-shade {
        position: absolute; inset: 0; z-index: 1; pointer-events: none;
        border-radius: inherit;
        background: linear-gradient(to bottom, rgba(0,0,0,.42), rgba(0,0,0,.08) 42%, rgba(0,0,0,.60));
      }
      /* Keep the exact Lovelace slot geometry when video appears. Absolute
       * media/control layers do not provide intrinsic height, so retain the
       * configured 100% height and only use 280px as the auto-row fallback. */
      .card.video-active { overflow: hidden; background: #000; min-height: 280px; }
      @supports (contain-intrinsic-block-size: 280px) {
        .card.video-active {
          min-height: 0; contain: size;
          contain-intrinsic-block-size: var(--voip-video-intrinsic-height, 280px);
        }
      }
      .video-active .header,
      .video-active .destination-label,
      .video-active .destination-value,
      .video-active .status,
      .video-active .status-reason,
      .video-active .stats { color: white; text-shadow: 0 1px 3px rgba(0,0,0,.9); }
      ha-card.card.video-active > .button-container {
        position: absolute;
        left: 0;
        right: 0;
        bottom: 0;
        width: 100%;
        min-height: 50px;
        height: clamp(50px, 16%, 58px);
        margin: 0;
        padding: 0;
        align-items: stretch;
      }
      .video-active .destination-row,
      .video-active .status,
      .video-active .status-reason { display: none; }
      .header { font-size: 1.2em; font-weight: 500; margin-bottom: var(--voip-fluid-space, 16px); color: var(--primary-text-color); text-align: center; }
      .header[hidden] { display: none; }

      .destination-row {
        display: flex; align-items: center; justify-content: center;
        gap: 12px; margin-bottom: var(--voip-fluid-space, 16px);
      }
      .destination-row[hidden] { display: none; }
      .nav-btn {
        width: 36px; height: 36px; border-radius: 50%;
        border: 1px solid var(--divider-color, #ccc);
        background: var(--voip-control-surface);
        background-color: var(--voip-control-surface);
        color: var(--primary-text-color); cursor: pointer;
        font-size: 1.2em; display: flex; align-items: center; justify-content: center;
      }
      .nav-btn:hover { background: var(--voip-control-hover-surface); }
      .nav-btn:disabled { opacity: 0.5; cursor: not-allowed; }
      .destination-value {
        flex: 1; text-align: center; font-size: 1.1em; font-weight: 500;
        color: var(--primary-text-color); padding: 8px 0;
      }
      .destination-value.selecting { padding: 0; }
      .destination-value.selecting .destination-text { display: none; }
      .destination-select {
        width: 100%; box-sizing: border-box; padding: 8px;
        border: 1px solid var(--divider-color, #ccc);
        border-radius: 4px; background: var(--voip-control-surface);
        background-color: var(--voip-control-surface);
        color: var(--primary-text-color); font-size: 0.95em;
        box-shadow: none;
      }
      /* Native select popups are painted outside the shadow/card surface.
       * Chromium can otherwise combine the OS white popup with HA's dark-theme
       * white text. Keep the closed control themed, but give popup rows a
       * matched system foreground/background pair. */
      .destination-select option {
        color: CanvasText;
        background-color: Canvas;
      }
      .destination-select.portraits, .destination-select.portraits::picker(select) {
        appearance: base-select; border-radius: 14px; color: var(--primary-text-color);
        font: inherit; text-align: start;
      }
      .destination-select.portraits { padding: 7px 12px; cursor: pointer; }
      .destination-select.portraits > button { flex: 1; min-width: 0; }
      .destination-select.portraits::picker(select) {
        padding: 5px; margin-block: 5px; border: 1px solid var(--divider-color);
        background: var(--primary-background-color, Canvas); box-shadow: 0 10px 24px #0004;
      }
      .destination-select.portraits :is(selectedcontent,option) {
        display: flex; align-items: center; gap: 10px; white-space: normal; overflow-wrap: anywhere;
        color: inherit; background: transparent;
      }
      .destination-select.portraits option { padding: 5px; border-radius: 10px; }
      .destination-select.portraits option:checked, .destination-select.portraits option:hover {
        background: color-mix(in srgb, var(--primary-color) 20%, transparent);
      }
      .destination-select.portraits option:focus-visible { outline: 1px solid var(--primary-color); }
      .destination-select.portraits option::checkmark { display: none; }
      .destination-number { color: var(--secondary-text-color); font-size: .94em; }
      .destination-select.portraits option .destination-number { margin-inline-start: auto; }
      .destination-avatar {
        position: relative; display: grid; place-items: center; flex: none;
        width: 36px; height: 36px; --mdc-icon-size: 21px; border-radius: 10px;
        background: color-mix(in srgb, currentColor 8%, transparent);
      }
      .destination-avatar::after {
        content: ""; position: absolute; inset: 0; border-radius: inherit;
        background: var(--portrait, none) center / cover;
      }
      .destination-select[hidden] { display: none; }
      .destination-label {
        font-size: 0.75em; color: var(--secondary-text-color);
        display: block; margin-bottom: 2px;
      }
      .keypad-panel {
        margin: -4px 0 16px;
        display: flex;
        flex-direction: column;
        gap: 10px;
      }
      .keypad-panel[hidden] { display: none; }
      .video-active:not(.settings-open) .keypad-panel {
        min-height: 0;
        max-height: var(--voip-video-keypad-height, 100%);
        overflow-y: auto;
        margin-bottom: 0;
      }
      .video-active:not(.settings-open) .keypad-key {
        color: white; background: rgba(8, 12, 18, .58); border-color: rgba(255, 255, 255, .28);
      }
      .keypad-input {
        width: 100%;
        box-sizing: border-box;
        padding: 10px 12px;
        border: 1px solid var(--divider-color, #ccc);
        border-radius: 6px;
        background: var(--voip-control-surface);
        color: var(--primary-text-color);
        font-size: 1.05em;
        text-align: center;
        color-scheme: light dark;
      }
      .keypad-grid[hidden] { display: none; }
      .keypad-grid {
        display: grid;
        grid-template-columns: repeat(3, minmax(0, 1fr));
        gap: 8px;
      }
      .keypad-key {
        min-height: 42px;
        border: 1px solid var(--divider-color, #ccc);
        border-radius: 8px;
        background: var(--voip-control-surface);
        color: var(--primary-text-color);
        font-size: 1.1em;
        font-weight: 600;
        cursor: pointer;
      }
      .keypad-key:hover { background: var(--voip-control-hover-surface); }
      .keypad-key:disabled { opacity: 0.5; cursor: not-allowed; }

      .button-container {
        display: flex;
        flex: 1 1 auto;
        min-height: var(--voip-button-size, 100px);
        align-items: center;
        justify-content: center;
        gap: max(8px, var(--voip-fluid-space, 16px));
        margin-bottom: var(--voip-fluid-space, 16px);
      }
      .offline-panel {
        display: flex; flex-direction: column; align-items: center; justify-content: center;
        gap: 8px; min-height: 132px; margin-bottom: 14px;
        color: var(--error-color, #f44336);
      }
      .offline-panel[hidden] { display: none; }
      .offline-icon ha-icon { --mdc-icon-size: 64px; }
      .offline-title { font-size: 1.1em; font-weight: 600; color: var(--primary-text-color); }
      .voip-button {
        width: var(--voip-button-size, 100px); height: var(--voip-button-size, 100px); border-radius: 50%; border: none; cursor: pointer;
        font-size: 1em; font-weight: bold; transition: all 0.2s ease;
        display: flex; align-items: center; justify-content: center;
      }
      :host([data-receive-popup]) ha-card.card {
        background: transparent;
        border: 0;
        box-shadow: none;
        filter: none;
        -webkit-backdrop-filter: none;
        backdrop-filter: none;
      }
      :host([data-receive-popup]) ha-card.card::before { content: none; }
      :host([data-receive-popup]) .destination-row,
      :host([data-receive-popup]) .runtime-controls:not(:has(> :is(.microphone-control,
        .dtmf-ready,[aria-controls="voip-voicemail-panel"]):not([hidden]))),
      :host([data-receive-popup]) .runtime-controls > :not(.microphone-control,
        .dtmf-ready,[aria-controls="voip-voicemail-panel"]),
      :host([data-receive-popup]) .settings-panel,
      :host([data-receive-popup]) .voip-button.call,
      :host([data-receive-popup]) .voip-button:not(.answer):not(.decline):not(.hangup) {
        display: none !important;
      }
      .voip-button[hidden] { display: none; }
      .voip-button.small { width: var(--voip-small-button-size, 80px); height: var(--voip-small-button-size, 80px); font-size: 0.9em; }
      .card:not(.video-active) .voip-button {
        box-sizing: border-box;
        width: max-content;
        min-width: var(--voip-button-size, 100px);
        height: auto;
        aspect-ratio: 1;
        padding: 12px;
        flex-shrink: 0;
        white-space: nowrap;
      }
      .card:not(.video-active) .voip-button.small { min-width: var(--voip-small-button-size, 80px); }
      .voip-button.call { background: #4caf50; color: white; }
      .voip-button.answer { background: #4caf50; color: white; animation: ring-pulse 1s 5; }
      .voip-button.decline { background: #f44336; color: white; animation: ring-pulse 1s 5; }
      .voip-button.hangup { background: transparent; color: white; }
      .voip-button.hangup {
        min-width: 44px;
        min-height: 44px;
        position: relative;
        isolation: isolate;
        transition: opacity 0.2s ease;
      }
      .hangup-pulse {
        position: absolute;
        inset: 10%;
        z-index: -1;
        border-radius: inherit;
        background: #f44336;
        pointer-events: none;
        transform: scale(var(--voip-hangup-scale, 1));
        transition: transform 80ms linear;
      }
      .call-photo {
        object-fit: cover; border-radius: 50%; pointer-events: none; user-select: none;
      }
      .button-container:has(> .call-photo:not([hidden])) { padding-inline: 3px; }
      .button-container > .call-photo {
        width: var(--voip-button-size, 100px); min-width: 0; aspect-ratio: 1;
        flex: 0 1 var(--voip-button-size, 100px);
      }
      .hangup-pulse > .call-photo {
        position: absolute; inset: 4px; width: calc(100% - 8px); height: calc(100% - 8px);
      }
      .hangup-pulse:has(.call-photo:not([hidden])) + .hangup-label {
        transform: translateY(calc(var(--voip-button-size, 100px) * .32));
        background: #a91e28; color: white; border-radius: 1em;
        padding: .18em .45em; margin-inline: -.45em;
      }
      .hangup-icon, .hangup-copy, .hangup-duration { display: none; }
      ha-card.card.video-active > .button-container:has(> .hangup:not([hidden])) {
        box-sizing: border-box;
        justify-content: flex-start;
        align-items: center;
        gap: 8px;
        padding-right: max(8px, var(--voip-video-actions-space, 0px));
        overflow: hidden;
        color: white;
        background: linear-gradient(90deg, rgba(122, 5, 5, .24), rgba(230, 35, 35, .18));
        -webkit-backdrop-filter: blur(8px) saturate(1.12);
        backdrop-filter: blur(8px) saturate(1.12);
        box-shadow: 0 -1px 0 rgba(255,255,255,.18), 0 -8px 30px rgba(0,0,0,.24);
      }
      ha-card.card.video-active.layout-narrow:has(.hold-control:not([hidden])) > .button-container:has(> .hangup:not([hidden])) {
        gap: 2px;
      }
      .video-active.layout-narrow:has(.hold-control:not([hidden])) .hangup-duration { font-size: .85rem; }
      .video-active.layout-narrow:has(.hold-control:not([hidden])) .hangup-copy { overflow: hidden; }
      /* With many buttons the name keeps its width and the timer goes below. */
      ha-card.card.video-active.bar-tight > .button-container:has(> .hangup:not([hidden])) {
        display: grid; grid-template: 1fr 1fr / 48px minmax(0, 1fr); gap: 0 4px;
      }
      .video-active.bar-tight .hangup { grid-row: 1 / 3; }
      .video-active.bar-tight .hangup-copy { align-self: end; }
      .video-active.bar-tight .hangup-duration { grid-column: 2; align-self: start; margin: 0; font-size: .85rem; }
      .video-active.bar-tight .hangup-copy:has(~ .hangup-duration:not(:empty)) > .hangup-state,
      .video-active.bar-tight .hangup-stats:not([hidden]) { display: none; }
      .video-active .voip-button.hangup {
        box-sizing: border-box;
        flex: 0 0 48px;
        width: 48px;
        height: 100%;
        padding: 0;
        border-radius: 0;
      }
      .button-container > .hangup[hidden] ~ :is(.hangup-copy, .hangup-stats, .hangup-duration) {
        display: none;
      }
      .video-active .hangup-pulse { display: none; }
      .video-active .hangup-label { display: none; }
      .video-active .hangup-icon {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        transform: scale(var(--voip-hangup-scale, 1));
        transition: transform 80ms linear;
      }
      .video-active .hangup-icon ha-icon { --mdc-icon-size: 28px; }
      .video-active .hangup-copy {
        pointer-events: none;
        display: flex;
        flex: 1 1 auto;
        min-width: 0;
        flex-direction: column;
        align-items: flex-start;
        text-align: left;
        font-weight: 500;
        line-height: 1.15;
      }
      .video-active .hangup-state { font-size: .82rem; opacity: .82; }
      .video-active .hangup-peer {
        width: 100%;
        max-width: 100%;
        min-width: 0;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        font-size: .98rem;
      }
      .video-active .hangup-duration {
        pointer-events: none;
        display: block;
        flex: 0 0 auto;
        margin-left: auto;
        font-variant-numeric: tabular-nums;
        font-size: 1rem;
        letter-spacing: .03em;
      }
      .hangup-stats { display: none; }
      .video-active .hangup-stats:not([hidden]) {
        pointer-events: none;
        display: block;
        flex: 1 1 auto;
        min-width: 0;
        margin: 0 8px;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        text-align: center;
        font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
        font-size: clamp(.56rem, 1.5vw, .68rem);
        font-weight: 500;
        opacity: .9;
      }
      .voip-button:disabled { opacity: 0.5; cursor: not-allowed; animation: none; }
      @keyframes ring-pulse { 0%, 100% { transform: scale(1); } 50% { transform: scale(1.05); } }

      .status { text-align: center; color: var(--secondary-text-color); font-size: 0.9em; }
      .status-reason { text-align: center; color: var(--secondary-text-color); font-size: 0.85em; margin-top: 4px; padding: 0 12px; word-wrap: break-word; }
      .status-reason[hidden] { display: none; }
      .status-reason.missed-busy {
        cursor:pointer; padding:8px 12px; color:var(--primary-text-color); font-weight:600;
        border-radius:12px; background:color-mix(in srgb,var(--warning-color,#eea700) 18%,transparent);
      }
      .video-active:not(.settings-open) .status-reason.missed-busy:not([hidden]) {
        display:block; position:absolute; z-index:3; inset:8px 8px auto; margin:0;
        background:rgba(15,18,23,.9); color:white; max-height:30%; overflow:auto;
      }
      .video-offer-icon { --mdc-icon-size:20px; display:inline-flex; width:20px; height:20px;
        vertical-align:middle; color:var(--primary-color,#1976d2); }
      .video-offer-icon[hidden], .browser-video-hint[hidden] { display:none; }
      .browser-video-hint { display:block; margin:4px 0 10px; color:var(--secondary-text-color); }
      .status-indicator { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px; }
      .status-indicator.in_call { background: #4caf50; }
      .status-indicator.idle { background: #9e9e9e; }
      .status-indicator.unavailable { background: #f44336; }
      .status-indicator.transitioning { background: #ff9800; animation: blink 0.5s 10; }
      .status-indicator.ringing { background: #ff9800; animation: blink 0.5s 10; }
      @keyframes blink { 0%, 100% { opacity: 1; } 50% { opacity: 0.3; } }

      .stats { font-size: 0.75em; color: #666; margin-top: 8px; text-align: center; }
      .video-active .stats { display: none; }
      .outdated { color: var(--error-color, #db4437); font-size: 0.75em; text-align: center; margin-top: 8px; }
      .outdated[hidden] { display: none; }
      .error { color: #f44336; font-size: 0.85em; text-align: center; margin-top: 8px; }
      .settings-btn {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        gap: 6px;
        margin: 10px auto 0;
        border: 1px solid var(--divider-color, #ccc);
        border-radius: 6px;
        background: var(--voip-control-surface);
        color: var(--primary-text-color);
        padding: 6px 12px;
        cursor: pointer;
        font-size: 0.85em;
      }
      .settings-btn[hidden] { display: none; }
      .runtime-controls {
        display: flex;
        flex-wrap: wrap;
        justify-content: center;
        gap: 8px;
        margin-top: 10px;
      }
      .runtime-controls[hidden] { display: none; }
      .card:not(.video-active, .compact-phone) > .button-container:has(> .audio-call-summary:not([hidden])) {
        flex-direction: column;
        gap: 8px;
      }
      .audio-call-summary {
        text-align: center;
        color: var(--primary-text-color, inherit);
        font-size: 1.1rem;
        font-weight: 600;
        font-variant-numeric: tabular-nums;
      }
      .audio-call-summary[hidden] { display: none; }
      .card > .phone-activity {
        position: absolute;
        top: 0;
        overflow: auto;
        overscroll-behavior: contain;
        pointer-events: auto;
        width: calc(50% - 2 * var(--voip-fluid-space, 16px));
        margin: 0;
        padding: 0;
        list-style: none;
        font-size: .85em;
      }
      .phone-activity[hidden] { display: none; }
      .parking-activity { left: var(--voip-fluid-space, 16px); }
      .parking-activity li:has(button)::before { content:none; }
      .parking-activity button { font:inherit; font-weight:600; color:var(--primary-color,#1976d2);
        border:1px solid currentColor; border-radius:10px; padding:6px; min-height:44px;
        max-width:100%; overflow-wrap:anywhere; cursor:pointer; background:transparent; }
      .dialog-activity { right: var(--voip-fluid-space, 16px); }
      .phone-activity li {
        margin-bottom: var(--voip-fluid-space, 16px);
        display: flex;
        align-items: baseline;
        gap: .4em;
        width: max-content;
        max-width: 100%;
        overflow-wrap: anywhere;
      }
      .phone-activity li::before { content: "\\2022"; flex: none; }
      .dialog-activity li { margin-left: auto; flex-direction: row-reverse; text-align: right; }
      .phone-activity span { min-width: 0; }

      .runtime-controls .settings-btn {
        border: 0;
        background: transparent;
      }
      .settings-panel {
        margin-top: 10px;
        padding: 8px 10px;
        border-top: 1px solid var(--divider-color, #ddd);
        background: var(--voip-stack-card-surface);
        text-align: left;
      }
      .settings-panel[hidden] { display: none; }
      .quick-contacts { padding:8px 0; overflow-wrap:anywhere; text-align:start; }
      .quick-contacts summary { cursor:pointer; padding:8px 0; font-weight:600; }
      .quick-contacts p { font-size:14px; margin:4px 0; }
      .quick-contacts button { margin:0; border:0; border-radius:8px; background:transparent;
        color:var(--primary-color, #4895ee); cursor:pointer; min-height:44px; min-width:44px;
        padding:6px; font:inherit; }
      .quick-contacts button:enabled:hover { background:color-mix(in srgb,currentColor 10%,transparent); }
      .quick-contacts button:disabled { opacity:.45; cursor:default; }
      .quick-contacts ol { padding:0; margin:6px 0; container:quick-list / inline-size; }
      .quick-contacts li { display:flex; align-items:center; gap:2px; min-width:0;
        border-top:1px solid var(--divider-color,#8886); }
      .quick-contacts li > span { flex:1; min-width:0; }
      .quick-contacts li button { font-size:20px; }
      .quick-contacts .quick-handle { cursor:grab; touch-action:none; user-select:none;
        display:grid; min-width:34px; min-height:44px; place-content:center; font-size:21px; }
      .quick-contacts li.drop { outline:2px solid var(--primary-color,#4895ee); }
      @container quick-list (width < 300px) {
        .quick-contacts li { display:grid; grid-template-columns:34px repeat(3,minmax(0,1fr)); gap:0; }
        .quick-contacts .quick-handle { grid-row:1 / 3; align-self:stretch; }
        .quick-contacts li > span { grid-column:2 / -1; padding-block-start:8px; }
      }
      .quick-order button:last-child { background:var(--primary-color,#4895ee);
        color:var(--text-primary-color,#fff); padding-inline:16px; }
      .quick-contacts [role=alert] { color:var(--error-color,#c82e39); }
      .runtime-controls .settings-label { display: none; }
      .card:not(.video-active) .hold-control .settings-label { display: inline; }
      .hold-control[aria-pressed="true"] { color: var(--primary-color, #1976d2); }
      .microphone-control[aria-pressed="true"] { color: var(--warning-color, #e9b542); }
      .settings-label-icon {
        display: inline-flex;
        vertical-align: middle;
        --mdc-icon-size: 23px;
      }
      .video-active:not(.settings-open) .runtime-controls {
        flex-wrap: nowrap;
        position: absolute;
        z-index: 4;
        right: 8px;
        gap: 2px;
        bottom: 0;
        height: clamp(50px, 16%, 58px);
        margin: 0;
      }
      .video-active:not(.settings-open) .runtime-controls .settings-btn {
        width: var(--voip-video-control-size, 36px);
        height: 100%;
        margin: 0;
        padding: 0;
        border: 0;
        border-radius: 0;
        color: white;
        background: transparent;
      }
      .video-active:not(.settings-open) .runtime-controls .settings-label { display: none; }
      .video-active:not(.settings-open) .runtime-controls .settings-btn { position: relative; }
      .video-active:not(.settings-open) .voicemail-count {
        position: absolute; top: calc(50% - 20px); inset-inline-end: 0; min-width: 1.1em; padding: 0 3px; font-size: 10px;
      }
      .video-active:not(.settings-open) .runtime-controls .settings-label-icon {
        display: inline-flex;
        --mdc-icon-size: 23px;
      }
      .card.settings-open {
        overflow: auto;
        background: var(--voip-stack-card-surface);
      }
      .card.settings-open > :not(.header):not(.runtime-controls):not(.settings-panel) {
        display: none !important;
      }
      .card.settings-open .header { display: block; margin-bottom: 4px; }
      .card.settings-open .header {
        color: var(--primary-text-color);
        text-shadow: none;
      }
      .card.settings-open .runtime-controls { order: 1; margin-top: 0; }
      .card.settings-open .settings-panel {
        order: 2;
        width: 100%;
        box-sizing: border-box;
        margin-top: 8px;
      }
      /* The Dashboard owns its header and navigation. Keep native actions
       * available to that owner without drawing a second toolbar. */
      .card.dashboard-inline-controls {
        height: auto;
      }
      .card.dashboard-inline-controls > :not(.runtime-controls, .error:not(:empty)),
      .card.dashboard-inline-controls .runtime-controls [aria-controls="voip-keypad-panel"],
      .card.dashboard-inline-controls .runtime-controls [aria-controls="voip-voicemail-panel"],
      .card.dashboard-inline-controls .runtime-controls [aria-controls="voip-settings-panel"] {
        display: none !important;
      }
      .card.dashboard-inline-controls .runtime-controls {
        margin-top: 0;
      }
      .mailbox-list .mailbox-reader-tools { margin-bottom: 4px; }
      .mailbox-list .mailbox-reader-tools h3 { font-size: 1em; margin-inline-end: 8px; }
      .mailbox-rows { min-height: 0; overflow-y: auto; padding: 3px; }
      .mailbox-item {
        display: grid;
        grid-template-columns: minmax(0, 1fr) 46px;
        align-items: stretch;
        gap: 6px;
      }
      .mailbox-item + .mailbox-item { margin-top: 8px; }
      .mailbox-preview, .mailbox-play {
        display: flex;
        justify-content: center;
        min-width: 0;
        min-height: 46px;
        margin: 0;
        border: 1px solid var(--divider-color, #bbb);
        border-radius: 10px;
        font: inherit;
        cursor: pointer;
        color: var(--primary-text-color);
        background: var(--voip-control-surface);
      }
      .mailbox-preview {
        flex-direction: column;
        padding: 8px 10px;
        gap: 4px;
        text-align: start;
      }
      .mailbox-meta { display: flex; align-items: center; gap: 9px; font-weight: 500; }
      .mailbox-meta time {
        font-size: .88em;
        font-variant-numeric: tabular-nums;
        color: var(--secondary-text-color);
      }
      .mailbox-meta.unread time { color: var(--primary-color, #1976d2); }
      .mailbox-meta.unread::before {
        content: ""; flex: 0 0 7px; height: 7px; border-radius: 50%;
        background: var(--primary-color, #1976d2);
      }
      .mailbox-meta bdi, .mailbox-excerpt {
        white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
      }
      .mailbox-excerpt { color: var(--secondary-text-color); font-size: .92em; }
      .mailbox-play {
        align-items: center;
        padding: 0;
        gap: 6px;
        color: var(--primary-color, #1976d2);
        --mdc-icon-size: 26px;
      }
      article .mailbox-play { margin-top: 12px; }
      .mailbox-preview:hover, .mailbox-play:hover { background: var(--voip-control-hover-surface); }
      .mailbox-reader button:disabled { opacity: .5; cursor: default; }
      .card.mailbox-reading > :not(#voip-voicemail-panel):not(.error),
      .card.mailbox-reading > .error:empty { display: none !important; }
      .card.mailbox-reading > #voip-voicemail-panel:not([hidden]) {
        display: flex;
        flex: 1 1 auto;
        min-height: 0;
        min-width: 0;
      }
      .mailbox-reader {
        display: flex;
        flex-direction: column;
        width: 100%;
        min-width: 0;
        max-width: 68ch;
        margin-inline: auto;
        color: var(--primary-text-color);
        text-align: start;
        overflow-wrap: anywhere;
      }
      .mailbox-reader-tools {
        display: flex;
        align-items: center;
        justify-content: space-between;
        flex-wrap: wrap;
        gap: 4px;
        margin-bottom: 10px;
        border-bottom: 1px solid var(--divider-color, #bbb);
      }
      .mailbox-reader-tools button {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        min-height: 44px;
        padding: 4px 8px;
        border: 0;
        border-radius: 8px;
        color: var(--primary-color, #1976d2);
        font: inherit;
        font-weight: 500;
        background: transparent;
        cursor: pointer;
      }
      .mailbox-reader-tools ha-icon { --mdc-icon-size: 20px; }
      .mailbox-reader-tools .mailbox-delete { color: var(--error-color, #c62828); }
      .mailbox-reader-tools button:hover { background: var(--voip-control-hover-surface); }
      .mailbox-reader :focus-visible { outline: 2px solid var(--primary-color, #1976d2); outline-offset: -2px; }
      .mailbox-reader h3 {
        margin: 0;
        font-size: 1.12em;
        line-height: 1.3;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
        flex-shrink: 0;
      }
      .mailbox-reader time { margin-top: 3px; font-size: .88em; color: var(--secondary-text-color); }
      .mailbox-reader p {
        margin: 12px 0 0;
        padding: 2px 3px;
        min-height: 2.8em;
        max-height: 28rem;
        line-height: 1.55;
        white-space: pre-wrap;
        overflow-y: auto;
        user-select: text;
      }
      .voicemail-count[hidden] { display: none; }
      .voicemail-count {
        display: inline-flex; align-items: center; justify-content: center;
        min-width: 1.3em; padding: 1px 4px; border-radius: 999px;
        background: var(--error-color, #db4437); color: white; font-size: 12px;
      }
      /* The dashboard scrolls the header and settings together. A live
       * video must not constrain the hidden player's options to 280px. */
      .card.dashboard-inline-options {
        contain: none;
        height: auto;
        min-height: 0;
        overflow: visible;
        border: 0;
        box-shadow: none;
        background: transparent;
      }
      .card.dashboard-inline-options > .header,
      .card.dashboard-inline-options > .runtime-controls {
        display: none !important;
      }
      .card.dashboard-inline-options .settings-panel {
        margin-top: 0;
        border-top: 0;
        background: transparent;
      }
      .media-device-controls { margin-top: 10px; }
      .media-device-heading {
        color: var(--primary-text-color);
        font-size: .9em;
        font-weight: 600;
      }
      .media-device-row {
        display: grid;
        grid-template-columns: minmax(0, .8fr) minmax(0, 1.5fr);
        gap: 8px;
        align-items: center;
        margin-top: 8px;
        color: var(--secondary-text-color);
        font-size: .85em;
      }
      .media-device-row[hidden] { display: none; }
      .media-device-row select {
        width: 100%;
        min-width: 0;
        padding: 5px;
        color: var(--primary-text-color);
        background: var(--voip-stack-card-surface);
        border: 1px solid var(--divider-color, #ccc);
        border-radius: 5px;
      }
      .media-device-row option { color: CanvasText; background: Canvas; }
      .media-device-actions {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        margin-top: 10px;
      }
      .media-device-actions button {
        border: 1px solid var(--divider-color, #ccc);
        border-radius: 6px;
        padding: 5px 9px;
        background: var(--voip-control-surface);
        color: var(--primary-text-color);
        cursor: pointer;
      }
      .media-device-actions button[hidden] { display: none; }
      .media-device-status {
        min-height: 1em;
        margin-top: 6px;
        color: var(--secondary-text-color);
        font-size: .76em;
      }
      @media (prefers-reduced-motion: reduce) {
        .hangup-pulse, .hangup-icon { transform: none !important; transition: none; }
      }
      .auto-answer-row {
        display: grid;
        grid-template-columns: minmax(0, 1fr) auto;
        align-items: center;
        gap: 8px; margin-top: 8px; font-size: 0.85em; color: var(--secondary-text-color);
      }
      .auto-answer-row[hidden] { display: none; }
      .auto-answer-row input {
        grid-column: 2;
        grid-row: 1;
        justify-self: end;
        margin: 0;
        cursor: pointer;
        accent-color: var(--primary-color);
      }
      .auto-answer-row label {
        grid-column: 1;
        grid-row: 1;
        justify-self: start;
        cursor: pointer;
        user-select: none;
      }
      .account-groups-panel { width: 100%; }
      .account-groups-panel[hidden] { display: none; }
      .account-group-row {
        display: grid;
        grid-template-columns: minmax(0, 1fr) minmax(0, 1.35fr);
        gap: 8px;
        align-items: center;
        margin-top: 8px;
        font-size: 0.85em;
        color: var(--secondary-text-color);
      }
      .outgoing-line summary { padding: 6px 0; cursor: pointer; font-size: .85em; color: var(--secondary-text-color); }
      .line-error { color: var(--error-color); font-size: .85em; }
      .outgoing-line select { padding: 8px; border: 1px solid var(--divider-color); border-radius: 6px; background: var(--card-background-color); color: var(--primary-text-color); }
      .routing-rule { display: block; margin-top: 12px; text-align: start; }
      .account-group-row label { min-width: 0; text-align: left; }
      .account-group-row[hidden], .membership-choice[hidden], .queue-states[hidden], .auto-answer-row[hidden], .group-setup[hidden] { display:none; }
      .queue-states, .group-setup { margin-top: 10px; padding: 10px; border-radius: 8px; background: var(--secondary-background-color); text-align: start; }
      .queue-states strong, .group-setup { font-size: .85em; }
      .group-setup a { color: var(--primary-color); }
      .queue-states select { padding: 6px; border-radius: 6px; background: var(--card-background-color); color: var(--primary-text-color); border: 1px solid var(--divider-color); }
      .queue-states span { overflow-wrap: anywhere; }
      .paging-group-row[hidden] { display: none; }
      .paging-group-hint { grid-column: 1 / -1; font-size: 0.9em; }
      .membership-choice { min-width: 0; border: 1px solid var(--divider-color); border-radius: 6px; }
      .membership-choice summary { padding: 8px; cursor: pointer; overflow-wrap: anywhere; }
      .membership-options { max-height: 12rem; overflow-y: auto; padding: 0 8px 8px; }
      .membership-options label { display: flex; align-items: center; gap: 8px; padding: 6px 0; cursor: pointer; overflow-wrap: anywhere; }
      .account-group-row .membership-options input { width: auto; flex: 0 0 auto; margin: 0; }
      .account-group-row input,
      .account-group-row select {
        box-sizing: border-box;
        width: 100%;
        min-width: 0;
        font-size: 0.95em;
      }
      .favorite-buttons { display: none; }
      .compact-phone:not(.video-active) {
        flex-flow: row wrap; align-items: center; gap: 8px 12px; padding: 10px; scrollbar-gutter: auto;
      }
      .compact-phone:not(.video-active) > :is(.header, .destination-row, .keypad-panel, .outgoing-line, .runtime-controls,
        .phone-activity, .stats, .version, .error:empty),
      .compact-phone:not(.video-active) .voip-button:not(.answer, .decline, .hangup),
      .compact-phone:not(.video-active) .hangup-pulse { display: none; }
      .compact-phone > .favorite-buttons, .compact-phone > :is(.status-reason, .error, .outdated) { flex: 1 0 100%; }
      .compact-phone:not(.video-active) > .status:not(.ready) { display: flex; align-items: center; gap: 10px; }
      .compact-phone > .status { flex: 1 1 130px; min-width: 0; text-align: start; font-size: 1em;
        color: var(--primary-text-color); overflow-wrap: anywhere; }
      .compact-phone .status-line { min-width: 0; }
      .compact-phone .status-number:not([hidden]) {
        display: block; text-align: center; font-size: .85em; color: var(--secondary-text-color);
      }
      .compact-phone > .status-reason { order: 2; margin: 0; padding: 0; text-align: start; }
      .compact-phone.calls-idle > .button-container, .compact-phone > .status.ready { display: none; }
      .compact-phone:not(.video-active) > .button-container {
        flex-direction: row; flex: 0 1 auto; flex-wrap: wrap; min-height: 0; margin: 0; padding: 0; gap: 8px; order: 1;
      }
      .compact-phone:not(.video-active) .voip-button {
        width: auto; min-width: 0; min-height: 44px; aspect-ratio: auto; padding: 0 16px; border-radius: 22px;
        font-size: .95em; animation: none;
      }
      .compact-phone:not(.video-active) .voip-button.hangup { background: #f44336; }
      .compact-phone.layout-narrow:not(.video-active) > .button-container { flex: 1 0 100%; }
      .compact-phone.layout-narrow:not(.video-active) .voip-button { flex: 1 1 auto; }
      .compact-phone > .status > .call-photo { flex: none; width: 40px; height: 40px; }
      .compact-phone > .favorite-buttons:not([hidden]) {
        display: grid; grid-template-columns: repeat(auto-fit, minmax(min(132px, 100%), 1fr)); gap: 8px;
        color: var(--secondary-text-color);
      }
      .favorite-buttons > button {
        display: flex; align-items: center; gap: 10px; min-width: 0; min-height: 52px; padding: 7px 10px;
        border: 1px solid var(--divider-color, #ccc); border-radius: 14px; background: transparent;
        color: var(--primary-text-color); font: inherit; font-weight: 500; text-align: start;
        overflow-wrap: anywhere; cursor: pointer;
      }
      .favorite-buttons > button:enabled:hover { background: var(--voip-control-hover-surface); }
      .favorite-buttons > button:disabled { opacity: .5; cursor: default; }
      .favorite-buttons > button:focus-visible { outline: 2px solid var(--primary-color); outline-offset: 1px; }
      .favorite-buttons > button:not(.numbered) > .destination-number { display: none; }
      .favorite-buttons .destination-number { display: block; }
      .card.layout-compact { padding: 10px 12px; }
      .layout-compact .header { margin-bottom: 8px; }
      .layout-compact .destination-row { margin-bottom: 8px; }
      .layout-compact .destination-value { padding: 4px 0; }
      .layout-compact .button-container { gap: 12px; margin-bottom: 8px; }
      .layout-compact .offline-panel { min-height: 82px; margin-bottom: 8px; }
      .layout-compact .offline-icon ha-icon { --mdc-icon-size: 42px; }
      .layout-compact .runtime-controls { margin-top: 6px; }
      .layout-compact .settings-btn { margin-top: 6px; padding: 4px 10px; }
      .layout-compact .stats, .layout-compact .error, .layout-compact .version { margin-top: 4px; }
      .card.layout-short { padding: 8px 10px; }
      .layout-short .header { font-size: 1.05em; margin-bottom: 4px; }
      .layout-short .destination-row { margin-bottom: 4px; }
      .layout-short .destination-label { display: none; }
      .layout-short .button-container { margin-bottom: 4px; }
      .layout-short .voip-button { font-size: .85em; }
      .layout-short .offline-panel { min-height: 64px; gap: 3px; margin-bottom: 4px; }
      .layout-short .offline-icon ha-icon { --mdc-icon-size: 32px; }
      .layout-short .runtime-controls { margin-top: 4px; }
      .layout-narrow .button-container { gap: 8px; }
      .version { font-size: 0.75em; color: var(--secondary-text-color, #999); text-align: right; margin-top: 8px; }
    `;
    root.appendChild(style);

    const card = document.createElement("ha-card");
    card.className = "card";
    installWheelScrollHandoff(card);

    const videoCanvas = document.createElement("canvas");
    videoCanvas.className = "video-canvas";
    videoCanvas.hidden = true;
    videoCanvas.setAttribute("aria-label", translate("Remote SIP video"));
    const videoShade = document.createElement("div");
    videoShade.className = "video-shade";
    videoShade.hidden = true;
    const nativeCameraHost = document.createElement("div");
    nativeCameraHost.className = "native-camera";
    nativeCameraHost.hidden = true;
    card.appendChild(videoCanvas);
    card.appendChild(nativeCameraHost);
    card.appendChild(videoShade);

    const header = document.createElement("div");
    header.className = "header";
    const headerName = document.createTextNode("");
    header.appendChild(headerName);
    card.appendChild(header);

    // Destination row
    const destRow = document.createElement("div");
    destRow.className = "destination-row";
    const prevBtn = document.createElement("button");
    prevBtn.type = "button";
    prevBtn.className = "nav-btn";
    prevBtn.title = translate("Previous");
    prevBtn.setAttribute("aria-label", translate("Previous favorite"));
    prevBtn.textContent = "<";
    const destValueWrap = document.createElement("div");
    destValueWrap.className = "destination-value";
    const destLabel = document.createElement("span");
    destLabel.className = "destination-label";
    destLabel.textContent = translate("Favorites");
    destValueWrap.appendChild(destLabel);
    const destValue = document.createTextNode("");
    const destText = document.createElement("span");
    destText.className = "destination-text";
    destText.appendChild(destValue);
    destValueWrap.appendChild(destText);
    const destSelect = document.createElement("select");
    destSelect.className = "destination-select";
    destSelect.setAttribute("aria-label", translate("Favorites"));
    destSelect.hidden = true;
    destValueWrap.appendChild(destSelect);
    const nextBtn = document.createElement("button");
    nextBtn.type = "button";
    nextBtn.className = "nav-btn";
    nextBtn.title = translate("Next");
    nextBtn.setAttribute("aria-label", translate("Next favorite"));
    nextBtn.textContent = ">";
    destRow.appendChild(prevBtn);
    destRow.appendChild(destValueWrap);
    destRow.appendChild(nextBtn);
    card.appendChild(destRow);

    const favoriteButtons = document.createElement("div");
    favoriteButtons.className = "favorite-buttons";
    favoriteButtons.hidden = true;
    card.appendChild(favoriteButtons);

    const keypadPanel = document.createElement("div");
    keypadPanel.className = "keypad-panel";
    keypadPanel.id = "voip-keypad-panel";
    keypadPanel.hidden = true;
    const keypadInput = document.createElement("input");
    keypadInput.className = "keypad-input";
    keypadInput.type = "text";
    keypadInput.inputMode = "tel";
    keypadInput.autocomplete = "off";
    keypadInput.spellcheck = false;
    keypadInput.placeholder = translate("Number, name or SIP URI");
    keypadInput.setAttribute("aria-label", translate("Number, name or SIP URI"));
    keypadPanel.appendChild(keypadInput);
    const keypadGrid = document.createElement("div");
    keypadGrid.className = "keypad-grid";
    const keypadKeys = {};
    for (const key of ["1", "2", "3", "4", "5", "6", "7", "8", "9", "*", "0", "#", "Clear", "⌫"]) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "keypad-key";
      btn.textContent = translate(key);
      if (key === "Clear") btn.setAttribute("aria-label", translate("Clear destination"));
      if (key === "⌫") btn.setAttribute("aria-label", translate("Delete last character"));
      keypadKeys[key] = btn;
      keypadGrid.appendChild(btn);
    }
    keypadPanel.appendChild(keypadGrid);
    card.appendChild(keypadPanel);

    const offlinePanel = document.createElement("div");
    offlinePanel.className = "offline-panel";
    offlinePanel.setAttribute("role", "status");
    offlinePanel.hidden = true;
    const offlineIcon = document.createElement("div");
    offlineIcon.className = "offline-icon";
    const offlineHaIcon = document.createElement("ha-icon");
    offlineHaIcon.setAttribute("icon", "mdi:phone-off");
    offlineIcon.appendChild(offlineHaIcon);
    const offlineTitle = document.createElement("div");
    offlineTitle.className = "offline-title";
    offlineTitle.textContent = translate("ESP unavailable");
    offlinePanel.appendChild(offlineIcon);
    offlinePanel.appendChild(offlineTitle);
    card.appendChild(offlinePanel);

    const audioCallSummary = document.createElement("div");
    audioCallSummary.className = "audio-call-summary";
    audioCallSummary.hidden = true;
    const audioCallDuration = document.createElement("span");
    audioCallDuration.className = "call-duration";
    audioCallSummary.appendChild(audioCallDuration);

    // Button container with all four action buttons + a placeholder.
    // Visibility toggled in _render via [hidden].
    const buttonContainer = document.createElement("div");
    buttonContainer.className = "button-container";
    const answerBtn = document.createElement("button");
    answerBtn.type = "button";
    answerBtn.className = "voip-button small answer";
    answerBtn.textContent = translate("Answer");
    const declineBtn = document.createElement("button");
    declineBtn.type = "button";
    declineBtn.className = "voip-button small decline";
    declineBtn.textContent = translate("Decline");
    const hangupBtn = document.createElement("button");
    hangupBtn.type = "button";
    hangupBtn.className = "voip-button hangup";
    hangupBtn.setAttribute("aria-label", translate("Hang up call"));
    const hangupPulse = document.createElement("span");
    hangupPulse.className = "hangup-pulse";
    hangupPulse.setAttribute("aria-hidden", "true");
    hangupBtn.appendChild(hangupPulse);
    let photo;
    function renderCallPhoto(url, incoming, compact = false) {
      // Only accept the local contact photo capability issued by HA.
      if (!CONTACT_PHOTO.test(url)) {
        photo?.remove();
        photo = null;
        return;
      }
      if (photo?.getAttribute("src") !== url) {
        photo?.remove();
        photo = document.createElement("img");
        photo.className = "call-photo";
        photo.alt = "";
        photo.hidden = true;
        photo.onload = event => { event.currentTarget.hidden = false; };
        photo.src = url;
      }
      const host = compact ? statusRow : incoming ? buttonContainer : hangupPulse;
      if (photo.parentElement === host) return;
      if (compact) statusRow.prepend(photo);
      else if (incoming) declineBtn.before(photo);
      else hangupPulse.append(photo);
    }
    const hangupLabel = document.createElement("span");
    hangupLabel.className = "hangup-label";
    hangupLabel.textContent = translate("Hang up");
    const hangupIcon = document.createElement("span");
    hangupIcon.className = "hangup-icon";
    const hangupHaIcon = document.createElement("ha-icon");
    hangupHaIcon.setAttribute("icon", "mdi:phone-hangup");
    hangupIcon.appendChild(hangupHaIcon);
    const hangupCopy = document.createElement("span");
    hangupCopy.className = "hangup-copy";
    const hangupState = document.createElement("span");
    hangupState.className = "hangup-state";
    hangupState.textContent = translate("In call");
    const hangupPeer = document.createElement("span");
    hangupPeer.className = "hangup-peer";
    hangupCopy.appendChild(hangupState);
    hangupCopy.appendChild(hangupPeer);
    const hangupDuration = document.createElement("span");
    hangupDuration.className = "hangup-duration";
    hangupDuration.textContent = "00:00";
    const hangupStats = document.createElement("span");
    hangupStats.className = "hangup-stats";
    hangupStats.hidden = true;
    hangupBtn.appendChild(hangupLabel);
    hangupBtn.appendChild(hangupIcon);
    const callBtn = document.createElement("button");
    callBtn.type = "button";
    callBtn.className = "voip-button call";
    callBtn.textContent = translate("Call");
    callBtn.setAttribute("aria-label", translate("Call"));
    callBtn.title = translate("Call");
    const placeholderBtn = document.createElement("button");
    placeholderBtn.type = "button";
    placeholderBtn.className = "voip-button";
    placeholderBtn.textContent = "...";
    placeholderBtn.disabled = true;
    buttonContainer.appendChild(answerBtn);
    buttonContainer.appendChild(declineBtn);
    buttonContainer.appendChild(audioCallSummary);
    buttonContainer.append(hangupBtn, hangupCopy, hangupStats, hangupDuration);
    buttonContainer.append(callBtn);
    buttonContainer.appendChild(placeholderBtn);
    card.appendChild(buttonContainer);
    const outgoingLine = new OutgoingLine();
    card.appendChild(outgoingLine.panel);

    // Status line + optional reason on its own row
    const statusRow = document.createElement("div");
    statusRow.className = "status";
    statusRow.setAttribute("role", "status");
    statusRow.setAttribute("aria-live", "polite");
    const statusIndicator = document.createElement("span");
    statusIndicator.className = "status-indicator idle";
    const statusLine = document.createElement("span");
    statusLine.className = "status-line";
    statusRow.appendChild(statusLine);
    statusLine.appendChild(statusIndicator);
    const videoOfferIcon = document.createElement("ha-icon");
    videoOfferIcon.className = "video-offer-icon";
    videoOfferIcon.setAttribute("icon", "mdi:video");
    videoOfferIcon.setAttribute("aria-hidden", "true");
    videoOfferIcon.hidden = true;
    statusLine.appendChild(videoOfferIcon);
    statusLine.appendChild(document.createTextNode(" "));
    const statusText = document.createTextNode("");
    statusLine.appendChild(statusText);
    const statusNumber = document.createElement("span");
    statusNumber.className = "status-number";
    statusNumber.hidden = true;
    statusLine.appendChild(statusNumber);
    card.appendChild(statusRow);

    const statusReason = document.createElement("div");
    statusReason.className = "status-reason";
    statusReason.setAttribute("aria-live", "polite");
    statusReason.hidden = true;
    card.appendChild(statusReason);

    const runtimeControls = document.createElement("div");
    runtimeControls.className = "runtime-controls";

    const microphoneBtn = document.createElement("button");
    microphoneBtn.type = "button";
    microphoneBtn.className = "settings-btn microphone-control";
    microphoneBtn.hidden = true;
    const microphoneLabel = document.createElement("span");
    microphoneLabel.className = "settings-label";
    const microphoneIcon = document.createElement("ha-icon");
    microphoneIcon.className = "settings-label-icon";
    microphoneBtn.append(microphoneIcon, microphoneLabel);
    microphoneBtn.setAttribute("aria-pressed", "false");
    runtimeControls.appendChild(microphoneBtn);

    const holdBtn = document.createElement("button");
    holdBtn.type = "button";
    holdBtn.className = "settings-btn hold-control";
    holdBtn.hidden = true;
    const holdIcon = document.createElement("ha-icon");
    holdIcon.className = "settings-label-icon";
    const holdLabel = document.createElement("span");
    holdLabel.className = "settings-label";
    holdBtn.append(holdIcon, holdLabel);
    runtimeControls.appendChild(holdBtn);

    const keypadBtn = document.createElement("button");
    keypadBtn.type = "button";
    keypadBtn.className = "settings-btn";
    const keypadLabel = document.createElement("span");
    keypadLabel.className = "settings-label";
    keypadLabel.textContent = translate("Keypad");
    const keypadIcon = document.createElement("ha-icon");
    keypadIcon.className = "settings-label-icon";
    keypadIcon.setAttribute("icon", "mdi:dialpad");
    keypadBtn.appendChild(keypadLabel);
    keypadBtn.appendChild(keypadIcon);
    keypadBtn.setAttribute("aria-label", translate("Keypad"));
    keypadBtn.setAttribute("aria-controls", "voip-keypad-panel");
    keypadBtn.setAttribute("aria-expanded", "false");
    runtimeControls.appendChild(keypadBtn);

    const voicemailBtn = document.createElement("button");
    voicemailBtn.type = "button";
    voicemailBtn.className = "settings-btn";
    const voicemailLabel = document.createElement("span");
    voicemailLabel.className = "settings-label";
    voicemailLabel.textContent = translate("Voicemail");
    const voicemailIcon = document.createElement("ha-icon");
    voicemailIcon.className = "settings-label-icon";
    voicemailIcon.setAttribute("icon", "mdi:voicemail");
    const voicemailCount = document.createElement("span");
    voicemailCount.className = "voicemail-count";
    voicemailCount.setAttribute("aria-hidden", "true");
    voicemailCount.hidden = true;
    voicemailBtn.append(voicemailLabel, voicemailIcon, voicemailCount);
    voicemailBtn.setAttribute("aria-label", translate("Voicemail"));
    voicemailBtn.title = translate("Voicemail");
    voicemailBtn.hidden = true;
    voicemailBtn.setAttribute("aria-controls", "voip-voicemail-panel");
    runtimeControls.appendChild(voicemailBtn);
    const parkBtn = document.createElement("button");
    parkBtn.type = "button";
    parkBtn.className = "settings-btn";
    const parkLabel = document.createElement("span");
    parkLabel.className = "settings-label";
    parkLabel.textContent = translate("Park call");
    const parkIcon = document.createElement("ha-icon");
    parkIcon.className = "settings-label-icon";
    parkIcon.setAttribute("icon", "mdi:parking");
    parkBtn.append(parkLabel, parkIcon);
    parkBtn.setAttribute("aria-label", translate("Park call"));
    parkBtn.title = translate("Park call");
    parkBtn.hidden = true;
    runtimeControls.appendChild(parkBtn);
    const transferBtn = document.createElement("button");
    const transferHangupBtn = document.createElement("button");
    for (const [button, icon, label] of [
      [transferBtn, "mdi:phone-forward", "Transfer call"],
      [transferHangupBtn, "mdi:phone-hangup", "Hang up call"],
    ]) {
      button.type = "button";
      button.className = "settings-btn";
      const image = document.createElement("ha-icon");
      image.className = "settings-label-icon";
      image.setAttribute("icon", icon);
      const copy = document.createElement("span");
      copy.className = "settings-label";
      copy.textContent = translate(label);
      button.append(image, copy);
      button.title = translate(label);
      button.setAttribute("aria-label", translate(label));
      button.hidden = true;
      runtimeControls.appendChild(button);
    }
    const recordBtn = document.createElement("button");
    recordBtn.type = "button";
    recordBtn.className = "settings-btn";
    recordBtn.textContent = translate("Record call");
    recordBtn.hidden = true;
    runtimeControls.appendChild(recordBtn);
    const parkingNotice = document.createElement("ul");
    parkingNotice.className = "phone-activity parking-activity";
    parkingNotice.hidden = true;
    parkingNotice.setAttribute("role", "list");
    parkingNotice.setAttribute("aria-live", "polite");
    card.appendChild(parkingNotice);
    const phoneActivity = document.createElement("ul");
    phoneActivity.className = "phone-activity dialog-activity";
    phoneActivity.hidden = true;
    phoneActivity.setAttribute("role", "list");
    phoneActivity.setAttribute("aria-live", "polite");
    card.appendChild(phoneActivity);
    const voicemailPanel = document.createElement("div");
    voicemailPanel.id = "voip-voicemail-panel";
    voicemailPanel.hidden = true;
    voicemailPanel.setAttribute("aria-label", translate("Voicemail"));
    card.appendChild(voicemailPanel);

    const settingsBtn = document.createElement("button");
    settingsBtn.type = "button";
    settingsBtn.className = "settings-btn";
    const settingsLabel = document.createElement("span");
    settingsLabel.className = "settings-label";
    settingsLabel.textContent = translate("Options");
    const settingsLabelIcon = document.createElement("ha-icon");
    settingsLabelIcon.className = "settings-label-icon";
    settingsLabelIcon.setAttribute("icon", "mdi:tune-variant");
    settingsBtn.appendChild(settingsLabel);
    settingsBtn.appendChild(settingsLabelIcon);
    settingsBtn.setAttribute("aria-label", translate("Options"));
    settingsBtn.title = translate("Options");
    settingsBtn.setAttribute("aria-controls", "voip-settings-panel");
    settingsBtn.setAttribute("aria-expanded", "false");
    runtimeControls.appendChild(settingsBtn);
    card.appendChild(runtimeControls);

    const settingsPanel = document.createElement("div");
    settingsPanel.className = "settings-panel";
    settingsPanel.id = "voip-settings-panel";
    settingsPanel.hidden = true;
    const popupSettings = document.createElement("a");
    popupSettings.textContent = translate("Call popups");
    popupSettings.className = "popup-settings";
    settingsPanel.appendChild(popupSettings);
    const quickContacts = document.createElement("details");
    quickContacts.className = "quick-contacts";
    quickContacts.hidden = true;
    settingsPanel.appendChild(quickContacts);

    // Auto-answer toggle
    const autoAnswerRow = document.createElement("div");
    autoAnswerRow.className = "auto-answer-row";
    const autoAnswerCheckbox = document.createElement("input");
    autoAnswerCheckbox.type = "checkbox";
    autoAnswerCheckbox.id = "auto-answer-cb";
    const autoAnswerLabel = document.createElement("label");
    autoAnswerLabel.htmlFor = "auto-answer-cb";
    autoAnswerLabel.textContent = translate("Auto Answer");
    autoAnswerRow.appendChild(autoAnswerCheckbox);
    autoAnswerRow.appendChild(autoAnswerLabel);
    settingsPanel.appendChild(autoAnswerRow);

    const dndRow = document.createElement("div");
    dndRow.className = "auto-answer-row";
    const dndCheckbox = document.createElement("input");
    dndCheckbox.type = "checkbox";
    dndCheckbox.id = "sip-account-dnd-cb";
    const dndLabel = document.createElement("label");
    dndLabel.htmlFor = "sip-account-dnd-cb";
    dndLabel.textContent = translate("Do Not Disturb");
    dndRow.appendChild(dndCheckbox);
    dndRow.appendChild(dndLabel);
    settingsPanel.appendChild(dndRow);

    const mailboxRow = document.createElement("label");
    mailboxRow.className = "auto-answer-row";
    mailboxRow.hidden = true;
    const mailboxCheckbox = document.createElement("input");
    mailboxCheckbox.type = "checkbox";
    mailboxRow.appendChild(mailboxCheckbox);
    const mailboxLabel = document.createElement("span");
    mailboxLabel.textContent = translate("Enable this phone's mailbox");
    mailboxRow.appendChild(mailboxLabel);
    settingsPanel.appendChild(mailboxRow);
    const mailboxHelp = document.createElement("small");
    mailboxHelp.textContent = translate("Disabling the mailbox permanently deletes its messages and settings.");
    mailboxHelp.style.display = "block";
    mailboxLabel.appendChild(mailboxHelp);

    const ringtoneRow = document.createElement("div");
    ringtoneRow.className = "auto-answer-row";
    const ringtoneCheckbox = document.createElement("input");
    ringtoneCheckbox.type = "checkbox";
    ringtoneCheckbox.id = "sip-account-ringtone-cb";
    const ringtoneLabel = document.createElement("label");
    ringtoneLabel.htmlFor = "sip-account-ringtone-cb";
    ringtoneLabel.textContent = translate("Ringtone");
    ringtoneRow.appendChild(ringtoneCheckbox);
    ringtoneRow.appendChild(ringtoneLabel);
    settingsPanel.appendChild(ringtoneRow);

    const ringtoneSourceRow = document.createElement("label");
    ringtoneSourceRow.className = "media-device-row";
    ringtoneSourceRow.hidden = true;
    ringtoneSourceRow.textContent = translate("Ringtone sound");
    const ringtoneSource = document.createElement("select");
    ringtoneSource.setAttribute("aria-label", translate("Ringtone sound"));
    ringtoneSourceRow.appendChild(ringtoneSource);
    settingsPanel.appendChild(ringtoneSourceRow);

    const microphoneAntiAliasRow = document.createElement("div");
    microphoneAntiAliasRow.className = "auto-answer-row";
    microphoneAntiAliasRow.hidden = true;
    const microphoneAntiAliasCheckbox = document.createElement("input");
    microphoneAntiAliasCheckbox.type = "checkbox";
    microphoneAntiAliasCheckbox.id = "sip-account-microphone-anti-alias-cb";
    const microphoneAntiAliasLabel = document.createElement("label");
    microphoneAntiAliasLabel.htmlFor =
      "sip-account-microphone-anti-alias-cb";
    microphoneAntiAliasLabel.textContent = translate("Microphone anti-alias filter");
    microphoneAntiAliasRow.appendChild(microphoneAntiAliasCheckbox);
    microphoneAntiAliasRow.appendChild(microphoneAntiAliasLabel);
    settingsPanel.appendChild(microphoneAntiAliasRow);

    const videoCameraRow = document.createElement("div");
    videoCameraRow.className = "auto-answer-row";
    videoCameraRow.hidden = true;
    const videoCameraCheckbox = document.createElement("input");
    videoCameraCheckbox.type = "checkbox";
    videoCameraCheckbox.id = "sip-account-video-camera-cb";
    const videoCameraLabel = document.createElement("label");
    videoCameraLabel.htmlFor = "sip-account-video-camera-cb";
    videoCameraLabel.textContent = translate("Send Camera");
    videoCameraRow.appendChild(videoCameraCheckbox);
    videoCameraRow.appendChild(videoCameraLabel);
    settingsPanel.appendChild(videoCameraRow);
    const browserVideoHint = document.createElement("small");
    browserVideoHint.className = "browser-video-hint";
    browserVideoHint.id = "browser-video-hint";
    browserVideoHint.hidden = true;
    videoCameraCheckbox.setAttribute("aria-describedby", browserVideoHint.id);
    settingsPanel.appendChild(browserVideoHint);

    const idleMediaDevices = buildMediaDeviceControls("voip-settings-media", translate);
    settingsPanel.appendChild(idleMediaDevices.root);

    const accountGroupsPanel = document.createElement("div");
    accountGroupsPanel.className = "account-groups-panel";
    accountGroupsPanel.hidden = true;

    const extensionRow = document.createElement("div");
    extensionRow.className = "account-group-row";
    const extensionLabel = document.createElement("label");
    extensionLabel.htmlFor = "sip-account-extension";
    extensionLabel.textContent = translate("Extension");
    const extensionInput = document.createElement("input");
    extensionInput.type = "text";
    extensionInput.id = "sip-account-extension";
    extensionInput.inputMode = "numeric";
    extensionInput.autocomplete = "off";
    extensionRow.appendChild(extensionLabel);
    extensionRow.appendChild(extensionInput);
    accountGroupsPanel.appendChild(extensionRow);

    const membershipControls = {
      ring_group: buildMembershipControls("sip-account-ring-group", "Ring Group", translate),
      conference_group: buildMembershipControls("sip-account-conference-group", "Conference Group", translate),
      queues: buildMembershipControls("phone-queues", "Queues", translate),
      paging_groups: buildMembershipControls("phone-paging-groups", "Paging groups", translate),
    };
    accountGroupsPanel.append(membershipControls.ring_group.row, membershipControls.queues.row);
    const queueStates = document.createElement("div");
    queueStates.className = "queue-states";
    accountGroupsPanel.appendChild(queueStates);

    const pagingGroupRow = membershipControls.paging_groups.row;
    pagingGroupRow.classList.add("paging-group-row");
    pagingGroupRow.hidden = true;
    const pagingGroupHint = document.createElement("div");
    pagingGroupHint.className = "paging-group-hint";
    pagingGroupHint.textContent = translate("Choose the existing groups whose announcements this phone should receive.");
    pagingGroupRow.appendChild(pagingGroupHint);
    accountGroupsPanel.appendChild(pagingGroupRow);

    accountGroupsPanel.appendChild(membershipControls.conference_group.row);

    const conferenceRingRow = document.createElement("div");
    conferenceRingRow.className = "auto-answer-row";
    const conferenceRingCheckbox = document.createElement("input");
    conferenceRingCheckbox.type = "checkbox";
    conferenceRingCheckbox.id = "sip-account-conference-ring";
    const conferenceRingLabel = document.createElement("label");
    conferenceRingLabel.htmlFor = "sip-account-conference-ring";
    conferenceRingLabel.textContent = translate("Ring On Conference");
    conferenceRingRow.appendChild(conferenceRingCheckbox);
    conferenceRingRow.appendChild(conferenceRingLabel);
    accountGroupsPanel.appendChild(conferenceRingRow);
    const groupSetup = document.createElement("div");
    groupSetup.className = "group-setup";
    const settings = document.createElement("a");
    settings.href = "/config/integrations/integration/voip_stack";
    settings.target = "_blank";
    settings.rel = "noopener";
    settings.textContent = translate("Open VoIP Stack settings");
    const steps = document.createElement("span");
    groupSetup.append(settings, steps);
    accountGroupsPanel.appendChild(groupSetup);
    settingsPanel.appendChild(accountGroupsPanel);
    const routingPanel = document.createElement("details");
    routingPanel.hidden = true;
    routingPanel.className = "account-groups-panel";
    const routingSummary = document.createElement("summary");
    routingSummary.textContent = translate("Call routing");
    routingPanel.appendChild(routingSummary);
    const routingControls = {};
    for (const [field, label] of [
      ["forward", "Always forward to"], ["busy", "When busy or Do not disturb"],
      ["unavailable", "When unavailable"], ["no_answer", "When nobody answers"],
    ]) {
      const picker = document.createElement("ha-generic-picker");
      picker.className = "routing-rule";
      picker.label = translate(label);
      routingPanel.appendChild(picker);
      routingControls[field] = picker;
    }
    const ringingControls = {};
    for (const [field, label, type] of [
      ["enabled", "Override PBX ringing limit", "checkbox"],
      ["seconds", "Ringing seconds (0 = unlimited)", "number"],
    ]) {
      const row = document.createElement("label");
      row.className = type === "checkbox" ? "auto-answer-row" : "account-group-row";
      const title = document.createElement("span");
      title.textContent = translate(label);
      const input = document.createElement("input");
      input.type = type;
      if (type === "number") { input.min = "0"; input.max = "3600"; }
      row.append(title, input);
      routingPanel.appendChild(row);
      ringingControls[field] = input;
      ringingControls[`${field}Row`] = row;
    }
    ringingControls.save = document.createElement("button");
    ringingControls.save.type = "button";
    ringingControls.save.textContent = translate("Save ringing timeout");
    routingPanel.appendChild(ringingControls.save);
    const trunkRow = document.createElement("label");
    trunkRow.className = "account-group-row";
    const trunkLabel = document.createElement("span");
    trunkLabel.textContent = translate("Outgoing SIP trunk");
    const trunkSelect = document.createElement("select");
    trunkRow.appendChild(trunkLabel);
    trunkRow.appendChild(trunkSelect);
    routingPanel.appendChild(trunkRow);
    settingsPanel.appendChild(routingPanel);
    card.appendChild(settingsPanel);

    const stats = document.createElement("div");
    stats.className = "stats";
    card.appendChild(stats);

    const err = document.createElement("div");
    err.className = "error";
    err.setAttribute("role", "alert");
    card.appendChild(err);

    const outdated = document.createElement("div");
    outdated.className = "outdated";
    outdated.setAttribute("role", "status");
    outdated.textContent = translate(OUTDATED_CARD);
    outdated.hidden = true;
    card.appendChild(outdated);

    const version = document.createElement("div");
    version.className = "version";
    version.textContent = "v" + cardVersion;
    settingsPanel.appendChild(version);

    root.appendChild(card);

    this._els = {
      card, videoCanvas, nativeCameraHost, videoShade,
      header, headerName,
      destRow, destValueWrap, destLabel, destValue, destSelect, prevBtn, nextBtn, offlinePanel,
      keypadPanel, keypadInput, keypadKeys, keypadGrid,
      statusRow, renderCallPhoto, answerBtn, declineBtn, hangupBtn, hangupState, hangupPeer, hangupStats, hangupDuration, callBtn, placeholderBtn,
      statusIndicator, statusText, statusNumber, statusReason, videoOfferIcon, browserVideoHint,
      audioCallSummary, audioCallDuration, microphoneBtn, microphoneLabel, microphoneIcon, holdBtn, holdIcon, holdLabel,
      transferLabel: transferBtn.querySelector(".settings-label"),
      runtimeControls, keypadBtn, keypadLabel, keypadIcon, settingsBtn, settingsPanel, popupSettings, voicemailBtn, voicemailCount, voicemailPanel, parkBtn, transferBtn, transferHangupBtn, parkingNotice, phoneActivity, recordBtn,
      outgoingLine, routingPanel, routingControls, ringingControls, trunkRow, trunkSelect,
      autoAnswerRow, autoAnswerCheckbox, dndRow, dndCheckbox, ringtoneRow, ringtoneCheckbox, ringtoneSourceRow, ringtoneSource,
      mailboxRow, mailboxCheckbox,
      microphoneAntiAliasRow, microphoneAntiAliasCheckbox,
      videoCameraRow, videoCameraCheckbox,
      mediaDeviceViews: [idleMediaDevices],
      accountGroupsPanel, groupSetup, pagingGroupHint, extensionRow, extensionInput, membershipControls, queueStates, quickContacts, favoriteButtons,
      conferenceRingRow, conferenceRingCheckbox,
      stats, err, outdated,
    };

    this._attachEventHandlers();
    this._observeLayout();
  }

export function buildUnconfiguredCardSkeleton(cardVersion) {
    const translate = (value) => this._t ? this._t(value) : value;
    const root = this.shadowRoot;
    root.replaceChildren();

    const style = document.createElement("style");
    style.textContent = `
      :host { display: block; height: 100%; min-height: 0; }
      .card {
        box-sizing: border-box;
        height: 100%;
        min-height: 0;
        overflow: auto;
        padding: 16px;
      }
      .header { font-size: 1.2em; font-weight: 500; margin-bottom: 16px; color: var(--primary-text-color); text-align: center; }
      .header[hidden] { display: none; }
      .unconfigured { text-align: center; color: var(--secondary-text-color); padding: 20px; font-style: italic; }
    `;
    root.appendChild(style);

    const card = document.createElement("ha-card");
    card.className = "card";
    installWheelScrollHandoff(card);

    const header = document.createElement("div");
    header.className = "header";
    const headerName = document.createTextNode("");
    header.appendChild(headerName);
    card.appendChild(header);

    const unconfigured = document.createElement("div");
    unconfigured.className = "unconfigured";
    unconfigured.textContent = translate("Please configure the card to select an VoIP device.");
    card.appendChild(unconfigured);

    root.appendChild(card);

    this._els = { header, headerName };
    this._observeLayout();
  }
