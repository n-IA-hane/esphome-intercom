// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

export const RINGTONE_REPEAT_MS = 2600;

const NOTE_INDEX = Object.freeze({
  C: 0,
  "C#": 1,
  DB: 1,
  D: 2,
  "D#": 3,
  EB: 3,
  E: 4,
  F: 5,
  "F#": 6,
  GB: 6,
  G: 7,
  "G#": 8,
  AB: 8,
  A: 9,
  "A#": 10,
  BB: 10,
  B: 11,
});

const DOORBELL = Object.freeze([
  ["G5", 0.58],
  ["E5", 0.82],
  ["G5", 0.58],
  ["E5", 0.82],
]);

function noteHz(note) {
  const match = /^([A-G](?:#|b)?)(-?\d+)$/.exec(note);
  if (!match) throw new Error(`Invalid ringtone note: ${note}`);
  const name = match[1].toUpperCase();
  const octave = Number(match[2]);
  const semitone = NOTE_INDEX[name];
  if (semitone === undefined) throw new Error(`Invalid ringtone note: ${note}`);
  const midi = (octave + 1) * 12 + semitone;
  return 440 * Math.pow(2, (midi - 69) / 12);
}

function transpose(note, semitones) {
  return noteHz(note) * Math.pow(2, semitones / 12);
}

class ScheduledRingtone {
  constructor(context) {
    this.context = context;
    this.resources = new Set();
    this.sealed = false;
    this.stopped = false;
    this.errors = [];
    this.drained = new Promise((resolve, reject) => {
      this.resolveDrain = resolve;
      this.rejectDrain = reject;
    });
    // The caller receives this same result, including real cleanup failures.
    // Observe it during synchronous construction before returning the handle.
    void this.drained.catch(() => {});
  }

  track(oscillator) {
    const resource = { oscillator, gain: null, started: false };
    this.resources.add(resource);
    oscillator.onended = () => this.release(resource);
    return resource;
  }

  release(resource) {
    if (!this.resources.delete(resource)) return;
    resource.oscillator.onended = null;
    for (const node of [resource.oscillator, resource.gain]) {
      try {
        node?.disconnect();
      } catch (error) {
        this.errors.push(error);
      }
    }
    this.finish();
  }

  finish() {
    if (!this.sealed || this.resources.size) return;
    if (this.errors.length) {
      this.rejectDrain(new AggregateError(this.errors, "Ringtone cleanup failed"));
    } else {
      this.resolveDrain();
    }
  }

  stop() {
    if (this.stopped) return this.drained;
    this.stopped = true;
    for (const resource of [...this.resources]) {
      try {
        if (resource.started) resource.oscillator.stop(this.context.currentTime);
      } catch (error) {
        this.errors.push(error);
        this.release(resource);
        continue;
      }
      // Suspended/closed contexts cannot deliver an ended callback now.
      // The exact stopped nodes can be disconnected without retaining them
      // until this document resumes its audio clock.
      if (!resource.started || this.context.state !== "running") this.release(resource);
    }
    this.finish();
    return this.drained;
  }
}

function scheduleTone(ctx, playback, when, frequency, duration, level, type, pulse = false) {
  const osc = ctx.createOscillator();
  const resource = playback.track(osc);
  const gain = ctx.createGain();
  resource.gain = gain;
  osc.type = type;
  osc.frequency.setValueAtTime(frequency, when);
  gain.gain.setValueAtTime(0, when);
  gain.gain.linearRampToValueAtTime(level, when + 0.020);
  if (pulse) {
    for (let t = 0.15; t < duration - 0.10; t += 0.18) {
      gain.gain.linearRampToValueAtTime(level * 0.45, when + t);
      gain.gain.linearRampToValueAtTime(level, when + t + 0.07);
    }
  }
  gain.gain.linearRampToValueAtTime(0, when + duration);
  osc.connect(gain).connect(ctx.destination);
  osc.start(when);
  resource.started = true;
  osc.stop(when + duration + 0.02);
}

function scheduleVoice(ctx, playback, baseTime, notes, voice) {
  let cursor = 0;
  for (const [note, duration] of notes) {
    const when = baseTime + cursor;
    const frequency = voice.transpose
      ? transpose(note, voice.transpose)
      : noteHz(note);
    scheduleTone(ctx, playback, when, frequency, duration * voice.gate, voice.level, voice.type, voice.pulse);
    cursor += duration;
  }
}

/** Resolve a local HA media ID for one ringing occurrence. Signed URLs stay in memory. */
export async function resolveRingtone(hass, context, source, signal) {
  if (!source.startsWith("media-source://media_source/")) throw new Error("Invalid ringtone source");
  const resolved = await hass.callWS({type: "media_source/resolve_media", media_content_id: source});
  signal.throwIfAborted();
  const url = new URL(resolved.url, window.location.origin);
  if (!resolved.mime_type?.startsWith("audio/") || url.origin !== window.location.origin ||
      !url.pathname.startsWith("/media/")) throw new Error("Unsupported ringtone media");
  const response = await fetch(url, {signal, credentials: "same-origin", redirect: "error"});
  if (!response.ok || !response.body) throw new Error("Ringtone unavailable");
  const reader = response.body.getReader();
  const maxBytes = 1024 * 1024;
  const chunks = [];
  let size = 0;
  try {
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > maxBytes) throw new Error("Ringtone too large");
      chunks.push(value);
    }
  } finally {
    await reader.cancel();
  }
  signal.throwIfAborted();
  const audio = await context.decodeAudioData(await new Blob(chunks).arrayBuffer());
  if (!audio.duration || audio.duration > 30) throw new Error("Ringtone too long");
  return audio;
}

/** Schedule the normal ringtone and return its exact, repeatable retirement. */
export function playVoipRingtone(ctx, audio = null) {
  if (!ctx || ctx.state === "closed") return null;
  const playback = new ScheduledRingtone(ctx);
  const start = ctx.currentTime + 0.01;
  try {
    if (audio) {
      const source = ctx.createBufferSource();
      const resource = playback.track(source);
      source.buffer = audio;
      source.loop = true;
      resource.gain = ctx.createGain();
      resource.gain.gain.value = 0.35;
      source.connect(resource.gain).connect(ctx.destination);
      source.start(start);
      resource.started = true;
    } else {
      scheduleVoice(ctx, playback, start, DOORBELL, { type: "sine", level: 0.085, gate: 0.96 });
      scheduleVoice(ctx, playback, start, DOORBELL, { type: "triangle", level: 0.035, gate: 0.92, transpose: 12 });
      scheduleVoice(ctx, playback, start, DOORBELL, { type: "sine", level: 0.028, gate: 0.98, transpose: -12 });
    }
  } catch (error) {
    void playback.stop();
    throw error;
  } finally {
    playback.sealed = true;
    playback.finish();
  }
  return Object.freeze({ stop: () => playback.stop(), drained: playback.drained });
}
