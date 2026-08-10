"use strict";
/*
 * Tsunagi demo page logic. No framework, no bundler, no CDN.
 *
 * Capture: MediaRecorder records a WebM/Opus blob. Before sending we DECODE it
 * with AudioContext.decodeAudioData and RE-ENCODE to 16-bit mono 16kHz WAV, the
 * exact format proven in T-01. This sidesteps any "does OrcaRouter accept webm?"
 * uncertainty entirely — the backend always receives WAV.
 */

const JPY_RATE = 155;
const TARGET_RATE = 16000;
const TRACE_STAGGER_MS = 280;

// Pre-generated aizuchi (相槌) clip played the instant the caller releases the
// button, masking the pipeline latency — real call centres fill the pause rather
// than remove it. Zero tokens, zero added latency.
const FILLER_AUDIO = new Audio("/filler.wav");
FILLER_AUDIO.preload = "auto";

const $ = (id) => document.getElementById(id);
const els = {
  status: $("callStatus"), callId: $("callId"), banner: $("banner"),
  transcript: $("transcript"), trace: $("trace"),
  costYen: $("costYen"), costUsd: $("costUsd"),
  turnCount: $("turnCount"), elapsed: $("elapsed"),
  rightPanels: $("rightPanels"), operatorCard: $("operatorCard"),
  talk: $("talk"), meterBar: $("meterBar"), end: $("end"), reset: $("reset"),
  player: $("player"),
};

const state = {
  callId: null, turnCount: 0, startMs: 0, timer: null,
  stream: null, recorder: null, chunks: [],
  audioCtx: null, analyser: null, meterRAF: null,
  recording: false, busy: false, ended: false,
};

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---- lifecycle ----------------------------------------------------------

async function newCall() {
  clearError();
  els.operatorCard.classList.add("hidden");
  els.rightPanels.classList.remove("hidden");
  els.transcript.innerHTML = "";
  els.trace.innerHTML = "";
  state.turnCount = 0; state.ended = false;
  els.turnCount.textContent = "0";
  updateCost(0);
  els.reset.classList.add("hidden");
  els.end.disabled = false;

  try {
    const r = await fetch("/api/call", { method: "POST" });
    const d = await r.json();
    state.callId = d.call_id;
    els.callId.textContent = d.call_id.slice(0, 8);
    setStatus("live", "通話中");
    startTimer();
  } catch (e) {
    showError("通話を開始できませんでした: " + e.message);
  }
}

function startTimer() {
  state.startMs = Date.now();
  clearInterval(state.timer);
  state.timer = setInterval(() => {
    const s = Math.floor((Date.now() - state.startMs) / 1000);
    els.elapsed.textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
  }, 1000);
}

// ---- microphone + recording --------------------------------------------

async function ensureMic() {
  if (state.stream) return;
  state.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  state.audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  state.analyser = state.audioCtx.createAnalyser();
  state.analyser.fftSize = 512;
  state.audioCtx.createMediaStreamSource(state.stream).connect(state.analyser);
}

function animateMeter() {
  const buf = new Uint8Array(state.analyser.frequencyBinCount);
  const tick = () => {
    state.analyser.getByteTimeDomainData(buf);
    let peak = 0;
    for (const v of buf) peak = Math.max(peak, Math.abs(v - 128));
    els.meterBar.style.width = Math.min(100, (peak / 128) * 180) + "%";
    state.meterRAF = requestAnimationFrame(tick);
  };
  tick();
}

async function startRec() {
  if (state.busy || state.recording || state.ended) return;
  try {
    await ensureMic();
  } catch (e) {
    showError("マイクにアクセスできません: " + e.message);
    return;
  }
  clearError();
  state.chunks = [];
  state.recorder = new MediaRecorder(state.stream);
  state.recorder.ondataavailable = (ev) => { if (ev.data.size) state.chunks.push(ev.data); };
  state.recorder.onstop = onRecStop;
  state.recorder.start();
  state.recording = true;
  els.talk.classList.add("recording");
  els.talk.textContent = "録音中…（離すと送信）";
  animateMeter();
}

function stopRec() {
  if (!state.recording) return;
  state.recording = false;
  cancelAnimationFrame(state.meterRAF);
  els.meterBar.style.width = "0%";
  els.talk.classList.remove("recording");
  try { state.recorder.stop(); } catch (_) {}
}

async function onRecStop() {
  const blob = new Blob(state.chunks, { type: state.recorder.mimeType || "audio/webm" });
  if (!blob.size) return;
  setBusy(true);
  playFiller();   // immediate audio feedback while the turn is processed
  try {
    const wav = await toWav(blob);
    await sendTurn(wav);
  } catch (e) {
    showError("送信に失敗しました: " + e.message);
  } finally {
    setBusy(false);
  }
}

// ---- webm/opus blob -> 16-bit mono 16kHz WAV ---------------------------

async function toWav(blob) {
  const arrayBuf = await blob.arrayBuffer();
  const decoded = await state.audioCtx.decodeAudioData(arrayBuf);
  const mono = decoded.getChannelData(0);
  const down = downsample(mono, decoded.sampleRate, TARGET_RATE);
  return encodeWav(down, TARGET_RATE);
}

function downsample(input, inRate, outRate) {
  if (outRate >= inRate) return input;
  const ratio = inRate / outRate;
  const out = new Float32Array(Math.round(input.length / ratio));
  for (let i = 0; i < out.length; i++) out[i] = input[Math.floor(i * ratio)];
  return out;
}

function encodeWav(samples, rate) {
  const buf = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buf);
  const ws = (o, s) => { for (let i = 0; i < s.length; i++) view.setUint8(o + i, s.charCodeAt(i)); };
  ws(0, "RIFF"); view.setUint32(4, 36 + samples.length * 2, true); ws(8, "WAVE");
  ws(12, "fmt "); view.setUint32(16, 16, true); view.setUint16(20, 1, true);
  view.setUint16(22, 1, true); view.setUint32(24, rate, true);
  view.setUint32(28, rate * 2, true); view.setUint16(32, 2, true); view.setUint16(34, 16, true);
  ws(36, "data"); view.setUint32(40, samples.length * 2, true);
  let off = 44;
  for (let i = 0; i < samples.length; i++, off += 2) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(off, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return new Blob([view], { type: "audio/wav" });
}

// ---- send turn + render result -----------------------------------------

async function sendTurn(wavBlob) {
  const fd = new FormData();
  fd.append("call_id", state.callId);
  fd.append("audio", wavBlob, "turn.wav");
  const r = await fetch("/api/turn", { method: "POST", body: fd });
  if (!r.ok) throw new Error("HTTP " + r.status + " " + (await r.text()).slice(0, 120));
  const d = await r.json();
  await renderTurn(d);
}

async function renderTurn(d) {
  if (d.transcript) addBubble("caller", d.transcript, d.intent, false, false);
  addBubble("agent", d.reply_text, null, d.escalated, d.blocked);
  state.turnCount++;
  els.turnCount.textContent = String(state.turnCount);

  playAudio(d.reply_audio_b64);
  await appendTrace(d.trace);          // staggered so the pipeline is legible
  updateCost(d.call_cost_usd, true);

  if (d.ended) {   // budget cap reached -> call closes politely
    setStatus("ended", "通話終了");
    els.talk.disabled = true;
    els.end.disabled = true;
    els.reset.classList.remove("hidden");
  }
}

function addBubble(role, text, intent, escalated, blocked) {
  const b = document.createElement("div");
  b.className = "bubble " + role + (escalated ? " escalated" : "") + (blocked ? " blocked" : "");
  let tags = "";
  if (blocked) tags += `<span class="tag blocked">🛡 ブロック</span>`;
  else if (escalated) tags += `<span class="tag escalated">エスカレーション</span>`;
  if (intent) tags += `<span class="tag intent">${intent}</span>`;
  const ts = new Date().toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  b.innerHTML = `${tags ? `<div>${tags}</div>` : ""}${escapeHtml(text)}<span class="ts">${ts}</span>`;
  els.transcript.appendChild(b);
  els.transcript.scrollTop = els.transcript.scrollHeight;
}

async function appendTrace(trace) {
  for (const t of trace) {
    const row = document.createElement("div");
    row.className = "trace-row stage-" + t.stage;
    row.innerHTML =
      `<div class="tr-top">` +
        `<span class="badge">${t.stage}</span>` +
        `<span class="nums"><span class="ms">${t.ms} ms</span>` +
        `<span class="usd">$${Number(t.usd).toFixed(6)}</span></span>` +
      `</div>` +
      `<span class="model" title="${t.model}">${t.model}</span>`;
    els.trace.prepend(row);
    await sleep(TRACE_STAGGER_MS);
  }
}

function updateCost(usd, animate) {
  const yen = (usd || 0) * JPY_RATE;
  els.costYen.textContent = "¥" + yen.toFixed(2);
  els.costUsd.textContent = "$" + (usd || 0).toFixed(6);
  if (animate) {
    els.costYen.classList.remove("bump");
    void els.costYen.offsetWidth;   // reflow to restart the animation
    els.costYen.classList.add("bump");
  }
}

function playFiller() {
  try { FILLER_AUDIO.currentTime = 0; FILLER_AUDIO.play().catch(() => {}); } catch (_) {}
}

function playAudio(b64) {
  FILLER_AUDIO.pause();   // reply is ready — stop the "please wait" clip
  if (!b64) return;
  els.player.src = "data:audio/wav;base64," + b64;
  els.player.play().catch(() => {/* autoplay blocked; harmless for the demo */});
}

// ---- end call -> operator card -----------------------------------------

async function endCall() {
  if (!state.callId || state.ended) return;
  state.ended = true;
  stopRec();
  clearInterval(state.timer);
  setStatus("ended", "通話終了");
  els.end.disabled = true;
  try {
    const r = await fetch(`/api/call/${state.callId}/end`, { method: "POST" });
    renderOperatorCard(await r.json());
  } catch (e) {
    showError("引き継ぎカードを生成できませんでした: " + e.message);
  }
  els.reset.classList.remove("hidden");
}

function renderOperatorCard(b) {
  const u = (b.urgency || "").toLowerCase();
  const uClass = { high: "u-high", normal: "u-normal", low: "u-low" }[u] || "u-normal";
  const uLabel = { high: "高", normal: "中", low: "低" }[u] || "—";
  const facts = (b.key_facts && b.key_facts.length)
    ? `<ul class="oc-facts">${b.key_facts.map((f) => `<li>${escapeHtml(f)}</li>`).join("")}</ul>` : "—";
  const isStub = b.status === "stub";
  els.operatorCard.innerHTML = `
    <h2>オペレーター引き継ぎカード</h2>
    <div class="oc-row"><div class="oc-label">要約</div>
      <div class="oc-summary">${b.summary ? escapeHtml(b.summary) : "（要約は T-06 で生成されます）"}</div></div>
    <div class="oc-row" style="display:flex;gap:28px">
      <div><div class="oc-label">お名前</div><div class="oc-value">${b.caller_name || "—"}</div></div>
      <div><div class="oc-label">折り返し番号</div><div class="oc-value">${b.callback_phone || "—"}</div></div>
      <div><div class="oc-label">緊急度</div><div class="oc-value"><span class="oc-urgency ${uClass}">${uLabel}</span></div></div>
    </div>
    <div class="oc-row"><div class="oc-label">重要事項</div><div class="oc-value">${facts}</div></div>
    <div class="oc-row"><div class="oc-label">折り返し時の提案</div>
      <div class="oc-value">${b.suggested_reply ? escapeHtml(b.suggested_reply) : "—"}</div></div>
    ${isStub ? `<div class="oc-note">※ このカードはスタブです。実際の要約生成は T-06 で有効化されます。</div>` : ""}`;
  els.rightPanels.classList.add("hidden");
  els.operatorCard.classList.remove("hidden");
}

// ---- helpers ------------------------------------------------------------

function setBusy(on) {
  state.busy = on;
  els.talk.disabled = on;
  els.talk.classList.toggle("thinking", on);
  els.talk.textContent = on ? "考え中…" : "押して話す（スペース）";
}
function setStatus(kind, text) {
  els.status.className = "status-" + kind;
  els.status.textContent = text;
}
function showError(msg) { els.banner.textContent = "⚠ " + msg; els.banner.classList.remove("hidden"); }
function clearError() { els.banner.classList.add("hidden"); }
function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ---- input wiring (hold-to-talk: pointer + spacebar) --------------------

els.talk.addEventListener("pointerdown", (e) => { e.preventDefault(); startRec(); });
els.talk.addEventListener("pointerup", (e) => { e.preventDefault(); stopRec(); });
els.talk.addEventListener("pointerleave", () => stopRec());
window.addEventListener("keydown", (e) => {
  if (e.code === "Space" && !e.repeat && document.activeElement.tagName !== "BUTTON") { e.preventDefault(); startRec(); }
});
window.addEventListener("keyup", (e) => { if (e.code === "Space") { e.preventDefault(); stopRec(); } });
els.end.addEventListener("click", endCall);
els.reset.addEventListener("click", newCall);

newCall();
