"use strict";
/*
 * Tsunagi demo page logic. No framework, no bundler, no CDN.
 *
 * Capture (Phase A): continuous raw PCM via an AudioWorklet (vad-worklet.js);
 * assembled utterances are resampled cleanly to 16kHz via OfflineAudioContext
 * and encoded to 16-bit WAV.
 *
 * Interaction (Phase B): hands-free by default — energy VAD detects when the
 * caller starts/stops speaking and auto-sends. Silence handling re-prompts and
 * then ends the call. Push-to-talk (PTT) is kept as a fallback via the mode
 * toggle. The mic is muted while the agent (or filler/re-prompt) is speaking.
 *
 * Thresholds/timeouts (below) need real-mic tuning — see Phase F in
 * docs/plan/21_HANDSFREE_AND_STATS_PLAN.md.
 */

const JPY_RATE = 155;
const TARGET_RATE = 16000;
const TRACE_STAGGER_MS = 280;

// ---- VAD tunables (Phase F: tune on real hardware) ----
const FRAME_MS = 20;            // worklet chunk size
const CALIBRATION_MS = 600;     // ambient-noise sampling at call start
const NOISE_MARGIN = 3.0;       // speech threshold = noiseFloor * this
const SILENCE_MARGIN = 1.6;     // silence threshold = noiseFloor * this
const MIN_SPEECH_RMS = 0.012;   // absolute floor so silence never triggers
const SPEECH_START_MS = 200;    // sustained energy to open an utterance
const END_SILENCE_MS = 1300;    // trailing silence that ends an utterance
const END_KEEP_MS = 300;        // trailing silence retained (rest is trimmed)
const PRE_ROLL_MS = 400;        // audio kept before onset (avoid clipping)
const MIN_UTTERANCE_MS = 350;   // ignore shorter blips
const NO_INPUT_MS = 10000;      // silence before a re-prompt
const MAX_REPROMPTS = 2;        // re-prompts before ending the call
const INTERJECT_MAX_MS = 8000;  // cap on speech captured while the agent "thinks"

const FILLER_AUDIO = new Audio("/audio/filler.wav");
FILLER_AUDIO.preload = "auto";
const REPROMPT_AUDIO = new Audio("/audio/reprompt.wav");
REPROMPT_AUDIO.preload = "auto";

const $ = (id) => document.getElementById(id);
const els = {
  status: $("callStatus"), callId: $("callId"), banner: $("banner"),
  transcript: $("transcript"), trace: $("trace"),
  costYen: $("costYen"), costUsd: $("costUsd"),
  turnCount: $("turnCount"), elapsed: $("elapsed"),
  rightPanels: $("rightPanels"), operatorCard: $("operatorCard"),
  talk: $("talk"), meterBar: $("meterBar"), end: $("end"), reset: $("reset"),
  modeToggle: $("modeToggle"), player: $("player"),
};

const state = {
  callId: null, turnCount: 0, startMs: 0, timer: null,
  stream: null, audioCtx: null, worklet: null, srcRate: 48000,
  mode: "handsfree",           // "handsfree" | "ptt"
  callActive: false, ended: false, busy: false, agentPlaying: false,
  // capture
  collecting: false, utterance: [],
  // vad
  vadState: "idle",            // idle | listening | speaking | processing
  calibrating: false, calibSum: 0, calibN: 0,
  noiseFloor: 0, speechThr: MIN_SPEECH_RMS, silenceThr: MIN_SPEECH_RMS * 0.5,
  voicedMs: 0, silenceMs: 0,
  preroll: [], prerollSamples: 0,
  noInputTimer: null, repromptCount: 0, handoffOffered: false,
  // speech captured while busy (server round-trip, before the reply plays) —
  // otherwise silently dropped by the vadFrame() early-return below.
  interject: [], interjectMs: 0, interjectArmed: false,
  interjectVoicedMs: 0, interjectPending: [],
};

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const isHF = () => state.mode === "handsfree";

// ---- lifecycle ----------------------------------------------------------

function initIdle() {
  state.callActive = false; state.ended = false; state.vadState = "idle";
  clearError();
  els.operatorCard.classList.add("hidden");
  els.rightPanels.classList.remove("hidden");
  els.reset.classList.add("hidden");
  els.end.disabled = false;
  els.talk.disabled = false;
  els.talk.classList.remove("recording", "thinking");
  els.talk.textContent = "通話開始";
  setStatus("idle", "待機中");
  els.turnCount.textContent = "0";
  updateCost(0);
}

// Fixed, pre-recorded phrases played automatically at the edges of a call —
// admin-authored in /settings ("this call may be recorded" etc), not
// something the AI generates. Fetch failures / an empty queue are silent —
// this is a nice-to-have, never worth blocking or erroring the call over.
async function playAnnouncementQueue(slot) {
  // No state.ended check inside the loop: this same function plays BOTH the
  // pre_listen queue (where ended could become true mid-playback if the call
  // gets aborted) AND the closing queue (called only AFTER state.ended is
  // already set — checking it there would always skip the whole queue).
  // Callers check state.ended themselves after this returns, if it matters.
  try {
    const r = await fetch("/api/announcements/" + encodeURIComponent(slot));
    if (!r.ok) return;
    const { phrases } = await r.json();
    for (const p of phrases) {
      await playAudioUrlAndWait(p.audio_url);
    }
  } catch (_) {
    // announcements are best-effort; never surface this as a call-blocking error
  }
}

function playAudioUrlAndWait(url) {
  return new Promise((resolve) => {
    const audio = new Audio(url);
    audio.onended = resolve;
    audio.onerror = resolve;
    audio.play().catch(resolve);
  });
}

async function startCall() {
  if (state.callActive) return;
  try {
    await ensureMic();
  } catch (e) {
    showError("マイクにアクセスできません: " + e.message);
    return;
  }
  if (state.audioCtx.state === "suspended") await state.audioCtx.resume();
  await newCall();
  if (state.ended) return;
  state.callActive = true;
  state.repromptCount = 0;
  state.handoffOffered = false;
  await playAnnouncementQueue("pre_listen");
  if (state.ended) return;
  if (isHF()) {
    beginCalibration();
  } else {
    els.talk.textContent = "押して話す（スペース）";
  }
}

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
    if (r.status === 503) {
      showError("現在システムが混み合っております。しばらくしてから再度お試しください。");
      state.ended = true;
      return;
    }
    if (!r.ok) throw new Error("HTTP " + r.status);
    const d = await r.json();
    state.callId = d.call_id;
    els.callId.textContent = d.call_id.slice(0, 8);
    setStatus("live", "通話中");
    startTimer();
  } catch (e) {
    showError("通話を開始できませんでした: " + e.message);
    state.ended = true;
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

// ---- microphone + capture (AudioWorklet PCM) ---------------------------

async function ensureMic() {
  if (state.audioCtx) return;
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    throw new Error(
      "マイクAPIが利用できません。HTTPSまたは http://localhost でアクセスしてください（http://IPアドレス では動作しません）。"
    );
  }
  state.stream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  state.audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  state.srcRate = state.audioCtx.sampleRate;
  await state.audioCtx.audioWorklet.addModule("/js/vad-worklet.js");
  const src = state.audioCtx.createMediaStreamSource(state.stream);
  state.worklet = new AudioWorkletNode(state.audioCtx, "capture-processor");
  src.connect(state.worklet);
  const sink = state.audioCtx.createGain();
  sink.gain.value = 0;            // keep the node pulled without emitting sound
  state.worklet.connect(sink).connect(state.audioCtx.destination);
  state.worklet.port.onmessage = (e) => onFrame(e.data);
}

function onFrame({ rms, frame }) {
  els.meterBar.style.width = Math.min(100, rms * 400) + "%";  // Phase F: tune scale
  if (isHF()) vadFrame(rms, frame);
  else if (state.collecting) state.utterance.push(frame);
}

// ---- voice-activity detection (hands-free) ------------------------------

function vadFrame(rms, frame) {
  if (!state.callActive || state.ended) return;
  // Real audio (reply / re-prompt) may be coming out of the speakers here —
  // stay muted to avoid the mic picking up the agent's own voice.
  if (state.agentPlaying) return;
  // Server round-trip (filler clip + ASR/intent/guard/retrieve/reply/TTS):
  // nothing but a short filler plays here, so it's safe to keep listening —
  // otherwise anything the caller adds/corrects in this window is lost
  // before it's ever sent anywhere.
  if (state.busy) { interjectFrame(rms, frame); return; }
  pushPreroll(frame);

  if (state.calibrating) {
    state.calibSum += rms; state.calibN += 1;
    if (state.calibN * FRAME_MS >= CALIBRATION_MS) finishCalibration();
    return;
  }
  if (state.vadState === "listening") {
    if (rms > state.speechThr) {
      state.voicedMs += FRAME_MS;
      if (state.voicedMs >= SPEECH_START_MS) startSpeaking();
    } else {
      state.voicedMs = 0;
    }
  } else if (state.vadState === "speaking") {
    state.utterance.push(frame);
    if (rms > state.silenceThr) state.silenceMs = 0;
    else {
      state.silenceMs += FRAME_MS;
      if (state.silenceMs >= END_SILENCE_MS) endSpeaking();
    }
  }
}

function pushPreroll(frame) {
  state.preroll.push(frame);
  state.prerollSamples += frame.length;
  const maxSamples = (PRE_ROLL_MS / 1000) * state.srcRate;
  while (state.prerollSamples > maxSamples && state.preroll.length > 1) {
    state.prerollSamples -= state.preroll.shift().length;
  }
}

// The pre-roll ring MUST be emptied between utterances: it is a rolling window,
// so anything left over is the tail of the PREVIOUS sentence and would be
// prepended to the next recording (feeding the ASR spurious leading audio).
function clearPreroll() {
  state.preroll = [];
  state.prerollSamples = 0;
}

// Speech during the busy (thinking) window: require the same sustained
// voiced-energy onset as normal listening (avoids a false trigger off the
// filler clip's own echo or line noise) before frames start accumulating.
function interjectFrame(rms, frame) {
  if (state.interjectArmed) {
    if (state.interjectMs < INTERJECT_MAX_MS) {
      state.interject.push(frame);
      state.interjectMs += FRAME_MS;
    }
    return;
  }
  if (rms > state.speechThr) {
    state.interjectPending.push(frame);
    state.interjectVoicedMs += FRAME_MS;
    if (state.interjectVoicedMs >= SPEECH_START_MS) {
      state.interjectArmed = true;
      state.interject = state.interjectPending;
      state.interjectMs = state.interjectVoicedMs;
      state.interjectPending = [];
    }
  } else {
    state.interjectVoicedMs = 0;
    state.interjectPending = [];
  }
}

function clearInterject() {
  state.interject = []; state.interjectMs = 0; state.interjectArmed = false;
  state.interjectVoicedMs = 0; state.interjectPending = [];
}

function beginCalibration() {
  clearInterject();
  state.calibrating = true; state.calibSum = 0; state.calibN = 0;
  setStatus("live", "マイク調整中…");
  els.talk.textContent = "マイク調整中…";
}

function finishCalibration() {
  state.calibrating = false;
  const floor = state.calibN ? state.calibSum / state.calibN : 0;
  state.noiseFloor = floor;
  state.speechThr = Math.max(MIN_SPEECH_RMS, floor * NOISE_MARGIN);
  state.silenceThr = Math.max(MIN_SPEECH_RMS * 0.5, floor * SILENCE_MARGIN);
  startListening();
}

function startListening() {
  if (!state.callActive || state.ended) return;
  if (state.interjectMs >= MIN_UTTERANCE_MS) {
    // The caller was already talking while the agent was thinking/replying —
    // treat it as the start of this utterance instead of dropping it.
    state.vadState = "speaking";
    state.utterance = state.interject.slice();
    state.voicedMs = 0; state.silenceMs = 0;
    clearInterject();
    clearPreroll();
    els.talk.classList.remove("thinking");
    els.talk.classList.add("recording");
    hfLabel("録音中…");
    cancelNoInputTimer();
    return;
  }
  clearInterject();
  state.vadState = "listening";
  state.voicedMs = 0; state.silenceMs = 0;
  clearPreroll();               // never carry the previous utterance's tail over
  els.talk.classList.remove("recording", "thinking");
  setStatus("live", "通話中");
  hfLabel("お話しください");
  startNoInputTimer();
}

function startSpeaking() {
  cancelNoInputTimer();
  state.vadState = "speaking";
  state.silenceMs = 0;
  state.utterance = state.preroll.slice();   // seed with pre-roll (onset intact)
  clearPreroll();
  els.talk.classList.add("recording");
  hfLabel("録音中…");
}

async function endSpeaking() {
  state.vadState = "processing";
  els.talk.classList.remove("recording");
  els.meterBar.style.width = "0%";
  clearPreroll();
  // Drop most of the trailing silence that ended the utterance — gemini tends to
  // "complete" empty audio, so don't hand it a second of nothing.
  await finishUtterance(END_SILENCE_MS - END_KEEP_MS);
}

// ---- silence handling (re-prompt, then end) -----------------------------

function startNoInputTimer() {
  cancelNoInputTimer();
  state.noInputTimer = setTimeout(onNoInput, NO_INPUT_MS);
}
function cancelNoInputTimer() {
  if (state.noInputTimer) { clearTimeout(state.noInputTimer); state.noInputTimer = null; }
}
async function onNoInput() {
  if (!state.callActive || state.ended || state.vadState !== "listening") return;
  if (state.handoffOffered) {
    // The AI already explicitly asked "anything else? you can wait on the
    // line or hang up, we'll call back either way" — silence here is
    // itself a valid answer, not a reason to loop "are you still there?"
    // reprompts. The escalation ticket is already complete, so no extra
    // server round-trip is needed — just close out.
    showOutcomeAlert(true);
    await endCall();
    return;
  }
  state.repromptCount += 1;
  if (state.repromptCount > MAX_REPROMPTS) { await endCall(); return; }
  state.agentPlaying = true;
  hfLabel("応答中…");
  REPROMPT_AUDIO.currentTime = 0;
  REPROMPT_AUDIO.onended = () => { REPROMPT_AUDIO.onended = null; agentDone(); };
  REPROMPT_AUDIO.play().catch(() => agentDone());
}

// ---- push-to-talk (fallback) --------------------------------------------

async function startRec() {
  if (state.mode !== "ptt" || !state.callActive || state.busy || state.collecting || state.ended) return;
  clearError();
  state.utterance = [];
  state.collecting = true;
  els.talk.classList.add("recording");
  els.talk.textContent = "録音中…（離すと送信）";
}

async function stopRec() {
  if (!state.collecting) return;
  state.collecting = false;
  els.meterBar.style.width = "0%";
  els.talk.classList.remove("recording");
  await finishUtterance();
}

// ---- utterance -> clean 16-bit mono 16kHz WAV -> send -------------------

async function finishUtterance(trimTrailingMs = 0) {
  const frames = state.utterance;
  state.utterance = [];
  const total = frames.reduce((n, f) => n + f.length, 0);
  const durationMs = (total / state.srcRate) * 1000;
  if (total === 0 || durationMs < MIN_UTTERANCE_MS) {
    if (isHF()) startListening();     // too short — keep listening
    return;
  }
  clearInterject();   // fresh start for this turn's busy/thinking window
  setBusy(true);
  playFiller();
  try {
    let pcm = concatFrames(frames, total);
    const trim = Math.round((trimTrailingMs / 1000) * state.srcRate);
    if (trim > 0 && pcm.length - trim > 0) pcm = pcm.subarray(0, pcm.length - trim);
    const resampled = await resampleTo(pcm, state.srcRate, TARGET_RATE);
    await sendTurn(encodeWav(resampled, TARGET_RATE));
  } catch (e) {
    showError("送信に失敗しました: " + e.message);
    if (isHF() && !state.ended) startListening();
  } finally {
    setBusy(false);
  }
}

function concatFrames(frames, total) {
  const out = new Float32Array(total);
  let o = 0;
  for (const f of frames) { out.set(f, o); o += f.length; }
  return out;
}

async function resampleTo(float32, srcRate, dstRate) {
  if (!float32.length || srcRate === dstRate) return float32;
  const len = Math.max(1, Math.round((float32.length * dstRate) / srcRate));
  const off = new OfflineAudioContext(1, len, dstRate);
  const buf = off.createBuffer(1, float32.length, srcRate);
  buf.copyToChannel(float32, 0);
  const s = off.createBufferSource();
  s.buffer = buf;
  s.connect(off.destination);
  s.start();
  const rendered = await off.startRendering();
  return rendered.getChannelData(0);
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
  await renderTurn(await r.json());
}

async function renderTurn(d) {
  if (d.transcript) addBubble("caller", d.transcript, d.intent, false, false);
  addBubble("agent", d.reply_text, null, d.escalated, d.blocked);
  state.turnCount++;
  els.turnCount.textContent = String(state.turnCount);

  playAudio(d.reply_audio_b64);
  await appendTrace(d.trace);          // staggered so the pipeline is legible
  updateCost(d.call_cost_usd, true);

  if (d.ended) {
    // Budget cap / outside business hours / caller explicitly asked to end
    // the call / handed off to a human (see awaiting_operator). Previously
    // this just froze the UI without ever calling /api/call/{id}/end — the
    // briefing/outcome never got generated and the call silently never
    // showed up in the operator board or /calls.html. endCall() does the
    // full, correct close-out (briefing, outcome, closing announcement
    // queue), same as the manual 終了 button.
    showOutcomeAlert(d.awaiting_operator);
    await endCall();
  } else {
    // Set once escalation info is complete and the AI has explicitly asked
    // "anything else? you can wait or hang up, we'll call back either way"
    // — lets onNoInput() skip the normal reprompt loop afterward, since
    // silence at that point is itself a valid answer, not a reason to keep
    // asking "are you still there?".
    state.handoffOffered = !!d.offering_handoff;
  }
}

function showOutcomeAlert(awaitingOperator) {
  if (awaitingOperator) {
    showNotice(
      "担当者にお繋ぎしております。折り返しご連絡いたしますので、このままお待ちいただくか、お電話をお切りください。",
      "info",
    );
  } else {
    showNotice("通話を終了しました。ご利用ありがとうございました。", "success");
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

// ---- audio playback (mic is muted while the agent speaks) --------------

function playFiller() {
  try { FILLER_AUDIO.currentTime = 0; FILLER_AUDIO.play().catch(() => {}); } catch (_) {}
}

function playAudio(b64) {
  FILLER_AUDIO.pause();   // reply is ready — stop the "please wait" clip
  if (!b64) { agentDone(); return; }
  state.agentPlaying = true;
  if (isHF()) hfLabel("応答中…");
  els.player.src = "data:audio/wav;base64," + b64;
  els.player.onended = agentDone;
  els.player.onerror = agentDone;
  els.player.play().catch(() => agentDone());
}

// Called when the agent (reply or re-prompt) finishes speaking.
function agentDone() {
  state.agentPlaying = false;
  els.player.onended = null; els.player.onerror = null;
  if (isHF() && state.callActive && !state.ended) startListening();
}

// ---- end call -> operator card -----------------------------------------

async function endCall() {
  if (!state.callId || state.ended) return;
  state.ended = true;
  state.collecting = false; state.vadState = "idle";
  cancelNoInputTimer();
  clearInterval(state.timer);
  setStatus("ended", "通話終了");
  els.talk.disabled = true;
  els.end.disabled = true;
  try {
    const r = await fetch(`/api/call/${state.callId}/end`, { method: "POST" });
    renderOperatorCard(await r.json());
  } catch (e) {
    showError("引き継ぎカードを生成できませんでした: " + e.message);
  }
  await playAnnouncementQueue("closing");
  els.reset.classList.remove("hidden");
}

async function resetCall() {
  state.ended = false;
  state.callActive = false;
  els.talk.disabled = false;
  await startCall();
}

function renderOperatorCard(b) {
  const u = (b.urgency || "").toLowerCase();
  const uClass = { high: "u-high", normal: "u-normal", low: "u-low", none: "u-none" }[u] || "u-none";
  const uLabel = { high: "高", normal: "中", low: "低", none: "データなし" }[u] || "—";
  const isStub = b.status === "stub";
  els.operatorCard.innerHTML = `
    <h2>オペレーター引き継ぎカード</h2>
    <div class="oc-row"><div class="oc-label">要約</div>
      <div class="oc-summary">${b.summary ? escapeHtml(b.summary) : "（要約は生成されませんでした）"}</div></div>
    <div class="oc-row" style="display:flex;gap:28px">
      <div><div class="oc-label">お名前</div><div class="oc-value">${b.caller_name ? escapeHtml(b.caller_name) : "—"}</div></div>
      <div><div class="oc-label">折り返し番号</div><div class="oc-value">${b.callback_phone ? escapeHtml(b.callback_phone) : "—"}</div></div>
      <div><div class="oc-label">緊急度</div><div class="oc-value"><span class="oc-urgency ${uClass}">${uLabel}</span></div></div>
      ${b.category ? `<div><div class="oc-label">分類</div><div class="oc-value">${escapeHtml(b.category)}</div></div>` : ""}
    </div>
    <div class="oc-row"><div class="oc-label">備考</div>
      <div class="oc-value">${b.notes ? escapeHtml(b.notes) : "—"}</div></div>
    ${isStub ? `<div class="oc-note">※ このカードはスタブです。</div>` : ""}`;
  els.rightPanels.classList.add("hidden");
  els.operatorCard.classList.remove("hidden");
}

// ---- helpers ------------------------------------------------------------

function setBusy(on) {
  state.busy = on;
  if (state.mode === "ptt") {
    els.talk.disabled = on;
    els.talk.classList.toggle("thinking", on);
    els.talk.textContent = on ? "考え中…" : "押して話す（スペース）";
  } else {
    els.talk.classList.toggle("thinking", on);
    if (on) hfLabel("考え中…");
  }
}
function hfLabel(t) { if (isHF()) els.talk.textContent = t; }
function setStatus(kind, text) {
  els.status.className = "status-" + kind;
  els.status.textContent = text;
}
// "error" is the base #banner look (unqualified) — only info/success get a modifier class.
const NOTICE_PREFIX = { error: "⚠ ", info: "ℹ ", success: "✅ " };
function showNotice(msg, kind = "error") {
  els.banner.textContent = (NOTICE_PREFIX[kind] || "") + msg;
  els.banner.classList.remove("hidden", "banner-info", "banner-success");
  if (kind !== "error") els.banner.classList.add("banner-" + kind);
}
function showError(msg) { showNotice(msg, "error"); }
function clearError() { els.banner.classList.add("hidden"); }
function escapeHtml(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function toggleMode() {
  state.mode = isHF() ? "ptt" : "handsfree";
  els.modeToggle.textContent = isHF() ? "🎙 ハンズフリー" : "✋ 手動";
  els.modeToggle.classList.toggle("mode-ptt", !isHF());
  if (!state.callActive || state.ended) {
    if (!state.callActive) els.talk.textContent = "通話開始";
    return;
  }
  // switching mid-call
  cancelNoInputTimer();
  clearInterject();
  state.collecting = false;
  els.talk.classList.remove("recording");
  if (isHF()) startListening();
  else { state.vadState = "idle"; els.talk.textContent = "押して話す（スペース）"; }
}

// ---- input wiring -------------------------------------------------------
// The talk control adapts: idle -> start call; hands-free -> live status;
// PTT -> hold to record.

function onTalkDown() {
  if (state.ended) return;
  if (!state.callActive) { startCall(); return; }
  if (state.mode === "ptt") startRec();
}
function onTalkUp() {
  if (state.mode === "ptt") stopRec();
}

els.talk.addEventListener("pointerdown", (e) => { e.preventDefault(); onTalkDown(); });
els.talk.addEventListener("pointerup", (e) => { e.preventDefault(); onTalkUp(); });
els.talk.addEventListener("pointerleave", () => onTalkUp());
window.addEventListener("keydown", (e) => {
  if (e.code === "Space" && !e.repeat && document.activeElement.tagName !== "BUTTON") {
    e.preventDefault(); onTalkDown();
  }
});
window.addEventListener("keyup", (e) => { if (e.code === "Space") { e.preventDefault(); onTalkUp(); } });
els.modeToggle.addEventListener("click", toggleMode);
els.end.addEventListener("click", endCall);
els.reset.addEventListener("click", resetCall);

// ---- system health banner (visible instead of only a console print) ----

const HEALTH_POLL_MS = 30000;
let healthDegraded = false;

async function pollHealth() {
  try {
    const r = await fetch("/api/health");
    const d = await r.json();
    const degraded = d.status === "degraded";
    if (degraded && !healthDegraded) {
      showError(`⚠ システムに問題が発生している可能性があります（直近${d.recent_errors}件のエラー）。新規の通話開始が制限される場合があります。`);
    } else if (!degraded && healthDegraded) {
      clearError();
    }
    healthDegraded = degraded;
  } catch (_) {
    // health poll itself failing isn't worth alarming the user over
  }
}

initIdle();
pollHealth();
setInterval(pollHealth, HEALTH_POLL_MS);
