/*
 * EZVIZ HP7 unlock log card: the latest door and gate openings and doorbell
 * rings, newest first and grouped by day, each with the picture the door
 * station took. Tabs show everything, only the rings or only the unlocks.
 * Tap a picture to see it large.
 *
 *   type: custom:ezviz-hp7-unlock-log-card
 *   title: Aperturas          # optional
 *   serial: BK0000000         # optional; every door station when left out
 *   limit: 10                 # optional, 1 to 10 rows of each kind
 *   tab: all                  # optional: first tab, all / rings / unlocks
 *   entity: event.door_unlock # optional: reload the moment it changes
 *
 * Rows come from the ezviz_hp7/unlock_log websocket command (the 10 newest
 * unlocks and the 10 newest rings of the last 7 days); picture links are
 * signed by Home Assistant and expire after an hour, so the list is reloaded
 * every few minutes.
 */
const TEXT = {
  en: {
    title: "Unlocks and rings", empty: "Nothing yet", error: "Could not load the log",
    all: "All", rings: "Rings", unlocks: "Unlocks", refresh: "Refresh",
    today: "Today", yesterday: "Yesterday",
    gate: "Gate", unknown: "Unknown", call: "Ring",
    missed: "Missed", answered: "Answered", cancelled: "Cancelled",
    unlock_face: "Face", unlock_palm: "Palm", unlock_qr: "QR code", unlock_rfid: "Card",
    unlock_code: "Code", unlock_app: "App",
  },
  es: {
    title: "Aperturas y llamadas", empty: "Aún no hay nada", error: "No se pudo cargar el registro",
    all: "Todo", rings: "Llamadas", unlocks: "Aperturas", refresh: "Recargar",
    today: "Hoy", yesterday: "Ayer",
    gate: "Portón", unknown: "Desconocido", call: "Llamada",
    missed: "Perdida", answered: "Contestada", cancelled: "Cancelada",
    unlock_face: "Cara", unlock_palm: "Palma", unlock_qr: "Código QR", unlock_rfid: "Tarjeta",
    unlock_code: "Código", unlock_app: "App",
  },
};
const ICONS = {
  unlock_face: "mdi:face-recognition", unlock_palm: "mdi:hand-back-right",
  unlock_qr: "mdi:qrcode",
  unlock_rfid: "mdi:card-account-details", unlock_code: "mdi:dialpad",
  unlock_app: "mdi:cellphone", other: "mdi:lock-open-variant", call: "mdi:doorbell",
};
const TABS = { all: null, rings: "call", unlocks: "unlock" };
const RELOAD_MS = 5 * 60 * 1000;

class EzvizHp7UnlockLogCard extends HTMLElement {
  setConfig(config) {
    this._config = { limit: 10, ...(config || {}) };
    const tab = this._config.tab === "calls" ? "rings" : this._config.tab;
    this._tab = TABS[tab] !== undefined ? tab : "all";
    this._rows = null;
    this._error = false;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._render();
  }

  static getStubConfig() {
    return {};
  }

  getCardSize() {
    return 3 + Math.min(this._limit() * 2, (this._rows || []).length);
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    const entity = this._config?.entity;
    const state = entity && hass.states[entity] ? hass.states[entity].state : undefined;
    if (first || (entity && state !== this._lastState)) {
      this._lastState = state;
      // A new unlock reaches the log at the next poll; wait a little for it.
      this._load(first ? 0 : 20000);
    }
  }

  connectedCallback() {
    this._timer = setInterval(() => this._load(0), RELOAD_MS);
  }

  disconnectedCallback() {
    clearInterval(this._timer);
    clearTimeout(this._delay);
  }

  _t(key) {
    const lang = (this._hass?.language || "en").split("-")[0];
    return (TEXT[lang] || TEXT.en)[key] || TEXT.en[key] || key;
  }

  _limit() {
    return Math.max(1, Math.min(10, this._config?.limit || 10));
  }

  _load(delay) {
    clearTimeout(this._delay);
    this._delay = setTimeout(async () => {
      if (!this._hass) return;
      try {
        const msg = { type: "ezviz_hp7/unlock_log" };
        if (this._config.serial) msg.serial = String(this._config.serial);
        const res = await this._hass.callWS(msg);
        // The server keeps up to 10 of each kind; apply the limit per kind.
        const seen = { unlock: 0, call: 0 };
        this._rows = (res.unlocks || []).filter((row) => {
          const kind = row.kind === "call" ? "call" : "unlock";
          seen[kind] += 1;
          return seen[kind] <= this._limit();
        });
        this._error = false;
      } catch (err) {
        this._error = true;
      }
      this._render();
    }, delay);
  }

  _parts(row) {
    // timeStr is the door station's local time, "YYYY-MM-DD HH:MM:SS".
    const m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})/.exec(row.time_str || "");
    return m ? { y: Number(m[1]), mo: Number(m[2]), d: Number(m[3]), time: `${m[4]}:${m[5]}` } : null;
  }

  _day(parts) {
    if (!parts) return "";
    const date = new Date(parts.y, parts.mo - 1, parts.d);
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    const days = Math.round((today - date) / 86400000);
    if (days === 0) return this._t("today");
    if (days === 1) return this._t("yesterday");
    const lang = this._hass?.language || "en";
    return date.toLocaleDateString(lang, { weekday: "long", day: "numeric", month: "long" });
  }

  _row(row, i) {
    const pic = row.picture
      ? `<img class="thumb" data-i="${i}" src="${row.picture}" loading="lazy" alt="">`
      : `<div class="thumb none"><ha-icon icon="mdi:image-off-outline"></ha-icon></div>`;
    const when = `<div class="when">${this._parts(row)?.time || ""}</div>`;
    if (row.kind === "call") {
      return `<div class="row">${pic}
        <div class="info">
          <div class="who">${this._t("call")}</div>
          ${row.call_status ? `<div class="sub">${this._t(row.call_status)}</div>` : ""}
        </div>${when}</div>`;
    }
    const method = row.category ? this._t(row.category) : "";
    const who = row.user || "";  // the enrolment name, as the unlock event gives it
    const icon = ICONS[row.category] || ICONS.other;
    // The door is the usual case; only a gate opening says so. Without a
    // name (card, code, app) the method is already the main line, so the
    // line below shows only its icon instead of repeating it.
    const parts = [who ? method : "", row.lock === "gate" ? this._t("gate") : ""].filter(Boolean);
    return `<div class="row">${pic}
      <div class="info">
        <div class="who">${escapeHtml(who || method || row.who || this._t("unknown"))}</div>
        <div class="sub"><ha-icon icon="${icon}"></ha-icon>${escapeHtml(parts.join(" · "))}</div>
      </div>${when}</div>`;
  }

  _render() {
    if (!this.shadowRoot) return;
    const title = this._config?.title ?? this._t("title");
    const kind = TABS[this._tab];
    const rows = this._rows && this._rows.filter(
      (row) => !kind || (row.kind === "call" ? "call" : "unlock") === kind);
    let body;
    if (this._error && !rows) {
      body = `<div class="msg">${this._t("error")}</div>`;
    } else if (!rows) {
      body = `<div class="msg">…</div>`;
    } else if (!rows.length) {
      body = `<div class="msg">${this._t("empty")}</div>`;
    } else {
      let lastDay = null;
      body = rows.map((row, i) => {
        const day = this._day(this._parts(row));
        const header = day !== lastDay ? `<div class="day">${escapeHtml(day)}</div>` : "";
        lastDay = day;
        return header + this._row(row, i);
      }).join("");
    }
    const tabs = Object.keys(TABS).map((key) =>
      `<button class="tab${key === this._tab ? " on" : ""}" data-tab="${key}">${this._t(key)}</button>`
    ).join("");
    this.shadowRoot.innerHTML = `
      <style>
        ha-card { overflow: hidden; }
        .head { display: flex; align-items: center; gap: 8px; padding: 16px 16px 4px; }
        .head h2 { flex: 1; margin: 0; font-size: 1.25em; font-weight: 400; }
        button { font: inherit; cursor: pointer; border: 1px solid var(--divider-color);
                 border-radius: 16px; background: transparent; color: var(--primary-text-color);
                 padding: 4px 12px; }
        button.on { background: var(--primary-color); color: var(--text-primary-color, #fff);
                    border-color: transparent; }
        button.reload { padding: 4px 8px; line-height: 0; }
        button.reload ha-icon { --mdc-icon-size: 18px; }
        .tabs { display: flex; gap: 6px; flex-wrap: wrap; padding: 4px 16px 4px; }
        .rows { padding: 0 16px 12px; }
        .day { padding: 12px 0 2px; font-size: 0.85em; color: var(--secondary-text-color);
               text-transform: uppercase; }
        .row { display: flex; align-items: center; gap: 12px; padding: 6px 0;
               border-bottom: 1px solid var(--divider-color); }
        .row:last-child, .row:has(+ .day) { border-bottom: none; }
        .thumb { width: 64px; height: 48px; object-fit: cover; border-radius: 6px;
                 cursor: zoom-in; flex: none; background: var(--secondary-background-color); }
        .thumb.none { display: flex; align-items: center; justify-content: center;
                      cursor: default; color: var(--secondary-text-color); }
        .info { flex: 1; min-width: 0; }
        .who { font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .sub { color: var(--secondary-text-color); font-size: 0.9em; display: flex;
               align-items: center; gap: 4px; }
        .sub ha-icon { --mdc-icon-size: 16px; }
        .when { color: var(--secondary-text-color); font-variant-numeric: tabular-nums;
                white-space: nowrap; }
        .msg { padding: 8px 0 4px; color: var(--secondary-text-color); }
        .big { position: fixed; inset: 0; z-index: 999; background: rgba(0,0,0,.85);
               display: flex; align-items: center; justify-content: center; cursor: zoom-out; }
        .big img { max-width: 96vw; max-height: 92vh; border-radius: 8px; }
      </style>
      <ha-card>
        <div class="head"><h2>${escapeHtml(title)}</h2>
          <button class="reload" title="${this._t("refresh")}"><ha-icon icon="mdi:refresh"></ha-icon></button>
        </div>
        <div class="tabs">${tabs}</div>
        <div class="rows">${body}</div>
      </ha-card>`;
    this.shadowRoot.querySelectorAll("img.thumb").forEach((img) => {
      img.addEventListener("click", () => this._open(img.src));
    });
    this.shadowRoot.querySelectorAll("button.tab").forEach((button) => {
      button.addEventListener("click", () => {
        this._tab = button.dataset.tab;
        this._render();
      });
    });
    this.shadowRoot.querySelector("button.reload")
      .addEventListener("click", () => this._load(0));
  }

  _open(src) {
    const big = document.createElement("div");
    big.className = "big";
    big.innerHTML = `<img src="${src}" alt="">`;
    big.addEventListener("click", () => big.remove());
    this.shadowRoot.appendChild(big);
  }
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

if (!customElements.get("ezviz-hp7-unlock-log-card")) {
  customElements.define("ezviz-hp7-unlock-log-card", EzvizHp7UnlockLogCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "ezviz-hp7-unlock-log-card",
    name: "EZVIZ HP7 unlock log",
    description: "Latest door and gate unlocks and doorbell rings with their pictures.",
  });
}
