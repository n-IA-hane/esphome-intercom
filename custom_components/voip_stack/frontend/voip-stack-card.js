/**
 * VoIP Stack Card
 *
 * ESP cards mirror the ESPHome phone entities and send only button/contact
 * commands. HA softphone cards mirror backend-pushed SIP session state and own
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
    audioModeLabel,
    availableQueueNames,
    queueDeclarationText,
    isPagingAutoAnswer,
    isEstablishedCallState,
    hasAttachableCallMedia,
    phoneCallPresentation,
    softphoneOutgoingVideoIntent,
    formatListFromMetadata,
    formatCallDuration,
    formatDurationSeconds,
    formatEndReason,
    formatKnownReason,
    formatVideoFailureReason,
    normaliseAudioMode,
    normaliseCardConfig,
    supportsHaClient,
    normaliseTransport,
    mirroredEndpointPeerLabel,
    reasonKey,
    softphoneSnapshotSupersedes,
    targetFromRosterEntry,
    publicDialTarget,
    publicDisplayName,
    terminalPeerLabel,
  },
  { buildMainCardSkeleton, buildUnconfiguredCardSkeleton },
] = await Promise.all([
  import(`./voip-stack-entity-ids.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
  import(`./voip-stack-i18n.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
  import(`./voip-stack-engine.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
  import(`./voip-stack-card-model.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
  import(`./voip-stack-card-view.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
  import(`./voip-phonebook-card.js?v=${encodeURIComponent(VOIP_STACK_MODULE_VERSION)}`),
]);
const HANGUP_SERVICE_TIMEOUT_MS = 3000;

function settleServiceWithin(promise, timeoutMs, timeoutMessage) {
  let timer;
  const schedule = globalThis.setTimeout || globalThis.window?.setTimeout;
  const cancel = globalThis.clearTimeout || globalThis.window?.clearTimeout;
  if (!schedule) return Promise.resolve(promise);
  return Promise.race([
    Promise.resolve(promise),
    new Promise((_, reject) => {
      timer = schedule(
        () => reject(new Error(timeoutMessage)),
        timeoutMs,
      );
    }),
  ]).finally(() => {
    if (timer && cancel) cancel(timer);
  });
}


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
    this._softphoneSnapshot = null;
    this._mailboxOpen = false;
    this._mailboxMessages = [];
    this._mailboxBusy = false;
    this._mailboxCallId = "";
    this._mailboxOffset = 0;
    this._mailboxTotal = 0;
    this._mailboxRequest = 0;
    this._activeSessionDeviceId = null;
    this._softphoneDnd = false;
    this._softphoneExtension = "";
    this._softphoneGroups = { ring_group: "", conference_group: "", conference_ring: false };
    this._softphoneDestination = "";
    this._legacySoftphoneTargetId = "";
    this._softphoneKeypadOpen = false;
    this._softphoneManualTarget = "";
    this._mirrorKeypadOpen = false;
    this._mirrorManualTarget = "";
    this._lastKnownMirrorDestination = "";
    this._mirroredConnectedPeer = "";
    this._softphoneStateLoaded = false;
    this._softphoneStateLoading = false;
    this._softphoneStateEpoch = 0;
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
    this._rosterSourceKey = null;
    this._softphoneTargetOptionsKey = null;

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
    this._ringGroupsTextEntityId = null;
    this._queuesTextEntityId = null;
    this._conferenceGroupsTextEntityId = null;
    this._extensionTextEntityId = null;
    this._conferenceRingSwitchEntityId = null;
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
    // reason text sensor. HA softphone cards render terminal data directly
    // from the backend snapshot pushed on the event bus.
    this._lastEndInfo = null;          // {peer, reason, until_ms} | null
    this._lastSoftphoneTerminalKey = "";
    this._lastEndClearTimer = null;
    this._videoDurationTimer = null;
    this._unsubCallEvents = null;
    this._unsubSoftphoneState = null;
    this._unsubDestinationStates = null;

    // Static skeleton: built once per mode, then mutated via textContent/
    // hidden/className. Eliminates innerHTML interpolation of untrusted
    // strings (peer, destination, caller, decline reason).
    this._els = null;
    this._skeletonMode = null;  // 'main' | 'unconfigured' | null
    this._engineListener = () => {
      if (this._isSoftphoneController()) {
        const snapshot = this._softphoneSnapshot || {};
        this._ensureHaSoftphoneAudioPath(snapshot);
        // Any change to the phone state may need an Auto Answer media check,
        // and may be an incoming call to auto-answer. This card may have now
        // become the phone's controller.
        this._checkAutoAnswerMedia(snapshot);
        this._maybeAutoAnswer(snapshot);
      }
      this._render();
    };
    this._engineErrorListener = (event) => {
      if (!this._isHaSoftphoneMode() || !this._isSoftphoneController()) return;
      const endpointId = this._getSoftphoneEndpointId();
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
        !this._isHaSoftphoneMode() ||
        detail.endpoint_id !== this._getSoftphoneEndpointId() ||
        detail.call_id !== this._sessionCallId()
      ) return;
      this._applyHangupAudioLevel(detail.level);
    };
    this._browserPreferencesListener = event => {
      if (event.detail !== this._phonePreferenceStorageId()) return;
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
    window.addEventListener("location-changed", this._answerLinkListener);
    window.addEventListener("pageshow", this._answerLinkListener);
    voipStackEngine.addEventListener("state", this._engineListener);
    voipStackEngine.addEventListener("error", this._engineErrorListener);
    voipStackEngine.addEventListener("video-error", this._engineErrorListener);
    voipStackEngine.addEventListener("media-devices", this._mediaDevicesListener);
    voipStackEngine.addEventListener("audio-level", this._audioLevelListener);
    voipStackEngine.addEventListener("phone-preferences", this._browserPreferencesListener);
    void voipStackEngine.refreshMediaDevices?.();
    this._observeLayout();
    if (this._hass) {
      this._subscribeBusEvents();
    }
    this._render();
  }

  disconnectedCallback() {
    this._lifecycleGeneration++;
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
    if (this._unsubSoftphoneState) {
      this._unsubSoftphoneState();
      this._unsubSoftphoneState = null;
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
    voipStackEngine.removeEventListener("phone-preferences", this._browserPreferencesListener);
    voipStackEngine.clearRingtoneRequest(this._ringtoneRequestKey);
    voipStackEngine.releaseVideoCanvas(this);
    voipStackEngine.releaseSoftphoneController(this, this._softphoneRuntimeKey());
    this._clearNativeCameraCard();
  }

  async _subscribeBusEvents() {
    if (!this._isPhonebookMode() && !this._unsubDestinationStates) {
      this._unsubDestinationStates = voipStackEngine.subscribePhoneStates(() => {
        if (this.isConnected) this._render();
      });
    }
    if (this._isHaSoftphoneMode()) {
      if (!this._unsubSoftphoneState) {
        this._unsubSoftphoneState = voipStackEngine.subscribeSoftphoneState(
          (state, context) => this._onSoftphoneState(state, context),
          this._softphoneSelector(),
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
    if (this._isHaSoftphoneMode()) return true;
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
    if (this._isHaSoftphoneMode()) return this._getHaName();
    return this._activeDeviceInfo?.name || this.config?.name || "";
  }

  _onCallEvent(event) {
    if (event?.event_type === "voip_stack.activity") {
      this._phoneActivity = event.data;
      this._render();
      return;
    }
    const scope = (event?.data?.scope || "").toLowerCase();
    if (!this._isHaSoftphoneMode() && scope === "sip_bridge") {
      this._onMirroredBridgeStateEvent(event);
    }
  }

  _onSoftphoneState(state, context = null) {
    if (!this._isHaSoftphoneMode() || !state) return;
    if (!this._softphoneSnapshotMatches(state)) return;
    this._softphoneStateEpoch++;
    if (!this._applySoftphoneSnapshot(state, context)) return;
    this._softphoneStateLoaded = true;
    if (state.kind !== "closed") this._ensureHaSoftphoneAudioPath(state);
    this._render();
  }

  _onMirroredBridgeStateEvent(event) {
    const data = event?.data || {};
    if (!this._eventConcernsThisCard(data)) return;
    const state = String(data.state || data.sip_state || "").toLowerCase();
    this._mirroredCallId = isEstablishedCallState(state) ? String(data.call_id || "") : "";
    this._mirroredCallGeneration = this._mirroredCallId && Number.isSafeInteger(data.generation)
      ? data.generation : 0;
    if (isEstablishedCallState(state) || state === "answering") {
      this._mirroredConnectedPeer = mirroredEndpointPeerLabel(
        data,
        this._cardPeerName(),
      ).trim();
      this._render();
      return;
    }
    if (["calling", "remote_ringing", "ringing", "incoming", "connecting"].includes(state)) {
      this._mirroredConnectedPeer = "";
      return;
    }
    if (!["idle", "busy", "declined", "cancelled", "media_incompatible", "transport_unreachable", "auth_required_unsupported", "error"].includes(state)) return;
    this._mirroredConnectedPeer = "";
    const reason = data.terminal_reason || data.reason || state;
    const peer = mirroredEndpointPeerLabel(data, this._cardPeerName());
    this._captureEndReason("terminal", reason, data.actor || "remote", peer);
    this._render();
  }

  _hasBrowserAudioPath() {
    const id = this._sessionDeviceId();
    const callId = this._sessionCallId();
    const endpointId = this._getSoftphoneEndpointId();
    return voipStackEngine.active &&
      (!endpointId || voipStackEngine.endpointId === endpointId) &&
      (!id || voipStackEngine.deviceId === id) &&
      (!callId || voipStackEngine.callId === callId);
  }

  _ownsSoftphoneMedia(snapshot = this._softphoneSnapshot || {}) {
    if (!this._isHaSoftphoneMode()) return false;
    if (!this._isSoftphoneController()) return false;
    const callId = String(snapshot.call_id || this._sessionCallId() || "");
    return voipStackEngine.ownsSoftphoneSession(callId, this._getSoftphoneEndpointId());
  }

  _softphoneSupportsVideo(snapshot = this._softphoneSnapshot || {}) {
    return Array.isArray(snapshot?.capabilities) &&
      snapshot.capabilities.some((item) => String(item).toLowerCase() === "video");
  }

  _otherPhoneOwnsBrowserMedia() {
    if (!this._isHaSoftphoneMode()) return false;
    const endpointId = this._getSoftphoneEndpointId();
    if (typeof voipStackEngine.hasOwnedSoftphoneSessionForOtherEndpoint === "function") {
      return voipStackEngine.hasOwnedSoftphoneSessionForOtherEndpoint(endpointId);
    }
    return Boolean(
      voipStackEngine.active && endpointId && voipStackEngine.endpointId !== endpointId,
    );
  }

  _isSoftphoneController() {
    return this.isConnected && this._isHaSoftphoneMode() &&
      voipStackEngine.claimSoftphoneController(this, this._softphoneRuntimeKey());
  }

  // Check media access as soon as a card for an auto-answering phone is
  // displayed and it is that phone's controller, so we prompt for approval or
  // detect a missing permission as early as possible rather than wait for a
  // call to find we don't have media permissions to auto-answer.
  _checkAutoAnswerMedia(snapshot = {}) {
    if (snapshot.can_control === false) return;
    const presentation = phoneCallPresentation(snapshot);
    if (snapshot.call_id && !["idle", "unavailable"].includes(snapshot.state) && !presentation.incoming) return;
    if (isPagingAutoAnswer(snapshot)) return;
    if (!this._autoAnswer || !this._isSoftphoneController()) return;
    void voipStackEngine.checkAutoAnswerMedia("audio");
    if (this._wantsAutoAnswerVideo(snapshot)) {
      void voipStackEngine.checkAutoAnswerMedia("video");
    }
  }

  // Whether auto-answer should try to send video. This is decided before a
  // call arrives, so it skips the video_offered check _tryAutoAnswer makes.
  _wantsAutoAnswerVideo(snapshot = this._softphoneSnapshot || {}) {
    return Boolean(
      this._softphoneSupportsVideo(snapshot) &&
      snapshot.video_camera_send_enabled &&
      snapshot.send_video
    );
  }

  // A failed check is otherwise silent until a call rings unanswered, so the
  // card explains why Auto Answer won't work.
  _autoAnswerMediaWarning() {
    if (!this._isHaSoftphoneMode() || !this._autoAnswer) return "";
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

  _maybeAutoAnswer(snapshot = {}) {
    if (snapshot.can_control === false) return;
    if (
      !this._isSoftphoneController() ||
      !phoneCallPresentation(snapshot).incoming ||
      (!this._autoAnswer && !isPagingAutoAnswer(snapshot)) ||
      !snapshot.call_id ||
      this._autoAnswerCallId === snapshot.call_id ||
      this._starting ||
      this._otherPhoneOwnsBrowserMedia()
    ) return;
    this._autoAnswering = true;
    this._autoAnswerCallId = snapshot.call_id;
    this._tryAutoAnswer({ callId: snapshot.call_id });
  }

  _markSoftphoneMediaOwner(callId) {
    const endpointId = this._getSoftphoneEndpointId();
    if (callId) voipStackEngine.claimSoftphoneSession(callId, endpointId);
    else voipStackEngine.releaseSoftphoneSession("", endpointId);
  }

  _cleanupAfterTerminalSession(snapshot = {}) {
    if (!this._isSoftphoneController()) return;
    const terminalCallId = String(snapshot.call_id || "");
    const endpointId = this._getSoftphoneEndpointId();
    const ownedCallId = String(voipStackEngine.softphoneCallIdFor(endpointId) || "");
    // A delayed initial-state read from a card that HA is replacing must not
    // tear down a newer claim, even before its media socket becomes active.
    if (ownedCallId && terminalCallId && terminalCallId !== ownedCallId) return;
    // The WebSocket may have closed first, leaving an inactive engine with the
    // terminal call identity. An anonymous idle cannot identify a new setup.
    if (!voipStackEngine.active && !terminalCallId) return;
    if (!this._autoAnswerCallId || this._autoAnswerCallId === terminalCallId) {
      this._autoAnswering = false;
      this._autoAnswerCallId = "";
    }
    this._starting = false;
    this._stopping = false;
    voipStackEngine.releaseSoftphoneSession(terminalCallId, endpointId);
    if (
      voipStackEngine.endpointId !== endpointId ||
      (terminalCallId && voipStackEngine.callId !== terminalCallId) ||
      this._cleanupTask
    ) return;
    this._cleanupTask = voipStackEngine.close("terminal")
      .catch((err) => console.warn("voip-stack-card: softphone cleanup failed", err))
      .finally(() => {
        this._cleanupTask = null;
        this._render();
      });
  }

  _normaliseSoftphoneSnapshot(payload = {}) {
    const endpointId = String(
      payload.endpoint_id || this._getSoftphoneEndpointId() || "",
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

  _applySoftphoneSnapshot(payload = {}, context = null) {
    const snapshot = this._normaliseSoftphoneSnapshot(payload);
    const current = this._softphoneSnapshot;
    const reconciledIdle = context?.authoritative === true && !this._starting &&
      ["idle", "unavailable"].includes(snapshot.state) &&
      String(context.previousCallId || "") === String(current?.call_id || "");
    if (payload.kind !== "closed" && !reconciledIdle && !softphoneSnapshotSupersedes(current, snapshot)) return false;
    this._softphoneSnapshot = snapshot;
    // HA owns elapsed call time. Continue it locally with a monotonic clock,
    // independent of differences or adjustments to the browser's wall clock.
    const elapsed = snapshot.connected_elapsed;
    const established = ["in_call", "held", "transferring"].includes(snapshot.state);
    if (established && typeof elapsed === "number" && Number.isFinite(elapsed) && elapsed >= 0) {
      this._callDurationAnchor = { elapsed, monotonic: performance.now() };
    } else if (!established || snapshot.call_id !== current?.call_id) {
      this._callDurationAnchor = null;
    }
    const mailboxChanged = ["new", "old", "total"].some(
      key => current?.voicemail?.[key] !== snapshot.voicemail?.[key],
    );
    if (mailboxChanged) this._mailboxRequest++; // Retire lists read before the MWI update.
    if (snapshot.voicemail?.total === 0) {
      this._mailboxOpen = false;
      this._mailboxMessages = [];
      this._mailboxOffset = this._mailboxTotal = 0;
      this._renderMailbox();
    } else if (this._mailboxOpen && !this._mailboxBusy && mailboxChanged) {
      void this._loadMailbox();
    }
    this._softphoneDnd = !!snapshot.dnd;
    this._autoAnswer = !!snapshot.auto_answer;
    this._softphoneExtension = snapshot.extension;
    this._softphoneGroups = {
      ring_group: String(snapshot.groups?.ring_group || "").trim(),
      conference_group: String(snapshot.groups?.conference_group || "").trim(),
      conference_ring: !!snapshot.groups?.conference_ring,
    };
    this._activeSessionDeviceId =
      snapshot.session_device_id || snapshot.device_id || this._activeSessionDeviceId || "";
    const activePhoneState = ["calling", "remote_ringing", "ringing", "answering", "in_call", "held", "connecting", "terminating"].includes(snapshot.state);
    if (activePhoneState || payload.kind === "closed") {
      this._lastSoftphoneTerminalKey = "";
      this._clearEndReason(false);
    } else {
      const terminalReason = String(snapshot.terminal_reason || "").trim();
      const terminalKey = terminalReason
        ? `${snapshot.call_id || "no-call"}|${snapshot.state}|${terminalReason}`
        : "";
      if (terminalKey && terminalKey !== this._lastSoftphoneTerminalKey) {
        this._lastSoftphoneTerminalKey = terminalKey;
        this._captureEndReason(
          snapshot.state,
          terminalReason,
          String(snapshot.origin || "").toLowerCase(),
          terminalPeerLabel(snapshot),
        );
      }
      this._cleanupAfterTerminalSession(snapshot);
    }
    // Any change to the phone state may need an Auto Answer media check, and
    // may be an incoming call to auto-answer.
    this._checkAutoAnswerMedia(snapshot);
    this._maybeAutoAnswer(snapshot);
    if (this._isSoftphoneController()) this._maybeAnswerFromUrl();
    return true;
  }

  _ensureHaSoftphoneAudioPath(snapshot = {}) {
    if (!this._isSoftphoneController()) return;
    if (snapshot.can_attach_media === false) return;
    if (!hasAttachableCallMedia(snapshot)) return;
    // Hangup deliberately closes the local media socket before the backend
    // snapshot becomes idle. Engine cleanup emits synchronously, so without
    // this gate the still-in-call snapshot can start a second audio attach
    // while the first owner is being released (HTTP 409).
    if (this._stopping || voipStackEngine.mediaCleanupPending) return;
    const endpointId = this._getSoftphoneEndpointId();
    const callId = String(snapshot.call_id || "");
    if (!this._ownsSoftphoneMedia(snapshot) && !voipStackEngine.tryRecoverSoftphoneSession(
      callId,
      endpointId,
    )) return;
    // One browser tab has one microphone/output pipeline. Keep a concurrent
    // call on another logical phone visible, but never let its card oscillate
    // the shared media socket away from the endpoint already attached here.
    if (voipStackEngine.active && endpointId && voipStackEngine.endpointId !== endpointId) return;
    if (this._hasBrowserAudioPath()) {
      void voipStackEngine.reconcileSession(snapshot).catch((err) => {
        console.warn("voip-stack-card: failed to reconcile HA softphone media", err);
      });
      return;
    }
    if (this._starting || this._cleanupTask || this._audioAttachTask) return;
    const sessionDeviceId = snapshot.session_device_id || snapshot.device_id || this._getConfigDeviceId();
    const target = snapshot.target_device_id
      ? this._availableDevices.find(d => d.device_id === snapshot.target_device_id)
      : this._getSoftphoneTargetDevice();
    this._audioAttachTask = voipStackEngine.resumeSession(
      {
        ...(target || {}),
        device_id: sessionDeviceId,
        endpoint_id: snapshot.endpoint_id || this._getSoftphoneEndpointId(),
        audio_mode: snapshot.audio_mode || target?.audio_mode || "full_duplex",
        microphone_anti_alias: this._microphoneAntiAliasEnabled(),
        softphone: true,
      },
      sessionDeviceId,
      snapshot,
    ).catch((err) => {
      console.warn("voip-stack-card: failed to attach HA softphone audio", err);
      this._showError(err.message || String(err));
    }).finally(() => {
      this._audioAttachTask = null;
      this._render();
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
    return formatCallDuration(this._softphoneSnapshot?.connected_at);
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

  _formatKnownReason(reason) {
    return formatKnownReason(reason);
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

  setIncomingPopupMode(enabled) {
    this._incomingPopupMode = !!enabled;
    this.toggleAttribute("data-receive-popup", this._incomingPopupMode);
  }

  consumePhoneAnswerLink() {
    if (this._isSoftphoneController()) this._maybeAnswerFromUrl();
  }

  focusPhoneView() {
    if (!this._isHaSoftphoneMode()) return true;
    return voipStackEngine.focusSoftphoneView(this, this._softphoneRuntimeKey(), this._getSoftphoneEndpointId());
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

  async answerPhoneCall({ video = false } = {}) {
    this.focusPhoneView();
    await this._answer({ sendVideo: !!video, acceptVideo: !!video });
    if (this._errorMsg) throw new Error(this._errorMsg);
  }

  setConfig(config) {
    const oldSelector = this.config?.entity_id || this.config?.device_id || "";
    const oldMode = this.config?.mode || this.config?.card_mode || "esp_mirror";
    const oldRuntimeKey = this._softphoneRuntimeKey();
    const normalised = normaliseCardConfig(config);
    this.config = normalised.config;
    const newSelector = this.config?.entity_id || this.config?.device_id || "";
    const newMode = this.config?.mode || this.config?.card_mode || "esp_mirror";
    if (newMode === "phonebook") {
      this._unsubDestinationStates?.();
      this._unsubDestinationStates = null;
    }
    if (oldMode === "ha_softphone" && newMode !== "ha_softphone") {
      this._lifecycleGeneration++;
      this._callOperationId++;
      if (this._unsubSoftphoneState) {
        this._unsubSoftphoneState();
        this._unsubSoftphoneState = null;
      }
      voipStackEngine.releaseVideoCanvas(this);
      voipStackEngine.releaseSoftphoneController(this, oldRuntimeKey);
    }
    if (oldSelector !== newSelector || oldMode !== newMode) {
      if (this._unsubSoftphoneState) {
        this._unsubSoftphoneState();
        this._unsubSoftphoneState = null;
      }
      voipStackEngine.releaseSoftphoneController(this, oldRuntimeKey);
      this._resetDeviceBindings();
      this._softphoneStateLoaded = false;
      this._softphoneSnapshot = null;
      this._mailboxOpen = false;
      this._mailboxMessages = [];
      this._mailboxCallId = "";
      this._mailboxOffset = this._mailboxTotal = 0;
      this._mailboxRequest++;
      this._activeSessionDeviceId = null;
    }
    if (this._isPhonebookMode()) {
      this._render();
      return;
    }
    this._loadSoftphoneTargetPreference();
    // Ringtone and microphone filtering are browser preferences. Auto-answer
    // and camera intent come from the logical phone snapshot.
    this._readBrowserPreferences();
    if (this._hass && this._isHaSoftphoneMode()) {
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
      "_autoAnswerSwitchEntityId", "_videoSendSwitchEntityId", "_dndSwitchEntityId", "_ringGroupsTextEntityId", "_queuesTextEntityId",
      "_conferenceGroupsTextEntityId", "_extensionTextEntityId",
      "_conferenceRingSwitchEntityId",
    ]) this[key] = null;
    this._startCallService = "";
  }

  set hass(hass) {
    const oldHass = this._hass;
    const languageChanged = String(oldHass?.language || "") !== String(hass?.language || "");
    this._hass = hass;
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
      (this._isHaSoftphoneMode() ? !this._unsubSoftphoneState : !this._unsubCallEvents)
    ) {
      this._subscribeBusEvents();
    }

    // Re-render when ESP state or destination changes
    if (hass) {
      let needsRender = false;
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
        this._ringGroupsTextEntityId,
        this._queuesTextEntityId,
        this._conferenceGroupsTextEntityId,
        this._conferenceRingSwitchEntityId,
      ]) {
        if (!entityId) continue;
        if (hass.states[entityId]?.state !== oldHass?.states?.[entityId]?.state) {
          needsRender = true;
        }
      }
      if (!this._isHaSoftphoneMode() && this._autoAnswerSwitchEntityId) {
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
      // the ESP itself is ringing. HA softphone auto-answer is handled from
      // HA session events.
      if (
        espStateChanged &&
        !this._isHaSoftphoneMode() &&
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
      }
    }
    return true;
  }

  _shouldAnswerFromUrl() {
    try {
      const params = new URLSearchParams(window.location.search || "");
      const value = (params.get("voip_answer") || "").toLowerCase();
      if (!(value === "1" || value === "true" || value === "yes")) return false;
      const endpointId = String(params.get("voip_endpoint") || "").trim();
      const callId = String(params.get("voip_call_id") || "").trim();
      if (this._incomingPopupMode && (!endpointId || !callId)) return false;
      const currentEndpoint = this._getSoftphoneEndpointId();
      // Links without a selector are scoped to the historical initial phone.
      // Additional phones require an explicit endpoint so two ringing kiosk
      // cards cannot race to consume one global URL parameter.
      if (!endpointId && currentEndpoint !== "default") return false;
      if (endpointId && endpointId !== currentEndpoint) return false;
      if (callId && callId !== String(this._softphoneSnapshot?.call_id || "")) return false;
      // A legacy unscoped link remains one-shot. A new notification for a
      // different exact call may be consumed by the same mounted phone card.
      if (this._deepLinkAnswerConsumed && (!callId ||
          this._deepLinkAnswerCallKey === JSON.stringify([currentEndpoint, callId]))) return false;
      return true;
    } catch (_) {
      return false;
    }
  }

  _clearAnswerUrlParam() {
    try {
      const url = new URL(window.location.href);
      url.searchParams.delete("voip_answer");
      url.searchParams.delete("voip_endpoint");
      url.searchParams.delete("voip_call_id");
      window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
    } catch (_) {
      // Best effort only. Leaving the parameter is harmless because the local
      // consumed flag prevents repeated answers in this card instance.
    }
  }

  _maybeAnswerFromUrl(espState) {
    if (!this._shouldAnswerFromUrl()) return;
    if (this._autoAnswering || this._starting) return;
    if (!this._isHaSoftphoneMode()) return;
    const snap = this._softphoneSnapshot || {};
    if (!phoneCallPresentation({ ...snap, state: espState || snap.state }).incoming) return;
    if (!snap.call_id) return;

    this._deepLinkAnswerConsumed = true;
    this._deepLinkAnswerCallKey = JSON.stringify([this._getSoftphoneEndpointId(), String(snap.call_id)]);
    this._clearAnswerUrlParam();
    this._autoAnswering = true;
    this._tryAutoAnswer({
      callId: String(snap.call_id),
      requirePersistentPermission: false,
    });
  }

  _getConfigDeviceId() {
    if (this._isHaSoftphoneMode()) {
      return this.config?.device_id || this._softphoneSnapshot?.device_id ||
        this._activeSessionDeviceId || "";
    }
    return this._resolvedDeviceId || this._getConfigSelector();
  }

  _getConfigSelector() {
    return this.config?.entity_id || this.config?.device_id;
  }

  _getSoftphoneEndpointId() {
    if (!this._isHaSoftphoneMode()) return "";
    return String(this._softphoneSnapshot?.endpoint_id || "").trim();
  }

  _softphoneSelector() {
    const selector = {};
    const endpointId = this._getSoftphoneEndpointId();
    const deviceId = String(this.config?.device_id || "").trim();
    if (endpointId) selector.endpoint_id = endpointId;
    if (deviceId) selector.device_id = deviceId;
    return selector;
  }

  _softphoneRuntimeKey() {
    const configuredDevice = String(this.config?.device_id || "").trim();
    return configuredDevice
      ? `device:${configuredDevice}`
      : this._getSoftphoneEndpointId()
        ? `endpoint:${this._getSoftphoneEndpointId()}`
        : "preferred";
  }

  _softphoneSnapshotMatches(payload = {}) {
    const selector = this._softphoneSelector();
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

  _softphoneRequestScope() {
    const scope = {};
    const endpointId = this._getSoftphoneEndpointId();
    const deviceId = String(this.config?.device_id || this._softphoneSnapshot?.device_id || "").trim();
    if (endpointId) scope.endpoint_id = endpointId;
    if (deviceId) scope.device_id = deviceId;
    return scope;
  }

  _softphoneServiceScope() {
    // endpoint_id is an internal card/WebSocket correlation key. Public HA
    // actions deliberately select a phone only through device_id.
    const deviceId = String(this._getConfigDeviceId() || "").trim();
    return deviceId ? { device_id: deviceId } : {};
  }

  _isHaSoftphoneMode() {
    return (this.config?.mode || this.config?.card_mode || "esp_mirror") === "ha_softphone";
  }

  _microphoneAntiAliasEnabled() {
    return this._micAntiAliasEnabled;
  }

  _canConfigureHaSoftphone() {
    return !this._isHaSoftphoneMode() || this._hass?.user?.is_admin === true;
  }

  _isPhonebookMode() {
    return (this.config?.mode || this.config?.card_mode || "esp_mirror") === "phonebook";
  }

  _phonePreferenceStorageId() {
    return this._isHaSoftphoneMode()
      ? (
          String(this.config?.device_id || "").trim() ||
          this._getSoftphoneEndpointId() ||
          "preferred"
        )
      : (this.config?.entity_id || this.config?.device_id);
  }

  _isIncomingSoftphoneRing(state) {
    return this._isHaSoftphoneMode() &&
      phoneCallPresentation({ ...this._softphoneSnapshot, state }).incoming &&
      !!this._softphoneSnapshot?.call_id;
  }

  _syncRingtoneRequest(state) {
    voipStackEngine.setRingtoneRequest(
      this._ringtoneRequestKey,
      this._isIncomingSoftphoneRing(state),
      this._ringtoneEnabled,
    );
  }

  _softphoneTargetStorageKey(prefix = "voip_softphone_destination") {
    return `${prefix}_${this._phonePreferenceStorageId() || "default"}`;
  }

  _loadSoftphoneTargetPreference() {
    this._softphoneDestination = "";
    this._legacySoftphoneTargetId = "";
    try {
      this._softphoneDestination = localStorage.getItem(this._softphoneTargetStorageKey()) || "";
      if (!this._softphoneDestination) {
        this._legacySoftphoneTargetId = localStorage.getItem(this._softphoneTargetStorageKey("voip_softphone_target")) || "";
      }
    } catch (_) {}
    this._migrateSoftphoneTargetPreference();
  }

  _migrateSoftphoneTargetPreference() {
    if (!this._legacySoftphoneTargetId) return;
    const matches = this._rosterEntries.filter(entry =>
      (entry.metadata?.device_id || entry.id || entry.name) === this._legacySoftphoneTargetId);
    if (matches.length === 1 && publicDialTarget(matches[0])) {
      this._saveSoftphoneTargetPreference(publicDialTarget(matches[0]));
    }
  }

  _saveSoftphoneTargetPreference(destination) {
    this._softphoneDestination = destination;
    this._legacySoftphoneTargetId = "";
    try {
      if (destination) localStorage.setItem(this._softphoneTargetStorageKey(), destination);
      else localStorage.removeItem(this._softphoneTargetStorageKey());
      localStorage.removeItem(this._softphoneTargetStorageKey("voip_softphone_target"));
    } catch (_) {}
  }

  _sessionDeviceId() {
    if (this._isHaSoftphoneMode()) {
      return this._softphoneSnapshot?.session_device_id || this._getConfigDeviceId();
    }
    return this._activeSessionDeviceId || this._activeDeviceInfo?.device_id || this._getConfigDeviceId();
  }

  _syncMirroredCallIdentity() {
    if (this._isHaSoftphoneMode()) return;
    const deviceId = this._getConfigDeviceId();
    const phone = voipStackEngine.phoneStateFor?.("", deviceId);
    if (!deviceId || !phone || phone.device_id !== deviceId) return;
    // A card can mount after the bridge event. Reuse the selected phone's
    // authoritative monitor snapshot; never choose among ambiguous live calls.
    const calls = (phone.calls || []).filter(call => call.state === "confirmed");
    const call = calls.length === 1 ? calls[0] : null;
    this._mirroredCallId = String(call?.id || "");
    this._mirroredCallGeneration = Number.isSafeInteger(call?.generation) ? call.generation : 0;
    this._mirroredConnectedPeer = String(call?.peer_name || "");
  }

  _sessionCallId() {
    if (this._isHaSoftphoneMode()) return this._softphoneSnapshot?.call_id || "";
    this._syncMirroredCallIdentity();
    return this._mirroredCallId || "";
  }

  // Get current ESP state from entity
  _getEspState() {
    if (this._isHaSoftphoneMode()) return phoneCallPresentation(this._softphoneSnapshot || { state: "idle" }).state;
    if (!this._hass || !this._voipStateEntityId) return "unknown";
    const entity = this._hass.states[this._voipStateEntityId];
    return entity?.state || "unknown";
  }

  _isConfiguredSoftphone() {
    if (this._isHaSoftphoneMode()) return true;
    const device = this._activeDeviceInfo || this._availableDevices.find(d => this._deviceMatchesConfig(d));
    return supportsHaClient(device);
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
    if (this._isHaSoftphoneMode()) {
      const snap = this._softphoneSnapshot || {};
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
    if (this._isHaSoftphoneMode()) {
      return this._softphoneSnapshot?.name || this.config?.name ||
        this._hass?.config?.location_name || "Home Assistant";
    }
    return this._hass?.config?.location_name || "voip-stack";
  }

  // Get destination from entity
  _getDestination() {
    if (this._isHaSoftphoneMode()) {
      const snap = this._softphoneSnapshot || {};
      if (snap.state && snap.state !== "idle") {
        return terminalPeerLabel(snap) || "Unknown";
      }
      return this._getSoftphoneTargetDevice()?.name || "No endpoint";
    }
    if (!this._hass || !this._destinationEntityId) return this._getHaName();
    const entity = this._hass.states[this._destinationEntityId];
    return entity?.state || this._getHaName();
  }

  _contactCyclerDestination(destination) {
    if (this._isHaSoftphoneMode()) return destination;
    if (!this._lastEndInfo) this._lastKnownMirrorDestination = destination;
    return this._lastEndInfo ? this._lastKnownMirrorDestination || destination : destination;
  }

  _softphoneTargets() {
    const targets = [];
    const ownEndpointId = this._getSoftphoneEndpointId();
    const ownDeviceId = this._getConfigDeviceId();
    for (const entry of this._rosterEntries || []) {
      if (!entry || entry.enabled === false) continue;
      const target = this._targetFromRosterEntry(entry);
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

  _availableSoftphoneGroups(groupType) {
    const groups = [];
    for (const entry of this._rosterEntries || []) {
      if (!entry || entry.enabled === false) continue;
      if (String(entry.metadata?.group_type || "") !== groupType) continue;
      const name = publicDisplayName(entry);
      if (name) groups.push(name);
    }
    return groups;
  }

  _getSoftphoneTargetDevice() {
    const targets = this._softphoneTargets();
    if (targets.length === 0) return null;
    const wanted = this._transferDraft?.destination || this._softphoneDestination;
    if (wanted) {
      const addressed = targets.filter(target => publicDialTarget(target) === wanted);
      if (addressed.length === 1) return addressed[0];
      const legacy = targets.filter(target => target.name === wanted);
      return legacy.length === 1 ? legacy[0] : null;
    }
    return this._legacySoftphoneTargetId ? null : targets[0];
  }

  _activeSoftphonePeerDevice() {
    if (!this._isHaSoftphoneMode()) return null;
    const snapshot = this._softphoneSnapshot || {};
    const targetDeviceId = String(snapshot.target_device_id || "").trim();
    if (targetDeviceId) {
      const target = this._availableDevices.find(
        (device) => String(device?.device_id || "") === targetDeviceId,
      );
      if (target) return target;
      const rosterTarget = this._softphoneTargets().find(
        (device) => String(device?.device_id || "") === targetDeviceId,
      );
      if (rosterTarget) return rosterTarget;
    }

    const peerName = String(
      terminalPeerLabel(snapshot),
    ).trim();
    if (peerName) {
      const rosterTarget = this._softphoneTargets().find(
        (device) => this._samePeerName(device?.name, peerName),
      );
      if (rosterTarget) return rosterTarget;
      const target = this._availableDevices.find(
        (device) => this._samePeerName(device?.name, peerName),
      );
      if (target) return target;
    }
    return snapshot.state && snapshot.state !== "idle" ? null : this._getSoftphoneTargetDevice();
  }

  _activeNativeCameraEntityId(espState) {
    if (
      !this._isHaSoftphoneMode() ||
      !isEstablishedCallState(espState)
    ) return "";
    const peer = this._activeSoftphonePeerDevice();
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

    host.hidden = false;
    if (wanted === this._nativeCameraEntityId) {
      if (this._nativeCameraCard) {
        this._nativeCameraCard.hass = this._hass;
        if (this._nativeCameraCard.parentNode !== host) {
          host.replaceChildren(this._nativeCameraCard);
        }
      }
      return true;
    }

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
      host.replaceChildren(card);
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
    return true;
  }

  _loadSharedRoster() {
    const attr = this._hass?.states?.[this._sharedEntityIds.phonebook]?.attributes || {};
    const raw = attr.roster_json || "";
    const phonebook = attr.phonebook || "";
    const sourceKey = `${raw}\u0000${phonebook}`;
    // Home Assistant assigns `hass` to every Lovelace card for every global
    // state update. Re-parsing the full shared roster on each assignment made
    // bursts of SIP/ESP entity updates visibly stall softphone controls while
    // an outbound call moved through calling/ringing. Only rebuild when the
    // actual phonebook payload changes.
    if (this._rosterSourceKey === sourceKey) return false;
    this._rosterSourceKey = sourceKey;
    let contacts = [];
    if (raw) {
      try {
        const parsed = JSON.parse(raw);
        contacts = Array.isArray(parsed) ? parsed : (Array.isArray(parsed?.contacts) ? parsed.contacts : []);
      } catch (err) {
        console.error("Invalid voip roster_json:", err);
      }
    }
    const rosterEntries = [];
    for (const entry of contacts) {
      if (!entry || typeof entry !== "object") continue;
      const id = String(entry.id || "").trim();
      if (!id && !publicDialTarget(entry)) continue;
      rosterEntries.push({
        id,
        name: String(entry.name || "").trim(),
        address: String(entry.address || entry.host || "").trim(),
        sip_uri: String(entry.sip_uri || "").trim(),
        extension: String(entry.extension ?? "").trim(),
        number: String(entry.number ?? "").trim(),
        port: Number(entry.port || 0),
        ha_bridge: !!entry.ha_bridge,
        enabled: entry.enabled !== false,
        metadata: entry.metadata && typeof entry.metadata === "object" ? entry.metadata : {},
      });
    }
    this._rosterEntries = rosterEntries;
    this._migrateSoftphoneTargetPreference();
    if (this._isHaSoftphoneMode() && !this._softphoneDestination && !this._legacySoftphoneTargetId) {
      this._softphoneDestination = publicDialTarget(this._softphoneTargets()[0]);
    }
    return true;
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

  _isHaName(name) {
    return String(name || "").trim().toLowerCase() === String(this._getHaName() || "").trim().toLowerCase();
  }

  _isSoftphoneContext() {
    return this._isHaSoftphoneMode();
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
    // HA/browser softphone, terminal direction comes from call_event instead.
    this._captureEndReason(
      "terminal",
      reason,
      reasonKey === "local_hangup" ? "self" : "remote",
    );
  }

  async _findEntityIds() {
    if (!this._hass) return;
    if (this._isHaSoftphoneMode()) return;
    if (this._deviceBindingsLoading || this._deviceBindingsRetryTimer) return;

    const expectedSelector = this._getConfigSelector();
    this._deviceBindingsLoading = true;
    try {
      const deviceInfo = await this._getDeviceInfo();
      if (this._isHaSoftphoneMode() || expectedSelector !== this._getConfigSelector()) return;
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
        this._ringGroupsTextEntityId = e.voip_ring_groups || null;
        this._queuesTextEntityId = e.voip_queues || null;
        this._conferenceGroupsTextEntityId = e.voip_conference_groups || null;
        this._conferenceRingSwitchEntityId = e.voip_conference_ring || null;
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
          this._isHaSoftphoneMode() ||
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
          else if (id.startsWith("text.") && id.includes("voip_ring_groups")) this._ringGroupsTextEntityId = id;
          else if (id.startsWith("text.") && id.includes("voip_queues")) this._queuesTextEntityId = id;
          else if (id.startsWith("text.") && id.includes("voip_conference_groups")) this._conferenceGroupsTextEntityId = id;
          else if (id.startsWith("switch.") && id.includes("voip_conference_ring")) this._conferenceRingSwitchEntityId = id;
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
        !this._isHaSoftphoneMode() &&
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

  _render() {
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
    }
    const els = this._els;
    if (this._dashboardEmbedded) {
      els.card.style.border = "0";
      els.card.style.borderRadius = "0";
      els.card.style.boxShadow = "none";
    }

    const espState = this._getEspState();
    this._syncMirroredCallIdentity();
    // A pending response cannot retain controls after its call scope retires.
    const transfer = this._transferBusy;
    if (transfer && (transfer.draft !== this._transferDraft || transfer.callId !== this._sessionCallId() ||
        transfer.deviceId !== this._getConfigDeviceId() ||
        transfer.generation !== Number(this._softphoneSnapshot?.generation || 0) || espState !== "in_call")) {
      this._transferBusy = null;
      if (this._transferDraft === transfer.draft) this._transferDraft = null;
    }
    if (this._transferDraft && (this._transferDraft.callId !== this._sessionCallId() || espState !== "in_call" ||
        (this._transferDraft.generation != null && this._transferDraft.generation !== Number(this._softphoneSnapshot?.generation || 0)) ||
        (this._transferDraft.deviceId != null && this._transferDraft.deviceId !== this._getConfigDeviceId()))) {
      this._transferDraft = null;
    }
    const transferring = !!this._transferDraft;
    const destination = transferring ? this._getSoftphoneTargetDevice()?.name || "" : this._getDestination();
    const caller = this._getCallerName();

    let statusText = "";
    let statusReason = "";
    let statusClass = "idle";
    let showAnswer = false;
    let showHangup = false;
    let showCall = false;
    const canControl = !this._isHaSoftphoneMode() || this._softphoneSnapshot?.can_control !== false;
    const buttonDisabled = !canControl || this._starting || this._stopping;
    const softphoneEnabled =
      !this._isHaSoftphoneMode() || this._softphoneSnapshot?.enabled !== false;

    let espDeviceName = this._activeDeviceInfo?.name;
    if (!espDeviceName && deviceId) {
      const device = this._availableDevices.find(d =>
        this._deviceMatchesConfig(d)
      );
      espDeviceName = device?.name;
    }
    const displayName = customName;
    espDeviceName = espDeviceName || displayName;

    if (!this._isHaSoftphoneMode() && this._isEspUnavailable()) {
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
        if (!softphoneEnabled) {
          statusText = "Phone unavailable";
          statusReason = "This logical phone is disabled or has been removed.";
          statusClass = "unavailable";
        } else if (this._isHaSoftphoneMode() && this._softphoneDnd) {
          statusText = "Do Not Disturb";
          statusReason = "Incoming calls to Home Assistant are declined.";
          statusClass = "idle";
          showCall = true;
        } else if (this._isHaSoftphoneMode() && this._lastEndInfo) {
          const peerLabel = this._lastEndInfo.peer ? ` with ${this._lastEndInfo.peer}` : "";
          statusText = `Call${peerLabel} ended.`;
          statusReason = `Reason: ${this._formatEndReason(this._lastEndInfo)}`;
          statusClass = "idle";
          showCall = true;
        } else if (!this._isHaSoftphoneMode() && this._lastEndInfo) {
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
        statusText = `Incoming: ${caller || "Unknown"}`;
        statusClass = "ringing";
        showAnswer = true;
        break;
      case "answering":
        statusText = `Answering ${caller || destination || "call"}...`;
        statusClass = "transitioning";
        showHangup = true;
        break;
      case "terminating":
        statusText = "Ending call...";
        statusClass = "transitioning";
        break;
      case "in_call":
      case "held":
        statusText = `${espState.toLowerCase() === "held" ? this._t("On hold") : this._t("In Call")}: ${
          (!this._isHaSoftphoneMode() && this._mirroredConnectedPeer) ||
          caller || destination || "Active"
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
      this._softphoneSnapshot?.video_failure_reason,
    );
    if (
      !statusReason &&
      this._isHaSoftphoneMode() &&
      !!this.config?.show_extended_info &&
      ["degraded", "failed", "rejected"].includes(
        String(this._softphoneSnapshot?.video_status || "").toLowerCase(),
      ) &&
      videoFailureReason
    ) {
      statusReason = `Video unavailable: ${videoFailureReason}`;
    }
    this._syncRingtoneRequest(espState);

    // ESP cards mirror the ESP contact cycler. The optional keypad keeps its
    // own manual buffer and calls the ESPHome start_call service directly.
    const softphoneMode = this._isHaSoftphoneMode();
    const ownsVideoCanvas = softphoneMode &&
      isEstablishedCallState(espState) &&
      voipStackEngine.endpointId === this._getSoftphoneEndpointId() &&
      this._isSoftphoneController()
      ? voipStackEngine.claimVideoCanvas(this, els.videoCanvas, this._getSoftphoneEndpointId())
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
    els.card.classList.toggle("video-active", visualMediaVisible);
    els.videoCanvas.hidden = !videoVisible;
    els.videoShade.hidden = !visualMediaVisible;
    const connectedAt = Number(this._softphoneSnapshot?.connected_at || 0);
    const hasCallTime = connectedAt > 0 || !!this._callDurationAnchor;
    this._syncVideoDurationTimer(showHangup && hasCallTime);
    const activePeer = (!softphoneMode && this._mirroredConnectedPeer) || caller || destination || this._t("Active call");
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
            : normalizedState === "held" ? "On hold" : "In call");
      els.hangupPeer.textContent = activePeer;
      els.hangupDuration.textContent = callDuration;
    }
    const keypadOpen = this._keypadOpen();
    const inCallDtmf = !transferring && softphoneMode &&
      espState.toLowerCase() === "in_call" && showHangup;
    els.destRow.hidden = !(showCall || transferring) || keypadOpen;
    els.destValue.textContent = this._contactCyclerDestination(destination);
    if (els.destSelect) {
      els.destSelect.hidden = !(softphoneMode || transferring) || keypadOpen;
      els.destValueWrap.classList.toggle("selecting", (softphoneMode || transferring) && !keypadOpen);
      this._renderSoftphoneDestinationSelect(els.destSelect);
    }
    if (els.keypadPanel) {
      els.keypadPanel.hidden = !((showCall || transferring || inCallDtmf) && keypadOpen);
      els.keypadInput.value = this._manualTarget();
      els.keypadInput.hidden = inCallDtmf;
      for (const btn of Object.values(els.keypadKeys || {})) {
        btn.disabled = buttonDisabled;
      }
      if (inCallDtmf) {
        if (els.keypadKeys.Clear) els.keypadKeys.Clear.disabled = true;
        if (els.keypadKeys["⌫"]) els.keypadKeys["⌫"].disabled = true;
      }
    }
    const hideContactCycler = softphoneMode || transferring || keypadOpen;
    els.prevBtn.disabled = buttonDisabled || hideContactCycler;
    els.nextBtn.disabled = buttonDisabled || hideContactCycler;
    els.prevBtn.hidden = hideContactCycler;
    els.nextBtn.hidden = hideContactCycler;
    els.prevBtn.style.display = hideContactCycler ? "none" : "";
    els.nextBtn.style.display = hideContactCycler ? "none" : "";

    const browserMediaBusy = softphoneMode && this._otherPhoneOwnsBrowserMedia();
    if (browserMediaBusy && (showAnswer || showCall) && !statusReason) {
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
    els.callBtn.hidden = !(showCall || transferring);
    els.placeholderBtn.hidden = showAnswer || showHangup || showCall;
    els.answerBtn.disabled = buttonDisabled || browserMediaBusy;
    els.declineBtn.disabled = buttonDisabled;
    // Cancelling an outbound INVITE has priority over the still-pending start
    // request. In particular, a trunk call may remain in CALLING until SIP
    // timer B expires, so `_starting` must never lock out Hangup.
    els.hangupBtn.disabled = !canControl || this._stopping;
    els.callBtn.disabled = buttonDisabled || browserMediaBusy || !!this._transferBusy ||
      (softphoneMode && !keypadOpen && !this._getSoftphoneTargetDevice());
    els.callBtn.textContent = this._t(transferring ? "Transfer" : "Call");
    els.callBtn.setAttribute("aria-label", this._t(transferring ? "Transfer" : "Call"));
    els.callBtn.title = this._t(transferring ? "Transfer" : "Call");
    if (els.transferBtn) {
      els.transferBtn.hidden = espState !== "in_call" || !this._sessionCallId();
      els.transferBtn.disabled = !canControl || !!this._transferBusy || this._stopping;
      els.transferBtn.setAttribute("aria-pressed", String(transferring));
      els.transferBtn.title = this._t(transferring ? "Cancel transfer" : "Transfer call");
      els.transferBtn.setAttribute("aria-label", els.transferBtn.title);
      if (els.transferLabel) els.transferLabel.textContent = els.transferBtn.title;
      els.transferHangupBtn.hidden = !transferring;
      els.transferHangupBtn.disabled = !canControl || this._stopping;
    }

    // Status
    els.statusIndicator.className = "status-indicator " + statusClass;
    els.statusText.textContent = this._t(statusText);
    els.statusReason.textContent = this._t(statusReason);
    els.statusReason.hidden = !statusReason;

    // Reuse the normal Options surface during calls. The same control moves
    // into the video call bar, while the panel remains a real card view.
    const parking = softphoneMode ? this._softphoneSnapshot?.parking :
      this._availableDevices.find((device) => this._deviceMatchesConfig(device))?.parking;
    const inCallOptions = !this._stopping && (softphoneMode
      ? (showAnswer || showHangup)
      : (!!this._videoSendSwitchEntityId || !!parking?.enabled || !!this._sessionCallId()) && espState === "in_call");
    const showRuntimeOptions = (showCall && !this._starting && !this._stopping) || inCallOptions;
    const showSettingsPanel = showRuntimeOptions && this._settingsOpen;
    els.card.classList.toggle("settings-open", showSettingsPanel);
    els.card.classList.toggle("dashboard-inline-options", !!this._dashboardEmbedded && showSettingsPanel);
    const activeControls = showRuntimeOptions && ["in_call", "held"].includes(espState);
    els.card.classList.toggle("dashboard-inline-controls", !!this._dashboardEmbedded && !this._incomingPopupMode && activeControls &&
      !visualMediaVisible && !showSettingsPanel && !keypadOpen && !transferring);
    const canUseKeypad = transferring || softphoneMode || !!this._startCallService;
    els.runtimeControls.hidden = !showRuntimeOptions;
    const canMuteMicrophone = softphoneMode && voipStackEngine.canMuteMicrophone(
      this._sessionCallId(), this._getSoftphoneEndpointId(),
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
      (showCall || transferring || inCallDtmf) && showRuntimeOptions && canUseKeypad
    );
    const keypadLabel = this._t(keypadOpen ? "Contacts" : "Keypad");
    els.keypadLabel.textContent = keypadLabel;
    els.keypadIcon?.setAttribute("icon", keypadOpen ? "mdi:contacts" : "mdi:dialpad");
    els.keypadBtn.setAttribute("aria-label", keypadLabel);
    els.keypadBtn.title = keypadLabel;
    els.card.classList.toggle("keypad-available", !els.keypadBtn.hidden);
    els.keypadBtn.setAttribute("aria-expanded", String((showCall || transferring || inCallDtmf) && keypadOpen));
    els.settingsBtn.hidden = !showRuntimeOptions;
    els.settingsPanel.hidden = !showSettingsPanel;
    els.settingsBtn.setAttribute("aria-expanded", String(showSettingsPanel));
    if (els.mailboxRow) {
      const mailbox = this._phoneMailbox();
      els.mailboxRow.hidden = !showSettingsPanel || !mailbox.available;
      els.mailboxCheckbox.checked = this._mailboxSettingsBusy ? this._mailboxEnabledPending : !!mailbox.enabled;
      els.mailboxCheckbox.disabled = !!this._mailboxSettingsBusy;
    }
    if (els.voicemailBtn) {
      els.voicemailBtn.hidden = !softphoneMode || !showCall || this._starting || this._stopping ||
        !this._softphoneSnapshot?.voicemail?.enabled ||
        !(this._softphoneSnapshot.voicemail.total > 0);
      els.voicemailBtn.setAttribute("aria-expanded", String(this._mailboxOpen));
      els.voicemailPanel.hidden = !this._mailboxOpen || !this._softphoneSnapshot?.voicemail?.enabled;
    }
    if (els.parkBtn) {
      const established = softphoneMode ? this._softphoneSnapshot?.state === "in_call" : espState === "in_call";
      const parkingNeedsConfiguration = !!parking?.unavailable_reason;
      els.parkBtn.hidden = transferring || (!parking?.enabled && !parkingNeedsConfiguration) || !established;
      const parkingVideoUnsupported = softphoneMode && !!this._softphoneSnapshot?.video_active && !parking?.video_supported;
      els.parkBtn.disabled = !!this._parkingBusy || !this._sessionCallId() ||
        (softphoneMode && this._softphoneSnapshot?.can_control === false) ||
        parkingVideoUnsupported || parkingNeedsConfiguration;
      els.parkBtn.title = this._t(parkingNeedsConfiguration ? "Configure parking in VoIP Stack settings" :
        parkingVideoUnsupported ? "Parking requires an audio-only call" : "Park call");
    }
    if (els.recordBtn) {
      const recording = this._softphoneSnapshot?.recording;
      els.recordBtn.hidden = !softphoneMode || !this.config?.show_recording_controls ||
        this._softphoneSnapshot?.state !== "in_call" || !this._ownsSoftphoneMedia();
      els.recordBtn.disabled = !!this._recordingBusy || !!recording?.finishing || (!!recording?.active && !recording?.owned);
      els.recordBtn.textContent = this._t(recording?.finishing ? "Finishing recording" : recording?.active ? "Stop recording" : "Record call");
      els.recordBtn.setAttribute("aria-pressed", String(!!recording?.active));
    }
    const autoAnswerAvailable = softphoneMode || !!this._autoAnswerSwitchEntityId;
    els.autoAnswerRow.hidden = !(showSettingsPanel && autoAnswerAvailable);
    els.autoAnswerCheckbox.checked = softphoneMode
      ? !!this._autoAnswer
      : this._entityState(this._autoAnswerSwitchEntityId).toLowerCase() === "on";
    if (els.ringtoneRow) {
      els.ringtoneRow.hidden = !(showSettingsPanel && this._isHaSoftphoneMode());
      els.ringtoneCheckbox.checked = !!this._ringtoneEnabled;
    }
    if (els.popupSettings) {
      els.popupSettings.hidden = !softphoneMode;
      els.popupSettings.href = `/voip-stack-popup?endpoint_id=${encodeURIComponent(this._getSoftphoneEndpointId())}`;
    }
    if (els.microphoneAntiAliasRow) {
      els.microphoneAntiAliasRow.hidden =
        !(showSettingsPanel && this._isHaSoftphoneMode());
      els.microphoneAntiAliasCheckbox.checked = this._micAntiAliasEnabled;
    }
    if (els.videoCameraRow) {
      const cameraAvailable = softphoneMode
        ? this._softphoneSupportsVideo() &&
          !!this._softphoneSnapshot?.video_camera_send_enabled
        : !!this._videoSendSwitchEntityId;
      els.videoCameraRow.hidden = !(showSettingsPanel && cameraAvailable);
      const camera = softphoneMode ? this._videoCameraControlState() : null;
      els.videoCameraCheckbox.checked = softphoneMode ? camera.value
        : this._entityState(this._videoSendSwitchEntityId).toLowerCase() === "on";
      els.videoCameraCheckbox.disabled = !!camera?.pending;
      els.videoCameraCheckbox.setAttribute("aria-busy", String(!!camera?.pending));
    }
    if (els.dndRow) {
      const dndAvailable = softphoneMode || !!this._dndSwitchEntityId;
      els.dndRow.hidden = !(showSettingsPanel && dndAvailable);
      els.dndCheckbox.checked = softphoneMode
        ? !!this._softphoneDnd
        : this._entityState(this._dndSwitchEntityId).toLowerCase() === "on";
    }
    if (els.softphoneGroupsPanel) {
      const showGroups = showSettingsPanel && this._canConfigureHaSoftphone() && (
        softphoneMode ||
        !!this._ringGroupsTextEntityId ||
        !!this._queuesTextEntityId ||
        !!this._pagingMembershipSnapshot() ||
        !!this._conferenceGroupsTextEntityId ||
        !!this._conferenceRingSwitchEntityId
      );
      els.softphoneGroupsPanel.hidden = !showGroups;
      if (showGroups) this._renderGroupControls();
    }
    const idleMediaView = els.mediaDeviceViews?.[0];
    if (idleMediaView) {
      idleMediaView.root.hidden = !(showSettingsPanel && softphoneMode);
    }
    this._renderMediaDeviceViews();
    this._renderRoutingControls(showSettingsPanel);
    this._applyHangupAudioLevel(
      softphoneMode && showHangup && this._hasBrowserAudioPath()
        ? voipStackEngine.audioLevel
        : 0,
    );

    // Stats line: diagnostics stay out of the video plane. In video mode they are a
    // compact, single-line item in the bottom call bar and only appear when
    // the card explicitly opted into Extended information.
    const debugMode = !!this._softphoneSnapshot?.debug_mode;
    const statsText = this._isHaSoftphoneMode() &&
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
    els.err.textContent = this._t(this._errorMsg);
    if (this._dashboardEmbedded) {
      const presentation = {
        video: visualMediaVisible, settings: showSettingsPanel, transfer: transferring, controls: activeControls,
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
    const ownId = this._getSoftphoneEndpointId() || this._activeDeviceInfo?.endpoint_id;
    const deviceId = this._getConfigDeviceId();
    const activity = this._phoneActivity || {};
    const active = ["calling", "connecting", "remote_ringing", "ringing", "incoming", "answering", "in_call", "held", "terminating"]
      .includes(this._getEspState().toLowerCase());
    const peer = active ? this._activeSoftphonePeerDevice() : null;
    // Mirrors have ESP entity state, not a browser session snapshot. The shared
    // activity projection already identifies their calls, even before answer or
    // when this card was opened after the bridge event.
    const ownActivity = active && !this._isHaSoftphoneMode()
      ? (activity.phones || []).find(phone =>
        (ownId && phone.endpoint_id === ownId) || (deviceId && phone.device_id === deviceId))
      : null;
    const callIds = new Set(active
      ? [this._sessionCallId(), ...(ownActivity?.call_ids || [])].filter(Boolean)
      : []);
    const parked = (activity.parked || []).map(slot => `${this._t("Parked in slot")}: ${slot}`);
    const phones = (activity.phones || [])
      .filter(phone => !(phone.call_ids || []).some(callId => callIds.has(callId)) &&
        phone.endpoint_id !== ownId && (!deviceId || phone.device_id !== deviceId) &&
        (!peer?.device_id || phone.device_id !== peer.device_id) &&
        (!peer?.endpoint_id || phone.endpoint_id !== peer.endpoint_id))
      .map(phone => `${phone.name}: ${this._t({ringing: "Ringing", calling: "Calling", busy: "Busy"}[phone.state] || "Busy")}`);
    for (const [list, rows] of [[this._els.parkingNotice, parked], [this._els.phoneActivity, phones]]) {
      if (!list) continue;
      list.hidden = hidden || rows.length === 0;
      const key = JSON.stringify(rows);
      if (list.dataset.rows === key) continue;
      list.dataset.rows = key;
      list.replaceChildren(...rows.map(text => {
        const item = document.createElement("li");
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
    if (this._skeletonMode !== "phonebook") {
      this.shadowRoot.replaceChildren();
      const view = document.createElement("voip-stack-phonebook-view");
      this.shadowRoot.appendChild(view);
      this._phonebookView = view;
      this._skeletonMode = "phonebook";
    }
    const phonebookConfig = {
      ...(this.config?.entity ? { entity: this.config.entity } : {}),
      title: String(this.config?.title || this.config?.name || "").trim(),
      empty_text: this.config?.empty_text || "No contacts available.",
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
    if (els.parkBtn) els.parkBtn.onclick = () => this._parkCall();
    els.microphoneBtn.onclick = () => voipStackEngine.setMicrophoneMuted(
      !voipStackEngine.microphoneMuted,
      { call_id: this._sessionCallId(), endpoint_id: this._getSoftphoneEndpointId() },
    );
    if (els.recordBtn) els.recordBtn.onclick = () => this._toggleRecording();
    if (els.voicemailBtn) els.voicemailBtn.onclick = async () => {
      this._mailboxOpen = !this._mailboxOpen;
      if (this._mailboxOpen) await this._loadMailbox();
      this._render();
    };
    if (els.keypadInput) els.keypadInput.oninput = (event) => this._setManualTarget(event.target.value);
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
        els.ringingControls[field].oninput = () => this._editRingingPolicy();
      }
      els.ringingControls.save.onclick = () => this._saveRingingPolicy();
    }
    if (els.ringtoneCheckbox) els.ringtoneCheckbox.onchange = () => this._toggleRingtone();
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
    if (els.ringGroupInput) els.ringGroupInput.onchange = (event) => this._setGroupSetting("ring_group", event.target.value);
    if (els.queuesInput) els.queuesInput.onchange = (event) => this._setGroupSetting("queues", event.target.value);
    if (els.pagingGroupSelect) els.pagingGroupSelect.onchange = () => this._setGroupSetting("paging_groups",
      Array.from(els.pagingGroupSelect.selectedOptions, option => option.value).filter(Boolean));
    if (els.pagingGroupClear) els.pagingGroupClear.onclick = () => this._setGroupSetting("paging_groups", []);
    if (els.conferenceGroupInput) els.conferenceGroupInput.onchange = (event) => this._setGroupSetting("conference_group", event.target.value);
    if (els.conferenceRingCheckbox) els.conferenceRingCheckbox.onchange = (event) => this._setGroupSetting("conference_ring", event.target.checked);
    els.callBtn.onclick = () => this._transferDraft ? this._submitTransfer()
      : this._startCall();
    els.hangupBtn.onclick = () => this._hangup();
    els.answerBtn.onclick = () => this._answer();
    els.declineBtn.onclick = () => this._decline();
    els.prevBtn.onclick = () => this._prevContact();
    els.nextBtn.onclick = () => this._nextContact();
    if (els.destSelect) {
      els.destSelect.onchange = (event) => this._setSoftphoneTarget(event.target.value);
    }
  }

  _renderSoftphoneDestinationSelect(select) {
    const targets = this._softphoneTargets();
    const current = this._getSoftphoneTargetDevice();
    const optionsKey = JSON.stringify({
      selected: publicDialTarget(current),
      targets: targets.map(target => [publicDialTarget(target), target.name]),
    });
    select.disabled = this._starting || this._stopping || targets.length === 0;
    // Active SIP state transitions may render several times in a fraction of
    // a second. The destination list is hidden then and normally unchanged;
    // rebuilding all <option> nodes needlessly invalidates Lovelace layout.
    if (this._softphoneTargetOptionsKey === optionsKey) return;
    this._softphoneTargetOptionsKey = optionsKey;
    const options = [];
    if (targets.length === 0) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = this._t("No endpoints");
      options.push(opt);
    } else {
      if (!current) {
        const prompt = document.createElement("option");
        prompt.value = "";
        prompt.textContent = this._t("Destination");
        prompt.disabled = true;
        prompt.selected = true;
        options.push(prompt);
      }
      for (const target of targets) {
        const opt = document.createElement("option");
        opt.value = publicDialTarget(target);
        opt.textContent = target.name;
        if (publicDialTarget(target) === publicDialTarget(current)) opt.selected = true;
        options.push(opt);
      }
    }
    select.replaceChildren(...options);
  }

  _setSoftphoneTarget(destination) {
    if (this._transferDraft) {
      this._transferDraft.destination = destination;
      this._render();
      return;
    }
    this._saveSoftphoneTargetPreference(destination);
    this._render();
  }

  _keypadOpen() {
    if (this._transferDraft) return this._transferDraft.keypad;
    return this._isHaSoftphoneMode() ? this._softphoneKeypadOpen : this._mirrorKeypadOpen;
  }

  _manualTarget() {
    if (this._transferDraft) return this._transferDraft.manual;
    return this._isHaSoftphoneMode() ? this._softphoneManualTarget : this._mirrorManualTarget;
  }

  _setManualTarget(value) {
    const clean = String(value || "").replace(/[\r\n]/g, "").trimStart();
    if (this._transferDraft) this._transferDraft.manual = clean;
    else if (this._isHaSoftphoneMode()) this._softphoneManualTarget = clean;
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
    if (!this._isHaSoftphoneMode() && !this._startCallService) return;
    if (this._isHaSoftphoneMode()) {
      this._softphoneKeypadOpen = !this._softphoneKeypadOpen;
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
    const inCallDtmf = !this._transferDraft && this._isHaSoftphoneMode() &&
      String(this._softphoneSnapshot?.state || "").toLowerCase() === "in_call";
    if (inCallDtmf) {
      if (key !== "Clear" && key !== "⌫" && !voipStackEngine.sendDtmf(key)) {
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
    if (this._isHaSoftphoneMode()) {
      return;
    }
    if (this._previousButtonEntityId) {
      await this._hass.callService("button", "press", { entity_id: this._previousButtonEntityId });
    }
  }

  async _nextContact() {
    if (this._isHaSoftphoneMode()) {
      return;
    }
    if (this._nextButtonEntityId) {
      await this._hass.callService("button", "press", { entity_id: this._nextButtonEntityId });
    }
  }

  async _startCall(destination = "", options = {}) {
    if (this._isHaSoftphoneMode() && this._softphoneSnapshot?.can_control === false) return;
    if (this._starting || this._stopping) return;
    const softphoneAction = this._isHaSoftphoneMode();
    const mediaIntentToken = softphoneAction ? {} : null;
    if (
      softphoneAction &&
      (
        this._otherPhoneOwnsBrowserMedia() ||
        !voipStackEngine.tryAcquireMediaIntent(
          this._getSoftphoneEndpointId(),
          mediaIntentToken,
        ) ||
        !voipStackEngine.activateSoftphoneController(this, this._softphoneRuntimeKey(), this._getSoftphoneEndpointId())
      )
    ) {
      voipStackEngine.releaseMediaIntent(mediaIntentToken);
      this._showError("This browser is already handling another phone call.");
      return;
    }
    const operationId = ++this._callOperationId;
    this._starting = true;
    this._errorMsg = "";
    this._render();

    try {
      const deviceInfo = await this._getDeviceInfo();
      if (operationId !== this._callOperationId) return;
      if (softphoneAction) {
        return await this._startHaSoftphoneCall(deviceInfo, operationId, destination, options);
      }
      if (supportsHaClient(deviceInfo)) {
        throw new Error("Set card mode to Home Assistant softphone to call from HA");
      }
      if (!deviceInfo?.host) throw new Error("Device not available");
      this._activeDeviceInfo = deviceInfo;
      if (this._mirrorKeypadOpen) {
        const manualTarget = this._mirrorManualTarget.trim();
        if (!manualTarget) throw new Error("No destination entered");
        if (!this._startCallService) throw new Error("ESP start_call service not available");
        const [domain, service] = this._startCallService.split(".", 2);
        if (!domain || !service) throw new Error("Invalid ESP start_call service");
        await this._hass.callService(domain, service, { dest: manualTarget });
        this._mirrorKeypadOpen = false;
      } else {
        await this._pressEspButton(this._callButtonEntityId, "Call");
      }
    } catch (err) {
      if (operationId !== this._callOperationId) return;
      this._showError(err.message || String(err));
      if (
        softphoneAction &&
        voipStackEngine.endpointId === this._getSoftphoneEndpointId() &&
        (!voipStackEngine.callId || voipStackEngine.callId === this._sessionCallId())
      ) await voipStackEngine.close("start_error");
      else await this._cleanup();
    } finally {
      if (mediaIntentToken) voipStackEngine.releaseMediaIntent(mediaIntentToken);
      if (operationId === this._callOperationId) {
        this._starting = false;
        this._ensureHaSoftphoneAudioPath(this._softphoneSnapshot || {});
        this._render();
      }
    }
  }

  async _startHaSoftphoneCall(softphoneInfo, operationId, destination = "", options = {}) {
    const manualTarget = String(destination || (this._softphoneKeypadOpen ? this._softphoneManualTarget : "")).trim();
    if (this._softphoneKeypadOpen && !manualTarget) throw new Error("No destination entered");
    const target = manualTarget ? {name: manualTarget, manual: true} : this._getSoftphoneTargetDevice();
    const callee = publicDialTarget(target);
    if (!callee) throw new Error("No endpoint available");
    this._softphoneKeypadOpen = false;
    this._render();

    const scope = this._softphoneRequestScope();
    const sessionInfo = {
      ...(softphoneInfo || {}),
      ...scope,
      device_id: scope.device_id || "",
      name: this._getHaName(),
      audio_mode: target.audio_mode || "full_duplex",
      microphone_anti_alias: this._microphoneAntiAliasEnabled(),
      softphone: true,
    };
    this._activeDeviceInfo = sessionInfo;
    await voipStackEngine.prepareAudioCall({ needsMicrophone: true });
    if (operationId !== this._callOperationId) return;
    let { sendVideo, receiveVideo } = softphoneOutgoingVideoIntent(
      this._softphoneSnapshot || {}, target, options,
    );
    if (sendVideo) {
      const permitted = await voipStackEngine.prepareVideoCameraPermission({
        endpointId: this._getSoftphoneEndpointId(),
      });
      // Settings can change while the browser permission prompt is open.
      // Its result permits a camera; it cannot restore a revoked phone intent.
      ({ sendVideo, receiveVideo } = softphoneOutgoingVideoIntent(
        this._softphoneSnapshot || {}, target, options,
      ));
      sendVideo = sendVideo && permitted;
    }
    if (operationId !== this._callOperationId) return;
    const reply = await voipStackEngine.startHaSoftphone(callee, sessionInfo, {
      ...scope,
      callee,
      sendVideo,
      receiveVideo,
      // Card recreation and dashboard navigation do not cancel a SIP call:
      // media ownership lives in the page-level engine.  Only a newer user
      // operation on this card may supersede the start transaction.
      shouldAbort: () => operationId !== this._callOperationId,
    });
    if (reply && !reply.superseded && operationId === this._callOperationId) {
      if (reply.schema_version === 2) await this._loadSoftphoneState();
      else this._applySoftphoneSnapshot(reply);
    }
    return reply;
  }

  async _loadMailbox(more = false) {
    const request = ++this._mailboxRequest;
    try {
      const endpointId = this._getSoftphoneEndpointId();
      const offset = more ? this._mailboxOffset : 0;
      const result = await this._hass.callWS({ type: "voip_stack/voicemail/list", endpoint_id: endpointId, offset });
      if (request !== this._mailboxRequest || endpointId !== this._getSoftphoneEndpointId()) return;
      const messages = result.messages || [];
      this._mailboxMessages = [...new Map([...(more ? this._mailboxMessages : []), ...messages]
        .map((message) => [message.id, message])).values()];
      this._mailboxOffset = offset + messages.length;
      this._mailboxTotal = result.total || 0;
      this._renderMailbox();
    } catch (err) {
      if (request === this._mailboxRequest) this._showError(err.message || String(err));
    }
  }

  _renderMailbox() {
    const panel = this._els?.voicemailPanel;
    if (!panel) return;
    panel.replaceChildren();
    if (!this._mailboxMessages.length) {
      panel.textContent = this._t("No messages");
      return;
    }
    for (const message of this._mailboxMessages) {
      const row = document.createElement("div");
      row.style.cssText = "display:flex;align-items:center;gap:8px;padding:6px 0";
      const createdAt = new Date(message.created_at * 1000).toLocaleString(this._hass?.language);
      const messageLabel = `${message.caller}, ${createdAt}`;
      const play = document.createElement("button");
      play.type = "button";
      play.className = "settings-btn";
      play.style.cssText = "flex:1;min-width:0;white-space:normal;text-align:left";
      play.textContent = `${message.read ? "" : "● "}${message.caller} · ${createdAt}`;
      play.setAttribute("aria-label", `${this._t("Listen")}: ${messageLabel}`);
      play.disabled = this._mailboxBusy;
      play.onclick = () => this._mailboxMessage(message.id, false);
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "settings-btn";
      remove.textContent = this._t("Delete");
      remove.setAttribute("aria-label", `${this._t("Delete")}: ${messageLabel}`);
      remove.disabled = this._mailboxBusy;
      remove.onclick = () => this._mailboxMessage(message.id, true);
      row.append(play, remove);
      panel.appendChild(row);
    }
    if (this._mailboxOffset < this._mailboxTotal) {
      const older = document.createElement("button");
      older.type = "button";
      older.className = "settings-btn";
      older.textContent = this._t("Older messages");
      older.disabled = this._mailboxBusy;
      older.onclick = () => this._loadMailbox(true);
      panel.appendChild(older);
    }
  }

  async _mailboxMessage(messageId, remove) {
    if (this._mailboxBusy || !this._isHaSoftphoneMode()) return;
    const endpointId = this._getSoftphoneEndpointId();
    const active = ["calling", "remote_ringing", "ringing", "answering", "in_call", "held", "connecting", "terminating"]
      .includes(this._softphoneSnapshot?.state);
    let callId = active ? this._sessionCallId() : "";
    if (callId && callId !== this._mailboxCallId) {
      this._showError("End the current call before opening voicemail.");
      return;
    }
    this._mailboxBusy = true;
    this._renderMailbox();
    let unsubscribe = null;
    let timer = null;
    try {
      if (!callId) {
        // Mailbox playback and DTMF are an audio application. Override this
        // call's intent before camera permission/preparation, never the phone preference.
        const reply = await this._startCall("*97", { sendVideo: false });
        callId = reply?.call_id || "";
        if (!callId || reply?.superseded) throw new Error("The voicemail call could not start.");
        this._mailboxCallId = callId;
      }
      const snapshot = await this._hass.callWS({
        type: "voip_stack/voicemail/list", endpoint_id: endpointId, call_id: callId, message_id: messageId,
      });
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
          if (data.call_id === callId && data.mailbox_id === endpointId &&
              data.message_id === messageId && data.operation === "deleted") confirm(true);
        }, "voip_stack_voicemail_operation");
        timer = setTimeout(() => confirm(false), 10000);
      }
      for (const digit of digits + (remove ? "2" : "")) {
        if (this._getSoftphoneEndpointId() !== endpointId || voipStackEngine.callId !== callId ||
            !voipStackEngine.sendDtmf(digit)) throw new Error("The voicemail call has ended.");
      }
      if (confirmation) {
        if (!await confirmation) throw new Error("Voicemail deletion was not confirmed.");
        if (this._sessionCallId() === callId) await this._hangup();
      }
    } catch (err) {
      if (this._getSoftphoneEndpointId() === endpointId) {
        const failure = err.message || String(err);
        let cleanupFailure = "";
        if (callId && this._sessionCallId() === callId && this._mailboxCallId === callId) {
          await this._hangup();
          cleanupFailure = this._errorMsg;
        }
        if (this._getSoftphoneEndpointId() === endpointId) {
          this._showError(cleanupFailure && cleanupFailure !== failure ? `${failure} ${cleanupFailure}` : failure);
        }
      }
    } finally {
      if (timer) clearTimeout(timer);
      if (unsubscribe) unsubscribe();
      this._mailboxBusy = false;
      await this._loadMailbox();
      this._render();
    }
  }

  async _answer(options = {}) {
    const softphoneAction = this._isHaSoftphoneMode();
    const endpointId = this._getSoftphoneEndpointId();
    const callId = String(options.callId || this._sessionCallId() || "");
    const lifecycle = this._lifecycleGeneration;
    try {
      if (!softphoneAction || !callId) return await this._answerOnce(options);
      if (this._softphoneSnapshot?.can_control !== false && phoneCallPresentation(this._softphoneSnapshot).incoming) {
        this._showError("");
      }
      return await voipStackEngine.coalesceSoftphoneAnswer(endpointId, callId,
        () => this._answerOnce({...options, callId}));
    } catch (error) {
      if (lifecycle !== this._lifecycleGeneration ||
          (softphoneAction && (this._getSoftphoneEndpointId() !== endpointId || this._sessionCallId() !== callId))) return;
      this._showError(error.message || String(error));
    }
  }

  async _answerOnce(options = {}) {
    if (this._isHaSoftphoneMode() && this._softphoneSnapshot?.can_control === false) return;
    if (this._isHaSoftphoneMode() && !phoneCallPresentation(this._softphoneSnapshot).incoming) return;
    if (this._starting || this._stopping) return;
    const softphoneAction = this._isHaSoftphoneMode();
    const callId = softphoneAction
      ? String(options.callId || this._sessionCallId() || "")
      : "";
    if (softphoneAction && !callId) return;
    const mediaIntentToken = softphoneAction ? {} : null;
    if (
      softphoneAction &&
      (
        this._otherPhoneOwnsBrowserMedia() ||
        !voipStackEngine.tryAcquireMediaIntent(
          this._getSoftphoneEndpointId(),
          mediaIntentToken,
        ) ||
        !voipStackEngine.activateSoftphoneController(this, this._softphoneRuntimeKey(), this._getSoftphoneEndpointId())
      )
    ) {
      voipStackEngine.releaseMediaIntent(mediaIntentToken);
      this._showError("This browser is already handling another phone call.");
      return;
    }
    const operationId = ++this._callOperationId;
    this._starting = true;
    this._softphoneKeypadOpen = false;
    this._mirrorKeypadOpen = false;
    this._errorMsg = "";
    this._render();
    let claimedSoftphoneMedia = false;

    try {
      const deviceInfo = await this._getDeviceInfo();
      if (operationId !== this._callOperationId) return;
      if (!deviceInfo?.device_id) throw new Error("Device not found");
      this._activeDeviceInfo = deviceInfo;
      if (softphoneAction) {
        if (
          this._sessionCallId() !== callId ||
          !phoneCallPresentation(this._softphoneSnapshot).incoming
        ) return;
        const wantsVideo = Boolean(
          this._softphoneSupportsVideo() &&
          this._softphoneSnapshot?.video_camera_send_enabled &&
          (typeof options.sendVideo === "boolean" ? options.sendVideo : this._softphoneSnapshot?.send_video)
        );
        const audioDirection = String(
          this._softphoneSnapshot?.audio_direction || "sendrecv"
        ).toLowerCase();
        await voipStackEngine.prepareAudioCall({
          needsMicrophone: ["sendonly", "sendrecv"].includes(audioDirection),
        });
        if (
          operationId !== this._callOperationId ||
          this._sessionCallId() !== callId
        ) return;
        // Preserve Send Camera intent for a later in-dialog video offer,
        // without opening the camera while answering an audio-only offer.
        // Auto answer still supplies its separately preflighted permission.
        const sendVideo = wantsVideo
          ? typeof options.videoPermission === "boolean"
            ? options.videoPermission
            : this._softphoneSnapshot?.video_offered
              ? await voipStackEngine.prepareVideoCameraPermission({
                  endpointId: this._getSoftphoneEndpointId(),
                })
              : true
          : false;
        if (
          operationId !== this._callOperationId ||
          this._sessionCallId() !== callId ||
          !phoneCallPresentation(this._softphoneSnapshot).incoming
        ) return;
        this._activeDeviceInfo = {
          ...(deviceInfo || {}),
          ...this._softphoneRequestScope(),
          device_id: this._getConfigDeviceId(),
          softphone: true,
        };
        const alreadyOwned = voipStackEngine.ownsSoftphoneSession(
          callId,
          this._getSoftphoneEndpointId(),
        );
        this._markSoftphoneMediaOwner(callId);
        claimedSoftphoneMedia = !alreadyOwned;
        await this._hass.callService("voip_stack", "answer", {
          ...this._softphoneServiceScope(),
          call_id: callId,
          send_video: sendVideo,
          ...(typeof options.acceptVideo === "boolean" ? {accept_video:options.acceptVideo} : {}),
          media_client_id: voipStackEngine.mediaClientId,
        });
        // The backend can commit a local or SIP answer and publish in_call
        // before the service promise resolves. While this operation owns the
        // start gate those events deliberately cannot attach media, so refresh
        // the authoritative snapshot once and let the finally block reconcile
        // the selected media path.
        await this._loadSoftphoneState();
        // The page-level engine, not this transient Lovelace element, owns
        // the media session.  If HA recreates the card while the service call
        // is in flight, the replacement adopts the authoritative backend
        // state; the detached element must never compensate with a hangup.
        return this._softphoneSnapshot;
      }

      await this._pressEspButton(this._callButtonEntityId, "Call");
    } catch (err) {
      if (operationId !== this._callOperationId) throw err;
      const endpointId = this._getSoftphoneEndpointId();
      if (
        claimedSoftphoneMedia &&
        voipStackEngine.ownsSoftphoneSession(callId, endpointId) &&
        !(
          voipStackEngine.active &&
          voipStackEngine.endpointId === endpointId &&
          voipStackEngine.callId === callId
        )
      ) {
        voipStackEngine.releaseSoftphoneSession(callId, endpointId);
      }
      throw err;
    } finally {
      if (mediaIntentToken) voipStackEngine.releaseMediaIntent(mediaIntentToken);
      if (operationId === this._callOperationId) {
        this._starting = false;
        this._ensureHaSoftphoneAudioPath(this._softphoneSnapshot || {});
        this._render();
      }
    }
  }

  async _decline() {
    if (this._stopping) return;
    const softphoneAction = this._isHaSoftphoneMode();
    if (softphoneAction && !phoneCallPresentation(this._softphoneSnapshot).incoming) return;
    const callId = softphoneAction ? String(this._sessionCallId() || "") : "";
    if (softphoneAction && !callId) return;
    const operationId = ++this._callOperationId;
    this._starting = false;
    this._stopping = true;
    this._errorMsg = "";
    this._render();

    try {
      if (softphoneAction) {
        if (this._sessionCallId() !== callId) return;
        await voipStackEngine.terminateSoftphoneCall("decline", {
          ...this._softphoneServiceScope(),
          endpoint_id: this._getSoftphoneEndpointId(),
          call_id: callId,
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
        if (softphoneAction) await this._loadSoftphoneState();
        this._render();
      }
    }
  }

  async _hangup() {
    if (this._stopping) return;
    const wasSoftphone = this._isSoftphoneContext();
    const operationId = ++this._callOperationId;
    const callId = wasSoftphone ? String(this._sessionCallId() || "") : "";
    this._starting = false;
    this._stopping = true;
    this._errorMsg = "";
    if (wasSoftphone && callId) {
      // Shed camera/decode/WebSocket work before waiting on HA call control.
      // The engine keeps the SIP/audio claim, so a rejected request remains
      // visible and Hangup can be retried.
      void voipStackEngine.suspendVideoForHangup(
        callId,
        this._getSoftphoneEndpointId(),
      );
    }
    this._render();

    try {
      if (wasSoftphone && callId) {
        await voipStackEngine.terminateSoftphoneCall("hangup", {
          ...this._softphoneServiceScope(),
          endpoint_id: this._getSoftphoneEndpointId(),
          call_id: callId,
        });
      } else if (!wasSoftphone) {
        // Mirror mode: Hangup is the ESP's Decline button. Firmware maps
        // decline during in_call to stop(), and idle is a no-op.
        await this._pressEspButton(this._declineButtonEntityId, "Decline");
      }
    } catch (err) {
      console.error("Hangup error:", err);
      this._showError(err.message || String(err));
    }

    if (wasSoftphone && operationId === this._callOperationId) {
      await this._loadSoftphoneState();
    }

    if (operationId === this._callOperationId) {
      this._stopping = false;
      this._render();
    }
  }

  async _cleanup() {
    const wasSoftphone = this._isSoftphoneContext();
    const callId = wasSoftphone ? String(this._sessionCallId() || "") : "";
    const endpointId = wasSoftphone ? this._getSoftphoneEndpointId() : "";
    if (
      callId &&
      (
        (voipStackEngine.endpointId === endpointId && voipStackEngine.callId === callId) ||
        voipStackEngine.ownsSoftphoneSession(callId, endpointId)
      )
    ) {
      voipStackEngine.releaseSoftphoneSession(callId, endpointId);
      if (voipStackEngine.endpointId === endpointId && voipStackEngine.callId === callId) {
        await voipStackEngine.close("card_cleanup");
      }
    }
    this._activeDeviceInfo = null;
    // Media cleanup does not own the backend phone projection or selection.
  }

  async _tryAutoAnswer(options = {}) {
    if (this._isHaSoftphoneMode() && this._softphoneSnapshot?.can_control === false) return;
    if (this._isHaSoftphoneMode() && !phoneCallPresentation(this._softphoneSnapshot).incoming) return;
    const requirePersistentPermission = options.requirePersistentPermission !== false;
    const softphoneAction = this._isHaSoftphoneMode();
    const pagingAutoAnswer = softphoneAction && isPagingAutoAnswer(this._softphoneSnapshot);
    const lifecycleGeneration = this._lifecycleGeneration;
    const callId = softphoneAction
      ? String(options.callId || this._sessionCallId() || "")
      : "";
    try {
      const audioDirection = String(
        this._softphoneSnapshot?.audio_direction || "sendrecv"
      ).toLowerCase();
      const needsMicrophone = ["sendonly", "sendrecv"].includes(audioDirection);
      // Check the browser can open the media it needs to auto-answer. Usually
      // the microphone was already checked when the card was first shown, so
      // the result is known or a prompt for it is still open. If the
      // microphone is unavailable we can't auto-answer, so let the call ring,
      // answering by hand asks for permission again if the browser isn't denied.
      // Non-softphone ESP mirror cards answer by pressing the ESP's Call
      // button, so they never use browser media and skip this check.
      // requirePersistentPermission is usually true, but set false to skip this
      // check when opening a URL with voip_answer=1, which usually indicates
      // a user is responding to a call so we want to answer regardless of
      // existing browser permissions then prompt for permission if needed.
      if (softphoneAction && requirePersistentPermission && needsMicrophone) {
        // This may wait on a microphone prompt that is still open. If the card
        // was detached or reconfigured in the meantime, drop this attempt.
        const media = await voipStackEngine.checkAutoAnswerMedia("audio");
        if (lifecycleGeneration !== this._lifecycleGeneration) return;
        if (!media.ready) {
          _voip_log.info("voip: auto-answer skipped, microphone unavailable");
          return;
        }
      }
      let videoPermission;
      if (
        softphoneAction &&
        !pagingAutoAnswer &&
        this._softphoneSupportsVideo() &&
        this._softphoneSnapshot?.video_offered &&
        this._softphoneSnapshot?.video_camera_send_enabled &&
        this._softphoneSnapshot?.send_video
      ) {
        // Check video permission, but don't skip auto-answer, proceed
        // regardless with receive-only video if needed.
        // A notification answer is a user action and may retry a cached denial.
        videoPermission = requirePersistentPermission
          ? (await voipStackEngine.checkAutoAnswerMedia("video")).ready
          : await voipStackEngine.prepareVideoCameraPermission({
            endpointId: this._getSoftphoneEndpointId(),
          });
        if (lifecycleGeneration !== this._lifecycleGeneration) return;
      }
      if (softphoneAction) {
        if (
          lifecycleGeneration !== this._lifecycleGeneration ||
          !this._isSoftphoneController() ||
          (requirePersistentPermission && !this._autoAnswer && !isPagingAutoAnswer(this._softphoneSnapshot))
        ) return;
        if (
          !callId ||
          this._sessionCallId() !== callId ||
          !phoneCallPresentation(this._softphoneSnapshot).incoming
        ) return;
      }
      // The media is available or not needed: try answering
      _voip_log.info("voip: auto-answering call");
      await this._answer({ callId, videoPermission, ...(pagingAutoAnswer ? { sendVideo: false } : {}) });
    } catch (e) {
      console.warn("voip: auto-answer failed", e);
    } finally {
      if (!softphoneAction || !callId || this._autoAnswerCallId === callId) {
        this._autoAnswering = false;
        this._autoAnswerCallId = "";
      }
      if (this.isConnected) this._render();
    }
  }

  async _toggleAutoAnswer() {
    this._settingsOpen = true;
    if (!this._isHaSoftphoneMode() && this._autoAnswerSwitchEntityId) {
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
          ...this._softphoneServiceScope(),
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
    if (this._isHaSoftphoneMode()) {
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
          ...this._softphoneServiceScope(),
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
        this._maybeAutoAnswer(this._softphoneSnapshot || {});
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
            option.textContent = device.label +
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
    if (this._settingsOpen && this._isHaSoftphoneMode()) {
      void this._refreshMediaDeviceOptions();
    } else if (this._settingsOpen && this._hass?.connection?.sendMessagePromise) {
      void this._loadAvailableDevices();
    }
  }

  async _toggleRecording() {
    if (this._recordingBusy) return;
    const deviceId = this._getConfigDeviceId() || this._softphoneSnapshot?.device_id;
    const callId = this._softphoneSnapshot?.call_id;
    if (!deviceId || !callId || this._softphoneSnapshot?.state !== "in_call") return;
    const service = this._softphoneSnapshot?.recording?.active ? "stop_recording" : "start_recording";
    this._recordingBusy = true;
    this._render();
    try {
      await this._hass.callService("voip_stack", service, {device_id: deviceId, call_id: callId});
      await this._loadSoftphoneState();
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
        generation: Number(this._softphoneSnapshot?.generation || 0), destination: "", manual: "", keypad: false};
      this._settingsOpen = false;
    }
    this._render();
  }

  async _submitTransfer() {
    const draft = this._transferDraft;
    if (!draft || this._transferBusy || draft.callId !== this._sessionCallId() || this._getEspState() !== "in_call") return;
    if ((draft.deviceId != null && draft.deviceId !== this._getConfigDeviceId()) ||
        (draft.generation != null && draft.generation !== Number(this._softphoneSnapshot?.generation || 0))) return;
    const destination = draft.keypad ? draft.manual.trim() : publicDialTarget(this._getSoftphoneTargetDevice());
    if (!destination) { this._showError("No destination entered"); return; }
    const operation = {draft, callId: draft.callId, deviceId: this._getConfigDeviceId(),
      generation: Number(this._softphoneSnapshot?.generation || 0)};
    this._transferBusy = operation;
    this._errorMsg = "";
    this._render();
    try {
      const result = await this._hass.callWS({
        type: "call_service", domain: "voip_stack", service: "transfer", return_response: true,
        service_data: {device_id: this._getConfigDeviceId(), call_id: draft.callId, destination},
      });
      if (this._transferBusy !== operation || this._transferDraft !== draft || this._sessionCallId() !== draft.callId) return;
      const cancelled = Number(result?.response?.status) === 487 && result?.response?.state === "cancelled";
      if (!result?.response?.success && !cancelled) throw new Error(this._t("Transfer failed") + (result?.response?.status ? ` (${result.response.status})` : ""));
      this._transferDraft = null;
    } catch (err) {
      if (this._transferBusy === operation && this._transferDraft === draft && this._sessionCallId() === draft.callId) this._showError(err.message || String(err));
    } finally {
      if (this._transferBusy === operation) {
        this._transferBusy = null;
        this._render();
      }
    }
  }

  async _parkCall() {
    if (this._parkingBusy || this._getEspState() !== "in_call") return;
    const softphone = this._isHaSoftphoneMode();
    if (softphone && this._softphoneSnapshot?.can_control === false) return;
    const deviceId = this._getConfigDeviceId() || this._softphoneSnapshot?.device_id;
    const callId = this._sessionCallId();
    if (!deviceId || !callId) return;
    const callGeneration = () => Number(softphone
      ? this._softphoneSnapshot?.generation : this._mirroredCallGeneration) || 0;
    const generation = callGeneration();
    const current = () => (this._getConfigDeviceId() || this._softphoneSnapshot?.device_id) === deviceId &&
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
    if (this._isHaSoftphoneMode()) return this._softphoneSnapshot?.voicemail || {};
    return this._availableDevices.find((device) => this._deviceMatchesConfig(device))?.voicemail || {};
  }

  async _setMailboxEnabled(enabled) {
    if (this._mailboxSettingsBusy) return;
    const deviceId = this._getConfigDeviceId() || this._softphoneSnapshot?.device_id;
    if (!deviceId) return;
    this._mailboxEnabledPending = enabled;
    this._mailboxSettingsBusy = true;
    this._render();
    try {
      await this._hass.callService("voip_stack", "set_voicemail_settings", {device_id: deviceId, enabled});
      if (this._isHaSoftphoneMode()) await this._loadSoftphoneState();
      else await this._loadAvailableDevices();
    } catch (err) {
      this._showError(err.message || String(err));
    } finally {
      this._mailboxSettingsBusy = false;
      this._render();
    }
  }

  _readBrowserPreferences() {
    const deviceId = this._phonePreferenceStorageId();
    if (deviceId) {
      try {
        this._ringtoneEnabled = localStorage.getItem(`voip_ringtone_${deviceId}`) === "true";
        this._micAntiAliasEnabled =
          localStorage.getItem(`voip_microphone_anti_alias_${deviceId}`) !==
          "false";
      } catch (_) {}
    }
  }

  _toggleRingtone() {
    this._settingsOpen = true;
    this._ringtoneEnabled = !this._ringtoneEnabled;
    const deviceId = this._phonePreferenceStorageId();
    if (deviceId) {
      try {
        localStorage.setItem(`voip_ringtone_${deviceId}`, this._ringtoneEnabled.toString());
      } catch (_) {}
    }
    voipStackEngine.dispatchEvent?.(new CustomEvent("phone-preferences", {detail:deviceId}));
    if (this._ringtoneEnabled) voipStackEngine.unlockRingtone();
    this._syncRingtoneRequest(this._getEspState());
    this._render();
  }

  _toggleMicrophoneAntiAlias() {
    this._settingsOpen = true;
    this._micAntiAliasEnabled = !this._micAntiAliasEnabled;
    const deviceId = this._phonePreferenceStorageId();
    if (deviceId) {
      try {
        localStorage.setItem(
          `voip_microphone_anti_alias_${deviceId}`,
          this._micAntiAliasEnabled.toString(),
        );
      } catch (_) {}
    }
    voipStackEngine.dispatchEvent?.(new CustomEvent("phone-preferences", {detail:deviceId}));
    this._render();
  }

  _videoCameraPendingMatches(pending) {
    const snapshot = this._softphoneSnapshot || {};
    return this._isHaSoftphoneMode() && pending.lifecycle === this._lifecycleGeneration &&
      pending.deviceId === this._softphoneServiceScope().device_id &&
      pending.endpointId === this._getSoftphoneEndpointId() &&
      pending.callId === this._sessionCallId() && pending.generation === Number(snapshot.generation || 0) &&
      (!pending.established || isEstablishedCallState(snapshot.state));
  }

  _videoCameraControlState() {
    const snapshot = this._softphoneSnapshot || {};
    const established = isEstablishedCallState(snapshot.state);
    const mediaEffective = ["idle", "unavailable"].includes(snapshot.state) ? null
      : voipStackEngine.videoCameraEnabledFor?.(this._getSoftphoneEndpointId(), this._sessionCallId());
    const effective = mediaEffective ?? (established
      ? !!snapshot.video_active && ["sendonly", "sendrecv"].includes(snapshot.video_direction)
      : !!snapshot.send_video);
    const pending = this._videoCameraPending;
    if (pending) {
      if (!this._videoCameraPendingMatches(pending)) this._videoCameraPending = null;
      else {
        // A later controller can supersede this UI request. Same-state
        // camera updates deliberately do not advance call sequence/revision.
        if (pending.confirmed && this._softphoneStateEpoch > pending.confirmationEpoch &&
            (snapshot.send_video !== pending.next || snapshot.video_requested !== pending.next)) {
          pending.superseded = true;
        }
        const acknowledged = pending.appliesToCall
          ? pending.rejected || pending.superseded || mediaEffective === pending.next ||
            (pending.confirmed && !pending.next && !snapshot.video_active && mediaEffective == null)
          : pending.superseded || !!snapshot.send_video === pending.next;
        if (pending.settled && acknowledged) this._videoCameraPending = null;
      }
    }
    return {pending: this._videoCameraPending, value: this._videoCameraPending?.next ?? effective};
  }

  async _toggleVideoCamera(enabled) {
    this._settingsOpen = true;
    const next = Boolean(enabled);
    if (!this._isHaSoftphoneMode()) {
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
    const scope = this._softphoneServiceScope();
    if (!scope.device_id) return;
    const snapshot = this._softphoneSnapshot || {};
    const requestScope = this._softphoneRequestScope();
    const pending = this._videoCameraPending = {
      next, deviceId: scope.device_id, endpointId: this._getSoftphoneEndpointId(),
      callId: this._sessionCallId(), generation: Number(snapshot.generation || 0),
      lifecycle: this._lifecycleGeneration, established: isEstablishedCallState(snapshot.state), settled: false,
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
      pending.appliesToCall = this._softphoneSnapshot?.state === "in_call";
      await this._hass.callService("voip_stack", "set_send_video", {...scope, send_video: next});
      if (!current()) return;
      pending.settled = true;
      const acknowledged = pending.appliesToCall
        ? voipStackEngine.videoCameraEnabledFor?.(pending.endpointId, pending.callId) === next
        : !!this._softphoneSnapshot?.send_video === next;
      if (!acknowledged) {
        // One read after our RPC correlates negative outcomes, including an
        // identical retry rejection. Preference pushes and old rejections
        // while the RPC is running cannot acknowledge this operation.
        const epoch = this._softphoneStateEpoch;
        const result = await this._hass.callWS({type: "voip_stack/ha_softphone_state", ...requestScope});
        if (!current()) return;
        pending.confirmed = true;
        pending.confirmationEpoch = this._softphoneStateEpoch;
        const sameCall = this._softphoneSnapshotMatches(result) && result.call_id === pending.callId &&
          Number(result.generation || 0) === pending.generation;
        pending.superseded = !sameCall || result.send_video !== next ||
          (pending.appliesToCall && result.video_requested !== next);
        if (sameCall) {
          pending.rejected = !!result.video_failure_reason || ["rejected", "degraded"].includes(result.video_status) ||
            (next && (!result.video_negotiated || !["sendonly", "sendrecv"].includes(result.video_direction)));
          if (epoch === this._softphoneStateEpoch) {
            this._applySoftphoneSnapshot(result);
            voipStackEngine.rememberSoftphoneState(this._softphoneSnapshot);
          }
        }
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
    const espMode = !this._isHaSoftphoneMode();
    const next = espMode
      ? this._entityState(this._dndSwitchEntityId).toLowerCase() !== "on"
      : !this._softphoneDnd;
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
    this._softphoneDnd = next;
    this._render();
    try {
      await this._hass.callService("voip_stack", "set_dnd", {
        ...this._softphoneServiceScope(),
        dnd: next,
      });
      await this._loadSoftphoneState();
    } catch (err) {
      this._softphoneDnd = !next;
      this._showError(err.message || String(err));
    }
    this._render();
  }

  _populateGroupSuggestions(input, datalist, groups, selected) {
    if (!input) return;
    const current = String(selected || "").trim();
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

  _renderRoutingControls(showSettingsPanel) {
    const panel = this._els?.routingPanel;
    if (!panel) return;
    const deviceId = this._getConfigDeviceId() || this._softphoneSnapshot?.device_id;
    panel.hidden = !(showSettingsPanel && deviceId &&
      this._hass?.services?.voip_stack?.set_phone_settings);
    if (panel.hidden) return;
    const entries = this._rosterEntries || [];
    const self = entries.find((entry) => entry.metadata?.device_id === deviceId);
    const policy = self?.metadata?.call_policy || {};
    const names = entries.filter((entry) => entry.enabled !== false && entry !== self)
      .map(publicDialTarget).filter(Boolean);
    for (const [field, slot] of [
      ["forward_to", "always"], ["busy_to", "busy"], ["unavailable_to", "unavailable"],
    ]) {
      const controls = this._els.routingControls[field];
      if (!controls) continue;
      controls.input.disabled = !!this._routingSettingsBusy;
      if (this.shadowRoot?.activeElement === controls.input) continue;
      const target = policy[slot]?.target || "";
      const destination = entries.find((entry) => entry.metadata?.endpoint_id === target);
      this._populateGroupSuggestions(controls.input, controls.options, names, destination?.name || target);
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
    const destination = entries.find((entry) => entry.metadata?.endpoint_id === target);
    const saved = this._savedRingingDraft;
    if (saved && this._ringingDraft === saved) {
      const self = entries.find((entry) => entry.metadata?.device_id === deviceId);
      const requested = String(saved.destination || "").trim();
      const sameTarget = ["none", "hangup"].includes(saved.action) ||
        (saved.action === "voicemail" && !requested
          ? target === self?.metadata?.endpoint_id
          : requested === target || [destination?.name, destination?.id, destination?.extension,
            destination?.metadata?.extension].some(value => value && this._samePeerName(value, requested)));
      const sameAction = saved.action === "none" ? !policy.no_answer :
        policy.no_answer?.kind === (saved.action === "forward" ? "contact" : saved.action);
      const confirmed = (saved.enabled
        ? policy.ringing_timeout != null && Number(policy.ringing_timeout) === Number(saved.seconds)
        : policy.ringing_timeout == null) && sameAction && sameTarget;
      if (confirmed) {
        this._ringingDraft = null;
        this._savedRingingDraft = null;
      }
    }
    const draft = this._ringingDraft || {
      enabled: policy.ringing_timeout != null,
      seconds: policy.ringing_timeout ?? "",
      action: policy.no_answer?.kind === "contact" ? "forward" : (policy.no_answer?.kind || "none"),
      destination: destination?.name || target,
    };
    controls.enabled.checked = draft.enabled;
    controls.seconds.value = draft.seconds;
    controls.action.value = draft.action;
    const mailboxOption = Array.from(controls.action.options || []).find((option) => option.value === "voicemail");
    if (mailboxOption) mailboxOption.disabled = !this._phoneMailbox().available;
    controls.destination.value = draft.destination;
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

  _editRingingPolicy() {
    const controls = this._els?.ringingControls;
    if (!controls) return;
    this._ringingDraft = {
      deviceId: this._getConfigDeviceId() || this._softphoneSnapshot?.device_id,
      enabled: controls.enabled.checked,
      seconds: controls.seconds.value,
      action: controls.action.value,
      destination: controls.destination.value,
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
    if (!["none", "hangup", "forward", "voicemail"].includes(draft.action)) {
      this._showError("Choose a no-answer action.");
      return;
    }
    data.no_answer_action = draft.action;
    if (["forward", "voicemail"].includes(draft.action)) {
      data.no_answer_to = String(draft.destination || "").trim();
      if (!data.no_answer_to && draft.action === "forward") {
        this._showError("Select a no-answer destination.");
        return;
      }
    }
    this._routingSettingsBusy = true;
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
    const deviceId = this._getConfigDeviceId() || this._softphoneSnapshot?.device_id;
    if (!deviceId || this._routingSettingsBusy) return;
    this._routingSettingsBusy = true;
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
    const ringGroups = this._availableSoftphoneGroups("ring");
    const conferenceGroups = this._availableSoftphoneGroups("conference");
    const softphoneMode = this._isHaSoftphoneMode();
    const mirror = softphoneMode ? null : voipStackEngine.phoneStateFor("", this._getConfigDeviceId());
    const extension = softphoneMode ? this._softphoneExtension : this._entityState(this._extensionTextEntityId);
    const ringGroup = softphoneMode ? this._softphoneGroups.ring_group : mirror?.ring_group ?? this._entityState(this._ringGroupsTextEntityId);
    const queues = softphoneMode ? queueDeclarationText(this._softphoneSnapshot?.queues)
      : mirror?.queues != null ? queueDeclarationText(mirror.queues) : this._entityState(this._queuesTextEntityId);
    const conferenceGroup = softphoneMode ? this._softphoneGroups.conference_group : this._entityState(this._conferenceGroupsTextEntityId);
    const conferenceRing = softphoneMode
      ? !!this._softphoneGroups.conference_ring
      : this._entityState(this._conferenceRingSwitchEntityId).toLowerCase() === "on";
    if (els.extensionRow) els.extensionRow.hidden = !softphoneMode && !this._extensionTextEntityId;
    if (els.extensionInput) {
      els.extensionInput.disabled = !softphoneMode && !this._extensionTextEntityId;
      if (els.extensionInput.value !== extension) els.extensionInput.value = extension;
    }
    if (els.ringGroupInput) els.ringGroupInput.disabled = !softphoneMode && !this._ringGroupsTextEntityId;
    if (els.queuesInput) els.queuesInput.disabled = !softphoneMode && !this._queuesTextEntityId;
    if (els.conferenceGroupInput) els.conferenceGroupInput.disabled = !softphoneMode && !this._conferenceGroupsTextEntityId;
    this._populateGroupSuggestions(els.ringGroupInput, els.ringGroupOptions, ringGroups, ringGroup);
    this._populateGroupSuggestions(els.queuesInput, els.queuesOptions, availableQueueNames(this._rosterEntries || []), queues);
    this._renderQueueStates();
    this._renderPagingGroups();
    this._populateGroupSuggestions(els.conferenceGroupInput, els.conferenceGroupOptions, conferenceGroups, conferenceGroup);
    if (els.conferenceRingCheckbox) {
      els.conferenceRingCheckbox.checked = conferenceRing;
      els.conferenceRingCheckbox.disabled =
        !conferenceGroup || (!softphoneMode && !this._conferenceRingSwitchEntityId);
    }
  }

  _pagingMembershipSnapshot() {
    const phone = voipStackEngine.phoneStateFor(
      this._isHaSoftphoneMode() ? this._getSoftphoneEndpointId() : "", this._getConfigDeviceId());
    if (Array.isArray(phone?.paging_groups)) return phone;
    return this._isHaSoftphoneMode() && Array.isArray(this._softphoneSnapshot?.paging_groups)
      ? this._softphoneSnapshot : null;
  }

  _renderPagingGroups() {
    const { pagingGroupRow: row, pagingGroupSelect: select, pagingGroupClear: clear } = this._els || {};
    if (!row || !select) return;
    const snapshot = this._pagingMembershipSnapshot();
    row.hidden = this._hass?.user?.is_admin !== true || !snapshot ||
      !this._hass?.services?.voip_stack?.set_phone_memberships;
    if (row.hidden) return;
    const choices = (this._rosterEntries || []).filter(entry => entry.metadata?.virtual_endpoint === "paging" && entry.metadata?.paging_group_id)
      .map(entry => ({ id: String(entry.metadata.paging_group_id), name: publicDisplayName(entry), enabled: entry.enabled !== false }))
      .sort((a, b) => a.name.localeCompare(b.name));
    const signature = JSON.stringify(choices);
    if (select.dataset.options !== signature) {
      const options = choices.map(choice => {
        const option = document.createElement("option");
        option.value = choice.id;
        option.textContent = choice.name + (choice.enabled ? "" : ` (${this._t("Unavailable")})`);
        return option;
      });
      if (!options.length) {
        const option = document.createElement("option");
        option.textContent = this._t("No paging groups configured.");
        option.disabled = true;
        options.push(option);
      }
      select.replaceChildren(...options);
      select.dataset.options = signature;
    }
    if (!this._routingSettingsBusy) {
      for (const option of select.options) option.selected = snapshot.paging_groups.includes(option.value);
    }
    select.disabled = !!this._routingSettingsBusy || !choices.length;
    if (clear) clear.disabled = !!this._routingSettingsBusy || !snapshot.paging_groups.length;
  }

  _renderQueueStates() {
    const container = this._els?.queueStates;
    if (!container) return;
    const snapshot = this._isHaSoftphoneMode() ? this._softphoneSnapshot
      : voipStackEngine.phoneStateFor("", this._getConfigDeviceId());
    const states = Array.isArray(snapshot?.queue_states) ? snapshot.queue_states : [];
    container.hidden = !states.length;
    if (container.contains?.(document.activeElement)) return;
    container.replaceChildren();
    for (const queue of states) {
      const row = document.createElement("div");
      row.className = "softphone-group-row";
      const label = document.createElement("span");
      label.textContent = String(queue.name || "");
      const reasons = Array.isArray(queue.unavailable_reasons) ? queue.unavailable_reasons : [];
      const reasonLabels = {queue_disabled: "Disabled", paused: "Paused", logged_out: "Logged out",
        offline: "Offline", dnd: "Do not disturb", busy: "Busy", reserved: "Reserved", wrap_up: "Wrap-up"};
      if (reasons.length) label.textContent += ` · ${this._t(reasonLabels[reasons[0]] || reasons[0])}`;
      label.title = [reasons.join(", "), queue.pause_reason,
        queue.wrap_up_remaining > 0 ? `Wrap-up: ${Math.ceil(queue.wrap_up_remaining)}s` : "",
        queue.reserved_queue_id ? `Reserved: ${queue.reserved_queue_id}` : "",
        queue.consecutive_misses > 0 ? `Unanswered: ${queue.consecutive_misses}` : ""].filter(Boolean).join(" · ");
      const select = document.createElement("select");
      select.setAttribute("aria-label", String(queue.name || ""));
      for (const [state, text] of [["available", "Available"], ["paused", "Paused"], ["logged_out", "Logged out"]]) {
        const option = document.createElement("option");
        option.value = state;
        option.textContent = this._t(text);
        select.appendChild(option);
      }
      select.value = queue.state;
      select.disabled = !!this._routingSettingsBusy;
      select.onchange = () => this._setQueueAgentState(queue.queue_id, select.value);
      row.append(label, select);
      container.appendChild(row);
    }
  }

  async _setQueueAgentState(queue, state) {
    const phone = this._isHaSoftphoneMode() ? this._getSoftphoneEndpointId() : this._getConfigDeviceId();
    if (!phone || this._routingSettingsBusy) return;
    this._routingSettingsBusy = true;
    this._render();
    try {
      await this._hass.callService("voip_stack", "set_queue_agent_state", { queue, phone, state });
      if (this._isHaSoftphoneMode()) await this._loadSoftphoneState();
    } catch (err) { this._showError(err.message || String(err)); }
    finally { this._routingSettingsBusy = false; this._render(); }
  }

  async _setGroupSetting(key, value) {
    if (key === "paging_groups") {
      if (this._routingSettingsBusy || this._hass?.user?.is_admin !== true || !this._pagingMembershipSnapshot()) return;
      const phone = this._isHaSoftphoneMode() ? this._getSoftphoneEndpointId() : this._getConfigDeviceId();
      if (!phone) return;
      this._routingSettingsBusy = true;
      this._settingsOpen = true;
      this._render();
      try {
        await this._hass.callService("voip_stack", "set_phone_memberships", { phone, field: key, value });
        if (this._isHaSoftphoneMode()) await this._loadSoftphoneState();
      } catch (err) { this._showError(err.message || String(err)); }
      finally { this._routingSettingsBusy = false; this._render(); }
      return;
    }
    if (key === "queues" || key === "ring_group") {
      this._settingsOpen = true;
      try {
        const phone = this._isHaSoftphoneMode() ? this._getSoftphoneEndpointId() : this._getConfigDeviceId();
        await this._hass.callService("voip_stack", key === "queues" ? "set_phone_queues" : "set_phone_memberships",
          key === "queues" ? { phone, queues: value } : { phone, field: key, value });
        if (this._isHaSoftphoneMode()) await this._loadSoftphoneState();
      } catch (err) { this._showError(err.message || String(err)); }
      this._render();
      return;
    }
    if (this._isHaSoftphoneMode()) {
      await this._setHaSoftphoneSettings({ [key]: value });
      return;
    }
    this._settingsOpen = true;
    try {
      if (key === "ring_group") {
        await this._setTextEntity(this._ringGroupsTextEntityId, value);
      } else if (key === "conference_group") {
        await this._setTextEntity(this._conferenceGroupsTextEntityId, value);
        if (!String(value || "").trim() && this._conferenceRingSwitchEntityId) {
          await this._setSwitchEntity(this._conferenceRingSwitchEntityId, false);
        }
      } else if (key === "conference_ring") {
        await this._setSwitchEntity(this._conferenceRingSwitchEntityId, !!value);
      }
    } catch (err) {
      this._showError(err.message || String(err));
    }
    this._render();
  }

  async _setExtensionSetting(value) {
    if (this._isHaSoftphoneMode()) {
      await this._setHaSoftphoneSettings({ extension: value });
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

  async _setHaSoftphoneSettings(patch) {
    if (!this._isHaSoftphoneMode() || !this._hass?.connection) return;
    if (!this._canConfigureHaSoftphone()) {
      this._showError("Administrator privileges are required to configure this phone.");
      return;
    }
    this._settingsOpen = true;
    const previousExtension = this._softphoneExtension;
    const previousGroups = { ...this._softphoneGroups };
    if (Object.prototype.hasOwnProperty.call(patch, "extension")) {
      this._softphoneExtension = String(patch.extension || "").trim();
    }
    const { extension: _extension, ...groupPatch } = patch;
    this._softphoneGroups = { ...previousGroups, ...groupPatch };
    if (!this._softphoneGroups.conference_group) this._softphoneGroups.conference_ring = false;
    this._render();
    try {
      await this._hass.callService("voip_stack", "set_ha_softphone_settings", {
        ...this._softphoneServiceScope(),
        ...patch,
      });
      await this._loadSoftphoneState();
    } catch (err) {
      this._softphoneExtension = previousExtension;
      this._softphoneGroups = previousGroups;
      this._showError(err.message || String(err));
    }
    this._render();
  }

  async _loadSoftphoneState() {
    if (!this._hass?.connection || this._softphoneStateLoading) return;
    const connection = this._hass.connection;
    const requestEpoch = this._softphoneStateEpoch;
    const lifecycleGeneration = this._lifecycleGeneration;
    this._softphoneStateLoading = true;
    try {
      const request = {
        type: "voip_stack/ha_softphone_state",
        ...this._softphoneRequestScope(),
      };
      const result = await settleServiceWithin(
        connection.sendMessagePromise(request), HANGUP_SERVICE_TIMEOUT_MS,
        "Home Assistant did not respond to the call-state request.",
      );
      if (!this._isHaSoftphoneMode() || this._hass?.connection !== connection) return;
      if (lifecycleGeneration !== this._lifecycleGeneration) return;
      if (this._softphoneStateEpoch !== requestEpoch) return;
      const snapshot = result || { state: "idle" };
      if (!this._softphoneSnapshotMatches(snapshot)) return;
      if (!this._applySoftphoneSnapshot(snapshot)) return;
      // The query can finish before the subscription's first event. The page
      // owner needs the same resolved identity while setup outlives this view.
      voipStackEngine.rememberSoftphoneState(this._softphoneSnapshot);
      // The WebSocket subscription can publish its initial state before HA
      // recreates this card. A direct state load must therefore drive the same
      // media attachment path, especially after an in-call page reload.
      this._ensureHaSoftphoneAudioPath(this._softphoneSnapshot || snapshot);
      this._softphoneStateLoaded = true;
    } catch (err) {
      if (!this._isUnknownCommandError(err)) console.warn("voip: failed loading HA softphone state", err);
    } finally {
      this._softphoneStateLoading = false;
      this._render();
    }
  }

  _cycleSoftphoneTarget(delta) {
    const targets = this._softphoneTargets();
    if (targets.length === 0) return;
    const current = this._getSoftphoneTargetDevice();
    const idx = targets.findIndex(target => publicDialTarget(target) === publicDialTarget(current));
    const next = targets[(idx + delta + targets.length) % targets.length];
    this._setSoftphoneTarget(publicDialTarget(next));
  }

  async _getDeviceInfo() {
    try {
      if (this._isHaSoftphoneMode()) {
        const scope = this._softphoneRequestScope();
        return {
          ...scope,
          device_id: scope.device_id || "",
          name: this._getHaName(),
          audio_mode: "full_duplex",
          softphone: true,
        };
      }
      const expectedSelector = this._getConfigSelector();
      const result = await this._hass.connection.sendMessagePromise({
        type: "voip_stack/resolve_device",
        device_id: expectedSelector,
      });
      if (this._isHaSoftphoneMode() || expectedSelector !== this._getConfigSelector()) return null;
      if (result?.device?.device_id) this._resolvedDeviceId = result.device.device_id;
      return result?.device || null;
    } catch (err) {
      if (!this._isUnknownCommandError(err)) console.error("Failed to get device info:", err);
    }
    return null;
  }

  _showError(msg) {
    this._errorMsg = msg || "";
    if (this._els?.err) this._els.err.textContent = this._t(this._errorMsg);
  }

  getGridOptions() {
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
    description: "ESP SIP phone mirror and HA SIP softphone controls",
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
        deviceModel === "home assistant softphone";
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
        if (deviceModel === "home assistant softphone") endpointKind = "browser";
        else if (deviceModel === "sip account") endpointKind = "sip_account";
        else if (deviceModel) endpointKind = "esphome";
      }
      if (!["browser", "esphome"].includes(endpointKind)) return null;
      return {
        config: {
          type: "custom:voip-stack-card",
          mode: endpointKind === "browser" ? "ha_softphone" : "esp_mirror",
          device_id: deviceId,
        },
      };
    },
  });
}
