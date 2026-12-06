const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
}[c]));

const ROLE = document.body.dataset.role || "";
const CAN_ACK = ROLE === "Admin" || ROLE === "Doctor";
const CAN_EDIT_PATIENT = ROLE === "Admin" || ROLE === "Doctor" || ROLE === "Nurse";
let csrfToken = document.querySelector('meta[name="csrf-token"]')?.content || "";

let view = "dashboard";
let liveEnabled = true;
let dashFilter = "all";
let patientStatusFilter = "all";
let alertFilter = "all";
let pollingBusy = false;
let lastKnownAlertId = null;
let sseSource = null;
let selectedHistoryPid = "";

const trendCharts = {};
const ecgMonitors = {};
const cardChartMode = {};
const latestByPid = {};
let modalCharts = [];
let cachedAlerts = [];
let cachedLogs = [];
let cachedPatients = [];
let cachedUsers = [];
let cachedShifts = [];

async function api(url, opts = {}) {
  const method = (opts.method || "GET").toUpperCase();
  const headers = new Headers(opts.headers || {});
  if (method !== "GET" && method !== "HEAD" && csrfToken) {
    headers.set("X-CSRF-Token", csrfToken);
  }
  const res = await fetch(url, { ...opts, headers });
  if (res.status === 401) {
    location = "/login";
    throw new Error("Unauthorized");
  }
  const data = await res.json();
  if (res.status === 403 && !opts._retried && data?.error?.toLowerCase().includes("csrf")) {
    const cr = await fetch("/api/csrf");
    if (cr.ok) {
      const cd = await cr.json();
      csrfToken = cd.csrf_token || csrfToken;
      return api(url, { ...opts, _retried: true });
    }
  }
  if (!res.ok && data && data.error) {
    throw new Error(data.error);
  }
  return data;
}

function toast(title, msg, kind = "info", actionBtn = null) {
  const stack = $("#toasts");
  const el = document.createElement("div");
  el.className = `toast-item ${kind}`;
  el.innerHTML = `<div class="toast-top"><span>${esc(title)}</span><button type="button" class="btn-ghost py-0 px-2" aria-label="Dismiss">&times;</button></div>
    <div class="toast-msg">${esc(msg)}</div>`;
  el.querySelector("button").onclick = () => el.remove();
  if (actionBtn) {
    const act = document.createElement("div");
    act.appendChild(actionBtn);
    el.appendChild(act);
  }
  stack.appendChild(el);
  setTimeout(() => el.remove(), 6500);
}

function destroyModalCharts() {
  modalCharts.forEach((c) => c.destroy());
  modalCharts = [];
}

function openModal(title, html) {
  destroyModalCharts();
  $("#modal-title").textContent = title;
  $("#modal-body").innerHTML = html;
  $("#modal").hidden = false;
}

function closeModal() {
  $("#modal").hidden = true;
  destroyModalCharts();
}

$("#modal-close").onclick = closeModal;
$("#modal").onclick = (e) => { if (e.target === $("#modal")) closeModal(); };
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("#modal").hidden) closeModal(); });

const subtitles = {
  dashboard: "Live patient vitals, NEWS2 risk, and ECG monitoring",
  patients: "Admit, update, discharge, and export patient records",
  history: "Longitudinal medical history, diagnoses, medications, and vitals",
  shifts: "Doctor & nurse shift assignments by patient",
  alerts: "Sustained threshold breaches and fall events",
  logs: "Sign-ins, clinical notes, exports, and record access events",
  users: "Pending Doctor/Nurse account approvals and staff assignments"
};

function switchView(nextView) {
  view = nextView;
  document.querySelectorAll(".view").forEach((v) => { v.hidden = v.id !== "v-" + view; });
  document.querySelectorAll("[data-v]").forEach((x) => x.classList.toggle("on", x.dataset.v === view));
  const navLink = document.querySelector(`[data-v="${view}"]`);
  $("#title").textContent = navLink?.querySelector("span")?.textContent || view;
  $("#subtitle").textContent = subtitles[view] || "";
  refresh();
}

document.querySelectorAll("[data-v]").forEach((a) => {
  a.onclick = (e) => {
    e.preventDefault();
    switchView(a.dataset.v);
  };
});

$("#toggle-live").onclick = () => {
  liveEnabled = !liveEnabled;
  $("#toggle-live").classList.toggle("on", liveEnabled);
  $("#live-label").textContent = liveEnabled ? "Live stream" : "Paused";
  if (liveEnabled) startStream();
  else stopStream();
};
$("#btn-refresh").onclick = () => refresh();

// ---------- MULTI-SELECT PICKERS FOR REGISTERED PATIENTS & STAFF ----------
function renderPatientPicker(container, selectedIds = []) {
  if (!container) return;
  const sel = new Set(selectedIds);
  if (!cachedPatients.length) {
    container.innerHTML = `<span class="muted small">No registered patients</span>`;
    return;
  }
  container.innerHTML = cachedPatients.map((p) => `
    <label class="pick-opt">
      <input type="checkbox" value="${esc(p.id)}" ${sel.has(p.id) ? "checked" : ""}>
      <span>${esc(p.id)} &middot; ${esc(p.name)}</span>
    </label>
  `).join("");
}

function getCheckedValues(container) {
  if (!container) return [];
  return Array.from(container.querySelectorAll('input[type="checkbox"]:checked')).map((el) => el.value);
}

function renderStaffPicker(container, staffList = null, selectedUsernames = []) {
  if (!container) return;
  const sel = new Set(selectedUsernames);
  const src = staffList || cachedUsers.filter((u) => u.active && (u.role === "Doctor" || u.role === "Nurse"));
  if (!src.length) {
    container.innerHTML = `<span class="muted small">No active doctors/nurses</span>`;
    return;
  }
  container.innerHTML = src.map((u) => `
    <label class="pick-opt">
      <input type="checkbox" value="${esc(u.username)}" ${sel.has(u.username) ? "checked" : ""}>
      <span>${esc(u.full_name)} (${esc(u.role)})</span>
    </label>
  `).join("");
}

async function openAssignStaffModal(pid, name, onDone) {
  try {
    const [activeStaff, currentAssigned] = await Promise.all([
      api("/api/staff/active"),
      api(`/api/patients/${encodeURIComponent(pid)}/staff`)
    ]);
    const currentSet = currentAssigned.map((u) => u.username);
    openModal(`Assign Doctors & Nurses — ${pid} (${name})`, `
      <form id="assign-staff-form" class="d-flex flex-column gap-3">
        <div class="muted small">Select all active doctors and nurses who should manage ${esc(pid)}.</div>
        <div id="modal-staff-picker" class="multi-picker" style="max-height:220px;"></div>
        <div class="d-flex justify-content-end gap-2">
          <button type="button" class="btn-ghost" id="btn-cancel-assign-staff">Cancel</button>
          <button type="submit" class="btn-primary-sm">Save assignments</button>
        </div>
      </form>
    `);
    renderStaffPicker($("#modal-staff-picker"), activeStaff, currentSet);
    $("#btn-cancel-assign-staff").onclick = closeModal;
    $("#assign-staff-form").onsubmit = async (e) => {
      e.preventDefault();
      const staff = getCheckedValues($("#modal-staff-picker"));
      try {
        await api(`/api/patients/${encodeURIComponent(pid)}/staff`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ staff })
        });
        toast("Assignments saved", `Updated doctors & nurses for ${pid}`, "success");
        closeModal();
        if (onDone) await onDone();
        await refresh();
      } catch (err) { toast("Error", err.message, "alert"); }
    };
  } catch (e) { toast("Error", e.message, "alert"); }
}

async function checkPendingRegistrations() {
  if (ROLE !== "Admin") return;
  try {
    const list = await api("/api/registrations");
    const pendingCount = list.filter((r) => r.status === "pending").length;
    const badge = $("#nav-staff-badge");
    if (badge) {
      badge.textContent = pendingCount;
      badge.hidden = pendingCount === 0;
    }
  } catch { /* ignore */ }
}

async function checkAlertNotifications() {
  try {
    const list = await api("/api/alerts");
    const openCount = list.filter((a) => !a.acknowledged).length;
    const badge = $("#nav-alert-badge");
    badge.textContent = openCount;
    badge.hidden = openCount === 0;

    if (list.length > 0) {
      const newest = list[0];
      if (lastKnownAlertId !== null && newest.id > lastKnownAlertId && !newest.acknowledged) {
        let btn = null;
        if (CAN_ACK) {
          btn = document.createElement("button");
          btn.className = "sm success";
          btn.textContent = "Acknowledge";
          btn.onclick = async () => {
            await ackAlert(newest.id);
            btn.closest(".toast-item")?.remove();
          };
        }
        toast(`${newest.patient_id} alert`, newest.message, "alert", btn);
      }
      lastKnownAlertId = Math.max(lastKnownAlertId ?? 0, newest.id);
    } else if (lastKnownAlertId === null) {
      lastKnownAlertId = 0;
    }
  } catch { /* ignore */ }
}

// ---------- BEDSIDE ECG MONITOR CANVAS ----------
function pqrstMv(phase) {
  let v = (Math.random() - 0.5) * 0.022;
  v += 0.14 * Math.exp(-Math.pow((phase - 0.16) / 0.035, 2));
  v -= 0.16 * Math.exp(-Math.pow((phase - 0.32) / 0.014, 2));
  v += 1.15 * Math.exp(-Math.pow((phase - 0.36) / 0.015, 2));
  v -= 0.28 * Math.exp(-Math.pow((phase - 0.40) / 0.015, 2));
  v += 0.28 * Math.exp(-Math.pow((phase - 0.60) / 0.055, 2));
  return v;
}

function drawEcgGrid(ctx, w, h) {
  ctx.fillStyle = "#060b0e";
  ctx.fillRect(0, 0, w, h);

  ctx.strokeStyle = "rgba(63, 185, 80, 0.06)";
  ctx.lineWidth = 1;
  ctx.beginPath();
  for (let x = 0; x < w; x += 10) { ctx.moveTo(x + 0.5, 0); ctx.lineTo(x + 0.5, h); }
  for (let y = 0; y < h; y += 10) { ctx.moveTo(0, y + 0.5); ctx.lineTo(w, y + 0.5); }
  ctx.stroke();

  ctx.strokeStyle = "rgba(63, 185, 80, 0.13)";
  ctx.beginPath();
  for (let x = 0; x < w; x += 50) { ctx.moveTo(x + 0.5, 0); ctx.lineTo(x + 0.5, h); }
  for (let y = 0; y <= h; y += 50) { ctx.moveTo(0, y + 0.5); ctx.lineTo(w, y + 0.5); }
  ctx.stroke();
}

let lastFrameTs = performance.now();
function tickEcgMonitors(nowTs) {
  const dt = Math.min(0.06, Math.max(0.005, (nowTs - lastFrameTs) / 1000));
  lastFrameTs = nowTs;

  if (view === "dashboard" && !document.hidden) {
    Object.values(ecgMonitors).forEach((m) => {
      if (!m.active || !m.canvas.isConnected) return;
      const rect = m.canvas.getBoundingClientRect();
      if (rect.width < 20 || rect.height < 20) return;

      const w = Math.floor(rect.width);
      const h = Math.floor(rect.height);
      if (m.canvas.width !== w || m.canvas.height !== h) {
        m.canvas.width = w;
        m.canvas.height = h;
        m.buf = new Array(w).fill(null);
        m.cursor = 0;
      }

      const ctx = m.canvas.getContext("2d");
      const speedPx = 68;
      const steps = Math.max(1, Math.round(speedPx * dt));
      const beatsPerSec = Math.max(0.5, (m.hr || 75) / 60);
      const dtPerPx = dt / steps;

      for (let s = 0; s < steps; s++) {
        m.phase = (m.phase + beatsPerSec * dtPerPx) % 1.0;
        m.buf[m.cursor] = m.hr ? pqrstMv(m.phase) : 0;
        m.cursor = (m.cursor + 1) % w;
      }

      for (let g = 0; g < 16; g++) {
        m.buf[(m.cursor + g) % w] = null;
      }

      drawEcgGrid(ctx, w, h);

      const baselineY = h * 0.68;
      const scaleY = h * 0.42;
      const color = m.status === "Critical" ? "#f85149" : (m.status === "Elevated" ? "#d29922" : "#3fb950");

      ctx.strokeStyle = color;
      ctx.lineWidth = 1.8;
      ctx.lineJoin = "round";
      ctx.beginPath();

      let drawing = false;
      for (let x = 0; x < w; x++) {
        const val = m.buf[x];
        if (val === null) { drawing = false; continue; }
        const y = baselineY - val * scaleY;
        if (!drawing) { ctx.moveTo(x, y); drawing = true; }
        else { ctx.lineTo(x, y); }
      }
      ctx.stroke();

      const tipX = (m.cursor - 1 + w) % w;
      const tipVal = m.buf[tipX];
      if (tipVal !== null) {
        ctx.fillStyle = "#e6edf3";
        ctx.beginPath();
        ctx.arc(tipX, baselineY - tipVal * scaleY, 2.2, 0, Math.PI * 2);
        ctx.fill();
      }
    });
  }

  requestAnimationFrame(tickEcgMonitors);
}
requestAnimationFrame(tickEcgMonitors);

function makeTrendChart(canvas) {
  return new Chart(canvas, {
    type: "line",
    data: { labels: [], datasets: [] },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: false,
      plugins: {
        legend: { display: true, labels: { color: "#8b949e", boxWidth: 8, font: { size: 10 } } },
        tooltip: { backgroundColor: "#161b22", borderColor: "#30363d", borderWidth: 1, titleColor: "#8b949e", bodyColor: "#e6edf3" }
      },
      scales: {
        x: { display: false },
        y: { suggestedMin: 60, suggestedMax: 130, grid: { color: "rgba(48, 54, 61, 0.45)" }, ticks: { color: "#8b949e", font: { size: 9 }, maxTicksLimit: 4 } }
      }
    }
  });
}

function updateCardVisuals(p) {
  const mode = cardChartMode[p.id] || "ecg";
  const el = $("#c-" + p.id);
  if (!el) return;

  const ecgCanvas = el.querySelector(".ecg-canvas");
  const ecgHud = el.querySelector(".ecg-hud");
  const trendCanvas = el.querySelector(".trend-canvas");

  const l = p.latest;
  const mon = ecgMonitors[p.id];
  if (mon) {
    mon.hr = l ? l.heart_rate : 0;
    mon.status = l ? l.status : "Normal";
    mon.active = (mode === "ecg");
  }

  ecgCanvas.hidden = mode !== "ecg";
  ecgHud.hidden = mode !== "ecg";
  trendCanvas.hidden = mode !== "trend";

  if (mode === "trend" && trendCharts[p.id]) {
    const c = trendCharts[p.id];
    const statusColor = !l || l.status === "Normal" ? "#3fb950" : (l.status === "Critical" ? "#f85149" : "#d29922");
    c.data.labels = p.series.map((r) => r.ts.split(" ").pop());
    c.data.datasets = [
      { label: "HR (bpm)", data: p.series.map((r) => r.heart_rate), borderColor: statusColor, borderWidth: 1.8, tension: 0.3, pointRadius: 0 },
      { label: "SpO2 (%)", data: p.series.map((r) => r.spo2 ?? 98), borderColor: "#2f81f7", borderWidth: 1.6, tension: 0.3, pointRadius: 0 }
    ];
    c.update();
  }
}

function demoMetaText(p) {
  const parts = [];
  if (p.age !== null && p.age !== undefined) parts.push(`${p.age}y`);
  if (p.gender) parts.push(p.gender);
  if (p.blood_group) parts.push(p.blood_group);
  return parts.join(", ") || "No demographics";
}

function vitalClass(val, warnFn, badFn) {
  if (val === null || val === undefined) return "";
  if (badFn(val)) return "v-bad";
  if (warnFn(val)) return "v-warn";
  return "";
}

function news2Badge(l) {
  if (!l) return "";
  const sc = l.news2_score ?? 0;
  const risk = l.news2_risk || "Low";
  const cls = risk === "High" ? "n-high" : (risk === "Medium" || risk === "Low-Medium" ? "n-med" : "");
  return `<span class="news2-pill ${cls}" title="NEWS2 Early Warning Score">NEWS2 ${sc} (${esc(risk)})</span>`;
}

// ---------- OVERVIEW (ADMITTED PATIENTS) ----------
async function loadDashboard() {
  const [s, d] = await Promise.all([api("/api/summary"), api("/api/live")]);
  cachedPatients = d;
  $("#s-patients").textContent = s.patients;
  $("#s-devices").textContent = s.devices;
  $("#s-readings").textContent = s.readings;
  $("#s-alerts").textContent = s.alerts;
  $("#stat-alert-card").classList.toggle("has-alerts", s.alerts > 0);

  const visibleIds = new Set();
  const admittedOnly = d.filter((p) => (p.admission_status || "Admitted") === "Admitted");
  const filtered = admittedOnly.filter((p) => dashFilter === "all" || (p.latest && p.latest.status === dashFilter));

  if (filtered.length === 0) {
    $("#live").innerHTML = `<div class="card muted">No admitted patients match this filter.</div>`;
    Object.keys(trendCharts).forEach((k) => { trendCharts[k].destroy(); delete trendCharts[k]; });
    Object.keys(ecgMonitors).forEach((k) => { delete ecgMonitors[k]; });
    return;
  }

  const emptyEl = $("#live > .card.muted");
  if (emptyEl) emptyEl.remove();

  filtered.forEach((p) => {
    latestByPid[p.id] = p;
    visibleIds.add(p.id);
    const l = p.latest;
    const isCrit = l && l.status === "Critical";
    const isElev = l && l.status === "Elevated";
    let el = $("#c-" + p.id);

    if (!el) {
      cardChartMode[p.id] = cardChartMode[p.id] || "ecg";
      el = document.createElement("div");
      el.className = "card patient-card";
      el.id = "c-" + p.id;
      el.innerHTML = `
        <div class="pc-head">
          <div>
            <div class="pc-title">
              <span class="pc-id">${esc(p.id)}</span>
              <span class="pc-name">${esc(p.name)}</span>
            </div>
            <div class="pc-clinical-meta mt-1"></div>
          </div>
          <div class="d-flex flex-column align-items-end gap-1">
            <span class="pc-status"></span>
            <span class="pc-news2"></span>
          </div>
        </div>

        <div class="pc-vitals">
          <div class="vital-box"><small>Heart rate</small><div class="vital-val hr-val">-</div></div>
          <div class="vital-box"><small>SpO2</small><div class="vital-val spo2-val">-</div></div>
          <div class="vital-box"><small>Blood pressure</small><div class="vital-val bp-val">-</div></div>
          <div class="vital-box"><small>Glucose</small><div class="vital-val sugar-val">-</div></div>
          <div class="vital-box"><small>Temp</small><div class="vital-val temp-val">-</div></div>
          <div class="vital-box"><small>Resp. rate</small><div class="vital-val rr-val">-</div></div>
        </div>

        <div class="pc-activity-bar">
          <span class="act-pill act-badge">Resting</span>
          <div class="chart-mode-tabs">
            <button type="button" class="chart-tab active" data-mode="ecg">ECG</button>
            <button type="button" class="chart-tab" data-mode="trend">Trend</button>
          </div>
        </div>

        <div class="pc-chart-wrap">
          <div class="ecg-hud">
            <span class="ecg-lead">II &middot; 25 mm/s</span>
            <span class="ecg-bpm-badge">-- bpm</span>
          </div>
          <canvas class="ecg-canvas"></canvas>
          <canvas class="trend-canvas" hidden></canvas>
        </div>

        <div class="pc-actions">
          <span class="muted small pc-ts">Waiting for data</span>
          <div class="pc-btn-group">
            <button type="button" class="sm act-inspect">Details / Update</button>
            ${CAN_ACK ? `
              <button type="button" class="sm act-spike" title="Inject abnormal vitals">Test spike</button>
              <button type="button" class="sm danger act-fall" title="Simulate fall event">Test fall</button>
            ` : ""}
          </div>
        </div>`;
      $("#live").append(el);

      ecgMonitors[p.id] = {
        canvas: el.querySelector(".ecg-canvas"),
        buf: [],
        cursor: 0,
        phase: Math.random(),
        hr: l ? l.heart_rate : 75,
        status: l ? l.status : "Normal",
        active: true
      };
      trendCharts[p.id] = makeTrendChart(el.querySelector(".trend-canvas"));

      el.querySelector(".act-inspect").onclick = () => openPatientInspector(p.id);
      el.querySelector(".act-spike")?.addEventListener("click", () => triggerPulse(p.id, "spike"));
      el.querySelector(".act-fall")?.addEventListener("click", () => triggerPulse(p.id, "fall"));
      el.querySelectorAll(".chart-tab").forEach((tb) => {
        tb.onclick = () => {
          cardChartMode[p.id] = tb.dataset.mode;
          el.querySelectorAll(".chart-tab").forEach((x) => x.classList.toggle("active", x === tb));
          updateCardVisuals(latestByPid[p.id]);
        };
      });
    }

    el.classList.toggle("is-critical", !!isCrit);
    el.classList.toggle("is-elevated", !!isElev);

    const shiftTxt = p.shifts && p.shifts.length
      ? ` &middot; ${esc(p.shifts[0].full_name)} (${esc(p.shifts[0].shift_type.split(" ")[0])})`
      : "";
    const diagHtml = p.diagnoses && p.diagnoses !== "None"
      ? `<span class="pc-diag-pill">&middot; ${esc(p.diagnoses)}</span>`
      : "";
    el.querySelector(".pc-clinical-meta").innerHTML = `<span>${esc(demoMetaText(p))}${shiftTxt}</span>${diagHtml}`;
    el.querySelector(".pc-status").innerHTML = l
      ? `<span class="tag ${esc(l.status)}">${esc(l.status)}</span>`
      : `<span class="muted small">Offline</span>`;
    el.querySelector(".pc-news2").innerHTML = news2Badge(l);

    if (l) {
      const hrMin = p.hr_min ?? 60, hrMax = p.hr_max ?? 100;
      const spo2Min = p.spo2_min ?? 95;
      const bpMax = p.bp_sys_max ?? 129;
      const tMin = p.temp_min ?? 36.1, tMax = p.temp_max ?? 37.5;
      const sMax = p.sugar_max ?? 140;
      const rrMin = p.rr_min ?? 12, rrMax = p.rr_max ?? 20;

      const hrEl = el.querySelector(".hr-val");
      hrEl.className = "vital-val hr-val " + vitalClass(l.heart_rate, (v) => v < hrMin || v > hrMax, (v) => v < 50 || v > 130);
      hrEl.innerHTML = `${l.heart_rate}<span class="vital-unit">bpm</span>`;

      const spo2El = el.querySelector(".spo2-val");
      spo2El.className = "vital-val spo2-val " + vitalClass(l.spo2, (v) => v < spo2Min, (v) => v < Math.min(88, spo2Min));
      spo2El.innerHTML = `${l.spo2 ?? "-"}<span class="vital-unit">%</span>`;

      const bpEl = el.querySelector(".bp-val");
      bpEl.className = "vital-val bp-val " + vitalClass(l.bp_systolic, (v) => v > bpMax || v < 90, (v) => v >= 160 || v < 80);
      bpEl.innerHTML = `${l.bp_systolic ?? "-"}/${l.bp_diastolic ?? "-"}<span class="vital-unit">mmHg</span>`;

      const sugEl = el.querySelector(".sugar-val");
      sugEl.className = "vital-val sugar-val " + vitalClass(l.blood_sugar, (v) => v < 70 || v > sMax, (v) => v < 55 || v >= 250);
      sugEl.innerHTML = `${l.blood_sugar ?? "-"}<span class="vital-unit">mg/dL</span>`;

      const tmpEl = el.querySelector(".temp-val");
      tmpEl.className = "vital-val temp-val " + vitalClass(l.temperature, (v) => v < tMin || v > tMax, (v) => v <= 35 || v >= 39);
      tmpEl.innerHTML = `${l.temperature}<span class="vital-unit">&deg;C</span>`;

      const rrEl = el.querySelector(".rr-val");
      rrEl.className = "vital-val rr-val " + vitalClass(l.respiratory_rate, (v) => v < rrMin || v > rrMax, (v) => v < 8 || v >= 28);
      rrEl.innerHTML = `${l.respiratory_rate ?? "-"}<span class="vital-unit">/min</span>`;

      el.querySelector(".ecg-bpm-badge").textContent = `${l.heart_rate} bpm`;

      const actEl = el.querySelector(".act-badge");
      const fall = !!l.fall_detected || l.activity_status === "Fall Detected";
      actEl.textContent = fall ? "Fall detected" : (l.activity_status || "Resting");
      actEl.classList.toggle("fall", fall);
      el.querySelector(".pc-ts").textContent = l.ts.split(" ").pop();
    }

    updateCardVisuals(p);
  });

  document.querySelectorAll("#live .patient-card").forEach((card) => {
    const pid = card.id.replace("c-", "");
    if (!visibleIds.has(pid)) {
      if (trendCharts[pid]) { trendCharts[pid].destroy(); delete trendCharts[pid]; }
      delete ecgMonitors[pid];
      card.remove();
    }
  });
}

document.querySelectorAll("#dash-filters .chip").forEach((b) => {
  b.onclick = () => {
    dashFilter = b.dataset.filter;
    document.querySelectorAll("#dash-filters .chip").forEach((x) => x.classList.toggle("active", x === b));
    loadDashboard();
  };
});

async function triggerPulse(pid, mode) {
  try {
    const r = await api(`/api/demo/pulse/${encodeURIComponent(pid)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode })
    });
    toast(
      `Test ${mode} sent (${pid})`,
      `HR ${r.heart_rate} · BP ${r.bp} · SpO2 ${r.spo2}% · Sugar ${r.blood_sugar}`,
      mode === "normal" ? "success" : "alert"
    );
    await refresh();
  } catch (e) {
    toast("Simulation failed", e.message, "alert");
  }
}

const ecgGridPlugin = {
  id: "ecgGridBg",
  beforeDraw(chart) {
    const { ctx, chartArea } = chart;
    if (!chartArea) return;
    const { left, top, width, height } = chartArea;
    ctx.save();
    ctx.fillStyle = "#060b0e";
    ctx.fillRect(left, top, width, height);
    ctx.strokeStyle = "rgba(63, 185, 80, 0.07)";
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let x = left; x <= left + width; x += 12) { ctx.moveTo(x, top); ctx.lineTo(x, top + height); }
    for (let y = top; y <= top + height; y += 12) { ctx.moveTo(left, y); ctx.lineTo(left + width, y); }
    ctx.stroke();
    ctx.strokeStyle = "rgba(63, 185, 80, 0.16)";
    ctx.beginPath();
    for (let x = left; x <= left + width; x += 60) { ctx.moveTo(x, top); ctx.lineTo(x, top + height); }
    for (let y = top; y <= top + height; y += 60) { ctx.moveTo(left, y); ctx.lineTo(left + width, y); }
    ctx.stroke();
    ctx.restore();
  }
};

function openDischargeModal(pid, name, onDone) {
  openModal(`Discharge patient — ${pid} (${name})`, `
    <form id="discharge-form" class="d-flex flex-column gap-3">
      <p class="muted mb-0">Discharging removes the patient from active ward telemetry monitoring while preserving their complete medical history.</p>
      <div>
        <label class="field-label">Discharge summary &amp; follow-up instructions</label>
        <textarea class="form-control form-control-sm" name="discharge_summary" rows="3" placeholder="e.g. Vitals stabilized; continue prescribed oral medications and follow up in 2 weeks."></textarea>
      </div>
      <div class="d-flex justify-content-end gap-2">
        <button type="button" class="btn-ghost" id="btn-cancel-discharge">Cancel</button>
        <button type="submit" class="btn-primary-sm" style="background:var(--bad);">Confirm discharge</button>
      </div>
    </form>
  `);
  $("#btn-cancel-discharge").onclick = closeModal;
  $("#discharge-form").onsubmit = async (e) => {
    e.preventDefault();
    const body = Object.fromEntries(new FormData(e.target));
    try {
      await api(`/api/patients/${encodeURIComponent(pid)}/discharge`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
      });
      toast("Patient discharged", `${pid} (${name}) discharged from hospital`, "success");
      closeModal();
      if (onDone) await onDone();
      await refresh();
    } catch (err) { toast("Discharge failed", err.message, "alert"); }
  };
}

async function readmitPatient(pid, onDone) {
  try {
    await api(`/api/patients/${encodeURIComponent(pid)}/readmit`, { method: "POST" });
    toast("Patient re-admitted", `${pid} is active in the ward again`, "success");
    if (onDone) await onDone();
    await refresh();
  } catch (err) { toast("Error", err.message, "alert"); }
}

async function openPatientInspector(pid) {
  try {
    const data = await api(`/api/patients/${encodeURIComponent(pid)}/history`);
    const p = data.patient;
    const rows = data.readings || [];
    const notes = data.notes || [];
    const latest = rows[0] || {};
    const discharged = (p.admission_status || "Admitted") === "Discharged";

    const asc = [...rows].reverse();
    const latestEcg = latest.ecg || [];
    const hasAllergy = p.allergies && p.allergies.toLowerCase() !== "none";

    openModal(`${p.id} — ${p.name}`, `
      <div class="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-2">
        <div class="d-flex align-items-center gap-2">
          <span class="tag ${discharged ? "WARN" : "Normal"}">${esc(p.admission_status || "Admitted")}</span>
          <span class="muted small">${discharged ? `Discharged ${esc(p.discharged_at || "")}` : `Admitted ${esc(p.admitted_at || "")}`}</span>
        </div>
        <div class="d-flex gap-2 flex-wrap">
          <a class="sm text-decoration-none d-inline-block" style="background:var(--raised);color:var(--txt);border:1px solid var(--line);border-radius:5px;padding:3px 9px;font-size:0.76rem;" href="/api/patients/${encodeURIComponent(pid)}/export">Export CSV</a>
          <button type="button" class="sm" id="btn-print-report">Print</button>
          <button type="button" class="sm" id="btn-open-full-history">Full medical history</button>
          ${CAN_EDIT_PATIENT ? `<button type="button" class="sm" id="btn-edit-profile">Edit profile</button>` : ""}
          ${CAN_EDIT_PATIENT && !discharged ? `<button type="button" class="sm" id="btn-manual-vitals">Record vitals</button>` : ""}
          ${ROLE === "Admin" ? `<button type="button" class="sm" id="btn-assign-staff">Assign doctors/nurses</button>` : ""}
          ${CAN_ACK ? `<button type="button" class="sm" id="btn-edit-thresholds">Thresholds</button>` : ""}
          ${CAN_ACK && !discharged ? `<button type="button" class="sm danger" id="btn-discharge-modal">Discharge</button>` : ""}
          ${CAN_ACK && discharged ? `<button type="button" class="sm success" id="btn-readmit-modal">Re-admit</button>` : ""}
        </div>
      </div>

      <div class="profile-grid" id="profile-summary">
        <div class="proof-box"><label>Demographics</label><div>${esc(demoMetaText(p))}</div></div>
        <div class="proof-box ${hasAllergy ? "allergy-alert" : ""}"><label>Allergies</label><div><b>${esc(p.allergies || "None")}</b></div></div>
        <div class="proof-box"><label>Diagnoses</label><div>${esc(p.diagnoses || "None")}</div></div>
        <div class="proof-box"><label>Medications</label><div>${esc(p.medications || "None")}</div></div>
      </div>

      <form id="profile-edit-form" class="card mb-3" hidden>
        <div class="small muted mb-2">Update clinical profile for ${esc(p.id)}</div>
        <div class="row g-2">
          <div class="col-md-4"><label class="field-label">Name</label><input class="form-control form-control-sm" name="name" value="${esc(p.name)}" required></div>
          <div class="col-md-2"><label class="field-label">Age</label><input class="form-control form-control-sm" name="age" type="number" value="${esc(p.age ?? "")}"></div>
          <div class="col-md-3"><label class="field-label">Gender</label><input class="form-control form-control-sm" name="gender" value="${esc(p.gender ?? "")}"></div>
          <div class="col-md-3"><label class="field-label">Blood group</label><input class="form-control form-control-sm" name="blood_group" value="${esc(p.blood_group ?? "")}"></div>
          <div class="col-md-4"><label class="field-label">Allergies</label><input class="form-control form-control-sm" name="allergies" value="${esc(p.allergies || "None")}"></div>
          <div class="col-md-4"><label class="field-label">Diagnoses</label><input class="form-control form-control-sm" name="diagnoses" value="${esc(p.diagnoses || "None")}"></div>
          <div class="col-md-4"><label class="field-label">Medications</label><input class="form-control form-control-sm" name="medications" value="${esc(p.medications || "None")}"></div>
        </div>
        <div class="mt-2 d-flex gap-2 justify-content-end">
          <button type="button" class="btn-ghost" id="btn-cancel-edit">Cancel</button>
          <button type="submit" class="btn-primary-sm">Save profile</button>
        </div>
      </form>

      <form id="manual-vitals-form" class="card mb-3" hidden>
        <div class="small muted mb-2">Enter manual vital signs reading for ${esc(p.id)}</div>
        <div class="row g-2">
          <div class="col-md-2"><label class="field-label">HR (bpm)</label><input class="form-control form-control-sm" name="heart_rate" type="number" value="${latest.heart_rate ?? 76}" required></div>
          <div class="col-md-2"><label class="field-label">BP Sys</label><input class="form-control form-control-sm" name="bp_systolic" type="number" value="${latest.bp_systolic ?? 120}" required></div>
          <div class="col-md-2"><label class="field-label">BP Dia</label><input class="form-control form-control-sm" name="bp_diastolic" type="number" value="${latest.bp_diastolic ?? 80}" required></div>
          <div class="col-md-2"><label class="field-label">SpO2 (%)</label><input class="form-control form-control-sm" name="spo2" type="number" value="${latest.spo2 ?? 98}" required></div>
          <div class="col-md-2"><label class="field-label">Glucose</label><input class="form-control form-control-sm" name="blood_sugar" type="number" step="0.1" value="${latest.blood_sugar ?? 100}" required></div>
          <div class="col-md-2"><label class="field-label">Temp (&deg;C)</label><input class="form-control form-control-sm" name="temperature" type="number" step="0.1" value="${latest.temperature ?? 36.8}" required></div>
          <div class="col-md-3"><label class="field-label">Resp. Rate (/min)</label><input class="form-control form-control-sm" name="respiratory_rate" type="number" value="${latest.respiratory_rate ?? 16}" required></div>
          <div class="col-md-4"><label class="field-label">Activity / Fall</label>
            <select class="form-select form-select-sm" name="activity_status">
              <option>Resting</option><option>Walking</option><option>Active</option><option>Fall Detected</option>
            </select>
          </div>
          <div class="col-md-5 d-flex align-items-end justify-content-end gap-2">
            <button type="button" class="btn-ghost" id="btn-cancel-vitals">Cancel</button>
            <button type="submit" class="btn-primary-sm">Save vitals</button>
          </div>
        </div>
      </form>

      <form id="thresholds-form" class="card mb-3" hidden>
        <div class="small muted mb-2">Custom alert thresholds for ${esc(p.id)}</div>
        <div class="row g-2">
          <div class="col-md-3"><label class="field-label">HR min/max</label><div class="d-flex gap-1"><input class="form-control form-control-sm" name="hr_min" type="number" value="${p.hr_min ?? 60}"><input class="form-control form-control-sm" name="hr_max" type="number" value="${p.hr_max ?? 100}"></div></div>
          <div class="col-md-2"><label class="field-label">SpO2 min %</label><input class="form-control form-control-sm" name="spo2_min" type="number" value="${p.spo2_min ?? 95}"></div>
          <div class="col-md-2"><label class="field-label">BP sys max</label><input class="form-control form-control-sm" name="bp_sys_max" type="number" value="${p.bp_sys_max ?? 129}"></div>
          <div class="col-md-2"><label class="field-label">Glucose max</label><input class="form-control form-control-sm" name="sugar_max" type="number" step="0.1" value="${p.sugar_max ?? 140}"></div>
          <div class="col-md-3"><label class="field-label">Temp min/max</label><div class="d-flex gap-1"><input class="form-control form-control-sm" name="temp_min" type="number" step="0.1" value="${p.temp_min ?? 36.1}"><input class="form-control form-control-sm" name="temp_max" type="number" step="0.1" value="${p.temp_max ?? 37.5}"></div></div>
        </div>
        <div class="mt-2 d-flex gap-2 justify-content-end">
          <button type="button" class="btn-ghost" id="btn-cancel-thresh">Cancel</button>
          <button type="submit" class="btn-primary-sm">Save thresholds</button>
        </div>
      </form>

      <div class="row g-3 mb-3">
        <div class="col-md-5">
          <div class="proof-box">
            <label>Lead II ECG strip (mV)</label>
            <div style="height:165px;"><canvas id="modal-ecg-chart"></canvas></div>
          </div>
        </div>
        <div class="col-md-7">
          <div class="proof-box">
            <label>Vital trends (${rows.length} samples)</label>
            <div style="height:165px;"><canvas id="modal-vitals-chart"></canvas></div>
          </div>
        </div>
      </div>

      <div class="proof-box mb-3">
        <label>Clinical handover notes</label>
        <form id="note-form" class="d-flex gap-2 mb-2">
          <input class="form-control form-control-sm" name="note" placeholder="Add shift handover or intervention note..." required>
          <button class="btn-primary-sm text-nowrap" type="submit">Add note</button>
        </form>
        <div class="notes-list" id="notes-list">
          ${notes.length ? notes.map((n) => `
            <div class="note-item">
              <div class="note-meta"><span><b>${esc(n.author)}</b> (${esc(n.role)})</span><span>${esc(n.ts)}</span></div>
              <div>${esc(n.note)}</div>
            </div>`).join("") : `<div class="muted small">No clinical notes yet.</div>`}
        </div>
      </div>

      <div class="table-card card">
        <table class="table table-dark table-sm mb-0">
          <thead><tr><th>Time</th><th>HR</th><th>BP</th><th>SpO2</th><th>Glucose</th><th>Temp</th><th>RR</th><th>NEWS2</th><th>Activity</th><th>Status</th></tr></thead>
          <tbody>
            ${rows.map((x) => `<tr>
              <td class="tabular">${esc(x.ts.split(" ").pop())}</td>
              <td class="tabular">${x.heart_rate}</td>
              <td class="tabular">${x.bp_systolic ?? "-"}/${x.bp_diastolic ?? "-"}</td>
              <td class="tabular">${x.spo2 ?? "-"}%</td>
              <td class="tabular">${x.blood_sugar ?? "-"}</td>
              <td class="tabular">${x.temperature}&deg;C</td>
              <td class="tabular">${x.respiratory_rate ?? "-"}</td>
              <td class="tabular">${x.news2_score ?? 0} (${esc(x.news2_risk || "Low")})</td>
              <td>${x.fall_detected ? `<span class="tag Critical">Fall</span>` : esc(x.activity_status || "Resting")}</td>
              <td><span class="tag ${esc(x.status)}">${esc(x.status)}</span></td>
            </tr>`).join("")}
          </tbody>
        </table>
      </div>
    `);

    $("#btn-print-report").onclick = () => window.print();
    $("#btn-open-full-history").onclick = () => {
      selectedHistoryPid = pid;
      closeModal();
      switchView("history");
    };
    $("#btn-assign-staff")?.addEventListener("click", () => openAssignStaffModal(pid, p.name, () => openPatientInspector(pid)));
    $("#btn-discharge-modal")?.addEventListener("click", () => openDischargeModal(pid, p.name));
    $("#btn-readmit-modal")?.addEventListener("click", () => readmitPatient(pid, () => openPatientInspector(pid)));

    const editBtn = $("#btn-edit-profile");
    const editForm = $("#profile-edit-form");
    if (editBtn && editForm) {
      editBtn.onclick = () => { editForm.hidden = !editForm.hidden; };
      $("#btn-cancel-edit").onclick = () => { editForm.hidden = true; };
      editForm.onsubmit = async (ev) => {
        ev.preventDefault();
        try {
          await api(`/api/patients/${encodeURIComponent(pid)}`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(Object.fromEntries(new FormData(editForm)))
          });
          toast("Saved", `${pid} profile updated`, "success");
          await openPatientInspector(pid);
          refresh();
        } catch (err) { toast("Update failed", err.message, "alert"); }
      };
    }

    const vitBtn = $("#btn-manual-vitals");
    const vitForm = $("#manual-vitals-form");
    if (vitBtn && vitForm) {
      vitBtn.onclick = () => { vitForm.hidden = !vitForm.hidden; };
      $("#btn-cancel-vitals").onclick = () => { vitForm.hidden = true; };
      vitForm.onsubmit = async (ev) => {
        ev.preventDefault();
        try {
          await api(`/api/patients/${encodeURIComponent(pid)}/vitals`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(Object.fromEntries(new FormData(vitForm)))
          });
          toast("Vitals recorded", `New reading saved for ${pid}`, "success");
          await openPatientInspector(pid);
          refresh();
        } catch (err) { toast("Error", err.message, "alert"); }
      };
    }

    const thBtn = $("#btn-edit-thresholds");
    const thForm = $("#thresholds-form");
    if (thBtn && thForm) {
      thBtn.onclick = () => { thForm.hidden = !thForm.hidden; };
      $("#btn-cancel-thresh").onclick = () => { thForm.hidden = true; };
      thForm.onsubmit = async (ev) => {
        ev.preventDefault();
        try {
          await api(`/api/patients/${encodeURIComponent(pid)}/thresholds`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(Object.fromEntries(new FormData(thForm)))
          });
          toast("Saved", `Custom thresholds updated for ${pid}`, "success");
          await openPatientInspector(pid);
          refresh();
        } catch (err) { toast("Update failed", err.message, "alert"); }
      };
    }

    $("#note-form").onsubmit = async (ev) => {
      ev.preventDefault();
      const fd = new FormData(ev.target);
      try {
        await api(`/api/patients/${encodeURIComponent(pid)}/notes`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ note: fd.get("note") })
        });
        toast("Note added", `Clinical note saved for ${pid}`, "success");
        await openPatientInspector(pid);
      } catch (err) { toast("Error", err.message, "alert"); }
    };

    modalCharts.push(new Chart($("#modal-ecg-chart"), {
      type: "line",
      plugins: [ecgGridPlugin],
      data: {
        labels: latestEcg.map((_, i) => i),
        datasets: [{ label: "mV", data: latestEcg, borderColor: "#3fb950", borderWidth: 1.8, tension: 0.2, pointRadius: 0 }]
      },
      options: {
        responsive: true, maintainAspectRatio: false, animation: false,
        plugins: { legend: { display: false } },
        scales: { x: { display: false }, y: { min: -0.5, max: 1.4, ticks: { color: "#8b949e", font: { size: 10 } }, grid: { display: false } } }
      }
    }));

    modalCharts.push(new Chart($("#modal-vitals-chart"), {
      type: "line",
      data: {
        labels: asc.map((r) => r.ts.split(" ").pop()),
        datasets: [
          { label: "HR", data: asc.map((r) => r.heart_rate), borderColor: "#3fb950", tension: 0.3, pointRadius: 1 },
          { label: "BP Sys", data: asc.map((r) => r.bp_systolic), borderColor: "#f85149", tension: 0.3, pointRadius: 1 },
          { label: "SpO2", data: asc.map((r) => r.spo2), borderColor: "#2f81f7", tension: 0.3, pointRadius: 1 },
          { label: "Glucose", data: asc.map((r) => r.blood_sugar), borderColor: "#d29922", tension: 0.3, pointRadius: 1 }
        ]
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        plugins: { legend: { labels: { color: "#e6edf3", boxWidth: 10, font: { size: 11 } } } },
        scales: {
          x: { ticks: { color: "#8b949e", maxTicksLimit: 7 }, grid: { color: "rgba(48,54,61,0.4)" } },
          y: { ticks: { color: "#8b949e" }, grid: { color: "rgba(48,54,61,0.4)" } }
        }
      }
    }));
  } catch (e) {
    toast("Error", e.message, "alert");
  }
}

// ---------- PATIENTS VIEW ----------
$("#toggle-add-patient")?.addEventListener("click", async () => {
  const f = $("#patient-form");
  if (!f) return;
  f.hidden = !f.hidden;
  if (!f.hidden && ROLE === "Admin") {
    const activeStaff = await api("/api/staff/active");
    renderStaffPicker($("#patient-staff-picker"), activeStaff);
  }
});
$("#btn-cancel-add-patient")?.addEventListener("click", () => {
  const f = $("#patient-form");
  if (f) f.hidden = true;
});

document.querySelectorAll("#patient-status-filters .chip").forEach((b) => {
  b.onclick = () => {
    patientStatusFilter = b.dataset.ps;
    document.querySelectorAll("#patient-status-filters .chip").forEach((x) => x.classList.toggle("active", x === b));
    renderPatients();
  };
});

async function loadPatients() {
  cachedPatients = await api("/api/live");
  renderPatients();
}

function renderPatients() {
  const q = ($("#patient-search")?.value || "").trim().toLowerCase();
  const rows = cachedPatients.filter((p) => {
    const adm = p.admission_status || "Admitted";
    if (patientStatusFilter !== "all" && adm !== patientStatusFilter) return false;
    return !q ||
      p.id.toLowerCase().includes(q) ||
      p.name.toLowerCase().includes(q) ||
      (p.diagnoses || "").toLowerCase().includes(q) ||
      (p.allergies || "").toLowerCase().includes(q);
  });
  $("#t-patients").innerHTML = rows.map((p) => {
    const l = p.latest;
    const adm = p.admission_status || "Admitted";
    const discharged = adm === "Discharged";
    const vitalsStr = l
      ? `${l.heart_rate} bpm &middot; ${l.bp_systolic ?? "-"}/${l.bp_diastolic ?? "-"} &middot; SpO2 ${l.spo2 ?? "-"}% &middot; ${l.blood_sugar ?? "-"} mg/dL &middot; ${l.temperature}&deg;C &middot; NEWS2 ${l.news2_score ?? 0}`
      : `<span class="muted">No signal</span>`;
    const staffNames = (p.assigned_staff || []).map((u) => `${esc(u.full_name)} (${esc(u.role[0])})`).join(", ");
    return `<tr>
      <td><span class="pc-id">${esc(p.id)}</span> <b>${esc(p.name)}</b></td>
      <td><span class="tag ${discharged ? "WARN" : "Normal"}">${esc(adm)}</span></td>
      <td class="small">
        <div>${esc(demoMetaText(p))}</div>
        <div class="muted">${esc(p.diagnoses || "None")} &middot; Allergy: ${esc(p.allergies || "None")}</div>
        ${staffNames ? `<div class="muted">Staff: ${staffNames}</div>` : ""}
      </td>
      <td class="tabular small">${vitalsStr}</td>
      <td>${l ? `<span class="tag ${esc(l.status)}">${esc(l.status)}</span>` : `<span class="muted">Offline</span>`}</td>
      <td class="text-end text-nowrap">
        <button type="button" class="sm btn-hist" data-pid="${esc(p.id)}">Details / Update</button>
        <button type="button" class="sm btn-full-hist" data-pid="${esc(p.id)}">History</button>
        ${ROLE === "Admin" ? `<button type="button" class="sm btn-row-staff" data-pid="${esc(p.id)}" data-name="${esc(p.name)}">Assign staff</button>` : ""}
        <a class="sm text-decoration-none d-inline-block" style="background:var(--raised);color:var(--txt);border:1px solid var(--line);border-radius:5px;padding:3px 8px;font-size:0.76rem;margin-right:4px;" href="/api/patients/${encodeURIComponent(p.id)}/export">CSV</a>
        ${CAN_ACK && !discharged ? `<button type="button" class="sm danger btn-discharge" data-pid="${esc(p.id)}" data-name="${esc(p.name)}">Discharge</button>` : ""}
        ${CAN_ACK && discharged ? `<button type="button" class="sm success btn-readmit" data-pid="${esc(p.id)}">Re-admit</button>` : ""}
      </td>
    </tr>`;
  }).join("") || `<tr><td colspan="6" class="muted text-center py-3">No matching patients</td></tr>`;

  document.querySelectorAll("#t-patients .btn-hist").forEach((b) => { b.onclick = () => openPatientInspector(b.dataset.pid); });
  document.querySelectorAll("#t-patients .btn-full-hist").forEach((b) => {
    b.onclick = () => { selectedHistoryPid = b.dataset.pid; switchView("history"); };
  });
  document.querySelectorAll("#t-patients .btn-row-staff").forEach((b) => {
    b.onclick = () => openAssignStaffModal(b.dataset.pid, b.dataset.name, loadPatients);
  });
  document.querySelectorAll("#t-patients .btn-discharge").forEach((b) => {
    b.onclick = () => openDischargeModal(b.dataset.pid, b.dataset.name, loadPatients);
  });
  document.querySelectorAll("#t-patients .btn-readmit").forEach((b) => {
    b.onclick = () => readmitPatient(b.dataset.pid, loadPatients);
  });
}

$("#patient-search")?.addEventListener("input", renderPatients);
const pf = $("#patient-form");
if (pf) pf.onsubmit = async (e) => {
  e.preventDefault();
  const payload = Object.fromEntries(new FormData(pf));
  payload.staff = getCheckedValues($("#patient-staff-picker"));
  try {
    const r = await api("/api/patients", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    toast("Patient admitted", `${r.id} (${r.name}) registered`, "success");
    pf.reset();
    pf.hidden = true;
    await loadPatients();
  } catch (err) { toast("Error", err.message, "alert"); }
};

// ---------- WHOLE PATIENT HISTORY TAB ----------
async function loadPatientHistoryTab() {
  cachedPatients = await api("/api/live");
  const sel = $("#history-patient-select");
  if (!cachedPatients.length) {
    sel.innerHTML = `<option value="">No assigned patients</option>`;
    $("#history-top-actions").innerHTML = "";
    $("#history-workspace").innerHTML = `<div class="card muted">No patients assigned to your account.</div>`;
    return;
  }

  if (!selectedHistoryPid || !cachedPatients.some((p) => p.id === selectedHistoryPid)) {
    selectedHistoryPid = cachedPatients[0].id;
  }
  sel.innerHTML = cachedPatients.map((p) =>
    `<option value="${esc(p.id)}" ${p.id === selectedHistoryPid ? "selected" : ""}>${esc(p.id)} &middot; ${esc(p.name)} (${esc(p.admission_status || "Admitted")})</option>`
  ).join("");
  sel.onchange = () => {
    selectedHistoryPid = sel.value;
    renderSelectedPatientHistory();
  };
  await renderSelectedPatientHistory();
}

async function renderSelectedPatientHistory() {
  if (!selectedHistoryPid) return;
  const data = await api(`/api/patients/${encodeURIComponent(selectedHistoryPid)}/history`);
  const p = data.patient;
  const medHist = data.medical_history || [];
  const readings = data.readings || [];
  const shifts = data.shifts || [];
  const alerts = data.alerts || [];
  const discharged = (p.admission_status || "Admitted") === "Discharged";
  const todayStr = new Date().toISOString().slice(0, 10);

  $("#history-top-actions").innerHTML = `
    <a class="sm text-decoration-none d-inline-block" style="background:var(--raised);color:var(--txt);border:1px solid var(--line);border-radius:5px;padding:4px 10px;font-size:0.78rem;" href="/api/patients/${encodeURIComponent(p.id)}/export">Export CSV</a>
    <button type="button" class="sm" id="hist-print-btn">Print</button>
    ${CAN_ACK && !discharged ? `<button type="button" class="sm danger" id="hist-discharge-btn">Discharge patient</button>` : ""}
    ${CAN_ACK && discharged ? `<button type="button" class="sm success" id="hist-readmit-btn">Re-admit patient</button>` : ""}
  `;
  $("#hist-print-btn").onclick = () => window.print();
  $("#hist-discharge-btn")?.addEventListener("click", () => openDischargeModal(p.id, p.name, renderSelectedPatientHistory));
  $("#hist-readmit-btn")?.addEventListener("click", () => readmitPatient(p.id, renderSelectedPatientHistory));

  $("#history-workspace").innerHTML = `
    <div class="card mb-3">
      <div class="d-flex justify-content-between align-items-start flex-wrap gap-2 mb-3">
        <div>
          <h4 class="mb-1">${esc(p.id)} &mdash; ${esc(p.name)}</h4>
          <div class="muted small">${esc(demoMetaText(p))} &middot; ${discharged ? `Discharged ${esc(p.discharged_at || "")} by ${esc(p.discharged_by || "-")}` : `Admitted ${esc(p.admitted_at || "-")}`}</div>
        </div>
        <span class="tag ${discharged ? "WARN" : "Normal"}">${esc(p.admission_status || "Admitted")}</span>
      </div>
      ${discharged && p.discharge_summary ? `<div class="proof-box mb-3"><label>Discharge summary</label><div>${esc(p.discharge_summary)}</div></div>` : ""}
      <div class="profile-grid mb-0">
        <div class="proof-box ${p.allergies && p.allergies.toLowerCase() !== "none" ? "allergy-alert" : ""}"><label>Allergies</label><div><b>${esc(p.allergies || "None")}</b></div></div>
        <div class="proof-box"><label>Chronic diagnoses</label><div>${esc(p.diagnoses || "None")}</div></div>
        <div class="proof-box"><label>Current medications</label><div>${esc(p.medications || "None")}</div></div>
        <div class="proof-box"><label>Assigned shifts</label><div>${shifts.length ? shifts.slice(0, 3).map((s) => `${esc(s.full_name)} (${esc(s.shift_type.split(" ")[0])})`).join("<br>") : "None assigned"}</div></div>
      </div>
    </div>

    ${CAN_EDIT_PATIENT ? `
    <form id="med-history-form" class="card mb-3">
      <h6 class="mb-3">Add new medical history entry</h6>
      <div class="row g-2">
        <div class="col-md-3">
          <label class="field-label">Category</label>
          <select class="form-select form-select-sm" name="entry_type">
            <option>Diagnosis</option>
            <option>Medication</option>
            <option>Lab / Imaging</option>
            <option>Procedure</option>
            <option>Allergy</option>
            <option>Progress Note</option>
          </select>
        </div>
        <div class="col-md-2">
          <label class="field-label">Date</label>
          <input class="form-control form-control-sm" type="date" name="entry_date" value="${todayStr}" required>
        </div>
        <div class="col-md-5">
          <label class="field-label">Title / Condition / Test</label>
          <input class="form-control form-control-sm" name="title" placeholder="e.g. HbA1c 7.4% or Started Lisinopril 10mg" required>
        </div>
        <div class="col-md-2 d-flex align-items-end">
          <button class="btn-primary-sm w-100" type="submit">Add record</button>
        </div>
        <div class="col-12">
          <textarea class="form-control form-control-sm" name="details" rows="2" placeholder="Clinical findings, dosage, or treatment plan..."></textarea>
        </div>
      </div>
    </form>` : ""}

    <div class="row g-3">
      <div class="col-lg-6">
        <div class="card">
          <h6 class="mb-3">Longitudinal Medical History (${medHist.length})</h6>
          <div class="history-timeline">
            ${medHist.length ? medHist.map((h) => `
              <div class="hist-item t-${esc(h.entry_type.split(" ")[0])}">
                <div class="hist-head">
                  <div><span class="pc-id">${esc(h.entry_type)}</span> <b>${esc(h.title)}</b></div>
                  <span class="muted small tabular">${esc(h.entry_date || h.created_at)}</span>
                </div>
                ${h.details ? `<div class="small mb-1">${esc(h.details)}</div>` : ""}
                <div class="muted" style="font-size:0.72rem;">Recorded by ${esc(h.recorded_by)} (${esc(h.role)})</div>
              </div>
            `).join("") : `<div class="muted small">No medical history entries recorded yet.</div>`}
          </div>
        </div>
      </div>

      <div class="col-lg-6">
        <div class="card mb-3">
          <h6 class="mb-2">Recent Alerts (${alerts.length})</h6>
          ${alerts.length ? alerts.slice(0, 6).map((a) => `
            <div class="note-item mb-2">
              <div class="note-meta"><span>${esc(a.ts)}</span><span>${a.acknowledged ? "Acknowledged" : "Open"}</span></div>
              <div>${esc(a.message)}</div>
            </div>
          `).join("") : `<div class="muted small">No alerts for this patient.</div>`}
        </div>

        <div class="card table-card">
          <div class="p-3 pb-2"><h6 class="mb-0">Vital Readings Log (Last ${readings.length})</h6></div>
          <table class="table table-dark table-sm mb-0">
            <thead><tr><th>Time</th><th>HR</th><th>BP</th><th>SpO2</th><th>Glucose</th><th>Temp</th><th>NEWS2</th><th>Status</th></tr></thead>
            <tbody>
              ${readings.slice(0, 20).map((r) => `<tr>
                <td class="tabular">${esc(r.ts)}</td>
                <td class="tabular">${r.heart_rate}</td>
                <td class="tabular">${r.bp_systolic ?? "-"}/${r.bp_diastolic ?? "-"}</td>
                <td class="tabular">${r.spo2 ?? "-"}%</td>
                <td class="tabular">${r.blood_sugar ?? "-"}</td>
                <td class="tabular">${r.temperature}&deg;C</td>
                <td class="tabular">${r.news2_score ?? 0}</td>
                <td><span class="tag ${esc(r.status)}">${esc(r.status)}</span></td>
              </tr>`).join("") || `<tr><td colspan="8" class="muted text-center py-2">No readings yet</td></tr>`}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  `;

  $("#med-history-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api(`/api/patients/${encodeURIComponent(p.id)}/medical-history`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(Object.fromEntries(new FormData(e.target)))
      });
      toast("History updated", `Medical history entry added for ${p.id}`, "success");
      await renderSelectedPatientHistory();
    } catch (err) { toast("Error", err.message, "alert"); }
  });
}

// ---------- SHIFTS TAB ----------
async function loadShifts() {
  const calls = [api("/api/shifts"), api("/api/live")];
  if (ROLE === "Admin") calls.push(api("/api/staff/active"));
  const res = await Promise.all(calls);
  cachedShifts = res[0];
  cachedPatients = res[1];
  const activeStaff = ROLE === "Admin" && res[2] ? res[2] : [];

  if (ROLE === "Admin") {
    const pSel = $("#shift-patient-select");
    const sSel = $("#shift-staff-select");
    const dIn = $("#shift-date-in");
    if (dIn && !dIn.value) dIn.value = new Date().toISOString().slice(0, 10);

    if (pSel) {
      pSel.innerHTML = cachedPatients.map((p) =>
        `<option value="${esc(p.id)}">${esc(p.id)} &middot; ${esc(p.name)} (${esc(p.admission_status || "Admitted")})</option>`
      ).join("") || `<option value="">No registered patients</option>`;
    }
    if (sSel) {
      sSel.innerHTML = activeStaff.map((u) =>
        `<option value="${esc(u.username)}">${esc(u.full_name)} &mdash; ${esc(u.role)} (${esc(u.username)})</option>`
      ).join("") || `<option value="">No active doctors or nurses</option>`;
    }
  }

  $("#t-shifts").innerHTML = cachedShifts.map((s) => `
    <tr>
      <td class="tabular">${esc(s.shift_date)}</td>
      <td>${esc(s.shift_type)}</td>
      <td><span class="pc-id">${esc(s.patient_id)}</span> ${esc(s.patient_name)}</td>
      <td><b>${esc(s.full_name)}</b> <span class="muted small">(${esc(s.username)})</span></td>
      <td><span class="role-badge role-${esc(s.role)}">${esc(s.role)}</span></td>
      <td class="small muted">${esc(s.notes || "-")}</td>
      ${ROLE === "Admin" ? `<td class="text-end"><button type="button" class="sm danger btn-del-shift" data-id="${s.id}">Remove</button></td>` : ""}
    </tr>
  `).join("") || `<tr><td colspan="${ROLE === "Admin" ? 7 : 6}" class="muted text-center py-3">No shifts scheduled</td></tr>`;

  document.querySelectorAll(".btn-del-shift").forEach((b) => {
    b.onclick = async () => {
      try {
        await api(`/api/shifts/${Number(b.dataset.id)}`, { method: "DELETE" });
        toast("Shift removed", "Shift schedule updated", "info");
        loadShifts();
      } catch (err) { toast("Error", err.message, "alert"); }
    };
  });
}

$("#shift-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/shifts", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(Object.fromEntries(new FormData(e.target)))
    });
    toast("Shift assigned", "Doctor/Nurse shift assigned to patient", "success");
    e.target.notes.value = "";
    loadShifts();
  } catch (err) { toast("Shift error", err.message, "alert"); }
});

// ---------- ALERTS ----------
async function loadAlerts() {
  cachedAlerts = await api("/api/alerts");
  renderAlerts();
}

function renderAlerts() {
  const q = ($("#alert-search")?.value || "").trim().toLowerCase();
  const list = cachedAlerts.filter((a) => {
    if (alertFilter === "open" && a.acknowledged) return false;
    if (alertFilter === "ack" && !a.acknowledged) return false;
    return !q || a.patient_id.toLowerCase().includes(q) || a.message.toLowerCase().includes(q);
  });

  $("#t-alerts").innerHTML = list.map((a) => `
    <tr class="${a.acknowledged ? "" : "row-open-alert"}">
      <td class="tabular">${esc(a.ts)}</td>
      <td><span class="pc-id">${esc(a.patient_id)}</span></td>
      <td>${esc(a.message)}</td>
      <td class="text-end">${
        a.acknowledged
          ? `<span class="tag Normal">Acknowledged</span>`
          : (CAN_ACK
            ? `<button type="button" class="sm success btn-ack" data-id="${a.id}">Acknowledge</button>`
            : `<span class="tag Critical">Open</span>`)
      }</td>
    </tr>`).join("") || `<tr><td colspan="4" class="muted text-center py-3">No alerts</td></tr>`;

  document.querySelectorAll("#t-alerts .btn-ack").forEach((b) => { b.onclick = () => ackAlert(Number(b.dataset.id)); });
}

async function ackAlert(id) {
  try {
    await api(`/api/alerts/${id}/ack`, { method: "POST" });
    toast("Acknowledged", `Alert #${id} marked acknowledged`, "success");
    await Promise.all([loadAlerts(), checkAlertNotifications()]);
  } catch (e) { toast("Error", e.message, "alert"); }
}

document.querySelectorAll("#alert-filters .chip").forEach((b) => {
  b.onclick = () => {
    alertFilter = b.dataset.af;
    document.querySelectorAll("#alert-filters .chip").forEach((x) => x.classList.toggle("active", x === b));
    renderAlerts();
  };
});
$("#alert-search")?.addEventListener("input", renderAlerts);

// ---------- ACCESS LOGS ----------
async function loadLogs() {
  cachedLogs = await api("/api/blockchain/events?type=ACCESS");
  renderLogs();
}

function renderLogs() {
  const q = ($("#log-search")?.value || "").trim().toLowerCase();
  const list = cachedLogs.filter((e) => !q || e.description.toLowerCase().includes(q) || e.patient_id.toLowerCase().includes(q));
  if ($("#log-count")) $("#log-count").textContent = `${list.length} events`;
  $("#t-logs").innerHTML = list.map((e) => `
    <tr>
      <td class="tabular">${e.id}</td>
      <td><span class="pc-id">${esc(e.patient_id)}</span></td>
      <td>${esc(e.description)}</td>
      <td class="tabular">${esc(e.created_at)}</td>
    </tr>`).join("") || `<tr><td colspan="4" class="muted text-center py-3">No logs</td></tr>`;
}
$("#log-search")?.addEventListener("input", renderLogs);

// ---------- STAFF USERS & PENDING APPROVALS ----------
async function loadUsers() {
  const [usersList, regs, patientsList] = await Promise.all([
    api("/api/users"),
    api("/api/registrations"),
    api("/api/live")
  ]);
  cachedUsers = usersList;
  cachedPatients = patientsList;

  renderPatientPicker($("#user-add-patients-picker"));

  const pending = regs.filter((r) => r.status === "pending");
  const card = $("#pending-reg-card");
  if (card) {
    card.hidden = pending.length === 0;
    $("#t-pending-regs").innerHTML = pending.map((r) => `
      <tr>
        <td><b>${esc(r.username)}</b></td>
        <td>${esc(r.full_name)}</td>
        <td><span class="role-badge role-${esc(r.role)}">${esc(r.role)}</span></td>
        <td class="tabular">${esc(r.requested_at)}</td>
        <td>
          <div class="patient-dropdown-box">
            <button type="button" class="sm btn-toggle-reg-dd" data-id="${r.id}">Select patients (0) &#9662;</button>
            <div class="dropdown-menu-panel reg-dd-panel" data-id="${r.id}" hidden></div>
          </div>
        </td>
        <td class="text-end text-nowrap">
          <button type="button" class="sm success btn-approve-reg" data-id="${r.id}">Approve</button>
          <button type="button" class="sm danger btn-reject-reg" data-id="${r.id}">Reject</button>
        </td>
      </tr>`).join("");

    document.querySelectorAll(".reg-dd-panel").forEach((panel) => {
      renderPatientPicker(panel);
      panel.addEventListener("change", () => {
        const cnt = getCheckedValues(panel).length;
        const btn = document.querySelector(`.btn-toggle-reg-dd[data-id="${panel.dataset.id}"]`);
        if (btn) btn.innerHTML = `Select patients (${cnt}) &#9662;`;
      });
    });

    document.querySelectorAll(".btn-toggle-reg-dd").forEach((b) => {
      b.onclick = () => {
        const panel = document.querySelector(`.reg-dd-panel[data-id="${b.dataset.id}"]`);
        if (panel) panel.hidden = !panel.hidden;
      };
    });

    document.querySelectorAll(".btn-approve-reg").forEach((b) => {
      b.onclick = async () => {
        const id = Number(b.dataset.id);
        const panel = document.querySelector(`.reg-dd-panel[data-id="${id}"]`);
        const patients = getCheckedValues(panel);
        try {
          const res = await api(`/api/registrations/${id}/approve`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ patients })
          });
          toast("Account verified", `${res.username} is now active`, "success");
          await Promise.all([loadUsers(), checkPendingRegistrations()]);
        } catch (err) { toast("Approval failed", err.message, "alert"); }
      };
    });

    document.querySelectorAll(".btn-reject-reg").forEach((b) => {
      b.onclick = async () => {
        const id = Number(b.dataset.id);
        try {
          await api(`/api/registrations/${id}/reject`, { method: "POST" });
          toast("Request rejected", `Registration #${id} declined`, "info");
          await Promise.all([loadUsers(), checkPendingRegistrations()]);
        } catch (err) { toast("Error", err.message, "alert"); }
      };
    });
  }

  $("#t-users").innerHTML = cachedUsers.map((u) => `
    <tr>
      <td><b>${esc(u.username)}</b></td>
      <td>${esc(u.full_name)}</td>
      <td><span class="role-badge role-${esc(u.role)}">${esc(u.role)}</span></td>
      <td>${u.active ? `<span class="tag Normal">Active</span>` : `<span class="tag Critical">Disabled</span>`}</td>
      <td>${u.patients ? u.patients.split(",").map((p) => `<span class="pc-id me-1">${esc(p)}</span>`).join("") : `<span class="muted">${u.role === "Admin" ? "All" : "None"}</span>`}</td>
      <td class="text-end"><button type="button" class="sm btn-edit-user" data-u="${esc(u.username)}">Edit</button></td>
    </tr>`).join("");

  document.querySelectorAll("#t-users .btn-edit-user").forEach((b) => {
    b.onclick = () => openUserEditor(b.dataset.u);
  });
}

function openUserEditor(uname) {
  const u = cachedUsers.find((x) => x.username === uname);
  if (!u) return;
  const assigned = u.patients ? u.patients.split(",").map((s) => s.trim()).filter(Boolean) : [];
  openModal(`Edit staff — ${u.username}`, `
    <form id="edit-user-form" class="row g-2">
      <div class="col-md-6"><label class="field-label">Full name</label><input class="form-control form-control-sm" name="full_name" value="${esc(u.full_name)}" required></div>
      <div class="col-md-3"><label class="field-label">Role</label>
        <select class="form-select form-select-sm" name="role">
          <option ${u.role === "Doctor" ? "selected" : ""}>Doctor</option>
          <option ${u.role === "Nurse" ? "selected" : ""}>Nurse</option>
          <option ${u.role === "Admin" ? "selected" : ""}>Admin</option>
        </select>
      </div>
      <div class="col-md-3"><label class="field-label">Status</label>
        <select class="form-select form-select-sm" name="active">
          <option value="1" ${u.active ? "selected" : ""}>Active</option>
          <option value="0" ${!u.active ? "selected" : ""}>Disabled</option>
        </select>
      </div>
      <div class="col-md-7">
        <label class="field-label">Assigned registered patients</label>
        <div id="edit-user-patients-picker" class="multi-picker"></div>
      </div>
      <div class="col-md-5"><label class="field-label">New password (leave blank to keep)</label><input class="form-control form-control-sm" name="password" type="password"></div>
      <div class="col-12 d-flex justify-content-end gap-2 mt-2">
        <button type="button" class="btn-ghost" id="btn-cancel-user">Cancel</button>
        <button type="submit" class="btn-primary-sm">Save user</button>
      </div>
    </form>
  `);
  renderPatientPicker($("#edit-user-patients-picker"), assigned);
  $("#btn-cancel-user").onclick = closeModal;
  $("#edit-user-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const f = Object.fromEntries(new FormData(ev.target));
    f.active = f.active === "1";
    f.patients = getCheckedValues($("#edit-user-patients-picker"));
    if (!f.password) delete f.password;
    try {
      await api(`/api/users/${encodeURIComponent(uname)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(f)
      });
      toast("Updated", `Account ${uname} saved`, "success");
      closeModal();
      loadUsers();
    } catch (err) { toast("Error", err.message, "alert"); }
  };
}

const uf = $("#user-form");
if (uf) uf.onsubmit = async (e) => {
  e.preventDefault();
  const f = Object.fromEntries(new FormData(uf));
  f.patients = getCheckedValues($("#user-add-patients-picker"));
  try {
    await api("/api/users", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(f)
    });
    $("#user-msg").innerHTML = `<span class="ok">Added ${esc(f.username)}.</span>`;
    uf.reset();
    loadUsers();
  } catch (err) {
    $("#user-msg").innerHTML = `<span class="bad">${esc(err.message)}</span>`;
  }
};

// SSE Real-time push + low-frequency fallback
let sseDebounce = null;
function scheduleRefresh() {
  if (!liveEnabled || view === "users" || view === "history") return;
  clearTimeout(sseDebounce);
  sseDebounce = setTimeout(refresh, 150);
}

function startStream() {
  stopStream();
  if (!window.EventSource) return;
  sseSource = new EventSource("/api/stream");
  ["reading", "alert", "alert_ack", "note", "shift"].forEach((ev) => {
    sseSource.addEventListener(ev, scheduleRefresh);
  });
  sseSource.addEventListener("registration", checkPendingRegistrations);
}

function stopStream() {
  if (sseSource) {
    sseSource.close();
    sseSource = null;
  }
}

async function refresh() {
  if (pollingBusy) return;
  pollingBusy = true;
  try {
    const loaders = {
      dashboard: loadDashboard,
      patients: loadPatients,
      history: loadPatientHistoryTab,
      shifts: loadShifts,
      alerts: loadAlerts,
      logs: loadLogs,
      users: loadUsers
    };
    await Promise.all([
      loaders[view] ? loaders[view]() : Promise.resolve(),
      checkAlertNotifications(),
      checkPendingRegistrations()
    ]);
  } catch { /* handled by api() */ }
  finally {
    pollingBusy = false;
  }
}

refresh();
startStream();
setInterval(() => {
  if (liveEnabled && view !== "users" && view !== "history") refresh();
}, 10000);
