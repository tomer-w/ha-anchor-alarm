// Zone map card implementation (lazy-loaded). Draws the effective safe zone exactly
// from the backend's parametric descriptor, plus boat/heading, track and heatmap.
// Imports reuse this module's ?v= query so every asset is cached per release.
const VERSION_QUERY = new URL(import.meta.url).search;
const [
  L,
  { LEVEL_COLORS, destination, gridSpacing, innerDisk, metersPerPixel, overlayPlacement, zoneOutline },
  { language, translate },
  AIS,
  FIX,
  EST,
  { CardTimers },
] = await Promise.all([
  import(`./leaflet/leaflet.esm.min.js${VERSION_QUERY}`),
  import(`./geo.js${VERSION_QUERY}`),
  import(`./i18n.js${VERSION_QUERY}`),
  import(`./ais.js${VERSION_QUERY}`),
  import(`./fixdrop.js${VERSION_QUERY}`),
  import(`./estimate.js${VERSION_QUERY}`),
  import(`./lifecycle.js${VERSION_QUERY}`),
]);

const CSS_URL = new URL(`./leaflet/leaflet.css${VERSION_QUERY}`, import.meta.url).href;
const FETCH_MIN_INTERVAL_MS = 1000;
const POLL_MS = 5000;
const TOKEN_REFRESH_MS = 20 * 60 * 1000;
const HEAT_RADIUS_M = 4;
// AIS boats wander tens of metres, so their density blobs are wider than our own GPS heat.
const AIS_HEAT_RADIUS_M = 8;
const AIS_HEAT_MIN_PX = 6;
// A heat blob never grows beyond this on screen: large sprites drawn per sample stall the page.
const HEAT_MAX_PX = 40;
// The cached heat layer is used up to this size per side; beyond it, draw the visible part directly.
const HEAT_CACHE_MAX_PX = 2048;
const MAX_ZOOM = 19;
// Fit padding for our own boat's marker and heading arrow (26 px ahead of the position).
const OWN_MARKER_PAD_PX = 32;
// A fitted view is kept while everything it must show stays this far inside the edges.
const IN_VIEW_MARGIN_PX = 8;
const MODES = ["heatmap", "track", "both"];
const FIX_MODES = ["dropped", "anchored"];
const FIX_COLOR = "#e8590c";
const EST_COLOR = "#2b8a3e";

const STYLE = `
  :host { display: block; }
  ha-card { overflow: hidden; height: 100%; display: flex; flex-direction: column; }
  .head { display: flex; align-items: center; gap: 8px; padding: 8px 12px; flex-wrap: wrap; }
  .title { font-weight: 500; flex: 1; }
  .badge { padding: 2px 8px; border-radius: 10px; color: #fff; font-size: 12px; text-transform: uppercase; }
  .chip { padding: 2px 8px; border-radius: 10px; font-size: 12px; border: 1px solid var(--divider-color, #ccc);
    color: var(--secondary-text-color); }
  .chip.alert { background: var(--warning-color, #f08c00); border-color: transparent; color: #fff; }
  /* flex-basis auto keeps the configured height; flex-grow still fills a fixed-height grid cell. */
  .map { position: relative; flex: 1 0 auto; min-height: 320px; height: 400px; background: #dfe7ee; }
  .overlay { position: absolute; left: 0; top: 0; pointer-events: none; }
  .bar { display: flex; gap: 4px; padding: 6px 12px; align-items: center; flex-wrap: wrap; font-size: 12px; }
  .bar button { font: inherit; border: 1px solid var(--divider-color, #ccc); background: var(--card-background-color, #fff);
    color: var(--primary-text-color); border-radius: 6px; padding: 2px 8px; cursor: pointer; }
  .bar button.on { background: var(--primary-color, #03a9f4); color: #fff; }
  .info { color: var(--secondary-text-color); margin-left: auto; text-align: right; }
  .warn { color: var(--warning-color, #f08c00); }
  .err { padding: 16px; color: var(--error-color, #e03131); }
  .loading { position: absolute; inset: 0; z-index: 440; display: flex; align-items: center; justify-content: center;
    gap: 8px; color: var(--secondary-text-color); background: var(--secondary-background-color, #eef2f5);
    pointer-events: none; transition: opacity 0.3s; }
  .loading.done { opacity: 0; }
  .sheet { display: flex; flex-direction: column; gap: 6px; padding: 8px 12px; font-size: 13px;
    border-top: 1px solid var(--divider-color, #ccc); }
  .sheet[hidden] { display: none; }
  .sheet .row { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }
  .sheet .grow { flex: 1; }
  .sheet input[type=range] { width: 100%; accent-color: ${FIX_COLOR}; }
  .sheet button { font: inherit; border: 1px solid var(--divider-color, #ccc); background: var(--card-background-color, #fff);
    color: var(--primary-text-color); border-radius: 6px; padding: 2px 10px; cursor: pointer; }
  .sheet button.primary { background: ${FIX_COLOR}; border-color: transparent; color: #fff; }
  .sheet button:disabled { opacity: 0.5; cursor: default; }
  .sheet .note { color: var(--secondary-text-color); font-size: 12px; }
  .sheet button.primary.est { background: ${EST_COLOR}; }
`;

export class AnchorZoneMap {
  constructor(host) {
    this.host = host;
    this.root = host.shadowRoot || host.attachShadow({ mode: "open" });
    this.root.innerHTML = `<link rel="stylesheet" href="${CSS_URL}"><style>${STYLE}</style>
      <ha-card><div class="head"><span class="title"></span><span class="chip" hidden></span><span class="badge"></span></div>
      <div class="map"><canvas class="overlay"></canvas><div class="loading"></div></div>
      <div class="sheet" hidden></div><div class="bar"></div></ha-card>`;
    this.mapEl = this.root.querySelector(".map");
    this.canvas = this.root.querySelector(".overlay");
    this.bar = this.root.querySelector(".bar");
    this.sheet = this.root.querySelector(".sheet");
    this.fix = null; // fix-drop sheet: {payload, range, index, busy, error}
    this.est = null; // check-anchor sheet: {result, receivedAt, busy, error}
    this.onFixKey = (ev) => {
      if (ev.key !== "Escape") return;
      if (this.fix) this.closeFix();
      if (this.est) this.closeEstimate();
    };
    this.titleEl = this.root.querySelector(".title");
    this.badgeEl = this.root.querySelector(".badge");
    this.chipEl = this.root.querySelector(".chip");
    this.loadingEl = this.root.querySelector(".loading");
    this.lang = "en";
    this.loadingEl.textContent = this.t("loading");
    this.mode = "both";
    this.samples = [];
    this.data = null;
    this.sessionId = null;
    this.lastFetch = 0;
    this.fitted = null;
    this.tilesOk = false;
    this.ais = null; // {targets, rev, status, now, receivedAt, names}
    this.aisHistory = new AIS.AisHistoryBuffer();
    this.aisPoints = [];
    this.selectedAis = null;
    this.showAis = true;
    this.isOn = false; // on the page (between connected() and disconnected())
    this.timers = new CardTimers({
      poll: () => this.scheduleFetch(true),
      refreshToken: () => this.refreshToken(),
      pollMs: POLL_MS,
      tokenMs: TOKEN_REFRESH_MS,
    });
    this.renderBar();
  }

  aisStorageKey() {
    return `anchor_alarm.ais.${this.config ? this.config.entity : ""}`;
  }

  setShowAis(value) {
    this.showAis = value;
    try {
      localStorage.setItem(this.aisStorageKey(), value ? "1" : "0");
    } catch (_err) {
      // Private mode or storage disabled: keep the choice for this page only.
    }
  }

  t(key, vars) {
    return translate(this.lang, key, vars);
  }

  setConfig(config) {
    this.config = config;
    if (config.history_mode && MODES.includes(config.history_mode)) this.mode = config.history_mode;
    this.titleEl.textContent = config.title || "";
    const height = Number(config.map_height);
    this.mapEl.style.height = Number.isFinite(height) && height >= 200 ? `${Math.min(height, 1200)}px` : "";
    this.showAis = config.show_ais !== false;
    try {
      const stored = localStorage.getItem(this.aisStorageKey());
      if (stored !== null) this.showAis = stored === "1";
    } catch (_err) {
      // Storage unavailable: use the card default.
    }
  }

  set hass(hass) {
    this._hass = hass;
    const lang = language(hass);
    if (lang !== this.lang) {
      this.lang = lang;
      this.loadingEl.textContent = this.t("loading");
      this.renderBar();
      if (this.fix) this.renderSheet();
      if (this.est) this.renderEstimate();
    }
    const state = hass.states[this.config.entity];
    if (!state) {
      if (!this.entityMissing) console.debug("[anchor_alarm] Map entity unavailable");
      this.entityMissing = true;
      const err = document.createElement("div");
      err.className = "err";
      err.textContent = this.t("entityNotFound", { entity: this.config.entity });
      this.mapEl.replaceChildren(err);
      return;
    }
    this.entityMissing = false;
    this.state = state;
    const attrs = state.attributes;
    if (!this.map) {
      // Start centred on the zone/anchor from the entity, never on a world view.
      const hasPos = attrs.latitude !== undefined && attrs.longitude !== undefined && attrs.latitude !== null;
      this.initMap(hasPos ? [attrs.latitude, attrs.longitude] : null);
      if (attrs.zone) {
        // Provisional data until the first map_positions response replaces it.
        this.data = {
          zone: attrs.zone,
          effective_shape: attrs.effective_shape,
          anchor: { latitude: attrs.latitude, longitude: attrs.longitude },
        };
        this.fitView();
        this.fitted = null;
        this.renderBar();
        this.draw();
      }
    }
    const level = attrs.level || "off";
    this.badgeEl.textContent = level;
    this.badgeEl.style.background = LEVEL_COLORS[level] || LEVEL_COLORS.off;
    const key = `${attrs.session_id}|${attrs.revision}|${level}|${state.last_updated}`;
    if (key !== this.lastKey) {
      this.lastKey = key;
      this.scheduleFetch(true);
    } else {
      this.scheduleFetch(false);
    }
  }

  connected() {
    this.isOn = true;
    this.timers.connect();
    if (this.map) {
      this.resizeObserver.observe(this.mapEl);
      setTimeout(() => {
        if (this.isOn && this.map) this.programmatic(() => this.map.invalidateSize());
      }, 0);
      this.draw();
    }
    // Catch up on what changed while the card was off the page.
    if (this.state) this.scheduleFetch(true);
  }

  // Off the page: no polling, token renewal, pending fetch, frame or resize callback stays
  // behind. The Leaflet map itself is kept (it holds no timers or window listeners) so coming
  // back to the view is instant.
  disconnected() {
    this.isOn = false;
    this.timers.disconnect();
    if (this.pendingTimer) {
      clearTimeout(this.pendingTimer);
      this.pendingTimer = null;
      this.pending = null;
    }
    this.again = false;
    if (this.rafId) cancelAnimationFrame(this.rafId);
    this.rafId = null;
    if (this.resizeObserver) this.resizeObserver.disconnect();
    if (this.fix) this.closeFix();
    if (this.est) this.closeEstimate();
  }

  initMap(center) {
    const started = performance.now();
    this.mapEl.querySelectorAll(".err").forEach((e) => e.remove());
    // maxZoom from the start: before the tile layer exists, fitting a small zone could zoom far past
    // the tiles, where every heat sample becomes a huge sprite.
    this.map = L.map(this.mapEl, {
      zoomControl: true, attributionControl: true, zoomSnap: 0.25, maxZoom: MAX_ZOOM, minZoom: 2,
      // Our ResizeObserver handles size changes; no window listener keeps a detached map alive.
      trackResize: false,
    });
    this.programmatic(() => this.map.setView(center || [0, 0], center ? 17 : 2));
    // The overlay lives in its own pane inside the map pane, under the popup pane (700), so popups
    // always draw above it; as a sibling of the map pane it covered them whatever its z-index.
    const pane = this.map.createPane("anchorOverlay");
    pane.style.zIndex = "640";
    pane.style.pointerEvents = "none";
    // Scaled with Leaflet's CSS zoom transition, like its own canvas renderer.
    this.canvas.classList.add("leaflet-zoom-animated");
    pane.appendChild(this.canvas);
    // Keep the last drawing on the map at once (a cheap transform), then redraw on the next frame.
    this.map.on("zoomanim", (ev) => this.placeOverlay(ev.zoom, ev.center));
    this.map.on("zoom move", () => {
      if (!this.map._animatingZoom) this.placeOverlay(this.map.getZoom());
      this.draw();
    });
    this.map.on("zoomend resize viewreset", () => this.draw());
    // Any move we did not start ourselves is the user's (drag, pinch, wheel, buttons, keys, a
    // popup panning into view): later automatic fits must not undo it. Leaflet's gesture events
    // carry no originalEvent, so that can't tell them apart.
    this.map.on("movestart", () => {
      if (!this.fitting) this.userMoved = true;
    });
    this.map.on("click", (ev) => this.selectAisAt(ev.containerPoint));
    this.resizeObserver = new ResizeObserver((entries) => {
      const box = entries[entries.length - 1].contentRect;
      const size = `${Math.round(box.width)}x${Math.round(box.height)}`;
      // Only a real size change matters: refitting on every callback can loop during layout.
      if (size === this.observedSize) return;
      this.observedSize = size;
      this.programmatic(() => this.map.invalidateSize());
      // The card may get its real size after the first fit (fitBounds on a 0×0 map
      // lands on zoom 0), so refit unless the user has panned/zoomed.
      if (!this.userMoved && box.width > 0 && box.height > 0) this.fitView(true);
      this.draw();
    });
    if (this.isOn) this.resizeObserver.observe(this.mapEl);
    // Never hide the zone behind a slow basemap/token request for long.
    setTimeout(() => this.hideLoading(), 2500);
    this.initTiles();
    console.debug("[anchor_alarm] Map initialized", {
      ms: Math.round(performance.now() - started), hasCenter: Boolean(center),
    });
  }

  async initTiles() {
    const started = performance.now();
    try {
      const { token } = await this._hass.callWS({ type: "map_tiles/access_token" });
      console.debug("[anchor_alarm] Basemap token received", { ms: Math.round(performance.now() - started) });
      this.token = token;
      this.tiles = L.tileLayer("/api/map_tiles/raster/{z}/{x}/{y}.png?token={token}", {
        token,
        maxZoom: 19,
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
      }).addTo(this.map);
      this.tileErrors = 0;
      this.tiles.once("load", () => {
        console.debug("[anchor_alarm] First basemap load complete", {
          ms: Math.round(performance.now() - started), hasTiles: this.tilesOk,
        });
        this.hideLoading();
      });
      this.tiles.on("tileload", () => {
        this.tilesOk = true;
        this.tilesFailed = false;
        this.tileErrors = 0;
        this.renderBar();
      });
      this.tiles.on("tileerror", () => {
        this.tileErrors += 1;
        if (this.tileErrors > 4) {
          if (!this.tilesFailed) console.debug("[anchor_alarm] Basemap tile failures; using fallback");
          this.tilesOk = false;
          this.tilesFailed = true;
          this.hideLoading();
          this.renderBar();
          this.draw();
        }
      });
      this.timers.tokenReceived();
    } catch (_err) {
      console.debug("[anchor_alarm] Basemap setup failed", { ms: Math.round(performance.now() - started) });
      this.tilesOk = false;
      this.tilesFailed = true;
      this.hideLoading();
      this.renderBar();
    }
  }

  // Renew the tile token (CardTimers calls this while the card is on the page; a failure rejects
  // so the old token's age is kept and the renewal is retried).
  async refreshToken() {
    const started = performance.now();
    try {
      const res = await this._hass.callWS({ type: "map_tiles/access_token" });
      this.tiles.options.token = res.token;
      this.tiles.redraw();
      console.debug("[anchor_alarm] Basemap refreshed", { ms: Math.round(performance.now() - started) });
    } catch (err) {
      console.debug("[anchor_alarm] Basemap refresh failed; keeping previous token");
      throw err;
    }
  }

  hideLoading() {
    if (this.loadingEl) this.loadingEl.classList.add("done");
  }

  scheduleFetch(force) {
    if (!this.isOn) return;
    const now = Date.now();
    if (!force && now - this.lastFetch < POLL_MS) return;
    if (this.pending) {
      this.again = true;
      return;
    }
    const wait = Math.max(0, FETCH_MIN_INTERVAL_MS - (now - this.lastFetch));
    this.pending = this.pendingTimer = setTimeout(() => this.fetch(), wait);
  }

  async fetch() {
    this.pendingTimer = null;
    const started = performance.now();
    this.lastFetch = Date.now();
    const entryId = this.state && this.state.attributes.entry_id;
    let outcome = entryId ? "failed" : "missing_entry";
    try {
      if (!entryId) throw new Error("no entry");
      const last = this.samples.length ? this.samples[this.samples.length - 1][0] : null;
      const res = await this._hass.callWS({
        type: "anchor_alarm/map_positions",
        entry_id: entryId,
        since_seq: last,
        session_id: this.sessionId,
        ais_rev: this.ais ? this.ais.rev : null,
        ais_since_seq: this.aisHistory.lastSeq,
        ais_epoch: this.aisHistory.epoch,
      });
      this.applyAis(res);
      if (res.replace || res.session_id !== this.sessionId) this.samples = [];
      if (res.session_id !== this.sessionId) this.fitted = null;
      this.sessionId = res.session_id;
      this.samples.push(...res.samples);
      if (res.oldest_seq !== null && res.oldest_seq !== undefined) {
        this.samples = this.samples.filter((s) => s[0] >= res.oldest_seq);
      } else {
        this.samples = [];
      }
      this.data = res;
      if (this.fix && !FIX_MODES.includes(res.mode)) this.closeFix();
      if (this.est && res.mode !== "anchored") this.closeEstimate();
      outcome = "received";
    } catch (_err) {
      this.data = null;
      this.samples = [];
      this.ais = null;
      this.aisHistory.reset();
    } finally {
      this.pending = null;
      this.fitView();
      this.renderBar();
      this.draw();
      const ms = Math.round(performance.now() - started);
      if (this.lastFetchOutcome !== outcome || this.lastFetch - this.lastFetchTrace >= 30_000) {
        console.debug("[anchor_alarm] Map position update", {
          outcome, ms, samples: this.samples.length, hasZone: Boolean(this.data?.zone),
        });
        this.lastFetchTrace = this.lastFetch;
      }
      this.lastFetchOutcome = outcome;
      if (this.again) {
        this.again = false;
        this.scheduleFetch(true);
      }
    }
  }

  fitView(force = false) {
    if (!this.map || !this.data) return;
    // With AIS shown, the default view also takes in the closest live neighbours.
    const nearby = this.ais && this.showAis ? AIS.fitTargets(this.ais.targets, (t) => this.aisAge(t)) : [];
    const key = `${this.sessionId}|${this.data.zone ? this.data.zone.radius : ""}|${nearby.length > 0}`;
    if (!force && this.userMoved) return;
    const area = this.fitArea(nearby);
    // Refit only once something that must be seen (our boat outside the circle, a neighbour's
    // circle that appeared or grew) no longer fits. A new session or zone (drop, fall back, set)
    // keeps a view that already shows everything, unless it would now be clearly too wide.
    if (!force && area && this.inView(area)) {
      if (this.fitted === key) return;
      const pad = this.fitPad(area.targets);
      const zoom = this.map.getBoundsZoom(area.bounds, false, L.point(pad.topLeft).add(pad.bottomRight));
      if (Math.min(zoom, MAX_ZOOM) <= this.map.getZoom() + 1) {
        this.fitted = key;
        return;
      }
    }
    if (!force && this.fitted === key && !area) return;
    if (this.fitBounds(area)) this.fitted = key;
  }

  shownTargets() {
    return this.ais && this.showAis ? this.ais.targets.filter((t) => AIS.targetOpacity(this.aisAge(t)) > 0) : [];
  }

  // Shown boats whose hull or circle the current view cuts off.
  cutTargets(exclude) {
    const b = this.map.getBounds();
    const view = { s: b.getSouth(), n: b.getNorth(), w: b.getWest(), e: b.getEast() };
    return AIS.cutByView(view, this.shownTargets(), exclude);
  }

  // Points the default view always contains: the zone with some room, and our boat.
  basePoints() {
    const d = this.data;
    const points = [];
    if (d.zone) {
      const r = d.zone.radius * 1.3;
      const c = [d.zone.latitude, d.zone.longitude];
      for (const brg of [0, 90, 180, 270]) points.push(destination(c[0], c[1], brg, r));
    }
    if (d.bow) {
      const c = [d.bow.latitude, d.bow.longitude];
      // Our boat is always in view, also when it has left the circle.
      if (d.zone) points.push(c);
      else points.push(destination(c[0], c[1], 45, 80), destination(c[0], c[1], 225, 80));
    }
    return points;
  }

  // Bounds (and the boats they include) for a fit: see AIS.fitWhole.
  fitArea(targets) {
    const { points, targets: included } = AIS.fitWhole(this.basePoints(), targets, this.shownTargets());
    if (!points.length) return null;
    return { bounds: L.latLngBounds(points), targets: included };
  }

  fitPad(targets) {
    const size = this.map.getSize();
    const pad = targets.length ? AIS.fitPadding(targets, size.x, size.y) : { topLeft: [0, 0], bottomRight: [0, 0] };
    // Room for our boat's marker and heading arrow at any edge.
    const at = (v) => Math.max(v, OWN_MARKER_PAD_PX);
    return {
      topLeft: [at(pad.topLeft[0]), at(pad.topLeft[1])],
      bottomRight: [at(pad.bottomRight[0]), at(pad.bottomRight[1])],
    };
  }

  // True while the fit area sits inside the visible map with a little room to spare, our boat
  // has room for its whole marker, and no shown boat's circle is cut off.
  inView(area) {
    const size = this.map.getSize();
    if (!size.x || !size.y) return true;
    const within = (latlng, m) => {
      const p = this.map.latLngToContainerPoint(latlng);
      return p.x >= m && p.y >= m && p.x <= size.x - m && p.y <= size.y - m;
    };
    if (!within(area.bounds.getNorthWest(), IN_VIEW_MARGIN_PX)) return false;
    if (!within(area.bounds.getSouthEast(), IN_VIEW_MARGIN_PX)) return false;
    const bow = this.data && this.data.bow;
    if (bow && !within(L.latLng(bow.latitude, bow.longitude), OWN_MARKER_PAD_PX)) return false;
    return !this.cutTargets(area.targets).length;
  }

  fitBounds(area) {
    if (!area) return false;
    for (;;) {
      const pad = this.fitPad(area.targets);
      this.programmatic(() =>
        this.map.fitBounds(area.bounds, {
          animate: false,
          maxZoom: MAX_ZOOM,
          paddingTopLeft: pad.topLeft,
          paddingBottomRight: pad.bottomRight,
        }),
      );
      // The map is usually wider or taller than the fitted box: take in whole any boat whose
      // circle reaches into that extra room, then fit again. Each round adds at least one of
      // the (capped) shown boats, so this ends.
      const cut = this.cutTargets(area.targets);
      if (!cut.length) break;
      area = this.fitArea([...area.targets, ...cut]);
    }
    this.userMoved = false;
    return true;
  }

  // Run a map move the card makes itself, so it is not taken for the user's.
  programmatic(fn) {
    this.fitting = true;
    try {
      return fn();
    } finally {
      this.fitting = false;
    }
  }

  // Move/scale the last drawing to match the map, until the next redraw replaces it.
  placeOverlay(zoom, center) {
    if (!this.map || !this.drawnAt) return;
    const { pos, scale } = overlayPlacement(this.map, this.drawnAt, zoom, center);
    L.DomUtil.setTransform(this.canvas, pos, scale);
  }

  // Zone plus every AIS boat on the map (the "All boats" button).
  fitAllAis() {
    if (!this.map || !this.data || !this.ais) return;
    const shown = this.ais.targets.filter((t) => AIS.targetOpacity(this.aisAge(t)) > 0);
    this.fitBounds(this.fitArea(this.shownTargets()));
    this.draw();
  }

  renderChip() {
    const chip = this.ais && this.showAis ? AIS.statusChip(this.ais) : null;
    this.chipEl.hidden = !chip;
    if (!chip) return;
    this.chipEl.textContent = this.t(chip.key, chip.vars);
    this.chipEl.classList.toggle("alert", chip.alert);
  }

  renderBar() {
    // Built with DOM nodes and textContent: no state or config text is parsed as HTML.
    const el = (tag, text, className) => {
      const node = document.createElement(tag);
      node.textContent = text;
      if (className) node.className = className;
      return node;
    };
    const nodes = MODES.map((m) => {
      const b = el("button", this.t(m), m === this.mode ? "on" : "");
      b.dataset.mode = m;
      b.addEventListener("click", () => {
        this.mode = m;
        this.renderBar();
        this.draw();
      });
      return b;
    });
    const recenter = el("button", this.t("recenter"));
    recenter.dataset.act = "recenter";
    recenter.addEventListener("click", () => {
      this.userMoved = false;
      this.fitView(true);
      this.draw();
    });
    nodes.push(recenter);
    if (this.ais) {
      const toggle = el("button", this.t("ais"), this.showAis ? "on" : "");
      toggle.dataset.act = "ais";
      toggle.addEventListener("click", () => {
        this.setShowAis(!this.showAis);
        if (!this.showAis) this.closeAisPopup();
        this.renderBar();
        this.draw();
      });
      nodes.push(toggle);
      if (this.showAis && this.ais.targets.length) {
        const all = el("button", this.t("aisFitAll"));
        all.dataset.act = "ais-fit";
        all.addEventListener("click", () => this.fitAllAis());
        nodes.push(all);
      }
    }
    const d = this.data;
    if (d && FIX_MODES.includes(d.mode) && !this.fix && !this.est) {
      const fix = el("button", this.t("fixDrop"));
      fix.dataset.act = "fix-drop";
      fix.addEventListener("click", () => this.openFix());
      nodes.push(fix);
    }
    if (d && d.mode === "anchored" && !this.fix && !this.est) {
      const check = el("button", this.t("estimateCheck"));
      check.dataset.act = "estimate";
      check.addEventListener("click", () => this.openEstimate());
      nodes.push(check);
    }
    const info = el("span", "", "info");
    const add = (text, className) => {
      if (info.childNodes.length) info.append(" ");
      info.append(className ? el("span", text, className) : text);
    };
    if (d && d.effective_shape) {
      add(this.t(d.effective_shape === "wind_shaped" ? "sector" : "circle"));
      if (d.fallback_reason) add(`(${this.t(`fallback_${d.fallback_reason}`)})`);
    } else if (d && !d.zone) {
      add(this.t("noAnchor"));
    }
    if (this.samples.length) {
      const span = (this.samples[this.samples.length - 1][1] - this.samples[0][1]) / 3600;
      add(this.t("samples", { count: this.samples.length, hours: span.toFixed(1) }));
    }
    if (d && d.bow && d.bow.offset_unapplied) add(this.t("gpsAsBow"), "warn");
    if (this.ais && this.showAis) {
      const shown = this.ais.targets.length;
      const total = this.ais.inRange ?? shown;
      if (total > shown) add(this.t("aisCountOf", { shown, total }));
      else if (shown) add(this.t("aisCount", { count: shown }));
      else add(this.t("aisNone"));
      if (this.ais.status === "stale") add(this.t("aisStale"), "warn");
    }
    if (this.tilesFailed) add(this.t("basemap"), "warn");
    nodes.push(info);
    this.bar.replaceChildren(...nodes);
    this.renderChip();
  }

  // ------------------------------------------------------------------ drawing
  pt(lat, lon) {
    const p = this.map.latLngToContainerPoint([lat, lon]);
    return [p.x, p.y];
  }

  metersToPx(lat, _lon, meters) {
    return meters / metersPerPixel(lat, this.map.getZoom());
  }

  pathFrom(ctx, ring) {
    ring.forEach(([lat, lon], i) => {
      const [x, y] = this.pt(lat, lon);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.closePath();
  }

  // Coalesce redraws (map move/zoom fire many events) into one per animation frame.
  draw() {
    if (!this.map || this.rafId) return;
    this.rafId = requestAnimationFrame(() => {
      this.rafId = null;
      this.drawNow();
    });
  }

  drawNow() {
    if (!this.map) return;
    // Mid zoom animation the map's state is still the old zoom; the CSS transform carries the
    // last drawing, and zoomend redraws.
    if (this.map._animatingZoom) return;
    const size = this.map.getSize();
    const dpr = window.devicePixelRatio || 1;
    const canvas = this.canvas;
    // Panes move with the map while panning; pin the canvas to the container's top-left corner.
    L.DomUtil.setPosition(canvas, this.map.containerPointToLayerPoint([0, 0]));
    this.drawnAt = { latlng: this.map.containerPointToLatLng([0, 0]), zoom: this.map.getZoom() };
    if (canvas.width !== size.x * dpr || canvas.height !== size.y * dpr) {
      canvas.width = size.x * dpr;
      canvas.height = size.y * dpr;
      canvas.style.width = `${size.x}px`;
      canvas.style.height = `${size.y}px`;
    }
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, size.x, size.y);
    const d = this.data;
    const level = (this.state && this.state.attributes.level) || "off";
    const color = LEVEL_COLORS[level] || LEVEL_COLORS.off;
    if (!this.tilesOk) this.drawGraticule(ctx, size);
    if (!d) return;
    const ais = this.ais && this.showAis;
    if (this.mode !== "track") this.drawHeatmap(ctx);
    if (ais) this.drawAisHistory(ctx, size);
    if (this.mode !== "heatmap") this.drawTrack(ctx);
    if (d.zone) this.drawZone(ctx, d.zone, color);
    // The compass sits under the boats so it never hides an AIS label.
    if (d.wind_direction !== null && d.wind_direction !== undefined) this.drawWind(ctx, size, d.wind_direction);
    if (ais) this.drawAisTargets(ctx);
    else this.aisPoints = [];
    if (d.drift) this.drawDrift(ctx, d.drift);
    if (d.anchor) this.drawAnchor(ctx, d.anchor);
    if (this.fix && this.fix.payload) this.drawFix(ctx);
    if (this.est && this.est.result) this.drawEstimate(ctx);
    if (d.bow) this.drawBoat(ctx, d.bow, color);
  }

  drawGraticule(ctx, size) {
    const c = this.map.getCenter();
    const imperial = !!(this._hass && this._hass.config && this._hass.config.unit_system && this._hass.config.unit_system.length === "mi");
    const grid = gridSpacing(metersPerPixel(c.lat, this.map.getZoom()), 80, imperial);
    if (!grid) return;
    const { step, unit, px } = grid;
    ctx.save();
    ctx.strokeStyle = "rgba(0,0,0,0.12)";
    ctx.lineWidth = 1;
    const [cx, cy] = this.pt(c.lat, c.lng);
    ctx.beginPath();
    for (let x = ((cx % px) + px) % px; x < size.x; x += px) {
      ctx.moveTo(x, 0);
      ctx.lineTo(x, size.y);
    }
    for (let y = ((cy % px) + px) % px; y < size.y; y += px) {
      ctx.moveTo(0, y);
      ctx.lineTo(size.x, y);
    }
    ctx.stroke();
    ctx.fillStyle = "rgba(0,0,0,0.55)";
    ctx.font = "11px sans-serif";
    ctx.fillText(this.t("grid", { step, unit }), 8, size.y - 8);
    ctx.restore();
  }

  heatSprite(radius) {
    const r = AIS.spriteRadius(radius, HEAT_MAX_PX);
    if (this.sprite && this.sprite.r === r) return this.sprite;
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 2 * r;
    const ctx = canvas.getContext("2d");
    const g = ctx.createRadialGradient(r, r, 0, r, r, r);
    g.addColorStop(0, "rgba(255,120,0,0.28)");
    g.addColorStop(1, "rgba(255,120,0,0)");
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, 2 * r, 2 * r);
    this.sprite = { r, canvas };
    return this.sprite;
  }

  // The heat layer is rendered once per zoom and sample set in projected pixels; a pan or a redraw
  // only places that image. Every sample is drawn, so time spent in one spot still builds up heat.
  drawHeatmap(ctx) {
    if (!this.samples.length) return;
    const zoom = this.map.getZoom();
    const s0 = this.samples[0];
    const sprite = this.heatSprite(this.metersToPx(s0[2], s0[3], HEAT_RADIUS_M));
    const last = this.samples[this.samples.length - 1];
    const key = `${this.sessionId}|${zoom}|${sprite.r}|${this.samples.length}|${s0[0]}|${last[0]}`;
    if (!this.heatCache || this.heatCache.key !== key) this.heatCache = this.buildHeat(zoom, sprite, key);
    const cache = this.heatCache;
    if (cache.canvas) {
      const [x, y] = this.pt(cache.origin.lat, cache.origin.lng);
      ctx.drawImage(cache.canvas, x, y);
      return;
    }
    const size = this.map.getSize();
    const points = this.samples.map((s) => this.pt(s[2], s[3]));
    AIS.drawHeatPoints(ctx, points, sprite, 0, 0, size.x, size.y, 0);
  }

  buildHeat(zoom, sprite, key) {
    const { r } = sprite;
    const projected = this.samples.map((s) => this.map.project([s[2], s[3]], zoom));
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    for (const p of projected) {
      minX = Math.min(minX, p.x);
      minY = Math.min(minY, p.y);
      maxX = Math.max(maxX, p.x);
      maxY = Math.max(maxY, p.y);
    }
    const width = Math.ceil(maxX - minX) + 2 * r;
    const height = Math.ceil(maxY - minY) + 2 * r;
    if (width > HEAT_CACHE_MAX_PX || height > HEAT_CACHE_MAX_PX) return { key, canvas: null };
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, width);
    canvas.height = Math.max(1, height);
    const ox = minX - r;
    const oy = minY - r;
    const points = projected.map((p) => [p.x - ox, p.y - oy]);
    AIS.drawHeatPoints(canvas.getContext("2d"), points, sprite, 0, 0, canvas.width, canvas.height, 0);
    return { key, canvas, origin: this.map.unproject([ox, oy], zoom) };
  }

  drawTrack(ctx) {
    if (this.samples.length < 2) return;
    ctx.save();
    ctx.strokeStyle = "rgba(25,113,194,0.85)";
    ctx.lineWidth = 2;
    ctx.beginPath();
    this.samples.forEach((s, i) => {
      const [x, y] = this.pt(s[2], s[3]);
      if (i === 0 || s[5].includes("b")) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();
    ctx.restore();
  }

  drawZone(ctx, zone, color) {
    const outline = zoneOutline(zone);
    const disk = innerDisk(zone);
    ctx.save();
    ctx.globalAlpha = 0.28;
    ctx.fillStyle = color;
    ctx.beginPath();
    this.pathFrom(ctx, outline);
    ctx.fill();
    ctx.globalAlpha = 1;
    // Warning band: exterior stroke clipped to the zone, minus the protected inner disk.
    const w = this.metersToPx(zone.latitude, zone.longitude, zone.warning_distance || 0);
    const fullyProtected = zone.shape === "wind_shaped" && zone.inner_radius >= zone.radius;
    if (w > 0.5 && !fullyProtected) {
      ctx.save();
      ctx.beginPath();
      this.pathFrom(ctx, outline);
      if (disk) this.pathFrom(ctx, disk);
      ctx.clip("evenodd");
      ctx.strokeStyle = color;
      ctx.globalAlpha = 0.35;
      ctx.lineWidth = 2 * w;
      ctx.lineJoin = "round";
      ctx.beginPath();
      this.pathFrom(ctx, outline);
      ctx.stroke();
      ctx.restore();
    }
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.beginPath();
    this.pathFrom(ctx, outline);
    ctx.stroke();
    if (disk) {
      ctx.setLineDash([4, 4]);
      ctx.lineWidth = 1;
      ctx.strokeStyle = "rgba(0,0,0,0.35)";
      ctx.beginPath();
      this.pathFrom(ctx, disk);
      ctx.stroke();
      ctx.setLineDash([]);
    }
    ctx.restore();
  }

  // ------------------------------------------------------------------ AIS
  applyAis(res) {
    if (!res.ais_enabled) {
      if (this.ais) this.closeAisPopup();
      this.ais = null;
      this.aisHistory.reset();
      return;
    }
    this.aisHistory.apply(res);
    // AIS is on by default: without any AIS source (and no history left) the card looks exactly as
    // it does with AIS off, with no chip, buttons or "No AIS targets" text.
    if (!res.ais_sources && !this.aisHistory.rows.length && !(res.ais && res.ais.length)) {
      if (this.ais) this.closeAisPopup();
      this.ais = null;
      return;
    }
    const prev = this.ais;
    this.ais = {
      targets: "ais" in res ? res.ais : prev ? prev.targets : [],
      rev: "ais" in res ? res.ais_rev : prev ? prev.rev : null,
      status: res.ais_status,
      now: res.ais_now,
      receivedAt: Date.now(),
      names: res.ais_names || {},
      warnings: res.ais_warnings || {},
      inRange: res.ais_in_range ?? null,
      capped: new Set(res.ais_capped || []),
    };
    if (this.selectedAis && !this.ais.targets.some((t) => t.id === this.selectedAis)) this.closeAisPopup();
  }

  aisAge(target) {
    return AIS.targetAge(target, this.ais.now, this.ais.receivedAt, Date.now());
  }

  aisHeatSprite(radius) {
    const r = AIS.spriteRadius(radius, HEAT_MAX_PX);
    if (this.aisSprite && this.aisSprite.r === r) return this.aisSprite;
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 2 * r;
    const ctx = canvas.getContext("2d");
    // Density only (black alpha); colorizeHeat turns the summed alpha into the heat palette.
    const g = ctx.createRadialGradient(r, r, 0, r, r, r);
    g.addColorStop(0, "rgba(0,0,0,0.25)");
    g.addColorStop(1, "rgba(0,0,0,0)");
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, 2 * r, 2 * r);
    this.aisSprite = { r, canvas };
    return this.aisSprite;
  }

  drawAisHistory(ctx, size) {
    const history = this.aisHistory;
    if (!history.rows.length) return;
    const center = this.map.getCenter();
    const [cx, cy] = this.pt(center.lat, center.lng);
    const project = AIS.makeProjector(this.map.getZoom(), center.lat, center.lng, cx, cy);
    const { hideForLive, hideForDimmed } = AIS.historyLayers(
      history.tracks().keys(),
      this.ais.targets.map((t) => t.mmsi),
      this.ais.capped,
    );
    if (this.mode !== "track") {
      const radius = Math.max(AIS_HEAT_MIN_PX, this.metersToPx(center.lat, center.lng, AIS_HEAT_RADIUS_M));
      const sprite = this.aisHeatSprite(radius);
      const heat = this.aisHeatCanvas || (this.aisHeatCanvas = document.createElement("canvas"));
      if (heat.width !== size.x || heat.height !== size.y) {
        heat.width = size.x;
        heat.height = size.y;
      }
      const hctx = heat.getContext("2d", { willReadFrequently: true });
      hctx.clearRect(0, 0, size.x, size.y);
      // Boats that left range or went silent count less; capped boats are not drawn at all.
      hctx.globalAlpha = 0.45;
      const drawn = AIS.drawAisHistory(hctx, history, project, size, "heatmap", sprite, hideForDimmed);
      hctx.globalAlpha = 1;
      if (drawn + AIS.drawAisHistory(hctx, history, project, size, "heatmap", sprite, hideForLive) > 0) {
        const image = hctx.getImageData(0, 0, size.x, size.y);
        AIS.colorizeHeat(image.data, this.heatLut || (this.heatLut = AIS.heatPalette()));
        hctx.putImageData(image, 0, 0);
        ctx.drawImage(heat, 0, 0, size.x, size.y);
      }
    }
    if (this.mode !== "heatmap") {
      ctx.save();
      ctx.globalAlpha = 0.45;
      AIS.drawAisTracks(ctx, history, project, hideForDimmed);
      ctx.globalAlpha = 1;
      AIS.drawAisTracks(ctx, history, project, hideForLive);
      ctx.restore();
    }
  }

  drawAisTargets(ctx) {
    const targets = this.ais.targets;
    const zoom = this.map.getZoom();
    const labels = AIS.labelIds(targets, zoom, this.selectedAis);
    const items = [];
    const circles = [];
    const zone = this.data && this.data.zone;
    for (const t of targets) {
      const opacity = AIS.targetOpacity(this.aisAge(t));
      if (opacity <= 0) continue;
      const [x, y] = this.pt(t.lat, t.lon);
      if (t.circle) {
        const [cx, cy] = this.pt(t.circle.lat, t.circle.lon);
        circles.push({
          x: cx,
          y: cy,
          rPx: this.metersToPx(t.circle.lat, t.circle.lon, t.circle.r),
          kind: t.circle.kind,
          conf: t.circle.conf,
          overlap: AIS.circleOverlapsZone(t.circle, zone),
          opacity,
        });
      }
      const end = AIS.vectorEnd(t);
      items.push({
        target: t,
        x,
        y,
        opacity,
        lengthPx: t.len ? this.metersToPx(t.lat, t.lon, t.len) : 0,
        vector: end ? this.pt(end[0], end[1]) : null,
        label: labels.has(t.id) ? AIS.labelText(t) : null,
        selected: t.id === this.selectedAis,
      });
    }
    // Draw the farthest first so the nearest boats stay on top.
    items.reverse();
    AIS.drawAisCircles(ctx, circles);
    this.aisPoints = AIS.drawAisTargets(ctx, items);
  }

  selectAisAt(point) {
    if (!this.ais || !this.showAis || !point) return;
    const id = AIS.hitTest(this.aisPoints, point.x, point.y);
    if (!id) return;
    const target = this.ais.targets.find((t) => t.id === id);
    if (target) this.openAisPopup(target);
  }

  formatLength(meters) {
    const imperial = !!(this._hass && this._hass.config && this._hass.config.unit_system && this._hass.config.unit_system.length === "mi");
    return imperial ? `${Math.round(meters / 0.3048)} ft` : `${Math.round(meters)} m`;
  }

  navText(code) {
    const known = { 0: "navUnderway", 1: "navAnchor", 5: "navMoored", 7: "navFishing", 8: "navSailing" };
    if (code === null || code === undefined) return null;
    return known[code] ? this.t(known[code]) : this.t("navOther", { code });
  }

  openAisPopup(target) {
    // Built with DOM nodes and textContent: vessel names are untrusted broadcast text.
    const box = document.createElement("div");
    const line = (text, bold) => {
      const node = document.createElement(bold ? "strong" : "div");
      node.textContent = text;
      box.append(node);
    };
    line(AIS.labelText(target), true);
    line(`MMSI ${target.mmsi}`);
    if (target.dist !== null) line(this.t("aisDistance", { distance: this.formatLength(target.dist), bearing: target.brg ?? "?" }));
    if (target.sog !== null && target.sog !== undefined) line(this.t("aisSog", { sog: target.sog.toFixed(1) }));
    const nav = this.navText(target.nav);
    if (nav) line(nav);
    if (target.circle) {
      line(this.t(AIS.circleTextKey(target.circle), { radius: this.formatLength(target.circle.r) }));
    }
    line(this.t("aisAge", { minutes: Math.round(this.aisAge(target) / 60) }));
    this.closeAisPopup(false);
    this.selectedAis = target.id;
    const width = this.map.getSize().x;
    // Pan the popup fully into view, clear of the zoom control (top-left) and attribution (bottom).
    this.aisPopup = L.popup({
      autoPan: true,
      autoPanPaddingTopLeft: [48, 12],
      autoPanPaddingBottomRight: [12, 24],
      maxWidth: Math.max(160, Math.min(280, width - 72)),
    })
      .setLatLng([target.lat, target.lon])
      .setContent(box)
      .openOn(this.map);
    this.aisPopup.on("remove", () => {
      if (this.selectedAis === target.id) this.selectedAis = null;
      this.draw();
    });
    this.draw();
  }

  closeAisPopup(clearSelection = true) {
    if (this.aisPopup) {
      const popup = this.aisPopup;
      this.aisPopup = null;
      this.map.closePopup(popup);
    }
    if (clearSelection) this.selectedAis = null;
  }

  // DRIFT?: the first fitted swing centre (hollow) and where the centre is now (filled).
  drawDrift(ctx, drift) {
    if (!drift.baseline || !drift.centre) return;
    const [bx, by] = this.pt(drift.baseline.latitude, drift.baseline.longitude);
    const [cx, cy] = this.pt(drift.centre.latitude, drift.centre.longitude);
    ctx.save();
    ctx.strokeStyle = FIX_COLOR;
    ctx.fillStyle = FIX_COLOR;
    ctx.lineWidth = 2;
    ctx.setLineDash([6, 4]);
    ctx.beginPath();
    ctx.moveTo(bx, by);
    ctx.lineTo(cx, cy);
    ctx.stroke();
    ctx.setLineDash([]);
    ctx.beginPath();
    ctx.arc(bx, by, 6, 0, Math.PI * 2);
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(cx, cy, 6, 0, Math.PI * 2);
    ctx.fill();
    ctx.font = "11px sans-serif";
    ctx.textBaseline = "middle";
    ctx.lineWidth = 3;
    ctx.strokeStyle = "rgba(255,255,255,0.85)";
    for (const [x, y, key] of [
      [bx, by, "driftBaseline"],
      [cx, cy, "driftCentre"],
    ]) {
      const label = this.t(key);
      ctx.strokeText(label, x + 10, y);
      ctx.fillText(label, x + 10, y);
    }
    ctx.restore();
  }

  drawAnchor(ctx, anchor) {    const [x, y] = this.pt(anchor.latitude, anchor.longitude);
    ctx.save();
    ctx.font = "20px sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = "#1c1c1c";
    ctx.fillText("⚓", x, y);
    ctx.restore();
  }

  drawBoat(ctx, bow, color) {
    const [x, y] = this.pt(bow.latitude, bow.longitude);
    ctx.save();
    if (bow.heading !== null && bow.heading !== undefined && !bow.last_known) {
      const r = ((bow.heading - 90) * Math.PI) / 180;
      ctx.translate(x, y);
      ctx.rotate(r);
      ctx.fillStyle = "#1864ab";
      ctx.beginPath();
      ctx.moveTo(26, 0);
      ctx.lineTo(10, -6);
      ctx.lineTo(10, 6);
      ctx.closePath();
      ctx.fill();
      ctx.fillRect(0, -1.5, 12, 3);
      ctx.setTransform(window.devicePixelRatio || 1, 0, 0, window.devicePixelRatio || 1, 0, 0);
    }
    ctx.beginPath();
    ctx.arc(x, y, 7, 0, Math.PI * 2);
    ctx.lineWidth = 3;
    ctx.strokeStyle = "#fff";
    ctx.fillStyle = bow.last_known ? "rgba(255,255,255,0.6)" : "#1864ab";
    ctx.fill();
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(x, y, 9, 0, Math.PI * 2);
    ctx.lineWidth = 2;
    ctx.strokeStyle = color;
    ctx.stroke();
    if (bow.last_known) {
      ctx.fillStyle = "#333";
      ctx.font = "11px sans-serif";
      ctx.fillText(this.t("lastKnown"), x + 12, y - 10);
    }
    ctx.restore();
  }

  drawWind(ctx, size, from) {
    // Small, bottom-left: away from the zoom control, the attribution and most boat labels.
    const cx = 26;
    const cy = size.y - 40;
    const r = ((from + 180 - 90) * Math.PI) / 180;
    ctx.save();
    ctx.fillStyle = "rgba(255,255,255,0.8)";
    ctx.beginPath();
    ctx.arc(cx, cy, 17, 0, Math.PI * 2);
    ctx.fill();
    ctx.translate(cx, cy);
    ctx.rotate(r);
    ctx.strokeStyle = "#5c2d91";
    ctx.fillStyle = "#5c2d91";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(-11, 0);
    ctx.lineTo(7, 0);
    ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(12, 0);
    ctx.lineTo(6, -4);
    ctx.lineTo(6, 4);
    ctx.closePath();
    ctx.fill();
    ctx.restore();
    ctx.save();
    ctx.fillStyle = "#333";
    ctx.font = "10px sans-serif";
    ctx.textAlign = "left";
    ctx.fillText(`wind ${Math.round(from)}°`, 8, cy + 30);
    ctx.restore();
  }

  // ------------------------------------------------------------ fix-drop sheet
  async openFix() {
    const entryId = this.state && this.state.attributes.entry_id;
    if (!entryId || this.fix || this.est) return;
    const fix = { payload: null, range: null, index: 0, busy: true, error: null };
    this.fix = fix;
    document.addEventListener("keydown", this.onFixKey);
    this.renderBar();
    this.renderSheet();
    try {
      const payload = await this._hass.callWS({ type: "anchor_alarm/track_window", entry_id: entryId });
      if (this.fix !== fix) return;
      fix.payload = payload;
      fix.range = FIX.sliderRange(payload);
      // The slider opens on the current drop time: "no change".
      fix.index = fix.range ? fix.range.count : 0;
      if (!fix.range || !payload.points.length) fix.error = this.t("fixNoTrack");
    } catch (err) {
      if (this.fix !== fix) return;
      fix.error = this.t("fixFailed", { error: (err && (err.message || err.code)) || "?" });
    }
    fix.busy = false;
    this.renderSheet();
    this.draw();
  }

  closeFix() {
    this.fix = null;
    document.removeEventListener("keydown", this.onFixKey);
    this.sheet.hidden = true;
    this.sheet.replaceChildren();
    this.renderBar();
    this.draw();
  }

  fixPosition() {
    const f = this.fix;
    if (!f || !f.payload || !f.range) return null;
    return FIX.candidateAt(f.payload, f.range, f.index);
  }

  async applyFix() {
    const f = this.fix;
    if (!f || !f.range || f.busy) return;
    const ts = FIX.indexToTs(f.range, f.index);
    f.busy = true;
    f.error = null;
    this.renderSheet();
    try {
      await this._hass.callService("anchor_alarm", "fix_drop", {
        entity_id: this.config.entity,
        time: new Date(ts * 1000).toISOString(),
      });
      if (this.fix === f) this.closeFix();
      this.scheduleFetch(true);
    } catch (err) {
      if (this.fix !== f) return;
      f.busy = false;
      f.error = this.t("fixFailed", { error: (err && (err.message || err.code)) || "?" });
      this.renderSheet();
    }
  }

  renderSheet() {
    // Built with DOM nodes and textContent, like the bar.
    const f = this.fix;
    if (!f) return;
    const el = (tag, text, className) => {
      const node = document.createElement(tag);
      if (text) node.textContent = text;
      if (className) node.className = className;
      return node;
    };
    const nodes = [el("strong", this.t("fixTitle"))];
    const cancel = el("button", this.t("fixCancel"));
    cancel.dataset.act = "fix-cancel";
    cancel.addEventListener("click", () => this.closeFix());
    const row = el("div", "", "row");
    const p = f.payload;
    if (!p && f.busy) nodes.push(el("div", this.t("fixLoading"), "note"));
    if (p && f.range && p.points.length) {
      const slider = el("input", "", "grow");
      slider.type = "range";
      slider.min = "0";
      slider.max = String(f.range.count);
      slider.step = "1";
      slider.value = String(f.index);
      slider.disabled = f.busy;
      const line = el("div");
      const antenna = el("div", this.t("fixAntenna"), "note warn");
      const apply = el("button", this.t("fixApply"), "primary");
      apply.dataset.act = "fix-apply";
      apply.addEventListener("click", () => this.applyFix());
      const update = () => {
        const ts = FIX.indexToTs(f.range, f.index);
        const at = FIX.candidateAt(p, f.range, f.index);
        const time = FIX.clockTime(ts);
        if (at && at.current) {
          line.textContent = this.t("fixCurrent", { time });
        } else if (at && p.current) {
          const { distance, bearing } = FIX.offsetFrom(p.current, at);
          line.textContent = this.t("fixAt", { time, distance: this.formatLength(distance), bearing });
        } else {
          line.textContent = this.t("fixNoPosition", { time });
        }
        antenna.hidden = !(at && at.antenna);
        apply.disabled = f.busy || !at || f.index === f.range.count;
      };
      slider.addEventListener("input", () => {
        f.index = Number(slider.value);
        update();
        this.draw();
      });
      const sliderRow = el("div", "", "row");
      sliderRow.append(slider);
      nodes.push(sliderRow, line, antenna);
      const note = FIX.coverageNote(p.coverage);
      if (note) nodes.push(el("div", this.t(note.key, { time: FIX.clockTime(note.ts) }), "note"));
      if (this.data && this.data.mode === "anchored") nodes.push(el("div", this.t("fixRecalc"), "note"));
      if (p.suggested) {
        const chip = el("button", this.t("fixSuggested"));
        chip.dataset.act = "fix-suggested";
        chip.disabled = f.busy;
        chip.addEventListener("click", () => {
          f.index = FIX.tsToIndex(f.range, p.suggested.ts);
          slider.value = String(f.index);
          update();
          this.draw();
        });
        row.append(chip);
      }
      row.append(el("span", "", "grow"), cancel, apply);
      update();
    } else {
      row.append(el("span", "", "grow"), cancel);
    }
    nodes.push(row);
    if (f.error) nodes.push(el("div", f.error, "warn"));
    this.sheet.replaceChildren(...nodes);
    this.sheet.hidden = false;
  }

  // The window track, a hollow "ghost" anchor at the slider time and a dashed line to the current anchor.
  drawFix(ctx) {
    const p = this.fix.payload;
    ctx.save();
    ctx.strokeStyle = FIX_COLOR;
    ctx.lineWidth = 2.5;
    ctx.beginPath();
    p.points.forEach((q, i) => {
      const [x, y] = this.pt(q[1], q[2]);
      if (i === 0 || q[3].includes("b")) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();
    const pos = this.fixPosition();
    if (pos) {
      const [gx, gy] = this.pt(pos.lat, pos.lon);
      if (p.current) {
        const [cx, cy] = this.pt(p.current.lat, p.current.lon);
        ctx.setLineDash([6, 4]);
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        ctx.moveTo(cx, cy);
        ctx.lineTo(gx, gy);
        ctx.stroke();
        ctx.setLineDash([]);
      }
      ctx.fillStyle = "rgba(255,255,255,0.7)";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.arc(gx, gy, 13, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
      ctx.font = "18px sans-serif";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.lineWidth = 1;
      ctx.strokeText("⚓", gx, gy);
    }
    ctx.restore();
  }

  // ------------------------------------------------------------ check-anchor sheet
  async openEstimate() {
    const entryId = this.state && this.state.attributes.entry_id;
    if (!entryId || this.fix || this.est) return;
    const est = { result: null, receivedAt: 0, busy: true, error: null };
    this.est = est;
    document.addEventListener("keydown", this.onFixKey);
    this.renderBar();
    this.renderEstimate();
    try {
      const result = await this._hass.callWS({ type: "anchor_alarm/estimate_anchor", entry_id: entryId });
      if (this.est !== est) return;
      est.result = result;
      est.receivedAt = Date.now();
    } catch (err) {
      if (this.est !== est) return;
      est.error = this.t("estimateFailed", { error: (err && (err.message || err.code)) || "?" });
    }
    est.busy = false;
    this.renderEstimate();
    this.draw();
  }

  closeEstimate() {
    this.est = null;
    document.removeEventListener("keydown", this.onFixKey);
    this.sheet.hidden = true;
    this.sheet.replaceChildren();
    this.renderBar();
    this.draw();
  }

  async applyEstimate() {
    const est = this.est;
    if (!est || !est.result || !est.result.proposal_id || est.busy) return;
    est.busy = true;
    est.error = null;
    this.renderEstimate();
    try {
      await this._hass.callService("anchor_alarm", "apply_anchor_estimate", {
        entity_id: this.config.entity,
        proposal_id: est.result.proposal_id,
      });
      if (this.est === est) this.closeEstimate();
      this.scheduleFetch(true);
    } catch (err) {
      if (this.est !== est) return;
      est.busy = false;
      est.error = this.t("estimateFailed", { error: (err && (err.message || err.code)) || "?" });
      this.renderEstimate();
    }
  }

  renderEstimate() {
    // Built with DOM nodes and textContent, like the bar.
    const est = this.est;
    if (!est) return;
    const el = (tag, text, className) => {
      const node = document.createElement(tag);
      if (text) node.textContent = text;
      if (className) node.className = className;
      return node;
    };
    const nodes = [el("strong", this.t("estimateTitle"))];
    if (!est.result && est.busy) nodes.push(el("div", this.t("estimateLoading"), "note"));
    const info = EST.describe(est.result);
    if (info) {
      info.lines.forEach((line, i) => {
        const vars = EST.resolveVars(line.vars, (k) => this.t(k), (m) => this.formatLength(m));
        const last = info.kind === "ok" && i === info.lines.length - 1;
        nodes.push(el("div", this.t(line.key, vars), info.kind === "drag" ? "warn" : last ? "note" : ""));
      });
    }
    const row = el("div", "", "row");
    const cancel = el("button", this.t("estimateCancel"));
    cancel.dataset.act = "estimate-cancel";
    cancel.addEventListener("click", () => this.closeEstimate());
    row.append(el("span", "", "grow"), cancel);
    if (info && info.kind === "ok" && info.canApply) {
      const apply = el("button", this.t("estimateApply"), "primary est");
      apply.dataset.act = "estimate-apply";
      apply.disabled = est.busy || EST.secondsLeft(est.result, est.receivedAt, Date.now()) <= 0;
      apply.addEventListener("click", () => this.applyEstimate());
      row.append(apply);
    }
    nodes.push(row);
    if (est.error) nodes.push(el("div", est.error, "warn"));
    this.sheet.replaceChildren(...nodes);
    this.sheet.hidden = false;
  }

  // The proposed anchor (hollow), the fitted swing circle (dashed) and a dashed line from the current centre.
  drawEstimate(ctx) {
    const o = EST.overlay(this.est.result);
    if (!o) return;
    const [x, y] = this.pt(o.lat, o.lon);
    ctx.save();
    ctx.strokeStyle = EST_COLOR;
    ctx.lineWidth = 2;
    if (o.circle) {
      ctx.setLineDash([6, 4]);
      ctx.beginPath();
      ctx.arc(x, y, this.metersToPx(o.lat, o.lon, o.circle), 0, Math.PI * 2);
      ctx.stroke();
    }
    if (o.current) {
      const [cx, cy] = this.pt(o.current.lat, o.current.lon);
      ctx.setLineDash([6, 4]);
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.lineTo(x, y);
      ctx.stroke();
    }
    ctx.setLineDash([]);
    ctx.fillStyle = "rgba(255,255,255,0.7)";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.arc(x, y, 13, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();
    ctx.font = "18px sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.lineWidth = 1;
    ctx.strokeText("⚓", x, y);
    ctx.restore();
  }
}
