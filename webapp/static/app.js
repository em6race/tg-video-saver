/* NEPTUN-style Telegram Mini App Controller (Mini Apps 2.0 + SSE ticket + 5 Tabs) */
(function () {
  "use strict";

  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;

  const state = {
    initData: tg ? tg.initData || "" : "",
    isAdmin: false,
    user: null,
    locations: [],
    maxLocations: 5,
    activeLocationId: null,
    preferences: {
      sound_enabled: true,
      quiet_start: "",
      quiet_end: "",
      quiet_bypass_red: true,
      putin_check_enabled: true,
      show_trajectories: true,
      show_radar_rings: true,
      show_tot_layer: true,
      map_source_mode: "dual",
    },
    oblasts: [],
    live: null,
    isPermanentUrl: false,
    disclaimer: "",
    activeTab: "map",
    radarSub: "nearby",
    historyDays: 7,
    messages: [],
    sse: null,
    sseRetryTimer: null,
    lastFreshTs: Date.now(),
    staleTimer: null,
    pickTargetDraft: null,
    mapEngine: null,
    toastTimer: null,
  };

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fmtDur(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    if (h > 0) return `${h}г ${m}хв`;
    return `${m} хв`;
  }

  function showToast(msg, ms = 2600) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.remove("hidden");
    if (state.toastTimer) clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.add("hidden"), ms);
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).then(() => true).catch(() => fallbackCopy(text));
    }
    return Promise.resolve(fallbackCopy(text));
  }

  function fallbackCopy(text) {
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      const ok = document.execCommand("copy");
      ta.remove();
      return ok;
    } catch (_) {
      return false;
    }
  }

  async function fetchJson(url, opts = {}) {
    const ctrl = new AbortController();
    const timer = setTimeout(() => ctrl.abort(), 12000);
    const headers = Object.assign({}, opts.headers || {});
    if (state.initData) headers["X-Telegram-Init-Data"] = state.initData;
    if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
    try {
      const resp = await fetch(url, Object.assign({}, opts, { headers, signal: ctrl.signal }));
      const data = await resp.json().catch(() => ({ ok: false, error: `HTTP ${resp.status}` }));
      if (!resp.ok) {
        const err = new Error(data.error || `HTTP ${resp.status}`);
        err.status = resp.status;
        throw err;
      }
      return data;
    } finally {
      clearTimeout(timer);
    }
  }

  // --- Telegram Mini Apps 2.0 Integration ---
  function applyInsetsAndViewport() {
    const root = document.documentElement;
    if (tg) {
      const sa = tg.safeAreaInset || { top: 0, bottom: 0 };
      const csa = tg.contentSafeAreaInset || { top: 0, bottom: 0 };
      const topPx = (Number(sa.top) || 0) + (Number(csa.top) || 0);
      const botPx = (Number(sa.bottom) || 0) + (Number(csa.bottom) || 0);
      root.style.setProperty("--safe-top", `${topPx}px`);
      root.style.setProperty("--safe-bottom", `${botPx}px`);
      const vh = Number(tg.viewportStableHeight) || window.innerHeight;
      if (vh > 100) root.style.setProperty("--app-h", `${vh}px`);
    } else {
      root.style.setProperty("--app-h", `${window.innerHeight}px`);
    }
    if (state.mapEngine) state.mapEngine.resize();
  }

  function initTelegram() {
    if (!tg) {
      applyInsetsAndViewport();
      return;
    }
    try { tg.ready(); } catch (_) {}
    try { tg.expand(); } catch (_) {}
    try { if (tg.setHeaderColor) tg.setHeaderColor("#0B0F17"); } catch (_) {}
    try { if (tg.setBackgroundColor) tg.setBackgroundColor("#0B0F17"); } catch (_) {}
    try { if (tg.setBottomBarColor) tg.setBottomBarColor("#0B0F17"); } catch (_) {}
    try { if (tg.disableVerticalSwipes) tg.disableVerticalSwipes(); } catch (_) {}

    try {
      if (tg.isVersionAtLeast && tg.isVersionAtLeast("8.0") && tg.requestFullscreen) {
        tg.requestFullscreen();
      }
    } catch (_) {}

    ["viewportChanged", "safeAreaChanged", "contentSafeAreaChanged", "fullscreenChanged"].forEach((ev) => {
      try { tg.onEvent(ev, applyInsetsAndViewport); } catch (_) {}
    });
    try { tg.onEvent("fullscreenFailed", () => applyInsetsAndViewport()); } catch (_) {}
    try { tg.onEvent("activated", () => { reconnectSse(); refreshLive(); }); } catch (_) {}
    try {
      if (tg.BackButton) {
        tg.BackButton.onClick(() => closeSheet());
      }
    } catch (_) {}

    window.addEventListener("resize", applyInsetsAndViewport);
    applyInsetsAndViewport();
  }

  // --- Bottom Sheet ---
  function openSheet(title, htmlContent, onMount) {
    document.getElementById("sheet-title").textContent = title;
    const body = document.getElementById("sheet-body");
    body.innerHTML = htmlContent;
    document.getElementById("sheet-backdrop").classList.remove("hidden");
    document.getElementById("sheet").classList.remove("hidden");
    document.body.classList.add("sheet-open");
    try { if (tg && tg.BackButton) tg.BackButton.show(); } catch (_) {}
    if (onMount) onMount(body);
  }

  function closeSheet() {
    document.getElementById("sheet-backdrop").classList.add("hidden");
    document.getElementById("sheet").classList.add("hidden");
    document.body.classList.remove("sheet-open");
    try { if (tg && tg.BackButton) tg.BackButton.hide(); } catch (_) {}
  }

  // --- Active Location Helpers ---
  function getActiveLocation() {
    if (!state.locations.length) return null;
    if (state.activeLocationId != null) {
      const f = state.locations.find((l) => Number(l.id) === Number(state.activeLocationId));
      if (f) return f;
    }
    return state.locations[0];
  }

  function showScreen(id) {
    ["screen-loading", "screen-invite", "screen-error"].forEach((s) => {
      document.getElementById(s).classList.toggle("hidden", s !== id);
    });
    const showMain = id === null;
    document.getElementById("workspace").classList.toggle("hidden", !showMain);
    document.getElementById("bottom-nav").classList.toggle("hidden", !showMain);
  }

  // --- Bootstrap ---
  async function bootstrap() {
    showScreen("screen-loading");
    try {
      const data = await fetchJson("/api/bootstrap");
      if (!data.allowed) {
        showScreen("screen-invite");
        return;
      }
      state.isAdmin = !!data.is_admin;
      state.user = data.user || null;
      state.locations = data.locations || [];
      state.maxLocations = data.max_locations || 5;
      state.preferences = Object.assign(state.preferences, data.preferences || {});
      state.oblasts = data.oblasts || [];
      state.live = data.live || null;
      state.isPermanentUrl = !!data.is_permanent_url;
      state.disclaimer = data.disclaimer || "";
      state.lastFreshTs = Date.now();
      if (state.locations.length) state.activeLocationId = state.locations[0].id;

      document.getElementById("nav-admin").classList.toggle("hidden", !state.isAdmin);
      document.getElementById("settings-disclaimer").textContent = state.disclaimer;
      const homeBtn = document.getElementById("btn-add-home");
      homeBtn.classList.toggle("hidden", !(state.isPermanentUrl && tg && tg.addToHomeScreen));

      showScreen(null);
      syncSettingsUI();
      renderHud();

      if (!state.mapEngine) {
        state.mapEngine = new window.RadarMapEngine("map-container", {
          onThreatClick: openThreatSheet,
          onMapPick: handleMapPicked,
        });
        state.mapEngine.init();
      }
      state.mapEngine.setLayerVisibility({
        trajectories: state.preferences.show_trajectories,
        rings: state.preferences.show_radar_rings,
        tot: state.preferences.show_tot_layer,
      });
      syncLayerButtons();
      state.mapEngine.updateLocations(state.locations, getActiveLocation());
      state.mapEngine.updateLive(state.live, getActiveLocation(), state.preferences.map_source_mode);

      renderRadar();
      startStaleMonitor();
      connectSse();
    } catch (err) {
      document.getElementById("error-message").textContent = err.message || "Помилка з'єднання з сервером";
      showScreen("screen-error");
    }
  }

  // --- SSE Realtime via single-use ticket ---
  async function connectSse() {
    disconnectSse();
    try {
      const tRes = await fetchJson("/api/stream-ticket", { method: "POST" });
      if (!tRes.ticket) return;
      const es = new EventSource(`/api/stream?ticket=${encodeURIComponent(tRes.ticket)}`);
      state.sse = es;

      es.addEventListener("live", (ev) => {
        try {
          const payload = JSON.parse(ev.data);
          state.live = payload;
          state.lastFreshTs = Date.now();
          updateStaleBanner();
          if (state.mapEngine) {
            state.mapEngine.setStale(false);
            state.mapEngine.updateLive(payload, getActiveLocation(), state.preferences.map_source_mode);
          }
          renderHud();
          if (state.activeTab === "radar" && state.radarSub !== "feed") renderRadar();
        } catch (_) {}
      });

      es.onerror = () => {
        disconnectSse();
        state.sseRetryTimer = setTimeout(() => {
          if (!document.hidden) connectSse();
        }, 4500);
      };
    } catch (_) {
      state.sseRetryTimer = setTimeout(() => {
        if (!document.hidden) connectSse();
      }, 6000);
    }
  }

  function disconnectSse() {
    if (state.sseRetryTimer) {
      clearTimeout(state.sseRetryTimer);
      state.sseRetryTimer = null;
    }
    if (state.sse) {
      try { state.sse.close(); } catch (_) {}
      state.sse = null;
    }
  }

  function reconnectSse() {
    connectSse();
  }

  async function refreshLive() {
    try {
      const loc = getActiveLocation();
      const qs = loc ? `?location_id=${encodeURIComponent(loc.id)}` : "";
      const res = await fetchJson(`/api/live${qs}`);
      state.live = res.live || state.live;
      state.locations = res.locations || state.locations;
      state.lastFreshTs = Date.now();
      updateStaleBanner();
      renderHud();
      if (state.mapEngine) {
        state.mapEngine.setStale(false);
        state.mapEngine.updateLocations(state.locations, getActiveLocation());
        state.mapEngine.updateLive(state.live, getActiveLocation(), state.preferences.map_source_mode);
      }
      if (state.activeTab === "radar") renderRadar();
    } catch (_) {}
  }

  function updateStaleBanner() {
    const stale = (Date.now() - state.lastFreshTs) > 30000;
    document.getElementById("stale-banner").classList.toggle("hidden", !stale);
    if (state.mapEngine) state.mapEngine.setStale(stale);
  }

  function startStaleMonitor() {
    if (state.staleTimer) clearInterval(state.staleTimer);
    state.staleTimer = setInterval(updateStaleBanner, 5000);
  }

  // --- HUD & Map Controls ---
  function renderHud() {
    const loc = getActiveLocation();
    const dot = document.getElementById("hud-status-dot");
    const nameEl = document.getElementById("hud-loc-name");
    const subEl = document.getElementById("hud-loc-sub");
    const cntEl = document.getElementById("hud-threat-count");
    const wsDot = document.getElementById("hud-ws-dot");
    const srcLbl = document.getElementById("hud-source-label");

    if (loc) {
      nameEl.textContent = `${loc.icon || "🏠"} ${loc.locality || loc.raion || loc.oblast}`;
      const st = loc.state || {};
      const lvl = st.active ? (st.level === "yellow" ? "yellow" : "red") : "green";
      dot.className = `status-dot ${lvl}`;
      if (st.active) {
        subEl.textContent = (st.reasons && st.reasons[0]) || (lvl === "red" ? "Повітряна тривога" : "Підвищена небезпека");
      } else {
        const nearbyN = (st.all_nearby_threats || []).length;
        subEl.textContent = nearbyN ? `Спокійно · цілей поруч: ${nearbyN}` : "Наразі спокійно";
      }
    } else {
      nameEl.textContent = "Оберіть локацію";
      subEl.textContent = "Натисніть для додавання";
      dot.className = "status-dot green";
    }

    const th = (state.live && state.live.threats) || [];
    cntEl.textContent = String(th.length);

    const health = (state.live && state.live.api_health) || {};
    wsDot.className = "tiny-dot " + (health.neptun_ws_status === "live" ? "" : health.neptun_ws_status === "rest_fallback" ? "warn" : "err");
    srcLbl.textContent = health.ua_stale ? "NEPTUN" : "NEPTUN · UA";
  }

  function syncLayerButtons() {
    document.getElementById("btn-toggle-traj").classList.toggle("active", !!state.preferences.show_trajectories);
    document.getElementById("btn-toggle-rings").classList.toggle("active", !!state.preferences.show_radar_rings);
    document.getElementById("btn-toggle-tot").classList.toggle("active", !!state.preferences.show_tot_layer);
  }

  function openThreatSheet(t) {
    const tr = t.trajectory || {};
    const dist = tr.distance_km != null ? `${tr.distance_km} км` : "—";
    const spd = tr.speed_kmh != null ? `${Math.round(tr.speed_kmh)} км/год` : "—";
    const crs = tr.course_deg != null ? `${Math.round(tr.course_deg)}°` : "—";
    const eta = tr.eta_range || (tr.eta_min ? `~${tr.eta_min} хв` : "—");
    const unc = t.uncertaintyKm != null ? `±${Math.round(Number(t.uncertaintyKm))} км` : "—";
    const srcText = tr.course_source === "velocity" ? "Швидкість/курс API" : tr.course_source === "trail" ? "Розраховано по треку" : tr.course_source === "presumptive" ? "Орієнтовний курс" : "—";
    const html = `
      <div class="kv-grid">
        <div class="kv-item"><div class="kv-k">Відстань</div><div class="kv-v">${esc(dist)}</div></div>
        <div class="kv-item"><div class="kv-k">ETA (до локації)</div><div class="kv-v">${esc(eta)}</div></div>
        <div class="kv-item"><div class="kv-k">Швидкість</div><div class="kv-v">${esc(spd)}</div></div>
        <div class="kv-item"><div class="kv-k">Курс / джерело</div><div class="kv-v">${esc(crs)} · ${esc(srcText)}</div></div>
        <div class="kv-item"><div class="kv-k">Похибка</div><div class="kv-v">${esc(unc)}</div></div>
        <div class="kv-item"><div class="kv-k">Підтверджень</div><div class="kv-v">${esc(t.sourceCount || t.count || 1)}</div></div>
      </div>
      <div class="card">${esc(t.explanationShort || t.title || "Повітряна ціль")}${t.locality ? ` — ${esc(t.locality)}` : ""}${t.region ? `, ${esc(t.region)}` : ""}</div>
    `;
    openSheet(t.title || t.type || "Повітряна ціль", html);
  }

  function openLegendSheet() {
    openSheet("Легенда карти", `
      <div class="legend-grid">
        <div class="legend-item"><span class="swatch" style="background:#be262d"></span>Червона тривога</div>
        <div class="legend-item"><span class="swatch" style="background:#d69816"></span>Жовта небезпека</div>
        <div class="legend-item"><span class="swatch" style="background:#f0820e"></span>БпЛА / Шахед</div>
        <div class="legend-item"><span class="swatch" style="background:#e2384f"></span>Крилата ракета</div>
        <div class="legend-item"><span class="swatch" style="background:#e11d74"></span>Балістика / Кинджал</div>
        <div class="legend-item"><span class="swatch" style="background:#a855f7"></span>Реактивний БпЛА</div>
        <div class="legend-item"><span class="swatch" style="background:#1f9bd8"></span>Розвід-БпЛА</div>
        <div class="legend-item"><span class="swatch" style="background:#d9531e"></span>КАБ / авіабомба</div>
      </div>
      <p class="gate-text">Суцільна лінія — фактичний слід руху. Пунктир і конус — приблизний прогноз траєкторії (+5/+10/+15 хв).</p>
    `);
  }

  function openLocationSwitcherSheet() {
    if (!state.locations.length) {
      openLocationEditorSheet(null);
      return;
    }
    const items = state.locations.map((l) => {
      const st = l.state || {};
      const activeCls = Number(l.id) === Number(state.activeLocationId) ? "btn-primary" : "btn-secondary";
      const badge = st.active ? (st.level === "yellow" ? "🟡" : "🔴") : "🟢";
      return `<button class="btn ${activeCls} btn-full" data-pick-loc="${esc(l.id)}" type="button">${badge} ${esc(l.icon || "🏠")} ${esc(l.label)} — ${esc(l.locality || l.oblast)}</button>`;
    }).join("");
    openSheet("Активна локація", items + `<button class="btn btn-ghost btn-full" id="sheet-add-loc-btn" type="button">+ Додати нову локацію</button>`, (body) => {
      body.querySelectorAll("[data-pick-loc]").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.activeLocationId = Number(btn.dataset.pickLoc);
          closeSheet();
          refreshLive();
          const loc = getActiveLocation();
          if (loc && loc.lat != null && loc.lon != null && state.mapEngine) {
            state.mapEngine.focusPoint(Number(loc.lat), Number(loc.lon), 7.8);
          }
        });
      });
      const addBtn = body.querySelector("#sheet-add-loc-btn");
      if (addBtn) addBtn.addEventListener("click", () => openLocationEditorSheet(null));
    });
  }

  // --- Location Editor Sheet (Search / GPS / Map Tap) ---
  function openLocationEditorSheet(existing) {
    const draft = existing ? Object.assign({}, existing) : {
      id: null, label: "Дім", icon: "🏠", oblast: state.oblasts[0] || "Київська область",
      raion: "", locality: "", lat: null, lon: null,
      uav_radius_km: 110, missile_radius_km: 180, notify_enabled: true, is_primary: !state.locations.length,
    };
    const obOpts = state.oblasts.map((o) => `<option value="${esc(o)}" ${o === draft.oblast ? "selected" : ""}>${esc(o)}</option>`).join("");
    const html = `
      <div class="row-2col">
        <label class="field"><span>Назва</span><input id="loc-label" class="input" value="${esc(draft.label)}" /></label>
        <label class="field"><span>Іконка</span><input id="loc-icon" class="input" value="${esc(draft.icon)}" maxlength="4" /></label>
      </div>
      <label class="field">
        <span>Пошук міста / села (NEPTUN)</span>
        <input id="loc-search" class="input" placeholder="Введіть місто, наприклад Ірпінь" value="${esc(draft.locality)}" />
      </label>
      <div id="loc-search-results" class="search-results hidden"></div>
      <div class="row-2col">
        <button id="loc-gps-btn" class="btn btn-secondary btn-sm" type="button">📍 Моя геопозиція</button>
        <button id="loc-map-pick-btn" class="btn btn-secondary btn-sm" type="button">🗺 Точка на карті</button>
      </div>
      <label class="field"><span>Область</span><select id="loc-oblast" class="input">${obOpts}</select></label>
      <label class="field"><span>Район</span><input id="loc-raion" class="input" value="${esc(draft.raion)}" /></label>
      <label class="field"><span>Радіус БпЛА: <strong id="loc-uav-val">${draft.uav_radius_km}</strong> км</span><input id="loc-uav" type="range" min="20" max="200" step="5" value="${draft.uav_radius_km}" /></label>
      <label class="field"><span>Радіус ракет: <strong id="loc-mis-val">${draft.missile_radius_km}</strong> км</span><input id="loc-mis" type="range" min="50" max="300" step="10" value="${draft.missile_radius_km}" /></label>
      <label class="switch-row"><span>Сповіщення в Telegram</span><input id="loc-notify" type="checkbox" ${draft.notify_enabled ? "checked" : ""} /></label>
      <button id="loc-save-btn" class="btn btn-primary btn-full" type="button">${draft.id ? "Зберегти зміни" : "Додати локацію"}</button>
    `;
    openSheet(draft.id ? "Редагувати локацію" : "Нова локація", html, (body) => {
      const searchEl = body.querySelector("#loc-search");
      const resEl = body.querySelector("#loc-search-results");
      const obEl = body.querySelector("#loc-oblast");
      const raEl = body.querySelector("#loc-raion");
      const uavEl = body.querySelector("#loc-uav");
      const misEl = body.querySelector("#loc-mis");
      uavEl.addEventListener("input", () => { body.querySelector("#loc-uav-val").textContent = uavEl.value; });
      misEl.addEventListener("input", () => { body.querySelector("#loc-mis-val").textContent = misEl.value; });

      let debTimer = null;
      searchEl.addEventListener("input", () => {
        if (debTimer) clearTimeout(debTimer);
        const q = searchEl.value.trim();
        if (q.length < 2) { resEl.classList.add("hidden"); return; }
        debTimer = setTimeout(async () => {
          try {
            const data = await fetchJson(`/api/settlements?q=${encodeURIComponent(q)}`);
            const hits = data.results || [];
            if (!hits.length) { resEl.classList.add("hidden"); return; }
            resEl.innerHTML = hits.map((h, i) => `<button type="button" class="search-hit" data-idx="${i}">${esc(h.locality)} — ${esc(h.raion || h.oblast)}</button>`).join("");
            resEl.classList.remove("hidden");
            resEl.querySelectorAll(".search-hit").forEach((b) => {
              b.addEventListener("click", () => {
                const h = hits[Number(b.dataset.idx)];
                draft.locality = h.locality;
                draft.oblast = state.oblasts.includes(h.oblast) ? h.oblast : obEl.value;
                draft.raion = h.raion || "";
                draft.lat = h.lat;
                draft.lon = h.lon;
                searchEl.value = h.locality;
                obEl.value = draft.oblast;
                raEl.value = draft.raion;
                resEl.classList.add("hidden");
              });
            });
          } catch (_) {}
        }, 280);
      });

      body.querySelector("#loc-gps-btn").addEventListener("click", () => {
        requestGpsLocation(async (lat, lon) => {
          try {
            const g = await fetchJson(`/api/geocode/reverse?lat=${lat}&lon=${lon}`);
            const info = g.geo || {};
            draft.lat = lat;
            draft.lon = lon;
            if (info.locality) { draft.locality = info.locality; searchEl.value = info.locality; }
            if (info.raion) { draft.raion = info.raion; raEl.value = info.raion; }
            if (info.oblast && state.oblasts.includes(info.oblast)) { draft.oblast = info.oblast; obEl.value = info.oblast; }
            showToast("Геопозицію визначено");
          } catch (e) {
            showToast("Не вдалося визначити адресу");
          }
        });
      });

      body.querySelector("#loc-map-pick-btn").addEventListener("click", () => {
        state.pickTargetDraft = Object.assign(draft, {
          label: body.querySelector("#loc-label").value.trim() || "Дім",
          icon: body.querySelector("#loc-icon").value.trim() || "🏠",
          oblast: obEl.value,
          raion: raEl.value.trim(),
          locality: searchEl.value.trim(),
          uav_radius_km: Number(uavEl.value),
          missile_radius_km: Number(misEl.value),
          notify_enabled: body.querySelector("#loc-notify").checked,
        });
        closeSheet();
        switchTab("map");
        document.getElementById("pick-mode-banner").classList.remove("hidden");
        if (state.mapEngine) state.mapEngine.setPickMode(true);
      });

      body.querySelector("#loc-save-btn").addEventListener("click", async () => {
        const payload = {
          label: body.querySelector("#loc-label").value.trim() || "Дім",
          icon: body.querySelector("#loc-icon").value.trim() || "🏠",
          oblast: obEl.value,
          raion: raEl.value.trim(),
          locality: searchEl.value.trim(),
          lat: draft.lat,
          lon: draft.lon,
          uav_radius_km: Number(uavEl.value),
          missile_radius_km: Number(misEl.value),
          notify_enabled: body.querySelector("#loc-notify").checked,
        };
        try {
          const url = draft.id ? `/api/locations/${draft.id}` : "/api/locations";
          const method = draft.id ? "PUT" : "POST";
          const res = await fetchJson(url, { method, body: JSON.stringify(payload) });
          state.locations = res.locations || state.locations;
          if (!state.activeLocationId && state.locations.length) state.activeLocationId = state.locations[0].id;
          closeSheet();
          renderLocationsList();
          refreshLive();
          showToast("Локацію збережено");
        } catch (err) {
          showToast(err.message || "Помилка збереження");
        }
      });
    });
  }

  function requestGpsLocation(onCoords) {
    if (tg && tg.LocationManager && tg.LocationManager.init) {
      try {
        tg.LocationManager.init(() => {
          tg.LocationManager.getLocation((loc) => {
            if (loc && Number.isFinite(loc.latitude) && Number.isFinite(loc.longitude)) {
              onCoords(loc.latitude, loc.longitude);
            } else {
              fallbackBrowserGeo(onCoords);
            }
          });
        });
        return;
      } catch (_) {}
    }
    fallbackBrowserGeo(onCoords);
  }

  function fallbackBrowserGeo(onCoords) {
    if (!navigator.geolocation) {
      showToast("Геолокація недоступна");
      return;
    }
    navigator.geolocation.getCurrentPosition(
      (pos) => onCoords(pos.coords.latitude, pos.coords.longitude),
      () => showToast("Не вдалося отримати GPS — оберіть точку на карті"),
      { timeout: 10000 }
    );
  }

  async function handleMapPicked(lat, lon) {
    document.getElementById("pick-mode-banner").classList.add("hidden");
    if (state.mapEngine) state.mapEngine.setPickMode(false);
    const draft = state.pickTargetDraft || { label: "Дім", icon: "🏠", uav_radius_km: 110, missile_radius_km: 180, notify_enabled: true };
    state.pickTargetDraft = null;
    try {
      const g = await fetchJson(`/api/geocode/reverse?lat=${lat}&lon=${lon}`);
      const info = g.geo || {};
      draft.lat = lat;
      draft.lon = lon;
      if (info.locality) draft.locality = info.locality;
      if (info.raion) draft.raion = info.raion;
      if (info.oblast && state.oblasts.includes(info.oblast)) draft.oblast = info.oblast;
    } catch (_) {
      draft.lat = lat;
      draft.lon = lon;
    }
    openLocationEditorSheet(draft);
  }

  // --- Tab 2: Radar & Feed ---
  async function renderRadar() {
    const container = document.getElementById("radar-content");
    const loc = getActiveLocation();
    if (state.radarSub === "feed") {
      container.innerHTML = `<div class="empty-state">Завантаження стрічки…</div>`;
      try {
        const res = await fetchJson("/api/messages");
        state.messages = res.messages || [];
      } catch (_) {}
      if (!state.messages.length) {
        container.innerHTML = `<div class="empty-state">Повідомлень поки немає</div>`;
        return;
      }
      container.innerHTML = state.messages.slice(0, 60).map((m) => `
        <div class="card threat-card">
          <div class="threat-card-meta">
            <span class="tag">${esc(m.channel || m.source || "OSINT")}</span>
            <span>${esc((m.timestamp || m.time || "").replace("T", " ").slice(0, 16))}</span>
          </div>
          <div class="feed-text">${esc(m.text || m.message || "")}</div>
        </div>
      `).join("");
      return;
    }

    let list = [];
    if (state.radarSub === "nearby") {
      const st = (loc && loc.state) || {};
      list = st.all_nearby_threats || st.nearby_threats || [];
    } else {
      list = (state.live && state.live.threats) || [];
    }

    if (!list.length) {
      container.innerHTML = `<div class="empty-state">${state.radarSub === "nearby" ? "Прямих загроз поруч немає 🟢" : "Активних повітряних цілей не зафіксовано"}</div>`;
      return;
    }

    container.innerHTML = list.map((t) => {
      const isLiveObj = !!t.trajectory;
      const dist = isLiveObj ? t.trajectory.distance_km : t.distance_km;
      const eta = isLiveObj ? t.trajectory.eta_range : t.eta_range;
      const towards = isLiveObj ? t.trajectory.is_towards_user : t.is_towards_user;
      const title = t.title || t.explanationShort || t.type || "Повітряна ціль";
      const lat = isLiveObj ? (t.trajectory.predicted_pos ? t.trajectory.predicted_pos.lat : t.lat) : t.lat;
      const lon = isLiveObj ? (t.trajectory.predicted_pos ? t.trajectory.predicted_pos.lon : t.lon) : t.lon;
      const canJump = Number.isFinite(Number(lat)) && Number.isFinite(Number(lon)) && !t.areaOnly;
      return `
        <div class="card threat-card ${towards ? "urgent" : ""}">
          <div class="threat-card-top">
            <div class="threat-card-title">${esc(title)}</div>
            ${canJump ? `<button class="btn btn-ghost btn-sm" data-jump-lat="${lat}" data-jump-lon="${lon}" type="button">На карті →</button>` : ""}
          </div>
          <div class="threat-card-meta">
            ${dist != null ? `<span class="tag">${esc(dist)} км</span>` : ""}
            ${eta ? `<span class="tag red">⏱ ${esc(eta)}</span>` : ""}
            ${towards ? `<span class="tag red">Курс на вас</span>` : ""}
            ${t.region ? `<span class="tag">${esc(t.region)}</span>` : ""}
            ${(Number(t.count) || 1) > 1 ? `<span class="tag uav">×${esc(t.count)}</span>` : ""}
          </div>
        </div>
      `;
    }).join("");

    container.querySelectorAll("[data-jump-lat]").forEach((btn) => {
      btn.addEventListener("click", () => {
        switchTab("map");
        if (state.mapEngine) state.mapEngine.focusPoint(Number(btn.dataset.jumpLat), Number(btn.dataset.jumpLon), 8.2);
      });
    });
  }

  // --- Tab 3: History ---
  async function loadHistory() {
    const loc = getActiveLocation();
    const qs = `?days=${state.historyDays}${loc ? `&location_id=${loc.id}` : ""}`;
    try {
      const data = await fetchJson(`/api/history${qs}`);
      const s = data.stats || {};
      document.getElementById("history-kpi").innerHTML = `
        <div class="kpi-box"><div class="kpi-val">${esc(s.total_count || 0)}</div><div class="kpi-lbl">Тривог за ${state.historyDays}д</div></div>
        <div class="kpi-box"><div class="kpi-val">${esc(fmtDur(s.total_seconds))}</div><div class="kpi-lbl">Сумарний час</div></div>
        <div class="kpi-box"><div class="kpi-val">${esc(fmtDur(s.avg_seconds))}</div><div class="kpi-lbl">Середня тривалість</div></div>
        <div class="kpi-box"><div class="kpi-val">${esc(fmtDur(s.max_seconds))}</div><div class="kpi-lbl">Найдовша</div></div>
      `;
      renderHistoryChart(data.chart || []);
      const recs = data.records || [];
      const listEl = document.getElementById("history-list");
      if (!recs.length) {
        listEl.innerHTML = `<div class="empty-state">Записів історії за цей період поки немає.</div>`;
      } else {
        listEl.innerHTML = recs.map((r) => `
          <div class="card threat-card">
            <div class="threat-card-top">
              <div class="threat-card-title">${esc(r.alert_type || "AIR")} · ${esc(r.locality || r.raion || r.oblast)}</div>
              <span class="tag ${r.max_level === "yellow" ? "yellow" : "red"}">${esc(fmtDur(r.duration_seconds))}</span>
            </div>
            <div class="threat-card-meta">
              <span>${esc(r.started_at)} → ${esc(r.ended_at)}</span>
              ${r.reasons ? `<span>${esc(r.reasons)}</span>` : ""}
            </div>
          </div>
        `).join("");
      }
    } catch (err) {
      document.getElementById("history-list").innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
    }
  }

  function renderHistoryChart(buckets) {
    const el = document.getElementById("history-chart");
    if (!buckets.length) { el.innerHTML = ""; return; }
    const W = 320, H = 140, padB = 22, padT = 10;
    const maxVal = Math.max(1, ...buckets.map((b) => Number(b.count) || 0));
    const bw = Math.max(4, (W - 12) / buckets.length - 3);
    const step = (W - 12) / buckets.length;
    const labelEvery = buckets.length > 10 ? 5 : 1;
    const bars = buckets.map((b, i) => {
      const cnt = Number(b.count) || 0;
      const bh = Math.max(2, (cnt / maxVal) * (H - padB - padT));
      const x = 6 + i * step;
      const y = H - padB - bh;
      const fill = cnt > 0 ? "#e2384f" : "#1e293b";
      const lbl = (i % labelEvery === 0 || i === buckets.length - 1)
        ? `<text x="${x + bw / 2}" y="${H - 5}" text-anchor="middle" fill="#8b9bb4" font-size="9">${esc(b.label)}</text>`
        : "";
      return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${bh.toFixed(1)}" rx="3" fill="${fill}"></rect>${lbl}`;
    }).join("");
    el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" width="100%" height="100%" preserveAspectRatio="none">${bars}</svg>`;
  }

  // --- Tab 4: Settings ---
  function renderLocationsList() {
    const el = document.getElementById("locations-list");
    if (!state.locations.length) {
      el.innerHTML = `<div class="card empty-state">Додайте першу локацію (до ${state.maxLocations} адрес).</div>`;
      return;
    }
    el.innerHTML = state.locations.map((l) => `
      <div class="card loc-row">
        <div class="loc-row-top">
          <div>
            <strong>${esc(l.icon || "🏠")} ${esc(l.label)}</strong>
            ${l.is_primary ? `<span class="tag green">Основна</span>` : ""}
            <div class="panel-meta">${esc([l.locality, l.raion, l.oblast].filter(Boolean).join(", "))}</div>
            <div class="panel-meta">БпЛА: ${esc(l.uav_radius_km)} км · Ракети: ${esc(l.missile_radius_km)} км · ${l.notify_enabled ? "🔔" : "🔕"}</div>
          </div>
        </div>
        <div class="loc-actions">
          ${!l.is_primary ? `<button class="btn btn-secondary btn-sm" data-prim="${l.id}" type="button">Зробити основною</button>` : ""}
          <button class="btn btn-secondary btn-sm" data-edit="${l.id}" type="button">Змінити</button>
          <button class="btn btn-danger btn-sm" data-del="${l.id}" type="button">Видалити</button>
        </div>
      </div>
    `).join("");

    el.querySelectorAll("[data-prim]").forEach((b) => {
      b.addEventListener("click", async () => {
        const res = await fetchJson(`/api/locations/${b.dataset.prim}/primary`, { method: "POST" });
        state.locations = res.locations || [];
        renderLocationsList();
        refreshLive();
      });
    });
    el.querySelectorAll("[data-edit]").forEach((b) => {
      b.addEventListener("click", () => {
        const loc = state.locations.find((x) => Number(x.id) === Number(b.dataset.edit));
        if (loc) openLocationEditorSheet(loc);
      });
    });
    el.querySelectorAll("[data-del]").forEach((b) => {
      b.addEventListener("click", async () => {
        const res = await fetchJson(`/api/locations/${b.dataset.del}`, { method: "DELETE" });
        state.locations = res.locations || [];
        if (Number(state.activeLocationId) === Number(b.dataset.del)) {
          state.activeLocationId = state.locations.length ? state.locations[0].id : null;
        }
        renderLocationsList();
        refreshLive();
        showToast("Локацію видалено");
      });
    });
  }

  function syncSettingsUI() {
    const p = state.preferences;
    document.getElementById("set-sound").checked = !!p.sound_enabled;
    document.getElementById("set-quiet-start").value = p.quiet_start || "";
    document.getElementById("set-quiet-end").value = p.quiet_end || "";
    document.getElementById("set-quiet-bypass").checked = !!p.quiet_bypass_red;
    document.getElementById("set-show-traj").checked = !!p.show_trajectories;
    document.getElementById("set-show-rings").checked = !!p.show_radar_rings;
    document.getElementById("set-show-tot").checked = !!p.show_tot_layer;
    document.getElementById("set-putin").checked = !!p.putin_check_enabled;
    document.getElementById("set-source-mode").value = p.map_source_mode || "dual";
    renderLocationsList();
  }

  async function saveSettings(overrides) {
    const payload = overrides || {
      sound_enabled: document.getElementById("set-sound").checked,
      quiet_start: document.getElementById("set-quiet-start").value,
      quiet_end: document.getElementById("set-quiet-end").value,
      quiet_bypass_red: document.getElementById("set-quiet-bypass").checked,
      show_trajectories: document.getElementById("set-show-traj").checked,
      show_radar_rings: document.getElementById("set-show-rings").checked,
      show_tot_layer: document.getElementById("set-show-tot").checked,
      putin_check_enabled: document.getElementById("set-putin").checked,
      map_source_mode: document.getElementById("set-source-mode").value,
    };
    const res = await fetchJson("/api/settings", { method: "POST", body: JSON.stringify(payload) });
    state.preferences = Object.assign(state.preferences, res.preferences || payload);
    syncLayerButtons();
    if (state.mapEngine) {
      state.mapEngine.setLayerVisibility({
        trajectories: state.preferences.show_trajectories,
        rings: state.preferences.show_radar_rings,
        tot: state.preferences.show_tot_layer,
      });
      state.mapEngine.updateLive(state.live, getActiveLocation(), state.preferences.map_source_mode);
    }
    showToast("Налаштування збережено");
  }

  // --- Tab 5: Admin ---
  async function loadAdmin() {
    if (!state.isAdmin) return;
    try {
      const d = await fetchJson("/api/admin/overview");
      const h = d.health || {};
      document.getElementById("admin-telemetry").innerHTML = `
        <div class="card-head">Телеметрія API</div>
        <div class="kv-grid">
          <div class="kv-item"><div class="kv-k">NEPTUN WS</div><div class="kv-v">${esc(h.neptun_ws_status)} (#${esc(h.neptun_seq)})</div></div>
          <div class="kv-item"><div class="kv-k">UA API v3</div><div class="kv-v">${esc(h.ua_status)} ${h.ua_stale ? "(stale)" : ""}</div></div>
          <div class="kv-item"><div class="kv-k">Цілей / SSE</div><div class="kv-v">${esc(h.neptun_threats_count)} / ${esc(h.active_sse_clients)}</div></div>
          <div class="kv-item"><div class="kv-k">Auto-Heal</div><div class="kv-v">${d.auto_heal_enabled ? "ON" : "OFF"} (push: ${d.auto_heal_push_enabled ? "ON" : "OFF"})</div></div>
        </div>
      `;

      const invEl = document.getElementById("admin-invites-list");
      invEl.innerHTML = (d.invites || []).length ? d.invites.map((i) => `
        <div class="admin-row">
          <div><code>${esc(i.code)}</code> · ${esc(i.used_count)}/${i.max_uses <= 0 ? "∞" : esc(i.max_uses)}</div>
          <button class="btn btn-danger btn-sm" data-rev-inv="${esc(i.code)}" type="button">Відкликати</button>
        </div>
      `).join("") : `<div class="panel-meta">Немає активних інвайтів</div>`;
      invEl.querySelectorAll("[data-rev-inv]").forEach((b) => {
        b.addEventListener("click", async () => {
          await fetchJson(`/api/admin/invites/${encodeURIComponent(b.dataset.revInv)}`, { method: "DELETE" });
          loadAdmin();
        });
      });

      const usrEl = document.getElementById("admin-users-list");
      usrEl.innerHTML = (d.users || []).length ? d.users.map((u) => `
        <div class="admin-row">
          <div><strong>${esc(u.username ? "@" + u.username : u.user_id)}</strong><div class="panel-meta">${esc(u.locality || u.oblast || "без локації")}</div></div>
          <button class="btn btn-danger btn-sm" data-rm-usr="${esc(u.user_id)}" type="button">Видалити</button>
        </div>
      `).join("") : `<div class="panel-meta">Порожньо</div>`;
      usrEl.querySelectorAll("[data-rm-usr]").forEach((b) => {
        b.addEventListener("click", async () => {
          try {
            await fetchJson(`/api/admin/users/${encodeURIComponent(b.dataset.rmUsr)}`, { method: "DELETE" });
            loadAdmin();
          } catch (e) { showToast(e.message); }
        });
      });

      const bugEl = document.getElementById("admin-bugs-list");
      bugEl.innerHTML = (d.bugs || []).length ? d.bugs.map((bg) => `
        <div class="admin-row" style="flex-direction:column;align-items:stretch;">
          <div><strong>${esc(bg.error_type)}</strong> · <code>${esc((bg.location && bg.location.file) || "?")}:${esc((bg.location && bg.location.line) || 0)}</code> (×${esc(bg.occurrences)})</div>
          <div class="panel-meta">${esc(bg.error_message)}</div>
          <div class="loc-actions" style="margin-top:4px;">
            <button class="btn btn-secondary btn-sm" data-res-bug="${esc(bg.id)}" type="button">Вирішено</button>
            <button class="btn btn-primary btn-sm" data-heal-bug="${esc(bg.id)}" type="button">Auto-Heal</button>
          </div>
        </div>
      `).join("") : `<div class="panel-meta">Невирішених багів немає ✅</div>`;
      bugEl.querySelectorAll("[data-res-bug]").forEach((b) => {
        b.addEventListener("click", async () => {
          await fetchJson("/api/admin/heal", { method: "POST", body: JSON.stringify({ action: "resolve", error_id: b.dataset.resBug }) });
          loadAdmin();
        });
      });
      bugEl.querySelectorAll("[data-heal-bug]").forEach((b) => {
        b.addEventListener("click", async () => {
          try {
            await fetchJson("/api/admin/heal", { method: "POST", body: JSON.stringify({ action: "heal", error_id: b.dataset.healBug }) });
            showToast("Auto-Heal запущено");
          } catch (e) { showToast(e.message); }
        });
      });
    } catch (e) {
      showToast(e.message || "Помилка адмін-панелі");
    }
  }

  // --- Navigation ---
  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".tab-view").forEach((s) => s.classList.toggle("active", s.id === `tab-${tab}`));
    document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    if (tab === "map" && state.mapEngine) setTimeout(() => state.mapEngine.resize(), 40);
    if (tab === "radar") renderRadar();
    if (tab === "history") loadHistory();
    if (tab === "settings") syncSettingsUI();
    if (tab === "admin") loadAdmin();
  }

  // --- Bind UI Events ---
  function bindEvents() {
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });
    document.getElementById("sheet-backdrop").addEventListener("click", closeSheet);
    document.getElementById("sheet-close-btn").addEventListener("click", closeSheet);
    document.getElementById("hud-loc-btn").addEventListener("click", openLocationSwitcherSheet);
    document.getElementById("retry-bootstrap-btn").addEventListener("click", bootstrap);

    document.getElementById("invite-submit-btn").addEventListener("click", async () => {
      const code = document.getElementById("invite-code-input").value.trim();
      const errEl = document.getElementById("invite-error");
      errEl.classList.add("hidden");
      try {
        await fetchJson("/api/invite/redeem", { method: "POST", body: JSON.stringify({ code }) });
        bootstrap();
      } catch (e) {
        errEl.textContent = e.message || "Невірний код";
        errEl.classList.remove("hidden");
      }
    });

    document.getElementById("cancel-pick-btn").addEventListener("click", () => {
      document.getElementById("pick-mode-banner").classList.add("hidden");
      if (state.mapEngine) state.mapEngine.setPickMode(false);
      state.pickTargetDraft = null;
    });

    document.getElementById("btn-center-loc").addEventListener("click", () => {
      const loc = getActiveLocation();
      if (loc && loc.lat != null && loc.lon != null && state.mapEngine) {
        state.mapEngine.focusPoint(Number(loc.lat), Number(loc.lon), 8.0);
      } else {
        openLocationEditorSheet(null);
      }
    });
    document.getElementById("btn-fit-ua").addEventListener("click", () => state.mapEngine && state.mapEngine.fitUkraine());
    document.getElementById("btn-toggle-traj").addEventListener("click", () => saveSettings({ show_trajectories: !state.preferences.show_trajectories }));
    document.getElementById("btn-toggle-rings").addEventListener("click", () => saveSettings({ show_radar_rings: !state.preferences.show_radar_rings }));
    document.getElementById("btn-toggle-tot").addEventListener("click", () => saveSettings({ show_tot_layer: !state.preferences.show_tot_layer }));
    document.getElementById("btn-toggle-legend").addEventListener("click", openLegendSheet);

    document.querySelectorAll("#radar-subtabs .seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.radarSub = b.dataset.sub;
        document.querySelectorAll("#radar-subtabs .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
        renderRadar();
      });
    });

    document.querySelectorAll("#history-days .seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.historyDays = Number(b.dataset.days) === 30 ? 30 : 7;
        document.querySelectorAll("#history-days .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
        loadHistory();
      });
    });

    document.getElementById("btn-add-location").addEventListener("click", () => openLocationEditorSheet(null));
    document.getElementById("btn-save-settings").addEventListener("click", () => saveSettings());
    document.getElementById("btn-send-map").addEventListener("click", async () => {
      try {
        await fetchJson("/api/send-map-to-chat", { method: "POST" });
        showToast("HD-карту надіслано в чат");
      } catch (e) { showToast(e.message || "Помилка надсилання"); }
    });
    document.getElementById("btn-add-home").addEventListener("click", () => {
      try { if (tg && tg.addToHomeScreen) tg.addToHomeScreen(); } catch (_) {}
    });

    document.getElementById("btn-refresh-admin").addEventListener("click", loadAdmin);
    document.getElementById("btn-adm-create-inv").addEventListener("click", async () => {
      try {
        const res = await fetchJson("/api/admin/invites", {
          method: "POST",
          body: JSON.stringify({
            max_uses: Number(document.getElementById("adm-inv-uses").value),
            duration_minutes: Number(document.getElementById("adm-inv-dur").value),
          }),
        });
        const box = document.getElementById("adm-inv-result");
        box.textContent = res.url || res.code;
        box.classList.remove("hidden");
        const copied = await copyText(res.url || res.code);
        showToast(copied ? "Інвайт скопійовано" : "Інвайт створено");
        loadAdmin();
      } catch (e) { showToast(e.message); }
    });

    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) {
        reconnectSse();
        refreshLive();
      }
    });
    window.addEventListener("online", () => {
      reconnectSse();
      refreshLive();
    });
  }

  initTelegram();
  bindEvents();
  bootstrap();
})();
