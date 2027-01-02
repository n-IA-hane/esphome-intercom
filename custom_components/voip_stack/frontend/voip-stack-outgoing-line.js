// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/** Choose the outgoing line and the shown number for the next call only. */
const VERSION = new URL(import.meta.url).searchParams.get("v") || "dev";
const { voipStackTranslate } = await import(`./voip-stack-i18n.js?v=${encodeURIComponent(VERSION)}`);

const isTrunk = device => device.model === "SIP trunk" && !device.disabled_by &&
  (device.identifiers || []).some(([domain, value]) => domain === "voip_stack" && String(value).startsWith("trunk:"));

export class OutgoingLine {
  constructor(changed = () => {}) {
    this.changed = changed;
    this.panel = document.createElement("details");
    this.panel.className = "account-groups-panel outgoing-line";
    this.panel.hidden = true;
    this.summary = document.createElement("summary");
    this.lineRow = document.createElement("label");
    this.lineRow.className = "account-group-row";
    this.lineLabel = document.createElement("span");
    this.lines = document.createElement("select");
    this.lineRow.append(this.lineLabel, this.lines);
    this.directRow = document.createElement("label");
    this.directRow.className = "auto-answer-row";
    this.direct = document.createElement("input");
    this.direct.type = "checkbox";
    this.directLabel = document.createElement("span");
    this.directRow.append(this.direct, this.directLabel);
    this.error = document.createElement("div");
    this.error.className = "line-error";
    this.error.setAttribute("role", "alert");
    this.panel.append(this.summary, this.lineRow, this.directRow, this.error);
    this.panel.ontoggle = () => { if (this.panel.open) void this.load(); else this.reset(); };
    this.lines.onchange = () => { this.direct.checked = true; this.render(); };
    this.reset();
  }

  /** Offer the panel only when a call from this phone has something to choose. */
  sync(hass, { deviceId, visible, directNumber }) {
    const lines = visible ? Object.values(hass?.devices || {}).filter(isTrunk).length : 0;
    const hidden = !deviceId || !(lines > 1 || (lines && directNumber));
    if (hidden || deviceId !== this.deviceId) this.close();
    Object.assign(this, { hass, deviceId });
    this.panel.hidden = hidden;
    const t = text => voipStackTranslate(hass, text);
    this.summary.textContent = t("Advanced");
    this.lineLabel.textContent = t("Outgoing SIP trunk");
    this.directLabel.textContent = t("Use my direct number");
    this.render();
  }

  async load() {
    const request = this.reset();
    try {
      const answer = await this.hass.callWS({ type: "voip_stack/outgoing_lines", device_id: this.deviceId });
      if (request !== this.request) return;
      this.answer = answer;
      this.lines.replaceChildren(...answer.lines.map(line => {
        const option = document.createElement("option");
        option.value = line.id;
        option.textContent = line.available ? line.name : `${line.name} · ${voipStackTranslate(this.hass, "Unavailable")}`;
        option.disabled = !line.available;
        return option;
      }));
      this.lines.value = answer.selected;
    } catch (error) {
      if (request !== this.request) return;
      this.error.textContent = error?.message || String(error);
    }
    this.render();
    this.changed();
  }

  reset() {
    this.answer = null;
    this.lines.replaceChildren();
    this.direct.checked = true;
    this.error.textContent = "";
    this.render();
    return this.request = (this.request || 0) + 1;
  }

  close() {
    if (!this.panel.open) return;
    this.panel.open = false;
    this.reset();
  }

  get line() {
    return this.answer?.lines.find(line => line.id === this.lines.value);
  }

  render() {
    this.lines.disabled = !this.answer;
    this.directRow.hidden = !this.line?.direct_number;
  }

  /** Call settings for this choice. An untouched closed panel adds nothing. */
  choice() {
    const line = this.panel.open && !this.panel.hidden ? this.line : null;
    if (!line) return {};
    return { trunkId: line.id, ...(line.direct_number && !this.direct.checked ? { directNumber: false } : {}) };
  }
}
