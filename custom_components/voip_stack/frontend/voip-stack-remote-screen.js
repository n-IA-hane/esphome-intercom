// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/** One visible handset, one outstanding capture and one decoded image. */
function resolve(hass, config) {
  const device = config.device_id || config.entity_id;
  const entries = Object.entries(hass.entities || {}).filter(([, e]) => e.device_id === device);
  const find = (domain, suffix) => {
    const matches = entries.filter(([id]) => id.startsWith(domain + ".") && id.endsWith(suffix));
    return matches.length === 1 ? matches[0][0] : "";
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
  return {id, status, image, light, name, capture:action("take_screenshot"),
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
      <div class="surface"><span></span><img draggable="false"></div>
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
    this.snap.append(t("Screenshot"));
    this.toggle = el(".live");
    this.zoom = el(".zoom");
    const label = (button, text) => {
      button.title = t(text);
      button.setAttribute("aria-label", t(text));
    };
    label(this.toggle, "Live updates");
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
      if (this.live) void this.capture(!this.frame || this.state(this.source.status) !== "Ready");
    };
    this.snap.onclick = () => this.capture(true);
    this.setLive(false);
    this.img.oncontextmenu = e => e.preventDefault();
    this.img.onpointerdown = e => {
      if (!e.isPrimary || e.button !== 0 || !this.canTouch()) return;
      const start = this.point(e);
      if (!start) return;
      e.preventDefault();
      this.img.setPointerCapture(e.pointerId);
      this.gesture = {start, time:performance.now(), pointer:e.pointerId, frame:this.frame};
    };
    this.img.onlostpointercapture = this.img.onpointercancel = () => {
      if (!this.gesture) return;
      this.gesture = null;
      this.update(this.hass);
    };
    this.img.onpointerup = e => this.release(e);
    this.visibility = () => {
      if (document.hidden || !this.visible) {this.setLive(false); this.gesture = null;}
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
      this.source = next;
      this.frame = "";
      this.img.removeAttribute("src");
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
        await pause(attempt ? 250 : 120);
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
    this.toggle.setAttribute("aria-pressed", String(active));
    this.toggle.firstElementChild.setAttribute("icon", active ? "mdi:pause" : "mdi:video-outline");
    clearInterval(this.interval);
    if (active) {
      this.until = Date.now() + 60000;
      this.interval = setInterval(() => {
        if (Date.now() > this.until || document.hidden || !this.visible) return this.setLive(false);
        if (!this.busy && !this.loading && !this.gesture && Date.now() >= this.nextCapture) void this.capture(false);
      }, this.img.naturalWidth * this.img.naturalHeight >= 800000 ? 2000 : 1000);
    }
  }

  async capture(manual) {
    const s = this.source;
    if (this.dead || this.busy || !s?.capture || (!manual && !s.poll)) return;
    this.busy = this.snap.disabled = true;
    const before = this.state(s.id);
    try {
      if (manual) {
        this.until = Date.now()+60000;
        this.hint.textContent = this.t("Waiting for screen");
        if (s.light && available(this.state(s.light))) {
          await this.hass.callService("light","turn_on",{entity_id:s.light,transition:0});
          await pause(250);
        }
      }
      // A conditional capture deliberately emits no completion event on an
      // identical screen. Space requests even when that happens.
      const wait = this.nextCapture - Date.now();
      if (wait > 0) await pause(wait);
      if (this.dead || s !== this.source) return;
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
    return !this.dead && !document.hidden && !this.busy && !this.loading && s?.tap && this.frame &&
      this.frame === this.state(s.id) && (!s.status || this.state(s.status) === "Ready");
  }

  point(e) {
    const {left,top,width,height} = this.img.getBoundingClientRect();
    const w = this.img.naturalWidth, h = this.img.naturalHeight;
    const scale = Math.min(width/w, height/h);
    if (!w || !h || !scale) return null;
    const x = Math.floor((e.clientX-left-(width-w*scale)/2)/scale);
    const y = Math.floor((e.clientY-top-(height-h*scale)/2)/scale);
    return x>=0 && x<w && y>=0 && y<h ? {x,y} : null;
  }

  async release(e) {
    const g = this.gesture;
    this.gesture = null;
    const end = this.point(e), s = this.source;
    if (!g || g.pointer !== e.pointerId || !end || !this.canTouch() || g.frame !== this.frame) {
      if (!this.dead) this.update(this.hass);
      return;
    }
    const ms = Math.round(performance.now()-g.time);
    const drag = Math.hypot(end.x-g.start.x,end.y-g.start.y)>6 || ms>=500;
    if (drag && !s.swipe) { this.hint.textContent=this.t("Touch unavailable"); return; }
    this.busy = true;
    this.until = Date.now()+60000;
    const duration = Math.max(80,Math.min(2000,ms));
    try {
      await this.hass.callService("esphome", drag ? s.swipe : s.tap, drag ?
        {x1:g.start.x,y1:g.start.y,x2:end.x,y2:end.y,duration_ms:duration} : end);
      await pause((drag ? duration : 80)+250);
      this.busy = false;
      if (!this.dead && s === this.source) await this.capture(!s.poll);
    } catch { this.hint.textContent = this.t("Touch unavailable"); }
    finally { this.busy = false; }
  }

  close() {
    this.dead = true;
    this.setLive(false);
    this.observer.disconnect();
    document.removeEventListener("visibilitychange", this.visibility);
    this.dialog.close();
    this.img.removeAttribute("src");
  }
}
