/*
 * BlueSpin ROC card — renders one source Pi.
 *
 * Config:
 *   type: custom:bluespin-card
 *   device: <device registry id>     # or entity: sensor.bluespin_kitchen_status
 *   title: Kitchen                   # optional
 *   compact: false                   # optional, hides the ROC selectors
 *
 * Entities are discovered from the device registry, so the same card works for
 * every Pi and survives renames.
 */
const CARD_VERSION = "0.1.0";

class BlueSpinCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = undefined;
    this._hass = undefined;
    this._signature = "";
  }

  static getStubConfig(hass) {
    const device = Object.keys(hass.devices || {})[0];
    return { device: device || "" };
  }

  setConfig(config) {
    if (!config || (!config.device && !config.entity)) {
      throw new Error("bluespin-card: set 'device' (or 'entity')");
    }
    this._config = config;
    this._signature = "";
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    const signature = this._buildSignature();
    if (signature !== this._signature) {
      this._signature = signature;
      this._render();
    }
  }

  getCardSize() {
    return this._config && this._config.compact ? 4 : 7;
  }

  _deviceId() {
    if (!this._config || !this._hass) return undefined;
    if (this._config.device) return this._config.device;
    const entry = (this._hass.entities || {})[this._config.entity];
    return entry ? entry.device_id : undefined;
  }

  _entityId(suffix) {
    const deviceId = this._deviceId();
    if (!deviceId) return undefined;
    const entities = this._hass.entities || {};
    for (const [entityId, entry] of Object.entries(entities)) {
      if (entry.device_id === deviceId && entityId.endsWith(`_${suffix}`)) {
        return entityId;
      }
    }
    return undefined;
  }

  _state(suffix) {
    const entityId = this._entityId(suffix);
    return entityId ? this._hass.states[entityId] : undefined;
  }

  _buildSignature() {
    if (!this._hass) return "";
    return [
      "status", "connected_device", "audio_level", "codec", "latency",
      "fault", "streaming", "pairing_active", "allow_connect",
      "output_zone", "latency_preset", "fec_mode", "paired_devices",
    ]
      .map((suffix) => {
        const state = this._state(suffix);
        const options = state && state.attributes && state.attributes.options;
        return `${suffix}=${state ? state.state : ""}|${options ? options.join(",") : ""}`;
      })
      .join(";");
  }

  _call(domain, service, data) {
    return this._hass.callService(domain, service, data);
  }

  _press(suffix) {
    const entityId = this._entityId(suffix);
    if (entityId) this._call("button", "press", { entity_id: entityId });
  }

  _select(suffix, value) {
    const entityId = this._entityId(suffix);
    if (entityId) this._call("select", "select_option", { entity_id: entityId, option: value });
  }

  _toggleAllowConnect(checked) {
    const entityId = this._entityId("allow_connect");
    if (entityId) this._call("switch", checked ? "turn_on" : "turn_off", { entity_id: entityId });
  }

  _optionMarkup(suffix, label) {
    const state = this._state(suffix);
    if (!state) return "";
    const options = (state.attributes && state.attributes.options) || [];
    const current = state.state;
    const items = options
      .map((option) => `<option value="${option}" ${option === current ? "selected" : ""}>${option}</option>`)
      .join("");
    return `
      <label class="field">
        <span>${label}</span>
        <select data-select="${suffix}">${items}</select>
      </label>`;
  }

  _render() {
    if (!this._hass || !this._config) return;
    const deviceId = this._deviceId();
    if (!deviceId) {
      this.shadowRoot.innerHTML = `<ha-card><div class="empty">BlueSpin device not found. Check the card's 'device' value.</div></ha-card>`;
      return;
    }

    const device = (this._hass.devices || {})[deviceId] || {};
    const title = this._config.title || device.name || "BlueSpin";
    const status = this._state("status");
    const fault = this._state("fault");
    const streaming = this._state("streaming");
    const paired = this._state("paired_devices");
    const level = this._state("audio_level");
    const codec = this._state("codec");
    const latency = this._state("latency");
    const allow = this._state("allow_connect");
    const connectedDevice = this._state("connected_device");

    const levelValue = level ? Math.max(0, Math.min(100, Number(level.state) || 0)) : 0;
    const isFault = fault && fault.state === "on";
    const isStreaming = streaming && streaming.state === "on";
    const statusText = status ? status.state : "Unavailable";
    const pairedList = (paired && paired.attributes && paired.attributes.devices) || [];
    const latencyText = latency ? `${latency.state} ms` : "—";
    const fecText = latency && latency.attributes ? latency.attributes.fec_code : "";

    const badgeClass = isFault ? "badge bad" : isStreaming ? "badge ok" : "badge idle";

    const selectors = this._config.compact
      ? ""
      : `<div class="row">
           ${this._optionMarkup("output_zone", "Zone")}
           ${this._optionMarkup("latency_preset", "Latency")}
           ${this._optionMarkup("fec_mode", "FEC")}
         </div>`;

    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; }
        ha-card { padding: 12px 14px; }
        .header { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 6px; }
        .title { font-size: 1.05rem; font-weight: 600; }
        .badge { font-size: .75rem; font-weight: 700; padding: 2px 8px; border-radius: 999px; }
        .badge.ok { background: var(--success-color, #2e7d32); color: #fff; }
        .badge.bad { background: var(--error-color, #c62828); color: #fff; }
        .badge.idle { background: var(--secondary-background-color, #333); color: var(--primary-text-color, #eee); }
        .sub { color: var(--secondary-text-color); font-size: .82rem; margin-bottom: 8px; }
        .bar { height: 8px; border-radius: 999px; background: var(--secondary-background-color, #333); overflow: hidden; }
        .bar > span { display: block; height: 100%; width: ${levelValue}%; background: linear-gradient(90deg, #22c55e, #38bdf8); }
        .row { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 10px; }
        .field { display: flex; flex-direction: column; gap: 3px; font-size: .75rem; color: var(--secondary-text-color); flex: 1 1 90px; }
        select { background: var(--card-background-color, #222); color: var(--primary-text-color, #eee); border: 1px solid var(--divider-color, #444); border-radius: 6px; padding: 5px 6px; font: inherit; }
        .buttons { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
        button { border: 0; border-radius: 6px; padding: 7px 11px; font: inherit; cursor: pointer; background: var(--primary-color, #3b82f6); color: var(--text-primary-color, #fff); }
        button.secondary { background: var(--secondary-background-color, #444); color: var(--primary-text-color, #eee); }
        button.warn { background: var(--error-color, #c62828); color: #fff; }
        label.toggle { display: flex; align-items: center; gap: 6px; font-size: .8rem; color: var(--secondary-text-color); margin-top: 10px; }
        .empty { padding: 8px 0; color: var(--secondary-text-color); }
      </style>
      <ha-card>
        <div class="header">
          <span class="title">${title}</span>
          <span class="${badgeClass}">${statusText}</span>
        </div>
        <div class="sub">
          ${connectedDevice && connectedDevice.state !== "unknown" ? connectedDevice.state : "No device"}
          ${codec && codec.state !== "unknown" ? ` · ${codec.state}` : ""}
          · ${latencyText}${fecText ? ` / ${fecText}` : ""}
          · ${paired ? paired.state : 0} paired
        </div>
        <div class="bar"><span></span></div>
        ${selectors}
        <label class="toggle">
          <input type="checkbox" data-toggle="allow" ${allow && allow.state === "on" ? "checked" : ""}>
          Allow new connections
        </label>
        <div class="buttons">
          <button data-press="start_pairing">Start pairing</button>
          <button class="secondary" data-press="stop_pairing">Stop pairing</button>
          <button class="secondary" data-press="reconnect">Reconnect</button>
          <button class="secondary" data-press="disconnect">Disconnect</button>
          <button class="warn" data-press="forget_all">Forget all</button>
        </div>
      </ha-card>`;

    this.shadowRoot.querySelectorAll("[data-select]").forEach((element) => {
      element.addEventListener("change", (event) => {
        this._select(element.dataset.select, event.target.value);
      });
    });
    this.shadowRoot.querySelectorAll("[data-press]").forEach((element) => {
      element.addEventListener("click", () => this._press(element.dataset.press));
    });
    const toggle = this.shadowRoot.querySelector("[data-toggle]");
    if (toggle) {
      toggle.addEventListener("change", (event) => this._toggleAllowConnect(event.target.checked));
    }
  }
}

customElements.define("bluespin-card", BlueSpinCard);

window.customCards = window.customCards || [];
window.customCards.push({
  type: "bluespin-card",
  name: "BlueSpin ROC",
  description: `One BlueSpin source Pi (v${CARD_VERSION})`,
  preview: true,
});

console.info(`%c BLUESPIN-CARD %c v${CARD_VERSION} `, "background:#3b82f6;color:#fff", "");
