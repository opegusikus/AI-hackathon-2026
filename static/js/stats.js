"use strict";
/* Read-only cost dashboard. Renders GET /api/stats, auto-refreshes. */

const REFRESH_MS = 5000;
const $ = (id) => document.getElementById(id);
const $$ = (sel) => document.querySelectorAll(sel);

let mode = "current"; // persists across auto-refresh polls

const STAGE_COLORS = {
  guard: "var(--s-guard)", asr_intent: "var(--s-asr_intent)",
  transcribe: "var(--s-transcribe)", intent: "var(--s-intent)",
  retrieve: "var(--s-retrieve)", reply: "var(--s-reply)",
  tts: "var(--s-tts)", briefing: "var(--s-briefing)",
};

function badge(stage) {
  const c = STAGE_COLORS[stage] || "var(--ink-dim)";
  return `<span class="stage-pill" style="background:${c}">${stage}</span>`;
}

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"]/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

function renderKpis(d) {
  const t = d.totals || {};
  const calls = t.calls || 0;
  $("kpiCalls").textContent = calls.toLocaleString();
  $("kpiYen").textContent = "¥" + (t.jpy || 0).toFixed(2);
  $("kpiUsd").textContent = "$" + (t.usd || 0).toFixed(6);
  $("kpiPerCall").textContent = "¥" + (calls ? (t.jpy || 0) / calls : 0).toFixed(3);
}

function renderByStage(rows) {
  $("byStage").querySelector("tbody").innerHTML = (rows || []).map((r) => `
    <tr>
      <td>${badge(r.stage)}</td>
      <td class="mono model-cell">${esc(r.served_model || "—")}</td>
      <td class="num">${(r.calls || 0).toLocaleString()}</td>
      <td class="num">${(r.in_tok || 0).toLocaleString()}</td>
      <td class="num">${(r.out_tok || 0).toLocaleString()}</td>
      <td class="num strong">$${(r.usd || 0).toFixed(6)}</td>
      <td class="num dim">${r.avg_ms != null ? Math.round(r.avg_ms).toLocaleString() : "—"}</td>
    </tr>`).join("") || `<tr><td colspan="7" class="dim">データなし</td></tr>`;
}

function renderReasoning(rows) {
  $("reasoning").innerHTML = (rows || []).map((r) => {
    const pct = r.pct == null ? 0 : r.pct;
    const waste = pct >= 50;
    return `
      <div class="reason-row">
        <div class="reason-head">
          ${badge(r.stage)}
          <span class="mono dim">${esc(r.served_model || "—")}</span>
          <span class="reason-pct ${waste ? "hot" : ""}">${r.pct == null ? "—" : pct + "%"}</span>
        </div>
        <div class="reason-bar"><div class="reason-fill ${waste ? "hot" : ""}" style="width:${Math.min(100, pct)}%"></div></div>
        <div class="reason-sub dim">${(r.reasoning || 0).toLocaleString()} / ${(r.total_out || 0).toLocaleString()} 出力トークン</div>
      </div>`;
  }).join("") || `<div class="dim">データなし</div>`;
}

function renderPerCall(rows) {
  const label = { resolved: "解決", escalated: "引き継ぎ", abandoned: "切断" };
  $("perCall").querySelector("tbody").innerHTML = (rows || []).map((r) => `
    <tr>
      <td class="mono">${esc((r.id || "").slice(0, 8))}</td>
      <td class="num">${r.turn_count || 0}</td>
      <td>${r.outcome ? esc(label[r.outcome] || r.outcome) : "—"}</td>
      <td class="num dim">$${(r.usd || 0).toFixed(6)}</td>
      <td class="num strong">¥${(r.jpy || 0).toFixed(2)}</td>
    </tr>`).join("") || `<tr><td colspan="5" class="dim">データなし</td></tr>`;
}

function renderModeHints() {
  const suffix = mode === "current" ? "（現在のモデルのみ）" : "（全モデル）";
  $("byStage").closest(".panel").querySelector(".hint").textContent = "段階別・実測" + suffix;
  $("reasoning").closest(".panel").querySelector(".hint").textContent = "出力に占める推論の割合" + suffix;
}

function statsUrl() {
  const start = $("rangeStart").value;
  const end = $("rangeEnd").value;
  const params = new URLSearchParams();
  if (start) params.set("start", start);
  if (end) params.set("end", end);
  params.set("mode", mode);
  return `/api/stats?${params.toString()}`;
}

async function load() {
  try {
    const r = await fetch(statsUrl());
    if (!r.ok) throw new Error("HTTP " + r.status);
    const d = await r.json();
    renderKpis(d);
    renderByStage(d.by_stage);
    renderReasoning(d.reasoning_waste);
    renderPerCall(d.per_call);
    $("banner").classList.add("hidden");
    $("refreshed").textContent = "更新 " + new Date().toLocaleTimeString("ja-JP");
  } catch (e) {
    $("banner").textContent = "⚠ 統計を取得できませんでした: " + e.message;
    $("banner").classList.remove("hidden");
  }
}

$("rangeStart").addEventListener("change", load);
$("rangeEnd").addEventListener("change", load);
$("rangeApply").addEventListener("click", load);
$("rangeReset").addEventListener("click", () => {
  $("rangeStart").value = "";
  $("rangeEnd").value = "";
  load();
});

$("modeToggle").addEventListener("click", (e) => {
  const btn = e.target.closest(".mode-btn");
  if (!btn || btn.classList.contains("active")) return;
  mode = btn.dataset.mode;
  $$(".mode-btn").forEach((b) => {
    const on = b === btn;
    b.classList.toggle("active", on);
    b.setAttribute("aria-pressed", String(on));
  });
  renderModeHints();
  load();
});

renderModeHints();
load();
setInterval(load, REFRESH_MS);
