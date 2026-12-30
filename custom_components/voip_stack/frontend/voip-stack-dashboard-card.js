// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/** Operator dashboard: a view and command surface over the shared phone engine. */
const VERSION = (() => { try { return new URL(import.meta.url).searchParams.get("v") || "dev"; } catch (_) { return "dev"; } })();
const { voipStackEngine } = await import(`./voip-stack-engine.js?v=${encodeURIComponent(VERSION)}`);
const { VoipEntityIds } = await import(`./voip-stack-entity-ids.js?v=${encodeURIComponent(VERSION)}`);
const { openPhonebook, stillListed, favoriteOptions } = await import(`./voip-stack-phonebook.js?v=${encodeURIComponent(VERSION)}`);
const { voipStackTranslate } = await import(`./voip-stack-i18n.js?v=${encodeURIComponent(VERSION)}`);
const { formatCallError, phoneCallPresentation, hasIncomingVideoOffer, publicDialTarget, parkedCalls, stillParked } = await import(`./voip-stack-card-model.js?v=${encodeURIComponent(VERSION)}`);
const { OUTDATED_CARD, renderMailboxIndicator } = await import(`./voip-stack-card-view.js?v=${encodeURIComponent(VERSION)}`);
const {
  normaliseDashboardConfig, dashboardRoster, ownerDeviceInfo, AccountDirectory,
  dashboardSections, phonePresentation, dashboardCanCall, dashboardPeerName, dashboardPeerDevice,
  dashboardPickupCandidate, dashboardColumnCount, dashboardTranslate, dashboardIconFor, dashboardTypeFor,
} = await import(`./voip-stack-dashboard-model.js?v=${encodeURIComponent(VERSION)}`);
const { buildDashboardSkeleton, buildDashboardTile, dashboardElement, dashboardIcon, renderDashboardPhoto } = await import(`./voip-stack-dashboard-view.js?v=${encodeURIComponent(VERSION)}`);
await import(`./voip-stack-dashboard-card-editor.js?v=${encodeURIComponent(VERSION)}`);

class VoipStackDashboardCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._entityIds = new VoipEntityIds();
    this._devices = [];
    this._devicesRevision = 0;
    this._roster = [];
    this._rosterRaw = null;
    this._accountDirectory = new AccountDirectory(() => this._render());
    this._tiles = new Map();
    this._tileData = new Map();
    this._commandKeys = new WeakMap();
    this._guardPresses();
    this._epoch = 0;
    this._pending = "";
    this._error = "";
    this._ownerSnapshot = null;
    this._ownerSelector = "";
    this._phonePresentation = {video:false,settings:false,keypad:false,transfer:false,controls:false,keypadAvailable:false,optionsAvailable:false};
    this._videoFocusCallId = "";
    this._connectionReady = () => {
      if (!this.isConnected) return;
      this._entityIds.update(this._hass, () => this._catalogChanged());
      this._bind();
    };
    this._engineListener = () => {
      this._render();
      const owner = this._owner();
      if (owner?.browser_client && voipStackEngine.videoVisible && voipStackEngine.endpointId === owner.endpoint_id &&
          this._videoFocusCallId !== voipStackEngine.callId) {
        this._videoFocusCallId = voipStackEngine.callId;
        const otherDashboard = voipStackEngine.videoCanvasOwner?.hasAttribute?.("data-dashboard-phone") &&
          voipStackEngine.videoCanvasOwner !== this._phoneView;
        if (!otherDashboard) this._phoneView?.focusPhoneView?.();
      }
    };
    this._resizeObserver = new ResizeObserver(() => this._measure());
  }

  _t(text) { return dashboardTranslate(this._hass?.language, text, (value) => voipStackTranslate(this._hass, value)); }

  get _store() { return voipStackEngine.phoneStateSnapshot(); }

  // A call can be replaced between pointerdown and click. A touch can even
  // finish over a different button after the details list has been rebuilt.
  // Compare the rendered intent, not the DOM node or the monitor revision.
  _guardPresses() {
    const root = this.shadowRoot;
    if (!root?.addEventListener) return;
    const key = event => {
      const button = event.composedPath().find(node => this._commandKeys.has(node));
      return button && !button.disabled ? this._commandKeys.get(button) : null;
    };
    // A keyboard click must not consume a press still held by the pointer.
    const pressed = {};
    let hold;
    const cancelHold = () => {
      clearTimeout(hold?.timer);
      hold = null;
    };
    root.addEventListener("pointerdown", event => {
      cancelHold();
      if (!event.isPrimary) return;
      pressed.pointer = key(event);
      if (event.button !== 0 || !pressed.pointer || !this._canOpenPhonebook(this._owner())) return;
      const button = event.composedPath().find(node => node.classList?.contains("tile-main"));
      const tileKey = button?.closest("[data-key]")?.dataset.key;
      const target = this._tileData.get(tileKey);
      if (!target?.id || target.owner) return;
      const {clientX:x, clientY:y, pointerId} = event;
      hold = {button, x, y, pointerId, timer:setTimeout(() => {
        if (!button.isConnected || button.disabled || this._commandKeys.get(button) !== pressed.pointer ||
            this._tileData.get(tileKey)?.id !== target.id || !this._directory?.length) return;
        const favorite = favoriteOptions(this._directory, target.id, row => this._depositAddress(row));
        if (!favorite || !this._canOpenPhonebook(this._owner())) return;
        pressed.pointer = null;
        this._openPhonebook(favorite);
      }, 500)};
    }, true);
    root.addEventListener("contextmenu", event => {
      if (hold && event.composedPath().includes(hold.button)) event.preventDefault();
    }, true);
    root.addEventListener("pointermove", event => {
      if (hold?.pointerId === event.pointerId && Math.hypot(event.clientX-hold.x, event.clientY-hold.y) > 10) {
        pressed.pointer = null;
        cancelHold();
      }
    }, true);
    root.addEventListener("pointerup", cancelHold, true);
    root.addEventListener("pointercancel", event => {
      cancelHold();
      if (event.isPrimary) delete pressed.pointer;
    }, true);
    root.addEventListener("keydown", event => {
      if (!["Enter", " "].includes(event.key)) return;
      if (!event.repeat) pressed.keyboard = key(event);
      else if (key(event)) event.preventDefault();
    }, true);
    root.addEventListener("click", event => {
      const source = event.pointerType || event.detail ? "pointer" : "keyboard";
      const start = pressed[source];
      delete pressed[source];
      // Assistive technology may activate a button without a preceding press.
      if (start === undefined || start === key(event)) return;
      event.preventDefault();
      event.stopImmediatePropagation();
    }, true);
  }

  _bindCommand(button, action, owner, call, target) {
    const key = JSON.stringify([this._epoch, owner?.endpoint_id, owner?.device_id, action,
      call?.call_id || call?.id, call?.generation, call?.dial_id, call?.leg_id,
      target?.tile_key, target?.device_id, target?.name, target && publicDialTarget(target)]);
    this._commandKeys.set(button, key);
    return key;
  }

  setConfig(config) {
    const value = normaliseDashboardConfig(config);
    if (value.device_id !== this._config.device_id) {
      this._epoch++;
      this._releaseOwner();
      this._ownerSnapshot = null;
      // The mounted phone publishes its new controls during setConfig.
      // Clearing them first would disable and blur the focused header button
      // when the previous controller synchronously notifies its release.
      this._videoFocusCallId = "";
      this._pending = "";
      this._error = "";
      this._els?.dialog.close();
    }
    this._config = value;
    this._configurePhoneView();
    this._renderKey = "";
    if (this.isConnected) this._bindOwner();
    this._render();
  }

  set hass(hass) {
    const languageChanged = this._hass?.language !== hass?.language;
    this._hass = hass;
    if (this._phoneView) this._phoneView.hass = hass;
    if (languageChanged && this._els) {
      this._els.localize();
      this._renderKey = "";
    }
    this._entityIds.update(hass, () => this._catalogChanged());
    if (this.isConnected) this._bind();
    this._readRoster();
    this._render();
  }

  connectedCallback() {
    this._epoch++;
    this._pending = "";
    this._connection?.addEventListener?.("ready", this._connectionReady);
    voipStackEngine.addEventListener("state", this._engineListener);
    if (this._els) {
      this._resizeObserver.observe(this._els.card);
      this._measure();
    }
    this._bind(); this._render();
  }

  disconnectedCallback() {
    this._picker?.close();
    this._accountDirectory.reset();
    this._epoch++;
    this._pending = "";
    this._connection?.removeEventListener?.("ready", this._connectionReady);
    this._resizeObserver.disconnect();
    this._unsubPhones?.(); this._unsubPhones = null;
    this._releaseOwner();
    voipStackEngine.removeEventListener("state", this._engineListener);
    this._els?.dialog.close();
    if (this._directoryScope) this._render();
    // The document runtime retains its resources independently of this view.
  }

  _bind() {
    const connection = this._hass?.connection;
    if (!connection) return;
    if (connection !== this._connection) {
      this._epoch++;
      this._pending = "";
      this._connection?.removeEventListener?.("ready", this._connectionReady);
      this._connection = connection;
      connection.addEventListener?.("ready", this._connectionReady);
      this._devices = this._entityIds.devices;
      this._unsubPhones?.(); this._unsubPhones = null;
      this._releaseOwner(); this._ownerSnapshot = null;
    }
    voipStackEngine.configure(this._hass);
    if (!this._unsubPhones) {
      this._unsubPhones = voipStackEngine.subscribePhoneStates((event) => {
        if (!this.isConnected) return;
        // The engine alone accepts monitor revisions and membership. This
        // callback invalidates rendering after that shared projection changes.
        if (event.kind === "snapshot") this._renderKey = "";
        this._bindOwner();
        this._render();
      });
    }
    this._entityIds.update(this._hass, () => this._catalogChanged());
    this._bindOwner();
  }

  _catalogChanged() {
    this._devices = this._entityIds.devices;
    this._devicesRevision++;
    this._error = this._entityIds.error;
    this._readRoster(); this._configurePhoneView(); this._bindOwner(); this._render();
  }

  _readRoster() {
    const raw = this._hass?.states?.[this._entityIds.phonebook]?.attributes?.roster_json;
    if (raw === this._rosterRaw) return;
    this._rosterRaw = raw;
    this._common = dashboardRoster(raw);
    this._syncDirectory(true);
  }

  _syncDirectory(refresh = false) {
    if (!this._common || (!refresh && this._common.version == null && !this._directoryScope)) return;
    const owner = this._owner();
    const snapshot = this._ownerSnapshot;
    const control = owner && (owner.browser_client
      ? snapshot?.endpoint_id === owner.endpoint_id && snapshot?.can_control === true &&
        snapshot.enabled !== false && snapshot.kind !== "closed"
      : this._store.phones.has(owner.endpoint_id) && owner.can_control !== false);
    const endpoint = this.isConnected && this._store.ready && control ? owner.endpoint_id : "";
    const scope = this._accountDirectory.sync(this._hass, this._common.version, endpoint);
    if (scope) scope.name = owner.name;
    if (!refresh && this._directoryScope === scope && this._quick === scope?.quick) return;
    const changed = this._directoryScope !== scope;
    if (changed) {
      this._picker?.close();
      if (this._tileData.get(this._detailKey)?.kind === "contact") {
        this._els.dialog.close();
        this._detailKey = "";
        this._els.detailsTitle.textContent = this._els.detailsSummary.textContent = "";
        this._els.detailsRows.replaceChildren();
      }
      this._directoryScope = scope;
    }
    const rows = scope?.contacts.length ? [...this._common.rows, ...scope.contacts] : this._common.rows;
    if (refresh || changed) this._directory = AccountDirectory.bookRows(rows, scope);
    this._quick = scope?.quick;
    const photos = new Map((this._quick?.items || []).filter(item => item.kind === "contact" && item.photo_url)
      .map(item => [item.id, item.photo_url]));
    const targets = photos.size ? rows.map(row => photos.has(row.id)
      ? {...row, photo_url:photos.get(row.id)} : row) : rows;
    this._ordered = AccountDirectory.ordered(targets, this._quick);
    this._roster = this._ordered || targets.filter(row => row.metadata?.quick_dial !== false);
    this._renderKey = "";
  }

  _owner() { return ownerDeviceInfo(this._devices, this._store.phones, this._config.device_id); }

  _bindOwner() {
    const owner = this._owner();
    const selector = owner?.browser_client ? owner.device_id : "";
    if (selector === this._ownerSelector && owner?.endpoint_id === this._ownerEndpointId) return;
    this._releaseOwner();
    this._ownerSnapshot = null;
    if (!selector || !this.isConnected) return;
    this._ownerSelector = selector;
    this._ownerEndpointId = owner.endpoint_id;
    const binding = this._ownerBinding = {};
    const epoch = this._epoch;
    const accountSelector = {endpoint_id: owner.endpoint_id, device_id: selector};
    const deliver = (state) => {
      if (!this.isConnected || epoch !== this._epoch || this._ownerBinding !== binding) return;
      if (state?.device_id && state.device_id !== selector) return;
      if (owner.endpoint_id && state?.endpoint_id && owner.endpoint_id !== state.endpoint_id) return;
      this._ownerSnapshot = state;
      this._render();
    };
    this._unsubOwner = voipStackEngine.subscribeAccountState((state) => {
      if (this._ownerBinding !== binding) return;
      deliver(state);
    }, accountSelector);
    voipStackEngine.readAccountState(accountSelector).then((state) => {
      deliver(state);
    }).catch((error) => {
      if (epoch === this._epoch && this._ownerBinding === binding) {
        this._error = error?.message || String(error); this._render();
      }
    });
  }

  _releaseOwner() {
    this._ownerBinding = null;
    this._unsubOwner?.(); this._unsubOwner = null; this._ownerSelector = "";
    this._ownerEndpointId = undefined;
  }

  _measure() {
    if (!this._els) return;
    const width = this._els.card.clientWidth;
    this._els.card.style.setProperty("--dash-columns", dashboardColumnCount(width));
    this.classList.toggle("compact", width < 900);
    this.classList.toggle("narrow", width < 520);
  }

  _render() {
    if (!this.shadowRoot) return;
    this._syncDirectory();
    if (!this._els) {
      this._els = buildDashboardSkeleton(this.shadowRoot, (text) => this._t(text), {
        command: (action) => this._ownerCommand(action, this._headerCall), options: () => this._openOptions(), keypad: () => this._toggleKeypad(), voicemail: () => this._phoneView?.togglePhoneVoicemail?.(), ownerDetails: () => this._openDetails(this._ownerTileKey()),
      });
      this._resizeObserver.observe(this._els.card);
      this._ensurePhoneView();
      this._measure();
    }
    const scope = this._directoryScope;
    const key = JSON.stringify([this._epoch, this._store.revision, this._store.ready, this._store.error,
      scope?.quick?.revision, scope?.busy, !!scope?.undo, scope?.error,
      this._devicesRevision, this._config, this._ownerSnapshot, this._pending, this._error,
      voipStackEngine.active, voipStackEngine.callId, voipStackEngine.endpointId]);
    if (key === this._renderKey) return;
    this._renderKey = key;
    this._picker?.check();
    const e = this._els; const owner = this._owner();
    const customTitle = this._config.title?.trim();
    e.title.textContent = customTitle || owner?.name || "";
    e.ownerName.textContent = owner
      ? customTitle ? [owner.name, owner.extension].filter(Boolean).join(" · ") : owner.extension || ""
      : this._t("Select the calling phone in the card editor.");
    e.ownerName.hidden = !e.ownerName.textContent;
    renderDashboardPhoto(e.ownerIcon, owner?.photo);
    const notice = this._error || this._store.error || (!this._store.ready ? this._t("Waiting for phone state") : "");
    e.notice.textContent = this._t(notice); e.notice.hidden = !notice;
    e.notice.classList.toggle("error", !!(this._error || this._store.error));
    const ordered = this._ordered;
    const sections = dashboardSections(this._store.phones, this._roster, this._config.device_id, ordered);
    e.sections.internals.section.hidden = !!ordered;
    e.scroller.setAttribute("aria-label", ordered ? this._t("Favorites") :
      `${this._t("Extensions")}, ${this._t("Favorites")}`);
    this._ensurePhoneView();
    this._renderPhoneSurface();
    this._renderParking(owner);
    this._renderHeader(owner ? { ...owner, icon: sections.owner?.icon, metadata: sections.owner?.metadata } : null);
    this._tileData.clear();
    // Header details need the owner metadata, independently of visible tiles.
    if (sections.owner) this._tileData.set(sections.owner.tile_key, sections.owner);
    const retained = new Set();
    for (const sectionName of ["internals", "contacts"]) {
      const values = sections[sectionName]; const section = e.sections[sectionName];
      const directory = sectionName === "contacts" && !!this._directory?.length;
      section.heading.textContent = `${this._t(section.label)} (${values.length})`;
      section.empty.hidden = !!values.length || directory;
      let previous = null;
      if (directory) {
        const tile = e.phonebook;
        if (!ordered && section.grid.firstChild !== tile.root) section.grid.prepend(tile.root);
        tile.name.textContent = this._t("Phonebook");
        tile.extension.textContent = `${this._t("Search contacts")} · ${this._directory.length}`;
        tile.main.disabled = !this._canOpenPhonebook(owner);
        tile.main.onclick = () => this._openPhonebook();
        this._bindCommand(tile.main, "phonebook", owner);
        if (!ordered) previous = tile.root;
      } else if (sectionName === "contacts") e.phonebook.root.remove();
      for (const value of values) {
        const tileKey = value.tile_key; retained.add(tileKey); this._tileData.set(tileKey, value);
        let tile = this._tiles.get(tileKey);
        if (!tile) {
          tile = buildDashboardTile(tileKey, { select: (id) => this._selectTile(id), pickup: (id) => this._pickup(id) });
          this._tiles.set(tileKey, tile);
        }
        const presentation = JSON.stringify([value, this._epoch, owner?.endpoint_id, owner?.device_id, owner?.state,
          owner?.availability, this._store.ready, this._pending, this._hass?.language]);
        if (tile.presentation !== presentation) {
          this._renderTile(tile, value, owner);
          tile.presentation = presentation;
        }
        const expected = previous ? previous.nextSibling : section.grid.firstChild;
        if (tile.root !== expected) section.grid.insertBefore(tile.root, expected);
        previous = tile.root;
      }
      if (directory && ordered && previous?.nextSibling !== e.phonebook.root) section.grid.append(e.phonebook.root);
    }
    for (const [id, tile] of this._tiles) if (!retained.has(id)) { tile.root.remove(); this._tiles.delete(id); }
    if (e.dialog.open) this._renderDetails();
  }

  _configurePhoneView() {
    if (!this._phoneView) return;
    const owner = this._owner();
    const config = {...this._config, type:"custom:voip-stack-card", mode:owner?.browser_client ? "sip_account": "esp_mirror"};
    // A renamed account keeps its HA device. Recheck the embedded binding
    // once the shared account stream confirms the replacement identity.
    const key = JSON.stringify([config, this._ownerSnapshot?.endpoint_id]);
    if (key !== this._phoneConfigKey) { this._phoneConfigKey = key; this._phoneView.setConfig(config); }
    this._phoneView.setDashboardDirectory?.(this._directoryScope);
    if (this._hass) this._phoneView.hass = this._hass;
  }

  _ensurePhoneView() {
    if (!this.isConnected || !this._els) return;
    if (this._phoneView) {
      if (this._phoneView.parentElement !== this._els.phoneHost) this._els.phoneHost.append(this._phoneView);
      this._configurePhoneView();
      return;
    }
    if (this._phoneViewPromise) return;
    this._phoneViewPromise = customElements.whenDefined("voip-stack-card").then(() => {
      if (!this.isConnected || !this._els) return;
      const phone = document.createElement("voip-stack-card");
      phone.setAttribute("data-dashboard-phone", "");
      this._phoneView = phone;
      phone.setDashboardMode?.(true);
      phone.addEventListener("voip-presentation-changed", event => {
        this._phonePresentation = event.detail;
        this._renderPhoneSurface();
      });
      this._configurePhoneView();
      this._els.phoneHost.append(phone);
      this._renderPhoneSurface();
    }).finally(() => { this._phoneViewPromise = null; });
  }

  phoneCallControls(state) {
    if (this._headerCall?.id !== state.call_id || this._headerCall.generation !== state.generation) return null;
    const {answer, decline, hangup} = this._els;
    return {answer, decline, hangup};
  }

  _renderPhoneSurface() {
    if (!this._els) return;
    const {video,settings,keypad,transfer,controls,mailbox,reading,mailboxAvailable,mailboxUnread,keypadAvailable,optionsAvailable} = this._owner() ? this._phonePresentation : {};
    if (this._store.ready && !this._error && !this._store.error) {
      const owner = this._owner();
      const callNotice = owner && this._phonePresentation.callNotice || "";
      // Reloading the page would end a call, so ask only while the phone is idle.
      const outdated = !callNotice && !(owner && phonePresentation(owner).primary) && this._entityIds.outdated(VERSION);
      this._els.notice.textContent = outdated ? this._t(OUTDATED_CARD) : callNotice;
      this._els.notice.hidden = !callNotice && !outdated;
      this._els.notice.classList.toggle("error", outdated);
    }
    const missed = this._store.ready && !this._error && !this._store.error && this._owner() &&
      this._phonePresentation.missed;
    this._phoneView?.bindBusyNotice?.(this._els.notice, missed, "status");
    this._els.card.classList.toggle("mailbox-reading", !!reading);
    renderMailboxIndicator(this._els.voicemail, this._els.voicemailCount, mailboxAvailable, mailboxUnread);
    this._els.voicemail.setAttribute("aria-expanded", String(!!mailbox));
    this._els.phoneHost.hidden = !(video || settings || keypad || transfer || controls || mailbox);
    this._els.card.classList.toggle("controls-mode", !!controls && !(video || settings || keypad || transfer || mailbox));
    this._els.scroller.hidden = !!(video || settings || keypad || transfer || mailbox);
    this._els.card.classList.toggle("video-mode", !!video && !settings);
    this._els.card.classList.toggle("options-mode", !!settings);
    this._els.options.disabled = !this._phoneView || !optionsAvailable;
    this._els.options.setAttribute("aria-expanded", String(!!settings));
    this._els.keypad.disabled = !this._phoneView || !keypadAvailable;
    this._els.keypad.setAttribute("aria-expanded", String(!!keypad));
  }

  _openOptions() {
    this._phoneView?.togglePhoneOptions?.();
  }

  _toggleKeypad() {
    this._phoneView?.togglePhoneKeypad?.();
  }

  _deviceLabel(call) {
    const device = dashboardPeerDevice(call);
    return device ? `${this._t("via")} ${device}` : "";
  }

  _renderHeader(owner) {
    const e = this._els; const value = owner ? phonePresentation(owner) : null; const call = value?.primary;
    this._headerCall = call;
    e.ownerCall.hidden = !call;
    renderDashboardPhoto(e.callIcon, call?.peer_photo);
    if (!call) return;
    if (this._pending?.action === "call" && !this._pending.callId) this._pending.callId = call.id;
    const snapshot = this._callSnapshot(owner, call);
    this._bindCommand(e.answer, "answer", owner, snapshot);
    this._bindCommand(e.answerVideo, "answer_video", owner, snapshot);
    this._bindCommand(e.decline, "decline", owner, snapshot);
    this._bindCommand(e.hangup, "hangup", owner, snapshot);
    const incoming = phoneCallPresentation(snapshot).incoming;
    const videoOffer = owner.browser_client && hasIncomingVideoOffer(snapshot);
    const held = call.held || snapshot.local_held || snapshot.remote_held;
    e.ownerCall.className = `owner-call ${incoming ? "ringing" : "busy"}`;
    e.callLabel.classList.toggle("held", !!held);
    e.callIcon.setAttribute("icon", videoOffer ? "mdi:video" : incoming ? "mdi:phone-incoming" : held ? "mdi:phone-paused" : "mdi:phone-in-talk");
    e.callLabel.textContent = this._t(videoOffer ? "Incoming video call" : incoming ? "Incoming call" : held ? "On hold" : value.label);
    e.callPeer.textContent = (incoming && (call.incoming_display_name || snapshot.incoming_display_name)) ||
      value.peer || this._t("Unknown");
    e.callDevice.textContent = this._deviceLabel(call);
    e.callDevice.hidden = !e.callDevice.textContent;
    const peer = this._store.phones.get(call.peer_endpoint_id);
    // An UPDATE may replace the displayed party without changing the SIP leg.
    const extension = incoming || peer?.name === call.peer_name ? peer?.extension : "";
    const caller = incoming ? snapshot.caller || "" : "";
    e.callNumber.textContent = (incoming && (call.caller_number || snapshot.caller_number)) ||
      extension || (/^[+\d*# ()-]+$/.test(caller) ? caller : "");
    e.callNumber.hidden = !e.callNumber.textContent;
    const offeredVideo = !!owner?.browser_client && !!snapshot.video_offered;
    e.answerVideo.hidden = !incoming || !offeredVideo;
    e.answer.querySelector("span").textContent = this._t(offeredVideo ? "Answer audio only" : "Answer");
    e.answer.hidden = !incoming; e.decline.hidden = !incoming; e.hangup.hidden = incoming;
    e.moreCalls.hidden = value.calls.length < 2;
    for (const button of [e.answerVideo, e.answer, e.decline, e.moreCalls]) button.disabled = !!this._pending;
    e.hangup.disabled = !!this._pending &&
      !(this._pending.action === "call" && this._pending.callId === call.id);
  }

  _renderParking(owner) {
    this._parked = parkedCalls(this._store);
    const list = this._els.parking;
    const available = this._store.ready && owner?.browser_client && owner.state === "idle" &&
      this._ownerSnapshot?.can_control === true;
    list.hidden = !available || !this._parked.length;
    const signature = JSON.stringify([this._epoch, owner?.endpoint_id, owner?.device_id,
      this._parked, !!this._pending, this._hass?.language, list.hidden]);
    if (signature === this._parkingKey) return;
    this._parkingKey = signature;
    list.replaceChildren(...(list.hidden ? [] : this._parked.map(item => this._resumeButton(item, owner))));
  }

  _resumeButton(item, owner) {
    const target = {kind:"contact", name:item.slot, number:item.slot, manual:true};
    const button = dashboardElement("button", "action", [this._t("Resume") + " " + item.slot, item.name]
      .filter(Boolean).join(" · "));
    button.type = "button";
    button.disabled = !!this._pending || !dashboardCanCall(owner, target, this._store.ready);
    this._bindCommand(button, "resume", owner, item, target);
    const epoch = this._epoch;
    const canDial = () => this.isConnected && this._epoch === epoch &&
      this._owner()?.endpoint_id === owner.endpoint_id && this._ownerSnapshot?.can_control === true &&
      stillParked(this._store, item);
    button.onclick = () => {
      if (!button.isConnected || !canDial()) return;
      if (this._els.dialog.open) this._els.dialog.close();
      void this._runAction("call", target, null, null, canDial);
    };
    return button;
  }

  _parkedCall(call) {
    return call && this._parked?.find(item => item.id && item.id === call.id && item.generation === call.generation);
  }

  _renderTile(tile, phone, owner) {
    const state = phonePresentation(phone, { contactTile: true });
    tile.root.className = `tile ${state.visual}${phone.owner ? " owner" : ""}${phone.kind === "contact" ? " contact" : ""}${phone.dnd ? " dnd" : ""}${this._store.ready ? "" : " stale"}`;
    tile.name.textContent = phone.name || "";
    tile.extension.textContent = phone.display_address;
    tile.extension.hidden = !tile.extension.textContent;
    const identity = [tile.name.textContent, tile.extension.textContent].filter(Boolean).join(", ");
    const typeLabel = this._t(dashboardTypeFor(phone));
    tile.icon.setAttribute("icon", dashboardIconFor(phone));
    renderDashboardPhoto(tile.icon, phone.kind === "contact" ? phone.photo_url : phone.photo);
    const offline = ["offline", "unavailable"].includes(phone.availability);
    tile.availability.hidden = phone.kind === "contact" || (!offline && phone.availability !== "available");
    tile.availability.className = `availability-icon${offline ? " offline" : ""}`;
    tile.availability.setAttribute("icon", offline ? "mdi:close-circle-outline" : "mdi:check-circle");
    tile.availability.title = this._t(offline ? "Offline" : "Online");
    tile.owner.textContent = this._t("Your phone"); tile.owner.hidden = !phone.owner;
    const box = phone.mailbox;
    const unread = renderMailboxIndicator(tile.mail, tile.mailCount,
      box?.enabled !== false && (box?.new > 0 || box?.old > 0), box?.new);
    const mailLabel = unread ? `${this._t("Voicemail")}: ${unread}` : this._t("Voicemail");
    tile.mail.setAttribute("aria-label", mailLabel);
    tile.callCount.textContent = String(state.calls.length); tile.callCount.hidden = state.calls.length < 2;
    tile.ringingBell.hidden = state.visual !== "ringing" || !!phone.owner;
    tile.status.hidden = phone.kind === "contact";
    tile.statusCopy.textContent = `${this._t(state.label)}${state.peer && state.visual !== "idle" && state.visual !== "offline" ? `${state.label === "In call with" ? " " : ": "}${state.peer}` : ""}`;
    const parked = this._parkedCall(state.primary);
    if (parked) tile.statusCopy.textContent = this._t("Parked in slot") + " " + parked.slot;
    const device = this._deviceLabel(state.primary);
    if (state.label === "In call with" && device) tile.statusCopy.append(` ${device}`);
    tile.dot.hidden = ["ringing", "calling", "busy"].includes(state.visual);
    tile.held.hidden = !state.held.length && !phone.dnd;
    tile.held.querySelector("ha-icon").setAttribute("icon", state.held.length ? "mdi:pause-circle" : "mdi:minus-circle");
    tile.heldCopy.textContent = state.held.length ? state.held.map((call) => `${call.peer_name || ""} ${this._t("On hold").toLowerCase()}`.trim()).join(", ") : "DND";
    tile.attended.hidden = !state.attended; tile.attendedCopy.textContent = this._t("Attended transfer");
    const candidate = dashboardPickupCandidate(owner, phone, this._store.ready && !this._pending);
    const eligible = state.calls.filter((call) => call.pickup_available);
    tile.actions.hidden = phone.owner || phone.state !== "ringing" || !eligible.length;
    tile.pickup.disabled = !!this._pending || !this._store.ready || owner?.state !== "idle" || !owner;
    tile.pickupLabel.textContent = this._t(eligible.length > 1 ? "Choose call" : "Pick up");
    tile.pickup.setAttribute("aria-label", `${tile.pickupLabel.textContent}: ${phone.duplicate_name ? identity : phone.name}`);
    const canCall = dashboardCanCall(owner, phone, this._store.ready && !this._pending);
    const description = [phone.owner ? this._t("Your phone") : "", tile.mail.hidden ? "" : mailLabel].filter(Boolean).join(". ");
    tile.main.setAttribute("aria-label", [identity, typeLabel,
      tile.statusCopy.textContent || this._t(state.summaryLabel), description,
      this._t(canCall ? "Call" : "Call details")].filter(Boolean).join(". "));
    tile.main.title = `${typeLabel}, ${this._t(canCall ? "Call" : "Call details")}`;
    tile.main.disabled = !!this._pending;
    tile.pickup.dataset.callId = candidate?.id || "";
    this._bindCommand(tile.main, canCall ? "call" : "details", owner, null, phone);
    this._bindCommand(tile.pickup, candidate ? "pickup" : "details", owner, candidate, phone);
  }

  _ownerTileKey() { const owner = this._owner(); return owner ? `endpoint:${owner.endpoint_id}` : ""; }

  _canOpenPhonebook(owner) {
    return this.isConnected && this._directory?.length && this._store.ready && !this._pending &&
      owner?.device_id && owner.state === "idle" && !["offline", "unavailable"].includes(owner.availability);
  }

  _depositAddress(row) {
    const id = row.metadata?.endpoint_id || row.id;
    const line = this._store.phones.get(id);
    return line?.mailbox?.enabled && id !== this._owner()?.endpoint_id ? "voicemail." + id : "";
  }

  _openPhonebook(favorite = null) {
    const owner = this._owner();
    if (!this._canOpenPhonebook(owner)) return;
    const epoch = this._epoch;
    const deposit = row => this._depositAddress(row);
    const current = () => {
      const active = this._owner();
      return this._epoch === epoch && this._canOpenPhonebook(active) &&
        active.device_id === owner.device_id && active.endpoint_id === owner.endpoint_id;
    };
    this._picker?.close();
    this._picker = openPhonebook({root:this.shadowRoot, hass:this._hass, t:text => this._t(text),
      favorite, deposit, account:!favorite && this._common?.version != null ? this._directoryScope : undefined,
      release:picker => { if (this._picker === picker) this._picker = null; },
      direct:true, rows:() => this._directory, current, choose:target => this._runAction("call", target, null,
        () => this._epoch !== epoch || this._owner()?.endpoint_id !== owner.endpoint_id ||
          !stillListed(this._directory, target, deposit))});
  }

  _selectTile(key) {
    const phone = this._tileData.get(key);
    if (dashboardCanCall(this._owner(), phone, this._store.ready && !this._pending)) this._runAction("call", phone);
    else this._openDetails(key);
  }

  _pickup(key, explicitCall = null) {
    const phone = this._tileData.get(key); const owner = this._owner();
    const candidate = explicitCall || dashboardPickupCandidate(owner, phone, this._store.ready && !this._pending);
    if (!candidate) { this._openDetails(key); return; }
    this._runAction("pickup", phone, candidate);
  }

  _ownerCommand(action, explicitCall = null) {
    const owner = this._owner(); const call = explicitCall || phonePresentation(owner).primary;
    if (!call || !owner) return;
    this._runAction(action, owner, call);
  }

  _callSnapshot(owner, call) {
    const document = this._ownerSnapshot;
    const sameOccurrence = document?.endpoint_id === owner.endpoint_id &&
      document.call_id === call.id && Number.isSafeInteger(call.generation) &&
      call.generation > 0 && document.generation === call.generation &&
      (!Number.isSafeInteger(call.dial_id) || document.dial_id === call.dial_id);
    return { ...(sameOccurrence ? document : {}), endpoint_id: owner.endpoint_id, device_id: owner.device_id,
      call_id: call.id, generation: call.generation, leg_id: call.leg_id,
      ...(Number.isSafeInteger(call.dial_id) ? {dial_id: call.dial_id} : {}),
      state: call.state === "early" ? "ringing" : call.state === "confirmed" ? call.held ? "held" : "in_call" : owner.state,
      peer_name: call.peer_name, direction: call.direction };
  }

  async _runAction(action, target, call = null, cancelled = null, canDial = null) {
    const interrupted = this._pending;
    if (interrupted && !(action === "hangup" && interrupted.action === "call" && interrupted.callId === call?.id)) return;
    const owner = this._owner();
    if (!owner) return;
    if (action === "call" && !dashboardCanCall(owner, target, this._store.ready)) return;
    if (action === "pickup" && (!this._store.ready || owner.state !== "idle" || !call?.pickup_available)) return;
    const epoch = this._epoch;
    const directory = AccountDirectory.forTarget(this._directoryScope, target);
    const selected = call && action !== "pickup" ? this._callSnapshot(owner, call) : null;
    const operation = {action};
    if (interrupted) interrupted.cancelled = true;
    this._pending = operation; this._error = ""; this._render();
    try {
      this._phoneView?.focusPhoneView?.();
      if (action === "call") await voipStackEngine.dashboardStartCall(owner, target, {
        canDial,
        shouldAbort: () => operation.cancelled === true || cancelled?.() === true ||
          (directory !== null && AccountDirectory.forTarget(this._directoryScope, target) !== directory),
      });
      else if (action === "pickup") await voipStackEngine.dashboardPickup(owner, target, call);
      else if (action === "answer" || action === "answer_video") {
        if (owner.browser_client && this._phoneView?.answerPhoneCall) {
          await this._phoneView.answerPhoneCall({video:action === "answer_video"}, selected);
        } else {
          await voipStackEngine.dashboardAnswer(owner, selected, {sendVideo:action === "answer_video"});
        }
      }
      else await voipStackEngine.dashboardTerminate(action, owner, selected);
    } catch (error) {
      if (epoch === this._epoch && this._pending === operation) this._error = formatCallError(error, text => this._t(text));
    } finally {
      if (epoch === this._epoch && this._pending === operation) {
        this._pending = "";
        this._render();
      }
    }
  }

  _openDetails(key) {
    if (!this._tileData.has(key)) return;
    this._detailKey = key; this._renderDetails();
    if (!this._els.dialog.open) this._els.dialog.showModal();
  }

  _renderDetails() {
    const phone = this._tileData.get(this._detailKey); const e = this._els;
    const presentation = phonePresentation(phone);
    const owner = this._owner(); const calls = presentation.calls;
    const signature = JSON.stringify([this._epoch, this._detailKey, phone,
      owner?.endpoint_id, owner?.device_id, owner?.state, this._store.ready, !!this._pending, this._hass?.language,
      this._ownerSnapshot?.call_id, this._ownerSnapshot?.generation, this._ownerSnapshot?.dial_id,
      this._ownerSnapshot?.video_offered, this._ownerSnapshot?.local_held, this._ownerSnapshot?.remote_held, this._parkingKey]);
    if (e.detailsRevision === signature) return;
    e.detailsRevision = signature;
    const focused = this._commandKeys.get(this.shadowRoot.activeElement);
    let restoreFocus;
    e.detailsTitle.textContent = phone?.name || this._t("Call details");
    const address = phone?.display_address ?? (phone?.extension || phone?.number);
    e.detailsSummary.textContent = [address, this._t(presentation.label)].filter(Boolean).join(" · ");
    e.detailsRows.replaceChildren();
    if (!calls.length) {
      if (presentation.summaryLabel) e.detailsRows.append(dashboardElement("p", "empty", this._t(presentation.summaryLabel)));
      return;
    }
    for (const call of calls) {
      const parked = this._parkedCall(call);
      const peer = parked ? this._t("Parked in slot") + " " + parked.slot :
        [dashboardPeerName(call), this._deviceLabel(call)].filter(Boolean).join(" ");
      const row = dashboardElement("div", "details-row");
      row.append(dashboardElement("div", "details-peer", peer));
      const snapshot = phone.owner && owner ? this._callSnapshot(owner, call) : null;
      const videoOffer = owner?.browser_client && hasIncomingVideoOffer(snapshot);
      row.append(dashboardElement("div", "details-state", this._t(videoOffer ? "Incoming video call" : call.held || snapshot?.local_held || snapshot?.remote_held ? "On hold" : call.state === "confirmed" ? "Connected" : call.direction === "incoming" && call.state === "early" ? "Incoming call" : "Calling")));
      const actions = dashboardElement("div", "details-actions");
      const addAction = (label, icon, action) => {
        const button = dashboardElement("button", "action"); button.type = "button"; button.disabled = !!this._pending;
        const key = this._bindCommand(button, action, owner, phone.owner ? snapshot : call, phone);
        if (focused === key) restoreFocus = button;
        button.append(dashboardIcon(icon), dashboardElement("span", "", this._t(label)));
        button.onclick = action === "pickup" ? () => this._pickup(phone.tile_key, call) : () => this._ownerCommand(action, call);
        actions.append(button);
      };
      if (phone.owner && owner) {
        if (phoneCallPresentation(snapshot).incoming) {
          const offeredVideo = owner?.browser_client && snapshot.video_offered;
          if (offeredVideo) addAction("Answer with video", "mdi:video", "answer_video");
          addAction(offeredVideo ? "Answer audio only" : "Answer", "mdi:phone", "answer");
          addAction("Decline", "mdi:phone-hangup", "decline");
        } else addAction("Hang up", "mdi:phone-hangup", "hangup");
      } else if (parked && !e.parking.hidden) {
        actions.append(this._resumeButton(parked, owner));
      } else if (call.pickup_available && owner?.state === "idle" && this._store.ready) {
        addAction("Pick up", "mdi:phone", "pickup");
      }
      row.append(actions); e.detailsRows.append(row);
    }
    restoreFocus?.focus({preventScroll:true});
  }

  getGridOptions() { return { columns: 12, rows: 8, min_columns: 4, min_rows: 4 }; }
  getCardSize() { return 8; }
  static getConfigElement() { return document.createElement("voip-stack-dashboard-card-editor"); }
  static getStubConfig() { return { device_id: "" }; }
}

if (!customElements.get("voip-stack-dashboard-card")) customElements.define("voip-stack-dashboard-card", VoipStackDashboardCard);
window.customCards = window.customCards || [];
if (!window.customCards.some((card) => card.type === "voip-stack-dashboard-card")) {
  window.customCards.push({ type: "voip-stack-dashboard-card", name: "VoIP Dashboard", description: "Extension status, contacts and call controls for one phone", preview: true });
}
