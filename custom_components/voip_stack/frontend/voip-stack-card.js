// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/**
 * VoIP Stack Card
 *
 * ESP cards mirror the ESPHome phone entities and send only button/contact
 * commands. SIP account cards mirror backend-pushed SIP session state and own
 * the browser/app audio websocket for that HA call.
 *
 * Public SIP states -> Card UI:
 * - Idle       -> Show destination + Call button
 * - Calling    -> Show "Calling [dest]..." + Hangup
 * - Ringing    -> Show "Incoming [caller]" + Answer/Decline
 * - In Call  -> Show "In Call [peer]" + Hangup
 */

const VOIP_STACK_MODULE_VERSION = (() => {
  try {
    const raw = new URL(import.meta.url).searchParams.get("v") || "";
    return raw || "dev";
  } catch (_) {
    return "dev";
  }
})();
const VOIP_STACK_CARD_VERSION = VOIP_STACK_MODULE_VERSION.replace(/-\d+$/, "") || "dev";
// Start independent dependencies together, but define the card only when all
// required modules, including the phonebook custom element, are ready.
const [
  { VoipEntityIds },
  { voipStackLanguage, voipStackTranslate },
  { voipStackEngine },
  {
    LEGACY_ACCOUNT_DEVICE_MODEL,
    phonePreferences,
    parkedCalls,
    stillParked,
    audioModeLabel,
    isPagingAutoAnswer,
    isEstablishedCallState,
    hasAttachableCallMedia,
    phoneCallPresentation,
    hasIncomingVideoOffer,
    browserOutgoingVideoIntent,
    formatListFromMetadata,
    formatCallDuration,
    formatDurationSeconds,
    formatCallError,
    formatEndReason,
    formatVideoFailureReason,
    normaliseAudioMode,
    normaliseCardConfig,
    supportsHaClient,
    normaliseTransport,
    mirroredEndpointPeerLabel,
    reasonKey,
    targetFromRosterEntry,
    publicDialTarget,
    publicDisplayName,
    terminalPeerLabel,
  },
  { buildMainCardSkeleton, buildUnconfiguredCardSkeleton, buildMailboxList, buildMailboxReader, renderMailboxIndicator },
  { AccountDirectory, openPhonebook, stillListed, dialableExtension, renderQuickContacts },
] = await Promise.all([
  import(`./voip-stack-entity-ids.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
  import(`./voip-stack-i18n.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
  import(`./voip-stack-engine.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
  import(`./voip-stack-card-model.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
  import(`./voip-stack-card-view.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
  import(`./voip-phonebook-card.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
]);

// Lazy gate for verbose logs. Errors and warnings always emit.
// Enable in the browser console with localStorage.voip_debug = "1".
const _ic_dbg = (() => {
  try { return localStorage.getItem("voip_debug") === "1"; }
  catch (_) { return false; }
})();
const _voip_log = {
  error: console.error.bind(console),
  warn: console.warn.bind(console),
  info: _ic_dbg ? console.info.bind(console) : () => {},
  debug: _ic_dbg ? console.debug.bind(console) : () => {},
};

class VoipStackCard extends HTMLElement {
  constructor() {
    super();
    this._sharedEntityIds = new VoipEntityIds();
    this.attachShadow({ mode: "open" });

    // UI transition states only
    this._starting = false;
    this._stopping = false;
    this._callOperationId = 0;
    this._accountSnapshot = null;
    this._mailboxOpen = false;
    this._mailboxMessages = [];
    this._mailboxDetail = null;
    this._mailboxBusy = false;
    this._mailboxPlaybackScope = null;
    this._mailboxOperation = null;
    this._mailboxOffset = 0;
    this._mailboxTotal = 0;
    this._mailboxRequest = 0;
    this._activeSessionDeviceId = null;
    this._accountDnd = false;
    this._accountExtension = "";
    this._accountGroups = { ring_group: "", conference_group: "", conference_ring: false };
    this._accountDestination = "";
    this._legacyAccountTargetId = "";
    this._accountKeypadOpen = false;
    this._accountManualTarget = "";
    this._mirrorKeypadOpen = false;
    this._mirrorManualTarget = "";
    this._lastKnownMirrorDestination = "";
    this._mirroredConnectedPeer = "";
    this._accountStateLoaded = false;
    this._accountStateLoading = false;
    this._accountStateEpoch = 0;
    this._lifecycleGeneration = 0;

    this._cleanupTask = null;
    this._audioAttachTask = null;
    this._nativeCameraCard = null;
    this._nativeCameraEntityId = "";
    this._nativeCameraMountTask = null;
    this._nativeCameraMountGeneration = 0;

    // Device info
    this._activeDeviceInfo = null;
    this._resolvedDeviceId = null;
    this._deviceBindingsLoading = false;
    this._deviceBindingsRetryTimer = null;
    this._availableDevices = [];
    this._availableDevicesLoading = false;
    this._availableDevicesRetryTimer = null;
    this._rosterEntries = [];
    this._accountDirectory = new AccountDirectory(() => this._render());
    this._rosterSourceKey = null;
    this._accountTargetOptionsKey = null;

    // Entity IDs (discovered once)
    this._voipStateEntityId = null;
    this._transportEntityId = null;
    this._callerEntityId = null;
    this._destinationEntityId = null;
    this._lastReasonEntityId = null;
    this._previousButtonEntityId = null;
    this._nextButtonEntityId = null;
    this._callButtonEntityId = null;
    this._declineButtonEntityId = null;
    this._autoAnswerSwitchEntityId = null;
    this._videoSendSwitchEntityId = null;
    this._dndSwitchEntityId = null;
    this._extensionTextEntityId = null;
    this._startCallService = "";

    // Persistent error message (survives _render() DOM rebuild)
    this._errorMsg = "";

    // Auto-answer
    this._autoAnswer = false;
    this._autoAnswering = false;  // Prevents re-entry during auto-answer
    this._autoAnswerCallId = "";
    this._autoAnswerPermissionPending = false;
    this._autoAnswerPermissionGeneration = 0;
    this._ringtoneEnabled = false;
    this._ringtoneMedia = "";
    this._provisionalPreferences = new Map();
    this._micAntiAliasEnabled = true;
    this._settingsOpen = false;
    this._videoCameraPending = null;
    this._mediaDeviceState = voipStackEngine.mediaDeviceState || {
      devices: { audioinput: [], audiooutput: [], videoinput: [] },
      selected: {},
      active: {},
      supports_output_selection: false,
    };
    this._mediaDeviceBusy = false;
    this._mediaDeviceStatus = "";
    this._ringtoneRequestKey = `voip-stack-card-${Math.random().toString(36).slice(2)}`;
    this._deepLinkAnswerConsumed = false;
    this._deepLinkAnswerCallKey = "";
    this._answerLinkListener = () => this.consumePhoneAnswerLink();

    // ESP mirror cards keep a short local display copy of the ESP terminal
    // reason text sensor. SIP account cards render terminal data directly
    // from the backend snapshot pushed on the event bus.
    this._lastEndInfo = null;          // {peer, reason, until_ms} | null
    this._lastAccountTerminalKey = "";
    this._lastEndClearTimer = null;
    this._videoDurationTimer = null;
    this._unsubCallEvents = null;
    this._unsubAccountState = null;
    this._unsubDestinationStates = null;

    // Static skeleton: built once per mode, then mutated via textContent/
    // hidden/className. Eliminates innerHTML interpolation of untrusted
    // strings (peer, destination, caller, decline reason).
    this._els = null;
    this._skeletonMode = null;  // 'main' | 'unconfigured' | null
    this._engineListener = () => {
      if (this._isAccountController()) {
        const snapshot = this._accountSnapshot || {};
        this._ensureBrowserAudioPath(snapshot);
        // A newly focused view follows the document's existing media session.
        // Automatic answer is triggered by the shared document command owner.
      }
      this._render();
    };
    this._engineErrorListener = (event) => {
      if (!this._isSipAccountMode() || !this._isAccountController()) return;
      const endpointId = this._getAccountEndpointId();
      if (voipStackEngine.endpointId && voipStackEngine.endpointId !== endpointId) return;
      const detail = event?.detail;
      this._showError(
        typeof detail === "string"
          ? detail
          : detail?.message || String(detail || "Phone media error"),
      );
      this._render();
    };
    this._mediaDevicesListener = (event) => {
      this._mediaDeviceState = event?.detail || voipStackEngine.mediaDeviceState;
      this._render();
    };
    this._audioLevelListener = (event) => {
      const detail = event?.detail || {};
      if (
        !this._isSipAccountMode() ||
        detail.endpoint_id !== this._getAccountEndpointId() ||
        detail.call_id !== this._sessionCallId()
      ) return;
      this._applyHangupAudioLevel(detail.level);
    };
    this._ringtoneStateListener = () => {
      if (this.wantsRingtoneGesture()) this._renderCardError();
    };
    this._browserPreferencesListener = event => {
      if (!event.detail || ![this._phonePreferenceStorageId(), this._getConfigDeviceId(),
          this._getAccountEndpointId()].includes(event.detail)) return;
      this._readBrowserPreferences();
      this._syncRingtoneRequest(this._getEspState());
      this._render();
    };
    this._resizeObserver = new ResizeObserver(() => this._measureLayout());
  }

  _t(text) {
    return voipStackTranslate(this._hass, text);
  }

  connectedCallback() {
    this._lifecycleGeneration++;
    voipStackEngine.registerAccountView(this);
    window.addEventListener("location-changed", this._answerLinkListener);
    window.addEventListener("pageshow", this._answerLinkListener);
    voipStackEngine.addEventListener("state", this._engineListener);
    voipStackEngine.addEventListener("error", this._engineErrorListener);
    voipStackEngine.addEventListener("video-error", this._engineErrorListener);
    voipStackEngine.addEventListener("media-devices", this._mediaDevicesListener);
    voipStackEngine.addEventListener("audio-level", this._audioLevelListener);
    voipStackEngine.addEventListener("ringtone-state", this._ringtoneStateListener);
    voipStackEngine.addEventListener("phone-preferences", this._browserPreferencesListener);
    void voipStackEngine.refreshMediaDevices?.();
    this._observeLayout();
    if (this._hass) {
      this._subscribeBusEvents();
    }
    this._render();
  }

  _forgetMailboxContent() {
    this._mailboxRequest++;
    this._mailboxOperation = null;
    this._mailboxBusy = false;
    this._mailboxOpen = false;
    this._mailboxMessages = [];
    this._mailboxDetail = null;
    this._mailboxOffset = this._mailboxTotal = 0;
    this._renderMailbox();
  }

  disconnectedCallback() {
    this._closeRemote();
    this._closePhonebook();
    this._accountDirectory.reset();
    this._dashboardDirectory = null;
    if (this._directoryScope) this._render();
    this._lifecycleGeneration++;
    this._forgetMailboxContent();
    this._ringtoneBrowse = null;
    this._missedWhileBusy = null;
    voipStackEngine.unregisterAccountView(this);
    this._videoCameraPending = null;
    window.removeEventListener("location-changed", this._answerLinkListener);
    window.removeEventListener("pageshow", this._answerLinkListener);
    this._resizeObserver.disconnect();
    this._unsubDestinationStates?.();
    this._unsubDestinationStates = null;
    if (this._unsubCallEvents) {
      this._unsubCallEvents();
      this._unsubCallEvents = null;
    }
    if (this._unsubAccountState) {
      this._unsubAccountState();
      this._unsubAccountState = null;
    }
    if (this._lastEndClearTimer) {
      clearTimeout(this._lastEndClearTimer);
      this._lastEndClearTimer = null;
    }
    if (this._videoDurationTimer) {
      clearInterval(this._videoDurationTimer);
      this._videoDurationTimer = null;
    }
    if (this._availableDevicesRetryTimer) {
      clearTimeout(this._availableDevicesRetryTimer);
      this._availableDevicesRetryTimer = null;
    }
    if (this._deviceBindingsRetryTimer) {
      clearTimeout(this._deviceBindingsRetryTimer);
      this._deviceBindingsRetryTimer = null;
    }
    if (this._devicesRetryTimer) {
      clearTimeout(this._devicesRetryTimer);
      this._devicesRetryTimer = null;
    }
    voipStackEngine.removeEventListener("state", this._engineListener);
    voipStackEngine.removeEventListener("error", this._engineErrorListener);
    voipStackEngine.removeEventListener("video-error", this._engineErrorListener);
    voipStackEngine.removeEventListener("media-devices", this._mediaDevicesListener);
    voipStackEngine.removeEventListener("audio-level", this._audioLevelListener);
    voipStackEngine.removeEventListener("ringtone-state", this._ringtoneStateListener);
    voipStackEngine.removeEventListener("phone-preferences", this._browserPreferencesListener);
    voipStackEngine.clearRingtoneRequest(this._ringtoneRequestKey);
    voipStackEngine.releaseVideoCanvas(this);
    voipStackEngine.releaseAccountController(this, this._accountRuntimeKey());
    this._clearNativeCameraCard();
  }

  async _subscribeBusEvents() {
    if (!this._isPhonebookMode() && !this._unsubDestinationStates) {
      this._unsubDestinationStates = voipStackEngine.subscribePhoneStates(() => {
        if (this.isConnected) this._render();
      });
    }
    if (this._isSipAccountMode()) {
      if (!this._unsubAccountState) {
        this._unsubAccountState = voipStackEngine.subscribeAccountState(
          (state, context) => this._onAccountState(state, context),
          this._accountSelector(),
        );
      }
    }
    if (!this._unsubCallEvents) {
      this._unsubCallEvents = voipStackEngine.subscribeCallEvents((e) => this._onCallEvent(e));
    }
  }

  _eventConcernsThisCard(payload) {
    const myId = this._activeDeviceInfo?.device_id || this._getConfigDeviceId();
    if (!myId || !payload) return false;
    if (this._isSipAccountMode()) return true;
    const nameMatches = (value) => this._samePeerName(value, this._cardPeerName());
    if (payload.local_name || payload.peer_name || payload.caller || payload.callee) {
      if (nameMatches(payload.local_name) ||
          nameMatches(payload.peer_name) ||
          nameMatches(payload.caller) ||
          nameMatches(payload.callee)) {
        return true;
      }
    }
    return payload.source_device_id === myId
        || payload.dest_device_id === myId
        || payload.session_device_id === myId
        || payload.device_id === myId;
  }

  _normalPeerName(value) {
    return String(value || "")
      .normalize("NFKC")
      .trim()
      .toLocaleLowerCase()
      .replace(/[^\p{L}\p{N}]+/gu, "");
  }

  _samePeerName(a, b) {
    const aa = this._normalPeerName(a);
    const bb = this._normalPeerName(b);
    return !!aa && !!bb && aa === bb;
  }

  _cardPeerName() {
    if (this._isSipAccountMode()) return this._getHaName();
    return this._activeDeviceInfo?.name || this.config?.name || "";
  }

  _onCallEvent(event) {
    const data = event?.data;
    const active = this._accountSnapshot;
    if (this._isSipAccountMode() && active?.call_id && isEstablishedCallState(active.state) &&
        data?.pbx_phase === "terminated" && data.state === "busy" && data.reason === "busy" &&
        data.call_id && data.call_id !== active.call_id && active.endpoint_id &&
        data.dest_endpoint_id === active.endpoint_id) {
      // One refused call can publish terminal events for both legs and the bridge.
      const occurrence = JSON.stringify([active.endpoint_id, data.call_id, data.generation]);
      if (this._missedWhileBusy?.occurrence === occurrence) return;
      this._missedWhileBusy = {id:active.call_id, generation:active.generation, occurrence,
        endpoint:active.endpoint_id, caller:data.caller || ""};
      this._render();
      return;
    }
    const scope = (event?.data?.scope || "").toLowerCase();
    if (!this._isSipAccountMode() && scope === "sip_bridge") {
      this._onMirroredBridgeStateEvent(event);
    }
  }

  _onAccountState(state, context = null) {
    if (!this._isSipAccountMode() || !state) return;
    if (!this._accountSnapshotMatches(state)) return;
    this._accountStateEpoch++;
    if (!this._applyAccountSnapshot(state, context)) return;
    this._accountStateLoaded = true;
    if (state.kind !== "closed") this._ensureBrowserAudioPath(state);
    this._render();
  }

  _onMirroredBridgeStateEvent(event) {
    const data = event?.data || {};
    if (!this._eventConcernsThisCard(data)) return;
    this._syncMirroredCallIdentity();
    const phone = this._mirroredPhoneState();
    if (!phone) return;
    const calls = phone.calls || [];
    const current = calls.find(call => call.id === data.call_id &&
      (!Number.isSafeInteger(data.generation) || call.generation === data.generation));
    // The event bus supplies diagnostics. Only the ordered monitor projection
    // supplies the call and peer selected by this view.
    if (calls.length && !current) return;
    const state = String(data.state || data.sip_state || "").toLowerCase();
    if (!["idle", "busy", "declined", "cancelled", "media_incompatible", "transport_unreachable", "auth_required_unsupported", "error"].includes(state)) return;
    const reason = data.terminal_reason || data.reason || state;
    const peer = mirroredEndpointPeerLabel(data, this._cardPeerName());
    this._captureEndReason("terminal", reason, data.actor || "remote", peer);
    this._render();
  }

  _hasBrowserAudioPath() {
    const id = this._sessionDeviceId();
    const callId = this._sessionCallId();
    const endpointId = this._getAccountEndpointId();
    return voipStackEngine.active &&
      (!endpointId || voipStackEngine.endpointId === endpointId) &&
      (!id || voipStackEngine.deviceId === id) &&
      (!callId || voipStackEngine.callId === callId);
  }

  _hasLocalAccountMedia(snapshot = this._accountSnapshot || {}) {
    if (!this._isSipAccountMode()) return false;
    if (!this._isAccountController()) return false;
    const callId = String(snapshot.call_id || this._sessionCallId() || "");
    const endpointId = this._getAccountEndpointId();
    return voipStackEngine.documentMediaAuthorized(callId, endpointId) &&
      voipStackEngine.hasLocalMedia(callId, endpointId);
  }

  _accountSupportsVideo(snapshot = this._accountSnapshot || {}) {
    return Array.isArray(snapshot?.capabilities) &&
      snapshot.capabilities.some((item) => String(item).toLowerCase() === "video");
  }

  _otherPhoneHasLocalMedia() {
    if (!this._isSipAccountMode()) return false;
    const endpointId = this._getAccountEndpointId();
    if (typeof voipStackEngine.hasLocalMediaForOtherEndpoint === "function") {
      return voipStackEngine.hasLocalMediaForOtherEndpoint(endpointId);
    }
    return Boolean(
      voipStackEngine.active && endpointId && voipStackEngine.endpointId !== endpointId,
    );
  }

  _isAccountController() {
    return this.isConnected && this._isSipAccountMode() &&
      voipStackEngine.claimAccountController(this, this._accountRuntimeKey());
  }

  // Camera preference belongs to this browser client, independently of its account.
  _wantsAutoAnswerVideo(snapshot = this._accountSnapshot || {}) {
    return Boolean(
      this._accountSupportsVideo(snapshot) &&
      snapshot.video_camera_send_enabled &&
      voipStackEngine.cameraSendPreference()
    );
  }

  // A failed check is otherwise silent until a call rings unanswered, so the
  // card explains why Auto Answer won't work.
  _autoAnswerMediaWarning() {
    if (!this._isSipAccountMode() || !this._autoAnswer) return "";
    const audio = voipStackEngine.autoAnswerMediaResult("audio");
    if (audio && !audio.ready) {
      return "Auto Answer is unavailable, the microphone could not be opened.";
    }
    const video = voipStackEngine.autoAnswerMediaResult("video");
    if (video && !video.ready && this._wantsAutoAnswerVideo()) {
      return "Auto Answer will not send video, the camera is not available.";
    }
    return "";
  }


  _cleanupAfterTerminalSession(snapshot = {}) {
    const terminalCallId = String(snapshot.call_id || "");
    if (!this._autoAnswerCallId || this._autoAnswerCallId === terminalCallId) {
      this._autoAnswering = false;
      this._autoAnswerCallId = "";
    }
    if (terminalCallId) {
      this._starting = false;
      this._stopping = false;
    }
    // The document runtime owns exact-identity cleanup even if every view has
    // been unmounted. An anonymous idle snapshot cannot cancel the presentation
    // of a command that has not acquired a call identity yet.
    this._ensureBrowserAudioPath(snapshot);
  }

  _normaliseAccountSnapshot(payload = {}) {
    const endpointId = String(
      payload.endpoint_id || this._getAccountEndpointId() || "",
    ).trim();
    const configuredDeviceId = String(this.config?.device_id || "").trim();
    const deviceId = String(
      payload.device_id || payload.endpoint_device_id || configuredDeviceId || "",
    ).trim();
    const state = String(payload.state || payload.sip_state || "idle").toLowerCase();
    const direction = String(payload.direction || "").toLowerCase();
    const peerName = terminalPeerLabel({ ...payload, direction }) || payload.contact || "";
    return {
      ...payload,
      endpoint_id: endpointId,
      device_id: deviceId,
      session_device_id: payload.session_device_id || deviceId,
      state,
      sip_state: String(payload.sip_state || state).toLowerCase(),
      direction,
      caller: payload.caller || "",
      callee: payload.callee || "",
      peer_name: peerName,
      call_id: payload.call_id || "",
      sequence: Number(payload.sequence || 0),
      revision: Number(payload.revision || 0),
      selected_tx_format: payload.selected_tx_format || payload.tx_format || "",
      selected_rx_format: payload.selected_rx_format || payload.rx_format || "",
      audio_mode: payload.audio_mode || "",
      audio_direction: String(payload.audio_direction || "sendrecv").toLowerCase(),
      audio_connection_held: !!payload.audio_connection_held,
      connected_at: Number(payload.connected_at || 0),
      debug_mode: !!payload.debug_mode,
      auto_answer: !!payload.auto_answer,
      send_video: !!payload.send_video,
      video_camera_send_enabled: !!payload.video_camera_send_enabled,
      video_requested: !!payload.video_requested,
      video_negotiated: !!payload.video_negotiated,
      video_status: String(payload.video_status || "inactive").toLowerCase(),
      video_failure_reason: String(payload.video_failure_reason || ""),
      capabilities: Array.isArray(payload.capabilities)
        ? payload.capabilities.map((item) => String(item).toLowerCase())
        : [],
      terminal_reason: payload.terminal_reason || payload.reason || "",
      extension: String(payload.extension || "").trim(),
      groups: payload.groups && typeof payload.groups === "object" ? payload.groups : {},
    };
  }

  _applyAccountSnapshot(payload = {}, context = null) {
    const accepted = voipStackEngine.accountStateFor(payload);
    if (!accepted) return false;
    const snapshot = this._normaliseAccountSnapshot(accepted);
    const preferencesId = this._phonePreferenceStorageId();
    const current = this._accountSnapshot;
    this._accountSnapshot = snapshot;
    const resolvedPreferencesId = this._phonePreferenceStorageId();
    if (preferencesId !== resolvedPreferencesId || current?.endpoint_id !== snapshot.endpoint_id ||
        current?.device_id !== snapshot.device_id) {
      this._adoptProvisionalPreferences(preferencesId, resolvedPreferencesId);
      this._readBrowserPreferences();
    }
    // HA owns elapsed call time. Continue it locally with a monotonic clock,
    // independent of differences or adjustments to the browser's wall clock.
    const elapsed = snapshot.connected_elapsed;
    const established = ["in_call", "held", "transferring"].includes(snapshot.state);
    if (established && typeof elapsed === "number" && Number.isFinite(elapsed) && elapsed >= 0) {
      this._callDurationAnchor = { elapsed, monotonic: performance.now() };
    } else if (!established || snapshot.call_id !== current?.call_id) {
      this._callDurationAnchor = null;
    }
    // A new call must expose its own controls even if a read is still in flight.
    const newCall = snapshot.call_id && snapshot.state !== "idle" &&
      (snapshot.call_id !== current?.call_id || snapshot.generation !== current?.generation || current?.state === "idle");
    if ((current?.can_control !== false && snapshot.can_control === false) ||
        ((this._mailboxOpen || this._mailboxOperation?.transcript) &&
         (newCall || !snapshot.voicemail?.enabled))) this._forgetMailboxContent();
    const mailboxChanged = ["new", "old", "total", "revision"].some(
      key => current?.voicemail?.[key] !== snapshot.voicemail?.[key],
    );
    if (mailboxChanged) this._mailboxRequest++; // Retire lists read before the MWI update.
    if (snapshot.voicemail?.total === 0) {
      this._mailboxOpen = false;
      this._mailboxMessages = [];
      this._mailboxDetail = null;
      this._mailboxOffset = this._mailboxTotal = 0;
      this._renderMailbox();
    } else if (this._mailboxOpen && !this._mailboxBusy && mailboxChanged) {
      void this._loadMailbox();
    }
    this._accountDnd = !!snapshot.dnd;
    this._autoAnswer = !!snapshot.auto_answer;
    this._accountExtension = snapshot.extension;
    this._accountGroups = {
      ring_group: String(snapshot.groups?.ring_group || "").trim(),
      conference_group: String(snapshot.groups?.conference_group || "").trim(),
      conference_ring: !!snapshot.groups?.conference_ring,
    };
    this._activeSessionDeviceId =
      snapshot.session_device_id || snapshot.device_id || this._activeSessionDeviceId || "";
    const activePhoneState = ["calling", "remote_ringing", "ringing", "answering", "in_call", "held", "connecting", "terminating"].includes(snapshot.state);
    if (activePhoneState || payload.kind === "closed") {
      this._lastAccountTerminalKey = "";
      this._clearEndReason(false);
    } else {
      const terminalReason = String(snapshot.terminal_reason || "").trim();
      const terminalKey = terminalReason
        ? `${snapshot.call_id || "no-call"}|${snapshot.state}|${terminalReason}`
        : "";
      if (terminalKey && terminalKey !== this._lastAccountTerminalKey) {
        this._lastAccountTerminalKey = terminalKey;
        this._captureEndReason(
          snapshot.state,
          terminalReason,
          String(snapshot.origin || "").toLowerCase(),
          terminalPeerLabel(snapshot),
        );
      }
      this._cleanupAfterTerminalSession(snapshot);
    }
    // An explicit deep-link intention may request answer; automatic policy
    // is executed by the document runtime independently of this view.
    this.consumePhoneAnswerLink();
    return true;
  }

  _ensureBrowserAudioPath(snapshot = {}) {
    if (!this._isSipAccountMode()) return;
    void voipStackEngine.syncDocumentMedia({ ...snapshot, browser_client: true,
      endpoint_id: snapshot.endpoint_id || this._getAccountEndpointId(),
      device_id: snapshot.device_id || this._getConfigDeviceId(),
      microphone_anti_alias: this._microphoneAntiAliasEnabled() }, snapshot).catch(error => {
      if (this.isConnected) this._showError(error.message || String(error));
    });
  }

  _captureEndReason(kind, reason, origin, peerOverride = "") {
    const peer = peerOverride || this._getCallerName() || this._getDestination() || "";
    this._lastEndInfo = { kind, reason, origin, peer, until_ms: Date.now() + 5000 };
    if (this._lastEndClearTimer) clearTimeout(this._lastEndClearTimer);
    this._lastEndClearTimer = setTimeout(() => {
      this._lastEndInfo = null;
      this._lastEndClearTimer = null;
      this._render();
    }, 5000);
  }

  _syncVideoDurationTimer(active) {
    active = active && this.isConnected;
    if (active && !this._videoDurationTimer) {
      this._videoDurationTimer = setInterval(() => this._updateCallDuration(), 1000);
    } else if (!active && this._videoDurationTimer) {
      clearInterval(this._videoDurationTimer);
      this._videoDurationTimer = null;
    }
  }

  _formatVideoCallDuration() {
    if (this._callDurationAnchor) {
      return formatDurationSeconds(this._callDurationAnchor.elapsed +
        Math.max(0, performance.now() - this._callDurationAnchor.monotonic) / 1000);
    }
    return formatCallDuration(this._accountSnapshot?.connected_at);
  }

  _updateCallDuration() {
    const duration = this._formatVideoCallDuration();
    for (const element of [this._els?.audioCallDuration, this._els?.hangupDuration]) {
      if (element) element.textContent = duration;
    }
  }

  _clearEndReason(doRender = true) {
    if (this._lastEndClearTimer) {
      clearTimeout(this._lastEndClearTimer);
      this._lastEndClearTimer = null;
    }
    this._lastEndInfo = null;
    if (doRender) this._render();
  }

  _formatEndReason(info) {
    return formatEndReason(info);
  }

  _reasonKey(reason) {
    return reasonKey(reason);
  }

  _formatVideoFailureReason(reason) {
    return formatVideoFailureReason(reason);
  }

  // Presentation API shared with the dashboard. Call/media ownership stays
  // in the existing card and page engine.
  setDashboardMode(enabled) {
    this._dashboardEmbedded = !!enabled;
    this._render();
  }

  setDashboardDirectory(scope) {
    if (!this._dashboardEmbedded) return;
    const state = [scope?.quick, scope?.busy, !!scope?.undo, scope?.error];
    if (this._dashboardDirectory === scope && state.every((v, i) => this._dashboardQuick?.[i] === v)) return;
    this._dashboardQuick = state;
    this._dashboardDirectory = scope;
    if (this._directoryVersion != null) this._render();
  }

  visibleCallControls(state) {
    if (this._incomingPopupMode || !this.isConnected || !this._isSipAccountMode() ||
        this._getAccountEndpointId() !== state.endpoint_id || this._sessionCallId() !== state.call_id ||
        this._sessionCallGeneration() !== state.generation) return false;
    const incoming = phoneCallPresentation(state).incoming;
    const reachable = button => {
      if (!button || button.hidden || button.disabled ||
          button.checkVisibility?.({opacityProperty:true, visibilityProperty:true}) === false) return false;
      const rect = button.getBoundingClientRect();
      if (!rect.width || !rect.height) return false;
      const x = rect.x + rect.width / 2, y = rect.y + rect.height / 2;
      for (let element = button; element; ) {
        const root = element.getRootNode();
        if (!element.contains(root.elementFromPoint(x, y))) return false;
        element = root.host;
      }
      return true;
    };
    const dashboard = this._dashboardEmbedded && this.getRootNode().host;
    const header = dashboard?.phoneCallControls?.(state);
    return incoming
      ? (reachable(this._els?.answerBtn) && reachable(this._els?.declineBtn)) ||
        (reachable(header?.answer) && reachable(header?.decline))
      : reachable(this._els?.hangupBtn) || reachable(header?.hangup);
  }

  setIncomingPopupMode(enabled) {
    this._incomingPopupMode = !!enabled;
    this.toggleAttribute("data-receive-popup", this._incomingPopupMode);
  }

  consumePhoneAnswerLink() {
    voipStackEngine.requestAnswerFromUrl();
  }

  focusPhoneView() {
    if (!this._isSipAccountMode()) return true;
    return voipStackEngine.focusAccountView(this, this._accountRuntimeKey(), this._getAccountEndpointId());
  }

  openPhoneOptions() {
    this.focusPhoneView();
    if (!this._settingsOpen) this._toggleSettings();
  }

  togglePhoneOptions() {
    if (!this._els || this._els.settingsBtn.hidden) return;
    this.focusPhoneView();
    this._toggleSettings();
  }

  togglePhoneVoicemail() {
    if (!this._els?.voicemailBtn || this._els.voicemailBtn.hidden) return;
    this.focusPhoneView();
    this._els.voicemailBtn.click();
  }

  togglePhoneKeypad() {
    if (!this._els || this._els.keypadBtn.hidden) return;
    this.focusPhoneView();
    // Options may cover an already-open keypad. Reveal that existing view
    // rather than toggling its retained state closed behind the panel.
    if (this._settingsOpen && this._keypadOpen()) {
      this._settingsOpen = false;
      this._render();
    } else {
      this._toggleKeypad();
    }
  }

  async answerPhoneCall({ video = false } = {}, selected = null) {
    this.focusPhoneView();
    await this._answer({ sendVideo: !!video }, selected);
    if (this._errorMsg) throw new Error(this._errorMsg);
  }

  setConfig(config) {
    this._closeRemote();
    const oldSelector = this.config?.entity_id || this.config?.device_id || "";
    const oldMode = this.config?.mode || this.config?.card_mode || "esp_mirror";
    const oldRuntimeKey = this._accountRuntimeKey();
    const normalised = normaliseCardConfig(config);
    this.config = normalised.config;
    const newSelector = this.config?.entity_id || this.config?.device_id || "";
    const newMode = this.config?.mode || this.config?.card_mode || "esp_mirror";
    const selectedAccount = this._dashboardEmbedded && newMode === "sip_account" &&
      oldSelector === newSelector && newSelector && this._accountSnapshot?.endpoint_id
      ? voipStackEngine.accountStateFor({device_id: newSelector})?.endpoint_id : "";
    const accountChanged = selectedAccount && selectedAccount !== this._accountSnapshot.endpoint_id;
    if (newMode === "phonebook") {
      this._unsubDestinationStates?.();
      this._unsubDestinationStates = null;
    }
    if (oldSelector !== newSelector || oldMode !== newMode || accountChanged) {
      this._closePhonebook();
      this._accountDirectory.reset();
      // Retire only this view's old intentions. The document runtime owns
      // accepted commands and media independently of the mounted selector.
      this._provisionalPreferences.clear();
      this._routingOptions = null;
      this._routingSelf = null;
      this._ringtoneBrowse = null;
      this._lifecycleGeneration++;
      this._callOperationId++;
      this._starting = false;
      this._stopping = false;
      this._errorMsg = "";
      if (this._unsubAccountState) {
        this._unsubAccountState();
        this._unsubAccountState = null;
      }
      this._resetDeviceBindings();
      this._accountStateLoaded = false;
      this._accountSnapshot = null;
      this._missedWhileBusy = null;
      this._forgetMailboxContent();
      this._mailboxPlaybackScope = null;
      this._activeSessionDeviceId = null;
      this._dashboardPresentationKey = "";
      this._els?.keypadInput?.blur();
      // Releasing the controller synchronously notifies mounted views. A
      // reentrant subscription must only see the new device's identity.
      if (oldMode === "sip_account" && newMode !== "sip_account") {
        voipStackEngine.releaseVideoCanvas(this);
        voipStackEngine.releaseAccountController(this, oldRuntimeKey);
      } else if (oldSelector !== newSelector || accountChanged) {
        voipStackEngine.releaseAccountController(this, oldRuntimeKey);
      }
    }
    if (this._isPhonebookMode() || this._isRemote()) {
      this._render();
      return;
    }
    this._loadAccountTargetPreference();
    // Ringtone and microphone filtering are browser preferences. Auto-answer
    // and camera intent come from the logical phone snapshot.
    this._readBrowserPreferences();
    if (this._hass && this._isSipAccountMode()) {
      if (this.isConnected) this._subscribeBusEvents();
    }
    else if (this._hass) this._findEntityIds();
    this._render();
  }

  _resetDeviceBindings() {
    this._videoCameraPending = null;
    this._mirroredCallId = "";
    this._mirroredCallGeneration = 0;
    this._mirroredConnectedPeer = "";
    this._activeDeviceInfo = null;
    this._resolvedDeviceId = null;
    if (this._deviceBindingsRetryTimer) {
      clearTimeout(this._deviceBindingsRetryTimer);
      this._deviceBindingsRetryTimer = null;
    }
    for (const key of [
      "_voipStateEntityId", "_transportEntityId", "_callerEntityId",
      "_destinationEntityId", "_lastReasonEntityId", "_previousButtonEntityId",
      "_nextButtonEntityId", "_callButtonEntityId", "_declineButtonEntityId",
      "_autoAnswerSwitchEntityId", "_videoSendSwitchEntityId", "_dndSwitchEntityId",
      "_extensionTextEntityId",
    ]) this[key] = null;
    this._startCallService = "";
  }

  set hass(hass) {
    const oldHass = this._hass;
    if (oldHass?.user?.id !== hass?.user?.id) this._missedWhileBusy = null;
    const languageChanged = String(oldHass?.language || "") !== String(hass?.language || "");
    if (oldHass?.connection !== hass?.connection) this._closePhonebook();
    if (languageChanged) this._picker?.close();
    const keypad = languageChanged && this._els?.keypadInput;
    const editing = keypad && this.shadowRoot.activeElement === keypad ? {
      generation: this._lifecycleGeneration, endpoint: this._getAccountEndpointId(),
      selection: [keypad.selectionStart, keypad.selectionEnd, keypad.selectionDirection],
    } : null;
    this._hass = hass;
    if (this._isRemote()) {
      if (languageChanged || oldHass?.connection !== hass?.connection || oldHass?.user?.id !== hass?.user?.id)
        this._closeRemote();
      this._render();
      return;
    }
    this._sharedEntityIds.update(hass, () => {
      this._loadSharedRoster();
      this._render();
    });
    if (languageChanged) {
      this._els = null;
      this._skeletonMode = null;
    }
    if (this._nativeCameraCard) this._nativeCameraCard.hass = hass;
    if (this._isPhonebookMode()) {
      this._render();
      return;
    }
    voipStackEngine.configure(hass);

    // Devices populate the destination cycler.
    if (hass && this._availableDevices.length === 0) {
      this._loadAvailableDevices();
    }
    if (hass) {
      this._loadSharedRoster();
    }

    // Discover entity IDs once
    if (hass && !this._voipStateEntityId) {
      this._findEntityIds();
    }

    // Subscribe to HA bus events once we have a hass.connection
    if (
      this.isConnected && hass && hass.connection &&
      (this._isSipAccountMode() ? !this._unsubAccountState : !this._unsubCallEvents)
    ) {
      this._subscribeBusEvents();
    }

    // Re-render when ESP state or destination changes
    if (hass) {
      let needsRender = languageChanged || oldHass?.connection !== hass.connection ||
        oldHass?.user?.id !== hass.user?.id;
      let newEspState = null;
      let espStateChanged = false;
      let lastReasonChanged = false;

      // Check voip_state
      if (this._voipStateEntityId) {
        const stateEntity = hass.states[this._voipStateEntityId];
        const oldStateEntity = oldHass?.states?.[this._voipStateEntityId];
        newEspState = stateEntity?.state?.toLowerCase();
        if (stateEntity?.state !== oldStateEntity?.state) {
          needsRender = true;
          espStateChanged = true;
        }
      }

      // Check destination (drives contact-cycler label).
      if (this._destinationEntityId) {
        const destEntity = hass.states[this._destinationEntityId];
        const oldDestEntity = oldHass?.states?.[this._destinationEntityId];
        if (destEntity?.state !== oldDestEntity?.state) {
          needsRender = true;
        }
      }
      const rosterState = hass.states[this._sharedEntityIds.phonebook];
      const oldRosterState = oldHass?.states?.[this._sharedEntityIds.phonebook];
      if (
        rosterState?.attributes?.roster_json !== oldRosterState?.attributes?.roster_json ||
        rosterState?.attributes?.phonebook !== oldRosterState?.attributes?.phonebook
      ) {
        this._loadSharedRoster();
        needsRender = true;
      }

      if (this._transportEntityId) {
        const transportEntity = hass.states[this._transportEntityId];
        const oldTransportEntity = oldHass?.states?.[this._transportEntityId];
        if (transportEntity?.state !== oldTransportEntity?.state) {
          needsRender = true;
        }
      }

      if (this.config?.show_extended_info) {
        for (const device of this._availableDevices) {
          const transportEntityId = device?.entities?.voip_transport;
          if (!transportEntityId) continue;
          if (hass.states[transportEntityId]?.state !== oldHass?.states?.[transportEntityId]?.state) {
            needsRender = true;
            break;
          }
        }
      }

      for (const entityId of [
        this._autoAnswerSwitchEntityId,
        this._videoSendSwitchEntityId,
        this._dndSwitchEntityId,
      ]) {
        if (!entityId) continue;
        if (hass.states[entityId]?.state !== oldHass?.states?.[entityId]?.state) {
          needsRender = true;
        }
      }
      if (!this._isSipAccountMode() && this._autoAnswerSwitchEntityId) {
        this._autoAnswer = String(hass.states[this._autoAnswerSwitchEntityId]?.state || "").toLowerCase() === "on";
      }

      // Check caller (for incoming call info)
      if (this._callerEntityId) {
        const callerEntity = hass.states[this._callerEntityId];
        const oldCallerEntity = oldHass?.states?.[this._callerEntityId];
        if (callerEntity?.state !== oldCallerEntity?.state) {
          needsRender = true;
        }
      }

      // Check terminal reason. For direct ESP-to-ESP calls HA is only
      // mirroring the source ESP, so the reason comes from the ESP's
      // voip_stack last-reason entity, not from a HA bridge event.
      if (this._lastReasonEntityId) {
        const reasonEntity = hass.states[this._lastReasonEntityId];
        const oldReasonEntity = oldHass?.states?.[this._lastReasonEntityId];
        if (reasonEntity?.state !== oldReasonEntity?.state) {
          needsRender = true;
          lastReasonChanged = true;
        }
      }

      // The HA session/audio websocket is authoritative for browser audio
      // teardown. The mirrored ESP state can briefly report idle during a
      // HA-originated call and must not close the page-level engine.
      if (espStateChanged && newEspState === "idle") {
        this._errorMsg = "";
        this._autoAnswering = false;
        if (!this._lastEndInfo) this._captureMirroredLastReason();
      } else if (lastReasonChanged && this._getEspState().toLowerCase() === "idle") {
        if (!this._lastEndInfo) this._captureMirroredLastReason();
      }

      // In ESP mirror mode, auto-answer mirrors the ESP smart Call button when
      // the ESP itself is ringing. Browser client auto-answer is handled from
      // HA session events.
      if (
        espStateChanged &&
        !this._isSipAccountMode() &&
        this._autoAnswer &&
        !this._autoAnswering &&
        !this._starting &&
        (newEspState === "ringing" || newEspState === "incoming")
      ) {
          this._autoAnswering = true;
          this._tryAutoAnswer();
      }

      if (needsRender) {
        this._render();
        const input = this._els?.keypadInput;
        if (editing && editing.generation === this._lifecycleGeneration &&
            editing.endpoint === this._getAccountEndpointId() && input &&
            !input.hidden && !this._els.keypadPanel.hidden && !this._settingsOpen) {
          input.focus({preventScroll: true});
          input.setSelectionRange(...editing.selection);
        }
      }
    }
    return true;
  }

  _shouldAnswerFromUrl() {
    try {
      if (voipStackEngine.answerLinkTarget()?.view !== this) return false;
      const params = new URLSearchParams(window.location.search || "");
      const value = (params.get("voip_answer") || "").toLowerCase();
      if (!(value === "1" || value === "true" || value === "yes")) return false;
      const callId = String(params.get("voip_call_id") || "").trim();
      const currentEndpoint = this._getAccountEndpointId();
      if (callId && callId !== String(this._accountSnapshot?.call_id || "")) return false;
      // Bind even a selector-free intention to the observed call before any
      // asynchronous permission work. A later notice can select a new call.
      const observedCallId = callId || String(this._accountSnapshot?.call_id || "");
      if (this._deepLinkAnswerConsumed &&
          this._deepLinkAnswerCallKey === JSON.stringify([currentEndpoint, observedCallId])) return false;
      return true;
    } catch (_) {
      return false;
    }
  }

  _clearAnswerUrlParam() {
    try {
      voipStackEngine.clearAnswerLink();
    } catch (_) {
      // Best effort only. Leaving the parameter is harmless because the local
      // consumed flag prevents repeated answers in this card instance.
    }
  }

  _maybeAnswerFromUrl(espState) {
    if (!this._shouldAnswerFromUrl()) return;
    if (this._autoAnswering || this._starting) return;
    if (!this._isSipAccountMode()) return;
    const snap = this._accountSnapshot || {};
    if (!phoneCallPresentation({ ...snap, state: espState || snap.state }).incoming) return;
    if (!snap.call_id) return;

    this._deepLinkAnswerConsumed = true;
    this._deepLinkAnswerCallKey = JSON.stringify([this._getAccountEndpointId(), String(snap.call_id)]);
    this._clearAnswerUrlParam();
    this._autoAnswering = true;
    this._tryAutoAnswer({
      callId: String(snap.call_id),
      requirePersistentPermission: false,
    });
  }

  _getConfigDeviceId() {
    if (this._isSipAccountMode()) {
      return this.config?.device_id || this._accountSnapshot?.device_id ||
        this._activeSessionDeviceId || "";
    }
    return this._resolvedDeviceId || this._getConfigSelector();
  }

  _getConfigSelector() {
    return this.config?.entity_id || this.config?.device_id;
  }

  _getAccountEndpointId() {
    if (!this._isSipAccountMode()) return "";
    return String(this._accountSnapshot?.endpoint_id || "").trim();
  }

  _accountSelector() {
    const selector = {};
    const endpointId = this._getAccountEndpointId();
    const deviceId = String(this.config?.device_id || "").trim();
    if (endpointId) selector.endpoint_id = endpointId;
    if (deviceId) selector.device_id = deviceId;
    return selector;
  }

  _accountRuntimeKey() {
    const configuredDevice = String(this.config?.device_id || "").trim();
    return configuredDevice
      ? `device:${configuredDevice}`
      : this._getAccountEndpointId()
        ? `endpoint:${this._getAccountEndpointId()}`
        : "preferred";
  }

  _accountSnapshotMatches(payload = {}) {
    const selector = this._accountSelector();
    const endpointId = String(payload.endpoint_id || "").trim();
    const deviceId = String(payload.device_id || payload.endpoint_device_id || "").trim();
    if (selector.endpoint_id) {
      return !!endpointId && endpointId === selector.endpoint_id;
    }
    if (selector.device_id) {
      return !!deviceId && selector.device_id === deviceId;
    }
    return !!endpointId && !!deviceId;
  }

  _accountRequestScope() {
    const scope = {};
    const endpointId = this._getAccountEndpointId();
    const deviceId = String(this.config?.device_id || this._accountSnapshot?.device_id || "").trim();
    if (endpointId) scope.endpoint_id = endpointId;
    if (deviceId) scope.device_id = deviceId;
    return scope;
  }

  _accountServiceScope() {
    // endpoint_id is an internal card/WebSocket correlation key. Public HA
    // actions deliberately select a phone only through device_id.
    const deviceId = String(this._getConfigDeviceId() || "").trim();
    return deviceId ? { device_id: deviceId } : {};
  }

  _isSipAccountMode() {
    return (this.config?.mode || this.config?.card_mode || "esp_mirror") === "sip_account";
  }

  _microphoneAntiAliasEnabled() {
    return this._micAntiAliasEnabled;
  }

  _canConfigureAccount() {
    return !this._isSipAccountMode() || this._hass?.user?.is_admin === true;
  }

  _isPhonebookMode() {
    return (this.config?.mode || this.config?.card_mode || "esp_mirror") === "phonebook";
  }

  _phonePreferenceStorageId() {
    return this._isSipAccountMode()
      ? (
          String(this.config?.device_id || "").trim() ||
          this._getAccountEndpointId() ||
          "preferred"
        )
      : (this.config?.entity_id || this.config?.device_id);
  }

  _isIncomingAccountRing(state) {
    return this._isSipAccountMode() &&
      phoneCallPresentation({ ...this._accountSnapshot, state }).incoming &&
      !!this._accountSnapshot?.call_id;
  }

  wantsRingtoneGesture() {
    return this._isSipAccountMode() && !this._incomingPopupMode && this._ringtoneEnabled;
  }

  _syncRingtoneRequest(state) {
    const snapshot = this._accountSnapshot || {};
    const incoming = this._isIncomingAccountRing(state) && snapshot.answer_mode !== "auto";
    const override = incoming && snapshot.ringtone_source;
    voipStackEngine.setRingtoneRequest(
      this._ringtoneRequestKey,
      incoming,
      this._ringtoneEnabled,
      override || this._ringtoneMedia,
      override ? JSON.stringify([snapshot.endpoint_id, snapshot.call_id, snapshot.generation, snapshot.dial_id]) : undefined,
    );
  }

  _accountTargetStorageKey(prefix = "voip_softphone_destination") {
    return `${prefix}_${this._phonePreferenceStorageId() || "default"}`;
  }

  _loadAccountTargetPreference() {
    this._accountQuickKey = "";
    this._accountDestination = "";
    this._legacyAccountTargetId = "";
    try {
      this._accountDestination = localStorage.getItem(this._accountTargetStorageKey()) || "";
      if (!this._accountDestination) {
        this._legacyAccountTargetId = localStorage.getItem(this._accountTargetStorageKey("voip_softphone_target")) || "";
      }
    } catch (_) {}
    this._migrateAccountTargetPreference();
  }

  _migrateAccountTargetPreference() {
    if (!this._legacyAccountTargetId) return;
    const matches = this._rosterEntries.filter(entry => entry.metadata?.quick_dial !== false &&
      (entry.metadata?.device_id || entry.id || entry.name) === this._legacyAccountTargetId);
    if (matches.length === 1 && publicDialTarget(matches[0])) {
      this._saveAccountTargetPreference(publicDialTarget(matches[0]));
    }
  }

  _saveAccountTargetPreference(destination) {
    this._accountDestination = destination;
    this._legacyAccountTargetId = "";
    if (this._directoryScope?.contacts.some(entry => publicDialTarget(entry) === destination)) return;
    try {
      if (destination) localStorage.setItem(this._accountTargetStorageKey(), destination);
      else localStorage.removeItem(this._accountTargetStorageKey());
      localStorage.removeItem(this._accountTargetStorageKey("voip_softphone_target"));
    } catch (_) {}
  }

  _sessionDeviceId() {
    if (this._isSipAccountMode()) {
      return this._accountSnapshot?.session_device_id || this._getConfigDeviceId();
    }
    return this._activeSessionDeviceId || this._activeDeviceInfo?.device_id || this._getConfigDeviceId();
  }

  _monitoredCall() {
    const {endpoint_id, call_id, generation, direction} = this._accountSnapshot || {};
    if (!endpoint_id || !call_id || !Number.isSafeInteger(generation) || generation <= 0) return null;
    // The monitor supplies the authorized photo of the current leg. A dialed
    // contact or a previous call with the same ID may be a different person.
    const phone = voipStackEngine.phoneStateFor(endpoint_id);
    return phone?.calls?.find(row => row.id === call_id && row.generation === generation &&
      (!direction || row.direction === direction));
  }

  _busyNotice() {
    const missed = this._missedWhileBusy;
    const snapshot = this._accountSnapshot;
    if (!missed || missed.dismissed) return null;
    if (missed.endpoint !== snapshot?.endpoint_id || snapshot.can_control === false || snapshot.enabled === false) {
      this._missedWhileBusy = null;
      return null;
    }
    // A new conversation owns its own status. Restore the reminder at idle.
    return snapshot.state === "idle" || (missed.id === snapshot.call_id &&
      missed.generation === snapshot.generation && isEstablishedCallState(snapshot.state)) ? missed : null;
  }

  bindBusyNotice(element, occurrence, defaultRole = null) {
    const dismiss = () => {
      if (!occurrence || this._busyNotice()?.occurrence !== occurrence) return;
      this._missedWhileBusy.dismissed = true;
      this._render();
    };
    element.classList.toggle("missed-busy", !!occurrence);
    element.role = occurrence ? "button" : defaultRole;
    element.tabIndex = occurrence ? 0 : -1;
    element.title = occurrence ? this._t("Close") : "";
    element.onclick = occurrence ? dismiss : null;
    element.onkeydown = occurrence ? event => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); dismiss(); }
    } : null;
  }

  _callNotice(call, missed) {
    const parts = [];
    if (call?.conference_count === 1) parts.push(this._t("You are alone in the conference"));
    else if (call?.conference_count > 1) {
      parts.push(this._t("Participants") + " " + call.conference_count, ...(call.conference_peers || []));
    }
    if (call?.paging_speaker) parts.push(call.paging_speaker);
    if (missed) parts.push(this._t("Missed while busy"), missed.caller);
    return parts.filter(Boolean).join(" · ");
  }

  _mirroredPhoneState() {
    const deviceId = this._getConfigDeviceId() || this._activeDeviceInfo?.device_id;
    const phone = voipStackEngine.phoneStateFor?.("", deviceId);
    return deviceId && phone?.device_id === deviceId ? phone : null;
  }

  _syncMirroredCallIdentity() {
    if (this._isSipAccountMode()) return;
    const phone = this._mirroredPhoneState();
    // Revocation and reset remove the view's authority immediately. Physical
    // device state and old bus events cannot preserve a call identity.
    if (!phone) {
      this._mirroredCallId = "";
      this._mirroredCallGeneration = 0;
      this._mirroredConnectedPeer = "";
      return;
    }
    const calls = (phone.calls || []).filter(call => call.state === "confirmed");
    const call = calls.length === 1 ? calls[0] : null;
    this._mirroredCallId = String(call?.id || "");
    this._mirroredCallGeneration = Number.isSafeInteger(call?.generation) ? call.generation : 0;
    const peer = call || (phone.calls?.length === 1 ? phone.calls[0] : null);
    this._mirroredConnectedPeer = String(peer?.peer_name || "");
  }

  _sessionCallId() {
    if (this._isSipAccountMode()) return this._accountSnapshot?.call_id || "";
    this._syncMirroredCallIdentity();
    return this._mirroredCallId || "";
  }

  _sessionCallGeneration() {
    if (this._isSipAccountMode()) return Number(this._accountSnapshot?.generation || 0);
    this._syncMirroredCallIdentity();
    return this._mirroredCallGeneration || 0;
  }

  // Get current ESP state from entity
  _getEspState() {
    if (this._isSipAccountMode()) {
      const state = phoneCallPresentation(this._accountSnapshot || { state: "idle" }).state;
      return state === "in_call" && this._accountSnapshot?.local_held ? "held" : state;
    }
    if (!this._hass || !this._voipStateEntityId) return "unknown";
    const entity = this._hass.states[this._voipStateEntityId];
    return entity?.state || "unknown";
  }

  _isEspUnavailable() {
    if (!this._hass) return false;

    const configuredDevice = this._availableDevices.find(d => this._deviceMatchesConfig(d));
    const stateEntityId =
      this._voipStateEntityId ||
      configuredDevice?.entities?.voip_state;
    if (stateEntityId) {
      const entity = this._hass.states[stateEntityId];
      if (!entity) return true;
      const state = String(entity.state || "").toLowerCase();
      return state === "unknown" || state === "unavailable";
    }

    // Only fall back to endpoint discovery when no stable HA entity binding is
    // available. A bound state entity always wins so reconnects render on the
    // next hass update without waiting for list_devices to refresh.
    return !!(
      this._getConfigDeviceId() &&
      !configuredDevice &&
      !this._availableDevicesLoading &&
      this._availableDevices.length > 0
    );
  }

  // Get caller name from entity
  _getCallerName() {
    if (this._isSipAccountMode()) {
      const snap = this._accountSnapshot || {};
      if (snap.incoming_display_name && phoneCallPresentation(snap).incoming) return snap.incoming_display_name;
      if (snap.direction === "incoming") return snap.caller || snap.peer_name || "";
      return snap.peer_name || snap.callee || "";
    }
    if (!this._hass || !this._callerEntityId) return "";
    const entity = this._hass.states[this._callerEntityId];
    const state = entity?.state;
    if (!state || state === "unknown" || state === "") return "";
    return state;
  }

  // The HA peer is identified by the instance friendly name (location_name).
  // The integration sensor prepends location_name as the first contact, and
  // voip_stack selects it by index, so the destination text shown by the
  // ESP equals location_name. Compare against this everywhere instead of the
  // hardcoded "Home Assistant" string literal.
  _getHaName() {
    if (this._isSipAccountMode()) {
      return this._accountSnapshot?.name || this.config?.name ||
        this._hass?.config?.location_name || "Home Assistant";
    }
    return this._hass?.config?.location_name || "voip-stack";
  }

  // Get destination from entity
  _getDestination() {
    if (this._isSipAccountMode()) {
      const snap = this._accountSnapshot || {};
      if (snap.state && snap.state !== "idle") {
        return terminalPeerLabel(snap) || this._t("Unknown");
      }
      return this._getAccountTargetDevice()?.name || this._t("No endpoint");
    }
    if (!this._hass || !this._destinationEntityId) return this._getHaName();
    const entity = this._hass.states[this._destinationEntityId];
    return entity?.state || this._getHaName();
  }

  _contactCyclerDestination(destination) {
    if (this._isSipAccountMode()) return destination;
    if (!this._lastEndInfo) this._lastKnownMirrorDestination = destination;
    return this._lastEndInfo ? this._lastKnownMirrorDestination || destination : destination;
  }

  _accountTargets() {
    const targets = [];
    const ownEndpointId = this._getAccountEndpointId();
    const ownDeviceId = this._getConfigDeviceId();
    for (const entry of this._ordered || this._rosterEntries || []) {
      if (!entry || entry.enabled === false || (!this._ordered && entry.metadata?.quick_dial === false)) continue;
      const target = this._targetFromRosterEntry(entry);
      if (entry.quickKey) {
        target.quickKey = entry.quickKey;
        target.quickLabel = entry.quickLabel;
      }
      if (!target.name) continue;
      if ((ownDeviceId && target.device_id === ownDeviceId) || (ownEndpointId && target.endpoint_id === ownEndpointId)) continue;
      if (target.state === "unavailable" || ["offline", "unavailable"].includes(target.availability)) continue;
      // Older phonebooks can lack availability until the first state snapshot.
      if (target.endpoint_kind === "sip_account" && !target.availability &&
          !entry.metadata?.registered && !entry.metadata?.ha_binding && !entry.metadata?.local_ha) continue;
      targets.push(target);
    }
    return targets;
  }

  _transferParticipants() {
    const snapshot = this._accountSnapshot || {};
    const phone = this._isSipAccountMode() ? voipStackEngine.phoneStateFor(snapshot.endpoint_id) : this._mirroredPhoneState();
    const draft = this._transferDraft;
    const call = phone?.calls?.find(row => row.id === draft.callId && row.generation === draft.generation);
    const aliases = new Set();
    const add = value => { if (value) aliases.add(String(value).trim().toLowerCase()); };
    const peer = call?.peer_endpoint_id || snapshot.peer_endpoint_id;
    const ids = [phone?.endpoint_id, snapshot.endpoint_id, peer].filter(Boolean);
    const devices = [this._getConfigDeviceId(), !peer && snapshot.target_device_id].filter(Boolean);
    const peerName = String(call?.peer_name || snapshot.peer_name || terminalPeerLabel(snapshot)).trim().toLowerCase();
    for (const value of [...ids, phone?.extension, phone?.name, snapshot.name, snapshot.extension,
      snapshot.local_name, call?.peer_name, snapshot.peer_name, terminalPeerLabel(snapshot),
      snapshot.direction === "incoming" && snapshot.caller_number]) add(value);
    for (const row of this._rosterEntries || []) {
      const metadata = row.metadata || {};
      if (!ids.includes(metadata.endpoint_id) && !devices.includes(metadata.device_id) &&
          !(!peer && peerName && peerName === String(row.name).trim().toLowerCase())) continue;
      for (const value of [row.name, row.extension, row.number, row.sip_uri, metadata.username,
        metadata.endpoint_id, publicDialTarget(row)]) add(value);
    }
    return aliases;
  }

  _transferTargets() {
    const participants = this._transferParticipants();
    return this._accountTargets().filter(target => {
      const address = publicDialTarget(target);
      return address && !participants.has(address.toLowerCase());
    });
  }

  _transferDestination() {
    const draft = this._transferDraft;
    if (!draft) return "";
    if (!draft.keypad) return publicDialTarget(this._getAccountTargetDevice());
    const address = draft.manual.trim();
    return this._transferParticipants().has(address.toLowerCase()) ? "" : address;
  }

  _getAccountTargetDevice(available) {
    const draft = this._transferDraft;
    if (draft) {
      const choice = draft.directoryChoice;
      if (choice !== undefined) {
        return choice && stillListed(this._directory, choice) &&
          !this._transferParticipants().has(publicDialTarget(choice).toLowerCase()) ? choice : null;
      }
      if (!draft.destination) return null;
      const matches = (available || this._transferTargets()).filter(target => publicDialTarget(target) === draft.destination &&
        (!draft.quickKey || target.quickKey === draft.quickKey) && (!draft.routeId || draft.routeId === target.id));
      return matches.length === 1 ? matches[0] : null;
    }
    const choice = this._directoryChoice;
    if (choice !== undefined) return choice;
    const targets = available || this._accountTargets();
    if (targets.length === 0) return null;
    const wanted = this._accountDestination;
    const key = this._accountQuickKey;
    if (key) return targets.find(target => target.quickKey === key && publicDialTarget(target) === wanted) || null;
    if (wanted) {
      const addressed = targets.filter(target => publicDialTarget(target) === wanted);
      if (addressed.length === 1) return addressed[0];
      const legacy = targets.filter(target => target.name === wanted);
      return legacy.length === 1 ? legacy[0] : null;
    }
    return this._legacyAccountTargetId ? null : targets[0];
  }

  _activeAccountPeerDevice() {
    if (!this._isSipAccountMode()) return null;
    const snapshot = this._accountSnapshot || {};
    const targetDeviceId = String(snapshot.target_device_id || "").trim();
    if (targetDeviceId) {
      const target = this._availableDevices.find(
        (device) => String(device?.device_id || "") === targetDeviceId,
      );
      if (target) return target;
      const rosterTarget = this._accountTargets().find(
        (device) => String(device?.device_id || "") === targetDeviceId,
      );
      if (rosterTarget) return rosterTarget;
    }

    const peerName = String(
      terminalPeerLabel(snapshot),
    ).trim();
    if (peerName) {
      const rosterTarget = this._accountTargets().find(
        (device) => this._samePeerName(device?.name, peerName),
      );
      if (rosterTarget) return rosterTarget;
      const target = this._availableDevices.find(
        (device) => this._samePeerName(device?.name, peerName),
      );
      if (target) return target;
    }
    return snapshot.state && snapshot.state !== "idle" ? null : this._getAccountTargetDevice();
  }

  _activeNativeCameraEntityId(espState) {
    if (
      !this._isSipAccountMode() ||
      !isEstablishedCallState(espState)
    ) return "";
    // A native camera is a fallback for audio-only calls. The accepted
    // SIP line wins even if the device directory has not caught up yet.
    const snapshot = this._accountSnapshot;
    if (snapshot?.video_active || snapshot?.video_negotiated || snapshot?.video_direction === "sendonly") return "";
    const peer = this._activeAccountPeerDevice();
    if (!peer) return "";
    const capabilities = this._formatListFromMetadata(peer.capabilities)
      .map((value) => value.toLowerCase());
    if (
      String(peer.sip_video_codec || "").trim() ||
      capabilities.includes("video")
    ) return "";
    const entityId = String(peer.camera_entity_id || "").trim();
    if (!entityId.startsWith("camera.")) return "";
    // ESPHome cameras do not publish an initial image state. After an HA
    // restart their state machine can therefore remain "unavailable" until
    // the first standard camera stream request arrives. Mount the native HA
    // camera card whenever the entity exists so that request can bootstrap it.
    if (!this._hass?.states?.[entityId]) return "";
    return entityId;
  }

  _clearNativeCameraCard() {
    this._nativeCameraMountGeneration++;
    this._nativeCameraEntityId = "";
    this._nativeCameraCard = null;
    this._nativeCameraMountTask = null;
    const host = this._els?.nativeCameraHost;
    if (host) {
      host.hidden = true;
      host.replaceChildren();
    }
  }

  _syncNativeCameraCard(entityId) {
    const host = this._els?.nativeCameraHost;
    if (!host) return false;
    const wanted = String(entityId || "").trim();
    if (!wanted) {
      if (this._nativeCameraEntityId || this._nativeCameraCard || this._nativeCameraMountTask) {
        this._clearNativeCameraCard();
      } else {
        host.hidden = true;
      }
      return false;
    }

    if (wanted === this._nativeCameraEntityId) {
      if (!this._nativeCameraCard) return false;
      this._nativeCameraCard.hass = this._hass;
      if (this._nativeCameraCard.parentNode !== host) {
        host.replaceChildren(this._nativeCameraCard);
      }
      host.hidden = false;
      return true;
    }

    // Loading the HA helpers is not a visible camera. Keep the current
    // surface until this exact mount has produced its card.
    host.hidden = true;
    const generation = ++this._nativeCameraMountGeneration;
    this._nativeCameraEntityId = wanted;
    this._nativeCameraCard = null;
    host.replaceChildren();
    this._nativeCameraMountTask = (async () => {
      const helpers = await window.loadCardHelpers();
      const card = helpers.createCardElement({
        type: "picture-entity",
        entity: wanted,
        camera_image: wanted,
        camera_view: "live",
        show_name: false,
        show_state: false,
        tap_action: { action: "none" },
        hold_action: { action: "none" },
      });
      if (
        generation !== this._nativeCameraMountGeneration ||
        wanted !== this._nativeCameraEntityId ||
        !this.isConnected
      ) return;
      card.classList.add("native-camera-card");
      card.hass = this._hass;
      this._nativeCameraCard = card;
      this._render();
    })().catch((err) => {
      if (generation !== this._nativeCameraMountGeneration) return;
      this._nativeCameraEntityId = "";
      host.hidden = true;
      console.warn("voip-stack-card: failed to mount native HA camera", err);
    }).finally(() => {
      if (generation === this._nativeCameraMountGeneration) {
        this._nativeCameraMountTask = null;
      }
    });
    return false;
  }

  _loadSharedRoster() {
    const attr = this._hass?.states?.[this._sharedEntityIds.phonebook]?.attributes || {};
    const raw = attr.roster_json || "";
    const phonebook = attr.phonebook || "";
    const sourceKey = `${raw}\u0000${phonebook}`;
    // Home Assistant assigns `hass` to every Lovelace card for every global
    // state update. Re-parsing the full shared roster on each assignment made
    // bursts of SIP/ESP entity updates visibly stall accountMode controls while
    // an outbound call moved through calling/ringing. Only rebuild when the
    // actual phonebook payload changes.
    if (this._rosterSourceKey === sourceKey) return false;
    this._rosterSourceKey = sourceKey;
    let contacts = [];
    this._directoryVersion = null;
    if (raw) {
      try {
        const parsed = JSON.parse(raw);
        if (typeof parsed?.account_directory === "string") this._directoryVersion = parsed.account_directory;
        contacts = Array.isArray(parsed) ? parsed : (Array.isArray(parsed?.contacts) ? parsed.contacts : []);
      } catch (err) {
        console.error("Invalid voip roster_json:", err);
      }
    }
    this._commonContacts = contacts;
    this._syncDirectory(true);
    return true;
  }

  _syncDirectory(refresh = false) {
    if (!this._commonContacts || (!refresh && this._directoryVersion == null && !this._directoryScope)) return;
    const snapshot = this._accountSnapshot;
    const controlled = this.isConnected && this._isSipAccountMode() && snapshot?.can_control === true &&
      snapshot.kind !== "closed" && snapshot.enabled !== false &&
      (!snapshot.device_id || snapshot.device_id === this._getConfigDeviceId());
    const endpoint = controlled ? snapshot.endpoint_id : "";
    let scope = null;
    if (this._dashboardEmbedded) {
      const owner = this._dashboardDirectory;
      if (this.isConnected && owner && owner.version === this._directoryVersion &&
          owner.connection === this._hass?.connection && owner.user === this._hass?.user?.id &&
          owner.endpoint === (this._isSipAccountMode() ? endpoint : this._mirroredPhoneState()?.endpoint_id)) {
        scope = owner;
      }
    } else {
      scope = this._accountDirectory.sync(this._hass, this._directoryVersion, endpoint);
      if (scope) scope.name = snapshot.name || this._cardPeerName();
    }
    const previous = this._directoryScope;
    if (!refresh && previous === scope) {
      if (this._quick !== scope?.quick) {
        this._quick = scope?.quick;
        this._ordered = AccountDirectory.ordered(this._rosterEntries, this._quick);
      }
      return;
    }
    if (previous !== scope) {
      this._picker?.close();
      if (this._directoryChoice) this._directoryChoice = null;
      const wasPrivate = address => address && previous?.contacts.some(row => publicDialTarget(row) === address);
      if (this._accountQuickKey || wasPrivate(this._accountDestination)) {
        this._accountQuickKey = "";
        this._accountDestination = "";
        this._directoryChoice = null;
      }
      const draft = this._transferDraft;
      if (draft && (draft.directoryChoice || draft.quickKey || wasPrivate(draft.destination))) {
        draft.quickKey = "";
        draft.directoryChoice = null;
        draft.destination = "";
      }
      this._directoryScope = scope;
    }
    const contacts = scope?.contacts.length ? [...this._commonContacts, ...scope.contacts] : this._commonContacts;
    const rosterEntries = [];
    this._directory = AccountDirectory.bookRows(contacts, scope);
    for (const owner of [this, this._transferDraft]) {
      const field = owner === this ? "_directoryChoice" : "directoryChoice";
      if (owner?.[field] && !stillListed(this._directory, owner[field])) owner[field] = null;
    }
    // Group membership edits replace the whole selection, including groups
    // listed only in Phonebook. Apply quick dial policy at the dial menu.
    for (const entry of contacts) {
      if (!entry || typeof entry !== "object") continue;
      const id = String(entry.id || "").trim();
      if (!id && !publicDialTarget(entry)) continue;
      rosterEntries.push({
        id,
        name: String(entry.name || "").trim(),
        address: String(entry.address || entry.host || "").trim(),
        sip_uri: String(entry.sip_uri || "").trim(),
        extension: dialableExtension(entry),
        number: String(entry.number ?? "").trim(),
        port: Number(entry.port || 0),
        ha_bridge: !!entry.ha_bridge,
        enabled: entry.enabled !== false,
        metadata: entry.metadata && typeof entry.metadata === "object" ? entry.metadata : {},
      });
    }
    this._rosterEntries = rosterEntries;
    this._quick = scope?.quick;
    this._ordered = AccountDirectory.ordered(rosterEntries, this._quick);
    this._migrateAccountTargetPreference();
    if (this._isSipAccountMode() && !this._accountDestination && !this._legacyAccountTargetId &&
        this._directoryChoice === undefined && (!scope || scope.ready != null)) {
      const first = this._accountTargets()[0];
      this._accountDestination = publicDialTarget(first);
      this._accountQuickKey = first?.quickKey || "";
    }
  }

  _formatListFromMetadata(value) {
    return formatListFromMetadata(value);
  }

  _targetFromRosterEntry(entry) {
    const target = targetFromRosterEntry(entry);
    const phone = voipStackEngine.phoneStateFor(target.endpoint_id, target.device_id);
    return { ...target, availability: phone?.availability || entry.metadata?.availability || "", state: phone?.state || "" };
  }

  _normaliseTransport(value) {
    return normaliseTransport(value);
  }

  _transportFromEntity(entityId) {
    if (!this._hass || !entityId) return "";
    return this._normaliseTransport(this._hass.states[entityId]?.state);
  }

  _deviceMatchesConfig(device) {
    const deviceId = this._getConfigDeviceId();
    return !!device && !!deviceId && device.device_id === deviceId;
  }

  _normaliseAudioMode(value) {
    return normaliseAudioMode(value);
  }

  _audioModeLabel(mode) {
    return audioModeLabel(mode);
  }

  _getOwnTransport() {
    const direct = this._transportFromEntity(this._transportEntityId);
    if (direct) return direct;
    const device = this._activeDeviceInfo || this._availableDevices.find(d => this._deviceMatchesConfig(d));
    return this._transportFromEntity(device?.entities?.voip_transport) ||
           this._normaliseTransport(device?.sip_transport);
  }

  _getOwnAudioMode() {
    const device = this._activeDeviceInfo || this._availableDevices.find(d => this._deviceMatchesConfig(d));
    return this._normaliseAudioMode(device?.audio_mode);
  }

  _formatHeaderTitle(baseName) {
    const name = String(baseName || "").trim();
    if (!name) return "";
    if (!this.config?.show_extended_info) return name;
    const transport = this._getOwnTransport();
    const mode = this._audioModeLabel(this._getOwnAudioMode());
    return transport ? `${name} - ${transport}/${mode}` : `${name} - ${mode}`;
  }

  _isAccountContext() {
    return this._isSipAccountMode();
  }

  async _pressEspButton(entityId, label) {
    if (!entityId) throw new Error(`${label} button not available`);
    await this._hass.callService("button", "press", { entity_id: entityId });
  }

  _entityState(entityId) {
    if (!entityId) return "";
    const state = this._hass?.states?.[entityId]?.state || "";
    return state === "unknown" || state === "unavailable" ? "" : state;
  }

  async _setSwitchEntity(entityId, enabled) {
    if (!entityId) throw new Error("Switch entity not available");
    await this._hass.callService("switch", enabled ? "turn_on" : "turn_off", { entity_id: entityId });
  }

  async _setTextEntity(entityId, value) {
    if (!entityId) throw new Error("Text entity not available");
    await this._hass.callService("text", "set_value", {
      entity_id: entityId,
      value: String(value || "").trim(),
    });
  }

  _getLastReason() {
    if (!this._hass || !this._lastReasonEntityId) return "";
    const entity = this._hass.states[this._lastReasonEntityId];
    const value = entity?.state || "";
    return value === "unknown" || value === "unavailable" ? "" : value;
  }

  _captureMirroredLastReason() {
    const reason = this._getLastReason();
    if (!reason) return;
    const reasonKey = this._reasonKey(reason);
    // Mirror mode shows the ESP terminal reason as-is. If the card is a
    // browser client, terminal direction comes from call_event instead.
    this._captureEndReason(
      "terminal",
      reason,
      reasonKey === "local_hangup" ? "self" : "remote",
    );
  }

  async _findEntityIds() {
    if (!this._hass) return;
    if (this._isSipAccountMode()) return;
    if (this._deviceBindingsLoading || this._deviceBindingsRetryTimer) return;

    const expectedSelector = this._getConfigSelector();
    if (!String(expectedSelector || "").trim()) return;
    this._deviceBindingsLoading = true;
    try {
      const deviceInfo = await this._getDeviceInfo();
      if (this._isSipAccountMode() || expectedSelector !== this._getConfigSelector()) return;
      const configDeviceId = this._getConfigDeviceId();
      const targetDeviceId = deviceInfo?.device_id || configDeviceId;
      if (!targetDeviceId) return;

      // Use entities mapping from backend
      if (deviceInfo?.entities && typeof deviceInfo.entities === "object") {
        const e = deviceInfo.entities;
        this._voipStateEntityId = e.voip_state || null;
        this._transportEntityId = e.voip_transport || null;
        this._callerEntityId = e.incoming_caller || null;
        this._destinationEntityId = e.destination || null;
        this._lastReasonEntityId = e.last_reason || null;
        this._previousButtonEntityId = e.previous || null;
        this._nextButtonEntityId = e.next || null;
        this._callButtonEntityId = e.call || null;
        this._declineButtonEntityId = e.decline || null;
        this._autoAnswerSwitchEntityId = e.auto_answer || null;
        this._videoSendSwitchEntityId = e.video_send || null;
        this._dndSwitchEntityId = e.dnd || null;
        this._extensionTextEntityId = e.voip_extension || null;
        this._startCallService = e.start_call_service || "";
        this._render();
        return;
      }

      // Fallback: entity registry
      try {
        const registryResult = await this._hass.callWS({
          type: "config/entity_registry/list_for_display",
        });
        const registry = Array.isArray(registryResult)
          ? registryResult
          : registryResult?.entities;
        if (
          !Array.isArray(registry) ||
          this._isSipAccountMode() ||
          expectedSelector !== this._getConfigSelector()
        ) return;

        for (const entity of registry) {
          const registryDeviceId = entity.di || entity.device_id;
          if (registryDeviceId !== targetDeviceId) continue;
          const id = entity.ei || entity.entity_id;
          if (!id) continue;
          if (id.includes("voip_state")) this._voipStateEntityId = id;
          else if (id.includes("voip_transport")) this._transportEntityId = id;
          else if (id.includes("caller")) this._callerEntityId = id;
          else if (id.includes("destination")) this._destinationEntityId = id;
          else if (id.includes("voip_last_reason") || id.includes("last_reason") || id.includes("end_reason")) this._lastReasonEntityId = id;
          else if (id.startsWith("button.") && id.includes("previous")) this._previousButtonEntityId = id;
          else if (id.startsWith("button.") && id.includes("next")) this._nextButtonEntityId = id;
          else if (id.startsWith("button.") && id.includes("call") && !id.includes("decline")) this._callButtonEntityId = id;
          else if (id.startsWith("button.") && id.includes("decline")) this._declineButtonEntityId = id;
          else if (id.startsWith("switch.") && id.includes("auto_answer")) this._autoAnswerSwitchEntityId = id;
          else if (id.startsWith("switch.") && (id.includes("video_send") || id.includes("send_video"))) this._videoSendSwitchEntityId = id;
          else if (id.startsWith("switch.") && (id.includes("do_not_disturb") || id.includes("_dnd"))) this._dndSwitchEntityId = id;
          else if (id.startsWith("text.") && id.includes("voip_extension")) this._extensionTextEntityId = id;
        }
        this._render();
      } catch (err) {
        console.error("Entity discovery failed:", err);
      }
    } finally {
      this._deviceBindingsLoading = false;
      if (
        this.isConnected &&
        !this._voipStateEntityId &&
        !this._isSipAccountMode() &&
        expectedSelector === this._getConfigSelector()
      ) this._scheduleDeviceBindingsLoad();
    }
  }

  _scheduleDeviceBindingsLoad() {
    if (this._deviceBindingsRetryTimer) return;
    this._deviceBindingsRetryTimer = setTimeout(() => {
      this._deviceBindingsRetryTimer = null;
      this._findEntityIds();
    }, 2000);
  }

  async _loadAvailableDevices() {
    if (!this._hass || this._availableDevicesLoading) return;
    if (!this._isVoipStackLoaded()) {
      this._scheduleAvailableDevicesLoad();
      return;
    }
    this._availableDevicesLoading = true;
    try {
      const result = await this._hass.connection.sendMessagePromise({
        type: "voip_stack/list_devices",
      });
      if (result?.devices) {
        this._availableDevices = result.devices;
        this._render();
      }
    } catch (err) {
      if (this._isUnknownCommandError(err)) this._scheduleAvailableDevicesLoad();
      else console.error("Failed to load devices:", err);
    } finally {
      this._availableDevicesLoading = false;
    }
  }

  _isVoipStackLoaded() {
    const components = this._hass?.config?.components;
    return !Array.isArray(components) || components.includes("voip_stack");
  }

  _isUnknownCommandError(err) {
    const code = String(err?.code || err?.error || "").toLowerCase();
    const message = String(err?.message || "").toLowerCase();
    return code.includes("unknown_command") || code.includes("invalid_format") ||
      message.includes("unknown command") || message.includes("extra keys") ||
      message.includes("not allowed");
  }

  _scheduleAvailableDevicesLoad() {
    if (this._availableDevicesRetryTimer) return;
    this._availableDevicesRetryTimer = setTimeout(() => {
      this._availableDevicesRetryTimer = null;
      this._loadAvailableDevices();
    }, 2000);
  }

  _isRemote() {
    return this.config?.remote_control === true && !this._isPhonebookMode() && !this._isSipAccountMode();
  }

  _closeRemote() {
    this._remoteScreen?.close();
    this._remoteScreen = null;
    this._remoteLoad = null;
    if (this._skeletonMode === "remote") {
      this._skeletonMode = null;
      this.shadowRoot.replaceChildren();
    }
  }

  _renderRemote() {
    if (!this.isConnected || !this._hass) return;
    if (this._remoteScreen) return this._remoteScreen.update(this._hass);
    if (this._remoteLoad) return;
    this._closePhonebook();
    this._els = null;
    this._skeletonMode = "remote";
    this.shadowRoot.replaceChildren();
    const load = this._remoteLoad = {};
    import(`./voip-stack-remote-screen.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`).then(({RemoteScreen}) => {
      if (this._remoteLoad !== load || !this.isConnected || !this._isRemote()) return;
      this._remoteScreen = new RemoteScreen(this.shadowRoot, this.config, text => this._t(text));
      this._remoteScreen.update(this._hass);
    }).catch(() => {
      if (this._remoteLoad === load) this.shadowRoot.textContent = this._t("Screen unavailable");
    });
  }

  _render() {
    if (this._isRemote()) return this._renderRemote();
    this._syncDirectory();
    if (this._isPhonebookMode()) {
      this._renderPhonebook();
      return;
    }
    const customName = String(this.config?.name || "").trim();
    const name = customName;
    const deviceId = this._getConfigDeviceId();

    if (!deviceId) {
      voipStackEngine.clearRingtoneRequest(this._ringtoneRequestKey);
      this._renderUnconfigured(name);
      return;
    }

    if (this._skeletonMode !== "main") {
      this._buildSkeletonMain();
      this._skeletonMode = "main";
      if (this._mailboxOpen) this._renderMailbox();
    }
    const els = this._els;
    if (this._dashboardEmbedded) {
      els.card.style.border = "0";
      els.card.style.borderRadius = "0";
      els.card.style.boxShadow = "none";
    }

    const espState = this._getEspState();
    const onHold = espState.toLowerCase() === "held" || (this._isSipAccountMode() && this._accountSnapshot?.remote_held);
    this._syncMirroredCallIdentity();
    // A pending response cannot retain controls after its call scope retires.
    const transfer = this._transferBusy;
    if (transfer && (transfer.draft !== this._transferDraft || transfer.callId !== this._sessionCallId() ||
        transfer.deviceId !== this._getConfigDeviceId() ||
        transfer.generation !== this._sessionCallGeneration() || espState !== "in_call")) {
      this._transferBusy = null;
      if (this._transferDraft === transfer.draft) this._transferDraft = null;
    }
    if (this._transferDraft && (this._transferDraft.callId !== this._sessionCallId() || espState !== "in_call" ||
        (this._transferDraft.generation != null && this._transferDraft.generation !== this._sessionCallGeneration()) ||
        (this._transferDraft.deviceId != null && this._transferDraft.deviceId !== this._getConfigDeviceId()))) {
      this._transferDraft = null;
    }
    const transferring = !!this._transferDraft;
    this._picker?.check();
    const destination = transferring ? this._getAccountTargetDevice()?.name || "" : this._getDestination();
    const caller = this._getCallerName();

    let statusText = "";
    let statusReason = "";
    let statusClass = "idle";
    let showAnswer = false;
    let showHangup = false;
    let showCall = false;
    const canControl = !this._isSipAccountMode() || this._accountSnapshot?.can_control !== false;
    const buttonDisabled = !canControl || this._starting || this._stopping;
    const changingHold = this._holdPendingForCurrentCall();
    const accountEnabled =
      !this._isSipAccountMode() || this._accountSnapshot?.enabled !== false;

    let espDeviceName = this._activeDeviceInfo?.name;
    if (!espDeviceName && deviceId) {
      const device = this._availableDevices.find(d =>
        this._deviceMatchesConfig(d)
      );
      espDeviceName = device?.name;
    }
    const displayName = customName;
    espDeviceName = espDeviceName || displayName;

    if (!this._isSipAccountMode() && this._isEspUnavailable()) {
      els.renderCallPhoto("");
      els.headerName.textContent = this._formatHeaderTitle(displayName);
      els.header.hidden = this._dashboardEmbedded || !displayName;
      els.destRow.hidden = true;
      els.offlinePanel.hidden = false;
      els.answerBtn.hidden = true;
      els.declineBtn.hidden = true;
      els.hangupBtn.hidden = true;
      els.audioCallSummary.hidden = true;
      els.microphoneBtn.hidden = true;
      this._syncVideoDurationTimer(false);
      els.callBtn.hidden = true;
      els.placeholderBtn.hidden = true;
      els.autoAnswerRow.hidden = true;
      els.statusIndicator.className = "status-indicator unavailable";
      els.statusText.textContent = this._t("ESP unavailable");
      els.statusReason.textContent = this._t("Device is offline");
      els.statusReason.hidden = false;
      els.stats.textContent = "";
      els.err.textContent = "";
      voipStackEngine.clearRingtoneRequest(this._ringtoneRequestKey);
      this._applyHangupAudioLevel(0);
      return;
    }
    els.offlinePanel.hidden = true;

    switch (espState.toLowerCase()) {
      case "idle":
        if (!accountEnabled) {
          statusText = "Phone unavailable";
          statusReason = "This logical phone is disabled or has been removed.";
          statusClass = "unavailable";
        } else if (this._isSipAccountMode() && this._accountDnd) {
          statusText = "Do Not Disturb";
          statusReason = "Incoming calls to Home Assistant are declined.";
          statusClass = "idle";
          showCall = true;
        } else if (this._isSipAccountMode() && this._lastEndInfo) {
          const peerLabel = this._lastEndInfo.peer ? ` with ${this._lastEndInfo.peer}` : "";
          statusText = `Call${peerLabel} ended.`;
          if (this._lastEndInfo.reason !== "completed") {
            statusReason = `Reason: ${this._formatEndReason(this._lastEndInfo)}`;
          }
          statusClass = "idle";
          showCall = true;
        } else if (!this._isSipAccountMode() && this._lastEndInfo) {
          const reasonLabel = this._formatEndReason(this._lastEndInfo);
          const peerLabel = this._lastEndInfo.peer ? ` with ${this._lastEndInfo.peer}` : "";
          statusText = `Call${peerLabel} ended.`;
          statusReason = `Reason: ${reasonLabel}`;
          statusClass = "idle";
          showCall = true;
        } else {
          statusText = "Ready";
          statusClass = "idle";
          showCall = true;
        }
        break;
      case "calling":
      case "connecting":
      case "remote_ringing":
        statusText = espState.toLowerCase() === "remote_ringing"
          ? `${destination} is ringing...`
          : `Calling ${destination}...`;
        statusClass = espState.toLowerCase() === "remote_ringing" ? "ringing" : "transitioning";
        showHangup = true;
        break;
      case "ringing":
      case "incoming":
        statusText = `Incoming: ${caller || this._t("Unknown")}`;
        statusClass = "ringing";
        showAnswer = true;
        break;
      case "answering":
        statusText = `Answering ${caller || destination || this._t("call")}...`;
        statusClass = "transitioning";
        showHangup = true;
        break;
      case "terminating":
        statusText = "Ending call...";
        statusClass = "transitioning";
        break;
      case "in_call":
      case "held":
        statusText = `${onHold ? this._t("On hold") : this._t("In Call")}: ${
          (!this._isSipAccountMode() && this._mirroredConnectedPeer) ||
          caller || destination || this._t("Active")
        }`;
        statusClass = "in_call";
        showHangup = true;
        break;
      default:
        statusText = espState;
        statusClass = "idle";
        showCall = true;
    }

    if (this._starting) {
      statusText = "Connecting...";
      showCall = false;
      showAnswer = false;
      showHangup = true;
    }
    if (this._stopping) statusText = "Ending call...";
    const videoFailureReason = this._formatVideoFailureReason(
      this._accountSnapshot?.video_failure_reason,
    );
    if (
      !statusReason &&
      this._isSipAccountMode() &&
      !!this.config?.show_extended_info &&
      ["degraded", "failed", "rejected"].includes(
        String(this._accountSnapshot?.video_status || "").toLowerCase(),
      ) &&
      videoFailureReason
    ) {
      statusReason = `Video unavailable: ${videoFailureReason}`;
    }
    this._syncRingtoneRequest(espState);

    // ESP cards mirror the ESP contact cycler. The optional keypad keeps its
    // own manual buffer and calls the ESPHome start_call service directly.
    const accountMode = this._isSipAccountMode();
    const ownsVideoCanvas = accountMode &&
      isEstablishedCallState(espState) &&
      voipStackEngine.endpointId === this._getAccountEndpointId() &&
      this._isAccountController()
      ? voipStackEngine.claimVideoCanvas(this, els.videoCanvas, this._getAccountEndpointId())
      : (voipStackEngine.releaseVideoCanvas(this), false);
    const videoVisible = !transferring && ownsVideoCanvas &&
      isEstablishedCallState(espState) &&
      voipStackEngine.videoVisible;
    // Synchronize the retired view too: a hidden HA camera card still owns its
    // live stream until it is removed, and an in-flight mount must be cancelled.
    const nativeCameraVisible = this._syncNativeCameraCard(
      !transferring && !videoVisible ? this._activeNativeCameraEntityId(espState) : "",
    );
    const visualMediaVisible = videoVisible || nativeCameraVisible;
    els.headerName.textContent = this._formatHeaderTitle(displayName);
    els.header.hidden = this._dashboardEmbedded || !displayName || (visualMediaVisible && !this._settingsOpen);
    const reading = accountMode && this._mailboxOpen && !!this._accountSnapshot?.voicemail?.enabled;
    els.card.classList.toggle("mailbox-reading", reading);
    els.card.classList.toggle("video-active", visualMediaVisible && !reading);
    els.videoCanvas.hidden = !videoVisible;
    els.videoShade.hidden = !visualMediaVisible;
    const connectedAt = Number(this._accountSnapshot?.connected_at || 0);
    const hasCallTime = connectedAt > 0 || !!this._callDurationAnchor;
    this._syncVideoDurationTimer(showHangup && hasCallTime);
    const activePeer = (!accountMode && this._mirroredConnectedPeer) || caller || destination || this._t("Active call");
    const callDuration = this._formatVideoCallDuration();
    const showCallTime = showHangup && !visualMediaVisible && hasCallTime && isEstablishedCallState(espState);
    els.audioCallSummary.hidden = !showCallTime;
    els.audioCallDuration.textContent = callDuration;
    if (els.hangupPeer) {
      const normalizedState = espState.toLowerCase();
      els.hangupState.textContent = this._t(this._stopping
        ? "Ending"
        : (this._starting || ["calling", "connecting"].includes(normalizedState))
          ? "Calling"
          : normalizedState === "remote_ringing"
            ? "Ringing"
            : normalizedState === "answering"
              ? "Answering"
              : normalizedState === "terminating"
                ? "Ending"
            : onHold ? "On hold" : "In call");
      els.hangupPeer.textContent = activePeer;
      els.hangupDuration.textContent = callDuration;
    }
    const keypadOpen = this._keypadOpen();
    const inCallDtmf = !transferring && accountMode &&
      espState.toLowerCase() === "in_call" && showHangup;
    const dtmfAvailable = !inCallDtmf || voipStackEngine.canSendDtmf({
      endpoint_id: this._getAccountEndpointId(),
      call_id: this._sessionCallId(),
      generation: this._sessionCallGeneration(),
    });
    els.destRow.hidden = !(showCall || transferring) || keypadOpen;
    els.destValue.textContent = this._contactCyclerDestination(destination);
    const caption = this._t(transferring ? "Destination" : "Favorites");
    if (els.destLabel && els.destLabel.textContent !== caption) {
      els.destLabel.textContent = caption;
      els.destSelect.setAttribute("aria-label", caption);
    }
    if (els.destSelect) {
      els.destSelect.hidden = !(accountMode || transferring) || keypadOpen;
      els.destValueWrap.classList.toggle("selecting", (accountMode || transferring) && !keypadOpen);
      this._renderAccountDestinationSelect(els.destSelect);
    }
    if (els.keypadPanel) {
      els.keypadPanel.hidden = !((showCall || transferring || inCallDtmf) && keypadOpen);
      els.keypadInput.value = this._manualTarget();
      els.keypadInput.hidden = inCallDtmf;
      for (const btn of Object.values(els.keypadKeys || {})) {
        btn.disabled = buttonDisabled || !dtmfAvailable;
      }
      if (inCallDtmf) {
        if (els.keypadKeys.Clear) els.keypadKeys.Clear.disabled = true;
        if (els.keypadKeys["⌫"]) els.keypadKeys["⌫"].disabled = true;
      }
    }
    const hideContactCycler = accountMode || transferring || keypadOpen;
    els.prevBtn.disabled = buttonDisabled || hideContactCycler;
    els.nextBtn.disabled = buttonDisabled || hideContactCycler;
    els.prevBtn.hidden = hideContactCycler;
    els.nextBtn.hidden = hideContactCycler;
    els.prevBtn.style.display = hideContactCycler ? "none" : "";
    els.nextBtn.style.display = hideContactCycler ? "none" : "";

    const browserMediaBusy = accountMode && this._otherPhoneHasLocalMedia();
    // A just-mounted popup has no account identity until its first snapshot.
    // It may be showing the call already owned by another card in this document.
    if (browserMediaBusy && this._getAccountEndpointId() && (showAnswer || showCall) && !statusReason) {
      statusReason = "This browser is already handling another phone call.";
    }
    // Lowest priority: an Auto Answer media problem, shown only when nothing
    // more important is on the status line. Empty when Auto Answer is fine.
    if ((showAnswer || showCall) && !statusReason) {
      statusReason = this._autoAnswerMediaWarning();
    }

    // Action buttons: exactly one set visible at a time.
    els.answerBtn.hidden = !showAnswer;
    els.declineBtn.hidden = !showAnswer;
    els.hangupBtn.hidden = !showHangup || transferring;
    const showPhoto = accountMode && !this._dashboardEmbedded && !this._incomingPopupMode &&
      !visualMediaVisible && !transferring && (showAnswer || showHangup);
    const monitored = accountMode && (showAnswer || showHangup) ? this._monitoredCall() : null;
    const missed = accountMode ? this._busyNotice() : null;
    const callNotice = accountMode ? this._callNotice(monitored, missed) : "";
    this.bindBusyNotice(els.statusReason, missed?.occurrence);
    els.renderCallPhoto(showPhoto ? monitored?.peer_photo || "" : "", showAnswer);
    els.callBtn.hidden = !(showCall || transferring);
    els.placeholderBtn.hidden = showAnswer || showHangup || showCall;
    els.answerBtn.disabled = buttonDisabled || browserMediaBusy;
    els.declineBtn.disabled = buttonDisabled;
    // Cancelling an outbound INVITE has priority over the still-pending start
    // request. In particular, a trunk call may remain in CALLING until SIP
    // timer B expires, so `_starting` must never lock out Hangup.
    els.hangupBtn.disabled = !canControl || this._stopping;
    els.callBtn.disabled = buttonDisabled || browserMediaBusy || !!this._transferBusy ||
      (transferring ? !this._transferDestination() : accountMode && !keypadOpen && !this._getAccountTargetDevice());
    els.callBtn.textContent = this._t(transferring ? "Transfer" : "Call");
    els.callBtn.setAttribute("aria-label", this._t(transferring ? "Transfer" : "Call"));
    els.callBtn.title = this._t(transferring ? "Transfer" : "Call");
    if (els.transferBtn) {
      els.transferBtn.hidden = espState !== "in_call" || !this._sessionCallId();
      els.transferBtn.disabled = !canControl || !!this._transferBusy || this._stopping || changingHold;
      els.transferBtn.setAttribute("aria-pressed", String(transferring));
      els.transferBtn.title = this._t(transferring ? "Cancel transfer" : "Transfer call");
      els.transferBtn.setAttribute("aria-label", els.transferBtn.title);
      if (els.transferLabel) els.transferLabel.textContent = els.transferBtn.title;
      els.transferHangupBtn.hidden = !transferring;
      els.transferHangupBtn.disabled = !canControl || this._stopping;
    }

    // Status
    els.statusIndicator.className = "status-indicator " + statusClass;
    const videoOffer = accountMode && showAnswer && !this._stopping && hasIncomingVideoOffer(this._accountSnapshot);
    if (els.videoOfferIcon) els.videoOfferIcon.hidden = !videoOffer;
    els.statusText.textContent = videoOffer
      ? [this._t("Incoming video call"), caller].filter(Boolean).join(" · ") : this._t(statusText);
    const number = showAnswer && accountMode && this._accountSnapshot?.caller_number;
    // The hangup reason belongs to the completed conversation, not the missed caller.
    els.statusReason.textContent = missed && this._accountSnapshot.state === "idle"
      ? callNotice
      : [number !== caller && number, callNotice, this._t(statusReason)].filter(Boolean).join(" · ");
    els.statusReason.hidden = !els.statusReason.textContent;

    // Reuse the normal Options surface during calls. The same control moves
    // into the video call bar, while the panel remains a real card view.
    const parking = accountMode ? this._accountSnapshot?.parking :
      this._availableDevices.find((device) => this._deviceMatchesConfig(device))?.parking;
    const inCallOptions = !this._stopping && (accountMode
      ? (showAnswer || showHangup)
      : (!!this._videoSendSwitchEntityId || !!parking?.enabled || !!this._sessionCallId()) && espState === "in_call");
    const showRuntimeOptions = (showCall && !this._starting && !this._stopping) || inCallOptions;
    const showSettingsPanel = !reading && showRuntimeOptions && this._settingsOpen;
    els.card.classList.toggle("settings-open", showSettingsPanel);
    els.card.classList.toggle("dashboard-inline-options", !!this._dashboardEmbedded && showSettingsPanel);
    const activeControls = showRuntimeOptions && ["in_call", "held"].includes(espState);
    const canUseKeypad = transferring || accountMode || !!this._startCallService;
    els.runtimeControls.hidden = !showRuntimeOptions;
    const canMuteMicrophone = accountMode && voipStackEngine.canMuteMicrophone(
      this._sessionCallId(), this._getAccountEndpointId(),
    );
    const microphoneMuted = canMuteMicrophone && voipStackEngine.microphoneMuted;
    const microphoneLabel = this._t(microphoneMuted ? "Unmute microphone" : "Mute microphone");
    els.microphoneBtn.hidden = !canMuteMicrophone || espState !== "in_call";
    els.microphoneBtn.disabled = !canControl || this._stopping;
    els.microphoneBtn.setAttribute("aria-pressed", String(microphoneMuted));
    els.microphoneBtn.setAttribute("aria-label", microphoneLabel);
    els.microphoneBtn.title = microphoneLabel;
    els.microphoneLabel.textContent = microphoneLabel;
    els.microphoneIcon.setAttribute("icon", microphoneMuted ? "mdi:microphone-off" : "mdi:microphone");
    els.keypadBtn.hidden = !(
      (this._incomingPopupMode ? inCallDtmf : showCall || transferring || inCallDtmf) &&
      showRuntimeOptions && canUseKeypad
    );
    els.keypadBtn.disabled = buttonDisabled || !dtmfAvailable;
    els.keypadBtn.classList.toggle("dtmf-ready", inCallDtmf && dtmfAvailable);
    const keypadLabel = this._t(keypadOpen ? "Contacts" : "Keypad");
    els.keypadLabel.textContent = keypadLabel;
    els.keypadIcon?.setAttribute("icon", keypadOpen ? "mdi:contacts" : "mdi:dialpad");
    els.keypadBtn.setAttribute("aria-label", keypadLabel);
    els.keypadBtn.title = keypadLabel;
    els.card.classList.toggle("keypad-available", !els.keypadBtn.hidden);
    els.keypadBtn.setAttribute("aria-expanded", String((showCall || transferring || inCallDtmf) && keypadOpen));
    els.settingsBtn.hidden = !showRuntimeOptions;
    els.settingsPanel.hidden = !showSettingsPanel;
    if (els.quickContacts) {
      renderQuickContacts(els.quickContacts, showSettingsPanel ? this._directoryScope : null,
        text => this._t(text), () => this._manageQuickContacts());
    }
    els.settingsBtn.setAttribute("aria-expanded", String(showSettingsPanel));
    if (els.mailboxRow) {
      const mailbox = this._phoneMailbox();
      els.mailboxRow.hidden = !showSettingsPanel || !mailbox.available;
      els.mailboxCheckbox.checked = this._mailboxSettingsBusy ? this._mailboxEnabledPending : !!mailbox.enabled;
      els.mailboxCheckbox.disabled = !!this._mailboxSettingsBusy;
    }
    let mailboxUnread = 0;
    if (els.voicemailBtn) {
      const box = this._accountSnapshot?.voicemail;
      mailboxUnread = renderMailboxIndicator(els.voicemailBtn, els.voicemailCount,
        accountMode && showRuntimeOptions && box?.enabled && box.total > 0, box?.new);
      els.voicemailBtn.setAttribute("aria-expanded", String(this._mailboxOpen));
      els.voicemailPanel.hidden = !reading;
    }
    if (els.holdBtn) {
      const action = this._holdAction();
      const held = !!this._accountSnapshot?.local_held;
      const label = this._t(held ? "Resume" : "Hold");
      els.holdBtn.hidden = !action || transferring;
      els.holdBtn.disabled = buttonDisabled || !!this._parkingBusy || changingHold;
      els.holdBtn.setAttribute("aria-label", label);
      els.holdBtn.setAttribute("aria-pressed", String(held));
      els.holdBtn.title = label;
      els.holdLabel.textContent = label;
      els.holdIcon.setAttribute("icon", held ? "mdi:play" : "mdi:pause");
    }
    if (els.parkBtn) {
      const established = espState === "in_call";
      const parkingNeedsConfiguration = !!parking?.unavailable_reason;
      els.parkBtn.hidden = transferring || (!parking?.enabled && !parkingNeedsConfiguration) || !established;
      const parkingVideoUnsupported = accountMode && !!this._accountSnapshot?.video_active && !parking?.video_supported;
      els.parkBtn.disabled = !!this._parkingBusy || changingHold || !this._sessionCallId() ||
        (accountMode && this._accountSnapshot?.can_control === false) ||
        parkingVideoUnsupported || parkingNeedsConfiguration;
      els.parkBtn.title = this._t(parkingNeedsConfiguration ? "Configure parking in VoIP Stack settings" :
        parkingVideoUnsupported ? "Parking requires an audio-only call" : "Park call");
    }
    if (els.recordBtn) {
      const recording = this._accountSnapshot?.recording;
      els.recordBtn.hidden = !accountMode || !this.config?.show_recording_controls ||
        this._accountSnapshot?.state !== "in_call" || !this._hasLocalAccountMedia();
      els.recordBtn.disabled = !!this._recordingBusy || !!recording?.finishing || (!!recording?.active && !recording?.owned);
      els.recordBtn.textContent = this._t(recording?.finishing ? "Finishing recording" : recording?.active ? "Stop recording" : "Record call");
      els.recordBtn.setAttribute("aria-pressed", String(!!recording?.active));
    }
    const autoAnswerAvailable = accountMode || !!this._autoAnswerSwitchEntityId;
    els.autoAnswerRow.hidden = !(showSettingsPanel && autoAnswerAvailable);
    els.autoAnswerCheckbox.checked = accountMode
      ? !!this._autoAnswer
      : this._entityState(this._autoAnswerSwitchEntityId).toLowerCase() === "on";
    if (els.ringtoneRow) {
      els.ringtoneRow.hidden = !(showSettingsPanel && this._isSipAccountMode());
      els.ringtoneCheckbox.checked = !!this._ringtoneEnabled;
    }
    if (els.ringtoneSourceRow) {
      els.ringtoneSourceRow.hidden = !(showSettingsPanel && accountMode);
      if (els.ringtoneSourceRow.hidden) this._ringtoneBrowse = null;
      else if (!this._ringtoneBrowse) void this._browseRingtones();
      else if (els.ringtoneSource.value !== this._ringtoneMedia) this._renderRingtones();
    }
    if (els.popupSettings) {
      els.popupSettings.hidden = !accountMode;
      els.popupSettings.href = `/voip-stack-popup?endpoint_id=${encodeURIComponent(this._getAccountEndpointId())}`;
    }
    if (els.microphoneAntiAliasRow) {
      els.microphoneAntiAliasRow.hidden =
        !(showSettingsPanel && this._isSipAccountMode());
      els.microphoneAntiAliasCheckbox.checked = this._micAntiAliasEnabled;
    }
    if (els.videoCameraRow) {
      const cameraAvailable = accountMode
        ? this._accountSupportsVideo() &&
          !!this._accountSnapshot?.video_camera_send_enabled
        : !!this._videoSendSwitchEntityId;
      els.videoCameraRow.hidden = !(showSettingsPanel && cameraAvailable);
      if (els.browserVideoHint) {
        const enabled = this._accountSnapshot?.browser_video_enabled;
        els.browserVideoHint.hidden = !(accountMode && showSettingsPanel && typeof enabled === "boolean");
        if (!els.browserVideoHint.hidden) {
          els.browserVideoHint.textContent = this._t(!enabled
            ? "Video is off. In VoIP Stack settings, select 'Enable SIP video for browser clients'."
            : !this._accountSupportsVideo()
              ? "Video is off for this account. Select 'Allow video calls' in its settings."
              : cameraAvailable
                ? "Remote video appears automatically. This switch only controls your camera."
                : "Remote video appears automatically. Camera sharing is disabled in VoIP Stack.");
        }
      }
      const camera = accountMode ? this._videoCameraControlState() : null;
      els.videoCameraCheckbox.checked = accountMode ? camera.value
        : this._entityState(this._videoSendSwitchEntityId).toLowerCase() === "on";
      els.videoCameraCheckbox.disabled = !!camera?.pending;
      els.videoCameraCheckbox.setAttribute("aria-busy", String(!!camera?.pending));
    }
    if (els.dndRow) {
      const dndAvailable = accountMode || !!this._dndSwitchEntityId;
      els.dndRow.hidden = !(showSettingsPanel && dndAvailable);
      els.dndCheckbox.checked = accountMode
        ? !!this._accountDnd
        : this._entityState(this._dndSwitchEntityId).toLowerCase() === "on";
    }
    if (els.accountGroupsPanel) {
      const showGroups = showSettingsPanel && this._canConfigureAccount() && (
        accountMode ||
        !!this._membershipSnapshot()
      );
      els.accountGroupsPanel.hidden = !showGroups;
      if (showGroups) this._renderGroupControls();
    }
    const idleMediaView = els.mediaDeviceViews?.[0];
    if (idleMediaView) {
      idleMediaView.root.hidden = !(showSettingsPanel && accountMode);
    }
    this._renderMediaDeviceViews();
    this._renderRoutingControls(showSettingsPanel);
    this._applyHangupAudioLevel(
      accountMode && showHangup && this._hasBrowserAudioPath()
        ? voipStackEngine.audioLevel
        : 0,
    );

    // Stats line: diagnostics stay out of the video plane. In video mode they are a
    // compact, single-line item in the bottom call bar and only appear when
    // the card explicitly opted into Extended information.
    const debugMode = !!this._accountSnapshot?.debug_mode;
    const statsText = this._isSipAccountMode() &&
      this._hasBrowserAudioPath() && debugMode
      ? voipStackEngine.statsText()
      : "";
    const showVideoStats = videoVisible &&
      !!this.config?.show_extended_info &&
      !!statsText;
    if (els.hangupStats) {
      els.hangupStats.hidden = !showVideoStats;
      els.hangupStats.textContent = showVideoStats ? statsText : "";
      els.hangupStats.title = showVideoStats ? statsText : "";
    }
    if (!videoVisible && statsText) {
      els.stats.textContent = statsText;
    } else {
      els.stats.textContent = "";
    }

    this._renderPhoneActivity(showSettingsPanel || keypadOpen || visualMediaVisible);

    // Error
    this._renderCardError();
    const mailboxControls = !!els.voicemailBtn && !els.voicemailBtn.hidden;
    const mailboxVisible = reading;
    els.card.classList.toggle("dashboard-inline-controls", !!this._dashboardEmbedded && !this._incomingPopupMode &&
      (activeControls || mailboxControls) && !mailboxVisible &&
      !visualMediaVisible && !showSettingsPanel && !keypadOpen && !transferring);
    if (this._dashboardEmbedded) {
      const presentation = {
        video: visualMediaVisible && !reading, settings: showSettingsPanel, transfer: transferring,
        controls: activeControls, mailbox: mailboxVisible, reading, callNotice, missed: missed?.occurrence,
        mailboxAvailable: mailboxControls, mailboxUnread,
        keypad: !showSettingsPanel && !els.keypadPanel.hidden,
        keypadAvailable: !els.keypadBtn.hidden, optionsAvailable: !els.settingsBtn.hidden,
      };
      const key = JSON.stringify(presentation);
      if (key !== this._dashboardPresentationKey) {
        this._dashboardPresentationKey = key;
        this.dispatchEvent(new CustomEvent("voip-presentation-changed", {
          detail: presentation, bubbles: true, composed: true,
        }));
      }
    }
  }

  _renderPhoneActivity(hidden) {
    const ownId = this._getAccountEndpointId() || this._activeDeviceInfo?.endpoint_id;
    const deviceId = this._getConfigDeviceId();
    const monitor = voipStackEngine.phoneStateSnapshot();
    const activity = monitor.activity || {};
    const active = ["calling", "connecting", "remote_ringing", "ringing", "incoming", "answering", "in_call", "held", "terminating"]
      .includes(this._getEspState().toLowerCase());
    const peer = active ? this._activeAccountPeerDevice() : null;
    // Mirrors have ESP entity state, not a browser session snapshot. The shared
    // activity projection already identifies their calls, even before answer or
    // when this card was opened after the bridge event.
    const ownActivity = active && !this._isSipAccountMode()
      ? (activity.phones || []).find(phone =>
        (ownId && phone.endpoint_id === ownId) || (deviceId && phone.device_id === deviceId))
      : null;
    const callIds = new Set(active
      ? [this._sessionCallId(), ...(ownActivity?.call_ids || [])].filter(Boolean)
      : []);
    const slots = parkedCalls(monitor);
    const canRetrieve = this._isSipAccountMode() && !this._incomingPopupMode && !this._dashboardEmbedded &&
      this._getEspState() === "idle" && this._accountSnapshot?.can_control === true &&
      !this._starting && !this._stopping && !this._otherPhoneHasLocalMedia() && monitor.ready;
    const parked = slots.map(({slot}) => `${this._t("Parked in slot")}: ${slot}`);
    const phones = (activity.phones || [])
      .filter(phone => !(phone.call_ids || []).some(callId => callIds.has(callId)) &&
        phone.endpoint_id !== ownId && (!deviceId || phone.device_id !== deviceId) &&
        (!peer?.device_id || phone.device_id !== peer.device_id) &&
        (!peer?.endpoint_id || phone.endpoint_id !== peer.endpoint_id))
      .map(phone => `${phone.name}: ${this._t({ringing: "Ringing", calling: "Calling", busy: "Busy"}[phone.state] || "Busy")}`);
    for (const [list, rows] of [[this._els.parkingNotice, parked], [this._els.phoneActivity, phones]]) {
      if (!list) continue;
      list.hidden = hidden || rows.length === 0;
      const retrieve = list === this._els.parkingNotice && canRetrieve;
      const key = JSON.stringify(retrieve ? [slots, deviceId, ownId, this._t("Resume")] : rows);
      if (list.dataset.rows === key) continue;
      list.dataset.rows = key;
      list.replaceChildren(...rows.map((text, index) => {
        const item = document.createElement("li");
        if (retrieve) {
          const selected = slots[index];
          const button = document.createElement("button");
          button.type = "button";
          button.textContent = [this._t("Resume") + " " + selected.slot, selected.name].filter(Boolean).join(" · ");
          button.onclick = () => {
            const canDial = () => this.isConnected && this._getConfigDeviceId() === deviceId &&
              this._getAccountEndpointId() === ownId && stillParked(voipStackEngine.phoneStateSnapshot(), selected);
            if (button.isConnected && canDial() && this._getEspState() === "idle") {
              void this._startCall(selected.slot, {canDial});
            }
          };
          item.appendChild(button);
          return item;
        }
        const label = document.createElement("span");
        label.textContent = text;
        item.appendChild(label);
        return item;
      }));
    }
    this._layoutPhoneActivity();
  }

  _layoutPhoneActivity() {
    const e = this._els;
    if (!e?.parkingNotice || !e.callBtn ||
        [e.parkingNotice, e.phoneActivity].every(list => !list || list.hidden)) return;
    const gap = parseFloat(getComputedStyle(e.card).getPropertyValue("--voip-fluid-space")) || 0;
    const container = e.callBtn.parentElement;
    const buttons = [...container.querySelectorAll("button")]
      .filter(button => !button.hidden).map(button => button.getBoundingClientRect())
      .filter(box => box.width && box.height);
    if (!buttons.length) return;
    const card = e.card.getBoundingClientRect();
    const viewportLeft = card.left + e.card.clientLeft;
    const viewportRight = viewportLeft + e.card.clientWidth;
    const top = Math.min(...buttons.map(box => box.top));
    const bottom = Math.max(...buttons.map(box => box.bottom));
    const left = Math.min(...buttons.map(box => box.left));
    const right = Math.max(...buttons.map(box => box.right));
    for (const [list, width] of [
      [e.parkingNotice, left - viewportLeft - 2 * gap],
      [e.phoneActivity, viewportRight - right - 2 * gap],
    ]) {
      if (!list || list.hidden) continue;
      list.style.top = `${top - card.top + e.card.scrollTop}px`;
      list.style.height = `${bottom - top}px`;
      list.style.width = `${Math.max(0, width)}px`;
    }
  }

  _renderUnconfigured(name) {
    if (this._skeletonMode !== "unconfigured") {
      this._buildSkeletonUnconfigured();
      this._skeletonMode = "unconfigured";
    }
    this._els.headerName.textContent = name;
    this._els.header.hidden = !name;
    this._observeLayout();
  }

  _observeLayout() {
    const card = this.shadowRoot?.querySelector("ha-card");
    if (!card) return;
    this._resizeObserver.disconnect();
    this._resizeObserver.observe(card);
    const callBar = this._els?.hangupBtn?.parentElement;
    if (callBar) this._resizeObserver.observe(callBar);
    if (this._els?.keypadPanel) this._resizeObserver.observe(this._els.keypadPanel);
    if (this._els?.runtimeControls) this._resizeObserver.observe(this._els.runtimeControls);
    this._measureLayout();
  }

  _measureLayout() {
    const card = this.shadowRoot?.querySelector("ha-card");
    if (!card) return;
    const width = card.clientWidth;
    const height = card.clientHeight;
    card.style.setProperty("--voip-video-control-size", `${Math.max(24, Math.min(36, width / 12))}px`);
    const controls = this._els?.runtimeControls;
    const callBar = this._els?.hangupBtn?.parentElement;
    const callBarHeight = card.classList.contains("video-active") && !this._settingsOpen
      ? callBar?.getBoundingClientRect().height || 0 : 0;
    card.style.setProperty("--voip-video-controls-height", `${callBarHeight}px`);
    card.style.setProperty("--voip-video-actions-space", "0px");
    if (controls && card.classList.contains("video-active") && !this._settingsOpen) {
      const bounds = controls.getBoundingClientRect();
      if (bounds.width > 0 && bounds.height > 0) {
        const right = card.getBoundingClientRect().right - bounds.left;
        const gap = parseFloat(getComputedStyle(this._els.hangupBtn.parentElement).columnGap) || 0;
        card.style.setProperty("--voip-video-actions-space", `${Math.ceil(right + gap)}px`);
      }
      const keypad = this._els.keypadPanel;
      if (keypad && !keypad.hidden) {
        const available = this._els.hangupBtn.parentElement.offsetTop - keypad.offsetTop;
        card.style.setProperty("--voip-video-keypad-height", `${Math.max(0, available)}px`);
      }
    }
    const buttonSize = Math.max(58, Math.min(136, Math.round((height - 100) * 0.36), Math.round(width * 0.32)));
    const spacing = Math.max(4, Math.min(16, Math.round(Math.min(width / 24, height / 28))));
    card.style.setProperty("--voip-button-size", `${buttonSize}px`);
    card.style.setProperty("--voip-small-button-size", `${Math.max(52, Math.round(buttonSize * 0.8))}px`);
    card.style.setProperty("--voip-fluid-space", `${spacing}px`);
    card.classList.toggle("layout-narrow", width < 350);
    card.classList.toggle("layout-compact", height < 360);
    card.classList.toggle("layout-short", height < 285);
    // Size containment preserves the auto-row fallback without making a
    // constrained video surface taller than its allocated Lovelace slot.
    const cardStyle = getComputedStyle(card);
    const verticalInsets = ["paddingTop", "paddingBottom", "borderTopWidth", "borderBottomWidth"]
      .reduce((total, key) => total + (parseFloat(cardStyle[key]) || 0), 0);
    card.style.setProperty("--voip-video-intrinsic-height", `${Math.max(0, 280 - verticalInsets)}px`);
    this._layoutPhoneActivity();
  }

  _buildSkeletonMain() {
    buildMainCardSkeleton.call(this, VOIP_STACK_CARD_VERSION);
  }

  _buildSkeletonUnconfigured() {
    buildUnconfiguredCardSkeleton.call(this, VOIP_STACK_CARD_VERSION);
  }

  _renderPhonebook() {
    // A language change invalidates the phone controls. The phonebook can
    // translate its own rows without losing the reader's scroll and focus.
    if (this._phonebookView?.parentNode !== this.shadowRoot) {
      this.shadowRoot.replaceChildren();
      const view = document.createElement("voip-stack-phonebook-view");
      this.shadowRoot.appendChild(view);
      this._phonebookView = view;
      this._phonebookConfigKey = null;
    }
    this._skeletonMode = "phonebook";
    const title = this.config?.title ?? this.config?.name;
    const phonebookConfig = {
      ...(this.config?.entity ? { entity: this.config.entity } : {}),
      ...(title != null ? { title: String(title).trim() } : {}),
      empty_text: this.config?.empty_text,
      show_disabled: !!this.config?.show_disabled,
    };
    const configKey = JSON.stringify(phonebookConfig);
    if (configKey !== this._phonebookConfigKey) {
      this._phonebookView.setConfig(phonebookConfig);
      this._phonebookConfigKey = configKey;
    }
    if (this._hass) this._phonebookView.hass = this._hass;
  }

  _attachEventHandlers() {
    const els = this._els;
    if (!els) return;
    if (els.keypadBtn) els.keypadBtn.onclick = () => this._toggleKeypad();
    if (els.transferBtn) els.transferBtn.onclick = () => this._toggleTransfer();
    if (els.transferHangupBtn) els.transferHangupBtn.onclick = () => this._hangup();
    if (els.holdBtn) els.holdBtn.onclick = () => this._toggleCallHold();
    if (els.parkBtn) els.parkBtn.onclick = () => this._parkCall();
    els.microphoneBtn.onclick = () => voipStackEngine.setMicrophoneMuted(
      !voipStackEngine.microphoneMuted,
      { call_id: this._sessionCallId(), endpoint_id: this._getAccountEndpointId() },
    );
    if (els.recordBtn) els.recordBtn.onclick = () => this._toggleRecording();
    if (els.voicemailBtn) els.voicemailBtn.onclick = async () => {
      if (this._mailboxOpen) {
        this._closeMailbox();
        return;
      }
      if (this._mailboxBusy) return;
      this._mailboxOpen = true;
      this._mailboxDetail = null;
      this._renderMailbox();
      this._render();
      els.card.scrollTop = 0;
      els.voicemailPanel.querySelector(".mailbox-reader-tools button")?.focus({preventScroll: true});
      await this._loadMailbox();
    };
    if (els.keypadInput) {
      els.keypadInput.oninput = (event) => this._setManualTarget(event.target.value);
      els.keypadInput.onkeydown = (event) => {
        if (event.key !== "Enter" || event.isComposing || event.defaultPrevented ||
            this._transferDraft || els.keypadPanel.hidden || els.keypadInput.hidden || els.callBtn.hidden) return;
        event.preventDefault();
        event.stopPropagation();
        if (!event.repeat && this._manualTarget().trim()) els.callBtn.click();
      };
    }
    if (els.keypadKeys) {
      for (const [key, btn] of Object.entries(els.keypadKeys)) {
        btn.onclick = () => this._pressKeypadKey(key);
      }
    }
    if (els.settingsBtn) els.settingsBtn.onclick = () => this._toggleSettings();
    if (els.mailboxCheckbox) els.mailboxCheckbox.onchange = () => this._setMailboxEnabled(els.mailboxCheckbox.checked);
    for (const view of els.mediaDeviceViews || []) {
      view.accessBtn.onclick = () => this._refreshMediaDeviceOptions(true);
      view.cycleCameraBtn.onclick = () => this._cycleMediaCamera();
      for (const [kind, row] of Object.entries(view.rows)) {
        row.select.onchange = (event) =>
          this._selectMediaDevice(kind, event.target.value);
      }
    }
    els.autoAnswerCheckbox.onchange = () => this._toggleAutoAnswer();
    if (els.dndCheckbox) els.dndCheckbox.onchange = () => this._toggleDnd();
    for (const [field, controls] of Object.entries(els.routingControls || {})) {
      controls.input.onchange = (event) => this._setPhoneRouting(field, event.target.value);
    }
    if (els.trunkSelect) {
      els.trunkSelect.onchange = (event) => this._setPhoneRouting("outbound_trunk", event.target.value);
    }
    if (els.ringingControls) {
      for (const field of ["enabled", "seconds", "action", "destination"]) {
        els.ringingControls[field].oninput = () => this._editRingingPolicy(field);
      }
      els.ringingControls.save.onclick = () => this._saveRingingPolicy();
    }
    if (els.ringtoneCheckbox) els.ringtoneCheckbox.onchange = () => this._toggleRingtone();
    if (els.ringtoneSource) els.ringtoneSource.onchange = () => {
      const value = els.ringtoneSource.value;
      const browse = this._ringtoneBrowse;
      if (!browse) return;
      if (value === "parent") {
        void this._browseRingtones(browse.parents.at(-1), browse.parents.slice(0, -1));
      } else if (browse.items.some(item => item.media_content_id === value && item.can_expand)) {
        void this._browseRingtones(value, [...browse.parents, browse.folder]);
      } else {
        this._ringtoneMedia = value;
        this._saveBrowserPreference("voip_browser_ringtone_media", value);
        this._syncRingtoneRequest(this._getEspState());
      }
    };
    if (els.microphoneAntiAliasCheckbox) {
      els.microphoneAntiAliasCheckbox.onchange = () =>
        this._toggleMicrophoneAntiAlias();
    }
    if (els.videoCameraCheckbox) {
      els.videoCameraCheckbox.onchange = (event) => this._toggleVideoCamera(event.target.checked);
    }
    if (els.extensionInput) {
      els.extensionInput.onchange = (event) => this._setExtensionSetting(event.target.value);
      els.extensionInput.onkeydown = (event) => {
        if (event.key === "Enter") {
          event.preventDefault();
          event.currentTarget.blur();
        }
      };
    }
    for (const [field, controls] of Object.entries(els.membershipControls || {})) {
      controls.options.onclick = event => {
        if (this._routingSettingsBusy) event.preventDefault();
      };
      controls.options.onchange = () => this._setGroupSetting(field,
        Array.from(controls.options.querySelectorAll("input:checked"), input => input.value));
    }
    if (els.conferenceRingCheckbox) els.conferenceRingCheckbox.onchange = (event) => this._setGroupSetting("conference_ring", event.target.checked);
    els.callBtn.onclick = () => this._transferDraft ? this._submitTransfer()
      : this._startCall();
    els.hangupBtn.onclick = () => this._hangup();
    els.answerBtn.onclick = () => this._answer();
    els.declineBtn.onclick = () => this._decline();
    els.prevBtn.onclick = () => this._prevContact();
    els.nextBtn.onclick = () => this._nextContact();
    if (els.destSelect) {
      els.destSelect.onchange = (event) => {
        if (event.target.selectedOptions[0]?.dataset.phonebook) this._openPhonebook(event.target);
        else this._setAccountTarget(event.target.value, event.target.selectedOptions[0]?.quickKey,
          event.target.selectedOptions[0]?.routeId);
      };
    }
  }

  _renderAccountDestinationSelect(select) {
    const targets = this._transferDraft ? this._transferTargets() : this._accountTargets();
    const current = this._getAccountTargetDevice(targets);
    if (this._transferDraft && !current) {
      // A removed choice must not become selected again when a route reappears.
      this._transferDraft.destination = "";
      delete this._transferDraft.directoryChoice;
    }
    const directory = !!this._directory?.length;
    const temporary = this._transferDraft ? current && this._transferDraft.directoryChoice : this._directoryChoice;
    const optionsKey = JSON.stringify({
      directory, custom:!!this._ordered, temporary, transfer: !!this._transferDraft, language: this._hass?.language,
      selected: current?.quickKey || publicDialTarget(current),
      targets: targets.map(target => [target.id, publicDialTarget(target), target.name, target.quickKey, target.quickLabel]),
    });
    select.disabled = this._starting || this._stopping || !!this._transferBusy || (!directory && !targets.length);
    // Active SIP state transitions may render several times in a fraction of
    // a second. The destination list is hidden then and normally unchanged;
    // rebuilding all <option> nodes needlessly invalidates Lovelace layout.
    if (this._accountTargetOptionsKey === optionsKey) return;
    this._accountTargetOptionsKey = optionsKey;
    const options = [];
    let book;
    if (directory) {
      const open = document.createElement("option");
      open.dataset.phonebook = "true";
      open.value = "phonebook";
      open.textContent = this._t("Phonebook") + "…";
      if (!this._ordered) options.push(open);
      else book = open;
    }
    if (temporary) {
      const opt = document.createElement("option");
      opt.value = temporary.label;
      opt.textContent = temporary.name === temporary.label ? temporary.name : temporary.name + " · " + temporary.label;
      opt.selected = true;
      options.push(opt);
    }
    if (!directory && targets.length === 0) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = this._t("No endpoints");
      options.push(opt);
    } else {
      if (!current) {
        const prompt = document.createElement("option");
        prompt.value = "";
        prompt.textContent = this._t(this._transferDraft ? "Destination" : "Choose a contact");
        prompt.disabled = true;
        prompt.selected = true;
        options.push(prompt);
      }
      for (const target of targets) {
        if (temporary && temporary.id === target.id && publicDialTarget(target) === publicDialTarget(temporary)) continue;
        const opt = document.createElement("option");
        opt.value = publicDialTarget(target);
        opt.quickKey = target.quickKey;
        opt.routeId = target.id;
        opt.textContent = [target.name, target.quickLabel].filter(Boolean).join(" · ");
        if (!temporary && (target.quickKey ? target.quickKey === current?.quickKey :
          publicDialTarget(target) === publicDialTarget(current))) opt.selected = true;
        options.push(opt);
      }
    }
    if (book) options.push(book);
    select.replaceChildren(...options);
  }

  _setAccountTarget(destination, key, routeId) {
    if (this._transferDraft) {
      delete this._transferDraft.directoryChoice;
      this._transferDraft.quickKey = key;
      this._transferDraft.routeId = routeId;
      this._transferDraft.destination = destination;
      this._render();
      return;
    }
    delete this._directoryChoice;
    this._accountQuickKey = key;
    if (key) this._accountDestination = destination;
    else this._saveAccountTargetPreference(destination);
    this._render();
  }

  _closePhonebook() {
    this._picker?.close();
    this._picker = null;
    delete this._directoryChoice;
    if (this._transferDraft) delete this._transferDraft.directoryChoice;
  }

  _manageQuickContacts() {
    const account = this._directoryScope;
    if (!account?.quick) return;
    this._picker?.close();
    this._picker = openPhonebook({root:this.shadowRoot, hass:this._hass, t:text => this._t(text), account,
      current:() => this.isConnected && this._directoryScope === account && this._settingsOpen,
      release:picker => { if (this._picker === picker) this._picker = null; },
      rows:() => this._directory});
  }

  _openPhonebook(select) {
    // Restore the actual destination before opening. Cancel must never choose
    // a different phone or leave the command selected in the native menu.
    this._accountTargetOptionsKey = null;
    this._renderAccountDestinationSelect(select);
    const draft = this._transferDraft;
    const endpoint = this._getAccountEndpointId();
    const current = () => this.isConnected && this._directory?.length && !this._starting &&
      !this._stopping && !this._transferBusy && !this._keypadOpen() && draft === this._transferDraft &&
      this._getAccountEndpointId() === endpoint && (draft ? this._getEspState() === "in_call" :
        this._isSipAccountMode() && this._getEspState() === "idle");
    if (!current()) return;
    this._picker?.close();
    this._picker = openPhonebook({root:this.shadowRoot, hass:this._hass, t:text => this._t(text),
      transfer:!!draft, excluded: draft ? this._transferParticipants() : undefined,
      account:this._directoryVersion != null ? this._directoryScope : undefined,
      release:picker => { if (this._picker === picker) this._picker = null; },
      rows:() => this._directory, current, choose:target => {
        if (draft) {
          draft.destination = "";
          draft.directoryChoice = target;
        } else this._directoryChoice = target;
        this._render();
      }});
  }

  _keypadOpen() {
    if (this._transferDraft) return this._transferDraft.keypad;
    return this._isSipAccountMode() ? this._accountKeypadOpen : this._mirrorKeypadOpen;
  }

  _manualTarget() {
    if (this._transferDraft) return this._transferDraft.manual;
    return this._isSipAccountMode() ? this._accountManualTarget : this._mirrorManualTarget;
  }

  _setManualTarget(value) {
    const clean = String(value || "").replace(/[\r\n]/g, "").trimStart();
    if (this._transferDraft) {
      this._transferDraft.manual = clean;
      this._render();
    } else if (this._isSipAccountMode()) this._accountManualTarget = clean;
    else this._mirrorManualTarget = clean;
  }

  _toggleKeypad() {
    if (this._transferDraft) {
      this._settingsOpen = false;
      this._transferDraft.keypad = !this._transferDraft.keypad;
      this._render();
      if (this._transferDraft.keypad) this._els?.keypadInput?.focus();
      return;
    }
    if (!this._isSipAccountMode() && !this._startCallService) return;
    if (this._isSipAccountMode()) {
      this._accountKeypadOpen = !this._accountKeypadOpen;
    } else {
      this._mirrorKeypadOpen = !this._mirrorKeypadOpen;
      if (this._mirrorKeypadOpen) this._mirrorManualTarget = "";
    }
    this._settingsOpen = false;
    this._render();
    if (this._keypadOpen()) {
      requestAnimationFrame(() => this._els?.keypadInput?.focus());
    }
  }

  _pressKeypadKey(key) {
    const inCallDtmf = !this._transferDraft && this._isSipAccountMode() &&
      String(this._accountSnapshot?.state || "").toLowerCase() === "in_call";
    if (inCallDtmf) {
      const scope = {
        endpoint_id: this._getAccountEndpointId(),
        call_id: this._sessionCallId(),
        generation: this._sessionCallGeneration(),
      };
      if (key !== "Clear" && key !== "⌫" && !voipStackEngine.sendDtmf(key, scope)) {
        this._showError("DTMF is unavailable for this call.");
      }
      return;
    }
    if (key === "Clear") {
      this._setManualTarget("");
    } else if (key === "⌫") {
      this._setManualTarget(this._manualTarget().slice(0, -1));
    } else {
      this._setManualTarget(this._manualTarget() + key);
    }
    if (this._els?.keypadInput) {
      this._els.keypadInput.value = this._manualTarget();
    }
  }

  async _prevContact() {
    if (this._isSipAccountMode()) {
      return;
    }
    if (this._previousButtonEntityId) {
      await this._hass.callService("button", "press", { entity_id: this._previousButtonEntityId });
    }
  }

  async _nextContact() {
    if (this._isSipAccountMode()) {
      return;
    }
    if (this._nextButtonEntityId) {
      await this._hass.callService("button", "press", { entity_id: this._nextButtonEntityId });
    }
  }

  async _startCall(destination = "", options = {}) {
    if (this._isSipAccountMode() && this._accountSnapshot?.can_control === false) return;
    if (this._starting || this._stopping) return;
    const accountAction = this._isSipAccountMode();
    const manualDial = accountAction && !destination && this._accountKeypadOpen;
    const selection = accountAction && !destination && !this._accountKeypadOpen && this._directoryScope
      ? this._getAccountTargetDevice() : null;
    const directory = AccountDirectory.forTarget(this._directoryScope, selection);
    const lifecycle = this._lifecycleGeneration;
    const operationId = ++this._callOperationId;
    const current = () => lifecycle === this._lifecycleGeneration &&
      operationId === this._callOperationId;
    this._starting = true;
    this._errorMsg = "";
    this._render();

    try {
      const deviceInfo = await this._getDeviceInfo();
      if (!current()) return;
      if (directory && AccountDirectory.forTarget(this._directoryScope, selection) !== directory) return;
      if (accountAction) {
        return await this._startAccountCall(deviceInfo, operationId, destination, options);
      }
      // A native ESP can share a browser-capable SIP account. Its resolved
      // controls belong to the selected hardware, not to browser media.
      const nativeDevice = !!deviceInfo?.entities?.call && !!deviceInfo.device_id &&
        (!this.config?.device_id || deviceInfo.device_id === this.config.device_id);
      if (supportsHaClient(deviceInfo) && !nativeDevice) {
        throw new Error("Select a physical ESP phone for ESP mirror mode");
      }
      if (!nativeDevice && !deviceInfo?.host) throw new Error("Device not available");
      this._activeDeviceInfo = deviceInfo;
      if (this._mirrorKeypadOpen) {
        const manualTarget = this._mirrorManualTarget.trim();
        if (!manualTarget) throw new Error("No destination entered");
        if (!this._startCallService) throw new Error("ESP start_call service not available");
        const [domain, service] = this._startCallService.split(".", 2);
        if (!domain || !service) throw new Error("Invalid ESP start_call service");
        await this._hass.callService(domain, service, { dest: manualTarget });
        if (!current()) return;
        this._mirrorKeypadOpen = false;
      } else {
        await this._pressEspButton(this._callButtonEntityId, "Call");
      }
    } catch (err) {
      if (!current()) return;
      if (manualDial && globalThis.isSecureContext === false) this._accountKeypadOpen = true;
      this._showError(formatCallError(err, this._t("Busy")));
      // An ESP command owns no browser capture or attachment to retire.
      if (!accountAction) this._activeDeviceInfo = null;
    } finally {
      if (operationId === this._callOperationId) {
        this._starting = false;
        if (current()) {
          this._ensureBrowserAudioPath(this._accountSnapshot || {});
          this._render();
        }
      }
    }
  }

  async _startAccountCall(browserInfo, operationId, destination = "", options = {}) {
    const manualTarget = String(destination || (this._accountKeypadOpen ? this._accountManualTarget : "")).trim();
    if (this._accountKeypadOpen && !manualTarget) throw new Error("No destination entered");
    const target = manualTarget ? {name: manualTarget, manual: true} : this._getAccountTargetDevice();
    if (!publicDialTarget(target)) throw new Error("No endpoint available");
    this._accountKeypadOpen = false;
    this._render();
    const owner = { ...browserInfo, ...this._accountRequestScope(),
      device_id: this._getConfigDeviceId() || browserInfo?.device_id,
      endpoint_id: this._getAccountEndpointId() || browserInfo?.endpoint_id,
      name: this._getHaName(), browser_client: true,
      microphone_anti_alias: this._microphoneAntiAliasEnabled() };
    this._activeDeviceInfo = owner;
    const directory = AccountDirectory.forTarget(this._directoryScope, target);
    const reply = await voipStackEngine.originatePhone(owner, target, {
      ...options, shouldAbort: () => operationId !== this._callOperationId ||
        (directory !== null && AccountDirectory.forTarget(this._directoryScope, target) !== directory),
    });
    if (target === this._directoryChoice && !reply?.superseded) delete this._directoryChoice;
    if (reply && !reply.superseded && operationId === this._callOperationId) {
      await this._loadAccountState();
    }
    return reply;
  }

  _closeMailbox() {
    this._forgetMailboxContent();
    this._render();
    this._els?.voicemailBtn?.focus({preventScroll: true});
  }

  async _loadMailbox(more = false) {
    const request = ++this._mailboxRequest;
    try {
      const endpointId = this._getAccountEndpointId();
      const offset = more ? this._mailboxOffset : 0;
      const result = await this._hass.callWS({ type: "voip_stack/voicemail/list", endpoint_id: endpointId, offset });
      if (request !== this._mailboxRequest || endpointId !== this._getAccountEndpointId()) return;
      const messages = result.messages || [];
      this._mailboxMessages = [...new Map([...(more ? this._mailboxMessages : []), ...messages]
        .map((message) => [message.id, message])).values()];
      this._mailboxOffset = offset + messages.length;
      this._mailboxTotal = result.total || 0;
      const wasReading = !!this._mailboxDetail;
      const listed = this._mailboxMessages.find(item => item.id === this._mailboxDetail?.id);
      if (listed && !!listed.transcription?.text !== !!this._mailboxDetail.transcription?.text)
        this._mailboxDetail = null;
      if (this._mailboxDetail && !listed) {
        // A selected message can be on an older page after a refresh.
        if (this._mailboxOffset >= this._mailboxTotal) {
          this._mailboxDetail = null;
        } else {
          const selected = this._mailboxDetail.id;
          try {
            const page = await this._hass.callWS({
              type: "voip_stack/voicemail/list", endpoint_id: endpointId, message_id: selected});
            if (request !== this._mailboxRequest) return;
            if (!page.messages?.some(item => item.id === selected && !!item.transcription?.text === !!this._mailboxDetail?.transcription?.text) &&
                this._mailboxDetail?.id === selected) this._mailboxDetail = null;
          } catch (error) {
            if (request !== this._mailboxRequest) return;
            if (error.code !== "mailbox_unavailable") throw error;
            if (this._mailboxDetail?.id === selected) this._mailboxDetail = null;
          }
          if (request !== this._mailboxRequest) return;
        }
      }
      if (!this._mailboxTotal) {
        this._mailboxOpen = false;
        this._mailboxDetail = null;
      }
      this._renderMailbox();
      if (!this._mailboxTotal || (wasReading && !this._mailboxDetail)) this._render();
    } catch (err) {
      if (request === this._mailboxRequest) {
        this._forgetMailboxContent();
        this._render();
        this._showError(err.message || String(err));
      }
    }
  }

  _renderMailbox(restoreId) {
    const panel = this._els?.voicemailPanel;
    if (!panel) return;
    // A mailbox refresh must not reset focus, text selection or the reading position.
    if (this._mailboxDetail && this._els.reader?.message === this._mailboxDetail) {
      this._els.reader.remove.disabled = this._mailboxBusy;
      this._els.reader.back.disabled = this._mailboxBusy;
      this._els.reader.play.disabled = this._mailboxBusy;
      return;
    }
    const active = this.shadowRoot?.activeElement;
    const focused = restoreId || active?.dataset?.messageId;
    const backFocused = this._els.mailboxList?.back === active;
    const scrollTop = this._els.mailboxList?.list.scrollTop || 0;
    this._els.reader = null;
    this._els.mailboxList = null;
    panel.replaceChildren();
    if (!this._mailboxOpen) return;

    const translate = value => this._t(value);
    const language = this._hass?.language;
    if (this._mailboxDetail) {
      const message = this._mailboxDetail;
      const reader = buildMailboxReader(message, language, translate,
        () => {
          this._mailboxDetail = null;
          this._renderMailbox(message.id);
          this._render();
        },
        () => message.transcription?.text
          ? this._transcriptAction(message, "delete") : this._mailboxMessage(message.id, true),
        () => this._mailboxMessage(message.id, false));
      reader.back.disabled = reader.remove.disabled = reader.play.disabled = this._mailboxBusy;
      this._els.reader = reader;
      panel.appendChild(reader.article);
      return;
    }
    const mailbox = buildMailboxList(this._mailboxMessages, language, translate, {
      busy: this._mailboxBusy,
      onBack: () => this._closeMailbox(),
      onPlay: message => this._mailboxMessage(message.id, false),
      onOpen: (message, transcript) => {
        if (transcript) return this._transcriptAction(message, "read");
        this._mailboxDetail = message;
        this._renderMailbox();
        this._render();
        this._els.reader.back.focus({preventScroll: true});
      },
    });
    this._els.mailboxList = mailbox;
    if (!this._mailboxMessages.length) mailbox.list.textContent = translate("Loading...");
    if (this._mailboxOffset < this._mailboxTotal) {
      const older = document.createElement("button");
      older.type = "button";
      older.className = "settings-btn";
      older.textContent = translate("Older messages");
      older.disabled = this._mailboxBusy;
      older.onclick = () => this._loadMailbox(true);
      mailbox.list.appendChild(older);
    }
    panel.append(mailbox.page);
    mailbox.list.scrollTop = scrollTop;
    if (focused) {
      const row = Array.from(mailbox.list.querySelectorAll("[data-message-id]"))
        .find(item => item.dataset.messageId === focused);
      (row || mailbox.back).focus();
    } else if (backFocused) mailbox.back.focus({preventScroll: true});
  }

  async _transcriptAction(message, action) {
    if (this._mailboxBusy || !this._isSipAccountMode() || this._accountSnapshot?.can_control === false) return;
    const endpoint = this._getAccountEndpointId();
    const generation = this._lifecycleGeneration;
    const operation = {transcript: true};
    const current = () => this._mailboxOperation === operation &&
      this._lifecycleGeneration === generation && this._getAccountEndpointId() === endpoint;
    this._mailboxOperation = operation;
    this._mailboxBusy = true;
    this._renderMailbox();
    try {
      const result = await this._hass.callWS({type: "voip_stack/voicemail/message",
        endpoint_id: endpoint, message_id: message.id, action, include_text: action === "read"});
      if (!current()) return;
      if (action === "read" && result.text && this._mailboxOpen) {
        this._mailboxDetail = {id: message.id, caller: message.caller, created_at: message.created_at,
          caller_name: message.caller_name, caller_number: message.caller_number,
          transcription: {text: result.text}};
      } else if (action === "delete") {
        // A confirmed deletion must not briefly reappear while the list reloads.
        this._mailboxDetail = null;
        this._mailboxMessages = this._mailboxMessages.filter(item => item.id !== message.id);
        this._mailboxOffset = this._mailboxMessages.length;
        this._mailboxTotal = result.total;
        if (!result.total) this._mailboxOpen = false;
      }
    } catch (error) {
      if (current()) this._showError(error.message || String(error));
    } finally {
      if (this._mailboxOperation === operation) {
        const refresh = current();
        this._mailboxOperation = null;
        this._mailboxBusy = false;
        if (refresh) {
          // Present the authorized body immediately, independently of the list request.
          this._renderMailbox();
          this._render();
          if (action === "read" && this._els?.reader) {
            this._els.card.scrollTop = 0;
            this._els.reader.back.focus({preventScroll: true});
          }
          if (this._mailboxOpen) await this._loadMailbox();
        }
      }
    }
  }

  async _mailboxMessage(messageId, remove) {
    if (this._mailboxBusy || !this._isSipAccountMode()) return;
    const endpointId = this._getAccountEndpointId();
    const deviceId = this._getConfigDeviceId();
    const lifecycle = this._lifecycleGeneration;
    const sameView = () => this._isSipAccountMode() && this._lifecycleGeneration === lifecycle &&
      this._getAccountEndpointId() === endpointId && this._getConfigDeviceId() === deviceId;
    const sameOccurrence = scope => !!scope && sameView() &&
      this._sessionCallId() === scope.call_id && this._sessionCallGeneration() === scope.generation;
    const activeCall = () => ["calling", "remote_ringing", "ringing", "answering", "in_call", "held", "connecting", "terminating"]
      .includes(this._accountSnapshot?.state);
    const mayControl = scope => sameOccurrence(scope) && this._accountSnapshot?.can_control === true && activeCall();
    const active = activeCall();
    let callId = active ? this._sessionCallId() : "";
    let scope = callId ? {endpoint_id: endpointId, call_id: callId,
      generation: this._sessionCallGeneration()} : null;
    const playback = this._mailboxPlaybackScope;
    if (scope && (!Number.isSafeInteger(scope.generation) || scope.generation <= 0 ||
        playback?.endpoint_id !== endpointId || playback?.call_id !== callId ||
        playback?.generation !== scope.generation)) {
      this._showError("End the current call before opening voicemail.");
      return;
    }
    // Playback owns a real voicemail call. Return to the phone before its
    // first snapshot so that hangup stays reachable throughout the call.
    this._mailboxOpen = false;
    this._mailboxDetail = null;
    this._mailboxRequest++;
    const operation = {};
    this._mailboxOperation = operation;
    this._mailboxBusy = true;
    this._renderMailbox();
    this._render();
    let unsubscribe = null;
    let timer = null;
    try {
      if (!callId) {
        // Mailbox playback and DTMF are an audio application. Override this
        // call's intent before camera permission/preparation, never the phone preference.
        const access = this._accountSnapshot?.voicemail?.access_code || "*97";
        const reply = await this._startCall(access, { sendVideo: false });
        if (!sameView() || this._mailboxOperation !== operation) return;
        callId = reply?.call_id || "";
        if (!callId || reply?.superseded || !Number.isSafeInteger(reply.generation) || reply.generation <= 0) {
          throw new Error("The voicemail call could not start.");
        }
        scope = Object.freeze({endpoint_id: endpointId, call_id: callId, generation: reply.generation});
        if (!mayControl(scope)) return;
        // This records the intention's occurrence, not ownership of a Call.
        // Every later action still requires the current server projection.
        this._mailboxPlaybackScope = scope;
      }
      if (!mayControl(scope)) return;
      const snapshot = await this._hass.callWS({
        type: "voip_stack/voicemail/list", endpoint_id: endpointId, call_id: callId, message_id: messageId,
      });
      if (!mayControl(scope)) return;
      const digits = snapshot.selections?.[messageId];
      if (!digits || !snapshot.messages.some((item) => item.id === messageId)) {
        throw new Error("That message is no longer available in this call.");
      }
      let confirmation = null;
      if (remove) {
        let confirm;
        confirmation = new Promise((resolve) => { confirm = resolve; });
        unsubscribe = await this._hass.connection.subscribeEvents((event) => {
          const data = event.data || {};
          if (data.call_id === callId && data.generation === scope.generation && data.mailbox_id === endpointId &&
              data.message_id === messageId && data.operation === "deleted") confirm(true);
        }, "voip_stack_voicemail_operation");
        if (!mayControl(scope)) return;
        timer = setTimeout(() => confirm(false), 10000);
      }
      for (const digit of digits + (remove ? "2" : "")) {
        if (!mayControl(scope) || !voipStackEngine.sendDtmf(digit, scope)) {
          throw new Error("The voicemail call has ended.");
        }
      }
      if (confirmation) {
        const confirmed = await confirmation;
        if (!mayControl(scope)) return;
        if (!confirmed) throw new Error("Voicemail deletion was not confirmed.");
        await this._hangup();
      }
    } catch (err) {
      if (sameView() && (!scope || sameOccurrence(scope))) {
        const failure = err.message || String(err);
        let cleanupFailure = "";
        if (mayControl(scope)) {
          await this._hangup();
          cleanupFailure = this._errorMsg;
        }
        if (sameView() && (!scope || sameOccurrence(scope))) {
          this._showError(cleanupFailure && cleanupFailure !== failure ? `${failure} ${cleanupFailure}` : failure);
        }
      }
    } finally {
      if (timer) clearTimeout(timer);
      if (unsubscribe) unsubscribe();
      if (this._mailboxOperation === operation) {
        this._mailboxOperation = null;
        this._mailboxBusy = false;
        if (sameView()) {
          await this._loadMailbox();
          if (sameView()) this._render();
        }
      }
    }
  }

  async _answer(options = {}, selected = null) {
    if (this._starting || this._stopping) return;
    const accountMode = this._isSipAccountMode();
    // The operator may have selected a particular row in a multi-call view.
    // Keep that occurrence through the engine's live check and media setup.
    const requestedSnapshot = selected ?? this._accountSnapshot;
    const requestedCallId = String(options.callId || requestedSnapshot?.call_id || "");
    const endpointId = this._getAccountEndpointId();
    const deviceId = this._getConfigDeviceId();
    if (selected && (!accountMode || selected.endpoint_id !== endpointId || selected.device_id !== deviceId)) {
      throw new Error("This incoming call is no longer ringing.");
    }
    const lifecycle = this._lifecycleGeneration;
    const operationId = ++this._callOperationId;
    this._starting = true;
    this._accountKeypadOpen = false;
    this._mirrorKeypadOpen = false;
    this._errorMsg = "";
    this._render();
    try {
      if (!accountMode) return await this._pressEspButton(this._callButtonEntityId, "Call");
      const deviceInfo = await this._getDeviceInfo();
      if (lifecycle !== this._lifecycleGeneration || operationId !== this._callOperationId) return;
      const owner = { ...deviceInfo, ...this._accountRequestScope(),
        device_id: deviceId, endpoint_id: endpointId,
        microphone_anti_alias: this._microphoneAntiAliasEnabled(), browser_client: true };
      this._activeDeviceInfo = owner;
      const result = await voipStackEngine.answerPhone(owner, requestedSnapshot, options);
      if (lifecycle === this._lifecycleGeneration && operationId === this._callOperationId &&
          this._sessionCallId() === requestedCallId && result) {
        this._applyAccountSnapshot(result);
      }
      return result;
    } catch (error) {
      if (selected) throw error;
      if (lifecycle === this._lifecycleGeneration && operationId === this._callOperationId &&
          this._sessionCallId() === requestedCallId) {
        this._showError(error.message || String(error));
      }
    } finally {
      if (operationId === this._callOperationId) { this._starting = false; this._render(); }
    }
  }

  async _decline() {
    if (this._stopping) return;
    const accountAction = this._isSipAccountMode();
    if (accountAction && !phoneCallPresentation(this._accountSnapshot).incoming) return;
    const callId = accountAction ? String(this._sessionCallId() || "") : "";
    const generation = this._accountSnapshot?.generation;
    const dialId = this._accountSnapshot?.dial_id;
    if (accountAction && !callId) return;
    const operationId = ++this._callOperationId;
    this._starting = false;
    this._stopping = true;
    this._errorMsg = "";
    this._render();

    try {
      if (accountAction) {
        if (this._sessionCallId() !== callId) return;
        await voipStackEngine.terminateAccountCall("decline", {
          ...this._accountServiceScope(),
          endpoint_id: this._getAccountEndpointId(),
          call_id: callId,
          ...(Number.isSafeInteger(generation) && generation > 0 ? {expected_generation: generation} : {}),
          ...(Number.isSafeInteger(dialId) && dialId > 0 ? {dial_id: dialId} : {}),
          status: 603,
          reason: "Decline",
          decline_reason: "declined",
        });
      } else {
        await this._pressEspButton(this._declineButtonEntityId, "Decline");
      }
    } catch (err) {
      if (operationId !== this._callOperationId) return;
      this._showError(err.message || String(err));
    } finally {
      if (operationId === this._callOperationId) {
        this._stopping = false;
        if (accountAction) await this._loadAccountState();
        this._render();
      }
    }
  }

  async _hangup() {
    if (this._stopping) return;
    const wasAccount = this._isAccountContext();
    const operationId = ++this._callOperationId;
    const callId = wasAccount ? String(this._sessionCallId() || "") : "";
    const generation = this._accountSnapshot?.generation;
    this._starting = false;
    this._stopping = true;
    this._errorMsg = "";
    if (wasAccount && callId) {
      // Shed camera/decode/WebSocket work before waiting on HA call control.
      // The engine keeps the SIP/audio claim, so a rejected request remains
      // visible and Hangup can be retried.
      void voipStackEngine.suspendVideoForHangup(
        callId,
        this._getAccountEndpointId(),
      );
    }
    this._render();

    try {
      if (wasAccount && callId) {
        await voipStackEngine.terminateAccountCall("hangup", {
          ...this._accountServiceScope(),
          endpoint_id: this._getAccountEndpointId(),
          call_id: callId,
          ...(Number.isSafeInteger(generation) && generation > 0 ? {expected_generation: generation} : {}),
        });
      } else if (!wasAccount) {
        // Mirror mode: Hangup is the ESP's Decline button. Firmware maps
        // decline during in_call to stop(), and idle is a no-op.
        await this._pressEspButton(this._declineButtonEntityId, "Decline");
      }
    } catch (err) {
      console.error("Hangup error:", err);
      this._showError(err.message || String(err));
    }

    if (wasAccount && operationId === this._callOperationId) {
      await this._loadAccountState();
    }

    if (operationId === this._callOperationId) {
      this._stopping = false;
      this._render();
    }
  }

  async _tryAutoAnswer(options = {}) {
    try { return await this._answer(options); }
    finally { this._autoAnswering = false; if (this.isConnected) this._render(); }
  }

  async _toggleAutoAnswer() {
    this._settingsOpen = true;
    if (!this._isSipAccountMode() && this._autoAnswerSwitchEntityId) {
      const next = this._entityState(this._autoAnswerSwitchEntityId).toLowerCase() !== "on";
      this._autoAnswer = next;
      this._render();
      try {
        await this._setSwitchEntity(this._autoAnswerSwitchEntityId, next);
      } catch (err) {
        this._autoAnswer = !next;
        this._showError(err.message || String(err));
      }
      this._render();
      return;
    }
    const permissionGeneration = ++this._autoAnswerPermissionGeneration;
    if (this._autoAnswer || this._autoAnswerPermissionPending) {
      this._autoAnswerPermissionPending = false;
      const previous = this._autoAnswer;
      this._autoAnswer = false;
      this._render();
      try {
        await this._hass.callService("voip_stack", "set_auto_answer", {
          ...this._accountServiceScope(),
          auto_answer: false,
        });
      } catch (err) {
        this._autoAnswer = previous;
        this._showError(err.message || String(err));
      }
      this._render();
      return;
    }

    // A HA browser phone normally answers with sendrecv audio. Acquire and
    // release the microphone while this user gesture is active, then enable
    // Auto Answer only after the browser proved that future media attachment
    // can succeed. The remote phone selected in the dialer is irrelevant.
    if (this._isSipAccountMode()) {
      if (!navigator.mediaDevices?.getUserMedia) {
        this._showError("Auto Answer requires browser microphone access.");
        this._render();
        return;
      }
      this._autoAnswerPermissionPending = true;
      this._render();
      let stream = null;
      try {
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        if (permissionGeneration !== this._autoAnswerPermissionGeneration) return;
        const microphoneReady = Boolean(stream?.getAudioTracks?.()[0]);
        if (!microphoneReady) {
          throw new Error("The browser did not provide a microphone track.");
        }
        // Save the microphone availability for auto-answer page-wide, so each
        // card doesn't need to check the microphone again.
        voipStackEngine.recordAutoAnswerMedia("audio", true);
        await this._hass.callService("voip_stack", "set_auto_answer", {
          ...this._accountServiceScope(),
          auto_answer: true,
        });
        if (permissionGeneration !== this._autoAnswerPermissionGeneration) return;
        this._autoAnswer = true;
        _voip_log.info("voip: mic permission granted for auto-answer");
      } catch (err) {
        this._autoAnswer = false;
        this._showError(
          `Auto Answer was not enabled: ${err?.message || String(err)}`,
        );
      } finally {
        for (const track of stream?.getTracks?.() || []) track.stop();
        if (permissionGeneration === this._autoAnswerPermissionGeneration) {
          this._autoAnswerPermissionPending = false;
        }
      }
      if (this._autoAnswer) {
      }
      this._render();
      return;
    }

    this._autoAnswer = true;
    this._render();
  }

  _applyHangupAudioLevel(level) {
    const button = this._els?.hangupBtn;
    if (!button) return;
    // Make quiet received speech visible without changing the media level.
    // The inner circle reserves room for the full 24 percent expansion.
    const scale = 1 + Math.sqrt(Math.max(0, Math.min(1, Number(level) || 0))) * 0.24;
    button.style.setProperty("--voip-hangup-scale", scale.toFixed(4));
  }

  _renderMediaDeviceViews() {
    const state = this._mediaDeviceState || voipStackEngine.mediaDeviceState || {};
    const devices = state.devices || {};
    const selected = state.selected || {};
    const active = state.active || {};
    for (const view of this._els?.mediaDeviceViews || []) {
      for (const kind of ["audioinput", "audiooutput", "videoinput"]) {
        const select = view.rows[kind].select;
        const available = devices[kind] || [];
        const wanted = String(selected[kind] || "");
        const key = JSON.stringify([available, wanted, active[kind] || "", voipStackLanguage(this._hass)]);
        if (select.dataset.options !== key) {
          const defaultOption = document.createElement("option");
          defaultOption.value = "";
          defaultOption.textContent = this._t(kind === "audiooutput"
            ? "System default"
            : "Browser default");
          if (!active[kind]) defaultOption.textContent += " - " + this._t("active");
          const options = [defaultOption];
          for (const device of available) {
            const option = document.createElement("option");
            option.value = device.deviceId;
            option.textContent = this._t(device.label) +
              (device.deviceId === active[kind] ? " - " + this._t("active") : "");
            options.push(option);
          }
          if (wanted && !available.some((device) => device.deviceId === wanted)) {
            const missing = document.createElement("option");
            missing.value = wanted;
            missing.textContent = this._t("Preferred device unavailable");
            options.push(missing);
          }
          select.replaceChildren(...options);
          select.dataset.options = key;
        }
        select.value = wanted;
        select.disabled = this._mediaDeviceBusy ||
          (kind === "audiooutput" && !state.supports_output_selection);
      }
      view.accessBtn.disabled = this._mediaDeviceBusy;
      view.cycleCameraBtn.hidden = (devices.videoinput || []).length < 2;
      view.cycleCameraBtn.disabled = this._mediaDeviceBusy;
      view.status.textContent = this._t(this._mediaDeviceStatus ||
        (!state.supports_output_selection
          ? "Speaker routing is controlled by this device."
          : ""));
    }
  }

  async _refreshMediaDeviceOptions(requestPermission = false) {
    if (this._mediaDeviceBusy) return;
    this._mediaDeviceBusy = true;
    this._mediaDeviceStatus = requestPermission ? "Requesting media access..." : "";
    this._render();
    try {
      this._mediaDeviceState = await voipStackEngine.refreshMediaDevices({
        requestPermission,
      });
      this._mediaDeviceStatus = requestPermission ? "Media devices refreshed." : "";
    } catch (err) {
      this._mediaDeviceStatus = err?.message || String(err);
    } finally {
      this._mediaDeviceBusy = false;
      this._render();
    }
  }

  async _selectMediaDevice(kind, deviceId) {
    if (this._mediaDeviceBusy) return;
    this._mediaDeviceBusy = true;
    this._mediaDeviceStatus = "Applying media device...";
    this._render();
    try {
      this._mediaDeviceState = await voipStackEngine.setMediaDevice(kind, deviceId);
      this._mediaDeviceStatus = "Media device active.";
    } catch (err) {
      this._mediaDeviceStatus = err?.message || String(err);
    } finally {
      this._mediaDeviceBusy = false;
      this._render();
    }
  }

  async _cycleMediaCamera() {
    if (this._mediaDeviceBusy) return;
    this._mediaDeviceBusy = true;
    this._mediaDeviceStatus = "Switching camera...";
    this._render();
    try {
      await voipStackEngine.cycleVideoInput();
      this._mediaDeviceState = voipStackEngine.mediaDeviceState;
      this._mediaDeviceStatus = "Camera active.";
    } catch (err) {
      this._mediaDeviceStatus = err?.message || String(err);
    } finally {
      this._mediaDeviceBusy = false;
      this._render();
    }
  }

  _toggleSettings() {
    this._settingsOpen = !this._settingsOpen;
    this._render();
    if (this._settingsOpen && this._isSipAccountMode()) {
      void this._refreshMediaDeviceOptions();
    } else if (this._settingsOpen && this._hass?.connection?.sendMessagePromise) {
      void this._loadAvailableDevices();
    }
  }

  async _toggleRecording() {
    if (this._recordingBusy) return;
    const deviceId = this._getConfigDeviceId() || this._accountSnapshot?.device_id;
    const callId = this._accountSnapshot?.call_id;
    if (!deviceId || !callId || this._accountSnapshot?.state !== "in_call") return;
    const service = this._accountSnapshot?.recording?.active ? "stop_recording" : "start_recording";
    this._recordingBusy = true;
    this._render();
    try {
      await this._hass.callService("voip_stack", service, {device_id: deviceId, call_id: callId});
      await this._loadAccountState();
    } catch (err) {
      this._showError(err.message || String(err));
    } finally {
      this._recordingBusy = false;
      this._render();
    }
  }

  _toggleTransfer() {
    if (this._transferBusy) return;
    if (this._transferDraft) this._transferDraft = null;
    else if (this._getEspState() === "in_call" && this._sessionCallId()) {
      this._transferDraft = {callId: this._sessionCallId(), deviceId: this._getConfigDeviceId(),
        generation: this._sessionCallGeneration(), destination: "", manual: "", keypad: false};
      this._settingsOpen = false;
    }
    this._render();
  }

  async _submitTransfer() {
    const draft = this._transferDraft;
    if (!draft || this._transferBusy || draft.callId !== this._sessionCallId() || this._getEspState() !== "in_call") return;
    if ((draft.deviceId != null && draft.deviceId !== this._getConfigDeviceId()) ||
        (draft.generation != null && draft.generation !== this._sessionCallGeneration())) return;
    if (this._isSipAccountMode() && this._accountSnapshot?.can_control === false) return;
    const destination = this._transferDestination();
    if (!destination) { this._showError("No destination entered"); return; }
    const operation = {draft, callId: draft.callId, deviceId: this._getConfigDeviceId(),
      generation: this._sessionCallGeneration()};
    this._transferBusy = operation;
    this._errorMsg = "";
    this._render();
    try {
      const result = await this._hass.callWS({
        type: "call_service", domain: "voip_stack", service: "transfer", return_response: true,
        service_data: {device_id: operation.deviceId, call_id: draft.callId, destination,
          ...(operation.generation > 0 ? {expected_generation: operation.generation} : {})},
      });
      if (this._transferBusy !== operation || this._transferDraft !== draft ||
          this._sessionCallId() !== draft.callId || this._sessionCallGeneration() !== operation.generation) return;
      const cancelled = Number(result?.response?.status) === 487 && result?.response?.state === "cancelled";
      if (!result?.response?.success && !cancelled) throw new Error(this._t("Transfer failed") + (result?.response?.status ? ` (${result.response.status})` : ""));
      this._transferDraft = null;
    } catch (err) {
      if (this._transferBusy === operation && this._transferDraft === draft &&
          this._sessionCallId() === draft.callId && this._sessionCallGeneration() === operation.generation) {
        this._showError(err.message || String(err));
      }
    } finally {
      if (this._transferBusy === operation) {
        this._transferBusy = null;
        this._render();
      }
    }
  }

  _holdAction() {
    const phone = this._accountSnapshot;
    if (!this._isSipAccountMode() || this._incomingPopupMode || !isEstablishedCallState(phone?.state) ||
        !phone.owns_media || phone.can_control !== true || !phone.call_id || !this._getConfigDeviceId() ||
        !Number.isSafeInteger(phone.generation) || phone.generation <= 0) return null;
    // A remote SIP hold alone never grants this document a Resume action.
    if (phone.local_held) return phone.can_resume ? "resume" : null;
    return phone.can_hold ? "hold" : null;
  }

  _holdPendingForCurrentCall() {
    const operation = this._holdPending;
    return !!operation && operation.lifecycle === this._lifecycleGeneration &&
      operation.data.device_id === this._getConfigDeviceId() &&
      operation.data.call_id === this._sessionCallId() &&
      operation.data.expected_generation === this._sessionCallGeneration();
  }

  async _toggleCallHold() {
    const service = this._holdAction();
    if (!service || this._transferDraft || this._parkingBusy || this._starting || this._stopping ||
        this._holdPendingForCurrentCall()) return;
    const data = {...this._accountServiceScope(), call_id: this._sessionCallId(),
      expected_generation: this._sessionCallGeneration(), media_client_id: voipStackEngine.mediaClientId};
    const operation = this._holdPending = {data, lifecycle: this._lifecycleGeneration};
    const current = () => this._holdPending === operation && this._holdPendingForCurrentCall();
    this._errorMsg = "";
    this._render();
    try {
      await this._hass.callService("voip_stack", service, data);
      if (current() && this._holdAction() === service) await this._loadAccountState();
    } catch (error) {
      if (current() && this._holdAction() === service) this._showError(error.message || String(error));
    } finally {
      if (this._holdPending === operation) {
        this._holdPending = null;
        this._render();
      }
    }
  }

  async _parkCall() {
    if (this._parkingBusy || this._getEspState() !== "in_call") return;
    const accountMode = this._isSipAccountMode();
    if (accountMode && this._accountSnapshot?.can_control === false) return;
    const deviceId = this._getConfigDeviceId() || this._accountSnapshot?.device_id;
    const callId = this._sessionCallId();
    if (!deviceId || !callId) return;
    const callGeneration = () => Number(accountMode
      ? this._accountSnapshot?.generation : this._mirroredCallGeneration) || 0;
    const generation = callGeneration();
    const current = () => (this._getConfigDeviceId() || this._accountSnapshot?.device_id) === deviceId &&
      this._sessionCallId() === callId && callGeneration() === generation && this._getEspState() === "in_call";
    this._parkingBusy = true;
    this._render();
    try {
      await this._hass.callWS({
        type: "call_service", domain: "voip_stack", service: "park",
        service_data: {device_id: deviceId, call_id: callId,
          ...(Number.isSafeInteger(generation) && generation > 0 ? {expected_generation: generation} : {})},
        return_response: true,
      });
    } catch (err) {
      if (current()) this._showError(err.message || String(err));
    } finally {
      this._parkingBusy = false;
      this._render();
    }
  }

  _phoneMailbox() {
    if (this._isSipAccountMode()) return this._accountSnapshot?.voicemail || {};
    return this._availableDevices.find((device) => this._deviceMatchesConfig(device))?.voicemail || {};
  }

  async _setMailboxEnabled(enabled) {
    if (this._mailboxSettingsBusy) return;
    const deviceId = this._getConfigDeviceId() || this._accountSnapshot?.device_id;
    if (!deviceId) return;
    this._mailboxEnabledPending = enabled;
    this._mailboxSettingsBusy = true;
    this._render();
    try {
      await this._hass.callService("voip_stack", "set_voicemail_settings", {device_id: deviceId, enabled});
      if (this._isSipAccountMode()) await this._loadAccountState();
      else await this._loadAvailableDevices();
    } catch (err) {
      this._showError(err.message || String(err));
    } finally {
      this._mailboxSettingsBusy = false;
      this._render();
    }
  }

  _readBrowserPreferences() {
    if (this._phonePreferenceStorageId() === "preferred") {
      // Only this unresolved view owns its pending changes.
      this._ringtoneEnabled = this._provisionalPreferences.get("voip_ringtone") === "true";
      this._ringtoneMedia = this._provisionalPreferences.get("voip_browser_ringtone_media") || "";
      this._micAntiAliasEnabled = this._provisionalPreferences.get("voip_microphone_anti_alias") !== "false";
      return;
    }
    try {
      const prefs = phonePreferences(localStorage, this._getConfigDeviceId(), this._getAccountEndpointId());
      // Legacy preferred-phone views and incoming popups keep their own defaults.
      this._ringtoneEnabled = prefs.ringtone ?? (this._isSipAccountMode() &&
        !this._incomingPopupMode && !!String(this.config?.device_id || "").trim());
      this._ringtoneMedia = prefs.source;
      this._micAntiAliasEnabled = prefs.microphoneFilter;
    } catch (_) {
      this._ringtoneEnabled = false;
      this._ringtoneMedia = "";
      this._micAntiAliasEnabled = true;
    }
  }

  _saveBrowserPreference(prefix, value) {
    const id = this._phonePreferenceStorageId();
    if (!id) return;
    if (id === "preferred") this._provisionalPreferences.set(prefix, value);
    try {
      const key = prefix + "_" + id;
      if (value) localStorage.setItem(key, value);
      else localStorage.removeItem(key);
      // The configured-device card and the preferred-phone card can present
      // the same account. Keep one saved choice even if the old key differs.
      for (const alias of [this._getConfigDeviceId(), this._getAccountEndpointId()]) {
        if (alias && alias !== id) localStorage.removeItem(prefix + "_" + alias);
      }
    } catch (_) {}
    if (id !== "preferred") {
      voipStackEngine.dispatchEvent?.(new CustomEvent("phone-preferences", {detail:id}));
    }
  }

  _adoptProvisionalPreferences(fromId, toId) {
    if (fromId !== "preferred" || !toId || fromId === toId) return;
    // A user action made while waiting for this snapshot supersedes an older
    // value. A stale provisional key from an unrelated card is never imported.
    for (const [prefix, value] of this._provisionalPreferences) {
      this._saveBrowserPreference(prefix, value);
      try {
        const key = prefix + "_preferred";
        if (localStorage.getItem(key) === value) localStorage.removeItem(key);
      } catch (_) {}
    }
    this._provisionalPreferences.clear();
  }

  async _browseRingtones(folder = "media-source://media_source", parents = []) {
    const browse = this._ringtoneBrowse = {folder, parents, items: []};
    this._renderRingtones();
    try {
      const media = await this._hass.callWS({type: "media_source/browse_media", media_content_id: folder});
      if (this._ringtoneBrowse !== browse) return;
      browse.items = (media.children || []).filter(item =>
        item.media_content_id?.startsWith("media-source://media_source/") &&
        (item.can_expand || (item.can_play && item.media_content_type?.startsWith("audio/"))));
    } catch (_) {
      if (this._ringtoneBrowse !== browse) return;
      browse.unavailable = true;
    }
    this._renderRingtones();
  }

  _renderRingtones() {
    const select = this._els?.ringtoneSource;
    const browse = this._ringtoneBrowse;
    if (!select || !browse) return;
    const options = [new Option(this._t("Built-in ringtone"), "")];
    if (this._ringtoneMedia && !browse.items.some(item => item.media_content_id === this._ringtoneMedia)) {
      options.push(new Option(this._ringtoneMedia.split("/").at(-1), this._ringtoneMedia));
    }
    if (browse.parents.length) options.push(new Option(this._t("Parent folder"), "parent"));
    for (const item of browse.items) {
      options.push(new Option(item.title + (item.can_expand ? "/" : ""), item.media_content_id));
    }
    if (browse.unavailable) {
      const note = new Option(this._t("Media unavailable"), "unavailable");
      note.disabled = true;
      options.push(note);
    }
    select.replaceChildren(...options);
    select.value = this._ringtoneMedia;
  }

  _toggleRingtone() {
    this._settingsOpen = true;
    this._ringtoneEnabled = !this._ringtoneEnabled;
    this._saveBrowserPreference("voip_ringtone", String(this._ringtoneEnabled));
    if (this._ringtoneEnabled) voipStackEngine.unlockRingtone();
    this._syncRingtoneRequest(this._getEspState());
    this._render();
  }

  _toggleMicrophoneAntiAlias() {
    this._settingsOpen = true;
    this._micAntiAliasEnabled = !this._micAntiAliasEnabled;
    this._saveBrowserPreference("voip_microphone_anti_alias", String(this._micAntiAliasEnabled));
    this._render();
  }

  _videoCameraPendingMatches(pending) {
    const snapshot = this._accountSnapshot || {};
    return this._isSipAccountMode() && pending.lifecycle === this._lifecycleGeneration &&
      pending.deviceId === this._accountServiceScope().device_id &&
      pending.endpointId === this._getAccountEndpointId() &&
      pending.callId === this._sessionCallId() && pending.generation === Number(snapshot.generation || 0) &&
      (!pending.established || isEstablishedCallState(snapshot.state));
  }

  _videoCameraControlState() {
    const snapshot = this._accountSnapshot || {};
    const mediaEffective = ["idle", "unavailable"].includes(snapshot.state) ? null
      : voipStackEngine.videoCameraEnabledFor?.(this._getAccountEndpointId(), this._sessionCallId());
    const effective = mediaEffective ?? voipStackEngine.cameraSendPreference();
    const pending = this._videoCameraPending;
    if (pending) {
      if (!this._videoCameraPendingMatches(pending)) this._videoCameraPending = null;
      else {
        // A later controller can supersede this UI request. Same-state
        // camera updates deliberately do not advance call sequence/revision.
        if (pending.confirmed && this._accountStateEpoch > pending.confirmationEpoch &&
            snapshot.video_requested !== pending.next) {
          pending.superseded = true;
        }
        const acknowledged = pending.appliesToCall
          ? pending.rejected || pending.superseded || mediaEffective === pending.next ||
            (pending.confirmed && !pending.next && !snapshot.video_active && mediaEffective == null)
          : pending.superseded || voipStackEngine.cameraSendPreference() === pending.next;
        if (pending.settled && acknowledged) this._videoCameraPending = null;
      }
    }
    return {pending: this._videoCameraPending, value: this._videoCameraPending?.next ?? effective};
  }

  async _toggleVideoCamera(enabled) {
    this._settingsOpen = true;
    const next = Boolean(enabled);
    if (!this._isSipAccountMode()) {
      if (!this._videoSendSwitchEntityId) return;
      this._render();
      try {
        await this._setSwitchEntity(this._videoSendSwitchEntityId, next);
      } catch (err) {
        this._showError(err.message || String(err));
      }
      this._render();
      return;
    }
    if (this._videoCameraControlState().pending) return;
    const scope = this._accountServiceScope();
    if (!scope.device_id) return;
    const snapshot = this._accountSnapshot || {};
    const requestScope = this._accountRequestScope();
    const pending = this._videoCameraPending = {
      next, deviceId: scope.device_id, endpointId: this._getAccountEndpointId(),
      callId: this._sessionCallId(), generation: Number(snapshot.generation || 0),
      lifecycle: this._lifecycleGeneration, established: isEstablishedCallState(snapshot.state),
      appliesToCall: snapshot.state === "in_call" && snapshot.media_owner !== "other", settled: false,
    };
    const current = () => this._videoCameraPending === pending && this._videoCameraPendingMatches(pending);
    this._render();
    try {
      if (next) {
        const permitted = await voipStackEngine.prepareVideoCameraPermission({endpointId: pending.endpointId});
        if (!current()) return;
        if (!permitted) throw new Error("Browser camera access was not granted.");
        // Save availability page-wide for the existing auto-answer preflight.
        voipStackEngine.recordAutoAnswerMedia("video", true);
      }
      if (!current()) return;
      if (!pending.appliesToCall) {
        voipStackEngine.setCameraSendPreference(next);
        this._videoCameraPending = null;
        return;
      }
      await this._hass.callService("voip_stack", "set_send_video", {
        ...scope, send_video: next, media_client_id: voipStackEngine.mediaClientId,
        ...(pending.appliesToCall ? {call_id: pending.callId,
          ...(pending.generation > 0 ? {expected_generation: pending.generation} : {})} : {}),
      });
      if (!current()) return;
      pending.settled = true;
      const acknowledged = pending.appliesToCall
        ? voipStackEngine.videoCameraEnabledFor?.(pending.endpointId, pending.callId) === next
        : voipStackEngine.cameraSendPreference() === next;
      if (!acknowledged) {
        // One read after our RPC correlates negative outcomes, including an
        // identical retry rejection. Preference pushes and old rejections
        // while the RPC is running cannot acknowledge this operation.
        const epoch = this._accountStateEpoch;
        const result = await voipStackEngine.readAccountState(requestScope);
        if (!current()) return;
        pending.confirmed = true;
        pending.confirmationEpoch = this._accountStateEpoch;
        const sameCall = this._accountSnapshotMatches(result) && result.call_id === pending.callId &&
          Number(result.generation || 0) === pending.generation;
        pending.superseded = !sameCall ||
          (pending.appliesToCall && result.video_requested !== next);
        if (sameCall) {
          pending.rejected = !!result.video_failure_reason || ["rejected", "degraded"].includes(result.video_status) ||
            (next && (!result.video_negotiated || !["sendonly", "sendrecv"].includes(result.video_direction)));
          if (epoch === this._accountStateEpoch) {
            this._applyAccountSnapshot(result);
          }
        }
      }
      if (current() && !pending.rejected && !pending.superseded) {
        voipStackEngine.setCameraSendPreference(next);
      }
    } catch (err) {
      if (current()) {
        this._videoCameraPending = null;
        this._showError(err.message || String(err));
      }
    } finally {
      if (this._videoCameraPending === pending && !current()) this._videoCameraPending = null;
      this._render();
    }
  }

  async _toggleDnd() {
    this._settingsOpen = true;
    const espMode = !this._isSipAccountMode();
    const next = espMode
      ? this._entityState(this._dndSwitchEntityId).toLowerCase() !== "on"
      : !this._accountDnd;
    if (espMode) {
      this._render();
      try {
        await this._setSwitchEntity(this._dndSwitchEntityId, next);
      } catch (err) {
        this._showError(err.message || String(err));
      }
      this._render();
      return;
    }
    this._accountDnd = next;
    this._render();
    try {
      await this._hass.callService("voip_stack", "set_dnd", {
        ...this._accountServiceScope(),
        dnd: next,
      });
      await this._loadAccountState();
    } catch (err) {
      this._accountDnd = !next;
      this._showError(err.message || String(err));
    }
    this._render();
  }

  _populateGroupSuggestions(input, datalist, groups, selected) {
    if (!input) return;
    const current = String(selected || "");
    const options = [...groups];
    const wanted = JSON.stringify(options);
    if (datalist && datalist.dataset.options !== wanted) {
      datalist.replaceChildren(
        ...options.map(name => {
          const option = document.createElement("option");
          option.value = name;
          option.textContent = name;
          return option;
        })
      );
      datalist.dataset.options = wanted;
    }
    if (input.value !== current) input.value = current;
  }

  _routingChoices(entries, self) {
    const choices = [];
    for (const entry of entries) {
      const account = entry.metadata?.endpoint_id;
      const address = (account && entry.metadata?.username) || publicDialTarget(entry);
      if (!address) continue;
      const number = entry.extension || entry.number || entry.metadata?.extension;
      const name = entry.name || address;
      const label = number && number !== name ? name + " (" + number + ")" : name;
      const visible = entry !== self && entry.enabled !== false && entry.metadata?.quick_dial !== false;
      choices.push({label, address, entry, visible, mailbox:false});
      if (!account) continue;
      const box = entry === self ? this._phoneMailbox() : voipStackEngine.phoneStateFor(account)?.mailbox;
      choices.push({label:this._t("Voicemail for {name}").replace("{name}", () => label),
        address, entry, visible:!!box?.enabled, mailbox:true});
    }
    return choices;
  }

  _routingLabel(rule, choices) {
    if (rule?.kind === "mobile") return this._t("Mobile");
    const target = rule?.target || "";
    if (!target) return "";
    const mailbox = rule.kind === "voicemail";
    const matching = choices.filter(item => item.mailbox === mailbox);
    const choice = matching.find(item => item.entry.metadata?.endpoint_id === target) ||
      matching.find(item => item.address === target);
    return choice?.label || (mailbox ? this._t("Voicemail for {name}").replace("{name}", () => target) : target);
  }

  _routingSelection(value, mailbox, offered) {
    const text = String(value || "").trim();
    const matches = (this._routingOptions || []).filter(item => item.label === text && item.visible);
    // Never submit an obsolete display label as a literal SIP destination.
    if (matches.length > 1 || (offered && (matches[0]?.address !== offered.address ||
        matches[0]?.mailbox !== offered.mailbox))) {
      this._showError("Choose a unique destination from the current list.");
      return null;
    }
    const selected = matches[0];
    const address = selected?.address || text;
    if (!mailbox && !selected?.mailbox && address && this._routingSelf &&
        [this._routingSelf.name, this._routingSelf.extension, publicDialTarget(this._routingSelf)]
          .some(alias => alias && this._samePeerName(alias, address))) {
      this._showError("A phone cannot forward to itself. Select its voicemail to take a message.");
      return null;
    }
    return {address, mailbox:mailbox || !!selected?.mailbox};
  }

  _renderRoutingControls(showSettingsPanel) {
    const panel = this._els?.routingPanel;
    if (!panel) return;
    const deviceId = this._getConfigDeviceId() || this._accountSnapshot?.device_id;
    panel.hidden = !(showSettingsPanel && deviceId &&
      this._hass?.services?.voip_stack?.set_phone_settings);
    if (panel.hidden) return;
    const entries = this._rosterEntries || [];
    const self = entries.find((entry) => entry.metadata?.device_id === deviceId);
    const policy = self?.metadata?.call_policy || {};
    this._routingSelf = self;
    this._routingOptions = this._routingChoices(entries, self);
    const names = this._routingOptions.filter(item => item.visible).map(item => item.label);
    for (const [field, slot] of [
      ["forward_to", "always"], ["busy_to", "busy"], ["unavailable_to", "unavailable"],
    ]) {
      const controls = this._els.routingControls[field];
      if (!controls) continue;
      controls.input.disabled = !!this._routingSettingsBusy;
      if (this.shadowRoot?.activeElement === controls.input) continue;
      controls.choices = this._routingOptions;
      this._populateGroupSuggestions(controls.input, controls.options, names,
        this._routingLabel(policy[slot], this._routingOptions));
    }
    this._renderRingingControls(deviceId, policy, entries);
    this._renderTrunkPreference(self?.metadata?.call_policy ?? null);
  }

  _renderTrunkPreference(policy) {
    const select = this._els?.trunkSelect;
    if (!select) return;
    if (policy == null) {
      const option = document.createElement("option");
      option.value = "";
      option.textContent = this._t("Loading...");
      select.replaceChildren(option);
      delete select.dataset.options;
      select.value = "";
      select.disabled = true;
      this._els.trunkRow.hidden = false;
      return;
    }
    const choices = Object.values(this._hass?.devices || {}).flatMap((device) => {
      if (device.model !== "SIP trunk" || device.disabled_by) return [];
      const identity = (device.identifiers || []).find(([domain, value]) =>
        domain === "voip_stack" && String(value).startsWith("trunk:"));
      return identity ? [{ value: identity[1].slice(6), label: device.name_by_user || device.name }] : [];
    }).sort((a, b) => String(a.label).localeCompare(String(b.label)));
    const selected = policy.outbound_trunk_id || "";
    this._els.trunkRow.hidden = !choices.length && !selected;
    choices.unshift({ value: "", label: this._t("Use default trunk") });
    if (selected && !choices.some((item) => item.value === selected)) {
      choices.push({ value: selected, label: this._t("Unavailable trunk") });
    }
    const signature = JSON.stringify(choices);
    if (select.dataset.options !== signature) {
      select.replaceChildren(...choices.map(({ value, label }) => {
        const option = document.createElement("option");
        option.value = value;
        option.textContent = label;
        return option;
      }));
      select.dataset.options = signature;
    }
    select.value = selected;
    select.disabled = !!this._routingSettingsBusy;
  }

  _renderRingingControls(deviceId, policy, entries) {
    const controls = this._els?.ringingControls;
    if (!controls) return;
    if (this._ringingDraft?.deviceId !== deviceId) {
      this._ringingDraft = null;
      this._savedRingingDraft = null;
    }
    const target = policy.no_answer?.target || "";
    const destination = target && entries.find((entry) => entry.metadata?.endpoint_id === target);
    const choices = this._routingOptions || this._routingChoices(entries,
      entries.find(entry => entry.metadata?.device_id === deviceId));
    const label = policy.no_answer?.kind === "mobile" ? "" : this._routingLabel(policy.no_answer, choices);
    if (this._ringingDraft?.timingOnly) {
      // Keep another editor's destination when only the timer changed.
      this._ringingDraft.action = policy.no_answer?.kind === "contact" ? "forward" : (policy.no_answer?.kind || "none");
      this._ringingDraft.destination = label;
    }
    const saved = this._savedRingingDraft;
    if (saved && this._ringingDraft === saved) {
      const self = entries.find((entry) => entry.metadata?.device_id === deviceId);
      const requested = String(saved.destination || "").trim();
      const sameTarget = ["none", "hangup", "mobile"].includes(saved.action) ||
        (saved.action === "voicemail" && !requested
          ? target === self?.metadata?.endpoint_id
          : requested === target || requested === label || [destination?.name, destination?.id, destination?.extension,
            destination?.metadata?.extension].some(value => value && this._samePeerName(value, requested)));
      const sameAction = saved.action === "none" ? !policy.no_answer :
        policy.no_answer?.kind === (saved.action === "forward" ? "contact" : saved.action);
      const confirmed = (saved.enabled
        ? policy.ringing_timeout != null && Number(policy.ringing_timeout) === Number(saved.seconds)
        : policy.ringing_timeout == null) && (saved.timingOnly || (sameAction && sameTarget));
      if (confirmed) {
        this._ringingDraft = null;
        this._savedRingingDraft = null;
      }
    }
    const draft = this._ringingDraft || {
      enabled: policy.ringing_timeout != null,
      seconds: policy.ringing_timeout ?? "",
      action: policy.no_answer?.kind === "contact" ? "forward" : (policy.no_answer?.kind || "none"),
      destination: label,
    };
    controls.enabled.checked = draft.enabled;
    controls.seconds.value = draft.seconds;
    const mobileOption = Array.from(controls.action.options || []).find((item) => item.value === "mobile");
    if (policy.no_answer?.kind === "mobile" && !mobileOption) {
      const option = document.createElement("option");
      option.value = "mobile";
      option.textContent = this._t("Mobile");
      controls.action.appendChild(option);
    } else if (policy.no_answer?.kind !== "mobile" && mobileOption) {
      mobileOption.remove();
    }
    controls.action.value = draft.action;
    const mailboxOption = Array.from(controls.action.options || []).find((option) => option.value === "voicemail");
    const mailboxes = choices.filter(item => item.visible && item.mailbox);
    if (mailboxOption) mailboxOption.disabled = !this._phoneMailbox().available && !mailboxes.length;
    this._populateGroupSuggestions(controls.destination, controls.options,
      (draft.action === "voicemail" ? mailboxes : choices.filter(item => item.visible)).map(item => item.label),
      draft.destination);
    controls.secondsRow.hidden = !draft.enabled;
    controls.actionRow.hidden = false;
    controls.destinationRow.hidden = !["forward", "voicemail"].includes(draft.action);
    if (controls.actionRow.firstElementChild) {
      controls.actionRow.firstElementChild.textContent = this._t("After timeout");
    }
    if (controls.destinationRow.firstElementChild) {
      controls.destinationRow.firstElementChild.textContent = this._t(draft.action === "voicemail" ? "Mailbox" : "Forward to");
    }
    controls.destination.placeholder = this._t(draft.action === "voicemail" ? "This phone's mailbox" : "Disabled");
    for (const field of ["enabled", "seconds", "action", "destination"]) {
      controls[field].disabled = !!this._routingSettingsBusy;
    }
    controls.save.disabled = !!this._routingSettingsBusy || !this._ringingDraft;
  }

  _editRingingPolicy(field) {
    const controls = this._els?.ringingControls;
    if (!controls) return;
    const timingOnly = (field === "enabled" || field === "seconds") &&
      (this._ringingDraft?.timingOnly || controls.action.value === "mobile" ||
        (!this._ringingDraft && controls.action.value === "voicemail"));
    const selection = this._routingOptions?.find(item => item.visible && item.label === controls.destination.value);
    this._ringingDraft = {
      timingOnly,
      deviceId: this._getConfigDeviceId() || this._accountSnapshot?.device_id,
      enabled: controls.enabled.checked,
      seconds: controls.seconds.value,
      action: field === "destination" && selection?.mailbox ? "voicemail" : controls.action.value,
      destination: field === "action" ? "" : controls.destination.value,
      offered: field === "destination" ? selection : field === "action" ? null : this._ringingDraft?.offered,
    };
    this._render();
  }

  async _saveRingingPolicy() {
    const draft = this._ringingDraft;
    if (!draft?.deviceId || this._routingSettingsBusy) return;
    const data = { device_id: draft.deviceId, ringing_timeout: null };
    if (draft.enabled) {
      const seconds = Number(draft.seconds);
      if (draft.seconds === "" || !Number.isFinite(seconds) || seconds < 0 || seconds > 3600) {
        this._showError("Choose a ringing duration. Zero means unlimited.");
        return;
      }
      data.ringing_timeout = seconds;
    }
    if (!["none", "hangup", "forward", "voicemail", "mobile"].includes(draft.action)) {
      this._showError("Choose a no-answer action.");
      return;
    }
    // Keep an admin-selected mobile reference private while editing the timeout.
    if (!draft.timingOnly && draft.action !== "mobile") data.no_answer_action = draft.action;
    if (!draft.timingOnly && ["forward", "voicemail"].includes(draft.action)) {
      const selected = this._routingSelection(draft.destination, draft.action === "voicemail", draft.offered);
      if (!selected) return;
      data.no_answer_to = selected.address;
      if (!data.no_answer_to && draft.action === "forward") {
        this._showError("Select a no-answer destination.");
        return;
      }
    }
    this._routingSettingsBusy = true;
    this._errorMsg = "";
    this._render();
    try {
      await this._hass.callService("voip_stack", "set_phone_settings", data);
      // Service completion can precede the matching phonebook state event.
      if (this._ringingDraft === draft) this._savedRingingDraft = draft;
    } catch (err) {
      this._showError(err.message || String(err));
    } finally {
      this._routingSettingsBusy = false;
      this._render();
    }
  }

  async _setPhoneRouting(field, value) {
    const deviceId = this._getConfigDeviceId() || this._accountSnapshot?.device_id;
    if (!deviceId || this._routingSettingsBusy) return;
    if (field.endsWith("_to")) {
      const offered = this._els?.routingControls?.[field]?.choices?.find(item => item.visible && item.label === value);
      const selected = this._routingSelection(value, false, offered);
      if (!selected) return;
      if (selected.mailbox) field = field.replace(/_to$/, "_mailbox");
      value = selected.address;
    }
    this._routingSettingsBusy = true;
    this._errorMsg = "";
    this._render();
    try {
      await this._hass.callService("voip_stack", "set_phone_settings", {
        device_id: deviceId, [field]: String(value || "").trim(),
      });
    } catch (err) {
      this._showError(err.message || String(err));
    } finally {
      this._routingSettingsBusy = false;
      this._render();
    }
  }

  _renderGroupControls() {
    const els = this._els || {};
    const accountMode = this._isSipAccountMode();
    const extension = accountMode ? this._accountExtension : this._entityState(this._extensionTextEntityId);
    const membership = this._membershipSnapshot();
    const groups = membership?.groups || membership || {};
    const conferenceGroup = groups.conference_group || "";
    const conferenceRing = !!groups.conference_ring;
    if (els.extensionRow) els.extensionRow.hidden = !accountMode && !this._extensionTextEntityId;
    if (els.extensionInput) {
      els.extensionInput.disabled = !accountMode && !this._extensionTextEntityId;
      if (els.extensionInput.value !== extension) els.extensionInput.value = extension;
    }
    this._renderQueueStates();
    this._renderMembershipChoices();
    if (els.conferenceRingCheckbox) {
      els.conferenceRingCheckbox.checked = conferenceRing;
      els.conferenceRingCheckbox.disabled = !conferenceGroup || this._routingSettingsBusy
        || !this._hass?.services?.voip_stack?.set_account_settings;
    }
  }

  _membershipSnapshot() {
    return this._isSipAccountMode() ? this._accountSnapshot
      : voipStackEngine.phoneStateFor("", this._getConfigDeviceId());
  }

  _renderMembershipChoices() {
    const snapshot = this._membershipSnapshot();
    let missingGroups = false, missingPaging = false;
    const emptyText = {ring_group:"No ring groups available", queues:"No queues available",
      conference_group:"No conference groups available", paging_groups:"No paging groups available"};
    for (const [field, controls] of Object.entries(this._els?.membershipControls || {})) {
      const paging = field === "paging_groups";
      const service = field === "queues" ? "set_phone_queues" : "set_phone_memberships";
      controls.row.hidden = !snapshot || !this._hass?.services?.voip_stack?.[service]
        || (paging && this._hass?.user?.is_admin !== true);
      if (controls.row.hidden) continue;
      const value = ["ring_group", "conference_group"].includes(field)
        ? snapshot.groups?.[field] ?? snapshot[field] : snapshot[field];
      const saved = Array.isArray(value) ? value : String(value || "").split(",").map(name => name.trim()).filter(Boolean);
      const choices = new Map();
      for (const entry of this._rosterEntries || []) {
        const metadata = entry.metadata || {};
        if (paging ? metadata.virtual_endpoint !== "paging" || !metadata.paging_group_id
          : field === "queues" ? metadata.virtual_endpoint !== "queue" && metadata.group_type !== "queue"
            : metadata.group_type !== (field === "conference_group" ? "conference" : "ring")) continue;
        const name = publicDisplayName(entry);
        const id = paging ? String(metadata.paging_group_id)
          : ["ring_group", "conference_group"].includes(field) && metadata.group_id ? String(metadata.group_id) : name;
        if (id) choices.set(id, { id, name });
      }
      const byName = new Map();
      for (const choice of choices.values()) {
        byName.set(choice.name, byName.has(choice.name) && byName.get(choice.name) !== choice.id ? null : choice.id);
      }
      const selected = new Set(saved.map(value => choices.has(value) ? value : byName.get(value) || value));
      // The shared rows alone may omit an existing account-only membership.
      const incomplete = this._directoryVersion != null && !this._directoryScope?.ready &&
        [...selected].some(id => !choices.has(id));
      const sorted = [...choices.values()].sort((a, b) => a.name.localeCompare(b.name));
      controls.root.hidden = !sorted.length;
      controls.empty.hidden = !!sorted.length;
      if (paging) this._els.pagingGroupHint.hidden = !sorted.length;
      if (field === "conference_group") this._els.conferenceRingRow.hidden = !sorted.length;
      if (!sorted.length) {
        const unavailable = selected.size || (this._directoryVersion != null && !this._directoryScope?.ready);
        controls.empty.textContent = this._t(unavailable ? "Unavailable" : emptyText[field]);
        controls.root.open = false;
        if (!unavailable) {
          if (paging) missingPaging = true;
          else missingGroups = true;
        }
      }
      const signature = JSON.stringify(sorted);
      if (controls.options.dataset.options !== signature) {
        controls.options.replaceChildren(...sorted.map(choice => {
          const label = document.createElement("label");
          const checkbox = document.createElement("input");
          checkbox.type = "checkbox";
          checkbox.value = choice.id;
          label.append(checkbox, document.createTextNode(choice.name));
          return label;
        }));
        controls.options.dataset.options = signature;
      }
      for (const checkbox of controls.options.querySelectorAll("input")) {
        checkbox.disabled = incomplete;
        if (!this._routingSettingsBusy) checkbox.checked = selected.has(checkbox.value);
      }
      controls.root.setAttribute("aria-busy", this._routingSettingsBusy ? "true" : "false");
      controls.summary.textContent = incomplete ? this._t("Unavailable") :
        sorted.filter(choice => selected.has(choice.id)).map(choice => choice.name).join(", ")
        || this._t(field === "queues" ? "Choose queues" : "Choose groups");
    }
    const setup = this._els.groupSetup;
    setup.hidden = this._hass?.user?.is_admin !== true || !(missingGroups || missingPaging);
    if (!setup.hidden) {
      const action = missingGroups && missingPaging ? "Choose Add ring group or queue, or Add paging group."
        : missingGroups ? "Choose Add ring group or queue." : "Choose Add paging group.";
      setup.lastElementChild.textContent = " · " + this._t(action);
    }
  }

  _renderQueueStates() {
    const container = this._els?.queueStates;
    if (!container) return;
    const snapshot = this._isSipAccountMode() ? this._accountSnapshot
      : voipStackEngine.phoneStateFor("", this._getConfigDeviceId());
    const states = Array.isArray(snapshot?.queue_states) ? snapshot.queue_states : [];
    container.hidden = !states.length;
    // Keep an open native selector intact across unrelated phone events.
    const signature = JSON.stringify([snapshot?.endpoint_id, states, !!this._routingSettingsBusy,
      !!this._hass?.services?.voip_stack?.set_queue_agent_state, this._hass?.language]);
    if (container.dataset.signature === signature) return;
    container.dataset.signature = signature;
    container.replaceChildren();
    if (!states.length) return;
    const heading = document.createElement("strong");
    heading.textContent = this._t("Your status in each queue");
    container.appendChild(heading);
    for (const queue of states) {
      const row = document.createElement("div");
      row.className = "account-group-row";
      const label = document.createElement("span");
      label.textContent = String(queue.name || "");
      const reasons = Array.isArray(queue.unavailable_reasons) ? queue.unavailable_reasons : [];
      const reasonLabels = {queue_disabled: "Disabled", paused: "Paused", logged_out: "Logged out",
        offline: "Offline", dnd: "Do not disturb", busy: "Busy", reserved: "Reserved", wrap_up: "Wrap-up"};
      const reason = reasons.find(value => value !== queue.state);
      if (reason) label.textContent += ` · ${this._t(reasonLabels[reason] || reason)}`;
      label.title = [reasons.join(", "), queue.pause_reason,
        queue.wrap_up_remaining > 0 ? `${this._t("Wrap-up")}: ${Math.ceil(queue.wrap_up_remaining)}s` : "",
        queue.reserved_queue_id ? `${this._t("Reserved")}: ${queue.reserved_queue_id}` : "",
        queue.consecutive_misses > 0 ? `${this._t("Unanswered")}: ${queue.consecutive_misses}` : ""].filter(Boolean).join(" · ");
      const select = document.createElement("select");
      select.setAttribute("aria-label", String(queue.name || ""));
      for (const [state, text] of [["available", "Logged in"], ["paused", "Paused"], ["logged_out", "Signed out"]]) {
        const option = document.createElement("option");
        option.value = state;
        option.textContent = this._t(text);
        select.appendChild(option);
      }
      select.value = queue.state;
      select.disabled = !!this._routingSettingsBusy || !this._hass?.services?.voip_stack?.set_queue_agent_state;
      select.onchange = () => {
        if (container.contains(select)) this._setQueueAgentState(queue.queue_id, select.value);
      };
      row.append(label, select);
      container.appendChild(row);
    }
  }

  async _setQueueAgentState(queue, state) {
    const phone = this._isSipAccountMode() ? this._getAccountEndpointId() : this._getConfigDeviceId();
    if (!phone || this._routingSettingsBusy) return;
    this._routingSettingsBusy = true;
    this._render();
    try {
      await this._hass.callService("voip_stack", "set_queue_agent_state", { queue, phone, state });
      if (this._isSipAccountMode()) await this._loadAccountState();
    } catch (err) { this._showError(err.message || String(err)); }
    finally { this._routingSettingsBusy = false; this._render(); }
  }

  async _setGroupSetting(key, value) {
    if (!["queues", "ring_group", "conference_group", "paging_groups", "conference_ring"].includes(key)) return;
    if (this._routingSettingsBusy || (key === "paging_groups" &&
        (this._hass?.user?.is_admin !== true || !this._membershipSnapshot()))) return;
    const phone = this._isSipAccountMode() ? this._getAccountEndpointId() : this._getConfigDeviceId();
    if (!phone) return;
    this._routingSettingsBusy = true;
    this._settingsOpen = true;
    this._render();
    try {
      if (key === "conference_ring") {
        await this._hass.callService("voip_stack", "set_account_settings", {
          ...this._accountServiceScope(), conference_ring: !!value,
        });
      } else {
        await this._hass.callService("voip_stack", key === "queues" ? "set_phone_queues" : "set_phone_memberships",
          key === "queues" ? { phone, queues: value } : { phone, field: key, value });
      }
      if (this._isSipAccountMode()) await this._loadAccountState();
    } catch (err) { this._showError(err.message || String(err)); }
    finally { this._routingSettingsBusy = false; this._render(); }
  }

  async _setExtensionSetting(value) {
    if (this._isSipAccountMode()) {
      await this._setAccountSettings({ extension: value });
      return;
    }
    this._settingsOpen = true;
    try {
      await this._setTextEntity(this._extensionTextEntityId, value);
    } catch (err) {
      this._showError(err.message || String(err));
    }
    this._render();
  }

  async _setAccountSettings(patch) {
    if (!this._isSipAccountMode() || !this._hass?.connection) return;
    if (!this._canConfigureAccount()) {
      this._showError("Administrator privileges are required to configure this phone.");
      return;
    }
    this._settingsOpen = true;
    const previousExtension = this._accountExtension;
    const previousGroups = { ...this._accountGroups };
    if (Object.prototype.hasOwnProperty.call(patch, "extension")) {
      this._accountExtension = String(patch.extension || "").trim();
    }
    const { extension: _extension, ...groupPatch } = patch;
    this._accountGroups = { ...previousGroups, ...groupPatch };
    if (!this._accountGroups.conference_group) this._accountGroups.conference_ring = false;
    this._render();
    try {
      await this._hass.callService("voip_stack", "set_account_settings", {
        ...this._accountServiceScope(),
        ...patch,
      });
      await this._loadAccountState();
    } catch (err) {
      this._accountExtension = previousExtension;
      this._accountGroups = previousGroups;
      this._showError(err.message || String(err));
    }
    this._render();
  }

  async _loadAccountState() {
    if (!this._hass?.connection || this._accountStateLoading) return;
    const connection = this._hass.connection;
    const requestEpoch = this._accountStateEpoch;
    const lifecycleGeneration = this._lifecycleGeneration;
    this._accountStateLoading = true;
    try {
      const result = await voipStackEngine.readAccountState(this._accountRequestScope());
      if (!this._isSipAccountMode() || this._hass?.connection !== connection) return;
      if (lifecycleGeneration !== this._lifecycleGeneration) return;
      if (this._accountStateEpoch !== requestEpoch) return;
      const snapshot = result || { state: "idle" };
      if (!this._accountSnapshotMatches(snapshot)) return;
      if (!this._applyAccountSnapshot(snapshot)) return;
      // The query can finish before the subscription's first event. The page
      // owner needs the same resolved identity while setup outlives this view.
      // The WebSocket subscription can publish its initial state before HA
      // recreates this card. A direct state load must therefore drive the same
      // media attachment path, especially after an in-call page reload.
      this._ensureBrowserAudioPath(this._accountSnapshot || snapshot);
      this._accountStateLoaded = true;
    } catch (err) {
      if (!this._isUnknownCommandError(err)) console.warn("voip: failed loading account state", err);
    } finally {
      this._accountStateLoading = false;
      this._render();
    }
  }

  async _getDeviceInfo() {
    try {
      if (this._isSipAccountMode()) {
        const scope = this._accountRequestScope();
        return {
          ...scope,
          device_id: scope.device_id || "",
          name: this._getHaName(),
          audio_mode: "full_duplex",
          browser_client: true,
        };
      }
      const expectedSelector = this._getConfigSelector();
      const result = await this._hass.connection.sendMessagePromise({
        type: "voip_stack/resolve_device",
        device_id: expectedSelector,
      });
      if (this._isSipAccountMode() || expectedSelector !== this._getConfigSelector()) return null;
      if (result?.device?.device_id) this._resolvedDeviceId = result.device.device_id;
      return result?.device || null;
    } catch (err) {
      if (!this._isUnknownCommandError(err)) console.error("Failed to get device info:", err);
    }
    return null;
  }

  _showError(msg) {
    this._errorMsg = msg || "";
    this._renderCardError();
  }

  _renderCardError() {
    if (!this._els?.err) return;
    const blocked = this.wantsRingtoneGesture() && voipStackEngine.ringtoneBlocked?.(this._ringtoneRequestKey);
    this._els.err.textContent = this._t(this._errorMsg ||
      (blocked ? "The browser blocked the ringtone. Tap the page or press a key to enable it." : ""));
  }

  getGridOptions() {
    if (this._isRemote()) return {columns:12,rows:8,min_columns:5,min_rows:5};
    return this._isPhonebookMode()
      ? { columns: 12, rows: 7, min_columns: 4, min_rows: 3, max_rows: 8 }
      : { columns: 12, rows: 7, min_columns: 6, min_rows: 4, max_rows: 8 };
  }

  getCardSize() { return 7; }

  static async getConfigElement() {
    await import(`./voip-stack-card-editor.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`);
    return document.createElement("voip-stack-card-editor");
  }

  static getStubConfig() {
    return {};
  }
}

// Idempotent define so HMR / re-installs don't throw.
if (!customElements.get("voip-stack-card")) {
  customElements.define("voip-stack-card", VoipStackCard);
  console.info(`VOIP STACK CARD ${VOIP_STACK_CARD_VERSION} (build ${VOIP_STACK_MODULE_VERSION})`);
}

// The dashboard remains available from this resource, but its optional editor
// must not hold an incoming-call card behind another network/module chain.
(async () => {
  await import(`./voip-stack-dashboard-card.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`);
})().catch((error) => _voip_log.error("VoIP Stack dashboard card could not load", error));

window.customCards = window.customCards || [];
if (!window.customCards.some(card => card.type === "voip-stack-card")) {
  window.customCards.push({
    type: "voip-stack-card",
    name: "VoIP Stack Card",
    description: "ESP SIP phone mirror and SIP account controls",
    preview: true,
    getEntitySuggestion: (hass, entityId) => {
      const registryEntry = hass?.entities?.[entityId];
      const state = hass?.states?.[entityId];
      const deviceId = String(registryEntry?.device_id || "").trim();
      const device = deviceId ? hass?.devices?.[deviceId] : null;
      const deviceModel = String(device?.model || "").trim().toLowerCase();
      const endpointId = String(state?.attributes?.endpoint_id || "").trim();
      let endpointKind = String(state?.attributes?.endpoint_kind || "")
        .trim()
        .toLowerCase();
      const isPrimaryPhoneSensor =
        registryEntry?.translation_key === "phone_endpoint_call_state";
      // The migrated default browser phone predates translated per-phone
      // entities. Its call-state sensor has no translation_key, so recognise
      // only the fully-qualified combination observed in HA's registries.
      const isDefaultBrowserCallState =
        !registryEntry?.translation_key &&
        endpointKind === "browser" &&
        !!endpointId &&
        deviceModel === LEGACY_ACCOUNT_DEVICE_MODEL;
      if (
        !String(entityId || "").startsWith("sensor.") ||
        registryEntry?.platform !== "voip_stack" ||
        !deviceId ||
        (!isPrimaryPhoneSensor && !isDefaultBrowserCallState)
      ) return null;

      // A freshly-created entity can still be unavailable when the picker is
      // opened. Infer only device models whose meaning is unambiguous; never
      // perform a WebSocket lookup from this synchronous picker callback.
      if (!endpointKind) {
        if (deviceModel === LEGACY_ACCOUNT_DEVICE_MODEL) endpointKind = "browser";
        else if (deviceModel === "sip account") endpointKind = "sip_account";
        else if (deviceModel) endpointKind = "esphome";
      }
      if (!["browser", "esphome"].includes(endpointKind)) return null;
      return {
        config: {
          type: "custom:voip-stack-card",
          mode: endpointKind === "browser" ? "sip_account": "esp_mirror",
          device_id: deviceId,
        },
      };
    },
  });
}
