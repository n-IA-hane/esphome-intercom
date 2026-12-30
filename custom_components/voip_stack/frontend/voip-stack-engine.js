// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

const WS_SUBSCRIBE_CALL_EVENTS = "voip_stack/subscribe_call_events";
const WS_SUBSCRIBE_ACCOUNT = "voip_stack/subscribe_account_state";
const WS_SUBSCRIBE_PHONE_STATES = "voip_stack/subscribe_phone_states";
const MODULE_VERSION = (() => {
  try {
    return new URL(import.meta.url).searchParams.get("v") || "dev";
  } catch (_) {
    return "dev";
  }
})();
const [
  { RINGTONE_REPEAT_MS, playVoipRingtone, resolveRingtone, playVoipProgress },
  {
    desiredAudioPaths,
    hasAudioSessionContract,
    mergeAudioSessionPayload,
    normaliseAudioDirection,
    normaliseAudioMode,
    resolveSessionFormats,
    sameAudioFormat,
  },
  { normaliseAccountSelector, accountScopeKey, accountStateMatches },
  { BrowserMediaDevices, exactDeviceConstraint },
  { isEstablishedCallState, hasAttachableCallMedia, phoneCallPresentation, phonePreferences },
  { BrowserAudioSession, AudioSetupSupersededError, settleWithin },
  { PhoneSnapshotStore, TERMINAL_PHONE_STATES },
  { BrowserDocumentContacts },
  { PhoneCommands },
  { BrowserAudioTransport },
] = await Promise.all([
  import(`./ringtone.js?v=${encodeURIComponent(MODULE_VERSION)}`),
  import(`./voip-stack-media-model.js?v=${encodeURIComponent(MODULE_VERSION)}`),
  import(`./voip-stack-session-model.js?v=${encodeURIComponent(MODULE_VERSION)}`),
  import(`./voip-stack-media-devices.js?v=${encodeURIComponent(MODULE_VERSION)}`),
  import(`./voip-stack-card-model.js?v=${encodeURIComponent(MODULE_VERSION)}`),
  import(`./voip-stack-audio-session.js?v=${encodeURIComponent(MODULE_VERSION)}`),
  import(`./voip-stack-phone-snapshots.js?v=${encodeURIComponent(MODULE_VERSION)}`),
  import(`./voip-stack-document-contacts.js?v=${encodeURIComponent(MODULE_VERSION)}`),
  import(`./voip-stack-phone-commands.js?v=${encodeURIComponent(MODULE_VERSION)}`),
  import(`./voip-stack-audio-transport.js?v=${encodeURIComponent(MODULE_VERSION)}`),
]);
const AUDIO_NEGOTIATION_TIMEOUT_MS = 3000;
const BUS_SUBSCRIBE_RETRY_MS = 2000;
const MEDIA_RESUME_HINTS_KEY = "voip_stack_media_resume_hints_v1";
const LEGACY_MEDIA_HINTS_KEY = "voip_stack_owned_softphone_calls";
const DOCUMENT_REQUEST_SEQUENCE_KEY = "voip_stack_document_request_sequence";
const MEDIA_CLIENT_GLOBAL_KEY = "__voipStackMediaClientId";
const MEDIA_CLIENT_SESSION_KEY = "voip_stack_media_client_id";
const MEDIA_RECONNECT_ATTEMPTS = 3;
const MEDIA_RECONNECT_DELAY_MS = 250;
const ACTIVE_ACCOUNT_STATES = new Set([
  "calling",
  "remote_ringing",
  "ringing",
  "connecting",
  "in_call",
  "held",
  "terminating",
]);
const TERMINAL_ACCOUNT_STATES = TERMINAL_PHONE_STATES;
const TERMINAL_CALL_EVENT_TYPES = new Set([
  "ended",
  "missed",
  "declined",
  "failed",
]);

function immutableServerFacts(value) {
  if (Array.isArray(value)) return Object.freeze(value.map(immutableServerFacts));
  if (value && typeof value === "object") {
    return Object.freeze(Object.fromEntries(Object.entries(value)
      .map(([key, item]) => [key, immutableServerFacts(item)])));
  }
  return value;
}

function phoneMonitorProjection(phones, revision, error = "", failed = false, activity = null) {
  const accepted = new Map(phones);
  const view = Object.freeze({
    size: accepted.size,
    get: key => accepted.get(key),
    has: key => accepted.has(key),
    keys: () => accepted.keys(),
    values: () => accepted.values(),
    entries: () => accepted.entries(),
    [Symbol.iterator]: () => accepted[Symbol.iterator](),
  });
  return Object.freeze({phones: view, activity, revision: revision ?? -1,
    ready: revision !== null && !failed, error});
}

function controlWithin(promise, timeoutMs = 3000) {
  let timer;
  return Promise.race([
    Promise.resolve(promise),
    new Promise((_, reject) => {
      timer = setTimeout(() => {
        const error = new Error("Home Assistant did not respond.");
        error.code = "voip_control_timeout";
        reject(error);
      }, timeoutMs);
    }),
  ]).finally(() => clearTimeout(timer));
}

function isHaTransportFailure(error) {
  return error === 3 || error?.code === "connection_lost" ||
    error?.code === "voip_control_timeout";
}

function mediaClientInstanceId() {
  try {
    const existing = String(globalThis[MEDIA_CLIENT_GLOBAL_KEY] || "");
    if (/^[A-Za-z0-9][A-Za-z0-9._~-]{15,127}$/.test(existing)) return existing;
  } catch (_) {}
  try {
    const navigation = globalThis.performance?.getEntriesByType?.("navigation")?.[0];
    const reloading = navigation ? navigation.type === "reload"
      : globalThis.performance?.navigation?.type === 1;
    if (reloading) {
      const existing = String(sessionStorage.getItem(MEDIA_CLIENT_SESSION_KEY) || "");
      if (existing.startsWith("media2-") && /^[A-Za-z0-9][A-Za-z0-9._~-]{15,127}$/.test(existing)) {
        try { globalThis[MEDIA_CLIENT_GLOBAL_KEY] = existing; } catch (_) {}
        return existing;
      }
    }
  } catch (_) {}
  let generated = "";
  try {
    generated = globalThis.crypto?.randomUUID?.() || "";
  } catch (_) {}
  if (!generated) {
    // This token is collision resistance, not authentication: Home
    // Assistant signs the complete path including it before WebSocket use.
    generated = `tab-${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}-${Math.random().toString(36).slice(2)}`;
  }
  generated = `media2-${generated}`;
  // A newly opened window can copy sessionStorage. Only a real reload may
  // reconnect this document's previous media identity and backend lease.
  try { globalThis[MEDIA_CLIENT_GLOBAL_KEY] = generated; } catch (_) {}
  try { sessionStorage.setItem(MEDIA_CLIENT_SESSION_KEY, generated); } catch (_) {}
  return generated;
}

class VoipStackEngine extends EventTarget {
  constructor() {
    super();
    this._hass = null;
    this._ws = null;
    this._state = "IDLE";
    this._deviceId = "";
    this._endpointId = "";
    this._callId = "";
    this._audioMode = "full_duplex";
    this._microphoneAntiAlias = true;
    this._audioDirection = "sendrecv";
    this._microphoneMuted = false;
    this._lastSessionPayload = null;
    this._preparedAudioIntent = null;
    this._mediaDevices = new BrowserMediaDevices();
    this._audioSession = new BrowserAudioSession({
      getPreference: (kind) => this._mediaDevices.preference(kind),
      captureEnabled: () => this._canSendAudio() && !this._microphoneMuted,
      getTransportPolicy: () => ({ send: this._canSendAudio(), receive: this._canReceiveAudio(),
        muted: this._microphoneMuted }),
      onPlaybackStats: (stats) => {
        this._stats = { ...this._stats, ...stats };
        this._emit();
      },
      onLevel: (level) => this.dispatchEvent(new CustomEvent("audio-level", { detail: {
        level, call_id: this._callId, endpoint_id: this._endpointId,
      } })),
    });
    this._mediaDevices.addEventListener("change", (event) => {
      this.dispatchEvent(new CustomEvent("media-devices", { detail: {
        ...event.detail,
        supports_output_selection: this._audioSession.supportsOutputSelection(),
      } }));
      void this._recoverRemovedMediaDevices(event.detail);
    });
    this._stats = { sent: 0, received: 0, tx_dropped: 0, buffered_frames: 0, frames_drop: 0, underruns: 0 };
    this._busConnection = null;
    this._busUnsub = null;
    this._busSubscription = null;
    this._busSubscribePending = null;
    this._busSubscribeRetryTimer = null;
    this._callSubscribers = new Set();
    this._accountSubscribers = new Set();
    this._lastEvents = new Map();
    this._accountSubscriberSelectors = new Map();
    this._snapshotStore = new PhoneSnapshotStore();
    this._mediaInspectionReceipts = new WeakSet();
    this._accountScopeSubscriptions = new Map();
    this._documentContacts = new BrowserDocumentContacts({
      connection: () => this._busConnection,
      documentId: () => this._mediaClientId,
      suspended: () => this._pageHiding,
      isUnknownEndpoint: error => this._isUnknownEndpointError(error),
      onResolved: endpointId => {
        const snapshot = this._snapshotStore.endpoint(endpointId);
        if (snapshot) this._maybeAutoAnswer(snapshot);
      },
    });
    this._phoneStateSubscribers = new Set();
    this._phoneStates = new Map();
    this._phoneStateActivity = null;
    this._phoneStateRevision = null;
    this._phoneStateUnsub = null;
    this._phoneStatePending = null;
    this._phoneStateEpoch = 0;
    this._phoneStateFailed = false;
    this._phoneStateError = "";
    this._phoneStateProjection = phoneMonitorProjection(this._phoneStates, null);
    this._phoneStateRevoked = false;
    this._phoneStateReady = (force = false) => {
      if (!this._phoneStateRevoked) {
        this._resetPhoneStateSubscription("runtime_ready");
        this._ensurePhoneStateSubscription();
      }
      this._resetBrowserTerminals();
      this._resetAccountScopeSubscriptions(force !== true);
      this._ensureBusSubscriptions(this._busConnection);
    };
    this._phoneStateDisconnected = () => {
      this._resetProgress();
      this._stopBusSubscription();
      this._resetBrowserTerminals();
      this._resetAccountScopeSubscriptions();
      this._resetPhoneStateSubscription("disconnected");
    };
    this._connectPromise = null;
    this._connectGeneration = 0;
    this._callGeneration = 0;
    this._sessionAttachKey = "";
    this._sessionAttachPromise = null;
    this._mediaClientId = mediaClientInstanceId();
    this._documentRequestSequence = 0;
    try {
      const previous = JSON.parse(sessionStorage.getItem(DOCUMENT_REQUEST_SEQUENCE_KEY) || "null");
      if (previous?.document_id === this._mediaClientId &&
          Number.isSafeInteger(previous.sequence) && previous.sequence >= 0) {
        this._documentRequestSequence = previous.sequence;
      }
    } catch (_) {}
    this._mediaIntent = null;
    this._pendingCallMedia = null;
    this._phoneCommands = this._createPhoneCommands();
    this._failedMediaAttempts = new Set();
    // Auto Answer media results are cached in the engine so they survive HA
    // recreating the card, e.g. on a dashboard view change or during a call;
    // see checkAutoAnswerMedia().
    this._autoAnswerMedia = new Map();
    this._watchedMediaPermissions = new Set();
    // Local reservations correlate capture and sockets with server authority.
    // Storage contains preferences and lookup hints only: a reload starts
    // with no local resource reservation and must obtain current server facts.
    this._localMediaResources = new Map();
    try {
      const stored = JSON.parse(sessionStorage.getItem(MEDIA_RESUME_HINTS_KEY) ||
        sessionStorage.getItem(LEGACY_MEDIA_HINTS_KEY) || "{}");
      this._mediaResumeHints = new Map(
        Object.entries(stored)
          .map(([endpointId, value]) => [String(endpointId), Object.freeze({
            callId: String(typeof value === "object" ? value?.call_id || "" : value || ""),
            generation: Number(value?.generation || 0),
            microphoneMuted: value?.microphone_muted === true,
          })])
          .filter(([endpointId, claim]) => endpointId && claim.callId),
      );
      sessionStorage.removeItem(LEGACY_MEDIA_HINTS_KEY);
    } catch (_) {
      this._mediaResumeHints = new Map();
    }
    this._ringtoneRequests = new Map();
    this._ringtoneContext = null;
    this._ringtoneTimer = null;
    this._ringtonePlaybacks = new Set();
    this._ringtoneRun = null;
    this._ringtoneDrain = null;
    this._progressCall = null;
    this._progressTone = null;
    this._video = null;
    this._videoLoadPromise = null;
    this._videoCanvas = null;
    this._videoCanvasOwner = null;
    this._videoCanvasEndpointId = "";
    this._accountControllers = new Map();
    this._accountViews = new Set();
    const unlockForCard = event => {
      if (!event.isTrusted || event.repeat || this._pageHiding || this._ringtoneContext?.state === "running") return;
      for (const view of this._accountViews) {
        if (view.isConnected && view.wantsRingtoneGesture?.()) {
          this.unlockRingtone();
          break;
        }
      }
    };
    window.addEventListener("keydown", unlockForCard, true);
    window.addEventListener("pointerup", unlockForCard, true);
    this._answerLinkQueued = false;
    this._videoAttachGeneration = 0;
    this._videoAttachPromise = null;
    this._videoAttachCallId = "";
    this._videoHangupSuspendedKey = "";
    this._mediaCleanupPromise = null;
    this._mediaReconcilePromise = null;
    this._pageHiding = false;
    this._controlHealthTimer = null;
    this._controlHealthFailures = 0;
    this._controlHealthBusy = false;
    this._controlReconnectPromise = null;

    window.addEventListener("pagehide", () => {
      this._pageHiding = true;
      this._resetBrowserTerminals();
      this._resetAccountScopeSubscriptions();
      this._resetPhoneStateSubscription("pagehide");
      this._stopBusSubscription();
      this._syncControlHealthMonitor();
      this._ringtoneRequests.clear();
      this._resetProgress();
      this._stopRingtone();
      void this.close("pagehide");
    });
    window.addEventListener("pageshow", () => {
      this._pageHiding = false;
      this._ensureBusSubscriptions(this._busConnection);
      this._syncControlHealthMonitor();
      this._emit();
    });
    globalThis.document?.addEventListener("visibilitychange", () => {
      this._syncControlHealthMonitor();
    });
    globalThis.document?.addEventListener("resume", () => this._documentContacts.resume());
  }

  configure(hass) {
    this._hass = hass;
    this._syncControlHealthMonitor();
    if (this._video) this._video.configure(hass, this._mediaClientId);
    const conn = hass?.connection || null;
    if (!conn || conn !== this._busConnection) this._resetProgress();
    if (!conn) return;
    if (conn !== this._busConnection) {
      this._busConnection?.removeEventListener?.("ready", this._phoneStateReady);
      this._busConnection?.removeEventListener?.("disconnected", this._phoneStateDisconnected);
      this._phoneStateRevoked = false;
      this._resetPhoneStateSubscription("connection_changed");
      this._stopBusSubscription();
      this._resetBrowserTerminals();
      this._resetAccountScopeSubscriptions();
      if (this._busSubscribeRetryTimer) clearTimeout(this._busSubscribeRetryTimer);
      this._busSubscribeRetryTimer = null;
      this._busConnection = conn;
      conn.addEventListener?.("ready", this._phoneStateReady);
      conn.addEventListener?.("disconnected", this._phoneStateDisconnected);
    }
    this._ensureBusSubscriptions(conn);
    void this.reconcileLocalMedia();
  }

  _scheduleBusSubscriptionRetry(conn) {
    if (this._busConnection !== conn || this._busSubscribeRetryTimer || !this._wantsBusSubscription()) return;
    this._busSubscribeRetryTimer = setTimeout(() => {
      this._busSubscribeRetryTimer = null;
      if (this._busConnection === conn) this._ensureBusSubscriptions(conn);
    }, BUS_SUBSCRIBE_RETRY_MS);
  }

  _wantsBusSubscription() {
    return !this._pageHiding && (this._callSubscribers.size > 0 || this.active || this._localMediaResources.size > 0 ||
      this._mediaResumeHints.size > 0 ||
      this._documentContacts.size > 0 || (this._phoneStateSubscribers.size > 0 && !this._phoneStateRevoked));
  }

  _stopBusSubscription() {
    const unsubscribe = this._busUnsub;
    this._busUnsub = this._busSubscription = this._busSubscribePending = null;
    unsubscribe?.();
    clearTimeout(this._busSubscribeRetryTimer);
    this._busSubscribeRetryTimer = null;
  }

  _ensureBusSubscriptions(conn) {
    if (!conn || this._busConnection !== conn) return;
    const wanted = this._wantsBusSubscription();
    if (!wanted) {
      this._stopBusSubscription();
    }
    if (wanted && !this._busUnsub && !this._busSubscribePending) {
      const lease = this._busSubscription = this._busSubscribePending = {};
      const current = () => this._busConnection === conn && this._busSubscription === lease &&
        this._wantsBusSubscription();
      conn.subscribeMessage((event) => {
        if (current()) this._onBusEvent(event);
      }, { type: WS_SUBSCRIBE_CALL_EVENTS, include_runtime_ready: true })
      .then((unsub) => {
        if (current()) this._busUnsub = unsub;
        else unsub();
      })
      .catch((err) => {
        if (!current()) return;
        console.warn("voip-stack-engine: call_event subscription failed", err);
        this._scheduleBusSubscriptionRetry(conn);
      })
      .finally(() => {
        if (this._busSubscribePending === lease) this._busSubscribePending = null;
      });
    }
    for (const record of this._accountScopeSubscriptions.values()) {
      this._ensureAccountScopeSubscription(conn, record);
    }
    this._ensureBrowserTerminals();
    this._ensurePhoneStateSubscription();
  }

  retainBrowserTerminal(selector = {}) { return this._documentContacts.retain(selector); }
  _resetBrowserTerminals() { this._documentContacts.reset(); }
  _ensureBrowserTerminals() { this._documentContacts.ensure(); }
  _scopeHasTerminal(record) { return this._documentContacts.hasScope(record); }

  _resetPhoneStateSubscription(reason) {
    this._phoneStateEpoch++;
    try { this._phoneStateUnsub?.(); } catch (_) {}
    this._phoneStateUnsub = null;
    this._phoneStatePending = null;
    this._phoneStateFailed = false;
    this._phoneStateError = "";
    this._phoneStateRevision = null;
    this._phoneStates.clear();
    this._phoneStateActivity = null;
    this._publishPhoneState({kind: "reset", reason});
  }

  _publishPhoneState(event) {
    this._phoneStateProjection = phoneMonitorProjection(this._phoneStates,
      this._phoneStateRevision, this._phoneStateError, this._phoneStateFailed,
      this._phoneStateActivity);
    for (const listener of this._phoneStateSubscribers) {
      try { listener(event, this._phoneStateProjection); }
      catch (error) { console.error("voip-stack-engine phone state", error); }
    }
  }

  phoneStateSnapshot() { return this._phoneStateProjection; }

  _ensurePhoneStateSubscription() {
    const conn = this._busConnection;
    if (this._pageHiding || !conn || !this._phoneStateSubscribers.size || this._phoneStateUnsub ||
        this._phoneStatePending || this._phoneStateFailed || this._phoneStateRevoked ||
        (this._phoneStateError && this._busSubscribeRetryTimer)) return;
    const epoch = ++this._phoneStateEpoch;
    const pending = {};
    this._phoneStatePending = pending;
    Promise.resolve().then(() => conn.subscribeMessage((event) => {
      if (epoch !== this._phoneStateEpoch || conn !== this._busConnection) return;
      if (event?.kind === "closed") {
        this._resetPhoneStateSubscription(event.reason || "closed");
        this._phoneStateFailed = true;
        if (event.reason === "permissions_revoked") {
          this._phoneStateRevoked = true;
          this._ensureBusSubscriptions(this._busConnection);
        }
        return;
      }
      if (!["snapshot", "delta"].includes(event?.kind) ||
          !Number.isSafeInteger(event.revision)) return;
      if (this._phoneStateRevision !== null && event.revision <= this._phoneStateRevision) return;
      if (event.kind === "snapshot") {
        this._phoneStateError = "";
        this._phoneStates.clear();
        this._phoneStateActivity = null;
      } else {
        if (this._phoneStateRevision === null || event.revision !== this._phoneStateRevision + 1) {
          this._resetPhoneStateSubscription("revision_gap");
          this._ensurePhoneStateSubscription();
          return;
        }
      }
      this._phoneStateRevision = event.revision;
      for (const id of event.removed || []) this._phoneStates.delete(id);
      for (const phone of event.phones || []) {
        if (phone?.endpoint_id) this._phoneStates.set(phone.endpoint_id, immutableServerFacts(phone));
      }
      if (Object.hasOwn(event, "activity")) {
        this._phoneStateActivity = event.activity == null ? null : immutableServerFacts(event.activity);
      }
      this._publishPhoneState(event);
    }, { type: WS_SUBSCRIBE_PHONE_STATES })).then((unsubscribe) => {
      if (epoch === this._phoneStateEpoch && conn === this._busConnection &&
          this._phoneStateSubscribers.size) this._phoneStateUnsub = unsubscribe;
      else unsubscribe();
    }).catch((error) => {
      if (epoch !== this._phoneStateEpoch) return;
      // HA can reconnect before the integration registers its commands. The
      // runtime_ready event may pass before the bus subscription succeeds.
      this._phoneStateFailed = !["unknown_command", "not_ready"].includes(error?.code);
      if (!this._phoneStateFailed) this._scheduleBusSubscriptionRetry(conn);
      this._phoneStateError = error?.message || String(error);
      this._publishPhoneState({kind: "error", error: this._phoneStateError});
    }).finally(() => {
      if (this._phoneStatePending === pending) this._phoneStatePending = null;
    });
  }

  subscribePhoneStates(listener) {
    this._phoneStateSubscribers.add(listener);
    if (this._phoneStateRevision !== null) {
      listener({ kind: "snapshot", revision: this._phoneStateRevision,
        phones: [...this._phoneStates.values()], activity: this._phoneStateActivity },
      this._phoneStateProjection);
    }
    this._ensureBusSubscriptions(this._busConnection);
    let released = false;
    return () => {
      if (released) return;
      released = true;
      this._phoneStateSubscribers.delete(listener);
      if (!this._phoneStateSubscribers.size) {
        this._resetPhoneStateSubscription("unsubscribed");
        this._ensureBusSubscriptions(this._busConnection);
      }
    };
  }

  phoneStateFor(endpointId, deviceId = "") {
    if (this._phoneStateRevision === null || this._phoneStateFailed) return null;
    const phone = this._phoneStates.get(String(endpointId || ""));
    if (phone) return phone;
    if (deviceId) {
      for (const candidate of this._phoneStates.values()) {
        if (candidate.device_id === deviceId) return candidate;
      }
    }
    return null;
  }

  _isUnknownEndpointError(err) {
    const code = String(err?.code || err?.error || "").toLowerCase();
    const message = String(err?.message || err || "").toLowerCase();
    return code.includes("unknown_endpoint") ||
      message.includes("unknown phone endpoint") ||
      message.includes("unknown endpoint");
  }

  _revokeAccountScope(record, event) {
    // Both an explicit close and a rejected subscription revoke this view.
    // Resolve its previous endpoint before clearing the selector's receipt.
    const endpointId = String(event.endpoint_id || record.resolvedEndpointId ||
      record.selector.endpoint_id || "").trim();
    const previous = endpointId
      ? this._snapshotStore.endpoint(endpointId)
      : this._snapshotStore.forSelector(record.selector);
    record.resolvedEndpointId = "";
    record.invalid = true;
    try { record.unsub?.(); } catch (_) {}
    record.unsub = null;
    this._onAccountState({
      kind: "closed",
      endpoint_id: endpointId || previous?.endpoint_id || "",
      device_id: event.device_id || previous?.device_id || record.selector.device_id || "",
      state: "unavailable",
      sip_state: "unavailable",
      availability: "unavailable",
      can_control: false,
      can_attach_media: false,
      available: false,
      subscription_error: event.reason || "permissions_revoked",
    }, record.selector, {authoritative: true, previousSnapshot: previous});
  }

  _ensureAccountScopeSubscription(conn, record) {
    if (this._pageHiding || !record || record.unsub || record.pending || record.invalid || this._busConnection !== conn) return;
    const generation = record.generation || 0;
    const current = () => !this._pageHiding && this._busConnection === conn &&
      this._accountScopeSubscriptions.get(record.key) === record &&
      (record.generation || 0) === generation;
    record.pending = true;
    const request = { type: WS_SUBSCRIBE_ACCOUNT, media_client_id: this._mediaClientId };
    if (record.selector.endpoint_id) request.endpoint_id = record.selector.endpoint_id;
    if (record.selector.device_id) request.device_id = record.selector.device_id;
    let initialSnapshot = true;
    const initialStates = this._snapshotStore.snapshot();
    conn.subscribeMessage(
      (event) => {
        if (!current() || record.invalid) return;
        if (record.selector.endpoint_id && event?.endpoint_id &&
            record.selector.endpoint_id !== event.endpoint_id) return;
        if (record.selector.device_id && event?.device_id &&
            record.selector.device_id !== event.device_id) return;
        if (event?.kind === "closed") {
          // This is a loss of this client's view, not termination of the call.
          this._revokeAccountScope(record, event);
          return;
        }
        // A preferred selector is resolved by this native stream, never by
        // whichever phone happens to be present in the page-wide cache.
        record.resolvedEndpointId = String(event?.endpoint_id || "").trim();
        const previous = !initialSnapshot ? null : record.resolvedEndpointId
          ? initialStates.get(`endpoint:${record.resolvedEndpointId}`)
          : record.selector.device_id ? [...initialStates.values()].find(
            state => accountStateMatches(state, record.selector),
          ) : undefined;
        const context = initialSnapshot ? { authoritative: true, previousSnapshot: previous } : null;
        initialSnapshot = false;
        this._onAccountState(event, record.selector, context);
      },
      request,
    ).then((unsub) => {
      if (current() && !record.invalid) record.unsub = unsub;
      else unsub();
    }).catch((err) => {
      if (!current()) return;
      if (this._isUnknownEndpointError(err)) {
        this._revokeAccountScope(record, {reason: "unknown_endpoint"});
        return;
      }
      console.warn("voip-stack-engine: Account state subscription failed", err);
      this._scheduleBusSubscriptionRetry(conn);
    }).finally(() => {
      if (current()) record.pending = false;
    });
  }

  _resetAccountScopeSubscriptions(skipPending = false) {
    // A runtime reset can reuse the same HA connection. Keep the last view
    // while revoking every query started before the subscription reset.
    this._snapshotStore.invalidateQueries();
    for (const record of this._accountScopeSubscriptions.values()) {
      if (skipPending && record.pending) continue;
      record.generation = (record.generation || 0) + 1;
      try { record.unsub?.(); } catch (_) {}
      record.unsub = null;
      record.pending = false;
      record.invalid = false;
      record.resolvedEndpointId = "";
    }
  }


  get active() {
    return this._state !== "IDLE";
  }

  get deviceId() {
    return this._deviceId;
  }

  get callId() {
    return this._callId;
  }

  get endpointId() {
    return this._endpointId;
  }

  get mediaCleanupPending() {
    return this._mediaCleanupPromise !== null;
  }

  get microphoneMuted() {
    return this._microphoneMuted;
  }

  canMuteMicrophone(callId, endpointId) {
    return this.documentMediaAuthorized(callId, endpointId) && this.hasLocalMedia(callId, endpointId) &&
      this._callId === String(callId || "") && this._endpointId === String(endpointId || "");
  }

  setMicrophoneMuted(muted, { call_id: callId, endpoint_id: endpointId } = {}) {
    if (!this.canMuteMicrophone(callId, endpointId)) return false;
    const next = Boolean(muted);
    if (next !== this._microphoneMuted) {
      this._microphoneMuted = next;
      this._audioSession.applyMicrophoneEnabled();
      this._persistMediaResumeHints();
      this._emit();
    }
    return true;
  }

  _persistMediaResumeHints(preserveMicrophoneEndpoint = "") {
    try {
      const hints = new Map(this._mediaResumeHints);
      for (const [endpointId, {callId, generation}] of this._localMediaResources) {
        const current = endpointId === this._endpointId &&
          ((callId === this._callId && generation === this._callGeneration) ||
            endpointId === preserveMicrophoneEndpoint);
        const saved = hints.get(endpointId);
        const muted = current ? this._microphoneMuted :
          saved?.callId === callId && saved?.generation === generation &&
            saved?.microphoneMuted === true;
        hints.set(endpointId, Object.freeze({callId, generation, microphoneMuted: muted}));
      }
      this._mediaResumeHints = hints;
      const entries = Object.fromEntries([...hints].map(([endpointId, hint]) => {
        return [endpointId, {call_id: hint.callId, generation: hint.generation,
          microphone_muted: hint.microphoneMuted}];
      }));
      if (Object.keys(entries).length) {
        sessionStorage.setItem(MEDIA_RESUME_HINTS_KEY, JSON.stringify(entries));
      } else {
        sessionStorage.removeItem(MEDIA_RESUME_HINTS_KEY);
      }
    } catch (_) {}
  }

  retainLocalMedia(callId, endpointId, generation = undefined) {
    const endpoint = String(endpointId || "").trim();
    const wanted = String(callId || "");
    if (!endpoint) return false;
    const snapshot = this._snapshotStore.endpoint(endpoint);
    const observed = generation ?? (snapshot?.call_id === wanted ? snapshot.generation :
      this._endpointId === endpoint && this._callId === wanted ? this._callGeneration : 0);
    const version = Number.isSafeInteger(observed) && observed > 0 ? observed : 0;
    const previous = this._localMediaResources.get(endpoint);
    if (wanted) {
      if (previous?.callId !== wanted || previous.generation !== version) {
        this._localMediaResources.set(endpoint, Object.freeze({callId: wanted, generation: version,
          acquiredAfter: this._snapshotStore.receipt(endpoint)}));
        if (snapshot?.call_id === wanted && snapshot.generation === version) this._syncProgress(snapshot);
      }
    } else {
      this._localMediaResources.delete(endpoint);
      this._mediaResumeHints.delete(endpoint);
    }
    this._persistMediaResumeHints();
    this._syncControlHealthMonitor();
    return true;
  }

  hasLocalMedia(callId, endpointId) {
    const wanted = String(callId || "");
    const endpoint = String(endpointId || "").trim();
    return !!wanted && !!endpoint && wanted === this.localMediaCallIdFor(endpoint);
  }

  get localCallState() {
    // The page keeps its media lease and account subscription across navigation.
    const lease = this._localMediaResources.get(this._endpointId);
    if (!lease || lease.callId !== this._callId) return null;
    const state = this._snapshotStore.endpoint(this._endpointId);
    return state?.call_id === lease.callId && state.generation === lease.generation &&
      state.can_control && state.media_owner === "self" ? state : null;
  }

  localMediaCallIdFor(endpointId) {
    return this._localMediaResources.get(String(endpointId || "").trim())?.callId || "";
  }

  documentMediaAuthorized(callId, endpointId) {
    const snapshot = this._snapshotStore.endpoint(String(endpointId || "").trim());
    return Boolean(snapshot?.call_id && snapshot.call_id === String(callId || "") &&
      snapshot.kind !== "closed" && snapshot.can_attach_media === true &&
      ["self", "available"].includes(snapshot.media_owner) && hasAttachableCallMedia(snapshot));
  }

  _mediaAttemptKey(snapshot, epoch = this._snapshotStore.epoch) {
    return JSON.stringify([snapshot?.endpoint_id, snapshot?.call_id, snapshot?.generation,
      snapshot?.dial_id, snapshot?.sequence, snapshot?.revision, epoch]);
  }

  _retireMediaAttempt(snapshot, epoch = this._snapshotStore.epoch) {
    if (!snapshot?.call_id) return;
    if (this._failedMediaAttempts.size >= 256) {
      this._failedMediaAttempts.delete(this._failedMediaAttempts.values().next().value);
    }
    this._failedMediaAttempts.add(this._mediaAttemptKey(snapshot, epoch));
  }

  hasLocalMediaForOtherEndpoint(endpointId) {
    const selected = String(endpointId || "").trim();
    for (const [candidate, claim] of this._localMediaResources) {
      if (candidate !== selected && claim.callId) return true;
    }
    return Boolean(
      this.active && this._endpointId && this._endpointId !== selected,
    );
  }

  tryAcquireMediaIntent(endpointId, token = null) {
    const selected = String(endpointId || "").trim();
    if (!token || !selected) return false;
    if (this._mediaIntent) {
      return this._mediaIntent.token === token;
    }
    if (this.hasLocalMediaForOtherEndpoint(selected)) return false;
    this._resetProgress();
    this._mediaIntent = { endpointId: selected, token };
    return true;
  }

  _createPhoneCommands() {
    return new PhoneCommands({
      accounts: {
        isBrowser: owner => this._dashboardIsBrowser(owner),
        info: owner => this._browserPhoneInfo(owner),
        read: owner => this.readPhoneState(owner),
        query: endpointId => this.readAccountState({endpoint_id: endpointId}),
        current: endpointId => this._snapshotStore.endpoint(endpointId),
        cached: owner => this.accountStateFor(owner),
      },
      control: {
        service: (name, data) => this._hass.callService("voip_stack", name, data),
        rpc: request => this._hass.callWS(request),
        reconnect: () => this._reconnectHaControl(),
        within: controlWithin,
        transportFailure: isHaTransportFailure,
      },
      document: {
        identifier: () => this.mediaClientId,
        newRequestId: () => this.newDocumentRequestId(),
        retain: owner => this.retainBrowserTerminal(owner),
        associated: snapshot => this._documentContacts.associated(snapshot),
        suspended: () => this._pageHiding,
      },
      media: {
        cameraPreference: () => this.cameraSendPreference(),
        acquireIntent: (endpointId, token) => this.tryAcquireMediaIntent(endpointId, token),
        releaseIntent: token => this.releaseMediaIntent(token),
        prepareAudio: options => this.prepareAudioCall(options),
        preparePending: (...args) => this._preparePendingCallMedia(...args),
        claim: (callId, endpointId) => this.retainLocalMedia(callId, endpointId),
        release: (callId, endpointId) => this.releaseLocalMedia(callId, endpointId),
        releaseTerminal: (callId, endpointId) => this._releaseTerminalMedia(callId, endpointId),
        cancelProgress: scope => this._cancelProgress(scope),
        terminalIdentity: () => this._mediaIdentity(),
        activeFor: (callId, endpointId) => this.active && this.callId === callId && this.endpointId === endpointId,
        otherAccount: endpointId => this.hasLocalMediaForOtherEndpoint(endpointId),
        sync: (owner, snapshot) => this.syncDocumentMedia(owner, snapshot),
        resume: (...args) => this.resumeSession(...args),
        waitCleanup: () => this._waitForMediaCleanup(),
        resetStats: () => this._resetStats(),
        idle: () => this._setState("IDLE"),
      },
      onChange: () => this._emit(),
      onError: detail => this.dispatchEvent(new CustomEvent("error", {detail})),
    });
  }

  coalesceAccountAnswer(endpointId, callId, answer, occurrence = null) {
    return this._phoneCommands.coalesceAccountAnswer(endpointId, callId, answer, occurrence);
  }

  releaseMediaIntent(token) {
    if (!token || this._mediaIntent?.token !== token) return false;
    if (this._pendingCallMedia?.intent === this._mediaIntent) {
      void this._pendingCallMedia.cancel(true);
    }
    const endpointId = this._mediaIntent.endpointId;
    this._mediaIntent = null;
    if (!this._localMediaResources.has(endpointId)) void this._discardPreparedAudio();
    this._syncUnmountedAccountState(this._snapshotStore.endpoint(endpointId));
    this._releaseUnusedAccountScopes();
    return true;
  }

  releaseLocalMedia(callId = "", endpointId = "", captured = null) {
    const endpoint = String(endpointId || "").trim();
    if (!endpoint) return;
    const wanted = String(callId || "");
    if (captured && this._localMediaResources.get(endpoint) !== captured) return;
    if (!wanted || !this._localMediaResources.has(endpoint) || wanted === this.localMediaCallIdFor(endpoint)) {
      const owned = this._localMediaResources.has(endpoint);
      if (owned && this._progressCall?.endpoint === endpoint && !this._progressCall.settled) {
        this._stopProgressTone();
      }
      this._localMediaResources.delete(endpoint);
      const hint = this._mediaResumeHints.get(endpoint);
      if (!wanted || hint?.callId === wanted) this._mediaResumeHints.delete(endpoint);
      // Releasing a recovery hint does not change the live microphone. Its
      // mute belongs to the media connection and is reset by close/connect.
      if (owned && this._preparedAudioIntent?.endpointId === endpoint) {
        void this._discardPreparedAudio();
      }
      this._persistMediaResumeHints();
      this._syncControlHealthMonitor();
      this._releaseUnusedAccountScopes();
      this._ensureBusSubscriptions(this._busConnection);
    }
  }

  _accountScopeHasSession(record) {
    const selector = record.selector;
    const endpointId = selector.endpoint_id || record.resolvedEndpointId || (selector.device_id ? [...this._snapshotStore.values()].find(
      (state) => String(state.device_id || state.endpoint_device_id || "") === selector.device_id,
    )?.endpoint_id : "");
    return Boolean(endpointId && (this.localMediaCallIdFor(endpointId) ||
      this._mediaIntent?.endpointId === endpointId));
  }

  _releaseUnusedAccountScopes() {
    for (const [key, record] of this._accountScopeSubscriptions) {
      if (record.refs || this._scopeHasTerminal(record) || this._accountScopeHasSession(record)) continue;
      try { record.unsub?.(); } catch (_) {}
      this._accountScopeSubscriptions.delete(key);
    }
  }

  _syncUnmountedAccountState(state) {
    if (!state) return;
    void this.syncDocumentMedia(this._browserPhoneInfo(state), state).catch(error => {
      if (!(error instanceof AudioSetupSupersededError)) this.dispatchEvent(new CustomEvent("error", {
        detail: { endpoint_id: state.endpoint_id, call_id: state.call_id,
          message: error?.message || String(error) },
      }));
    });
  }

  _mediaIdentity() {
    return {endpointId: this._endpointId, callId: this._callId, generation: this._callGeneration,
      connection: this._connectGeneration, socket: this._ws};
  }

  _mediaIdentityCurrent(identity) {
    const current = this._mediaIdentity();
    return Object.keys(identity).every(key => identity[key] === current[key]);
  }

  _syncControlHealthMonitor() {
    const enabled = !this._pageHiding && !globalThis.document?.hidden &&
      this._localMediaResources.size > 0 && !!this._hass?.connection?.ping;
    if (!enabled) {
      clearTimeout(this._controlHealthTimer);
      this._controlHealthTimer = null;
      this._controlHealthFailures = 0;
      return;
    }
    if (this._controlHealthTimer !== null || this._controlHealthBusy) return;
    this._controlHealthTimer = setTimeout(async () => {
      this._controlHealthBusy = true;
      const connection = this._hass.connection;
      const identity = this._mediaIdentity();
      const claims = [...this._localMediaResources.entries()];
      const current = () => this._hass?.connection === connection && this._mediaIdentityCurrent(identity);
      try {
        await controlWithin(connection.ping());
        this._controlHealthFailures = 0;
        await this.reconcileLocalMedia();
      } catch (_) {
        if (current() && !this._pageHiding &&
            !globalThis.document?.hidden && ++this._controlHealthFailures >= 2) {
          try {
            await this._reconnectHaControl();
            await this.reconcileLocalMedia();
          } catch (_) {
            if (!current()) return;
            for (const [endpointId, claim] of claims) {
              if (current() && this._localMediaResources.get(endpointId) === claim) {
                await this._releaseTerminalMedia(claim.callId, endpointId);
              }
            }
            if (!this.active && !this._ws) this.dispatchEvent(new CustomEvent("error", {
                detail: "Home Assistant is unreachable. Call media was closed locally.",
              }));
          }
        }
      } finally {
        this._controlHealthBusy = false;
        this._controlHealthTimer = null;
        this._syncControlHealthMonitor();
      }
    }, 5000);
    this._controlHealthTimer?.unref?.();
  }

  async _reconnectHaControl() {
    if (this._controlReconnectPromise) return this._controlReconnectPromise;
    const connection = this._hass?.connection;
    if (!connection?.reconnect || !connection?.addEventListener) {
      throw new Error("Home Assistant connection is unavailable.");
    }
    let ready;
    const connected = new Promise((resolve) => { ready = resolve; });
    connection.addEventListener("ready", ready);
    const operation = (async () => {
      try {
        connection.reconnect(true);
        await controlWithin(connected, 5000);
        this._controlHealthFailures = 0;
      } finally {
        connection.removeEventListener("ready", ready);
      }
    })();
    this._controlReconnectPromise = operation;
    try { return await operation; }
    finally {
      if (this._controlReconnectPromise === operation) this._controlReconnectPromise = null;
    }
  }

  async _releaseTerminalMedia(callId, endpointId) {
    const owned = this.localMediaCallIdFor(endpointId);
    if (owned && owned !== callId) return;
    const snapshot = this._snapshotStore.endpoint(endpointId);
    if (snapshot?.call_id === callId) this._retireMediaAttempt(snapshot);
    this.releaseLocalMedia(callId, endpointId);
    if (this._endpointId === endpointId && this._callId === callId) {
      await this.close("terminal_control");
    }
  }

  terminateAccountCall(service, scope) {
    return this._phoneCommands.terminateDocument(service, scope);
  }

  async reconcileLocalMedia() {
    if (
      this._mediaReconcilePromise ||
      !this._hass?.callWS ||
      (!this._localMediaResources.size && !this._mediaResumeHints.size)
    ) return this._mediaReconcilePromise;
    const claims = [...new Map([...this._mediaResumeHints, ...this._localMediaResources])];
    const reconcile = (async () => {
      let changed = false;
      await Promise.all(claims.map(async ([endpointId, claim]) => {
        const {callId} = claim;
        const mediaIdentity = this._mediaIdentity();
        let state;
        try {
          state = await controlWithin(this.readAccountState({endpoint_id: endpointId}));
        } catch (_) {
          // A network/config reload failure cannot prove the claim stale.
          return;
        }
        const local = this._localMediaResources.get(endpointId);
        if (local && local !== claim) return;
        if (this.documentMediaAuthorized(state?.call_id, endpointId)) {
          await this.syncDocumentMedia(this._browserPhoneInfo(state), state);
          return;
        }
        this.releaseLocalMedia(callId, endpointId, local || null);
        changed = true;
        if (
          this._mediaIdentityCurrent(mediaIdentity) &&
          mediaIdentity.endpointId === endpointId &&
          mediaIdentity.callId === callId &&
          mediaIdentity.generation === claim.generation
        ) {
          await this.close("backend_session_ended");
        }
      }));
      if (changed) this._emit();
    })();
    this._mediaReconcilePromise = reconcile;
    try {
      await reconcile;
    } finally {
      if (this._mediaReconcilePromise === reconcile) {
        this._mediaReconcilePromise = null;
      }
    }
  }

  async _mediaAttachState(callId, endpointId) {
    const endpoint = String(endpointId || "").trim();
    if (!this._hass?.callWS || !endpoint) return null;
    try {
      return await this.readAccountState({endpoint_id: endpoint}, {forMedia: true});
    } catch (_) {
      // Failure to inspect ownership is not proof of an expected conflict.
      // In that case the normal media WebSocket error remains user-visible.
      return null;
    }
  }

  _mediaAttachNoLongerBelongsHere(snapshot, callId) {
    if (!snapshot) return false;
    const currentCallId = String(snapshot.call_id || "");
    const currentState = String(snapshot.state || "").toLowerCase();
    return (
      currentCallId !== String(callId || "") ||
      !ACTIVE_ACCOUNT_STATES.has(currentState)
    );
  }

  _mediaAttachOwnedByOther(snapshot, callId) {
    if (!snapshot) return false;
    return (
      (snapshot.can_attach_media === false || String(snapshot.media_owner || "") === "other") &&
      String(snapshot.call_id || "") === String(callId || "") &&
      ACTIVE_ACCOUNT_STATES.has(String(snapshot.state || "").toLowerCase())
    );
  }

  tryRetainAuthorizedMedia(callId, endpointId) {
    const wanted = String(callId || "").trim();
    const endpoint = String(endpointId || "").trim();
    if (!wanted || !endpoint || this._pageHiding) return false;
    const snapshot = this._snapshotStore.endpoint(endpoint);
    if (!this.documentMediaAuthorized(wanted, endpoint)) return false;
    const attemptKey = this._mediaAttemptKey(snapshot);
    if (this._failedMediaAttempts.has(attemptKey)) return false;
    if (this.hasLocalMediaForOtherEndpoint(endpoint)) return false;
    this.retainLocalMedia(wanted, endpoint, snapshot.generation);
    return true;
  }

  claimAccountController(owner, endpointId) {
    if (!owner || owner.isConnected === false) return false;
    const endpoint = String(endpointId || "").trim();
    if (!endpoint) return false;
    const controller = this._accountControllers.get(endpoint);
    if (controller && controller !== owner) return false;
    if (!controller) this._accountControllers.set(endpoint, owner);
    return true;
  }

  hasVisibleCallControls(state) {
    if (state?.can_control !== true || !state.generation) return false;
    for (const view of this._accountViews) {
      if (view.visibleCallControls?.(state)) return true;
    }
    return false;
  }

  registerAccountView(view) {
    this._accountViews.add(view);
    this.requestAnswerFromUrl();
  }

  unregisterAccountView(view) {
    this._accountViews.delete(view);
  }

  answerLinkTarget() {
    const params = new URLSearchParams(globalThis.location?.search || "");
    if (!["1", "true", "yes"].includes((params.get("voip_answer") || "").toLowerCase())) return null;
    const account = (params.get("voip_account") || "").trim().toLocaleLowerCase();
    const endpoint = (params.get("voip_endpoint") || "").trim();
    const callId = (params.get("voip_call_id") || "").trim();
    const views = [...this._accountViews].filter(view => view.isConnected && view._isSipAccountMode());
    const popup = globalThis.__voipStackPopup;
    const receiver = popup?.receivingPopups ? popup : null;
    if (!views.length && !receiver) return {pending: true};
    const stateFor = selector => {
      const scope = [...this._accountScopeSubscriptions.values()].find(record => record.refs &&
        (selector.device_id ? record.selector.device_id === selector.device_id :
          selector.endpoint_id ? record.selector.endpoint_id === selector.endpoint_id ||
            record.resolvedEndpointId === selector.endpoint_id : record.key === "preferred"));
      // Cached snapshots cannot decide an answer intention from a newly opened page.
      if (scope?.invalid) return {state: "unavailable"};
      return scope?.resolvedEndpointId ? this._snapshotStore.endpoint(scope.resolvedEndpointId) : null;
    };
    const entries = views.map(view => ({view, state: stateFor({device_id: view.config?.device_id,
      endpoint_id: view._getAccountEndpointId()})}));
    const popupState = receiver ? stateFor(receiver.binding) : null;
    if (entries.some(entry => !entry.state) || (receiver && !popupState)) return {pending: true};
    const matches = state => state && (!endpoint || state.endpoint_id === endpoint) &&
      (!account || [state.endpoint_id, state.account_username, state.name, state.extension].some(
        value => String(value || "").trim().toLocaleLowerCase() === account)) &&
      (!callId || state.call_id === callId);
    const incoming = state => matches(state) && state.call_id && state.enabled !== false &&
      state.available !== false && state.can_control !== false && phoneCallPresentation(state).incoming;
    if (receiver && incoming(popupState)) {
      return {popup: receiver, state: popupState, view: entries.find(entry => entry.view._incomingPopupMode &&
        entry.state.endpoint_id === popupState.endpoint_id)?.view};
    }
    const accounts = new Map();
    for (const entry of entries) {
      if (entry.view._incomingPopupMode || !incoming(entry.state)) continue;
      const controller = this._accountControllers.get(entry.view._accountRuntimeKey());
      if (!accounts.has(entry.state.endpoint_id) || controller === entry.view) accounts.set(entry.state.endpoint_id, entry);
    }
    if (accounts.size === 1) return accounts.values().next().value;
    // An exact call link may await that call's canonical identity. A plain
    // Answer intention is exhausted by an idle or ambiguous initial view.
    return !accounts.size && callId ? {pending: true} : {};
  }

  clearAnswerLink() {
    const url = new URL(location.href);
    for (const field of ["voip_answer", "voip_account", "voip_endpoint", "voip_call_id"]) url.searchParams.delete(field);
    history.replaceState(history.state, "", `${url.pathname}${url.search}${url.hash}`);
  }

  requestAnswerFromUrl() {
    if (this._answerLinkQueued || !globalThis.location?.search?.includes("voip_answer")) return;
    this._answerLinkQueued = true;
    queueMicrotask(() => {
      this._answerLinkQueued = false;
      const target = this.answerLinkTarget();
      if (!target || target.pending) return;
      if (target.popup && !target.view) { target.popup.open(); return; }
      if (!target.view) { this.clearAnswerLink(); return; }
      if (!target.view.focusPhoneView()) { this.clearAnswerLink(); return; }
      target.view._maybeAnswerFromUrl();
    });
  }

  activateAccountController(owner, controllerKey, endpointId) {
    if (!owner || owner.isConnected === false) return false;
    const endpoint = String(endpointId || "").trim();
    const key = String(controllerKey || "").trim();
    if (!endpoint || !key) return false;
    const current = this._accountControllers.get(key);
    if (current && current !== owner && this.localMediaCallIdFor(endpoint)) return false;
    this._accountControllers.set(key, owner);
    return true;
  }

  // Move presentation between views of the same phone without changing its
  // page-owned media session or acquiring another microphone.
  focusAccountView(owner, controllerKey, endpointId) {
    const endpoint = String(endpointId || "").trim();
    const key = String(controllerKey || "").trim();
    if (!owner || owner.isConnected === false || !key || !endpoint) return false;
    if (this._callId && this._endpointId && this._endpointId !== endpoint) return false;
    if (this._accountControllers.get(key) === owner) return true;
    const previous = this._accountControllers.get(key);
    this._accountControllers.set(key, owner);
    if (previous && this._videoCanvasOwner === previous) this.releaseVideoCanvas(previous);
    this._emit();
    return true;
  }

  releaseAccountController(owner, endpointId) {
    const endpoint = String(endpointId || "").trim();
    if (!owner || this._accountControllers.get(endpoint) !== owner) return false;
    this._accountControllers.delete(endpoint);
    this._emit();
    return true;
  }

  get stats() {
    return { ...this._stats, video: this._video?.stats || {} };
  }

  get videoActive() {
    return Boolean(this._video?.active);
  }

  get videoCanvasOwner() { return this._videoCanvasOwner; }

  get videoVisible() {
    if (!this._callId || this._video?.callId !== this._callId || !this._video.visible) return false;
    // Account publication can precede both WebSocket handoffs. A rendered
    // picture belongs only to its original, still receiving participation.
    const phone = this._snapshotStore.endpoint(this._endpointId);
    return !phone || (this._video.endpointId === this._endpointId &&
      phone.call_id === this._callId && Number(phone.generation || 0) === this._callGeneration &&
      phone.video_active !== false && phone.video_direction !== "sendonly");
  }

  setVideoCanvas(canvas) {
    this._videoCanvas = canvas || null;
    if (this._video) this._video.setCanvas(this._videoCanvas);
  }

  claimVideoCanvas(owner, canvas, endpointId) {
    if (!owner || owner.isConnected === false || !canvas) return false;
    const endpoint = String(endpointId || "").trim();
    if (!endpoint) return false;
    if (
      this._videoCanvasOwner &&
      this._videoCanvasOwner !== owner &&
      this._videoCanvasEndpointId === endpoint
    ) return false;
    if (
      this._videoCanvasOwner &&
      this._videoCanvasOwner !== owner &&
      this._endpointId !== endpoint
    ) return false;
    this._videoCanvasOwner = owner;
    this._videoCanvasEndpointId = endpoint;
    this.setVideoCanvas(canvas);
    return true;
  }

  releaseVideoCanvas(owner) {
    if (!owner || this._videoCanvasOwner !== owner) return false;
    this._videoCanvasOwner = null;
    this._videoCanvasEndpointId = "";
    this.setVideoCanvas(null);
    return true;
  }

  get videoCanSend() {
    return Boolean(this._video?.canSend);
  }

  videoCameraEnabledFor(endpointId, callId) {
    const video = this._video;
    if (!callId || !endpointId || this._callId !== callId || this._endpointId !== endpointId ||
        !video?.active || video.callId !== callId || video.endpointId !== endpointId) return null;
    return video.cameraEnabled;
  }

  get mediaDeviceState() {
    return {
      ...this._mediaDevices.state,
      supports_output_selection: this._audioSession.supportsOutputSelection(),
    };
  }

  get audioLevel() {
    return this._audioSession.level;
  }

  setAudioCodec(codec) {
    this._mediaDevices.setAudioCodec(codec);
  }

  async refreshMediaDevices(options = {}) {
    await this._mediaDevices.refresh(options);
    return this.mediaDeviceState;
  }

  async setMediaDevice(kind, deviceId = "") {
    const selected = String(deviceId || "");
    if (kind === "audioinput") return this._selectMicrophone(selected, true);
    if (kind === "audiooutput") return this._selectAudioOutput(selected, true);
    if (kind === "videoinput") return this._selectCamera(selected, true);
    throw new Error(`Unsupported media device kind: ${kind}`);
  }

  async cycleVideoInput() {
    const cameras = this._mediaDevices.state.devices.videoinput;
    if (cameras.length < 2) return false;
    const current = this._mediaDevices.state.active.videoinput ||
      this._mediaDevices.preference("videoinput");
    const index = cameras.findIndex((device) => device.deviceId === current);
    await this.setMediaDevice(
      "videoinput",
      cameras[(index + 1 + cameras.length) % cameras.length].deviceId,
    );
    return true;
  }

  async _selectMicrophone(deviceId, remember) {
    return this._audioSession.selectMicrophone(deviceId, async (settings) => {
      if (remember) this._mediaDevices.commit("audioinput", deviceId, settings);
      else this._mediaDevices.setActive("audioinput", settings.deviceId || deviceId);
      this.recordAutoAnswerMedia("audio", true);
      await this._mediaDevices.refresh();
      return this.mediaDeviceState;
    });
  }

  async _selectAudioOutput(deviceId, remember) {
    return this._audioSession.selectAudioOutput(deviceId, async (selected) => {
      if (remember) this._mediaDevices.commit("audiooutput", selected, { deviceId: selected });
      else this._mediaDevices.setActive("audiooutput", selected);
      await this._mediaDevices.refresh();
      return this.mediaDeviceState;
    });
  }

  async _selectCamera(deviceId, remember) {
    let settings = {};
    if (this._video?.active && this._video.cameraEnabled) {
      settings = await this._video.switchCamera(deviceId);
    } else {
      let stream = null;
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          video: exactDeviceConstraint({}, deviceId),
          audio: false,
        });
        const track = stream?.getVideoTracks?.()[0];
        if (!track) throw new Error("No browser camera track is available");
        settings = track.getSettings?.() || {};
      } finally {
        stream?.getTracks?.().forEach((track) => track.stop());
      }
    }
    this._video?.setCameraDevicePreference(deviceId);
    if (remember) this._mediaDevices.commit("videoinput", deviceId, settings);
    else this._mediaDevices.setActive("videoinput", settings.deviceId || deviceId);
    await this._mediaDevices.refresh();
    return this.mediaDeviceState;
  }

  async _recoverRemovedMediaDevices(state = {}) {
    const devices = state.devices || {};
    const active = state.active || {};
    const missing = (kind) => active[kind] && (devices[kind] || []).length > 0 &&
      !(devices[kind] || []).some((device) => device.deviceId === active[kind]);
    try {
      if (missing("audioinput")) await this._selectMicrophone("", false);
      if (missing("audiooutput")) await this._selectAudioOutput("", false);
      if (missing("videoinput")) await this._selectCamera("", false);
    } catch (err) {
      console.warn("voip-stack-engine: media device recovery failed", err);
    }
  }

  async prepareAudioCall(options = {}) {
    const intent = { endpointId: this._mediaIntent?.endpointId || "" };
    this._preparedAudioIntent = intent;
    let timer;
    try {
      return await Promise.race([
        this._audioSession.prepare(options),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error("Browser audio preparation timed out.")), 15000);
        }),
      ]);
    } catch (error) {
      if (this._preparedAudioIntent === intent) await this._discardPreparedAudio();
      throw error;
    } finally { clearTimeout(timer); }
  }

  async _discardPreparedAudio() {
    this._preparedAudioIntent = null;
    await this._audioSession.discardPrepared();
  }

  suspendVideoForHangup(
    callId,
    endpointId,
  ) {
    const wantedCallId = String(callId || "");
    const endpoint = String(endpointId || "").trim();
    if (!wantedCallId || !endpoint) return Promise.resolve();
    if (
      this._callId &&
      (this._callId !== wantedCallId || this._endpointId !== endpoint)
    ) return Promise.resolve();
    if (
      this._video?.callId &&
      this._video.callId !== wantedCallId
    ) return Promise.resolve();
    this._videoHangupSuspendedKey = `${endpoint}|${wantedCallId}`;
    this._videoAttachGeneration++;
    this._videoAttachPromise = null;
    this._videoAttachCallId = "";
    // close() synchronously detaches the WebSocket, camera and decoder workers
    // before its first await. SIP/audio ownership remains authoritative so a
    // failed service request can still be retried.
    return this._video ? this._video.close() : Promise.resolve();
  }

  // Check if the microphone or camera is available to auto-answer a call. We
  // can't reliably do that without potentially prompting the user for
  // permission, so we should do it in advance, at a time when a user is likely
  // to be present to interact with the prompt, rather than waiting until a
  // call arrives, which could prompt the user with no context.
  // Each media kind has one result for the whole page, not per card, so
  // recreating a card on a view change never checks again, and concurrent
  // callers share one check. A user gesture (recordAutoAnswerMedia) or a
  // permission change (resetAutoAnswerMedia) replaces it.
  checkAutoAnswerMedia(kind) {
    const media = kind === "video" ? "video" : "audio";
    let entry = this._autoAnswerMedia.get(media);
    if (!entry) {
      entry = { result: null, promise: null };
      this._autoAnswerMedia.set(media, entry);
      entry.promise = this._probeAutoAnswerMedia(media).then((result) => {
        // A reset or a user gesture may have replaced this entry while the
        // probe was running; a stale result must not overwrite it.
        if (this._autoAnswerMedia.get(media) === entry) {
          entry.result = result;
          this._emit();
        }
        return result;
      });
    }
    return entry.promise;
  }

  autoAnswerMediaResult(kind) {
    return this._autoAnswerMedia.get(kind === "video" ? "video" : "audio")?.result || null;
  }

  // The card's Auto Answer and Send Camera UI toggles open the device when
  // tapped; save that result to avoid trying to open it again.
  recordAutoAnswerMedia(kind, ready) {
    const result = { ready: Boolean(ready) };
    this._autoAnswerMedia.set(kind === "video" ? "video" : "audio", {
      result,
      promise: Promise.resolve(result),
    });
    this._emit();
  }

  resetAutoAnswerMedia(kind = "") {
    if (kind) this._autoAnswerMedia.delete(kind === "video" ? "video" : "audio");
    else this._autoAnswerMedia.clear();
    this._emit();
  }

  // The check behind checkAutoAnswerMedia. If the Permissions API returns
  // `granted` we can trust it; however, Android/iOS WebViews grant through
  // the native app while reporting `prompt` or `denied`, so any other state
  // is checked by attempting to open the device, which may show a permission
  // prompt (the browser's, or Android's in an app).
  async _probeAutoAnswerMedia(media) {
    try {
      const status = await navigator.permissions?.query?.({
        name: media === "video" ? "camera" : "microphone",
      });
      if (status) this._watchMediaPermission(media, status);
      if (status?.state === "granted") return { ready: true };
    } catch (_) {
      // Unsupported permission names fall through to a real acquisition.
    }
    const ready = media === "video"
      ? await this.prepareVideoCameraPermission()
      : await this.prepareMicrophonePermission();
    return { ready };
  }

  // Desktop browsers fire `change` when site settings change, so a saved
  // failure can recover without a reload. Android WebViews never fire it.
  _watchMediaPermission(media, status) {
    if (this._watchedMediaPermissions.has(media)) return;
    if (typeof status.addEventListener !== "function") return;
    this._watchedMediaPermissions.add(media);
    status.addEventListener("change", () => this.resetAutoAnswerMedia(media));
  }

  // Check if access to the camera is available, by attempting to open it then
  // releasing it. This may prompt for permission.
  async prepareVideoCameraPermission() {
    return (await settleWithin(this._probeVideoCameraPermission(), 3000)) === true;
  }

  async _probeVideoCameraPermission() {
    if (!navigator.mediaDevices?.getUserMedia) return false;
    let stream = null;
    try {
      const base = {
        width: { ideal: 640, max: 1280 },
        height: { ideal: 360, max: 720 },
        frameRate: { ideal: 15, max: 20 },
      };
      const selected = this._mediaDevices.preference("videoinput");
      try {
        stream = await navigator.mediaDevices.getUserMedia({
          video: exactDeviceConstraint(base, selected),
          audio: false,
        });
      } catch (err) {
        if (!selected) throw err;
        stream = await navigator.mediaDevices.getUserMedia({ video: base, audio: false });
      }
      return Boolean(stream?.getVideoTracks?.()[0]);
    } catch (err) {
      console.warn("voip-stack-engine: camera permission unavailable; continuing receive-only", err);
      return false;
    } finally {
      for (const track of stream?.getTracks?.() || []) track.stop();
    }
  }

  // The microphone counterpart of prepareVideoCameraPermission. Unlike
  // prepareAudioCall, it releases the microphone straight away instead of
  // keeping it open for the next call.
  async prepareMicrophonePermission() {
    return this._audioSession.probeMicrophonePermission();
  }

  async _loadVideo() {
    if (this._video) return this._video;
    if (!this._videoLoadPromise) {
      this._videoLoadPromise = import(`./voip-stack-video.js?v=${encodeURIComponent(MODULE_VERSION)}`)
        .then(({ VoipStackVideo }) => {
          const video = new VoipStackVideo();
          if (this._hass) video.configure(this._hass, this._mediaClientId);
          video.setCameraDevicePreference(
            this._mediaDevices.preference("videoinput"),
          );
          video.setCanvas(this._videoCanvas);
          video.addEventListener("state", () => {
            const settings = video.cameraSettings;
            this._mediaDevices.setActive(
              "videoinput",
              String(settings.deviceId || ""),
            );
            this._emit();
          });
          this._video = video;
          return video;
        })
        .finally(() => { this._videoLoadPromise = null; });
    }
    return this._videoLoadPromise;
  }

  statsText() {
    if (!this.active) return "";
    const video = this._video?.active
      ? ` | Video TX: ${this._video.stats.sent} RX: ${this._video.stats.received} Render: ${this._video.stats.rendered || 0} Drop: ${this._video.stats.dropped} Gap: ${Math.round(this._video.stats.max_frame_gap_ms || 0)}ms Src: ${Math.round(this._video.stats.max_source_gap_ms || 0)}ms Arr: ${Math.round(this._video.stats.max_arrival_gap_ms || 0)}ms Playout: ${Math.round(this._video.stats.playout_ms || 0)}ms`
      : "";
    return `Sent: ${this._stats.sent} | Recv: ${this._stats.received} | TxDrop: ${this._stats.tx_dropped || 0} | Buf: ${this._stats.buffered_frames} | Und: ${this._stats.underruns || 0}${video}`;
  }

  _emit() {
    this._ensureBusSubscriptions(this._busConnection);
    this.dispatchEvent(new CustomEvent("state", {
      detail: {
        state: this._state,
        device_id: this._deviceId,
        endpoint_id: this._endpointId,
        stats: { ...this._stats },
      },
    }));
  }

  _setState(state) {
    const target = String(state || "").toUpperCase();
    if (target === this._state) return;
    this._state = target;
    this._emit();
  }

  _forceIdle() {
    this._state = "IDLE";
    if (!this._pageHiding) this._emit();
  }

  _onBusEvent(event) {
    if (event?.event_type === "voip_stack.runtime_ready") {
      this._phoneStateReady(true);
      return;
    }
    if (event?.event_type === "voip_stack.activity") {
      // The legacy external envelope has no monitor revision or retraction.
      // Browser activity is accepted only with the ordered phone projection.
      return;
    }
    const data = event?.data;
    if (!data) return;
    const eventType = String(data.type || "").toLowerCase();
    const eventState = String(data.state || "").toLowerCase();
    const terminal = TERMINAL_CALL_EVENT_TYPES.has(eventType) ||
      (!ACTIVE_ACCOUNT_STATES.has(eventState) &&
        ["idle", "ended", "cancelled", "timeout", "failed", "declined", "busy"]
          .includes(eventState));
    const terminalCallId = String(data.call_id || "");
    const terminalEndpointId = String(data.endpoint_id || "");
    if (terminal && terminalCallId) {
      // Call events can arrive after a newer account snapshot. They request
      // a fresh server projection; only the ordered snapshot reducer can
      // revoke this document's media authorization or report termination.
      const endpoints = new Map([...this._mediaResumeHints, ...this._localMediaResources]);
      for (const [endpointId, resource] of endpoints) {
        if (resource.callId !== terminalCallId ||
            (terminalEndpointId && endpointId !== terminalEndpointId)) continue;
        void this.readAccountState({endpoint_id: endpointId}).catch(() => {});
      }
    }
    const scope = (data.scope || "").toLowerCase();
    for (const id of [data.device_id, data.source_device_id, data.dest_device_id, data.session_device_id]) {
      if (!id) continue;
      const key = `${id}|${scope}`;
      if (!this._lastEvents.has(key) && this._lastEvents.size >= 256) {
        this._lastEvents.delete(this._lastEvents.keys().next().value);
      }
      this._lastEvents.set(key, event);
    }
    for (const cb of this._callSubscribers) {
      try { cb(event); } catch (err) { console.error("voip-stack-engine subscriber", err); }
    }
  }

  subscribeCallEvents(cb) {
    this._callSubscribers.add(cb);
    this._ensureBusSubscriptions(this._busConnection);
    for (const event of this._lastEvents.values()) {
      try { cb(event); } catch (err) { console.error("voip-stack-engine replay", err); }
    }
    return () => {
      this._callSubscribers.delete(cb);
      this._ensureBusSubscriptions(this._busConnection);
    };
  }

  accountStateFor(selector = {}) {
    return this._snapshotStore.forSelector(selector,
      this._accountScopeSubscriptions.get("preferred")?.resolvedEndpointId);
  }

  rememberAccountState(state, context = null) {
    const accepted = this._snapshotStore.remember(state, {...context,
      operationPending: this._phoneCommands.busy(String(state?.endpoint_id || "").trim())});
    if (accepted) this._maybeAutoAnswer(state);
    return accepted;
  }

  async readAccountState(selector = {}, {forMedia = false} = {}) {
    const connection = this._busConnection;
    const scope = normaliseAccountSelector(selector);
    const query = this._snapshotStore.beginQuery(this.accountStateFor(selector));
    const result = await this._hass.callWS({ type: "voip_stack/account_state",
      ...scope, media_client_id: this._mediaClientId });
    if (connection !== this._busConnection) {
      throw new Error("The phone state request was superseded.");
    }
    if (!accountStateMatches(result, scope)) {
      throw new Error("The phone state response does not match the requested account.");
    }
    const completion = this._snapshotStore.completeQuery(result, query, this.accountStateFor(selector));
    if (completion.status === "superseded") throw new Error("The phone state request was superseded.");
    if (completion.status === "revoked") throw new Error("This phone state subscription was revoked.");
    if (completion.accepted) {
      if (forMedia) {
        // The view receives this accepted fact immediately. Its exact receipt
        // remains an inspection of an existing media operation, not a new
        // request to recover or adopt resources before that owner validates it.
        this._mediaInspectionReceipts.add(this._snapshotStore.receipt(result.endpoint_id));
      }
      if (!forMedia) this._maybeAutoAnswer(result);
      this._publishAccountSnapshot(result);
    }
    // Media inspection needs this response's admitted authority. A newer
    // cached snapshot can update a view, but cannot promote a stale grant.
    return forMedia ? (completion.accepted ? result : null) : completion.snapshot || result;
  }

  _onAccountState(state, subscriptionSelector = null, context = null) {
    if (!this.rememberAccountState(state, context)) return;
    this._publishAccountSnapshot(state, subscriptionSelector, context);
  }

  _publishAccountSnapshot(state, subscriptionSelector = null, context = null) {
    const receipt = this._snapshotStore.receipt(state.endpoint_id);
    const delivery = {...context, receipt};
    this._syncProgress(state);
    if (state.endpoint_id === this._endpointId) this._syncRtcAudio();
    if (!this._mediaInspectionReceipts.has(receipt)) {
      void this._adoptAccountReplacement(state).catch((error) => {
        if (error instanceof AudioSetupSupersededError) return;
        this.dispatchEvent(new CustomEvent("error", { detail: error?.message || String(error) }));
      });
      this._syncUnmountedAccountState(state);
    }
    for (const cb of this._accountSubscribers) {
      const selector = this._accountSubscriberSelectors.get(cb) || {};
      // Dispatch only through the subscription owned by this callback so one
      // backend event cannot be delivered twice via overlapping selectors.
      if (
        subscriptionSelector &&
        accountScopeKey(selector) !== accountScopeKey(subscriptionSelector)
      ) continue;
      if (!accountStateMatches(state, selector)) continue;
      try { cb(state, delivery); } catch (err) { console.error("voip-stack-engine account state subscriber", err); }
    }
    this.requestAnswerFromUrl();
  }

  async _adoptAccountReplacement(state) {
    const endpointId = String(state?.endpoint_id || "");
    const callId = String(state?.call_id || "");
    const previousCallId = String(state?.media_handoff?.previous_call_id || "");
    const predecessor = this._localMediaResources.get(endpointId);
    const generation = Number(state?.generation || 0);
    const connection = this._hass?.connection;
    const busLease = this._busSubscription;
    const mediaIdentity = this._mediaIdentity();
    let claim = predecessor;
    // Retirement may close the old socket while the document lookup is in
    // flight. A new connection or an explicit local close still supersedes it.
    const sameConnection = () => this._mediaIdentityCurrent({...mediaIdentity,
      socket: this._ws === null ? null : mediaIdentity.socket});
    const accepted = () => {
      const latest = this._snapshotStore.endpoint(endpointId);
      return latest?.call_id === callId && Number(latest.generation || 0) === generation &&
        latest.media_handoff?.previous_call_id === previousCallId &&
        latest.media_handoff?.endpoint_id === endpointId &&
        isEstablishedCallState(latest.state) && latest.can_attach_media === true;
    };
    const current = () => !this._pageHiding && endpointId && callId && previousCallId &&
      callId !== previousCallId && state.media_handoff?.endpoint_id === endpointId &&
      isEstablishedCallState(state.state) && state.can_attach_media === true &&
      this._hass?.connection === connection && this._busSubscription === busLease &&
      sameConnection() && accepted() &&
      this._localMediaResources.get(endpointId) === claim;
    if (predecessor?.callId !== previousCallId || !current()) return false;
    // Correlate existing physical resources with the server's handoff receipt
    // so mute survives this switch. Recovery without a predecessor follows
    // the same authorized snapshot through syncDocumentMedia.
    this.retainLocalMedia(callId, endpointId, generation);
    claim = this._localMediaResources.get(endpointId);
    this._persistMediaResumeHints(endpointId);
    let adopted = false;
    try {
      const authorized = await this._mediaAttachState(callId, endpointId);
      if (!current() || !authorized || authorized.call_id !== callId ||
          Number(authorized.generation || 0) !== generation ||
          authorized.media_handoff?.previous_call_id !== previousCallId ||
          authorized.media_handoff?.endpoint_id !== endpointId ||
          !isEstablishedCallState(authorized.state) || authorized.can_attach_media !== true ||
          !["self", "available"].includes(authorized.media_owner)) return false;
      adopted = true;
      await this.resumeSession(this._browserPhoneInfo(authorized),
        authorized.session_device_id || authorized.device_id, authorized);
      return true;
    } finally {
      if (!adopted && this._localMediaResources.get(endpointId) === claim && sameConnection()) {
        this._localMediaResources.set(endpointId, predecessor);
        this._persistMediaResumeHints();
        this._syncControlHealthMonitor();
      }
    }
  }

  subscribeAccountState(cb, selector = {}) {
    const normalised = normaliseAccountSelector(selector);
    const key = accountScopeKey(normalised);
    this.retainBrowserTerminal(normalised);
    this._accountSubscribers.add(cb);
    this._accountSubscriberSelectors.set(cb, normalised);
    let record = this._accountScopeSubscriptions.get(key);
    if (!record) {
      record = {
        key,
        selector: normalised,
        refs: 0,
        unsub: null,
        pending: false,
        invalid: false,
        resolvedEndpointId: "",
      };
      this._accountScopeSubscriptions.set(key, record);
    }
    record.refs++;
    if (this._busConnection) this._ensureAccountScopeSubscription(this._busConnection, record);
    // A preserved Device ID may have historical snapshots under a retired
    // account identity. Replay only its current canonical selection: replaying
    // the old endpoint first pins a newly mounted popup to that stale identity.
    const state = normalised.endpoint_id || normalised.device_id
      ? this._snapshotStore.forSelector(normalised)
      : this._snapshotStore.endpoint(record.resolvedEndpointId);
    if (state && accountStateMatches(state, normalised)) {
      try { cb(state); } catch (err) { console.error("voip-stack-engine account state replay", err); }
    }
    return () => {
      this._accountSubscribers.delete(cb);
      this._accountSubscriberSelectors.delete(cb);
      record.refs = Math.max(0, record.refs - 1);
      if (record.refs || this._scopeHasTerminal(record) || this._accountScopeHasSession(record)) return;
      try { record.unsub?.(); } catch (_) {}
      if (this._accountScopeSubscriptions.get(key) === record) {
        this._accountScopeSubscriptions.delete(key);
      }
    };
  }

  _dashboardIsBrowser(owner) {
    return Boolean(owner?.ha_client_supported || owner?.browser_client ||
      ["browser", "sip_account"].includes(owner?.kind || owner?.endpoint_type));
  }

  _browserPhoneInfo(owner) {
    let microphoneAntiAlias = owner.microphone_anti_alias;
    if (microphoneAntiAlias === undefined) {
      try {
        microphoneAntiAlias = phonePreferences(localStorage, owner.device_id, owner.endpoint_id).microphoneFilter;
      } catch (_) { microphoneAntiAlias = true; }
    }
    return { ...owner, browser_client: true, microphone_anti_alias: microphoneAntiAlias };
  }

  async readPhoneState(owner) {
    if (!owner?.device_id || !owner?.endpoint_id || !this._hass) {
      throw new Error("Choose a phone in the dashboard editor.");
    }
    if (this._dashboardIsBrowser(owner)) return this.readAccountState(owner);
    const phone = this._phoneStates.get(owner.endpoint_id) || {};
    const selected = (phone.calls || []).find((call) => call.direction === "incoming" && call.state === "early")
      || phone.calls?.[0];
    return { ...phone, ...selected, call_id: selected?.id || "",
      state: selected?.state === "early" ? "ringing" : phone.state };
  }



  async dashboardSyncOwner(owner, snapshot) {
    return this.syncDocumentMedia(owner, snapshot);
  }

  async syncDocumentMedia(owner, snapshot) {
    if (!this._dashboardIsBrowser(owner) || !snapshot || this._pageHiding) return;
    const endpointId = String(owner.endpoint_id || snapshot.endpoint_id || "");
    if (String(snapshot.endpoint_id || endpointId) !== endpointId) return;
    // Views can retain an earlier rendering. All resource decisions use the
    // single accepted projection, including query absence and revocation.
    const accepted = this._snapshotStore.endpoint(endpointId);
    if (!accepted) return;
    // A view can request synchronization while presenting an inspection
    // response. The inspecting owner alone validates and commits its media
    // result; a later normal push/query has a fresh receipt and may recover.
    if (this._mediaInspectionReceipts.has(this._snapshotStore.receipt(endpointId))) return;
    const callId = String(accepted.call_id || "");
    const local = this._localMediaResources.get(endpointId);
    const observedAfterAcquisition = local &&
      local.acquiredAfter !== this._snapshotStore.receipt(endpointId);
    const revoked = accepted.kind === "closed" || accepted.can_attach_media === false ||
      accepted.media_owner === "other";
    if (revoked) {
      const hint = this._mediaResumeHints.get(endpointId);
      if (!local && hint) this.releaseLocalMedia(hint.callId, endpointId);
      if (observedAfterAcquisition) {
        this.releaseLocalMedia(local.callId, endpointId, local);
        if (this._endpointId === endpointId && this._callId === local.callId &&
            this._callGeneration === local.generation) await this.close("media_authorization_revoked");
      }
      return;
    }
    if (this._phoneCommands.busy(endpointId) || this._mediaIntent?.endpointId === endpointId ||
        this.mediaCleanupPending || this._phoneCommands.terminating(endpointId, callId)) return;
    if (this.active && this.endpointId && this.endpointId !== endpointId) return;
    if (this.tryRetainAuthorizedMedia(callId, endpointId)) {
      return this.resumeSession(this._browserPhoneInfo(owner), owner.device_id || accepted.device_id, accepted);
    }
    if (observedAfterAcquisition && TERMINAL_ACCOUNT_STATES.has(String(accepted.state || "").toLowerCase())) {
      this.releaseLocalMedia(local.callId, endpointId, local);
      if (this._endpointId === endpointId && this._callId === local.callId &&
          this._callGeneration === local.generation) await this.close("server_media_retired");
    }
  }

  dashboardStartCall(owner, target, context = {}) {
    return this.originatePhone(owner, target, context);
  }

  originatePhone(owner, target, context = {}) {
    return this._phoneCommands.originate(owner, target, context);
  }

  dashboardAnswer(owner, snapshot, options = {}) {
    return this.answerPhone(owner, snapshot, options);
  }

  answerPhone(owner, snapshot, options = {}) {
    return this._phoneCommands.answer(owner, snapshot, options);
  }



  _maybeAutoAnswer(snapshot) {
    this._phoneCommands.considerAutoAnswer(snapshot);
  }

  dashboardTerminate(action, owner, snapshot) {
    return this._phoneCommands.terminate(action, owner, snapshot);
  }

  dashboardPickup(owner, target, candidate) {
    return this._phoneCommands.pickup(owner, target, candidate);
  }

  _resetProgress() {
    this._progressCall = null;
    this._stopProgressTone();
  }

  _cancelProgress(scope) {
    const call = this._progressCall;
    if (!call || call.endpoint !== scope.endpoint_id || call.id !== scope.call_id ||
        (scope.expected_generation && call.generation !== scope.expected_generation)) return;
    call.cancelled = true;
    this._stopProgressTone();
  }

  _stopProgressTone() {
    const run = this._progressTone;
    this._progressTone = null;
    if (run?.playback) void run.playback.stop().catch(() => {});
  }

  async _playProgressTone(kind) {
    if (this._progressTone?.kind === kind) return;
    this._stopProgressTone();
    if (!kind || this._pageHiding || this._ringtoneRequests.size) return;
    const run = this._progressTone = {kind};
    let temporary;
    try {
      // Ringback can use the outgoing call's own output. Terminal signals
      // outlive media teardown and must release their own temporary clock.
      const callOutput = kind === "ringback" && (this._audioSession?.prepared?.audioContext ||
        (this._endpointId === this._progressCall?.endpoint && this._audioSession?.audioContext));
      let context = callOutput;
      if (!context || context.state === "closed") {
        const Ctor = window.AudioContext || window.webkitAudioContext;
        if (!Ctor) return;
        context = temporary = new Ctor();
      }
      // A late autoplay grant must never replay a cancelled or answered call.
      if (context.state === "suspended") await settleWithin(context.resume(), 500);
      if (this._progressTone !== run || context.state !== "running") return;
      const output = this._mediaDevices.preference("audiooutput") || "";
      if (temporary && context.setSinkId && context.sinkId !== output) await context.setSinkId(output);
      if (this._progressTone !== run) return;
      run.playback = playVoipProgress(context, this._hass?.config?.country, kind);
      await run.playback?.drained;
    } catch (error) {
      // A blocked audio output cannot affect SIP admission or teardown.
      console.warn("voip-stack-engine: call progress audio unavailable", error);
    } finally {
      if (this._progressTone === run) this._progressTone = null;
      if (temporary && temporary.state !== "closed") {
        try {
          await temporary.close();
        } catch (error) {
          console.warn("voip-stack-engine: progress audio cleanup failed", error);
        }
      }
    }
  }

  _syncProgress(snapshot) {
    if (!snapshot) return;
    const {endpoint_id: endpoint, call_id: id, generation} = snapshot;
    const call = this._progressCall;
    const same = call && call.endpoint === endpoint && call.id === id && call.generation === generation;
    if (snapshot.kind === "closed" || snapshot.can_control === false || !id || this._pageHiding) {
      if (call?.endpoint === endpoint) this._resetProgress();
      return;
    }
    const {state, outgoing} = phoneCallPresentation(snapshot);
    if (TERMINAL_ACCOUNT_STATES.has(state)) {
      // Terminal snapshots have no media grant. Only the exact occurrence
      // previously admitted on this document can produce one final signal.
      if (!same || call.settled) return;
      call.terminal = true;
      const code = Number(snapshot.sip_status_code);
      // Releasing the media port can publish idle with the previous 180
      // before the SIP result for this same occurrence reaches the document.
      if (state === "idle" && !snapshot.terminal_reason && !(code >= 300)) {
        this._stopProgressTone();
        return;
      }
      call.settled = true;
      const cancelled = !outgoing || state === "cancelled" ||
        ["cancelled", "local_hangup", "superseded"].includes(snapshot.terminal_reason);
      const tone = cancelled || call.cancelled || call.audio || snapshot.early_audio === true
        ? null : [486, 600].includes(code) ? "busy" : code === 503 ? "congestion" : null;
      void this._playProgressTone(tone);
      return;
    }
    if (same && (state === "terminating" || (state === "remote_ringing" && !snapshot.can_attach_media))) {
      // The audio WebSocket may be retired before the final SIP observation.
      this._stopProgressTone();
      return;
    }
    const retained = this._localMediaResources.get(endpoint);
    const local = retained?.callId === id && retained.generation === generation;
    const pending = this._pendingCallMedia?.sent && this._mediaIntent?.endpointId === endpoint &&
      this._mediaIntent.token.kind === "call" && !this._mediaIntent.token.cancelled;
    if (!outgoing || !["calling", "remote_ringing", "connecting"].includes(state) ||
        !Number.isSafeInteger(generation) || generation <= 0 ||
        snapshot.can_attach_media !== true || !["available", "self"].includes(snapshot.media_owner) ||
        (!local && !pending)) {
      if (call?.endpoint === endpoint) this._resetProgress();
      return;
    }
    if (!same) {
      this._resetProgress();
      this._progressCall = {endpoint, id, generation};
    }
    const current = this._progressCall;
    current.audio ||= snapshot.early_audio === true ||
      (this._endpointId === endpoint && this._callId === id && this._callGeneration === generation &&
       this._ws?.remoteAudio === true);
    // SDP alone cannot prove audio arrived. Only an observed alert authorizes ringback.
    const ring = snapshot.ringback === true && !snapshot.audio_connection_held &&
      !current.audio && !current.cancelled && !current.terminal;
    void this._playProgressTone(ring ? "ringback" : null);
  }

  setRingtoneRequest(key, active, enabled, source = "", offer) {
    if (!key) return;
    const shouldRing = !!active && !!enabled;
    if (shouldRing) this._ringtoneRequests.set(key, {source, offer});
    else this._ringtoneRequests.delete(key);
    this._syncRingtone();
  }

  clearRingtoneRequest(key) {
    if (!key) return;
    this._ringtoneRequests.delete(key);
    this._syncRingtone();
  }

  ringtoneBlocked(key) {
    return this._ringtoneRequests.has(key) && this._ringtoneContext?.state !== "running";
  }

  unlockRingtone() {
    this._ensureRingtoneContext()
      ?.resume()
      .catch((err) => console.warn("voip-stack-engine: ringtone unlock failed", err));
  }

  _syncRingtone() {
    const first = this._ringtoneRequests.values().next();
    if (first.done) {
      this._stopRingtone();
    } else if (this._ringtoneRun?.source !== first.value.source || this._ringtoneRun?.offer !== first.value.offer) {
      this._stopRingtone();
      this._startRingtone(first.value.source, first.value.offer);
    }
  }

  _ensureRingtoneContext() {
    if (this._ringtoneContext) return this._ringtoneContext;
    const Ctor = window.AudioContext || window.webkitAudioContext;
    if (!Ctor) return null;
    this._ringtoneContext = new Ctor();
    this._ringtoneContext.addEventListener?.("statechange", () => {
      this.dispatchEvent(new CustomEvent("ringtone-state"));
    });
    return this._ringtoneContext;
  }

  _startRingtone(source = "", offer) {
    if (this._ringtoneRun) return;
    this._stopProgressTone();
    const ctx = this._ensureRingtoneContext();
    if (!ctx) return;
    ctx.resume().catch((err) => console.warn("voip-stack-engine: ringtone resume failed", err));
    const run = this._ringtoneRun = {source, offer};
    const tick = (audio = null) => {
      if (this._ringtoneRun !== run || !this._ringtoneRequests.size) return;
      const playback = playVoipRingtone(ctx, audio);
      if (!playback) return;
      this._ringtonePlaybacks.add(playback);
      void playback.drained.then(
        () => this._ringtonePlaybacks.delete(playback),
        error => {
          this._ringtonePlaybacks.delete(playback);
          console.error("voip-stack-engine: ringtone cleanup failed", error);
        },
      );
    };
    const builtIn = () => {
      if (this._ringtoneRun !== run || this._ringtoneTimer !== null) return;
      run.controller?.abort();
      tick();
      // The audio clock freezes while blocked. Never queue overlapping cycles.
      this._ringtoneTimer = window.setInterval(() => {
        if (ctx.state === "running") tick();
      }, RINGTONE_REPEAT_MS);
    };
    if (!source) {
      builtIn();
      return;
    }
    run.controller = new AbortController();
    const {signal} = run.controller;
    run.timeout = window.setTimeout(builtIn, 1800);
    void resolveRingtone(this._hass, ctx, source, signal).then(audio => {
      if (!signal.aborted) tick(audio);
    }).catch(builtIn).finally(() => window.clearTimeout(run.timeout));
  }

  _stopRingtone() {
    if (this._ringtoneRun?.controller) {
      this._ringtoneRun.controller.abort();
      window.clearTimeout(this._ringtoneRun.timeout);
    }
    this._ringtoneRun = null;
    if (this._ringtoneTimer !== null) {
      window.clearInterval(this._ringtoneTimer);
      this._ringtoneTimer = null;
    }
    const retired = [...this._ringtonePlaybacks];
    this._ringtonePlaybacks.clear();
    if (!retired.length) return this._ringtoneDrain || Promise.resolve();
    const pending = retired.map(playback => playback.stop());
    if (this._ringtoneDrain) pending.push(this._ringtoneDrain);
    const drain = Promise.allSettled(pending).then(results => {
      const errors = results.filter(result => result.status === "rejected").map(result => result.reason);
      if (errors.length) throw new AggregateError(errors, "Ringtone retirement failed");
    });
    const tracked = drain.finally(() => {
      if (this._ringtoneDrain === tracked) this._ringtoneDrain = null;
    });
    this._ringtoneDrain = tracked;
    // Each physical playback reports its cleanup error above. Preserve the
    // rejected drain for joiners without an unobserved fire-and-forget result.
    void tracked.catch(() => {});
    return tracked;
  }

  async _wsUrl(deviceId, callId, endpointId) {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const path = `/api/voip_stack/ws?device_id=${encodeURIComponent(deviceId)}&endpoint_id=${encodeURIComponent(endpointId)}&call_id=${encodeURIComponent(callId)}&client_id=${encodeURIComponent(this._mediaClientId)}`;
    const signed = await this._hass.callWS({ type: "auth/sign_path", path });
    return `${proto}//${window.location.host}${signed.path || path}`;
  }

  async _connect(deviceId, callId = "", endpointId = "", callGeneration = 0) {
    const wantedGeneration = Number.isSafeInteger(callGeneration) && callGeneration > 0 ? callGeneration : 0;
    const wantedCallId = String(callId || "");
    const wantedEndpointId = String(endpointId || "").trim();
    if (!wantedEndpointId || !deviceId) {
      throw new Error("Call media requires a resolved SIP account");
    }
    if (
      this._ws &&
      this._deviceId === deviceId &&
      this._endpointId === wantedEndpointId &&
      this._callId === wantedCallId && this._callGeneration === wantedGeneration &&
      this._ws.readyState === WebSocket.OPEN
    ) return this._lastSessionPayload;
    if (
      this._connectPromise &&
      this._deviceId === deviceId &&
      this._endpointId === wantedEndpointId &&
      this._callId === wantedCallId && this._callGeneration === wantedGeneration &&
      this._ws &&
      this._ws.readyState === WebSocket.CONNECTING
    ) {
      return this._connectPromise;
    }
    const connectGeneration = ++this._connectGeneration;
    const sameLocalMedia = this.hasLocalMedia(wantedCallId, wantedEndpointId) &&
      this._endpointId === wantedEndpointId && this._callId === wantedCallId &&
      this._callGeneration === wantedGeneration;
    const preserveVideo = sameLocalMedia && wantedGeneration > 0 &&
      this._callGeneration === wantedGeneration &&
      this._video?.callId === wantedCallId && this._video?.endpointId === wantedEndpointId;
    await this.close("switch", true, true, preserveVideo);
    if (connectGeneration !== this._connectGeneration) {
      throw new Error("Audio WebSocket superseded before connect");
    }
    this._deviceId = deviceId;
    this._endpointId = wantedEndpointId;
    this._callId = wantedCallId;
    this._callGeneration = wantedGeneration;
    if (!sameLocalMedia) {
      // Restore only the preference for this authorized occurrence before
      // retaining resources can persist the new connection's mute value.
      const hint = this._mediaResumeHints.get(wantedEndpointId);
      this._microphoneMuted = this.documentMediaAuthorized(wantedCallId, wantedEndpointId) &&
        hint?.callId === wantedCallId && hint?.generation === wantedGeneration &&
        hint?.microphoneMuted === true;
    }
    if (this.hasLocalMedia(wantedCallId, wantedEndpointId)) {
      this.retainLocalMedia(wantedCallId, wantedEndpointId, wantedGeneration);
    }
    this._setState("CONNECTING");
    this._lastSessionPayload = null;
    const wsUrl = await this._wsUrl(deviceId, wantedCallId, wantedEndpointId);
    if (
      connectGeneration !== this._connectGeneration ||
      this._deviceId !== deviceId ||
      this._endpointId !== wantedEndpointId ||
      this._callId !== wantedCallId
    ) {
      throw new Error("Audio WebSocket superseded before connect");
    }
    const ws = new BrowserAudioTransport(wsUrl, (stats) => {
      if (this._ws !== ws) return;
      this._stats = { ...this._stats, ...stats };
      this._emit();
    }, () => {
      const call = this._progressCall;
      if (this._ws !== ws || !call || call.endpoint !== wantedEndpointId ||
          call.id !== wantedCallId || call.generation !== wantedGeneration) return;
      call.audio = true;
      this._stopProgressTone();
    });
    this._ws = ws;
    ws.binaryType = "arraybuffer";
    let helloResolve;
    let helloReject;
    let helloSettled = false;
    const settleHello = (method, value) => {
      if (helloSettled) return;
      helloSettled = true;
      method(value);
    };
    const hello = new Promise((resolve, reject) => {
      helloResolve = resolve;
      helloReject = reject;
    });
    // onclose can reject this before OPEN has completed. Observe it now so a
    // losing connect generation never creates an unhandled rejection.
    void hello.catch(() => {});
    ws.onmessage = (event) => {
      if (this._ws !== ws) return;
      if (typeof event.data === "string") {
        try {
          const payload = JSON.parse(event.data);
          if (payload?.error) {
            settleHello(helloReject, new Error(payload.error));
          } else if (payload?.tx_format || payload?.selected_tx_format) {
            if (!helloSettled && payload.media_transport === "websocket" &&
                payload.call_id === wantedCallId && Array.isArray(payload.rtc?.iceServers)) {
              ws.rtcOptions = { iceServers: payload.rtc.iceServers, mode: this._mediaDevices.audioCodec() };
            }
            settleHello(helloResolve, payload);
          }
        } catch (_) {}
      }
      this._handleMessage(event);
    };
    let opened = false;
    const openedPromise = new Promise((resolve, reject) => {
      ws.onopen = () => {
        opened = true;
        if (this._ws === ws) resolve();
        else {
          try { ws.close(); } catch (_) {}
          reject(new Error("Audio WebSocket superseded"));
        }
      };
      ws.onerror = () => {
        const error = new Error("Audio WebSocket failed");
        settleHello(helloReject, error);
        reject(error);
      };
      ws.onclose = () => {
        const error = new Error(
          opened
            ? "Audio WebSocket closed before negotiation"
            : "Audio WebSocket closed before opening",
        );
        settleHello(helloReject, error);
        if (!opened) reject(error);
        if (this._ws !== ws) return;
        this._ws = null;
        if (!this._progressCall?.settled) this._stopProgressTone();
        void this._cleanupAudio("ws_close");
      };
    });
    const connectPromise = (async () => {
      await openedPromise;
      const negotiated = await Promise.race([
        hello,
        new Promise((_, reject) => window.setTimeout(
          () => reject(new Error("Audio WebSocket negotiation timed out")),
          AUDIO_NEGOTIATION_TIMEOUT_MS,
        )),
      ]);
      if (
        connectGeneration !== this._connectGeneration ||
        this._ws !== ws ||
        this._deviceId !== deviceId ||
        this._endpointId !== wantedEndpointId ||
        this._callId !== wantedCallId
      ) {
        throw new Error("Audio WebSocket superseded during negotiation");
      }
      return negotiated;
    })();
    this._connectPromise = connectPromise;
    try {
      return await connectPromise;
    } catch (err) {
      if (this._ws === ws) {
        this._ws = null;
        this._callId = "";
        try { ws.close(); } catch (_) {}
      }
      throw err;
    } finally {
      if (this._connectPromise === connectPromise) this._connectPromise = null;
    }
  }

  _handleMessage(event) {
    if (typeof event.data === "string") {
      try {
        const msg = JSON.parse(event.data);
        if (hasAudioSessionContract(msg)) {
          this._lastSessionPayload = mergeAudioSessionPayload(this._lastSessionPayload, msg);
        }
        if (msg.audio_direction) {
          if (this._audioSession.ready) void this._reconcileAudioMedia(msg);
          else this._audioDirection = normaliseAudioDirection(msg.audio_direction);
        } else if (this._audioSession.ready && hasAudioSessionContract(msg)) {
          void this._reconcileAudioMedia(msg);
        }
        if (msg.error) this.dispatchEvent(new CustomEvent("error", { detail: msg.error }));
      } catch (_) {}
      return;
    }
  }

  async _setupAudio(deviceInfo, negotiated = null, attachKey = "") {
    negotiated = mergeAudioSessionPayload(negotiated, this._lastSessionPayload);
    const microphoneAntiAlias = deviceInfo?.microphone_anti_alias !== false;
    const expectedCallId = this._callId;
    const transport = this._ws;
    if (this._audioSession.prepared?.ready) this._preparedAudioIntent = null;
    for (;;) {
      const agreement = transport.agreement;
      const audioMode = normaliseAudioMode(negotiated?.audio_mode ?? deviceInfo?.audio_mode);
      const audioDirection = normaliseAudioDirection(negotiated?.audio_direction);
      const formats = resolveSessionFormats(negotiated);
      const { capture, playback } = desiredAudioPaths(audioMode, audioDirection);
      try {
        await this._audioSession.setup({ capture, playback, formats, microphoneAntiAlias, transport, agreement }, {
          assertCurrent: () => {
            if (this._ws !== transport || this._callId !== expectedCallId || !this._isSessionAttachCurrent(attachKey)) {
              throw new AudioSetupSupersededError();
            }
          },
          activate: () => {
            this._audioMode = audioMode;
            this._microphoneAntiAlias = microphoneAntiAlias;
            this._audioDirection = audioDirection;
            this._applyAudioDirection(audioDirection);
            const audio = this._audioSession;
            if (audio.mediaStream) {
              const settings = audio.mediaStream.getAudioTracks?.()[0]?.getSettings?.() || {};
              this._mediaDevices.setActive("audioinput", settings.deviceId || "");
            }
            if (audio.audioContext) {
              this._mediaDevices.setActive("audiooutput", String(audio.audioContext.sinkId || ""));
            }
          },
        });
        return;
      } catch (error) {
        if (!error.audioAgreementChanged || transport.agreement === agreement ||
            this._ws !== transport || this._callId !== expectedCallId ||
            !this._isSessionAttachCurrent(attachKey)) throw error;
        negotiated = mergeAudioSessionPayload(negotiated, this._lastSessionPayload);
      }
    }
  }

  async _reconcileAudioMedia(update = {}) {
    if (!this._audioSession.ready || !this._callId) return;
    const negotiated = mergeAudioSessionPayload(this._lastSessionPayload, update);
    if (hasAudioSessionContract(update)) this._lastSessionPayload = negotiated;
    const direction = normaliseAudioDirection(
      negotiated.audio_direction || this._audioDirection,
    );
    const mode = normaliseAudioMode(negotiated.audio_mode ?? this._audioMode);
    const formats = resolveSessionFormats(negotiated);
    const desired = desiredAudioPaths(mode, direction);
    if (
      sameAudioFormat(formats.tx, this._audioSession.txFormat) &&
      sameAudioFormat(formats.rx, this._audioSession.rxFormat) &&
      desired.capture === Boolean(this._audioSession.captureNode) &&
      desired.playback === Boolean(this._audioSession.playbackNode) && mode === this._audioMode
    ) {
      this._applyAudioDirection(direction);
      return;
    }
    try {
      // Preserve the capture preference when a re-INVITE rebuilds the worklet.
      // Falling back to an implicit default here would make one call change
      // behavior after an otherwise unrelated media renegotiation.
      await this._setupAudio(
        {
          audio_mode: mode,
          microphone_anti_alias: this._microphoneAntiAlias,
        },
        { ...negotiated, audio_direction: direction },
      );
    } catch (err) {
      if (err instanceof AudioSetupSupersededError) return;
      console.warn("voip-stack-engine: audio media update failed", err);
      this.dispatchEvent(new CustomEvent("error", {
        detail: `Audio media update failed: ${err?.message || String(err)}`,
      }));
    }
  }

  _canSendAudio() {
    return ["sendrecv", "sendonly"].includes(this._audioDirection);
  }

  _canReceiveAudio() {
    return ["sendrecv", "recvonly"].includes(this._audioDirection);
  }

  _applyAudioDirection(value) {
    const nextDirection = normaliseAudioDirection(value);
    let changed = nextDirection !== this._audioDirection;
    this._audioDirection = nextDirection;
    changed = this._audioSession.applyMicrophoneEnabled() || changed;
    // Engine state listeners reconcile the authoritative call snapshot. An
    // unconditional event here made an unchanged reconciliation call itself
    // synchronously until Chrome exhausted the JavaScript stack, most often
    // while Hangup was cleaning up an active media pipeline.
    if (changed) this._emit();
  }

  _syncRtcAudio() {
    if (!this._ws || !this._audioSession.ready) return;
    const snapshot = this._snapshotStore.endpoint(this._endpointId);
    const enabled = this._state === "ACTIVE" && this._ws.readyState === WebSocket.OPEN &&
      snapshot?.state === "in_call" && snapshot.generation === this._callGeneration &&
      this.documentMediaAuthorized(this._callId, this._endpointId) &&
      this._audioDirection === "sendrecv" && this._audioMode === "full_duplex";
    void this._ws.syncRtc?.(enabled, this._audioSession);
  }

  async _setupAudioOrAbort(deviceId, deviceInfo, reply, attachKey = "", endpointId = "") {
    let connected = false;
    let generation = 0;
    const callId = String(reply?.call_id || "");
    const inspectedMedia = this._mediaIdentity();
    const inspectedResources = this._localMediaResources.get(endpointId);
    const isCurrent = () => this._isSessionAttachCurrent(attachKey);
    const assertCurrent = () => {
      if (!isCurrent()) throw new AudioSetupSupersededError();
    };
    try {
      const beforeAttach = await this._mediaAttachState(callId, endpointId);
      assertCurrent();
      if (!beforeAttach) return false;
      if (attachKey?.operation && !attachKey.operation.acceptsState(beforeAttach)) {
        await attachKey.operation.cancel();
        return false;
      }
      if ((Number.isSafeInteger(reply?.generation) && reply.generation > 0 &&
            beforeAttach.generation !== reply.generation) ||
          (Number.isSafeInteger(reply?.dial_id) && beforeAttach.dial_id !== reply.dial_id)) {
        return false;
      }
      const ownedByOther = this._mediaAttachOwnedByOther(beforeAttach, callId);
      if (ownedByOther || this._mediaAttachNoLongerBelongsHere(beforeAttach, callId)) {
        // Only the browser that originated or answered the call may attach
        // media. A spectator can observe call state but must discard its
        // optimistic local claim before it opens microphone/camera sockets.
        if (this._localMediaResources.get(endpointId) === inspectedResources) {
          this.releaseLocalMedia(callId, endpointId, inspectedResources || null);
        }
        if (this._mediaIdentityCurrent(inspectedMedia) &&
            inspectedMedia.endpointId === endpointId && inspectedMedia.callId === callId &&
            (!(Number(reply?.generation) > 0) || inspectedMedia.generation === reply.generation)) {
          await this.close(ownedByOther ? "media_authorization_revoked" : "backend_session_ended");
        }
        return false;
      }
      if (beforeAttach.can_attach_media !== true ||
          !["self", "available"].includes(beforeAttach.media_owner)) return false;
      generation = Number(beforeAttach?.generation || reply?.generation || 0);
      let negotiated = null;
      for (let attempt = 0; attempt < MEDIA_RECONNECT_ATTEMPTS; attempt++) {
        try {
          assertCurrent();
          negotiated = await this._connect(deviceId, callId, endpointId, generation);
          if (attachKey?.operation) attachKey.connection = { socket: this._ws, generation: this._connectGeneration };
          assertCurrent();
          break;
        } catch (err) {
          const superseded = !isCurrent();
          const retryable =
            !this._pageHiding &&
            !superseded &&
            this.hasLocalMedia(callId, endpointId) &&
            attempt + 1 < MEDIA_RECONNECT_ATTEMPTS;
          if (!retryable) throw err;
          await new Promise((resolve) => window.setTimeout(
            resolve,
            MEDIA_RECONNECT_DELAY_MS * (attempt + 1),
          ));
        }
      }
      connected = true;
      await this._setupAudio(
        deviceInfo,
        { ...(reply || {}), ...(negotiated || {}),
          selected_tx_format: negotiated?.selected_tx_format || negotiated?.tx_format,
          selected_rx_format: negotiated?.selected_rx_format || negotiated?.rx_format },
        attachKey,
      );
      if (!isCurrent()) {
        return false;
      }
      // A re-INVITE may land while getUserMedia or the worklet module is
      // pending. The WebSocket handler records it while the pipeline is not
      // yet publishable; reconcile once after the atomic initial commit.
      await this._reconcileAudioMedia(this._lastSessionPayload || {});
      if (!isCurrent()) return false;
      if (this._audioSession.playbackNode && this._audioSession.audioContext?.state === "running" && this._ws?.readyState === WebSocket.OPEN) {
        this._audioSession.notifyReceiveReady();
      }
      return true;
    } catch (err) {
      // A retired setup cannot terminate the replacement sharing its Call-ID.
      if (err instanceof AudioSetupSupersededError) return false;
      if (!isCurrent()) {
        return false;
      }
      // A failed HTTP/WebSocket ownership claim (for example, a 409 while a
      // newer card takes over) never established a media path and therefore
      // must not terminate the live SIP dialog.  Once the socket opened, a
      // real browser media-format/setup failure is still fatal for this leg.
      if (!connected) {
        const afterFailure = await this._mediaAttachState(callId, endpointId);
        if (!isCurrent()) return false;
        if (this._mediaAttachOwnedByOther(afterFailure, callId)) {
          // The ownership race happened between preflight and WebSocket
          // admission. `_connect()` already discarded its losing socket.
          this.releaseLocalMedia(callId, endpointId);
          return false;
        }
        const expectedTerminalRace =
          this._mediaAttachNoLongerBelongsHere(afterFailure, callId);
        this.releaseLocalMedia(callId, endpointId);
        const cleanup = this.close("media_attach_conflict");
        const cleanupGeneration = this._connectGeneration;
        await cleanup;
        if (this._connectGeneration !== cleanupGeneration || this._sessionAttachKey) return false;
        if (expectedTerminalRace) return false;
        console.error("voip-stack-engine: audio setup failed", err);
        this.dispatchEvent(new CustomEvent("error", {
          detail: "Call media is active in another tab or could not be attached.",
        }));
        return false;
      }
      console.error("voip-stack-engine: audio setup failed", err);
      this.dispatchEvent(new CustomEvent("error", { detail: err?.message || String(err) }));
      if (attachKey?.operation && !attachKey.operation.committed) {
        // A prepared route still belongs to the backend handoff. Detach this
        // candidate so it can roll back; do not hang up the retained SIP call.
        await attachKey.operation.cancel();
        return false;
      }
      if (
        !!deviceId &&
        !!endpointId &&
        this._deviceId === deviceId &&
        this._endpointId === endpointId &&
        this._callId === callId &&
        this._hass
      ) {
        const failedSocket = this._ws;
        const failedConnection = this._connectGeneration;
        const failedDocument = this._mediaClientId;
        const ownsFailedConnection = () => isCurrent() &&
          this._ws === failedSocket && this._connectGeneration === failedConnection &&
          this._mediaClientId === failedDocument && this._deviceId === deviceId &&
          this._endpointId === endpointId && this._callId === callId &&
          this._callGeneration === generation;
        await this._phoneCommands.terminateDocument("hangup", {
          call_id: callId,
          device_id: deviceId,
          endpoint_id: endpointId,
          reason: "media_incompatible",
          ...(Number.isSafeInteger(generation) && generation > 0 ? {expected_generation: generation} : {}),
        }, {isCurrent: ownsFailedConnection, releaseMedia: false}).catch(() => {});
        if (!ownsFailedConnection()) return false;
      }
      const cleanup = this.close("audio_setup_failed");
      const cleanupGeneration = this._connectGeneration;
      await cleanup;
      if (this._connectGeneration !== cleanupGeneration || this._sessionAttachKey) return false;
      this._setState("ERROR");
      return false;
    }
  }

  _preparePendingCallMedia(endpointId, deviceId, mediaInfo, context) {
    const intent = this._mediaIntent;
    if (!intent || intent.endpointId !== endpointId) return null;
    const baseline = this._snapshotStore.endpoint(endpointId);
    const connection = this._busConnection;
    const clientId = this._mediaClientId;
    const scopes = [...this._accountScopeSubscriptions.values()].filter(record =>
      !record.invalid && record.resolvedEndpointId === endpointId);
    const existingScope = scopes.find(record => record.selector.endpoint_id === endpointId) ||
      scopes.find(record => record.selector.device_id === deviceId) ||
      scopes.find(record => !record.selector.endpoint_id && !record.selector.device_id);
    const selector = existingScope?.selector || { endpoint_id: endpointId };
    let observedScope = null, observedGeneration = 0;
    const operation = { intent, epoch: this._snapshotStore.epoch, sent: false, stopped: false, task: null,
      snapshot: null, candidate: null, attachKey: null, claimed: false, cancelRequested: false, committed: false };
    this._pendingCallMedia = operation;
    const current = () => {
      const latest = this._snapshotStore.endpoint(endpointId);
      return !operation.stopped && !this._pageHiding &&
      this._pendingCallMedia === operation && this._mediaIntent === intent &&
      this._busConnection === connection && this._mediaClientId === clientId &&
      (!observedScope || (!observedScope.invalid &&
        this._accountScopeSubscriptions.get(observedScope.key) === observedScope &&
        (observedScope.generation || 0) === observedGeneration &&
        (!observedScope.resolvedEndpointId || observedScope.resolvedEndpointId === endpointId))) &&
      context.shouldAbort?.() !== true &&
      latest?.kind !== "closed" && (!operation.snapshot || !latest ||
        (latest.call_id === operation.snapshot.call_id && latest.generation === operation.snapshot.generation &&
          latest.dial_id === operation.snapshot.dial_id && latest.can_attach_media !== false && hasAttachableCallMedia(latest)));
    };
    const prepared = (state) => state?.endpoint_id === endpointId && state.call_id &&
      Number.isSafeInteger(state.generation) && state.generation > 0 &&
      (!context.call_id || (state.call_id === context.call_id && state.generation === context.generation &&
        (!Number.isSafeInteger(context.dial_id) || state.dial_id === context.dial_id))) &&
      state.media_prepared === true &&
      state.can_attach_media === true && state.can_control !== false &&
      hasAttachableCallMedia(state);
    const sameContract = (state, expected) => state?.endpoint_id === endpointId &&
      state.call_id === expected.call_id && state.generation === expected.generation &&
      state.dial_id === expected.dial_id &&
      state.can_attach_media === true && state.can_control !== false &&
      ["self", "available"].includes(state.media_owner) && hasAttachableCallMedia(state);
    operation.isCurrent = current;
    operation.acceptsState = state => current() && operation.snapshot &&
      sameContract(state, operation.snapshot);
    let releaseSubscription = null;
    const unsubscribe = () => {
      const release = releaseSubscription;
      releaseSubscription = null;
      release?.();
    };
    let queued = null, lastAttempt = "";
    let notifyCancelled;
    const cancelled = new Promise(resolve => { notifyCancelled = resolve; });
    operation.hasSuccessor = () => Boolean(
      (this._mediaIntent && this._mediaIntent !== intent) ||
      (this._pendingCallMedia && this._pendingCallMedia !== operation) ||
      (operation.attachKey && this._sessionAttachKey && this._sessionAttachKey !== operation.attachKey) ||
      (operation.attachKey?.connection && this._ws && this._ws !== operation.attachKey.connection.socket));
    operation.cancel = (requested = false) => {
      operation.cancelRequested ||= requested;
      operation.stopped = true;
      this._retireMediaAttempt(operation.snapshot || operation.candidate, operation.epoch);
      notifyCancelled();
      unsubscribe();
      const key = operation.attachKey;
      // The completed attach clears _sessionAttachKey. Its socket and connect
      // generation still identify this attempt, including a reused Call-ID.
      const ownsAttempt = key && (this._sessionAttachKey === key ||
        (!this._sessionAttachKey && key.connection?.socket === this._ws &&
          key.connection?.generation === this._connectGeneration));
      if (operation.claimed && this._mediaIntent === intent && !operation.hasSuccessor()) {
        this.releaseLocalMedia(operation.snapshot.call_id, endpointId);
      }
      if (ownsAttempt) {
        return this.close("pending_call_cancelled");
      }
      return Promise.resolve();
    };
    const observe = (state, delivery = null) => {
      if (state?.endpoint_id !== endpointId) return;
      const receipt = delivery?.receipt || this._snapshotStore.receipt(endpointId);
      // The current candidate is still validating this query. Delivering its
      // facts to views must not enqueue them as a second prepared offer.
      if (this._mediaInspectionReceipts.has(receipt)) return;
      if (state.kind === "closed") { void operation.cancel(); return; }
      if ((operation.task || operation.snapshot) && (!current() ||
          (state.call_id === operation.candidate?.call_id && state.generation === operation.candidate?.generation &&
            TERMINAL_ACCOUNT_STATES.has(String(state.state || "").toLowerCase())))) {
        void operation.cancel();
        return;
      }
      if (!operation.sent || !current() || operation.snapshot || !prepared(state)) return;
      // Generations identify a session, not a parking cycle. Within the same
      // generation the published call sequence/revision must advance instead.
      if (baseline?.call_id === state.call_id &&
          (state.generation < Number(baseline.generation || 0) ||
           (state.generation === baseline.generation &&
            Number(state.sequence || 0) <= Number(baseline.sequence || 0) &&
            Number(state.revision || 0) <= Number(baseline.revision || 0)))) return;
      const identity = JSON.stringify([state.call_id, state.generation, state.sequence, state.revision]);
      if (identity === lastAttempt) return;
      if (operation.task) { queued = {state, receipt}; return; }
      lastAttempt = identity;
      operation.candidate = state;
      const task = (async () => {
        const authorized = await this._mediaAttachState(state.call_id, endpointId);
        const latest = this._snapshotStore.endpoint(endpointId);
        if (!operation.sent || !current() || !sameContract(authorized, state) ||
            (latest && (latest.call_id !== state.call_id || latest.generation !== state.generation ||
              latest.can_attach_media === false || !hasAttachableCallMedia(latest))) ||
            Number(authorized.sequence || 0) < Number(state.sequence || 0) ||
            Number(authorized.revision || 0) < Number(state.revision || 0)) return;
        operation.snapshot = authorized;
        operation.claimed = !this.hasLocalMedia(authorized.call_id, endpointId);
        this.retainLocalMedia(authorized.call_id, endpointId);
        const attaching = this.resumeSession(mediaInfo, deviceId, authorized, operation);
        await attaching;
        if (!current()) await operation.cancel();
      })().catch(async (error) => {
        await operation.cancel();
        if (!(error instanceof AudioSetupSupersededError)) {
          this.dispatchEvent(new CustomEvent("error", { detail: error?.message || String(error) }));
        }
      }).finally(() => {
        if (operation.task === task) operation.task = null;
        const next = queued;
        queued = null;
        if (next) observe(next.state, {receipt: next.receipt});
      });
      operation.task = task;
    };
    // subscribeAccountState replays cached state synchronously. Arm only at
    // the call_service invocation, so cached media never initiates this attach.
    releaseSubscription = this.subscribeAccountState(observe, selector);
    observedScope = this._accountScopeSubscriptions.get(accountScopeKey(selector));
    observedGeneration = observedScope?.generation || 0;
    if (operation.stopped) unsubscribe();
    operation.wait = async () => {
      while (operation.task && current()) await Promise.race([operation.task, cancelled]);
    };
    operation.finish = async (keepMedia) => {
      if (!keepMedia) await operation.cancel();
      operation.stopped = true;
      unsubscribe();
      if (this._pendingCallMedia === operation) this._pendingCallMedia = null;
    };
    return operation;
  }

  startAccountCall(target, browserInfo, context = {}) {
    return this._phoneCommands.startPrepared(target, browserInfo, context);
  }

  cameraSendPreference() { return this._mediaDevices.cameraSendEnabled(); }

  setCameraSendPreference(enabled) { this._mediaDevices.setCameraSendEnabled(enabled); }

  get mediaClientId() {
    return this._mediaClientId;
  }

  newDocumentRequestId() {
    const sequence = this._documentRequestSequence + 1;
    if (!Number.isSafeInteger(sequence)) throw new Error("The document request sequence is exhausted.");
    this._documentRequestSequence = sequence;
    try {
      sessionStorage.setItem(DOCUMENT_REQUEST_SEQUENCE_KEY, JSON.stringify({
        document_id: this._mediaClientId, sequence,
      }));
    } catch (_) {}
    const nonce = globalThis.crypto?.randomUUID?.() ||
      `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
    return `${sequence}:${nonce}`;
  }

  canSendDtmf(scope = {}) {
    const endpointId = String(scope?.endpoint_id || "").trim();
    const callId = String(scope?.call_id || "");
    const generation = scope?.generation;
    if (!endpointId || !callId || !Number.isSafeInteger(generation) || generation <= 0) return false;
    const snapshot = this._snapshotStore.endpoint(endpointId);
    return Boolean(snapshot?.can_control === true &&
      snapshot.generation === generation &&
      this.documentMediaAuthorized(callId, endpointId) &&
      this._endpointId === endpointId && this._callId === callId &&
      this._callGeneration === generation && this._ws?.readyState === WebSocket.OPEN);
  }

  sendDtmf(digit, scope, durationMs = 160) {
    const value = String(digit || "").trim().toUpperCase();
    if (!/^[0-9*#A-D]$/.test(value)) return false;
    const message = JSON.stringify({
      type: "dtmf",
      digit: value,
      duration_ms: Math.max(40, Math.min(5000, Number(durationMs) || 160)),
    });
    const socket = this._ws;
    if (!this.canSendDtmf(scope) || this._ws !== socket) return false;
    socket.send(message);
    return true;
  }

  _isSessionAttachCurrent(attachKey) {
    return !attachKey || (this._sessionAttachKey === attachKey &&
      (!attachKey.operation || attachKey.operation.isCurrent()));
  }

  async resumeSession(deviceInfo, sessionDeviceId, statePayload, operation = null) {
    if (this._pageHiding) return;
    if (!hasAttachableCallMedia(statePayload)) return;
    const deviceId = sessionDeviceId || statePayload?.session_device_id || statePayload?.device_id || this._deviceId;
    const endpointId = String(statePayload?.endpoint_id || deviceInfo?.endpoint_id || "").trim();
    if (!deviceId || !endpointId) return;
    // Endpoint + Call-ID identify the logical browser media leg. The device
    // metadata can legitimately settle from a fallback ID to the registered
    // HA device after answer; treating that metadata update as a new attach
    // tears down a healthy RTP/WebSocket pipeline and loses the first video
    // keyframe.
    const callKey = `${endpointId}|${statePayload?.call_id || ""}|${Number(statePayload?.generation || 0)}`;
    if (this._sessionAttachPromise && this._sessionAttachKey?.callKey === callKey &&
        this._isSessionAttachCurrent(this._sessionAttachKey) &&
        (!operation || this._sessionAttachKey.operation === operation)) {
      return this._sessionAttachPromise;
    }
    // The logical leg may reconnect after close with the same Call-ID. Its
    // new attempt must not share identity with a retired async continuation.
    const attachKey = { callKey, operation };
    this._sessionAttachKey = attachKey;
    if (operation) operation.attachKey = attachKey;
    // Defer the actual attach until after `_sessionAttachPromise` has been
    // installed below. `_connect()` synchronously emits an intermediate
    // engine state while tearing down an older pipeline; a card listener may
    // re-enter `resumeSession()` from that event. Starting this async body
    // immediately left a small window where the re-entrant call could not see
    // the in-flight promise and superseded the very same audio setup.
    const attachPromise = Promise.resolve().then(() => {
      if (!this._isSessionAttachCurrent(attachKey)) return;
      return this._resumeSessionLocked(deviceInfo, deviceId, { ...statePayload, endpoint_id: endpointId }, attachKey);
    });
    const trackedPromise = attachPromise.finally(() => {
      if (this._sessionAttachPromise !== trackedPromise) return;
      this._sessionAttachPromise = null;
      if (this._sessionAttachKey === attachKey) this._sessionAttachKey = "";
    });
    this._sessionAttachPromise = trackedPromise;
    return this._sessionAttachPromise;
  }

  async reconcileSession(statePayload) {
    const callId = String(statePayload?.call_id || "");
    if (
      !hasAttachableCallMedia(statePayload) ||
      !callId ||
      this._callId !== callId
    ) return;
    if (statePayload.audio_direction && !this._audioSession.ready) {
      // Account snapshots may lag the replaced consultation. Once attached,
      // this audio WebSocket owns both PCM formats and media direction;
      // its media_update messages also carry hold and resume changes.
      this._audioDirection = normaliseAudioDirection(statePayload.audio_direction);
    }
    await this._ensureVideo(statePayload);
  }

  async _resumeSessionLocked(deviceInfo, deviceId, statePayload, attachKey) {
    await this._waitForMediaCleanup();
    if (!this._isSessionAttachCurrent(attachKey)) return;
    const callId = String(statePayload?.call_id || "");
    const endpointId = String(statePayload?.endpoint_id || deviceInfo?.endpoint_id || "").trim();
    if (!deviceId || !endpointId) return;
    if (
      this._ws &&
      this._endpointId === endpointId &&
      this._callId === callId && this._callGeneration === Number(statePayload?.generation || 0) &&
      this._ws.readyState === WebSocket.OPEN &&
      this._audioSession.ready
    ) {
      if (attachKey?.operation) attachKey.connection = { socket: this._ws, generation: this._connectGeneration };
    } else {
      this._resetStats();
      if (!await this._setupAudioOrAbort(
        deviceId,
        { ...(deviceInfo || {}), device_id: deviceId },
        statePayload,
        attachKey,
        endpointId,
      )) return;
    }
    if (!this._isSessionAttachCurrent(attachKey)) return;
    const media = this._mediaIdentity();
    this._setState("ACTIVE");
    this._syncRtcAudio();
    // An accepted video update can join this same in-flight audio attach.
    // Once READY, reconcile its current occurrence; the initial payload may
    // predate the video commitment. Optional video never delays audio.
    const latest = this._snapshotStore.endpoint(endpointId);
    if (this._isSessionAttachCurrent(attachKey) && this._mediaIdentityCurrent(media) &&
        media.endpointId === endpointId && media.callId === callId &&
        Number(latest?.generation || 0) === media.generation &&
        this.documentMediaAuthorized(callId, endpointId)) {
      void this._ensureVideo(latest);
    }
  }

  async _ensureVideo(statePayload) {
    const wantedCallId = String(statePayload?.call_id || "");
    const wantedEndpoint = String(
      statePayload?.endpoint_id || this._endpointId || "",
    ).trim();
    if (!wantedCallId || !wantedEndpoint) return;
    const wantedVideoKey = `${wantedEndpoint}|${wantedCallId}`;
    if (
      this._videoHangupSuspendedKey &&
      this._videoHangupSuspendedKey !== wantedVideoKey
    ) {
      this._videoHangupSuspendedKey = "";
    }
    if (
      wantedCallId &&
      this._videoHangupSuspendedKey === wantedVideoKey
    ) {
      if (
        this._video &&
        (this._video.active || this._video.callId === wantedCallId)
      ) await this._video.close();
      return;
    }
    if (!statePayload?.video_active) {
      if (wantedCallId && this._callId !== wantedCallId) return;
      this._videoAttachGeneration++;
      this._videoAttachPromise = null;
      this._videoAttachCallId = "";
      this._videoHangupSuspendedKey = "";
      if (
        this._video &&
        (this._video.active || this._video.callId) &&
        (!wantedCallId || !this._video.callId || this._video.callId === wantedCallId)
      ) await this._video.close();
      return;
    }

    if (!wantedCallId || this._callId !== wantedCallId) return;
    const intentGeneration = this._videoAttachGeneration;

    const video = await this._loadVideo();
    if (
      intentGeneration !== this._videoAttachGeneration ||
      !wantedCallId ||
      this._callId !== wantedCallId
    ) return;

    if (video.active && video.callId === wantedCallId) {
      // The existing media socket publishes committed camera choices. A phone
      // preference snapshot cannot override this call's authenticated contract.
      return;
    }
    if (this._videoAttachPromise && this._videoAttachCallId === wantedCallId) {
      await this._videoAttachPromise;
      return;
    }

    const generation = ++this._videoAttachGeneration;
    this._videoAttachCallId = wantedCallId;
    const attach = (async () => {
      try {
        await video.start(statePayload);
        // Video retires its captured startup resources. Once this attach is
        // superseded, the permanent Video object may already host another
        // participation with the same Call-ID; the old waiter cannot close it.
        if (generation !== this._videoAttachGeneration) return;
        if (
          !wantedCallId ||
          this._callId !== wantedCallId
        ) {
          if (video.callId === wantedCallId) await video.close();
        }
      } catch (err) {
        if (generation !== this._videoAttachGeneration) return;
        const afterFailure = await this._mediaAttachState(
          wantedCallId,
          wantedEndpoint,
        );
        if (
          generation !== this._videoAttachGeneration ||
          this._mediaAttachNoLongerBelongsHere(afterFailure, wantedCallId)
        ) return;
        console.warn("voip-stack-engine: optional SIP video setup failed", err);
        this.dispatchEvent(new CustomEvent("video-error", { detail: err?.message || String(err) }));
      }
    })();
    this._videoAttachPromise = attach;
    try {
      await attach;
    } finally {
      if (this._videoAttachPromise === attach) {
        this._videoAttachPromise = null;
        this._videoAttachCallId = "";
      }
    }
  }

  _resetStats() {
    this._stats = { sent: 0, received: 0, tx_dropped: 0, buffered_frames: 0, frames_drop: 0, underruns: 0 };
  }

  async close(_reason = "", preserveAttach = false, preserveConnect = false, preserveVideo = false) {
    if (!preserveConnect && !this._progressCall?.settled) this._stopProgressTone();
    const previousCleanup = this._mediaCleanupPromise;
    let finishCleanup;
    const currentCleanup = new Promise((resolve) => { finishCleanup = resolve; });
    this._mediaCleanupPromise = currentCleanup;
    try {
      if (!preserveConnect) {
        this._connectGeneration++;
        if (_reason !== "pagehide" || !this.hasLocalMedia(this._callId, this._endpointId)) {
          this._microphoneMuted = false;
          this._persistMediaResumeHints();
        }
      }
      if (!preserveVideo) {
        this._videoAttachGeneration++;
        this._videoAttachPromise = null;
        this._videoAttachCallId = "";
        this._videoHangupSuspendedKey = "";
      }
      if (!preserveAttach) this._sessionAttachKey = "";
      const ws = this._ws;
      this._ws = null;
      let transportCleanup = Promise.resolve();
      if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
        try { transportCleanup = ws.close(); } catch (_) {}
      }
      if (!preserveVideo) {
        this._callId = "";
        this._callGeneration = 0;
      }
      // New sessions wait on the page-level cleanup gate and cannot overlap
      // camera/encoder/AudioContext destruction from the previous call.
      const preparedCleanup = preserveConnect ? Promise.resolve() : this._discardPreparedAudio();
      const audioCleanup = this._cleanupAudio("close");
      const videoCleanup = !preserveVideo && this._video ? this._video.close() : Promise.resolve();
      await settleWithin(Promise.allSettled([
        previousCleanup || Promise.resolve(),
        transportCleanup,
        audioCleanup,
        preparedCleanup,
        videoCleanup,
      ]));
    } finally {
      finishCleanup();
      if (this._mediaCleanupPromise === currentCleanup) this._mediaCleanupPromise = null;
    }
  }

  async _waitForMediaCleanup() {
    const cleanup = this._mediaCleanupPromise;
    if (cleanup) await cleanup.catch(() => {});
  }

  async _cleanupAudio(_reason) {
    const resources = this._audioSession.detach();
    this._mediaDevices.setActive("audioinput", "");
    this._mediaDevices.setActive("audiooutput", "");
    this._forceIdle();
    await this._audioSession.dispose(resources);
  }
}

export const voipStackEngine = globalThis.__voipStackEngine ||
  (globalThis.__voipStackEngine = new VoipStackEngine());
