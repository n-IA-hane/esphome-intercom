// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

// One ordered document view of server facts. This store has no call commands,
// media resources or policy for choosing a call's participants.
const MODULE_VERSION = (() => {
  try { return new URL(import.meta.url).searchParams.get("v") || "dev"; }
  catch (_) { return "dev"; }
})();
const [{normaliseAccountSelector}, {accountSnapshotSupersedes}] = await Promise.all([
  import(`./voip-stack-session-model.js?v=${encodeURIComponent(MODULE_VERSION)}`),
  import(`./voip-stack-card-model.js?v=${encodeURIComponent(MODULE_VERSION)}`),
]);

export const TERMINAL_PHONE_STATES = new Set([
  "idle", "ended", "failed", "timeout", "busy", "declined", "cancelled", "terminated",
  "media_incompatible", "transport_unreachable", "auth_required_unsupported", "protocol_error", "error",
]);

export class PhoneSnapshotStore {
  #snapshots = new Map();
  #deviceKeys = new Map();
  #retired = new Map();
  #receipts = new Map();
  #queryOrders = new Map();
  #querySequence = 0;
  #epoch = 0;

  get epoch() { return this.#epoch; }
  invalidateQueries() { this.#epoch++; }
  endpoint(endpointId) { return this.#snapshots.get(`endpoint:${endpointId}`) || null; }
  receipt(endpointId) { return this.#receipts.get(`endpoint:${endpointId}`) || null; }
  values() { return this.#snapshots.values(); }
  snapshot() { return new Map(this.#snapshots); }
  clear() {
    this.#epoch++;
    this.#snapshots.clear();
    this.#deviceKeys.clear();
    this.#retired.clear();
    this.#receipts.clear();
    this.#queryOrders.clear();
  }

  forSelector(selector = {}, preferredEndpointId = "") {
    const normalized = normaliseAccountSelector(selector);
    if (normalized.endpoint_id) return this.endpoint(normalized.endpoint_id);
    if (!normalized.device_id) return preferredEndpointId ? this.endpoint(preferredEndpointId) : null;
    const key = this.#deviceKeys.get(normalized.device_id);
    return key ? this.#snapshots.get(key) || null : null;
  }

  beginQuery(previousSnapshot) {
    return Object.freeze({epoch: this.#epoch, order: ++this.#querySequence, previousSnapshot});
  }

  completeQuery(state, query, current) {
    if (query.epoch !== this.#epoch) return {status: "superseded", accepted: false, snapshot: current};
    if (current?.kind === "closed") return {status: "revoked", accepted: false, snapshot: current};
    const key = current?.endpoint_id ? `endpoint:${current.endpoint_id}` : `device:${current?.device_id || ""}`;
    const currentQueryOrder = this.#queryOrders.get(key) || 0;
    const followsEarlierQuery = currentQueryOrder > 0 && currentQueryOrder < query.order;
    if (current !== query.previousSnapshot && current && !followsEarlierQuery &&
        (current.endpoint_id !== state?.endpoint_id || current.call_id !== state?.call_id ||
          !(Number(state?.sequence || 0) > 0 || Number(state?.revision || 0) > 0))) {
      return {status: "stale", accepted: false, snapshot: current};
    }
    // A completed account query may report that its former Call no longer
    // exists. Accept that absence only if no push or revocation has changed
    // its prior observation. An older query completing late cannot block a
    // later query that was already started for the current device binding.
    const previousSnapshot = followsEarlierQuery ? current : query.previousSnapshot;
    const observedAbsence = !state?.call_id && previousSnapshot?.kind !== "closed" &&
      TERMINAL_PHONE_STATES.has(String(state?.state || ""));
    const accepted = this.remember(state, {authoritative: observedAbsence, previousSnapshot,
      queryOrder: query.order});
    return {status: accepted ? "accepted" : "stale", accepted,
      snapshot: accepted ? state : current || this.forSelector(state)};
  }

  remember(state, {authoritative = false, previousSnapshot, operationPending = false, queryOrder = 0} = {}) {
    if (!state) return false;
    const endpointId = String(state.endpoint_id || "").trim();
    const deviceId = String(state.device_id || state.endpoint_device_id || "").trim();
    if (!endpointId && !deviceId) return false;
    const key = endpointId ? `endpoint:${endpointId}` : `device:${deviceId}`;
    const previous = this.#snapshots.get(key);
    const reset = authoritative && previousSnapshot === previous && !operationPending;
    if (!reset && !accountSnapshotSupersedes(previous, state)) return false;
    const identity = `${endpointId}|${state.call_id || ""}`;
    const retired = this.#retired.get(identity);
    const terminal = TERMINAL_PHONE_STATES.has(String(state.state || ""));
    if (!reset && !terminal && retired && !accountSnapshotSupersedes(retired, state)) return false;
    if (terminal && state.call_id) {
      this.#retired.set(identity, {...state,
        generation: Number(state.generation || (previous?.call_id === state.call_id ? previous.generation : 0) || 0),
        sequence: Number(state.sequence || (previous?.call_id === state.call_id ? previous.sequence : 0) || 0),
        revision: Number(state.revision || (previous?.call_id === state.call_id ? previous.revision : 0) || 0),
      });
      if (this.#retired.size > 256) this.#retired.delete(this.#retired.keys().next().value);
    }
    if (!terminal) this.#retired.delete(identity);
    if (endpointId && deviceId) this.#snapshots.delete(`device:${deviceId}`);
    this.#snapshots.set(key, state);
    this.#queryOrders.set(key, queryOrder);
    if (deviceId && (state.kind !== "closed" || !this.#deviceKeys.has(deviceId))) {
      this.#deviceKeys.set(deviceId, key);
    }
    this.#receipts.set(key, Object.freeze({}));
    return true;
  }
}
