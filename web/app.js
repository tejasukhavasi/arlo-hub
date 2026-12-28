// Arlo Monitor web app: camera grid (trigger interfaces), timeline, mode, live updates.
import { $, esc, api, toast } from "./util.js";
import { openLive, closeLive, initLive, snapNow } from "./live.js";
import { openCall, initCall } from "./call.js";

const state = { cameras: new Map(), events: [], filter: "all", oldest: null, loading: false };

// ---------- login ----------
function showLogin() { const d = $("#login"); if (!d.open) d.showModal(); }
window.addEventListener("arlomon:unauthorized", showLogin);
$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = await fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token: $("#token").value }) });
  if (res.ok) { $("#login").close(); boot(); } else { $("#login-err").hidden = false; }
});

// ---------- mode ----------
function renderMode(mode) {
  document.querySelectorAll(".mode button").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.mode === mode)));
}
document.querySelectorAll(".mode button").forEach((b) => b.addEventListener("click", async () => {
  renderMode(b.dataset.mode);
  const r = await api("/api/mode", { method: "PUT", body: JSON.stringify({ mode: b.dataset.mode }) });
  renderMode(r.mode);
  toast(`Mode: ${b.textContent}`);
}));

// ---------- cameras ----------
// Show the most recent image: the latest motion-alert thumbnail by default,
// unless an on-demand snapshot was taken more recently (newest wins).
function tileImage(c) {
  const tThumb = c.thumb_ts || 0, tSnap = c.snapshot_ts || 0;
  if (c.thumb_url && c.snapshot_url) return tSnap > tThumb ? c.snapshot_url : c.thumb_url;
  return c.thumb_url || c.snapshot_url || null;
}

function renderCameras() {
  const el = $("#cams");
  el.innerHTML = [...state.cameras.values()].map((c) => {
    const low = c.battery != null && c.battery <= 20;
    const paused = c.enabled === false;
    const img = tileImage(c);
    const sig = c.signal != null ? `<span class="sig">${"▮".repeat(c.signal)}${"▯".repeat(Math.max(0, 4 - c.signal))}</span>` : "";
    const bat = c.battery != null ? `<span class="${low ? "low" : ""}">${c.battery}%</span>` : "";
    return `<article class="cam ${c.online ? "" : "offline"} ${paused ? "paused" : ""}">
      <button class="img" data-live="${esc(c.id)}" style="background-image:${img ? `url('${esc(img)}')` : "none"}" aria-label="Live view of ${esc(c.name)}">
        <span class="play">▶</span>
        ${paused ? '<span class="badge">Paused</span>' : ""}
      </button>
      <div class="meta">
        <span class="namewrap">
          <button class="name" data-filter="cam:${esc(c.id)}">${esc(c.name)}</button>
          <button class="rename" data-rename="${esc(c.id)}" title="Rename camera" aria-label="Rename camera">✎</button>
        </span>
        <span class="stats">${bat}${sig}</span>
      </div>
      <div class="actions">
        <button data-live="${esc(c.id)}">Live</button>
        ${c.can_talk ? `<button data-call="${esc(c.id)}">Call</button>` : ""}
        <button class="icon" data-snap="${esc(c.id)}" title="Refresh snapshot" aria-label="Refresh snapshot">⟳</button>
        <button class="icon" data-toggle="${esc(c.id)}" title="${paused ? "Resume alerts" : "Pause (e.g. while charging)"}" aria-label="${paused ? "Resume camera" : "Pause camera"}">${paused ? "▶" : "⏸"}</button>
      </div>
    </article>`;
  }).join("");

  el.querySelectorAll("[data-live]").forEach((b) => b.addEventListener("click", () => {
    const c = state.cameras.get(b.dataset.live);
    openLive(b.dataset.live, c?.name || b.dataset.live, { talk: c?.can_talk ? openCall : null });
  }));
  el.querySelectorAll("[data-call]").forEach((b) => b.addEventListener("click", () => {
    const c = state.cameras.get(b.dataset.call);
    openCall(b.dataset.call, c?.name || b.dataset.call);
  }));
  el.querySelectorAll("[data-snap]").forEach((b) => b.addEventListener("click", async () => {
    b.classList.add("spin");
    const url = await snapNow(b.dataset.snap);
    b.classList.remove("spin");
    if (url) applySnapshot(b.dataset.snap, url);
  }));
  el.querySelectorAll("[data-toggle]").forEach((b) => b.addEventListener("click", async () => {
    const id = b.dataset.toggle, c = state.cameras.get(id);
    const enable = c?.enabled === false;   // currently paused -> resume
    try {
      const r = await api(`/api/cameras/${encodeURIComponent(id)}`, { method: "PUT", body: JSON.stringify({ enabled: enable }) });
      if (c) c.enabled = r.enabled;
      renderCameras();
      toast(r.enabled ? "Camera resumed" : "Camera paused — no alerts");
    } catch (e) { if (e.message !== "unauthorized") toast("Couldn't change camera", "warning"); }
  }));
  el.querySelectorAll(".name").forEach((b) => b.addEventListener("click", () => setFilter(`cam:${b.dataset.filter.slice(4)}`)));
  el.querySelectorAll("[data-rename]").forEach((b) => b.addEventListener("click", async () => {
    const id = b.dataset.rename, c = state.cameras.get(id);
    const name = prompt("Name this camera (e.g. Front Door):", c?.name || "");
    if (name === null) return;
    try {
      const r = await api(`/api/cameras/${encodeURIComponent(id)}`, { method: "PUT", body: JSON.stringify({ name }) });
      if (c) c.name = r.name;
      renderCameras();
      toast("Camera renamed");
    } catch (e) { if (e.message !== "unauthorized") toast("Rename failed", "warning"); }
  }));

  const f = $("#filters");
  f.querySelectorAll("[data-filter^='cam:']").forEach((x) => x.remove());
  for (const c of state.cameras.values()) {
    const b = document.createElement("button");
    b.className = "chip" + (state.filter === `cam:${c.id}` ? " on" : "");
    b.dataset.filter = `cam:${c.id}`; b.textContent = c.name;
    b.addEventListener("click", () => setFilter(b.dataset.filter));
    f.appendChild(b);
  }
}

function applySnapshot(id, url) {
  const c = state.cameras.get(id);
  if (c) { c.snapshot_url = url; c.snapshot_ts = Date.now() / 1000; renderCameras(); }
}

// ---------- timeline ----------
const dayFmt = new Intl.DateTimeFormat(undefined, { weekday: "long", month: "short", day: "numeric" });
const timeFmt = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit", second: "2-digit" });
const dayLabel = (ts) => {
  const d = new Date(ts * 1000), today = new Date(); const y = new Date(); y.setDate(today.getDate() - 1);
  if (d.toDateString() === today.toDateString()) return "Today";
  if (d.toDateString() === y.toDateString()) return "Yesterday";
  return dayFmt.format(d);
};
const camName = (id) => state.cameras.get(id)?.name || id;
const kindLabel = (e) => e.kind === "button" ? "doorbell" : e.kind;

function eventHTML(e, fresh = false) {
  const labels = e.labels?.length ? e.labels
    : e.kind === "motion" && e.clip_url ? ["nothing seen"] : [kindLabel(e)];
  return `<button class="ev ${esc(e.severity || "")} ${fresh ? "fresh" : ""}" data-id="${esc(e.id)}">
    <div class="thumb" style="background-image:${e.thumb_url ? `url('${esc(e.thumb_url)}')` : "none"}"></div>
    <div class="body"><div class="row"><span class="cam-name">${esc(camName(e.camera_id))}</span>
      <time>${timeFmt.format(new Date(e.ts * 1000))}</time></div>
      <div class="tags">${labels.map((l) => `<span class="tag ${esc(l)}">${esc(l)}</span>`).join("")}</div></div></button>`;
}

function visible(e) {
  if (state.filter === "alerts") return e.severity === "alert" || e.severity === "warning";
  if (state.filter.startsWith("cam:")) return e.camera_id === state.filter.slice(4);
  return true;
}

function renderTimeline(freshId) {
  const el = $("#timeline");
  let html = "", lastDay = null;
  for (const e of state.events.filter(visible)) {
    const d = dayLabel(e.ts);
    if (d !== lastDay) { html += `<h3 class="day">${esc(d)}</h3>`; lastDay = d; }
    html += eventHTML(e, e.id === freshId);
  }
  el.innerHTML = html;
  $("#empty").hidden = state.events.filter(visible).length > 0;
}
$("#timeline").addEventListener("click", (ev) => {
  const b = ev.target.closest(".ev"); if (b) location.hash = `event/${b.dataset.id}`;
});

function query() {
  const p = new URLSearchParams({ limit: "40" });
  if (state.filter === "alerts") p.set("alerts", "1");
  if (state.filter.startsWith("cam:")) p.set("camera", state.filter.slice(4));
  if (state.oldest) p.set("before", String(state.oldest));
  return p;
}
async function loadEvents(reset = false) {
  if (state.loading) return; state.loading = true;
  try {
    if (reset) { state.events = []; state.oldest = null; }
    const rows = await api(`/api/events?${query()}`);
    const seen = new Set(state.events.map((e) => e.id));
    state.events.push(...rows.filter((e) => !seen.has(e.id)));
    state.oldest = rows.length ? rows[rows.length - 1].ts : state.oldest;
    $("#more").hidden = rows.length < 40;
    renderTimeline();
  } finally { state.loading = false; }
}
$("#more").addEventListener("click", () => loadEvents());

function setFilter(f) {
  state.filter = f;
  document.querySelectorAll("#filters .chip").forEach((c) => c.classList.toggle("on", c.dataset.filter === f));
  loadEvents(true);
}
$("#filters").addEventListener("click", (e) => { const c = e.target.closest(".chip"); if (c && !c.dataset.filter.startsWith("cam:")) setFilter(c.dataset.filter); });

// ---------- event detail ----------
async function openEvent(id) {
  let e = state.events.find((x) => x.id === id);
  try { e = await api(`/api/events/${encodeURIComponent(id)}`); } catch { if (!e) return; }
  $("#d-title").textContent = `${camName(e.camera_id)} · ${kindLabel(e)}`;
  $("#d-sub").textContent = `${dayLabel(e.ts)}, ${timeFmt.format(new Date(e.ts * 1000))}`;
  const v = $("#d-video");
  v.poster = e.thumb_url || ""; v.src = e.clip_url || "";
  $("#d-player").hidden = !e.clip_url && !e.thumb_url;
  $("#d-boxes").innerHTML = (e.detections || []).map((d) => {
    const [x, y, w, h] = d.box;
    return `<div class="box ${esc(d.label)}" style="left:${x * 100}%;top:${y * 100}%;width:${w * 100}%;height:${h * 100}%"><span>${esc(d.label)}${d.label !== "motion" ? ` ${Math.round(d.confidence * 100)}%` : ""}</span></div>`;
  }).join("");
  $("#d-dets").innerHTML = (e.detections || []).map((d) => `<li>${esc(d.label)}${d.zone ? ` · ${esc(d.zone)}` : ""}</li>`).join("");
  $("#d-msg").textContent = e.clip_url ? "" : "No clip was recorded for this event.";
  const dlg = $("#detail"); if (!dlg.open) dlg.showModal();
  v.play().catch(() => {});
}
function closeEvent() { const v = $("#d-video"); v.pause(); v.removeAttribute("src"); v.load(); if ($("#detail").open) $("#detail").close(); }
$("#d-close").addEventListener("click", () => { history.replaceState(null, "", location.pathname); closeEvent(); });
$("#detail").addEventListener("close", () => { if (location.hash.startsWith("#event/")) history.replaceState(null, "", location.pathname); });
$("#d-video").addEventListener("play", () => { $("#d-boxes").style.opacity = "0"; });
$("#d-video").addEventListener("pause", () => { $("#d-boxes").style.opacity = "1"; });
function route() { const m = location.hash.match(/^#event\/(.+)$/); if (m) openEvent(m[1]); else closeEvent(); }
window.addEventListener("hashchange", route);

// ---------- live updates ----------
let es;
function connectLive() {
  es?.close();
  es = new EventSource("/api/live");
  es.onopen = () => $("#conn").classList.add("live");
  es.onerror = () => $("#conn").classList.remove("live");
  es.onmessage = (m) => {
    const msg = JSON.parse(m.data);
    if (msg.type === "hello" || msg.type === "mode") renderMode(msg.mode);
    if (msg.type === "camera") {
      const prev = state.cameras.get(msg.camera.id) || {};
      state.cameras.set(msg.camera.id, { ...prev, ...msg.camera }); renderCameras();
    }
    if (msg.type === "event") {
      state.events.unshift(msg.event);
      const cam = state.cameras.get(msg.event.camera_id);
      if (cam && msg.event.thumb_url) { cam.thumb_url = msg.event.thumb_url; cam.thumb_ts = msg.event.ts; renderCameras(); }
      renderTimeline(msg.event.id);
    }
    if (msg.type === "signal") toast(`${msg.signal.title}${msg.signal.message ? " — " + msg.signal.message : ""}`, msg.signal.severity);
  };
}

// ---------- diagnostics ----------
let diagLevel = "WARNING", diagTimer = null;
const diagFmt = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });
async function loadDiag() {
  try {
    const rows = await api(`/api/logs?level=${diagLevel}&limit=200`);
    const el = $("#diag-list");
    if (!rows.length) { el.innerHTML = `<li class="diag-empty">Nothing logged yet.</li>`; return; }
    el.innerHTML = rows.slice().reverse().map((r) => `
      <li class="diag-row ${esc(r.level.toLowerCase())}">
        <div class="meta2"><span class="lvl">${esc(r.level)}</span>
          <time>${esc(diagFmt.format(new Date(r.ts * 1000)))}</time>
          <span class="src">${esc(r.name.replace(/^arlomon\.?/, ""))}</span></div>
        <div class="msg">${esc(r.msg)}</div>
      </li>`).join("");
  } catch (e) { if (e.message !== "unauthorized") toast("Can't load logs", "warning"); }
}
function openDiag() {
  if (!$("#diag").open) $("#diag").showModal();
  loadDiag();
  clearInterval(diagTimer); diagTimer = setInterval(loadDiag, 4000);
}
function closeDiag() { clearInterval(diagTimer); diagTimer = null; if ($("#diag").open) $("#diag").close(); }
$("#diag-btn").addEventListener("click", openDiag);
$("#diag-close").addEventListener("click", closeDiag);
$("#diag").addEventListener("close", closeDiag);
$("#diag-refresh").addEventListener("click", loadDiag);
document.querySelectorAll("#diag .seg button").forEach((b) => b.addEventListener("click", () => {
  diagLevel = b.dataset.level;
  document.querySelectorAll("#diag .seg button").forEach((x) => x.classList.toggle("on", x === b));
  loadDiag();
}));

// ---------- boot ----------
async function boot() {
  try {
    const [cams, mode] = await Promise.all([api("/api/cameras"), api("/api/mode")]);
    state.cameras = new Map(cams.map((c) => [c.id, c]));
    renderMode(mode.mode); renderCameras();
    await loadEvents(true);
    connectLive(); route();
  } catch (e) { if (e.message !== "unauthorized") toast("Can't reach the server"); }
}

initLive({ onSnapshot: applySnapshot });
initCall();
document.addEventListener("visibilitychange", () => { if (!document.hidden && es?.readyState === 2) boot(); });
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
boot();
