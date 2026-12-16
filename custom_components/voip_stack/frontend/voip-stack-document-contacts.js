// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

// A document's account associations and one renewable HA connection lease.
// Views, permissions and media readiness do not own or filter these contacts.
const MODULE_VERSION = (() => {
  try { return new URL(import.meta.url).searchParams.get("v") || "dev"; }
  catch (_) { return "dev"; }
})();
const {normaliseAccountSelector, accountScopeKey, accountStateMatches} =
  await import(`./voip-stack-session-model.js?v=${encodeURIComponent(MODULE_VERSION)}`);

const DOCUMENT_RENEW_SECONDS = 20;

export class BrowserDocumentContacts {
  #scopes = new Map();
  #epoch = 0;
  #timer = null;
  #pendingRenewal = null;

  constructor({connection, documentId, suspended, onResolved, isUnknownEndpoint,
    schedule = (callback, delay) => setTimeout(callback, delay),
    cancel = timer => clearTimeout(timer)}) {
    this.connection = connection;
    this.documentId = documentId;
    this.suspended = suspended;
    this.onResolved = onResolved;
    this.isUnknownEndpoint = isUnknownEndpoint;
    this.schedule = schedule;
    this.cancel = cancel;
  }

  get size() { return this.#scopes.size; }
  records() { return this.#scopes.values(); }
  associated(snapshot) {
    return [...this.#scopes.values()].some(record => record.endpointId === snapshot.endpoint_id ||
      (record.selector.endpoint_id || record.selector.device_id) && accountStateMatches(snapshot, record.selector));
  }
  hasScope(record) {
    return this.#scopes.has(record.key) || [...this.#scopes.values()].some(
      contact => contact.endpointId && contact.endpointId === record.resolvedEndpointId);
  }

  retain(selector = {}) {
    const normalized = normaliseAccountSelector(selector);
    const key = accountScopeKey(normalized);
    if (!this.#scopes.has(key)) this.#scopes.set(key, {key, selector: normalized,
      endpointId: "", unsub: null, pending: false, invalid: false});
    this.ensure();
    return this.#scopes.get(key)?.promise || Promise.resolve();
  }

  reset() {
    this.#epoch++;
    this.cancel(this.#timer);
    this.#timer = this.#pendingRenewal = null;
    for (const record of this.#scopes.values()) {
      try { record.unsub?.(); } catch (_) {}
      record.unsub = null;
      record.pending = record.invalid = false;
    }
  }

  dispose() { this.reset(); this.#scopes.clear(); }

  ensure() {
    const connection = this.connection();
    if (!connection || this.suspended()) return;
    const epoch = this.#epoch;
    for (const record of this.#scopes.values()) {
      if (record.unsub || record.pending || record.invalid) continue;
      record.pending = true;
      const current = () => connection === this.connection() && epoch === this.#epoch &&
        this.#scopes.get(record.key) === record && !this.suspended();
      record.promise = connection.subscribeMessage(event => {
        if (!current()) return;
        record.endpointId = String(event?.endpoint_id || "");
        this.onResolved(record.endpointId);
        this.#scheduleRenewal(Number(event?.renew_after || DOCUMENT_RENEW_SECONDS));
      }, {type: "voip_stack/subscribe_browser_terminal", document_id: this.documentId(),
        connection_epoch: epoch, ...record.selector}).then(unsub => {
        if (current()) record.unsub = unsub;
        else unsub();
      }).catch(error => {
        if (!current()) return;
        record.invalid = this.isUnknownEndpoint(error);
        this.#scheduleRenewal(5);
      }).finally(() => { if (current()) record.pending = false; });
    }
  }

  resume() {
    // Frozen documents do not run callbacks. Renew promptly on resume, without
    // treating mere hidden/visible transitions as a presence decision.
    this.cancel(this.#timer);
    this.#timer = null;
    this.ensure();
    this.#scheduleRenewal(0);
  }

  #scheduleRenewal(seconds = DOCUMENT_RENEW_SECONDS) {
    if (this.#timer || this.#pendingRenewal || this.suspended() || !this.#scopes.size) return;
    const connection = this.connection();
    if (!connection) return;
    const epoch = this.#epoch;
    this.#timer = this.schedule(async () => {
      this.#timer = null;
      if (connection !== this.connection() || epoch !== this.#epoch || this.suspended()) return;
      const renewal = this.#pendingRenewal = {};
      let renewAfter = DOCUMENT_RENEW_SECONDS;
      let deadline;
      try {
        const result = await Promise.race([
          connection.sendMessagePromise({type: "voip_stack/renew_browser_terminal",
            document_id: this.documentId(), connection_epoch: epoch}),
          new Promise((_, reject) => { deadline = this.schedule(() => reject(
            new Error("Document renewal did not complete")), 10000); }),
        ]);
        if (connection !== this.connection() || epoch !== this.#epoch) return;
        renewAfter = Number(result?.renew_after || DOCUMENT_RENEW_SECONDS);
        const accounts = new Set(result?.endpoint_ids || []);
        for (const record of this.#scopes.values()) {
          if (record.endpointId && !accounts.has(record.endpointId)) {
            try { record.unsub?.(); } catch (_) {}
            record.unsub = null;
          }
        }
      } catch (_) { renewAfter = 5; }
      finally {
        this.cancel(deadline);
        if (connection === this.connection() && epoch === this.#epoch && this.#pendingRenewal === renewal) {
          this.#pendingRenewal = null;
          this.ensure();
          this.#scheduleRenewal(renewAfter);
        }
      }
    }, Math.max(0, seconds) * 1000);
    this.#timer?.unref?.();
  }
}
