// On-demand live view. Tapping "Live" wakes the camera, the backend repackages
// its RTSP as HLS, and we play it here. iOS/Safari play HLS natively; other
// browsers load hls.js (vendored locally if present, otherwise from a CDN).
import { $, api, toast } from "./util.js";

const HLS_CDN = "https://cdn.jsdelivr.net/npm/hls.js@1.5.17/dist/hls.min.js";
let hls = null;            // active hls.js instance, if used
let keepalive = null;      // keepalive timer
let current = null;        // {id, name}
let onTalk = null;         // callback to hand off to a call

function nativeHls(video) {
  return video.canPlayType("application/vnd.apple.mpegurl") !== "";
}

async function loadHlsJs() {
  if (window.Hls) return window.Hls;
  for (const src of ["/vendor/hls.min.js", HLS_CDN]) {
    try {
      await new Promise((ok, no) => {
        const s = document.createElement("script");
        s.src = src; s.onload = ok; s.onerror = no;
        document.head.appendChild(s);
      });
      if (window.Hls) return window.Hls;
    } catch { /* try next */ }
  }
  return null;
}

function status(msg, spinning = true) {
  $("#l-status").textContent = msg;
  $("#l-spin").hidden = !spinning;
}

async function attach(video, url) {
  if (nativeHls(video)) {
    video.src = url;
    return true;
  }
  const Hls = await loadHlsJs();
  if (Hls && Hls.isSupported()) {
    hls = new Hls({ lowLatencyMode: true, backBufferLength: 10, xhrSetup: (x) => (x.withCredentials = true) });
    hls.loadSource(url);
    hls.attachMedia(video);
    hls.on(Hls.Events.ERROR, (_e, data) => {
      if (data.fatal) { status("Stream error — retrying…"); try { hls.recoverMediaError(); } catch {} }
    });
    return true;
  }
  // Last resort: let the browser try anyway.
  video.src = url;
  return true;
}

export async function openLive(id, name, { talk } = {}) {
  onTalk = talk || null;
  current = { id, name };
  const dlg = $("#live");
  const video = $("#l-video");
  $("#l-title").textContent = name;
  $("#l-sub").textContent = "Live";
  $("#l-call").hidden = !onTalk;
  status("Waking the camera…");
  video.poster = "";
  if (!dlg.open) dlg.showModal();

  let info;
  try {
    info = await api(`/api/cameras/${encodeURIComponent(id)}/live`, { method: "POST" });
  } catch (e) {
    if (e.message !== "unauthorized") status("Couldn't start the stream. The camera may be offline.", false);
    return;
  }
  status("Connecting to the stream…");
  await attach(video, info.hls);
  video.play().catch(() => {});
  video.addEventListener("playing", () => status("", false), { once: true });

  // Keepalive so the backend keeps the camera awake while we watch.
  const every = Math.max(10, Math.floor((info.expires_in || 45) / 2)) * 1000;
  clearInterval(keepalive);
  keepalive = setInterval(() => {
    api(`/api/cameras/${encodeURIComponent(id)}/live`, { method: "POST" }).catch(() => {});
  }, every);
}

export async function closeLive() {
  clearInterval(keepalive); keepalive = null;
  const video = $("#l-video");
  video.pause(); video.removeAttribute("src"); video.load();
  if (hls) { try { hls.destroy(); } catch {} hls = null; }
  const id = current?.id;
  current = null;
  if ($("#live").open) $("#live").close();
  if (id) api(`/api/cameras/${encodeURIComponent(id)}/live`, { method: "DELETE" }).catch(() => {});
}

export async function snapNow(id) {
  toast("Taking a snapshot…");
  try {
    const r = await api(`/api/cameras/${encodeURIComponent(id)}/snapshot`, { method: "POST" });
    return r.snapshot_url;
  } catch (e) {
    if (e.message !== "unauthorized") toast("Snapshot failed — camera may be asleep", "warning");
    return null;
  }
}

// Wire the live dialog's own controls once.
export function initLive({ onSnapshot }) {
  $("#l-close").addEventListener("click", closeLive);
  $("#live").addEventListener("close", closeLive);
  $("#l-snap").addEventListener("click", async () => {
    if (!current) return;
    const url = await snapNow(current.id);
    if (url && onSnapshot) onSnapshot(current.id, url);
  });
  $("#l-call").addEventListener("click", () => {
    if (current && onTalk) { const { id, name } = current; onTalk(id, name); }
  });
}
