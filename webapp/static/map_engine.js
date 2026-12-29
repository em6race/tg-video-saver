/* NEPTUN-style MapLibre GL JS Radar Engine (WebGL, setFeatureState, 3-layer trajectories, 1.5Hz dead-reckoning) */
(function () {
  "use strict";

  const TYPE_COLOR = {
    uav: "#f0820e",
    fpv: "#f0820e",
    shahed: "#f0820e",
    drone: "#f0820e",
    jet_uav: "#a855f7",
    jet_drone: "#a855f7",
    missile: "#e2384f",
    cruise_missile: "#e2384f",
    ballistic: "#e11d74",
    ballistic_missile: "#e11d74",
    hypersonic: "#e11d74",
    kinzhal: "#e11d74",
    mig31k: "#7c4dff",
    kab: "#d9531e",
    guided_bomb: "#d9531e",
    recon: "#1f9bd8",
    recon_uav: "#1f9bd8",
    artillery: "#f97316",
    unknown: "#6b7790",
  };

  const OBLAST_ALIASES = {
    "м. київ": "м. київ",
    "м.київ": "м. київ",
    "місто київ": "м. київ",
    "київ": "м. київ",
    "київ м.": "м. київ",
    "київська область": "київська",
    "автономна республіка крим": "автономна республіка крим",
    "ар крим": "автономна республіка крим",
    "а.р. крим": "автономна республіка крим",
    "крим": "автономна республіка крим",
    "кримська": "автономна республіка крим",
    "м. севастополь": "севастополь",
    "місто севастополь": "севастополь",
    "севастополь": "севастополь",
  };

  const DISTRICT_ALIASES = {
    "червоноградський": "шептицький",
    "шептицький": "шептицький",
    "новомосковський": "самарівський",
    "самарівський": "самарівський",
    "красноградський": "берестинський",
    "берестинський": "берестинський",
    "новоград-волинський": "звягельський",
    "звягельський": "звягельський",
    "володимир-волинський": "володимирський",
    "володимирський": "володимирський",
    "сєвєродонецький": "сіверськодонецький",
    "сіверськодонецький": "сіверськодонецький",
    "красногвардійський": "курманський",
    "курманський": "курманський",
    "м. київ": "м. київ",
    "київ": "м. київ",
  };

  function normApostrophe(s) {
    return String(s || "")
      .replace(/[’`ʼ‘´′]/g, "'")
      .replace(/\u00a0/g, " ")
      .toLowerCase()
      .replace(/\s+/g, " ")
      .trim();
  }

  function canonicalOblastKey(name) {
    const s = normApostrophe(name);
    if (!s) return "";
    if (OBLAST_ALIASES[s]) return OBLAST_ALIASES[s];
    let stripped = s.replace(/\s*(?:область|обл\.?)\s*$/, "").trim();
    stripped = stripped.replace(/^(?:область|обл\.?)\s+/, "").trim();
    if (stripped === "київ") return "м. київ";
    if (OBLAST_ALIASES[stripped]) return OBLAST_ALIASES[stripped];
    return stripped;
  }

  function canonicalDistrictKey(name) {
    let s = normApostrophe(name);
    if (!s) return "";
    if (s === "м. київ" || s === "місто київ" || s === "київ") return "м. київ";
    if (s === "м. севастополь" || s === "місто севастополь" || s === "севастополь") return "севастополь";
    s = s.replace(/\s*(?:район|р-н\.?)\s*$/, "").trim();
    if (s.includes(":")) {
      const tail = s.split(":", 2)[1].trim();
      return DISTRICT_ALIASES[tail] || tail;
    }
    return DISTRICT_ALIASES[s] || s;
  }

  function destPoint(lat, lon, bearingDeg, distKm) {
    if (distKm <= 0) return [lon, lat];
    const R = 6371.0;
    const ang = distKm / R;
    const brng = (bearingDeg * Math.PI) / 180;
    const lat1 = (lat * Math.PI) / 180;
    const lon1 = (lon * Math.PI) / 180;
    const sinLat2 = Math.max(-1, Math.min(1, Math.sin(lat1) * Math.cos(ang) + Math.cos(lat1) * Math.sin(ang) * Math.cos(brng)));
    const lat2 = Math.asin(sinLat2);
    const lon2 = lon1 + Math.atan2(Math.sin(brng) * Math.sin(ang) * Math.cos(lat1), Math.cos(ang) - Math.sin(lat1) * Math.sin(lat2));
    return [(((lon2 * 180) / Math.PI) + 540) % 360 - 180, (lat2 * 180) / Math.PI];
  }

  function makeCircleRing(lat, lon, radiusKm, steps = 48) {
    const pts = [];
    for (let i = 0; i <= steps; i++) {
      pts.push(destPoint(lat, lon, (i / steps) * 360, radiusKm));
    }
    return pts;
  }

  function buildHatchImageData() {
    const size = 16;
    const canvas = document.createElement("canvas");
    canvas.width = size;
    canvas.height = size;
    const ctx = canvas.getContext("2d");
    ctx.fillStyle = "rgba(120, 40, 60, 0.22)";
    ctx.fillRect(0, 0, size, size);
    ctx.strokeStyle = "rgba(235, 95, 115, 0.42)";
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(-4, 16);
    ctx.lineTo(16, -4);
    ctx.moveTo(4, 24);
    ctx.lineTo(24, 4);
    ctx.stroke();
    return ctx.getImageData(0, 0, size, size);
  }

  function threatSvg(type, color, rotDeg) {
    const t = String(type || "").toLowerCase();
    let shape;
    if (t.includes("ballistic") || t.includes("kinzhal") || t.includes("hypersonic")) {
      shape = `<polygon points="12,1 20,21 12,16 4,21" fill="${color}" stroke="#0b0f17" stroke-width="1.4"/>`;
    } else if (t.includes("missile")) {
      shape = `<path d="M12 2 L16 14 L19 19 L12 16 L5 19 L8 14 Z" fill="${color}" stroke="#0b0f17" stroke-width="1.3"/>`;
    } else if (t.includes("mig")) {
      shape = `<path d="M12 1 L14 8 L22 15 L14 14 L13 21 L16 23 L8 23 L11 21 L10 14 L2 15 L10 8 Z" fill="${color}" stroke="#0b0f17" stroke-width="1"/>`;
    } else if (t.includes("kab") || t.includes("bomb")) {
      shape = `<rect x="8" y="4" width="8" height="16" rx="4" fill="${color}" stroke="#0b0f17" stroke-width="1.4"/>`;
    } else if (t.includes("recon")) {
      shape = `<circle cx="12" cy="12" r="7" fill="${color}" stroke="#0b0f17" stroke-width="1.5"/><circle cx="12" cy="12" r="2.5" fill="#fff"/>`;
    } else {
      // Shahed / UAV delta wing
      shape = `<path d="M12 2 L21 19 L12 15 L3 19 Z" fill="${color}" stroke="#0b0f17" stroke-width="1.4"/>`;
    }
    const rot = Number.isFinite(rotDeg) ? rotDeg : 0;
    return `<svg viewBox="0 0 24 24" style="transform:rotate(${rot}deg)">${shape}</svg>`;
  }

  class RadarMapEngine {
    constructor(containerId, callbacks = {}) {
      this.containerId = containerId;
      this.cb = callbacks;
      this.map = null;
      this.ready = false;
      this.pickMode = false;
      this.showTrajectories = true;
      this.showRings = true;
      this.showTot = true;
      this.isStale = false;

      this._oblastIds = new Set();
      this._raionIds = new Set();
      this._prevOblastState = new Map();
      this._prevRaionState = new Map();

      this._threats = [];
      this._threatMarkers = new Map(); // id -> {marker, el, data, baseTs}
      this._tickMarkers = [];
      this._userPinMarkers = [];
      this._labelMarkers = [];
      this._animTimer = null;
      this._activeLocation = null;
      this._lastLivePayload = null;
    }

    init() {
      const container = document.getElementById(this.containerId);
      const fallback = document.getElementById("map-fallback");
      if (!container || typeof window.maplibregl === "undefined") {
        if (fallback) fallback.classList.remove("hidden");
        return false;
      }

      try {
        this.map = new maplibregl.Map({
          container,
          style: {
            version: 8,
            sources: {},
            layers: [
              { id: "bg", type: "background", paint: { "background-color": "#0B0F17" } },
            ],
          },
          center: [31.2, 48.6],
          zoom: 5.0,
          minZoom: 4.0,
          maxZoom: 12.5,
          maxBounds: [[18.0, 42.0], [44.0, 54.5]],
          attributionControl: false,
          dragRotate: false,
          pitchWithRotate: false,
          pixelRatio: Math.min(window.devicePixelRatio || 1, 2),
        });
      } catch (err) {
        console.warn("MapLibre init error:", err);
        if (fallback) fallback.classList.remove("hidden");
        return false;
      }

      const canvas = this.map.getCanvas();
      canvas.addEventListener("webglcontextlost", (e) => {
        e.preventDefault();
        if (fallback) fallback.classList.remove("hidden");
      });
      canvas.addEventListener("webglcontextrestored", () => {
        if (fallback) fallback.classList.add("hidden");
        this.resize();
      });

      this.map.on("click", (e) => {
        if (!this.pickMode) return;
        if (this.cb.onMapPick) this.cb.onMapPick(e.lngLat.lat, e.lngLat.lng);
      });

      this.map.on("zoomend", () => this._updateLabelVisibility());

      this.map.on("load", async () => {
        try {
          if (!this.map.hasImage("tot-hatch")) {
            this.map.addImage("tot-hatch", buildHatchImageData());
          }
          await this._loadBaseLayers();
          this.ready = true;
          if (this._lastLivePayload) this.updateLive(this._lastLivePayload, this._activeLocation);
          this._startDeadReckoningLoop();
        } catch (err) {
          console.warn("Map base layers failed:", err);
        }
      });

      return true;
    }

    async _fetchGeoJson(layer) {
      const resp = await fetch(`/api/geojson/${layer}`);
      if (!resp.ok) throw new Error(`GeoJSON ${layer}: ${resp.status}`);
      return await resp.json();
    }

    async _loadBaseLayers() {
      const [oblasts, raions, tot, obLabels, cities] = await Promise.allSettled([
        this._fetchGeoJson("oblasts"),
        this._fetchGeoJson("raions"),
        this._fetchGeoJson("tot"),
        this._fetchGeoJson("oblast-labels"),
        this._fetchGeoJson("cities"),
      ]);

      // Normalize feature IDs via promoteId: "__key" (MapLibre GL JS v5 requires promoteId for string feature-state IDs!)
      if (oblasts.status === "fulfilled") {
        const fc = oblasts.value;
        (fc.features || []).forEach((f, idx) => {
          const props = f.properties || (f.properties = {});
          const key = canonicalOblastKey(props.key || props.region || props.name || `ob_${idx}`);
          props.__key = key || `ob_${idx}`;
          this._oblastIds.add(props.__key);
        });
        this.map.addSource("oblasts", { type: "geojson", data: fc, promoteId: "__key" });
        this.map.addLayer({
          id: "oblasts-fill",
          type: "fill",
          source: "oblasts",
          paint: {
            "fill-color": [
              "case",
              ["==", ["feature-state", "level"], "red"], "#a5222a",
              ["==", ["feature-state", "level"], "yellow"], "#b58214",
              "#141c2b",
            ],
            "fill-opacity": [
              "case",
              ["==", ["feature-state", "level"], "red"], 0.42,
              ["==", ["feature-state", "level"], "yellow"], 0.36,
              0.92,
            ],
          },
        });
      }

      if (raions.status === "fulfilled") {
        const fc = raions.value;
        (fc.features || []).forEach((f, idx) => {
          const props = f.properties || (f.properties = {});
          const key = canonicalDistrictKey(props.key || props.rayon || props.name || `r_${idx}`);
          props.__key = key || `r_${idx}`;
          this._raionIds.add(props.__key);
        });
        this.map.addSource("raions", { type: "geojson", data: fc, promoteId: "__key" });
        this.map.addLayer({
          id: "raions-fill",
          type: "fill",
          source: "raions",
          paint: {
            "fill-color": [
              "case",
              ["==", ["feature-state", "level"], "red"], "#be262d",
              ["==", ["feature-state", "level"], "yellow"], "#d69816",
              "transparent",
            ],
            "fill-opacity": [
              "case",
              ["==", ["feature-state", "level"], "red"], 0.48,
              ["==", ["feature-state", "level"], "yellow"], 0.40,
              0,
            ],
          },
        });
        this.map.addLayer({
          id: "raions-line",
          type: "line",
          source: "raions",
          paint: { "line-color": "#263348", "line-width": 0.7, "line-opacity": 0.65 },
        });
      }

      if (oblasts.status === "fulfilled") {
        this.map.addLayer({
          id: "oblasts-line",
          type: "line",
          source: "oblasts",
          paint: { "line-color": "#4f6587", "line-width": 1.3, "line-opacity": 0.85 },
        });
      }

      if (tot.status === "fulfilled") {
        this.map.addSource("tot", { type: "geojson", data: tot.value });
        this.map.addLayer({
          id: "tot-fill",
          type: "fill",
          source: "tot",
          layout: { visibility: this.showTot ? "visible" : "none" },
          paint: { "fill-pattern": "tot-hatch", "fill-opacity": 0.85 },
        });
      }

      // Dynamic GeoJSON overlay sources
      const emptyFC = { type: "FeatureCollection", features: [] };
      this.map.addSource("rings", { type: "geojson", data: emptyFC });
      this.map.addLayer({
        id: "rings-line",
        type: "line",
        source: "rings",
        layout: { visibility: this.showRings ? "visible" : "none" },
        paint: {
          "line-color": ["get", "color"],
          "line-width": ["get", "width"],
          "line-dasharray": [4, 4],
          "line-opacity": 0.55,
        },
      });

      this.map.addSource("cones", { type: "geojson", data: emptyFC });
      this.map.addLayer({
        id: "cones-fill",
        type: "fill",
        source: "cones",
        layout: { visibility: this.showTrajectories ? "visible" : "none" },
        paint: { "fill-color": ["get", "color"], "fill-opacity": 0.14 },
      });

      this.map.addSource("uncertainty", { type: "geojson", data: emptyFC });
      this.map.addLayer({
        id: "uncertainty-fill",
        type: "fill",
        source: "uncertainty",
        paint: { "fill-color": ["get", "color"], "fill-opacity": 0.08 },
      });
      this.map.addLayer({
        id: "uncertainty-line",
        type: "line",
        source: "uncertainty",
        paint: { "line-color": ["get", "color"], "line-width": 0.8, "line-opacity": 0.35 },
      });

      this.map.addSource("trails", { type: "geojson", data: emptyFC });
      this.map.addLayer({
        id: "trails-line",
        type: "line",
        source: "trails",
        layout: { visibility: this.showTrajectories ? "visible" : "none" },
        paint: { "line-color": ["get", "color"], "line-width": 2.0, "line-opacity": 0.65 },
      });

      this.map.addSource("forecasts", { type: "geojson", data: emptyFC });
      this.map.addLayer({
        id: "forecasts-line",
        type: "line",
        source: "forecasts",
        layout: { visibility: this.showTrajectories ? "visible" : "none" },
        paint: {
          "line-color": ["get", "color"],
          "line-width": 1.9,
          "line-dasharray": [3, 3],
          "line-opacity": 0.85,
        },
      });

      this.map.addSource("intercepts", { type: "geojson", data: emptyFC });
      this.map.addLayer({
        id: "intercepts-line",
        type: "line",
        source: "intercepts",
        paint: {
          "line-color": "#ff4d6d",
          "line-width": 1.8,
          "line-dasharray": [2, 2],
          "line-opacity": 0.85,
        },
      });

      // Ukrainian HTML/DOM Labels (never rely on external glyph PBF servers!)
      if (obLabels.status === "fulfilled") {
        (obLabels.value.features || []).forEach((f) => {
          const coords = f.geometry && f.geometry.coordinates;
          const p = f.properties || {};
          const label = p.n || p.short || p.name || p.label;
          if (!coords || !label) return;
          const el = document.createElement("div");
          el.className = "map-label-oblast";
          el.textContent = String(label).replace(" область", "").replace("Автономна Республіка ", "");
          const marker = new maplibregl.Marker({ element: el, anchor: "center" }).setLngLat(coords).addTo(this.map);
          this._labelMarkers.push({ marker, el, kind: "oblast" });
        });
      }
      if (cities.status === "fulfilled") {
        let city2Count = 0;
        (cities.value.features || []).forEach((f) => {
          const coords = f.geometry && f.geometry.coordinates;
          const p = f.properties || {};
          const label = p.n || p.name || p.label;
          const rank = Number(p.r);
          if (!coords || !label) return;
          let kind = null;
          if (Number.isFinite(rank) && rank <= 1) {
            kind = "city1";
          } else if (Number.isFinite(rank) && rank === 2 && city2Count < 70) {
            kind = "city2";
            city2Count++;
          }
          if (!kind) return;
          const el = document.createElement("div");
          el.className = "map-label-city";
          el.textContent = String(label);
          const marker = new maplibregl.Marker({ element: el, anchor: "center" }).setLngLat(coords).addTo(this.map);
          this._labelMarkers.push({ marker, el, kind });
        });
      }
      this._updateLabelVisibility();
    }

    _updateLabelVisibility() {
      if (!this.map) return;
      const z = this.map.getZoom();
      this._labelMarkers.forEach(({ el, kind }) => {
        if (kind === "oblast") el.style.display = z <= 7.8 ? "block" : "none";
        else if (kind === "city1") el.style.display = z >= 5.8 ? "block" : "none";
        else if (kind === "city2") el.style.display = z >= 7.4 ? "block" : "none";
      });
    }

    setLayerVisibility({ trajectories, rings, tot }) {
      if (typeof trajectories === "boolean") this.showTrajectories = trajectories;
      if (typeof rings === "boolean") this.showRings = rings;
      if (typeof tot === "boolean") this.showTot = tot;
      if (!this.ready || !this.map) return;
      const setVis = (id, on) => {
        if (this.map.getLayer(id)) this.map.setLayoutProperty(id, "visibility", on ? "visible" : "none");
      };
      setVis("tot-fill", this.showTot);
      setVis("rings-line", this.showRings);
      setVis("cones-fill", this.showTrajectories);
      setVis("trails-line", this.showTrajectories);
      setVis("forecasts-line", this.showTrajectories);
      this._tickMarkers.forEach((m) => {
        m.getElement().style.display = this.showTrajectories ? "block" : "none";
      });
    }

    setStale(stale) {
      this.isStale = !!stale;
    }

    setPickMode(on) {
      this.pickMode = !!on;
      if (this.map) this.map.getCanvas().style.cursor = this.pickMode ? "crosshair" : "";
    }

    resize() {
      if (this.map) {
        try { this.map.resize(); } catch (_) {}
      }
    }

    fitUkraine() {
      if (!this.map) return;
      this.map.fitBounds([[22.0, 44.3], [40.3, 52.5]], { padding: { top: 75, bottom: 45, left: 20, right: 20 }, duration: 500 });
    }

    focusPoint(lat, lon, zoom = 7.6) {
      if (!this.map || !Number.isFinite(lat) || !Number.isFinite(lon)) return;
      this.map.flyTo({ center: [lon, lat], zoom, duration: 550 });
    }

    updateLocations(locations, activeLoc) {
      this._activeLocation = activeLoc || null;
      if (!this.ready || !this.map) return;

      this._userPinMarkers.forEach((m) => m.remove());
      this._userPinMarkers = [];

      const ringFeatures = [];
      (locations || []).forEach((loc) => {
        const lat = Number(loc.lat);
        const lon = Number(loc.lon);
        if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
        const el = document.createElement("div");
        el.className = "user-pin-marker";
        el.textContent = loc.icon || "🏠";
        const marker = new maplibregl.Marker({ element: el, anchor: "center" }).setLngLat([lon, lat]).addTo(this.map);
        this._userPinMarkers.push(marker);

        if (activeLoc && Number(loc.id) === Number(activeLoc.id)) {
          ringFeatures.push({
            type: "Feature",
            properties: { color: "#ff4d6d", width: 1.4 },
            geometry: { type: "LineString", coordinates: makeCircleRing(lat, lon, 20) },
          });
          ringFeatures.push({
            type: "Feature",
            properties: { color: "#f0a500", width: 1.2 },
            geometry: { type: "LineString", coordinates: makeCircleRing(lat, lon, Number(loc.uav_radius_km) || 110) },
          });
          ringFeatures.push({
            type: "Feature",
            properties: { color: "#e2384f", width: 1.0 },
            geometry: { type: "LineString", coordinates: makeCircleRing(lat, lon, Number(loc.missile_radius_km) || 180) },
          });
        }
      });

      const src = this.map.getSource("rings");
      if (src) src.setData({ type: "FeatureCollection", features: ringFeatures });
    }

    updateLive(live, activeLoc, sourceMode = "dual") {
      this._lastLivePayload = live;
      if (activeLoc !== undefined) this._activeLocation = activeLoc;
      if (!this.ready || !this.map || !live) return;

      // 1. Update alert polygon feature states
      const nextOb = new Map();
      const nextRa = new Map();

      if (sourceMode === "dual" || sourceMode === "neptun") {
        const na = live.neptun_alerts || {};
        (na.oblasts || []).forEach((o) => {
          const k = canonicalOblastKey(o.key || o.name);
          const lvl = (o.level || "red").toLowerCase() === "yellow" ? "yellow" : "red";
          if (k && (lvl === "red" || !nextOb.has(k))) nextOb.set(k, lvl);
        });
        (na.raions || []).forEach((r) => {
          const k = canonicalDistrictKey(r.key || r.name);
          const lvl = (r.level || "red").toLowerCase() === "yellow" ? "yellow" : "red";
          if (k && (lvl === "red" || !nextRa.has(k))) nextRa.set(k, lvl);
        });
      }

      if (sourceMode === "dual" || sourceMode === "official") {
        (live.ua_alerts || []).forEach((item) => {
          if (!item || !Array.isArray(item.activeAlerts) || item.activeAlerts.length === 0) return;
          const rt = item.regionType;
          const rn = item.regionName || "";
          if (rt === "State") {
            const k = canonicalOblastKey(rn);
            if (k) nextOb.set(k, "red");
          } else if (rt === "District") {
            const k = canonicalDistrictKey(rn);
            if (k) nextRa.set(k, "red");
          }
        });
      }

      this._oblastIds.forEach((id) => {
        const lvl = nextOb.get(id) || "none";
        if (this._prevOblastState.get(id) !== lvl) {
          this.map.setFeatureState({ source: "oblasts", id }, { level: lvl });
          this._prevOblastState.set(id, lvl);
        }
      });
      this._raionIds.forEach((id) => {
        const lvl = nextRa.get(id) || "none";
        if (this._prevRaionState.get(id) !== lvl) {
          this.map.setFeatureState({ source: "raions", id }, { level: lvl });
          this._prevRaionState.set(id, lvl);
        }
      });

      // 2. Build 3-layer trajectories + markers
      const threats = Array.isArray(live.threats) ? live.threats : [];
      this._threats = threats;
      const nowMs = Date.now();
      const trailFeatures = [];
      const coneFeatures = [];
      const forecastFeatures = [];
      const uncFeatures = [];
      const interceptFeatures = [];
      const activeIds = new Set();

      this._tickMarkers.forEach((m) => m.remove());
      this._tickMarkers = [];

      const uLat = this._activeLocation && Number.isFinite(Number(this._activeLocation.lat)) ? Number(this._activeLocation.lat) : null;
      const uLon = this._activeLocation && Number.isFinite(Number(this._activeLocation.lon)) ? Number(this._activeLocation.lon) : null;

      threats.forEach((t) => {
        if (!t || !t.id || t.areaOnly) return;
        const traj = t.trajectory || {};
        const pos = traj.predicted_pos || { lat: Number(t.lat), lon: Number(t.lon), heading: t.heading };
        if (!Number.isFinite(pos.lat) || !Number.isFinite(pos.lon)) return;
        const tid = String(t.id);
        activeIds.add(tid);

        const tType = String(t.type || "unknown").toLowerCase();
        const color = TYPE_COLOR[tType] || TYPE_COLOR.unknown;

        // Trail
        if (Array.isArray(traj.trail) && traj.trail.length >= 2) {
          trailFeatures.push({
            type: "Feature",
            properties: { color },
            geometry: { type: "LineString", coordinates: traj.trail.map((p) => [p[0], p[1]]) },
          });
        }
        // Cone
        if (Array.isArray(traj.forecast_cone) && traj.forecast_cone.length >= 4) {
          coneFeatures.push({
            type: "Feature",
            properties: { color },
            geometry: { type: "Polygon", coordinates: [traj.forecast_cone] },
          });
        }
        // Forecast line + minute ticks for incoming/close threats
        if (Array.isArray(traj.forecast_line) && traj.forecast_line.length >= 2) {
          forecastFeatures.push({
            type: "Feature",
            properties: { color },
            geometry: { type: "LineString", coordinates: traj.forecast_line.map((p) => [p[0], p[1]]) },
          });
          if (traj.is_towards_user || (traj.distance_km != null && traj.distance_km <= 140)) {
            traj.forecast_line.slice(1).forEach((pt) => {
              if (!pt[2]) return;
              const tel = document.createElement("div");
              tel.className = "forecast-tick";
              tel.textContent = `+${pt[2]} хв`;
              tel.style.display = this.showTrajectories ? "block" : "none";
              const tm = new maplibregl.Marker({ element: tel, anchor: "bottom" }).setLngLat([pt[0], pt[1]]).addTo(this.map);
              this._tickMarkers.push(tm);
            });
          }
        }
        // Uncertainty halo
        const unc = Number(t.uncertaintyKm);
        if (Number.isFinite(unc) && unc >= 5 && unc <= 120) {
          uncFeatures.push({
            type: "Feature",
            properties: { color },
            geometry: { type: "Polygon", coordinates: [makeCircleRing(pos.lat, pos.lon, unc, 24)] },
          });
        }
        // Incoming intercept line
        if (traj.is_towards_user && uLat !== null && uLon !== null) {
          interceptFeatures.push({
            type: "Feature",
            properties: {},
            geometry: { type: "LineString", coordinates: [[pos.lon, pos.lat], [uLon, uLat]] },
          });
        }

        // Threat DOM marker (reused smoothly)
        const existing = this._threatMarkers.get(tid);
        const count = Number(t.count) || 1;
        const rot = Number.isFinite(Number(pos.heading)) ? Number(pos.heading) : 0;
        const html = threatSvg(tType, color, rot) + (count > 1 ? `<span class="threat-count-badge">×${count}</span>` : "");

        if (existing) {
          existing.data = t;
          existing.baseLat = pos.lat;
          existing.baseLon = pos.lon;
          existing.baseTs = nowMs;
          existing.el.innerHTML = html;
          existing.el.classList.toggle("stale", !!pos.stale);
          existing.el.classList.toggle("towards", !!traj.is_towards_user);
          existing.marker.setLngLat([pos.lon, pos.lat]);
        } else {
          const el = document.createElement("div");
          el.className = "threat-marker" + (pos.stale ? " stale" : "") + (traj.is_towards_user ? " towards" : "");
          el.innerHTML = html;
          el.addEventListener("click", (ev) => {
            ev.stopPropagation();
            if (this.cb.onThreatClick) this.cb.onThreatClick(t);
          });
          const marker = new maplibregl.Marker({ element: el, anchor: "center" }).setLngLat([pos.lon, pos.lat]).addTo(this.map);
          this._threatMarkers.set(tid, { marker, el, data: t, baseLat: pos.lat, baseLon: pos.lon, baseTs: nowMs });
        }
      });

      // Remove inactive markers
      for (const [tid, rec] of this._threatMarkers.entries()) {
        if (!activeIds.has(tid)) {
          rec.marker.remove();
          this._threatMarkers.delete(tid);
        }
      }

      const upd = (name, features) => {
        const s = this.map.getSource(name);
        if (s) s.setData({ type: "FeatureCollection", features });
      };
      upd("trails", trailFeatures);
      upd("cones", coneFeatures);
      upd("forecasts", forecastFeatures);
      upd("uncertainty", uncFeatures);
      upd("intercepts", interceptFeatures);
    }

    _startDeadReckoningLoop() {
      if (this._animTimer) clearInterval(this._animTimer);
      // 1.5 Hz smooth dead-reckoning (paused if tab hidden or stale >30s)
      this._animTimer = setInterval(() => {
        if (document.hidden || this.isStale || !this.ready) return;
        const now = Date.now();
        for (const rec of this._threatMarkers.values()) {
          const traj = rec.data && rec.data.trajectory;
          if (!traj || !traj.enabled || !traj.predicted_pos || !traj.predicted_pos.flying) continue;
          const spd = Number(traj.speed_kmh);
          const crs = Number(traj.course_deg);
          if (!Number.isFinite(spd) || !Number.isFinite(crs) || spd <= 0) continue;
          const dtSec = Math.min(45, (now - rec.baseTs) / 1000.0);
          if (dtSec <= 0.2) continue;
          const movedKm = (spd * dtSec) / 3600.0;
          const [lon, lat] = destPoint(rec.baseLat, rec.baseLon, crs, movedKm);
          rec.marker.setLngLat([lon, lat]);
        }
      }, 667);
    }

    destroy() {
      if (this._animTimer) clearInterval(this._animTimer);
      this._animTimer = null;
      if (this.map) {
        try { this.map.remove(); } catch (_) {}
        this.map = null;
      }
    }
  }

  window.RadarMapEngine = RadarMapEngine;
})();
