// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

// The authenticated audio WebSocket carries the offer, trickle candidates,
// answer, ready, active and fallback. One peer offers either a PCM data
// channel or a native Opus audio transceiver. The WebSocket retains the
// microphone until rtc_active and remains available for fallback.
const PACKET_MS = 10;
const MAX_BUFFERED_PACKETS = 12;

export class BrowserRtcAudio {
  constructor(transport, fail, activated, mode, session) {
    this.transport = transport;
    this.mode = mode === "opus" ? "opus" : "pcm";
    this.session = session;
    this.fail = fail;
    this.activated = activated;
    this.candidates = [];
    this.packets = [];
    this.deadline = this.earliest = 0;
    this.timer = null;
    this.offered = this.answered = this.ready = this.active = this.closed = false;
  }

  _signal(payload) {
    if (this.closed) return;
    try { this.transport.send(JSON.stringify(payload)); }
    catch (_) { this.fail(); }
  }

  async offer(iceServers) {
    const pc = this.pc = new RTCPeerConnection({ iceServers });
    if (this.mode === "opus") this._offerOpus(pc);
    else this._offerPcm(pc);
    pc.onicecandidate = ({ candidate }) => {
      if (this.closed || !candidate?.candidate) return;
      const message = { type: "rtc_candidate", candidate: candidate.candidate,
        sdpMLineIndex: 0, sdpMid: candidate.sdpMid ?? "0" };
      if (this.offered) this._signal(message);
      else this.candidates.push(message);
    };
    pc.onconnectionstatechange = pc.oniceconnectionstatechange = () => this._checkConnection();
    const offer = await pc.createOffer();
    if (this.closed) return;
    await pc.setLocalDescription(offer);
    if (this.closed) return;
    this.offered = true;
    this._signal({ type: "rtc_offer", sdp: offer.sdp });
    for (const candidate of this.candidates) this._signal(candidate);
    this.candidates.length = 0;
  }

  _offerPcm(pc) {
    const channel = this.channel = pc.createDataChannel("voip-pcm-v1", {
      ordered: false, maxRetransmits: 0,
    });
    channel.binaryType = "arraybuffer";
    channel.onopen = () => this._checkConnection();
    channel.onclose = channel.onerror = this.fail;
    channel.onmessage = ({ data }) => {
      if (!this.active || this.closed) return;
      if (!(data instanceof ArrayBuffer)) return this.fail();
      try { this.transport.receiveRtc(data); }
      catch (_) { this.fail(); }
    };
  }

  _offerOpus(pc) {
    const capabilities = globalThis.RTCRtpReceiver?.getCapabilities?.("audio");
    const codecs = capabilities?.codecs.filter(codec =>
      codec.mimeType.toLowerCase() === "audio/opus" && codec.clockRate === 48000);
    if (!codecs?.length) throw new Error("Opus unavailable");
    // No local track is sent until the server confirms the handover.
    const audio = this.audio = pc.addTransceiver("audio", { direction: "sendrecv" });
    audio.setCodecPreferences(codecs);
    pc.ontrack = ({ track }) => {
      if (this.closed || track.kind !== "audio" || this.remote) return;
      try {
        this.remote = track;
        track.onended = this.fail;
        const stream = new MediaStream([track]);
        // Chromium needs a media element to clock a remote WebRTC track.
        // Keep it muted so only the selected Web Audio output renders sound.
        this.clock = new Audio();
        this.clock.muted = true;
        this.clock.srcObject = stream;
        void this.clock.play().catch(this.fail);
        this.source = this.session.audioContext.createMediaStreamSource(stream);
        this._checkConnection();
      } catch (_) { this.fail(); }
    };
  }

  _checkConnection() {
    if (this.closed) return;
    const pc = this.pc;
    const failed = state => ["failed", "closed", "disconnected"].includes(state);
    if (failed(pc.connectionState) || failed(pc.iceConnectionState)) return this.fail();
    const connected = pc.connectionState ? pc.connectionState === "connected" :
      ["connected", "completed"].includes(pc.iceConnectionState);
    const usable = this.audio ? !!this.source : this.channel.readyState === "open";
    if (!this.ready && this.answered && connected && usable) {
      this.ready = true;
      this._signal({ type: "rtc_ready" });
    }
  }

  async control(message) {
    if (this.closed || !this.offered) return;
    if (message.type === "rtc_answer" && !this.answerPending) {
      this.answerPending = true;
      await this.pc.setRemoteDescription({ type: "answer", sdp: message.sdp });
      if (this.closed) return;
      if (this.audio && this.audio.currentDirection !== "sendrecv") return this.fail();
      this.answered = true;
      this._checkConnection();
    } else if (message.type === "rtc_active" && this.ready && !this.active) {
      if (this.channel && this.channel.readyState !== "open") return this.fail();
      this.active = true;
      if (this.audio) {
        // Keep the selected AudioContext sink, level meter and mute policy.
        // Only the playback worklet's input switches from PCM to the track.
        this.source.connect(this.session.playbackNode);
        await this.replaceMicrophone(this.session.mediaStream.getAudioTracks()[0]);
        if (this.closed) return;
        void this._reportOpus();
      }
      this.activated();
    }
  }

  async replaceMicrophone(track) {
    if (!this.active || this.closed || !this.audio) return;
    if (!track || track.readyState === "ended") return this.fail();
    try { await this.audio.sender.replaceTrack(track); }
    catch (_) { this.fail(); }
  }

  async _reportOpus() {
    if (!this.pc.getStats) return;
    try {
      const report = await this.pc.getStats();
      if (this.closed) return;
      let sent = 0, received = 0;
      report.forEach(item => {
        if (item.type === "outbound-rtp") sent += item.packetsSent || 0;
        if (item.type === "inbound-rtp") received += item.packetsReceived || 0;
      });
      this.transport.opusStats(sent, received);
    } catch (_) { /* Optional browser statistics cannot terminate media. */ }
    if (!this.closed) this.timer = setTimeout(() => this._reportOpus(), 500);
  }

  enqueue(packet) {
    if (this.closed || !this.active || !this.channel) return;
    if (this.muted) new Uint8Array(packet.buffer, 4).fill(0);
    this.packets.push(packet);
    if (this.timer === null) this._send();
  }

  setMuted(muted) {
    this.muted = muted;
    if (muted) for (const packet of this.packets) new Uint8Array(packet.buffer, 4).fill(0);
  }

  _send() {
    this.timer = null;
    if (this.closed || !this.packets.length) return;
    const now = performance.now();
    const delay = Math.max(this.deadline, this.earliest) - now;
    if (delay > 0.5) {
      this.timer = setTimeout(() => this._send(), Math.max(1, delay));
      return;
    }
    const { buffer, expires } = this.packets.shift();
    if (Date.now() >= expires || this.channel.readyState !== "open" ||
        this.channel.bufferedAmount >= MAX_BUFFERED_PACKETS * buffer.byteLength) return this.fail();
    try {
      this.channel.send(buffer);
      this.transport.rtcSent();
    } catch (_) { return this.fail(); }
    // Keep the 10 ms capture clock independent of the minimum send gap.
    // A delayed timer must not move all later packets back permanently.
    if (!this.deadline || now - this.deadline > MAX_BUFFERED_PACKETS * PACKET_MS) this.deadline = now;
    this.deadline += PACKET_MS;
    this.earliest = now + 6;
    if (this.packets.length) this._send();
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    clearTimeout(this.timer);
    this.packets.length = 0;
    if (this.channel) {
      this.channel.onopen = this.channel.onclose = this.channel.onerror = this.channel.onmessage = null;
      try { this.channel.close(); } catch (_) {}
    }
    if (this.source) this.source.disconnect();
    if (this.clock) {
      this.clock.pause();
      this.clock.srcObject = null;
    }
    if (this.remote) {
      this.remote.onended = null;
      this.remote.stop();
    }
    if (this.pc) {
      this.pc.ontrack = null;
      this.pc.onicecandidate = this.pc.onconnectionstatechange = this.pc.oniceconnectionstatechange = null;
      try { this.pc.close(); } catch (_) {}
    }
  }
}
