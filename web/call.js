// Two-way audio ("Call"). Captures the phone/computer mic and streams raw PCM
// over a WebSocket; the backend transcodes to the camera's backchannel format.
// EXPERIMENTAL — see the backend notes. Audio-only by design (video alongside
// tends to break the audio on these cameras).
import { $, toast } from "./util.js";

let ws = null, ctx = null, stream = null, node = null, src = null, sink = null;
let muted = false, current = null;

function setViz(level) {
  const bars = $("#c-viz").children;
  for (let i = 0; i < bars.length; i++) {
    const h = Math.max(6, Math.min(28, level * 40 * (0.5 + Math.random())));
    bars[i].style.height = `${h}px`;
  }
}

export async function openCall(id, name) {
  current = { id, name };
  $("#c-title").textContent = name;
  $("#c-status").textContent = "Connecting…";
  $("#c-mute").disabled = true;
  muted = false;
  $("#c-mute").textContent = "Mute";
  const dlg = $("#call");
  if (!dlg.open) dlg.showModal();

  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
  } catch {
    $("#c-status").textContent = "Microphone permission was denied.";
    return;
  }

  ctx = new (window.AudioContext || window.webkitAudioContext)();
  if (ctx.state === "suspended") await ctx.resume();
  const rate = Math.round(ctx.sampleRate);

  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  ws = new WebSocket(`${proto}//${location.host}/api/cameras/${encodeURIComponent(id)}/talk`);
  ws.binaryType = "arraybuffer";
  ws.onopen = () => ws.send(JSON.stringify({ sample_rate: rate }));
  ws.onerror = () => { $("#c-status").textContent = "Connection error."; };
  ws.onclose = () => { if (current) $("#c-status").textContent = "Call ended."; };
  ws.onmessage = (m) => {
    let d; try { d = JSON.parse(m.data); } catch { return; }
    if (d.type === "ready") { startCapture(); $("#c-status").textContent = "Connected — speak now"; $("#c-mute").disabled = false; }
    if (d.type === "error") { $("#c-status").textContent = d.error; closeCall(); }
  };
}

function startCapture() {
  src = ctx.createMediaStreamSource(stream);
  node = ctx.createScriptProcessor(2048, 1, 1);
  sink = ctx.createGain();
  sink.gain.value = 0;                 // don't echo the mic back locally
  node.onaudioprocess = (e) => {
    if (muted || !ws || ws.readyState !== WebSocket.OPEN) return;
    const f = e.inputBuffer.getChannelData(0);
    const pcm = new Int16Array(f.length);
    let sum = 0;
    for (let i = 0; i < f.length; i++) {
      const s = Math.max(-1, Math.min(1, f[i]));
      pcm[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
      sum += s * s;
    }
    ws.send(pcm.buffer);
    setViz(Math.sqrt(sum / f.length));
  };
  src.connect(node);
  node.connect(sink);
  sink.connect(ctx.destination);
}

export function closeCall() {
  const id = current?.id;
  current = null;
  try { node && (node.onaudioprocess = null, node.disconnect()); } catch {}
  try { src && src.disconnect(); } catch {}
  try { sink && sink.disconnect(); } catch {}
  try { stream && stream.getTracks().forEach((t) => t.stop()); } catch {}
  try { ctx && ctx.close(); } catch {}
  node = src = sink = stream = ctx = null;
  if (ws) { try { ws.readyState === WebSocket.OPEN && ws.send(JSON.stringify({ type: "stop" })); ws.close(); } catch {} ws = null; }
  if ($("#call").open) $("#call").close();
}

export function initCall() {
  $("#c-close").addEventListener("click", closeCall);
  $("#call").addEventListener("close", closeCall);
  $("#c-hang").addEventListener("click", closeCall);
  $("#c-mute").addEventListener("click", () => {
    muted = !muted;
    $("#c-mute").textContent = muted ? "Unmute" : "Mute";
    $("#c-status").textContent = muted ? "Muted" : "Connected — speak now";
  });
}
