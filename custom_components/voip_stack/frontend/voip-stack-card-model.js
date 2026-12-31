// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/**
 * Pure data normalization shared by the VoIP Stack card and its editor.
 *
 * Keep this module independent from Home Assistant and browser globals so the
 * same roster entry always produces the same dialing target in every UI path.
 */

const MIGRATION_VERSION = new URL(import.meta.url).searchParams.get("v") || "dev";
const { migrateSavedAccountCard, LEGACY_ACCOUNT_DEVICE_MODEL } = await import(
  `./voip-stack-legacy-migration.js?v=${encodeURIComponent(MIGRATION_VERSION)}`);
export { LEGACY_ACCOUNT_DEVICE_MODEL };

/** Resolve both existing browser key forms against this one account. */
export function phonePreferences(storage, deviceId, endpointId) {
  const read = prefix => {
    for (const id of [deviceId, endpointId]) {
      if (!id) continue;
      const saved = storage.getItem(prefix + "_" + id);
      if (saved !== null) return saved;
    }
    return null;
  };
  const enabled = read("voip_ringtone");
  const source = read("voip_browser_ringtone_media") || "";
  return {
    ringtone: enabled === null ? null : enabled === "true",
    source: source.startsWith("media-source://media_source/") ? source : "",
    microphoneFilter: read("voip_microphone_anti_alias") !== "false",
  };
}

/** Slot occupancy comes from the monitor, never from a caller's display name. */
export function parkedCalls(store) {
  const links = store.activity?.parked_calls || [];
  return (store.activity?.parked || []).map(slot => {
    const link = links.find(item => item.slot === slot);
    const phone = link && store.phones.get(link.endpoint_id);
    return {slot, name:phone?.name || "", id:link?.id, generation:link?.generation};
  });
}

export function stillParked(store, selected) {
  return store.ready && parkedCalls(store).some(item => item.slot === selected.slot &&
    item.id === selected.id && item.generation === selected.generation);
}

export function formatListFromMetadata(value) {
  if (Array.isArray(value)) return value.filter(Boolean).map((item) => String(item));
  if (typeof value === "string") {
    return value.split(";").map((item) => item.trim()).filter(Boolean);
  }
  return [];
}

export function publicDialTarget(entry) {
  if (typeof entry === "string") return entry.trim();
  const kind = String(entry?.metadata?.endpoint_kind || entry?.endpoint_kind || entry?.kind || "").trim().toLowerCase();
  const phone = ["esphome", "sip_account", "browser", "sip_account"].includes(kind);
  const id = String(entry?.id || "").trim();
  const deviceId = String(entry?.device_id || entry?.metadata?.device_id || "").trim();
  const username = id !== deviceId && /^[a-zA-Z0-9_.-]+$/.test(id) ? id : "";
  const preferred = phone
    ? [entry?.username || entry?.metadata?.username, entry?.sip_uri_user || entry?.metadata?.sip_uri_user,
      username, entry?.extension, entry?.number, entry?.sip_uri, entry?.name]
    : [entry?.extension, entry?.number, entry?.sip_uri, entry?.name];
  for (const value of preferred) {
    const address = String(value ?? "").trim();
    if (address) return address;
  }
  return "";
}

export function publicDisplayName(entry) {
  return String(entry?.name || "").trim() || publicDialTarget(entry);
}

// A SIP dial address can carry a password, parameters and headers. Only its
// public user and host belong in a contact label. Keep the actual dial target intact.
export function publicDisplayAddress(value) {
  const text = String(value || "").trim();
  if (!/^sips?:/i.test(text)) return text;
  const uri = /^(sips?:)(?:([^@]*)@)?(\[[\da-f:.]+\]|[^\s:@<>]+)(:\d+)?$/i.exec(text.split(/[;?]/, 1)[0]);
  if (!uri) return "";
  const user = uri[2]?.split(/:|%3a/i, 1)[0];
  return uri[1] + (user ? user + "@" : "") + uri[3] + (uri[4] || "");
}

export function targetFromRosterEntry(entry) {
  const metadata = entry?.metadata || {};
  const id = entry?.id || entry?.name;
  const signaling = metadata.sip_transport || metadata.signaling_transport || "";
  return {
    id: entry?.id || "",
    username: entry?.username || metadata.username || "",
    sip_uri_user: entry?.sip_uri_user || metadata.sip_uri_user || "",
    endpoint_id: metadata.endpoint_id || "",
    device_id: metadata.device_id || "",
    name: publicDisplayName(entry),
    route_id: id,
    host: entry?.address || "",
    sip_transport: signaling,
    sip_uri: entry?.sip_uri || "",
    extension: entry?.extension || "",
    number: entry?.number || "",
    ha_bridge: !!entry?.ha_bridge,
    endpoint_kind: String(metadata.endpoint_kind || "").trim().toLowerCase(),
    capabilities: formatListFromMetadata(metadata.capabilities)
      .map((value) => value.toLowerCase()),
    camera_entity_id: String(metadata.camera_entity_id || "").trim(),
    sip_video_codec: metadata.sip_video_codec == null
      ? metadata.sip_video_codec
      : String(metadata.sip_video_codec).trim().toLowerCase(),
    audio_mode: metadata.audio_mode || "full_duplex",
    tx_formats: formatListFromMetadata(metadata.tx_formats),
    rx_formats: formatListFromMetadata(metadata.rx_formats),
    sip_port: entry?.port || metadata.port || metadata.sip_port,
    rtp_port: metadata.rtp_port,
    max_payload_bytes: metadata.max_payload_bytes,
    roster: true,
  };
}

export function queueDeclarationText(value) {
  return Array.isArray(value) ? value.filter(item => typeof item === "string").join(", ") : String(value || "").trim();
}

export function availableQueueNames(entries = []) {
  return [...new Set(entries.filter(entry => entry?.enabled !== false && entry?.metadata?.virtual_endpoint === "queue")
    .map(entry => String(entry.name || entry.metadata?.name || "").trim()).filter(Boolean))].sort();
}

/**
 * Let a press act only on what its control meant when the press began.
 *
 * A call can be replaced between pointerdown and click, and a touch can even
 * finish over a different button. intent(event) names the control and its
 * call, or returns null where nothing needs protection. forget() retires a
 * press that turned into another gesture.
 */
export function guardPresses(root, intent) {
  // A keyboard click must not consume a press still held by the pointer.
  const pressed = {};
  root.addEventListener("pointerdown", event => {
    if (event.isPrimary) pressed.pointer = intent(event);
  }, true);
  root.addEventListener("pointercancel", event => {
    if (event.isPrimary) delete pressed.pointer;
  }, true);
  root.addEventListener("keydown", event => {
    if (!["Enter", " "].includes(event.key)) return;
    if (!event.repeat) pressed.keyboard = intent(event);
    else if (intent(event)) event.preventDefault();
  }, true);
  root.addEventListener("click", event => {
    const source = event.pointerType || event.detail ? "pointer" : "keyboard";
    const start = pressed[source];
    delete pressed[source];
    // Assistive technology may activate a button without a preceding press.
    if (start === undefined || start === intent(event)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
  }, true);
  return { forget: () => { pressed.pointer = null; } };
}

/** A shared application's ringing state is not an offer to its caller. */
export function phoneCallPresentation(snapshot = {}) {
  snapshot ||= {};
  const state = String(snapshot.state || snapshot.sip_state || "idle").trim().toLowerCase();
  const direction = String(snapshot.direction || "").trim().toLowerCase();
  const role = String(snapshot.role || "").trim().toLowerCase();
  const outgoing = direction === "outgoing" || (!direction && role === "caller");
  const offered = ["ringing", "incoming", "early"].includes(state);
  const incoming = offered && !outgoing && snapshot.can_answer !== false;
  return { incoming, outgoing,
    state: offered && !incoming ? outgoing ? "remote_ringing" : "connecting" : state };
}

/** Camera preferences and video capabilities do not constitute an offer. */
export function hasIncomingVideoOffer(snapshot) {
  return !!snapshot?.call_id && snapshot.video_offered === true && phoneCallPresentation(snapshot).incoming;
}

export function isEstablishedCallState(state) {
  return ["in_call", "held"].includes(String(state || "").trim().toLowerCase());
}

export function isPagingAutoAnswer(snapshot = {}) {
  return phoneCallPresentation(snapshot).incoming && !!String(snapshot.announcement_id || "").trim() && snapshot.answer_mode === "auto" &&
    snapshot.audio_direction === "recvonly";
}

export function voicemailLabel(snapshot, translate) {
  if (snapshot?.owner !== "voicemail") return "";
  const mailbox = (snapshot.callee || "").replace(/^Voicemail: /, "");
  return mailbox && mailbox !== "Voicemail"
    ? translate("Voicemail for {name}").replace("{name}", () => mailbox)
    : translate("Voicemail");
}

export function terminalPeerLabel(snapshot = {}) {
  const direction = String(snapshot.direction || "").trim().toLowerCase();
  const dialed = String(snapshot.dialed_target || "").trim();
  const names = direction === "incoming"
    ? [snapshot.caller_name, snapshot.caller, snapshot.peer_name, snapshot.callee_name, snapshot.callee]
    : [snapshot.connected_party_name, snapshot.connected_party, snapshot.answered_by_name,
      snapshot.peer_name, snapshot.callee_name, snapshot.callee,
      dialed, snapshot.caller_name, snapshot.caller];
  return String(names.find((value) => String(value || "").trim()) || "");
}

export function mirroredEndpointPeerLabel(snapshot = {}, localName = "") {
  const local = String(localName || "").trim();
  const direction = String(snapshot.direction || "").trim().toLowerCase();
  const incoming = direction === "incoming" || (!direction && snapshot.callee === local);
  const candidates = incoming
    ? [snapshot.caller_name, snapshot.caller, snapshot.peer_name, snapshot.connected_party]
    : [snapshot.connected_party_name, snapshot.connected_party, snapshot.answered_by_name,
      snapshot.peer_name, snapshot.callee_name, snapshot.callee, snapshot.caller_name, snapshot.caller];
  return String(candidates.find((value) => value && String(value).trim() !== local) || "");
}

const ACTIVE_CALL_STATES = new Set([
  "calling", "remote_ringing", "ringing", "answering", "connecting", "in_call", "held",
]);
const TERMINAL_CALL_STATES = new Set([
  "idle", "ended", "failed", "timeout", "busy", "declined", "cancelled", "terminated", "media_incompatible",
  "transport_unreachable", "auth_required_unsupported", "protocol_error", "error",
]);

export function accountSnapshotSupersedes(current, next) {
  if (!current) return true;
  if (next?.kind === "closed") return true;
  if (current.kind === "closed") return false;
  const currentCallId = String(current.call_id || "");
  const nextCallId = String(next.call_id || "");
  const currentState = String(current.state || "").toLowerCase();
  const nextState = String(next.state || "").toLowerCase();
  const terminal = TERMINAL_CALL_STATES.has(nextState) || nextState === "terminated";
  const currentTerminal = TERMINAL_CALL_STATES.has(currentState) || currentState === "terminated";
  const currentGeneration = Number(current.generation || 0);
  const nextGeneration = Number(next.generation || 0);
  if (currentCallId === nextCallId && currentGeneration > 0 && nextGeneration > 0 && currentGeneration !== nextGeneration) {
    return nextGeneration > currentGeneration;
  }
  if (currentCallId && ACTIVE_CALL_STATES.has(currentState) && terminal && nextCallId !== currentCallId) return false;
  if (!nextCallId || currentCallId !== nextCallId) return true;
  const currentSequence = Number(current.sequence || 0);
  const nextSequence = Number(next.sequence || 0);
  if (nextSequence > 0 && currentSequence > 0 && nextSequence < currentSequence) return false;
  if (nextSequence === currentSequence && Number(next.revision || 0) > 0 &&
      Number(current.revision || 0) > Number(next.revision || 0)) return false;
  // An endpoint can leave and later rejoin a retained call (for example after
  // parking). That requires newer authoritative ordering; an old or unordered
  // active snapshot cannot undo its terminal observation.
  if (currentTerminal && !terminal && currentGeneration === nextGeneration) {
    return nextSequence > currentSequence || nextSequence === currentSequence &&
      Number(next.revision || 0) > Number(current.revision || 0);
  }
  return true;
}

export function normaliseTransport(value) {
  const transport = String(value || "").trim().toLowerCase();
  return ["tcp", "udp", "sip_tcp", "sip_udp"].includes(transport)
    ? transport.replace(/^sip_/, "").toUpperCase()
    : "";
}

export function normaliseAudioMode(value) {
  const mode = String(value || "").trim().toLowerCase();
  return ["full_duplex", "mic_only", "speaker_only"].includes(mode)
    ? mode
    : "full_duplex";
}

export function audioModeLabel(mode) {
  switch (normaliseAudioMode(mode)) {
    case "mic_only": return "MIC";
    case "speaker_only": return "SPK";
    default: return "FULL";
  }
}

export function formatCallDuration(connectedAt, nowSeconds = Date.now() / 1000) {
  const connected = Number(connectedAt || 0);
  if (!connected) return "00:00";
  return formatDurationSeconds(Number(nowSeconds) - connected);
}

export function formatDurationSeconds(durationSeconds) {
  const elapsed = Math.max(0, Math.floor(Number(durationSeconds) || 0));
  const hours = Math.floor(elapsed / 3600);
  const minutes = Math.floor((elapsed % 3600) / 60);
  const seconds = elapsed % 60;
  const mm = String(minutes).padStart(2, "0");
  const ss = String(seconds).padStart(2, "0");
  return hours ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
}

/** What a person reads for each cause the phone system can report. */
const END_REASONS = {
  local_hangup: "Local hangup",
  remote_hangup: "Remote hangup",
  remote_device_lost: "Remote device lost",
  declined: "Declined",
  timeout: "Timeout",
  no_answer: "No answer",
  busy: "Busy",
  dnd: "Do Not Disturb",
  unavailable: "Unavailable",
  phone_removed: "Unavailable",
  not_found: "Number not found",
  forbidden: "Not allowed",
  cancelled: "Cancelled",
  forwarded: "Forwarded",
  transfer_failed: "Transfer failed",
  media_incompatible: "Media incompatible",
  transport_unreachable: "Unreachable",
  auth_required_unsupported: "Authentication unsupported",
  protocol_error: "Protocol error",
  bridge_error: "Bridge error",
};
/** Ends that need no explanation once the phone is free again. */
const ORDINARY_ENDS = new Set(["", "completed", "local_hangup", "remote_hangup", "cancelled", "forwarded"]);

export function reasonKey(reason) {
  const key = String(reason || "").trim().toLowerCase().replace(/[\s-]+/g, "_");
  return Object.hasOwn(END_REASONS, key) ? key : "";
}

export function formatKnownReason(reason) {
  return END_REASONS[reasonKey(reason)] || "";
}

/** Why a call did not go as the person here wanted, or nothing to report. */
export function failedCallReason(info) {
  const reason = String(info?.reason || "").trim().toLowerCase();
  const ownDecision = reason === "declined" && info.origin === "self";
  return !info || ownDecision || ORDINARY_ENDS.has(reason) ? "" : formatEndReason(info);
}

export function formatEndReason(info) {
  if (!info) return "";
  const { kind, reason, origin } = info;
  const knownReason = formatKnownReason(reason);
  if (knownReason) return knownReason;
  const isSelf = origin === "self";
  const who = isSelf ? null
    : origin === "remote" ? "Remote"
    : origin === "source" ? "Caller"
    : origin === "dest" ? "Callee"
    : null;

  if (kind === "idle") {
    if (reason === "local_hangup") return "Local hangup";
    if (reason === "remote_hangup") return who ? `${who} hung up` : "Remote hangup";
    if (reason === "remote_device_lost") return who ? `${who} lost` : "Remote device lost";
    return reason || "Idle";
  }
  if (kind === "declined") {
    if (isSelf) return reason ? `Local decline: "${reason}"` : "Local decline";
    const head = who ? `${who} declined` : "Declined";
    return reason ? `${head}: "${reason}"` : head;
  }
  if (kind === "error") {
    const numericCode = reason && /^[0-9]+$/.test(String(reason));
    if (isSelf) {
      if (!reason) return "Local error";
      return numericCode ? `Local error (code ${reason})` : `Local error: "${reason}"`;
    }
    const head = who ? `${who} error` : "Error";
    if (!reason) return head;
    return numericCode ? `${head} (code ${reason})` : `${head}: "${reason}"`;
  }
  return reason || kind;
}

export function formatVideoFailureReason(reason) {
  switch (String(reason || "").trim().toLowerCase()) {
    case "local_video_resources_unavailable":
      return "Home Assistant could not allocate video media.";
    case "remote_video_rejected":
      return "The remote endpoint rejected video.";
    case "endpoint_video_unsupported":
      return "This endpoint does not support video.";
    default:
      return reason ? String(reason).replaceAll("_", " ") : "";
  }
}
export function supportsHaClient(device = {}) {
  const kind = String(device.kind || device.endpoint_type || device.type || "").toLowerCase();
  return device.ha_client_supported === true || device.browser_client === true ||
    ["sip_account", "browser"].includes(kind);
}

export function normaliseCardConfig(rawConfig = {}) {
  const config = migrateSavedAccountCard(rawConfig);
  delete config.endpoint_id;
  return { config };
}

/** Media can be negotiated before the SIP INVITE is answered. */
export function hasAttachableCallMedia(snapshot = {}) {
  return isEstablishedCallState(snapshot.state) || (
    // The leg can commit before the call's answered snapshot is published.
    // Its exact attached document keeps that socket during this transition;
    // the end of preparation is not revocation of its existing media owner.
    (snapshot.media_prepared === true || (snapshot.owns_media === true && snapshot.media_owner === "self")) &&
    snapshot.can_attach_media === true &&
    ["new", "routing", "calling", "ringing", "connecting", "remote_ringing"].includes(String(snapshot.state || "").toLowerCase())
  ) || (
    snapshot.early_media === true && snapshot.can_attach_media === true &&
    snapshot.direction === "outgoing" &&
    ["calling", "connecting", "remote_ringing"].includes(String(snapshot.state || "").toLowerCase())
  );
}

function targetSupportsVideo(target = {}) {
  if (target?.manual || target?.sip_video_codec === null) return true;
  if (typeof target?.sip_video_codec === "string") {
    return target.sip_video_codec.trim().length > 0;
  }
  if (!Array.isArray(target?.capabilities) || target.capabilities.length === 0) return true;
  return target.capabilities.some((item) => String(item).toLowerCase() === "video");
}

/** Local outgoing camera intent; remote reception remains independent. */
export function browserOutgoingVideoIntent(snapshot = {}, target = {}, options = {}) {
  const accountVideo = Array.isArray(snapshot?.capabilities) &&
    snapshot.capabilities.some((item) => String(item).toLowerCase() === "video");
  const videoCapable = accountVideo && targetSupportsVideo(target);
  return {
    receiveVideo: videoCapable && options.receiveVideo !== false,
    sendVideo: Boolean(videoCapable && snapshot?.video_camera_send_enabled &&
      options.sendVideo === true),
  };
}

export function formatCallError(error, translate) {
  if (error?.translation_domain === "voip_stack") {
    if (error.translation_key === "route_not_found") return translate("Number not found");
    if (error.translation_key === "phone_busy") {
      const phone = error.translation_placeholders?.phone;
      return [phone, translate("Busy")].filter(Boolean).join(" · ");
    }
  }
  return error?.message || String(error);
}
