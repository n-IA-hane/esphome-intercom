// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

import { voipStackTranslate } from "./voip-stack-i18n.js";

// HA opens this admin panel from the physical device's configuration link.
// The address in the device registry contains only the public inventory ID.
class PhoneProvisioningPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.shadowRoot.innerHTML = `
      <style>
        :host { display:block; padding:24px; color:var(--primary-text-color) }
        main { max-width:42rem; margin:auto }
        section { margin-top:16px }
        input { box-sizing:border-box; width:100%; padding:10px; margin:8px 0; font:inherit }
        button { min-height:44px; padding:0 16px; font:inherit; cursor:pointer }
      </style>
      <main>
        <h1></h1>
        <div id="urls"></div>
        <button type="button" hidden disabled></button>
        <p id="internet-note" hidden></p>
        <label hidden><span></span><input type="text" readonly dir="ltr" autocomplete="off"></label>
        <p role="status"></p>
      </main>`;
    this.rotate = this.shadowRoot.querySelector("button");
    this.local = this.addUrl("Local provisioning URL", "Copy local URL");
    this.internet = this.addUrl("Internet provisioning URL", "Copy Internet URL");
    this.legacy = this.addUrl("Provisioning URL", "Copy provisioning URL");
    this.internetNote = this.shadowRoot.querySelector("#internet-note");
    this.dhcpLabel = this.shadowRoot.querySelector("label[hidden]");
    this.dhcpInput = this.dhcpLabel.querySelector("input");
    this.rotate.onclick = () => {
      if (this.rotate.disabled || this.rotate.hidden) return;
      if (window.confirm(this.translate("Regenerate the token? The old URL will stop working immediately."))) {
        this.refresh(true);
      }
    };
    this.message = this.shadowRoot.querySelector('[role="status"]');
  }

  addUrl(label, action) {
    const section = document.createElement("section");
    section.hidden = true;
    section.innerHTML = `
      <label><span></span><input type="text" readonly dir="ltr" autocomplete="off"></label>
      <button type="button" disabled></button>`;
    this.shadowRoot.querySelector("#urls").append(section);
    const input = section.querySelector("input");
    const copy = section.querySelector("button");
    copy.onclick = async () => {
      const url = input.value;
      const request = this.request;
      if (!url) return;
      try {
        await navigator.clipboard.writeText(url);
        if (request !== this.request) return;
        this.message.textContent = this.translate("URL copied");
      } catch {
        if (request !== this.request) return;
        input.focus();
        input.select();
        this.message.textContent = this.translate("Copy the selected address.");
      }
    };
    return {
      translate: () => {
        section.querySelector("span").textContent = this.translate(label);
        copy.textContent = this.translate(action);
      },
      setUrl(url) {
        input.value = url || "";
        section.hidden = copy.disabled = !url;
      },
    };
  }

  translate(text) { return voipStackTranslate(this._hass, text); }

  set hass(value) {
    this._hass = value;
    this.refresh();
  }

  set route(value) {
    this._route = value;
    this.refresh();
  }

  connectedCallback() { this.refresh(); }

  disconnectedCallback() {
    this.connection = undefined;
    this.phone = "";
    this.request = undefined;
    this.clearUrls();
  }

  async refresh(rotate = false) {
    if (!this.isConnected || !this._hass || !this._route) return;
    let id;
    try { id = decodeURIComponent(this._route.path.replace(/^\//, "")); }
    catch { id = ""; }
    const connection = this._hass.connection;
    this.shadowRoot.querySelector("h1").textContent = this.translate("Phone provisioning");
    for (const row of [this.local, this.internet, this.legacy]) row.translate();
    this.internetNote.textContent = this.translate("The Internet URL also works on the local network if the phone can reach the domain.");
    this.dhcpLabel.querySelector("span").textContent = this.translate("DHCP provisioning URL");
    this.rotate.textContent = this.translate("Regenerate token");
    if (!rotate && id === this.phone && connection === this.connection) return;
    this.phone = id;
    this.connection = connection;
    const request = this.request = {};
    this.clearUrls();
    if (!id) return;
    let rotationMessage = "";
    if (rotate) {
      try {
        await this._hass.callWS({
          type: "call_service", domain: "voip_stack", service: "rotate_phone_provisioning_token",
          service_data: { phone_id: id }, return_response: true,
        });
        rotationMessage = this.translate("Token regenerated. Update the URL on the phone.");
      } catch {
        rotationMessage = this.translate("Token regeneration could not be confirmed.");
      }
      if (request !== this.request) return;
    }
    try {
      const { response } = await this._hass.callWS({
        type: "call_service", domain: "voip_stack", service: "get_phone_provisioning_state",
        service_data: { phone_id: id, include_url: true }, return_response: true,
      });
      if (request !== this.request) return;
      const { local_provisioning_url: local, internet_provisioning_url: internet } = response;
      const legacy = !local && !internet && response.provisioning_url;
      this.local.setUrl(local);
      this.internet.setUrl(internet);
      this.legacy.setUrl(legacy);
      this.internetNote.hidden = !internet;
      if (response.dhcp_provisioning_url) {
        this.dhcpInput.value = response.dhcp_provisioning_url;
        this.dhcpLabel.hidden = false;
      }
      this.rotate.hidden = this.rotate.disabled = !(internet || (legacy && response.token_protected));
      this.message.textContent = local || internet || legacy
        ? rotationMessage : this.translate("Provisioning URL unavailable");
    } catch {
      if (request === this.request) {
        this.message.textContent = [rotationMessage, this.translate("Provisioning URL unavailable")].filter(Boolean).join(" ");
      }
    }
  }

  clearUrls() {
    for (const row of [this.local, this.internet, this.legacy]) row.setUrl("");
    this.internetNote.hidden = true;
    this.dhcpInput.value = "";
    this.dhcpLabel.hidden = true;
    this.rotate.hidden = this.rotate.disabled = true;
    this.message.textContent = "";
  }
}

if (!customElements.get("voip-stack-provisioning")) {
  customElements.define("voip-stack-provisioning", PhoneProvisioningPanel);
}
