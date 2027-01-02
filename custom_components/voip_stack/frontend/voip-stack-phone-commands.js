// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/** Shared HA phone commands. Views supply intentions; the PBX commits calls.
 *
 * The document media port owns capture and sockets. This module owns only
 * command coalescing, asynchronous preparation and the corresponding replies.
 * It neither creates a call nor chooses a Dial winner from local state.
 */
const VERSION = (() => {
  try { return new URL(import.meta.url).searchParams.get("v") || "dev"; }
  catch (_) { return "dev"; }
})();
const [{phoneCallPresentation, publicDialTarget, isEstablishedCallState,
  hasAttachableCallMedia, browserOutgoingVideoIntent, isPagingAutoAnswer},
  {AudioSetupSupersededError}] = await Promise.all([
  import(`./voip-stack-card-model.js?v=${encodeURIComponent(VERSION)}`),
  import(`./voip-stack-audio-session.js?v=${encodeURIComponent(VERSION)}`),
]);
const ACTIVE_PHONE_STATES = new Set([
  "calling", "remote_ringing", "ringing", "connecting", "in_call", "held", "terminating",
]);

// Manual paging requires an explicit answer even on an auto-answer account.
function automaticAnswerAllowed(state) {
  return state.answer_mode !== "manual" && (state.auto_answer || state.answer_mode === "auto");
}

export class PhoneCommands {
  #operations = new Map();
  #answers = new Map();
  #intents = new Map();
  #automatic = new Map();
  #terminal = new Map();

  constructor({accounts, control, media, document, onChange, onError}) {
    this.accounts = accounts;
    this.control = control;
    this.media = media;
    this.document = document;
    this.onChange = onChange;
    this.onError = onError;
  }

  get pendingCount() { return this.#operations.size; }
  get answerCount() { return this.#answers.size; }
  busy(endpointId) { return this.#operations.has(String(endpointId || "")); }
  terminating(endpointId, callId) {
    return [...this.#terminal.values()].some(entry => entry.endpointId === endpointId &&
      entry.callId === callId && entry.current());
  }

  coalesceAccountAnswer(endpointId, callId, answer, occurrence = null) {
    const endpoint = String(endpointId || "").trim();
    const call = String(callId || "");
    if (!endpoint || !call) return Promise.reject(new Error("This incoming call is no longer ringing."));
    const observed = occurrence || this.accounts.current(endpoint);
    const key = JSON.stringify([endpoint, call, observed?.generation, observed?.dial_id]);
    const pending = this.#answers.get(key);
    if (pending) return pending;
    // A card and popup are views of the same page-owned operation. Register
    // it before entering any permission/service await, while every different
    // call still passes through the ordinary exclusive media-intent gate.
    const operation = Promise.resolve().then(answer).finally(() => {
      if (this.#answers.get(key) === operation) this.#answers.delete(key);
    });
    this.#answers.set(key, operation);
    return operation;
  }

  #coalesceIntent(owner, identity, invoke) {
    const key = JSON.stringify([owner.endpoint_id, ...identity]);
    const pending = this.#intents.get(key);
    if (pending) return pending;
    const requestId = this.accounts.isBrowser(owner) ? this.document.newRequestId() : null;
    const retire = () => {
      if (this.#intents.get(key) === operation) this.#intents.delete(key);
    };
    const operation = Promise.resolve().then(() => invoke(requestId, retire)).finally(retire);
    this.#intents.set(key, operation);
    return operation;
  }

  async run(owner, operation) {
    const endpointId = String(owner?.endpoint_id || "");
    if (!endpointId || !owner?.device_id) throw new Error("Choose a phone in the dashboard editor.");
    if (this.#operations.has(endpointId)) throw new Error("A phone command is already in progress.");
    const token = {};
    const browser = this.accounts.isBrowser(owner);
    if (browser && !this.media.acquireIntent(endpointId, token)) {
      throw new Error("This browser is already handling another phone call.");
    }
    this.#operations.set(endpointId, token);
    try {
      if (browser) await this.document.retain(owner);
      return await operation(browser, token);
    }
    finally {
      // Releasing intent can synchronize an unmounted card. Keep this command
      // as the owner until that release has finished, then sync once below.
      if (browser) this.media.releaseIntent(token);
      if (this.#operations.get(endpointId) === token) this.#operations.delete(endpointId);
      const committed = this.accounts.current(endpointId);
      if (browser && committed) await this.media.sync(owner, committed);
      if (browser && committed) this.considerAutoAnswer(committed);
      this.onChange();
    }
  }

  async originate(owner, target, context = {}) {
    const destination = publicDialTarget(target);
    return this.#coalesceIntent(owner, ["call", destination, context.call_id,
      context.sendVideo, context.receiveVideo, context.trunkId, context.directNumber], (requestId, retireIntent) => this.run(owner, async (browser, operation) => {
      operation.kind = "call";
      operation.retireIntent = retireIntent;
      operation.shouldAbort = () => operation.cancelled || context.shouldAbort?.() === true;
      let current = await this.accounts.read(owner);
      if (operation.shouldAbort()) return {superseded: true};
      if (current.can_control === false) throw new Error("You cannot control this phone.");
      if (current.state !== "idle") throw new Error("The selected phone is already busy or unavailable.");
      if (!destination) throw new Error("This contact has no destination.");
      if (!browser) {
        return this.control.service("call", { device_id: owner.device_id, destination,
          ...(context.trunkId ? {trunk_id: context.trunkId} : {}) });
      }
      await this.media.prepareAudio({ needsMicrophone: true });
      current = await this.accounts.read(owner);
      if (operation.shouldAbort()) return {superseded: true};
      if (current.state !== "idle") throw new Error("The selected phone is already busy or unavailable.");
      // Camera capture belongs to the optional video attachment. A pending
      // permission prompt must not delay the audio descriptor or audio READY.
      const videoIntent = browserOutgoingVideoIntent(current, target, {...context,
        sendVideo: typeof context.sendVideo === "boolean" ? context.sendVideo : this.media.cameraPreference?.() === true});
      return this.startPrepared(target, this.accounts.info(owner), {
        device_id: owner.device_id, endpoint_id: owner.endpoint_id, callee: destination,
        ...videoIntent, requestId, shouldAbort: operation.shouldAbort, canDial: context.canDial,
        trunkId: context.trunkId, directNumber: context.directNumber,
      });
    }));
  }

  answer(owner, snapshot, options = {}) {
    const callId = String(options.callId || snapshot?.call_id || snapshot?.id || "");
    const occurrence = snapshot?.call_id === callId ? snapshot : this.accounts.current(owner.endpoint_id);
    if (this.accounts.isBrowser(owner)) {
      return this.coalesceAccountAnswer(owner.endpoint_id, callId,
        () => this.#answer(owner, callId, options, occurrence), occurrence);
    }
    return this.#answer(owner, callId, options, occurrence);
  }

  async #answer(owner, callId, options, expected) {
    let result;
    await this.run(owner, async (browser, operation) => {
      operation.kind = "answer";
      let current = await this.accounts.read(owner);
      const ringing = (state) => String(state?.call_id || "") === callId &&
        (!Number.isSafeInteger(expected?.generation) || state.generation === expected.generation) &&
        (!Number.isSafeInteger(expected?.dial_id) || state.dial_id === expected.dial_id) &&
        state.can_control !== false && phoneCallPresentation(state).incoming &&
        (!options.automatic || automaticAnswerAllowed(state));
      if (!callId || !ringing(current)) throw new Error("This incoming call is no longer ringing.");
      const generation = current.generation;
      const dialId = current.dial_id;
      const occurrence = { ...(Number.isSafeInteger(generation) ? {expected_generation: generation} : {}),
        ...(Number.isSafeInteger(dialId) ? {dial_id: dialId} : {}) };
      const sameOffer = state => ringing(state) && state.generation === generation && state.dial_id === dialId;
      let sendVideo = false;
      if (browser) {
        try {
          const direction = current.audio_direction || "sendrecv";
          await this.media.prepareAudio({ needsMicrophone: ["sendonly", "sendrecv"].includes(direction) });
        } catch (error) {
          // This reports only this document's pending offer. The server checks
          // permissions and current Dial membership before consuming it.
          await this.control.service("decline", {
            device_id: owner.device_id, call_id: callId, media_client_id: this.document.identifier(),
            decline_reason: "media_incompatible", ...occurrence,
          }).catch(() => {});
          throw error;
        }
        current = await this.accounts.read(owner);
        if (!sameOffer(current)) throw new AudioSetupSupersededError();
        const wantsVideo = !current.announcement_id && current.video_camera_send_enabled &&
          (typeof options.sendVideo === "boolean" ? options.sendVideo : this.media.cameraPreference?.() === true);
        sendVideo = Boolean(wantsVideo && options.videoPermission !== false);
        this.media.claim(callId, owner.endpoint_id);
      }
      const pending = browser ? this.media.preparePending(owner.endpoint_id, owner.device_id,
        this.accounts.info(owner), {call_id: callId, generation, dial_id: dialId}) : null;
      let keepMedia = false;
      try {
        if (pending) pending.sent = true;
        await this.control.service("answer", {
          device_id: owner.device_id, call_id: callId, ...occurrence,
          ...(browser ? { media_client_id: this.document.identifier(), send_video: Boolean(sendVideo),
            ...(typeof options.acceptVideo === "boolean" ? {accept_video: options.acceptVideo} : {}) } : {}),
        });
        keepMedia = true;
        if (pending) { pending.sent = false; pending.committed = true; await pending.wait(); }
        result = await this.accounts.read(owner);
      } catch (error) {
        const latest = this.accounts.cached(owner);
        keepMedia = browser && latest?.call_id === callId && isEstablishedCallState(latest.state);
        if (browser && !keepMedia && !(this.media.activeFor(callId, owner.endpoint_id))) {
          this.media.release(callId, owner.endpoint_id);
        }
        throw error;
      } finally {
        await pending?.finish(keepMedia);
      }
    });
    return result;
  }

  considerAutoAnswer(snapshot) {
    const endpointId = String(snapshot?.endpoint_id || "");
    const callId = String(snapshot?.call_id || "");
    const associated = this.document.associated(snapshot);
    if (!associated || !endpointId || !callId || snapshot.can_control === false || !phoneCallPresentation(snapshot).incoming ||
        !automaticAnswerAllowed(snapshot) || this.document.suspended() ||
        this.media.otherAccount(endpointId) || this.busy(endpointId)) return;
    const key = JSON.stringify([endpointId, callId, snapshot.generation, snapshot.dial_id]);
    if (this.#automatic.has(key)) return;
    this.#automatic.set(key, true);
    if (this.#automatic.size > 128) this.#automatic.delete(this.#automatic.keys().next().value);
    // Account policy is supplied by the PBX; this document performs the same
    // media preparation and answer command used by every visible control.
    void this.answer(this.accounts.info(snapshot), snapshot,
      { automatic: true, ...(isPagingAutoAnswer(snapshot) ? {sendVideo: false} : {}) }).catch(error => {
        if (!(error instanceof AudioSetupSupersededError)) this.onError({ endpoint_id: endpointId, call_id: callId, message: error?.message || String(error) });
      });
  }

  async terminate(action, owner, snapshot) {
    if (!["decline", "hangup"].includes(action)) throw new Error("Unknown phone command.");
    const callId = String(snapshot?.call_id || snapshot?.id || "");
    if (!callId) throw new Error("The call has already ended.");
    const generation = Number.isSafeInteger(snapshot.generation) && snapshot.generation > 0
      ? {expected_generation: snapshot.generation} : {};
    const dial = action === "decline" && Number.isSafeInteger(snapshot.dial_id) && snapshot.dial_id > 0
      ? {dial_id: snapshot.dial_id} : {};
    if (action === "decline") {
      const current = await this.accounts.read(owner);
      if (String(current.call_id || "") !== callId || !phoneCallPresentation(current).incoming ||
          (generation.expected_generation && current.generation !== generation.expected_generation) ||
          (dial.dial_id && current.dial_id !== dial.dial_id)) {
        throw new Error("This incoming call is no longer ringing.");
      }
    }
    const pending = this.#operations.get(String(owner.endpoint_id || ""));
    const current = this.accounts.current(owner.endpoint_id);
    if (action === "hangup" && pending?.kind === "call" &&
        (pending.shouldAbort() || String(current?.call_id || "") === callId)) {
      // Terminal control supersedes this originate, whose service response may
      // still be pending. Retire its exact coalescing receipt with the token;
      // a later identical intention must receive its own request identity.
      pending.cancelled = true;
      pending.retireIntent();
      this.media.releaseIntent(pending);
      if (this.#operations.get(owner.endpoint_id) === pending) {
        this.#operations.delete(owner.endpoint_id);
      }
    }
    if (this.accounts.isBrowser(owner)) {
      return this.terminateDocument(action, { device_id: owner.device_id,
        endpoint_id: owner.endpoint_id, call_id: callId, ...generation, ...dial });
    }
    return this.control.service(action, { device_id: owner.device_id, call_id: callId, ...generation, ...dial });
  }

  async pickup(owner, target, candidate) {
    if (!candidate?.pickup_available || !candidate?.id || !target?.device_id) {
      throw new Error("This phone has no ringing call available for pickup.");
    }
    const selection = {call_id: candidate.id, expected_generation: candidate.generation,
      leg_id: candidate.leg_id};
    return this.#coalesceIntent(owner, ["pickup", target.device_id, selection.call_id,
      selection.expected_generation, selection.leg_id], requestId => this.#pickup(owner, target, selection, requestId));
  }

  async #pickup(owner, target, selection, requestId) {
    let result;
    await this.run(owner, async (browser) => {
      let current = await this.accounts.read(owner);
      if (current.state !== "idle") throw new Error("The selected phone is already busy or unavailable.");
      if (browser) {
        await this.media.prepareAudio({ needsMicrophone: true });
        current = await this.accounts.read(owner);
        if (current.state !== "idle") throw new AudioSetupSupersededError();
      }
      // Pickup retains C1. Its descriptor can be published while the service
      // is awaiting READY, so the observer must precede that service request.
      const pending = browser ? this.media.preparePending(owner.endpoint_id, owner.device_id,
        this.accounts.info(owner), {call_id: selection.call_id,
          generation: selection.expected_generation}) : null;
      let keepMedia = false;
      try {
        if (pending) pending.sent = true;
        const reply = await this.control.rpc({ type: "call_service", domain: "voip_stack",
          service: "pickup", return_response: true, service_data: {
            device_id: owner.device_id, target_device_id: target.device_id, ...selection,
            ...(browser ? { media_client_id: this.document.identifier(), request_id: requestId } : {}),
          } });
        result = reply?.response || reply;
        if (result?.success === false) return;
        if (pending) { pending.sent = false; pending.committed = true; await pending.wait(); }
        if (browser) {
          result = await this.accounts.read(owner);
          if (result.call_id !== selection.call_id ||
              (selection.expected_generation > 0 && result.generation !== selection.expected_generation)) {
            throw new AudioSetupSupersededError();
          }
          keepMedia = ACTIVE_PHONE_STATES.has(String(result.state || ""));
          if (keepMedia) this.media.claim(result.call_id, owner.endpoint_id);
        }
      } catch (error) {
        const latest = this.accounts.cached(owner);
        keepMedia = browser && latest?.call_id === selection.call_id && isEstablishedCallState(latest.state);
        if (browser && !keepMedia && !this.media.activeFor(selection.call_id, owner.endpoint_id)) {
          this.media.release(selection.call_id, owner.endpoint_id);
        }
        throw error;
      } finally {
        await pending?.finish(keepMedia);
      }
    });
    return result;
  }

  async startPrepared(target, browserInfo, context = {}) {
    const destination = typeof target === "string"
      ? target.trim()
      : String(context.callee || publicDialTarget(target)).trim();
    if (!destination) throw new Error("This contact has no destination.");
    const targetInfo = typeof target === "object" && target !== null ? target : {};
    await this.media.waitCleanup();
    // A successful pickup frees the slot before its reply. Check occupancy
    // only before sending the command, never as a post-answer cancellation.
    if (context.canDial && !context.canDial()) return {superseded:true};
    this.media.resetStats();
    let endpointId = String(context.endpoint_id || browserInfo?.endpoint_id || "").trim();
    let deviceId = String(context.device_id || browserInfo?.device_id || "").trim();
    const request = {
      type: "call_service",
      domain: "voip_stack",
      service: "call",
      return_response: true,
      service_data: {
        destination,
        call_id: context.call_id || "",
        send_video: Boolean(context.sendVideo),
        receive_video: typeof context.receiveVideo === "boolean" ? context.receiveVideo : true,
        media_client_id: this.document.identifier(),
        request_id: context.requestId || this.document.newRequestId(),
      },
    };
    if (deviceId) request.service_data.device_id = deviceId;
    if (context.trunkId) request.service_data.trunk_id = context.trunkId;
    if (context.directNumber === false) request.service_data.direct_number = false;
    const pending = this.media.preparePending(endpointId, deviceId,
      { ...(browserInfo || {}), ...targetInfo, device_id: deviceId, endpoint_id: endpointId,
        audio_mode: targetInfo.audio_mode || browserInfo?.audio_mode || "full_duplex" }, context);
    let keepMedia = false;
    try {
      if (pending) pending.sent = true;
      const serviceReply = await this.control.rpc(request);
      if (pending) pending.sent = false;
      const response = serviceReply?.response || serviceReply || {};
      const reply = response.schema_version === 2
        ? { ...response, ...response.call, device_id: response.phone?.device_id }
        : response;
      endpointId = String(reply?.endpoint_id || reply?.phone?.endpoint_id || endpointId).trim();
      deviceId = String(reply?.device_id || reply?.phone?.device_id || deviceId).trim();
      if (!endpointId || !deviceId) {
        throw new Error("Call service did not resolve a SIP account");
      }
      const state = String(reply?.state || "").toLowerCase();
      const callId = String(reply?.call_id || "");
      const active = ["calling", "connecting", "remote_ringing", "ringing", "in_call", "held"].includes(state);
      const compensateIfAborted = async () => {
        if (!(typeof context.shouldAbort === "function" && context.shouldAbort()) &&
            !pending?.cancelRequested) return false;
        if (callId && active && !pending?.hasSuccessor()) {
          const selected = pending?.snapshot || pending?.candidate;
          const generation = reply.generation || (selected?.call_id === callId ? selected.generation : 0);
          const latest = this.accounts.current(endpointId);
          // A delayed success cannot hang up a replacement reusing its Call-ID.
          if (!(generation > 0 && latest?.call_id === callId && latest.generation > 0 &&
                latest.generation !== generation)) {
            await this.control.service("hangup", {
              call_id: callId, device_id: deviceId, reason: "superseded",
              ...(Number.isSafeInteger(generation) && generation > 0 ? {expected_generation: generation} : {}),
            }).catch(() => {});
          }
        }
        return true;
      };
      if (await compensateIfAborted()) return { ...(reply || {}), superseded: true };
      if (!active) {
        this.media.idle();
        return reply;
      }
      if (pending) pending.committed = true;
      if (pending?.snapshot) await pending.wait();
      if (await compensateIfAborted()) return { ...(reply || {}), superseded: true };
      if (pending && !pending.isCurrent()) return { ...(reply || {}), superseded: true };
      if (pending?.snapshot && (pending.snapshot.call_id !== callId ||
          pending.snapshot.endpoint_id !== endpointId ||
          (reply.generation > 0 && reply.generation !== pending.snapshot.generation))) {
        throw new Error("The prepared call changed before its service reply.");
      }
      this.media.claim(callId, endpointId);
      if (hasAttachableCallMedia(reply)) {
        const mediaInfo = {
          ...(browserInfo || {}), ...targetInfo, device_id: deviceId, endpoint_id: endpointId,
          audio_mode: targetInfo.audio_mode || browserInfo?.audio_mode || "full_duplex",
        };
        // The canonical service reply can omit generation/media fields. Reuse
        // the authorized prepared contract instead of reopening a ready socket.
        await this.media.resume(mediaInfo, deviceId,
          { ...(pending?.snapshot || {}), ...(reply || {}), endpoint_id: endpointId }, pending?.snapshot ? pending : null);
      }
      if (await compensateIfAborted()) return { ...(reply || {}), superseded: true };
      if (pending && !pending.isCurrent()) return { ...(reply || {}), superseded: true };
      keepMedia = true;
      // Preserve the exact server occurrence selected by this intention when
      // the public service envelope omits it. A later UI continuation must
      // never recover its generation by looking up a replacement Call-ID.
      const prepared = pending?.snapshot;
      const generation = reply.generation || (prepared?.call_id === callId &&
        prepared?.endpoint_id === endpointId ? prepared.generation : 0);
      return Number.isSafeInteger(generation) && generation > 0 ? {...reply, generation} : reply;
    } finally {
      await pending?.finish(keepMedia);
    }
  }

  async terminateDocument(service, scope, {isCurrent = () => true, releaseMedia = true} = {}) {
    if (!["hangup", "decline"].includes(service) || !scope.call_id || !scope.endpoint_id) {
      throw new Error("A call identity is required to end a call.");
    }
    scope = {...scope};
    const snapshot = this.accounts.current(scope.endpoint_id);
    const documentId = this.document.identifier();
    const local = this.media.terminalIdentity?.();
    const ownsLocal = value => value?.endpointId === scope.endpoint_id && value?.callId === scope.call_id;
    const capturedMedia = ownsLocal(local) ? local : null;
    const knownGeneration = [snapshot?.call_id === scope.call_id ? snapshot.generation : null,
      capturedMedia?.generation].find(value => Number.isSafeInteger(value) && value > 0);
    if (scope.expected_generation === undefined && Number.isSafeInteger(knownGeneration) && knownGeneration > 0) {
      scope.expected_generation = knownGeneration;
    }
    if (service === "hangup") this.media.cancelProgress?.(scope);
    const exactGeneration = Number.isSafeInteger(scope.expected_generation) && scope.expected_generation > 0;
    const exactDial = Number.isSafeInteger(scope.dial_id) && scope.dial_id > 0;
    const sameOccurrence = value => !value?.call_id || (String(value.call_id) === scope.call_id &&
      (!exactGeneration || value.generation === scope.expected_generation) &&
      (!exactDial || value.dial_id === scope.dial_id));
    let revoked = false;
    const current = () => {
      if (revoked || !isCurrent() || this.document.identifier() !== documentId ||
          !sameOccurrence(this.accounts.current(scope.endpoint_id))) return false;
      if (!this.media.terminalIdentity) return true;
      const active = this.media.terminalIdentity();
      return capturedMedia ? ownsLocal(active) && active.generation === capturedMedia.generation &&
        active.connection === capturedMedia.connection && active.socket === capturedMedia.socket : !ownsLocal(active);
    };
    const { endpoint_id: _endpointId, ...serviceData } = scope;
    const key = JSON.stringify([service, scope.endpoint_id, scope.call_id, scope.device_id,
      scope.expected_generation, scope.dial_id, documentId, capturedMedia?.connection]);
    const pending = this.#terminal.get(key);
    if (pending?.current()) return pending.promise;
    const entry = {endpointId: scope.endpoint_id, callId: scope.call_id, current, promise: null};
    // Install the captured capability before entering a potentially reentrant
    // service boundary. A reused Call-ID never identifies another command.
    const operation = Promise.resolve().then(async () => {
      if (!current()) return;
      try {
        await this.control.within(this.control.service(service, serviceData));
      } catch (error) {
        if (!current()) return;
        if (!this.control.transportFailure(error)) throw error;
        try {
          await this.control.reconnect();
          if (!current()) return;
          const state = await this.control.within(this.accounts.query(scope.endpoint_id));
          if (!current()) return;
          if (!sameOccurrence(state)) { revoked = true; return; }
          if (String(state?.call_id || "") === scope.call_id &&
              ACTIVE_PHONE_STATES.has(String(state?.state || "").toLowerCase())) {
            await this.control.within(this.control.service(service, serviceData));
          }
        } catch (retryError) {
          if (!current()) return;
          if (retryError?.code && !this.control.transportFailure(retryError)) throw retryError;
          if (releaseMedia) await this.media.releaseTerminal(scope.call_id, scope.endpoint_id);
          throw new Error("Home Assistant is unreachable. Call media was closed locally.");
        }
      }
      if (current() && releaseMedia) await this.media.releaseTerminal(scope.call_id, scope.endpoint_id);
    });
    entry.promise = operation;
    this.#terminal.set(key, entry);
    try { return await operation; }
    finally { if (this.#terminal.get(key) === entry) this.#terminal.delete(key); }
  }
}
