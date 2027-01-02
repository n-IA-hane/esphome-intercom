// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/** Browser-local presentation of an existing HA phone, independent of cards. */
const VERSION = new URL(import.meta.url).searchParams.get("v") || "dev";
const [
  { voipStackEngine: engine },
  { terminalPeerLabel, voicemailLabel, formatCallDuration, guardPresses, supportsHaClient, phoneCallPresentation, phonePreferences },
  { voipStackTranslate: translate },
] = await Promise.all([
  import(`./voip-stack-engine.js?v=${encodeURIComponent(VERSION)}`),
  import(`./voip-stack-card-model.js?v=${encodeURIComponent(VERSION)}`),
  import(`./voip-stack-i18n.js?v=${encodeURIComponent(VERSION)}`),
]);
const DIALOG = "voip-stack-phone-dialog";
const PREFERENCE = "voip_stack_popup_phone";
const SIZE_PREFERENCE = "voip_stack_popup_size";
const SIZES = { standard: "Standard", large: "Large", fullscreen: "Full screen" };
function popupSize() {
  try {
    const size = localStorage.getItem(SIZE_PREFERENCE);
    return Object.hasOwn(SIZES, size) ? size : "standard";
  } catch (_) { return "standard"; }
}
const newBindingId = () => "browser-" + Array.from(crypto.getRandomValues(new Uint8Array(16)),
  value => value.toString(16).padStart(2, "0")).join("");
const ACTIVE = new Set(["ringing", "incoming", "calling", "remote_ringing", "connecting", "in_call", "held"]);
const activeCall = state => !!state?.call_id && ACTIVE.has(state.state) && state.enabled !== false;
const sameCall = (a, b) => !!a && !!b && a.endpoint_id === b.endpoint_id &&
  a.call_id === b.call_id && a.generation === b.generation;
const node = (tag, text = "") => Object.assign(document.createElement(tag), { textContent: text });

class VoipStackPhoneDialog extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    const style = node("style");
    style.textContent = `dialog { box-sizing:border-box; width:min(560px,calc(100vw - 24px));
      max-height:calc(100dvh - 24px); padding:12px; border:var(--ha-card-border,1px solid var(--divider-color));
      border-radius:var(--ha-card-border-radius,12px); color:var(--primary-text-color);
      background:var(--ha-card-background,var(--card-background-color,#fff));
      box-shadow:var(--ha-card-box-shadow,none);
      -webkit-backdrop-filter:var(--ha-card-backdrop-filter,none);
      backdrop-filter:var(--ha-card-backdrop-filter,none); }
      dialog[open]:is([data-size="large"],[data-size="fullscreen"]) {
        display:grid; grid-template-rows:auto minmax(0,1fr) auto; overflow:hidden;
        max-width:none; font-size:clamp(1rem, 3vmin, 1.65rem); }
      dialog[data-size="large"] {
        width:min(960px,calc(100vw - 24px)); height:min(760px,calc(100vh - 24px));
        height:min(760px,calc(100dvh - 24px)); }
      dialog[data-size="fullscreen"] {
        inset:0; margin:0; width:100%; height:100vh; height:100dvh; max-height:none;
        border:0; border-radius:0;
        padding:max(8px,env(safe-area-inset-top)) max(8px,env(safe-area-inset-right))
                max(8px,env(safe-area-inset-bottom)) max(8px,env(safe-area-inset-left)); }
      dialog:not([data-size="standard"]) > div { min-width:0; min-height:0; overflow:auto; }
      dialog:not([data-size="standard"]) h2 { margin:6px 0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
      dialog:not([data-size="standard"]) p:empty { display:none; }
      dialog::backdrop { background:rgba(0,0,0,.32); }
      header { display:flex; align-items:center; gap:8px; } h2 { flex:1; font-size:1.1rem; }
      button { min-width:44px; min-height:44px; cursor:pointer; font:inherit; font-size:1.7rem; line-height:1;
        border:0; border-radius:50%; color:inherit; background:transparent; }
      button:hover { background:color-mix(in srgb,currentColor 12%,transparent); }
      voip-stack-card { display:block; }`;
    this._dialog = node("dialog");
    const header = node("header");
    this._title = node("h2");
    this._title.id = "phone-title";
    this._dialog.setAttribute("aria-labelledby", this._title.id);
    const close = this._close = node("button", "×");
    close.type = "button";
    close.onclick = () => this.closeDialog();
    header.append(this._title, close);
    this._view = node("div");
    this._error = node("p");
    this._error.setAttribute("role", "alert");
    this._dialog.append(header, this._view, this._error);
    this.shadowRoot.append(style, this._dialog);
    this._dialog.addEventListener("cancel", event => { event.preventDefault(); this.closeDialog(); });
  }
  set hass(value) {
    // Since Home Assistant 2027.1, hass.states is a getter that always returns
    // the current states, and the dialog manager no longer sets a new hass when
    // an entity state changes. Keep a copy with the states of this moment, as
    // Lovelace gives cards, and follow new states through the "states" context.
    if (value && Object.getOwnPropertyDescriptor(value, "states")?.get) {
      this._followStates = true;
      value = { ...value };
    }
    this._hass = value;
    this._close.setAttribute("aria-label", translate(value, "Minimize call"));
    if (this._phone) this._phone.hass = value;
    this._subscribeStates();
  }
  connectedCallback() {
    this._subscribeStates();
  }
  disconnectedCallback() {
    const subscription = this._statesSubscription;
    this._statesSubscription = null;
    if (subscription) { subscription.active = false; subscription.unsubscribe?.(); }
  }
  _subscribeStates() {
    if (!this._followStates || !this.isConnected || this._statesSubscription) return;
    const subscription = this._statesSubscription = { active: true };
    const request = new Event("context-request", { bubbles: true, composed: true });
    Object.assign(request, { context: "states", contextTarget: this, subscribe: true,
      callback: (states, unsubscribe) => {
        if (!subscription.active) { unsubscribe?.(); return; }
        if (subscription.unsubscribe && subscription.unsubscribe !== unsubscribe) subscription.unsubscribe();
        subscription.unsubscribe = unsubscribe;
        if (this._hass && states && this._hass.states !== states) this.hass = { ...this._hass, states };
      } });
    this.dispatchEvent(request);
  }
  get open() {
    return this._dialog.open;
  }
  syncSize() {
    this._dialog.setAttribute("data-size", popupSize());
    // Resolve the new toolbar height before the resized video can overlap it.
    if (this._dialog.open) this._phone?._measureLayout?.();
  }

  async showDialog({ presenter, request }) {
    if (presenter._dialogRequest !== request) return;
    presenter._dialogRequest = null;
    const generation = this._generation = (this._generation || 0) + 1;
    this._presenter = presenter;
    presenter.dialog = this;
    const current = () => {
      presenter.syncPreference();
      return generation === this._generation && sameCall(presenter.currentCall, request);
    };
    if (!current()) return;
    this._opening = true;
    this.syncSize();
    this._title.textContent = presenter.currentCall.name || presenter.phone?.name || "";
    this._error.textContent = "";
    try {
      await import(`./voip-stack-card.js?v=${encodeURIComponent(VERSION)}`);
      if (!current()) return;
      if (!this._phone) {
        this._phone = document.createElement("voip-stack-card");
        this._phone.setIncomingPopupMode(true);
        this._phone.setDashboardMode(true);
        this._phone.setConfig({ mode: "sip_account", device_id: request.device_id });
        this._phone.hass = this._hass;
        this._view.append(this._phone);
      }
      this._phone.focusPhoneView();
      this._phone.consumePhoneAnswerLink();
      presenter.minimized = false;
      presenter.renderMini();
      // HA appends its persistent dialog after invoking showDialog().
      queueMicrotask(() => { if (current() && this.isConnected && !this._dialog.open) this._dialog.showModal(); });
    } catch (error) { this._error.textContent = translate(this._hass, error?.message || String(error)); }
    finally { if (generation === this._generation) this._opening = false; }
  }
  closeDialog(minimize = true) {
    this._generation++;
    this._opening = false;
    this._phone?.remove(); // The page engine retains media; this releases only the view/canvas lease.
    this._phone = null;
    this._dialog.close();
    if (this._presenter) { this._presenter.minimized = minimize; this._presenter.renderMini(); }
    this.dispatchEvent(new CustomEvent("dialog-closed", { detail: { dialog: DIALOG }, bubbles: true, composed: true }));
    return true;
  }
}

export class VoipStackPopup extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    const style = node("style");
    style.textContent = `:host { position:fixed; right:max(16px,env(safe-area-inset-right));
      bottom:calc(88px + env(safe-area-inset-bottom)); z-index:9999; }
      :host([popover]) { top:auto; left:auto; margin:0; padding:0; border:0; overflow:visible; background:transparent; }
      section { display:flex; align-items:center; gap:8px; padding:8px; border:var(--ha-card-border,1px solid var(--divider-color));
        box-sizing:border-box; max-width:calc(100vw - 32px);
        border-radius:var(--ha-card-border-radius,12px); color:var(--primary-text-color);
        background:var(--ha-card-background,var(--card-background-color,#fff)); box-shadow:var(--ha-card-box-shadow);
        -webkit-backdrop-filter:var(--ha-card-backdrop-filter,none);
        backdrop-filter:var(--ha-card-backdrop-filter,none); }
      section[hidden] { display:none; } button { min-height:44px; min-width:44px; cursor:pointer; font:inherit; }
      .reopen { border:0; background:transparent; color:inherit; text-align:left; min-width:0; }
      .reopen span { display:block; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
      .hangup { border:0; border-radius:50%; background:#f44336; color:white; flex-shrink:0; }
      small { display:block; }`;
    this._mini = node("section");
    this._mini.hidden = true;
    this._reopen = node("button");
    this._reopen.type = "button";
    this._reopen.className = "reopen";
    this._caller = node("span");
    this._duration = node("small");
    this._reopen.append(this._caller, this._duration);
    this._reopen.onclick = () => { if (sameCall(this.currentCall, this._shown)) this.open(); };
    this._hangup = node("button");
    this._hangup.type = "button";
    this._hangup.className = "hangup";
    const icon = node("ha-icon");
    icon.setAttribute("icon", "mdi:phone-hangup");
    this._hangup.append(icon);
    this._hangup.onclick = () => this.terminate();
    this._mini.append(this._reopen, this._hangup);
    this.shadowRoot.append(style, this._mini);
    // The red button declines an offer and hangs up an answered call, so an
    // answer on another phone changes its meaning too.
    guardPresses(this.shadowRoot, event => {
      const button = [this._reopen, this._hangup].find(item => event.composedPath().includes(item));
      const call = this._shown;
      return button ? JSON.stringify([button === this._hangup && (phoneCallPresentation(call).incoming ? "decline" : "hangup"),
        call?.endpoint_id, call?.call_id, call?.generation]) : null;
    });
    this._ready = () => { this._bindingServerSynced = null; this.syncPreference(true); };
    this._modalClosed = () => this.restoreMiniHost();
    this._answerLink = () => {
      this.syncPreference();
      engine.requestAnswerFromUrl();
      if (this.minimized || engine.localCallState) requestAnimationFrame(() => this.renderMini());
    };
    this._mediaChanged = () => {
      if (engine.localCallState || this._timer || this.dialog?.open) this.renderMini();
    };
    this._pageShown = () => { this.syncPreference(true); this._answerLink(); };
    this._ringtoneChanged = () => {
      if (this.receivingPopups && this.state) this._syncRingtone(this.state);
    };
    this._storageChanged = event => {
      // Read current storage, not newValue: an older queued event can follow a
      // newer choice in this tab. No remote event may write the preference back.
      if (event.key === SIZE_PREFERENCE || event.key === null) this.syncSize();
      if (event.key === PREFERENCE || event.key === null) this.syncPreference(true);
    };
    this.binding = this.readPreference();
  }
  connectedCallback() {
    this._detached = false;
    if (this.showPopover) this.popover = "manual";
    window.addEventListener("location-changed", this._answerLink);
    window.addEventListener("pageshow", this._pageShown);
    window.addEventListener("storage", this._storageChanged);
    engine.addEventListener("phone-preferences", this._ringtoneChanged);
    engine.addEventListener("state", this._mediaChanged);
    if (this._hass) this.hass = this._hass;
  }
  disconnectedCallback() {
    // Native modal moves disconnect and reconnect this same view in one task.
    queueMicrotask(() => {
      if (this.isConnected) return;
      this._detached = true;
      window.removeEventListener("location-changed", this._answerLink);
      window.removeEventListener("pageshow", this._pageShown);
      window.removeEventListener("storage", this._storageChanged);
      engine.removeEventListener("phone-preferences", this._ringtoneChanged);
      engine.removeEventListener("state", this._mediaChanged);
      this._connection?.removeEventListener?.("ready", this._ready);
      this._connection = null;
      this._bindingServerSynced = null;
      this.release();
    });
  }
  get receivingPopups() {
    return this.binding?.enabled === true && !!this.binding.device_id && !!this.binding.endpoint_id;
  }
  get currentCall() {
    // Popup preferences govern incoming offers. A call already using this
    // browser's microphone keeps its controls even on a different dashboard.
    const local = engine.localCallState;
    if (activeCall(local)) return local;
    if (!this.receivingPopups || !activeCall(this.state)) return null;
    // A callback can change direction after answer. Keep that call, but
    // never inherit another phone's outgoing call when local media ends.
    if (phoneCallPresentation(this.state).outgoing && !sameCall(this.state, this._incomingCall)) return null;
    return this.state;
  }
  readPreference() {
    try {
      const saved = JSON.parse(localStorage.getItem(PREFERENCE) || "null");
      if (!saved || typeof saved !== "object") return null;
      const device_id = typeof saved.device_id === "string" ? saved.device_id : "";
      const endpoint_id = typeof saved.endpoint_id === "string" ? saved.endpoint_id : "";
      // The old identity-only record was an explicit opt-in. Missing, corrupt
      // or explicitly disabled records never inherit a cached enabled value.
      const enabled = Object.hasOwn(saved, "enabled") ? saved.enabled === true : !!device_id && !!endpoint_id;
      return { device_id, endpoint_id, enabled, binding_id: typeof saved.binding_id === "string" ? saved.binding_id : "" };
    } catch (_) { return null; }
  }
  syncPreference(resolve = false) {
    const saved = this.readPreference();
    if (JSON.stringify(saved) !== JSON.stringify(this.binding)) {
      this.binding = saved;
      this.release(); // Presentation only; the existing page engine keeps owned media.
      window.dispatchEvent(new CustomEvent("voip-stack-popup-preference-changed"));
    }
    if (resolve && this.binding && this._connection) {
      engine.configure(this._hass);
      void this.resolveBinding();
    }
  }
  set hass(hass) {
    this._hass = hass;
    this._mini.setAttribute("aria-label", translate(hass, "Minimized call"));
    this._reopen.setAttribute("aria-label", translate(hass, "Reopen call"));
    this._hangup.setAttribute("aria-label", translate(hass, "Hang up call"));
    if (!this.isConnected) return;
    if (this.dialog) this.dialog.hass = hass;
    if (this._connection === hass?.connection) { if (this.receivingPopups) engine.configure(hass); return; }
    this._connection?.removeEventListener?.("ready", this._ready);
    this._connection = hass?.connection;
    this._bindingServerSynced = null;
    this._connection?.addEventListener?.("ready", this._ready);
    this.syncPreference(true);
  }
  async listPhones() {
    const result = await this._hass.callWS({ type: "voip_stack/list_devices" });
    return (result?.devices || []).filter(phone => supportsHaClient(phone) && phone.can_control !== false && phone.device_id && phone.endpoint_id);
  }
  async persistBinding(binding) {
    const connection = this._connection;
    const request = { type: "voip_stack/set_ha_popup_binding", binding_id: binding.binding_id,
      endpoint_id: binding.endpoint_id, enabled: binding.enabled };
    const write = (this._bindingWrites || Promise.resolve()).catch(() => {}).then(() => {
      if (connection !== this._connection) throw new Error("Home Assistant connection changed.");
      return this._hass.callWS(request);
    });
    this._bindingWrites = write;
    return write;
  }
  async resolveBinding() {
    this.syncPreference();
    if (!this.binding?.endpoint_id || !this._connection) return;
    if (this._resolvingBinding) return this._resolvingBinding;
    this._resolvingBinding = (async () => {
      let binding, connection;
      do {
        binding = this.binding;
        connection = this._connection;
        if (!binding?.endpoint_id || !connection) break;
        await this._resolveBinding();
        // Discarding an obsolete result must still service the selection
        // saved while its request was pending. The existing owner drains only
        // the latest selection, without parallel resolutions or a retry timer.
      } while (binding !== this.binding || connection !== this._connection);
    })().finally(() => { this._resolvingBinding = null; });
    return this._resolvingBinding;
  }
  async _resolveBinding() {
    if (!this.binding.binding_id) {
      localStorage.setItem(PREFERENCE, JSON.stringify({ ...this.binding, binding_id: newBindingId() }));
      this.syncPreference();
    }
    const binding = this.binding;
    const connection = this._connection;
    const key = JSON.stringify([binding.binding_id, binding.endpoint_id, binding.enabled]);
    try {
      const needsSync = this._bindingServerSynced !== key;
      let server, phone;
      if (needsSync) {
        server = await this._hass.callWS({ type: "voip_stack/ha_popup_binding", binding_id: binding.binding_id });
        this.syncPreference();
        if (binding !== this.binding || connection !== this._connection) return;
        if (binding.enabled && server?.enabled === false) {
          localStorage.setItem(PREFERENCE, JSON.stringify({ ...binding, enabled: false }));
          this.syncPreference();
          return;
        }
      }
      if (binding.enabled) {
        const phones = await this.listPhones();
        this.syncPreference();
        if (binding !== this.binding || connection !== this._connection) return;
        // HA preserves the native device identity when an account's endpoint
        // key migrates. Resolve only that authorized device, never a label or
        // an arbitrary server endpoint, before writing an enabled binding.
        const matches = phones.filter(item => item.device_id === binding.device_id);
        phone = matches.length === 1 ? matches[0] : null;
        if (!phone) { this.release(); this.error = "The selected SIP account is unavailable."; return; }
        if (phone.endpoint_id !== binding.endpoint_id) {
          localStorage.setItem(PREFERENCE, JSON.stringify({ ...binding, endpoint_id: phone.endpoint_id }));
          this.syncPreference();
          return;
        }
      }
      if (needsSync) {
        if (!server || server.endpoint_id !== binding.endpoint_id || server.enabled !== binding.enabled) {
          await this.persistBinding(binding);
          if (binding !== this.binding || connection !== this._connection) return;
        }
        this._bindingServerSynced = key;
      }
      if (!binding.enabled) return;
      this.phone = phone;
      if (this._unsubscribe) return;
      engine.configure(this._hass);
      this._unsubscribe = engine.subscribeAccountState(state => this.onState(state), { device_id: phone.device_id });
    } catch (error) { this.error = error?.message || String(error); }
  }
  syncSize() {
    this.dialog?.syncSize();
    window.dispatchEvent(new CustomEvent("voip-stack-popup-size-changed"));
  }
  async bindPhone(phone, enabled) {
    this.syncPreference();
    const selected = phone || this.binding;
    const next = { device_id: selected?.device_id || "", endpoint_id: selected?.endpoint_id || "", enabled: !!enabled,
      binding_id: this.binding?.binding_id || newBindingId() };
    if (enabled && (!next.device_id || !next.endpoint_id)) throw new Error("Select an existing SIP account.");
    if ((next.endpoint_id !== this.binding?.endpoint_id) && activeCall(this.state)) {
      throw new Error("End the current call before changing the browser account.");
    }
    // Opt-out is immediate locally, including while the server is unreachable.
    if (!enabled) {
      localStorage.setItem(PREFERENCE, JSON.stringify(next));
      this.syncPreference();
    }
    if (next.endpoint_id) await this.persistBinding(next);
    if (enabled) {
      localStorage.setItem(PREFERENCE, JSON.stringify(next));
      engine.unlockRingtone();
    }
    this._bindingServerSynced = null;
    this.syncPreference(true);
  }
  _syncRingtone(state) {
    const incoming = activeCall(state) && state.available !== false && phoneCallPresentation(state).incoming;
    let prefs;
    try { prefs = phonePreferences(localStorage, state.device_id, state.endpoint_id); } catch (_) {}
    // Popup opt-in rings by default unless the account has an explicit preference.
    engine.setRingtoneRequest("voip-stack-global-popup", incoming && state.answer_mode !== "auto",
      prefs?.ringtone ?? true, state.ringtone_source || prefs?.source || "",
      state.ringtone_source ? JSON.stringify([state.endpoint_id, state.call_id, state.generation, state.dial_id]) : undefined);
    return incoming;
  }
  onState(state) {
    this.syncPreference();
    if (!this.receivingPopups) return;
    if (state.endpoint_id !== this.phone?.endpoint_id || state.device_id !== this.phone?.device_id) return;
    this.state = state;
    const incoming = this._syncRingtone(state);
    if (incoming) this._incomingCall = state;
    if (engine.localCallState) { this.renderMini(); return; }
    const occurrence = JSON.stringify([state.endpoint_id, state.call_id, state.generation, state.dial_id]);
    if (!this.currentCall) {
      this._incomingCall = null;
      this._dialogRequest = null;
      this.dialog?.closeDialog(false);
      this.minimized = false;
      this._announcedCall = "";
    } else if (incoming && this._announcedCall !== occurrence) {
      this._announcedCall = occurrence;
      // Let sibling account subscribers render this same occurrence first.
      queueMicrotask(() => {
        if (this._announcedCall !== occurrence || !activeCall(this.state)) return;
        if (!engine.hasVisibleCallControls(this.state)) this.open();
        else {
          this.minimized = true;
          this.renderMini();
        }
      });
    }
    else if (state.state === "in_call" && !this.dialog?.open) this.minimized = true;
    if (this.minimized) queueMicrotask(() => this.renderMini());
    else this.renderMini();
  }
  open() {
    this.syncPreference();
    const state = this.currentCall;
    if (!state) return;
    // HA awaits dialogImport before showDialog. An Answer URL and the
    // incoming offer can both request this occurrence during that gap.
    if (this.dialog?._opening || (this._dialogRequest && this._dialogRequest.occurrence === this._announcedCall)) return;
    const {endpoint_id, device_id, call_id, generation} = state;
    const request = this._dialogRequest = {occurrence:this._announcedCall, endpoint_id, device_id, call_id, generation};
    this._root.dispatchEvent(new CustomEvent("show-dialog", { detail: {
      dialogTag: DIALOG, dialogImport: () => Promise.resolve(),
      dialogParams: { presenter: this, callId: call_id, request },
    }, bubbles: true, composed: true }));
  }
  async terminate() {
    const state = this.currentCall;
    if (!sameCall(state, this._shown) || this._pending) return;
    this._pending = this._hangup.disabled = true;
    try { await engine.dashboardTerminate(phoneCallPresentation(state).incoming ? "decline" : "hangup",
      state === engine.localCallState ? state : this.phone, state); }
    catch (error) { this.error = error?.message || String(error); this._mini.title = translate(this._hass, this.error); }
    finally { this._pending = this._hangup.disabled = false; }
  }
  _showMini(visible) {
    this._mini.hidden = !visible;
    if (!this.showPopover || !this.isConnected) return;
    if (!visible) {
      if (this.matches(":popover-open")) this.hidePopover();
      return;
    }
    // A native sheet can enter the top layer after navigation. Raise the
    // existing manual popover only if another surface covers its controls.
    if (this.matches(":popover-open")) {
      const box = this._hangup.getBoundingClientRect();
      if (this._hangup.contains(this.shadowRoot.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2))) return;
      this.hidePopover();
    }
    this.showPopover();
  }
  renderMini() {
    const state = this.currentCall;
    if (!state && this.dialog?.open) this.dialog.closeDialog(false);
    if (this._detached || !state || this.dialog?.open || this.dialog?._opening ||
        (!this.minimized && state !== engine.localCallState)) {
      this._shown = null;
      this._showMini(false);
      this.restoreMiniHost();
      if (!state) this._returnModal = null;
      if (this._timer) { clearInterval(this._timer); this._timer = null; }
      return;
    }
    if (!this._timer) this._timer = setInterval(() => this.renderMini(), 1000);
    if (engine.hasVisibleCallControls(state)) { this._showMini(false); return; }
    this._shown = state;
    this.positionMini();
    const t = text => translate(this._hass, text);
    const name = voicemailLabel(state, t) || state.incoming_display_name || terminalPeerLabel(state);
    const start = Number(state.connected_at || 0);
    const call = phoneCallPresentation(state);
    const ringing = !start && call.state === "remote_ringing";
    this._caller.textContent = ringing ? t(`${name} is ringing...`) : name;
    this._duration.textContent = start ? formatCallDuration(start)
      : ringing ? "" : t(call.incoming ? "Incoming call" : "Connecting...");
    this._showMini(true);
  }
  positionMini() {
    // A node outside the top native modal is inert. Follow only the current
    // focus ancestry, not HA's private dialog state or an entire shadow tree.
    let focused = document.activeElement;
    while (focused?.shadowRoot?.activeElement) focused = focused.shadowRoot.activeElement;
    for (let item = focused; item; item = item.parentElement || item.getRootNode()?.host) {
      if (item.matches?.("dialog:modal") && !this.contains(item)) {
        if (this._modal === item) return;
        this.restoreMiniHost(); this._modal = this._returnModal = item;
        item.append(this); item.addEventListener("close", this._modalClosed, { once: true });
        return;
      }
    }
    // Reopening from the minicard can make that now-hidden button the native
    // dialog's previous focus. Retain only its still-open modal presentation anchor.
    if (this._returnModal?.matches("dialog:modal")) {
      if (this._modal === this._returnModal) return;
      this.restoreMiniHost(); this._modal = this._returnModal;
      this._modal.append(this); this._modal.addEventListener("close", this._modalClosed, { once: true });
      return;
    }
    this.restoreMiniHost();
  }
  restoreMiniHost() {
    this._modal?.removeEventListener("close", this._modalClosed);
    this._modal = null;
    // HA/Lit owns the range after its render marker. Keep this persistent
    // presenter before that range, including when returning from a modal.
    if (!this._detached && this.parentNode !== this._root?.shadowRoot) this._root?.shadowRoot?.prepend(this);
  }
  release() {
    this._dialogRequest = null;
    this._unsubscribe?.(); this._unsubscribe = null;
    engine.clearRingtoneRequest("voip-stack-global-popup");
    this.dialog?.closeDialog(false);
    this.state = null; this.minimized = false; this._announcedCall = ""; this._incomingCall = null; this.renderMini();
  }
}

/** Supported HA custom panel, deliberately absent from the sidebar. */
export class VoipStackPopupSettings extends HTMLElement {
  constructor() {
    super(); this.attachShadow({ mode: "open" });
    const style = node("style");
    style.textContent = `:host { display:block; padding:24px; color:var(--primary-text-color); }
      fieldset { display:flex; flex-wrap:wrap; gap:0 20px; margin:16px 0; padding:0; border:0; }
      fieldset label { display:flex; align-items:center; min-height:44px; margin:0; gap:6px; cursor:pointer; }
      input { accent-color:var(--primary-color); }
      form { max-width:560px; } label { display:block; margin:16px 0; }
      select,button { min-height:44px; font:inherit; border-radius:8px; }
      select { width:100%; margin-top:6px; padding:0 10px; border:1px solid var(--divider-color);
        color:var(--primary-text-color); background-color:var(--card-background-color); }
      button { padding:0 24px; border:0; cursor:pointer; font-weight:600;
        color:var(--text-primary-color,#fff); background:var(--primary-color); }
      p { line-height:1.5; } .error { color:var(--error-color); }`;
    this._title = node("h1");
    this._form = node("form");
    const selectLabel = node("label");
    this._selectText = node("span");
    this._select = node("select"); selectLabel.append(this._selectText, this._select);
    const enabledLabel = node("label");
    this._enabled = node("input"); this._enabled.type = "checkbox";
    this._enabledText = node("span");
    enabledLabel.append(this._enabled, this._enabledText);
    const sizes = node("fieldset");
    this._legend = node("legend");
    sizes.append(this._legend);
    this._sizes = Object.entries(SIZES).map(([value, text]) => {
      const row = node("label");
      const radio = node("input");
      radio.type = "radio";
      radio.name = "popup-size";
      radio.value = value;
      const caption = node("span");
      row.append(radio, caption);
      sizes.append(row);
      return { radio, caption, text };
    });
    this._sizeChanged = () => {
      const saved = popupSize();
      for (const { radio } of this._sizes) radio.checked = radio.value === saved;
    };
    this._notice = node("p");
    this._save = node("button"); this._save.type = "submit";
    this._message = node("p"); this._message.setAttribute("role", "status");
    this._form.append(selectLabel, enabledLabel, sizes, this._notice, this._save, this._message);
    this.shadowRoot.append(style, this._title, this._form);
    this._form.onsubmit = async event => {
      event.preventDefault();
      const phone = this._phones?.find(item => item.device_id === this._select.value);
      try {
        if (this._enabled.checked && !phone) throw new Error("Select an existing SIP account.");
        const presenter = globalThis.__voipStackPopup;
        const size = this._sizes.find(item => item.radio.checked)?.radio.value || "standard";
        const resize = size !== popupSize();
        if (!resize || presenter.receivingPopups !== this._enabled.checked ||
            phone?.device_id !== presenter.binding?.device_id || phone?.endpoint_id !== presenter.binding?.endpoint_id) {
          await presenter.bindPhone(phone, this._enabled.checked);
        }
        if (resize) {
          localStorage.setItem(SIZE_PREFERENCE, size);
          presenter.syncSize();
        }
        this._message.className = ""; this._message.textContent = translate(this._hass, "Saved");
      } catch (error) { this._message.className = "error"; this._message.textContent = translate(this._hass, error?.message || String(error)); }
    };
    this._preferenceChanged = () => { if (this._hass) void this.load(); };
  }
  connectedCallback() {
    this._sizeChanged();
    window.addEventListener("voip-stack-popup-size-changed", this._sizeChanged);
    window.addEventListener("voip-stack-popup-preference-changed", this._preferenceChanged);
  }
  disconnectedCallback() {
    window.removeEventListener("voip-stack-popup-size-changed", this._sizeChanged);
    window.removeEventListener("voip-stack-popup-preference-changed", this._preferenceChanged);
  }
  set hass(value) {
    this._hass = value;
    this._title.textContent = translate(value, "Call popups");
    this._selectText.textContent = translate(value, "SIP account");
    this._legend.textContent = translate(value, "Popup size");
    for (const { caption, text } of this._sizes) caption.textContent = translate(value, text);
    this._enabledText.textContent = ` ${translate(value, "Receive call popups on this device")}`;
    this._notice.textContent = translate(value, "When enabled, this account can receive calls with the app or dashboard closed. A Home Assistant notification automation can open the call on your phone. Answer needs microphone permission and prepares audio before connecting. X, Esc and Back minimize the popup.");
    this._save.textContent = translate(value, "Save");
    const prompt = translate(value, "-- Select phone --");
    if (this._select.options[0] && this._select.options[0].textContent !== prompt) this._select.options[0].textContent = prompt;
    if (this._connection === value?.connection) return;
    this._connection = value?.connection;
    if (this._connection) void this.load();
  }
  async load() {
    try {
      const presenter = await presenterReady;
      presenter.hass = this._hass;
      this._phones = await presenter.listPhones();
      presenter.syncPreference();
      const endpoint = new URL(location.href).searchParams.get("endpoint_id");
      const selected = this._phones.find(item => item.endpoint_id === endpoint) ||
        this._phones.find(item => item.device_id === presenter.binding?.device_id);
      this._select.replaceChildren(new Option(translate(this._hass, "-- Select phone --"), ""), ...this._phones.map(phone => new Option(phone.name, phone.device_id)));
      this._select.value = selected?.device_id || "";
      this._enabled.checked = presenter.receivingPopups && !!selected && presenter.binding?.device_id === selected.device_id;
    } catch (error) { this._message.className = "error"; this._message.textContent = translate(this._hass, error?.message || String(error)); }
  }
}

for (const [tag, type] of [[DIALOG, VoipStackPhoneDialog], ["voip-stack-popup", VoipStackPopup], ["voip-stack-popup-settings", VoipStackPopupSettings]]) {
  if (!customElements.get(tag)) customElements.define(tag, type);
}
async function bootstrap() {
  await customElements.whenDefined("home-assistant");
  const attach = async root => {
    await root.updateComplete;
    if (globalThis.__voipStackPopup) return globalThis.__voipStackPopup;
    if (!root.shadowRoot || typeof root.provideHass !== "function") throw new Error("The HA frontend context provider is unavailable.");
    const host = document.createElement("voip-stack-popup"); host._root = root;
    // updateComplete can resolve for the loading screen. A later HA render
    // clears Lit's root part, so appending here silently detaches the popup
    // and its incoming-call subscription. Prepend outside the managed range.
    globalThis.__voipStackPopup = host; root.shadowRoot.prepend(host); root.provideHass(host);
    return host;
  };
  const root = document.querySelector("home-assistant");
  if (root) return attach(root);
  return new Promise((resolve, reject) => {
    const observer = new MutationObserver(() => {
      const root = document.querySelector("home-assistant");
      if (root) { observer.disconnect(); attach(root).then(resolve, reject); }
    });
    observer.observe(document.documentElement, { childList: true, subtree: true });
  });
}
const presenterReady = bootstrap();
presenterReady.catch(error => console.warn("VoIP popup is unavailable:", error.message));
