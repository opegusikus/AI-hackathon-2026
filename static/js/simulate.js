"use strict";
/* AI-vs-AI test harness UI. Picks a scenario, runs it server-side (AI customer
 * -> SAPI TTS -> real /api/turn pipeline, looped), and renders each turn plus
 * the resulting operator handoff card. Dev/test tool, not the live call page. */

const $ = (id) => document.getElementById(id);
const URGENCY = { high: "高", normal: "中", low: "低", none: "データなし" };
const URGENCY_CLASS = { high: "u-high", normal: "u-normal", low: "u-low", none: "u-none" };

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function showError(msg) {
  const b = $("banner");
  b.textContent = msg;
  b.classList.remove("hidden");
}

async function loadScenarios() {
  try {
    const r = await fetch("/api/simulate/scenarios");
    if (r.status === 401) {
      showError("ログインが必要です。ログインしてから再度お試しください。");
      return;
    }
    if (!r.ok) throw new Error("HTTP " + r.status);
    const { scenarios } = await r.json();
    $("scenarioSelect").innerHTML = scenarios
      .map((s) => `<option value="${esc(s.key)}">${esc(s.title)}</option>`)
      .join("");
  } catch (e) {
    showError("シナリオ一覧を取得できませんでした: " + e.message);
  }
}

let currentJobId = null;
let pollTimer = null;

const STATUS_LABEL = {
  running: "実行中",
  done: "完了",
  error: "エラー",
  cancelled: "キャンセル済み",
};

function setRunning(running) {
  $("runBtn").disabled = running;
  $("scenarioSelect").disabled = running;
  $("cancelBtn")?.classList.toggle("hidden", !running);
}

async function runScenario() {
  const key = $("scenarioSelect").value;
  if (!key) return;
  setRunning(true);
  $("simStatus").textContent = "開始しています…";
  $("resultPanel").classList.add("hidden");

  try {
    const r = await fetch("/api/simulate/" + encodeURIComponent(key), { method: "POST" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    const { job_id } = await r.json();
    currentJobId = job_id;
    pollTimer = setInterval(pollJob, 2000);
    pollJob();
  } catch (e) {
    showError("シミュレーションを開始できませんでした: " + e.message);
    setRunning(false);
    $("simStatus").textContent = "";
  }
}

async function pollJob() {
  if (!currentJobId) return;
  try {
    const r = await fetch("/api/simulate/jobs/" + encodeURIComponent(currentJobId));
    if (!r.ok) throw new Error("HTTP " + r.status);
    const job = await r.json();

    if (job.turns && job.turns.length) render(job);

    if (job.status === "running") {
      $("simStatus").textContent = `${STATUS_LABEL.running}…（ターン${job.turns.length}まで完了。数十秒〜数分かかることがあります）`;
      return;
    }

    clearInterval(pollTimer);
    pollTimer = null;
    setRunning(false);
    if (job.status === "done") {
      $("simStatus").textContent = "";
    } else if (job.status === "cancelled") {
      $("simStatus").textContent = STATUS_LABEL.cancelled;
    } else {
      $("simStatus").textContent = "";
      showError("シミュレーションでエラーが発生しました: " + (job.error || "unknown"));
    }
    currentJobId = null;
  } catch (e) {
    clearInterval(pollTimer);
    pollTimer = null;
    setRunning(false);
    currentJobId = null;
    showError("進捗の取得に失敗しました: " + e.message);
  }
}

async function cancelScenario() {
  if (!currentJobId) return;
  const btn = $("cancelBtn");
  if (btn) btn.disabled = true;
  try {
    await fetch(`/api/simulate/jobs/${encodeURIComponent(currentJobId)}/cancel`, { method: "POST" });
  } catch (e) {
    showError("キャンセルに失敗しました: " + e.message);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function render(d) {
  $("resultTitle").textContent = `結果: ${d.title}`;

  const turns = (d.turns || []).map((t, i) => {
    const mismatch = t.customer_said.trim() !== t.heard_by_asr.trim();
    return `
    <div class="oc-card" style="margin-bottom:14px">
      <div class="oc-row"><div class="oc-label">#${i + 1} 顧客(AI)の発話</div>
        <div class="oc-value">${esc(t.customer_said)}</div></div>
      <div class="oc-row"><div class="oc-label">ASRが聞き取った文${mismatch ? ' <span class="tag escalated">⚠ 差異あり</span>' : ""}</div>
        <div class="oc-value">${esc(t.heard_by_asr)}</div></div>
      <div class="oc-row"><div class="oc-label">オペレーターの返答
          <span class="tag intent">${esc(t.intent || "")}</span>
          ${t.escalated ? '<span class="tag escalated">エスカレーション</span>' : ""}</div>
        <div class="oc-value">${esc(t.agent_reply)}</div></div>
    </div>`;
  }).join("");

  const b = d.briefing || {};
  const u = (b.urgency || "").toLowerCase();
  const uClass = URGENCY_CLASS[u] || "u-none";
  const uLabel = URGENCY[u] || "—";
  const card = `
    <div class="oc-card" style="margin-bottom:14px">
      <h3>オペレーター引き継ぎカード</h3>
      <div class="oc-row"><div class="oc-label">要約</div>
        <div class="oc-summary">${esc(b.summary || "—")}</div></div>
      <div class="oc-row" style="display:flex;gap:28px;flex-wrap:wrap">
        <div><div class="oc-label">お名前</div><div class="oc-value">${esc(b.caller_name || "—")}</div></div>
        <div><div class="oc-label">折り返し番号</div><div class="oc-value">${esc(b.callback_phone || "—")}</div></div>
        <div><div class="oc-label">緊急度</div><div class="oc-value"><span class="oc-urgency ${uClass}">${uLabel}</span></div></div>
        ${b.category ? `<div><div class="oc-label">分類</div><div class="oc-value">${esc(b.category)}</div></div>` : ""}
      </div>
      <div class="oc-row"><div class="oc-label">備考</div>
        <div class="oc-value">${esc(b.notes || "—")}</div></div>
    </div>`;

  $("resultBody").innerHTML = `
    ${card}
    <h3 class="sec">往復ごとの詳細</h3>
    ${turns || '<div class="dim">ターンがありませんでした</div>'}
    ${d.call_id ? `<div class="readonly-note">
      <a href="/pages/calls.html?id=${encodeURIComponent(d.call_id)}">🗂 この通話の完全な記録（モデルトレース含む）を履歴で見る →</a>
    </div>` : ""}`;
  $("resultPanel").classList.remove("hidden");
}

loadScenarios();
$("runBtn").addEventListener("click", runScenario);
$("cancelBtn")?.addEventListener("click", cancelScenario);
