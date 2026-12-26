// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/** One visible handset, one outstanding capture and one decoded image. */
function resolve(hass, config) {
  const device = config.device_id || config.entity_id;
  const entries = Object.entries(hass.entities || {}).filter(([, e]) => e.device_id === device);
  const find = (domain, suffix, ambiguous = "") => {
    const matches = entries.filter(([id]) => id.startsWith(domain + ".") && id.endsWith(suffix));
    return matches.length > 1 ? ambiguous : matches[0]?.[0] || "";
  };
  const id = config.remote_capture_id || find("sensor", "_screenshot_id");
  const status = config.remote_capture_status || find("sensor", "_screenshot_status");
  const image = config.remote_image || find("image", "");
  const light = config.remote_backlight || find("light", "_display_backlight");
  const name = hass.devices?.[device]?.name || "";
  const services = hass.services?.esphome || {};
  const candidates = [name.toLowerCase().replace(/\./g, "").replace(/[^a-z0-9]+/g, "_"),
    id.replace(/^sensor\./, "").replace(/_screenshot_id$/, "")];
  const prefix = config.remote_service || candidates.find(p => services[p + "_take_screenshot"]);
  if (!id || !image || !prefix || !/^\w+$/.test(prefix) || !/^image\.\w+$/.test(image)) return null;
  if ([id, status, image, light].some(k => k && hass.entities?.[k]?.device_id &&
      hass.entities[k].device_id !== device)) return null;
  const action = suffix => services[prefix + "_" + suffix] ? prefix + "_" + suffix : "";
  return {id, status, image, light, scale:find("sensor", "_screenshot_scale", null), timeout:find("number", "_screen_timeout"), name, capture:action("take_screenshot"),
    poll:action("take_screenshot_if_changed"), tap:action("touch"), swipe:action("swipe")};
}

const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
const available = state => state && !["unknown","unavailable","None"].includes(state);

export class RemoteScreen {
  constructor(root, config, t) {
    this.config = config;
    this.t = t;
    this.root = root;
    this.dead = false;
    this.visible = false;
    this.live = false;
    this.frame = "";
    this.version = 0;
    const card = document.createElement("ha-card");
    card.innerHTML = `<style>
      ha-card{height:100%;box-sizing:border-box;padding:14px;display:flex;flex-direction:column;gap:10px}
      .bar{display:flex;align-items:center;gap:6px;min-width:0}
      strong{font-size:17px;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
      button{color:inherit;background:var(--secondary-background-color,#242a34);cursor:pointer;border:none;
        border-radius:20px;height:40px;padding:0 10px;display:inline-flex;align-items:center;justify-content:center;gap:6px}
      button[hidden]{display:none}
      button:disabled{opacity:.42;cursor:default}
      button[aria-pressed=true]{color:var(--text-primary-color,#fff);background:var(--primary-color)}
      button ha-icon{--mdc-icon-size:20px}
      .surface{display:grid;place-items:center;min-height:110px;flex:1;overflow:hidden;border-radius:12px;
        background:#0b0e13;color:#adb6c0;position:relative}
      .surface img{position:absolute;width:100%;height:100%;object-fit:contain;touch-action:none;cursor:crosshair;
        -webkit-touch-callout:none;user-select:none;-webkit-user-select:none}
      .cursor{position:absolute;width:24px;height:24px;border:2px solid white;box-shadow:0 0 0 1px #0009;
        border-radius:50%;background:#0099ff75;pointer-events:none;transform:translate(-50%,-50%)}
      .surface img:not([src]){display:none}
      footer{font-size:13px;color:var(--secondary-text-color);display:flex;align-items:center;gap:8px}
      footer span{flex:1}
      footer button{font:inherit;font-weight:500;padding:0 14px}
      dialog{background:var(--card-background-color,#161b22);color:var(--primary-text-color);border:0;
        border-radius:16px;padding:12px;width:94vw;height:92dvh;max-width:96vw;max-height:95dvh;box-sizing:border-box}
      dialog[open]{display:flex;flex-direction:column;gap:10px}
      dialog::backdrop{background:#000c}
    </style><div class="bar"><strong></strong><button class="live"><ha-icon icon="mdi:video-outline"></ha-icon></button>
      <button class="zoom"><ha-icon icon="mdi:fullscreen"></ha-icon></button></div>
      <div class="surface"><span></span><img draggable="false"><i class="cursor" hidden></i></div>
      <footer><span role="status"></span><button class="capture"><ha-icon icon="mdi:camera-outline"></ha-icon></button></footer>
      <dialog></dialog>`;
    this.card = card;
    const el = selector => card.querySelector(selector);
    this.img = el("img");
    this.img.alt = t("Remote control");
    this.surface = el(".surface");
    this.surface.querySelector("span").textContent = t("Take a screenshot to start");
    this.hint = el("footer span");
    this.dialog = el("dialog");
    this.snap = el(".capture");
    this.snap.append(t("Refresh now"));
    this.snap.setAttribute("aria-label",t("Refresh now"));
    this.cursor = el(".cursor");
    this.toggle = el(".live");
    this.zoom = el(".zoom");
    const label = (button, text) => {
      button.title = t(text);
      button.setAttribute("aria-label", t(text));
    };
    this.toggle.append(document.createElement("span"));
    label(this.zoom, "Enlarge");
    this.zoom.onclick = () => {
      if (this.dialog.open) return this.dialog.close();
      this.dialog.append(el(".bar"), this.surface, el("footer"));
      this.dialog.showModal();
      label(this.zoom, "Close");
      this.zoom.firstElementChild.setAttribute("icon","mdi:fullscreen-exit");
    };
    this.dialog.onclose = () => {
      card.prepend(...this.dialog.children);
      label(this.zoom, "Enlarge");
      this.zoom.firstElementChild.setAttribute("icon","mdi:fullscreen");
    };
    this.toggle.onclick = () => {
      this.setLive(!this.live);
      if (this.live) void this.capture(!this.frame || this.state(this.source.status) !== "Ready", false, true);
    };
    this.snap.onclick = () => this.capture(true);
    this.setLive(false);
    this.img.oncontextmenu = e => e.preventDefault();
    const feedback = e => {
      const r = this.surface.getBoundingClientRect();
      this.cursor.hidden = false;
      this.cursor.style.left = (e.clientX-r.left)+"px";
      this.cursor.style.top = (e.clientY-r.top)+"px";
    };
    this.img.onpointermove = e => {
      if (this.gesture?.pointer === e.pointerId) feedback(e);
    };
    this.img.onpointerdown = e => {
      if (!e.isPrimary || e.button !== 0 || !this.canTouch()) return;
      const start = this.point(e);
      if (!start) return;
      e.preventDefault();
      this.img.setPointerCapture(e.pointerId);
      feedback(e);
      this.gesture = {start, factor:this.captureScale(), time:performance.now(), pointer:e.pointerId, frame:this.frame};
    };
    this.img.onlostpointercapture = this.img.onpointercancel = () => {
      if (!this.gesture) return;
      this.cursor.hidden = true;
      this.gesture = null;
      this.update(this.hass);
    };
    this.img.onpointerup = e => this.release(e);
    this.visibility = () => {
      if (document.hidden || !this.visible) {
        this.opened = false;
        this.setLive(false);
        this.gesture = null;
        this.cursor.hidden = true;
      } else this.onOpen();
    };
    document.addEventListener("visibilitychange", this.visibility);
    this.observer = new IntersectionObserver(rows => {
      this.visible = rows[rows.length-1].isIntersecting || this.dialog.open;
      this.visibility();
    });
    this.observer.observe(card);
    root.replaceChildren(card);
  }

  update(hass) {
    const old = this.hass;
    this.hass = hass;
    const discover = !old || old.entities !== hass.entities || old.devices !== hass.devices ||
      old.services !== hass.services;
    const next = discover ? resolve(hass, this.config) : this.source;
    if (discover && JSON.stringify(this.source) !== JSON.stringify(next)) {
      this.version++;
      this.nextCapture = 0;
      this.lastWake = 0;
      this.opened = false;
      this.awaitFrame = false;
      this.source = next;
      this.frame = "";
      this.img.removeAttribute("src");
      this.cursor.hidden = true;
      this.gesture = null;
      this.setLive(false);
    }
    const s = this.source;
    if (discover) this.card.querySelector("strong").textContent =
      this.config.name || s?.name || this.t("Remote control");
    this.snap.disabled = !s?.capture || !!this.busy;
    this.toggle.hidden = !s?.poll;
    this.toggle.disabled = !s?.poll;
    if (!s?.capture || this.state(s.status) === "unavailable" || this.state(s.id) === "unavailable") {
      this.setLive(false);
      this.hint.textContent = this.t("Screen unavailable");
      return;
    }
    this.onOpen();
    const id = this.state(s.id);
    if (!available(id)) {
      this.img.removeAttribute("src");
      this.frame = "";
    }
    if (this.state(s.status)?.startsWith("Error:") && !this.busy) {
      this.setLive(false);
      this.hint.textContent = this.t("Capture failed");
      return;
    }
    if (available(id) && this.frame !== id && this.loading !== id && !this.gesture) {
      void this.load(id);
    }
  }

  state(id) { return this.hass?.states?.[id]?.state; }

  async load(id) {
    const s = this.source, version = this.version;
    this.loading = id;
    const valid = () => !this.dead && this.version === version && id === this.state(s.id);
    try {
      // The template image and capture ID arrive in separate HA state events.
      for (let attempt = 0; attempt < 4; attempt++) {
        await pause(attempt ? 150 : 50);
        if (!valid()) return;
        try {
          if (!available(this.state(s.image))) continue;
          const response = await this.hass.fetchWithAuth("/api/image_proxy/" + s.image +
            "?capture=" + encodeURIComponent(id), {cache:"no-store"});
          if (!response.ok) continue;
          const url = URL.createObjectURL(await response.blob());
          try {
            const decoded = new Image();
            decoded.src = url;
            await decoded.decode();
            if (!valid() || this.gesture) return;
            this.img.src = url;
            this.surface.style.aspectRatio = decoded.naturalWidth + "/" + decoded.naturalHeight;
            this.frame = id;
            this.frameTime = Date.now();
            if (!this.sending && !this.afterInput) this.awaitFrame = false;
            this.nextCapture = 0;
            this.hint.textContent = this.t(s.tap ? "Tap or drag on the screen" : "Touch unavailable");
            await this.img.decode();
            return;
          } finally { URL.revokeObjectURL(url); }
        } catch { if (!valid()) return; }
      }
      if (valid()) this.hint.textContent = this.t("Capture failed");
    } finally { if (this.loading === id) this.loading = null; }
  }

  setLive(active) {
    this.live = active;
    const label = this.t(active ? "Live on" : "Live off");
    this.toggle.querySelector("span").textContent = label;
    this.toggle.setAttribute("aria-label", label);
    this.toggle.title = this.t(active ? "Pause live updates" : "Start live updates");
    this.snap.hidden = active;
    this.toggle.setAttribute("aria-pressed", String(active));
    this.toggle.firstElementChild.setAttribute("icon", active ? "mdi:pause" : "mdi:video-outline");
    clearInterval(this.interval);
    if (active) {
      this.until = Date.now() + 60000;
      this.interval = setInterval(() => {
        if (Date.now() > this.until || document.hidden || !this.visible) return this.setLive(false);
        if (!this.busy && !this.loading && !this.sending && !this.afterInput && !this.gesture && Date.now() >= this.nextCapture) void this.capture(false);
      }, this.img.naturalWidth * this.img.naturalHeight >= 800000 ? 2000 : 1000);
    }
  }

  onOpen() {
    const s = this.source;
    if (this.dead || this.opened || !this.visible || document.hidden || !s?.capture) return;
    this.opened = true;
    if (!s.light || this.state(s.light) !== "on") return;
    const timeout = Number(this.state(s.timeout)) * 1000;
    const status = this.state(s.status);
    const lastCapture = Date.parse(this.hass.states[s.id]?.last_updated);
    const stale = timeout > 0 && Date.now() - lastCapture >= timeout;
    if (status === "Error: A complete display capture is unavailable" ||
        (stale && (status === "Ready" || status === "No screenshot"))) {
      void this.capture(true);
    }
  }

  async capture(manual, afterGesture = false, wake = manual && !afterGesture) {
    const s = this.source;
    if (this.dead || this.busy || this.sending || !s?.capture || (!manual && !s.poll)) return;
    this.busy = this.snap.disabled = true;
    const before = this.state(s.id);
    try {
      if (manual) {
        this.until = Date.now()+60000;
        this.hint.textContent = this.t("Waiting for screen");
      }
      // Automatic blanking pauses LVGL without publishing OFF. A published
      // OFF is a manual choice. Never wake on live ticks or gesture refreshes.
      const timeout = Number(this.state(s.timeout));
      const awakeFor = Number.isFinite(timeout) ? timeout * 1000 : 15000;
      if (wake && awakeFor > 0 && s.light && this.state(s.light) === "on" &&
          (!this.lastWake || Date.now() - this.lastWake >= awakeFor)) {
        await this.hass.callService("light","turn_on",{entity_id:s.light,transition:0});
        if (this.dead || s !== this.source) return;
        this.lastWake = Date.now();
        await pause(250);
      }
      // A conditional capture deliberately emits no completion event on an
      // identical screen. Space requests even when that happens.
      const wait = this.nextCapture - Date.now();
      if (wait > 0) await pause(wait);
      if (this.dead || s !== this.source || (!manual && !afterGesture && !this.live)) return;
      if (!manual && this.state(s.status) === "Capturing") return;
      const large = this.img.naturalWidth * this.img.naturalHeight >= 800000;
      this.nextCapture = Date.now() + (large ? 1800 : 850);
      await this.hass.callService("esphome", manual ? s.capture : s.poll, {});
      if (manual) {
        for (let i=0; i<35 && before===this.state(s.id); i++) {
          await pause(100);
          if (this.dead || s !== this.source) return;
        }
        if (before === this.state(s.id)) throw Error();
      }
    } catch {
      this.setLive(false);
      this.hint.textContent = this.t("Capture failed");
    } finally { this.busy = false; this.snap.disabled = !this.source?.capture; }
  }

  canTouch() {
    const s = this.source;
    return !this.dead && !document.hidden && !this.sending && s?.tap && this.frame &&
      available(this.state(s.id)) && (!s.status || ["Ready","Busy","Capturing"].includes(this.state(s.status)));
  }

  captureScale() {
    const id = this.source?.scale;
    return id === "" ? 1 : Number(this.state(id));
  }

  point(e, clamp = false) {
    const {left,top,width,height} = this.img.getBoundingClientRect();
    // A reduced JPEG still represents the entire physical touch surface.
    const factor = this.captureScale();
    if (factor !== 1 && factor !== 2) return null;
    const w = this.img.naturalWidth * factor, h = this.img.naturalHeight * factor;
    const scale = Math.min(width/w, height/h);
    if (!w || !h || !scale) return null;
    const x = Math.floor((e.clientX-left-(width-w*scale)/2)/scale);
    const y = Math.floor((e.clientY-top-(height-h*scale)/2)/scale);
    if (clamp) return {x:Math.min(w-1,Math.max(0,x)),y:Math.min(h-1,Math.max(0,y))};
    return x>=0 && x<w && y>=0 && y<h ? {x,y} : null;
  }

  async release(e) {
    const g = this.gesture;
    this.gesture = null;
    this.cursor.hidden = true;
    const end = this.point(e, true), s = this.source;
    if (!g || g.pointer !== e.pointerId || !end || g.factor !== this.captureScale() || !this.canTouch()) {
      if (!this.dead) this.update(this.hass);
      return;
    }
    const ms = Math.round(performance.now()-g.time);
    const moved = Math.hypot(end.x-g.start.x,end.y-g.start.y) > 6;
    const drag = moved || ms >= 500;
    // Keep an ongoing scroll across refreshes. Never dial from a stale tap.
    if (!moved && (!this.point(e) || g.frame !== this.state(s.id) || this.awaitFrame ||
        (!this.live && Date.now() - this.frameTime > 15000))) {
      if (this.awaitFrame || Date.now() - this.frameTime > 15000) void this.capture(true);
      this.update(this.hass);
      this.hint.textContent = this.t("Screen changed. Tap again.");
      return;
    }
    if (drag && !s.swipe) { this.hint.textContent=this.t("Touch unavailable"); return; }
    this.sending = true;
    this.awaitFrame = true;
    this.until = Date.now()+60000;
    const duration = moved ? Math.max(130, Math.min(290, ms)) : Math.min(2000,ms);
    this.hint.textContent = this.t("Waiting for screen");
    try {
      await this.hass.callService("esphome", drag ? s.swipe : s.tap, drag ?
        {x1:g.start.x,y1:g.start.y,x2:end.x,y2:end.y,duration_ms:duration} : end);
      await pause((drag ? duration : 80) + 35);
      if (this.dead || s !== this.source) return;
      this.update(this.hass);
      clearTimeout(this.afterInput);
      // Include the 250 ms page transition on P4 and 300 ms on round panels.
      this.afterInput = setTimeout(() => this.refreshInput(s), 295);
    } catch { this.hint.textContent = this.t("Touch unavailable"); }
    finally { this.sending = false; }
  }

  refreshInput(s) {
    if (this.dead || this.source !== s || document.hidden) { this.afterInput = null; return; }
    const delay = this.nextCapture - Date.now();
    if (this.busy || this.sending || this.gesture || delay > 0) {
      this.afterInput = setTimeout(() => this.refreshInput(s), Math.max(60,delay));
      return;
    }
    this.afterInput = null;
    void this.capture(!s.poll, true);
  }

  close() {
    this.dead = true;
    clearTimeout(this.afterInput);
    this.setLive(false);
    this.observer.disconnect();
    document.removeEventListener("visibilitychange", this.visibility);
    this.dialog.close();
    this.img.removeAttribute("src");
  }
}
