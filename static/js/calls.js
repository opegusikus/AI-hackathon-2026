"use strict";
/* Read-only call history viewer. Reopen any past call: conversation, model
 * trace and handoff card. No microphone, no way to continue the conversation —
 * this is a record, not a live session. */

const $ = (id) => document.getElementById(id);
const OUTCOME = { resolved: "解決", escalated: "引き継ぎ", abandoned: "切断" };

let traceView = "list";       // "list" | "turn" | "total" — persists across call switches
let lastCallDetail = null;    // last-fetched /api/call/{id} response, so toggling re-renders without a refetch
let briefingOpen = false;     // 引き継ぎカード fold state — folded by default, reset per call
const TRACE_VIEWS = [
  { key: "list", label: "一覧" },
  { key: "turn", label: "ターン別" },
  { key: "total", label: "合計" },
];

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function jtime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return isNaN(d) ? "—" : d.toLocaleString("ja-JP", {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  });
}

// "08/13 17:01–17:02 (1分)" — start keeps the date (history spans many days,
// unlike the operator board's same-day tickets), end is time-only since a
// call never crosses midnight in practice.
function durationRangeLabel(startedAt, endedAt) {
  if (!startedAt) return "—";
  const start = new Date(startedAt);
  if (isNaN(start)) return "—";
  const startStr = start.toLocaleString("ja-JP", {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  });
  if (!endedAt) return startStr;
  const end = new Date(endedAt);
  if (isNaN(end)) return startStr;
  const secs = Math.max(0, Math.round((end - start) / 1000));
  const dur = secs < 60 ? `${secs}秒` : `${Math.round(secs / 60)}分`;
  const endStr = end.toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit" });
  return `${startStr}–${endStr} (${dur})`;
}

// ---- call list ----------------------------------------------------------

async function loadList(selectId) {
  try {
    const r = await fetch("/api/calls?limit=50");
    const { calls } = await r.json();
    $("callList").innerHTML = calls.length ? calls.map((c) => `
      <button class="call-item" data-id="${esc(c.id)}">
        <div class="ci-top">
          <span class="mono">${esc(c.id.slice(0, 8))}</span>
          ${c.channel === "simulation" ? `<span class="tag intent">🤖 AIテスト</span>` : ""}
          ${c.outcome ? `<span class="ci-outcome oc-${esc(c.outcome)}">${esc(OUTCOME[c.outcome] || c.outcome)}</span>` : ""}
        </div>
        <div class="ci-sum">${c.summary ? esc(c.summary.slice(0, 60)) : (c.caller_name ? esc(c.caller_name) + "様" : "（引き継ぎカードなし）")}</div>
        <div class="ci-meta dim">${durationRangeLabel(c.started_at, c.ended_at)} · ${c.turn_count || 0}ターン${c.category ? " · " + esc(c.category) : ""} · ¥${(c.jpy || 0).toFixed(2)}</div>
      </button>`).join("") : `<div class="dim">通話履歴がありません</div>`;

    for (const el of document.querySelectorAll(".call-item")) {
      el.addEventListener("click", () => selectCall(el.dataset.id));
    }
    if (selectId) selectCall(selectId);
  } catch (e) {
    showError("通話一覧を取得できませんでした: " + e.message);
  }
}

// ---- call detail (read-only) -------------------------------------------

async function selectCall(id) {
  for (const el of document.querySelectorAll(".call-item")) {
    el.classList.toggle("active", el.dataset.id === id);
  }
  history.replaceState(null, "", "?id=" + encodeURIComponent(id));
  try {
    const r = await fetch("/api/call/" + encodeURIComponent(id));
    if (!r.ok) throw new Error("HTTP " + r.status);
    const data = await r.json();
    lastCallDetail = data;
    briefingOpen = false;
    render(data);
  } catch (e) {
    showError("通話を取得できませんでした: " + e.message);
  }
}

// ---- モデルトレース: 3 views over the same `trace` array ------------------

function traceCard(t) {
  return `
    <div class="trace-row stage-${esc(t.stage)}">
      <div class="tr-top">
        <span class="badge">${esc(t.stage)}</span>
        <span class="nums"><span class="ms">${t.latency_ms != null ? t.latency_ms : "—"} ms</span>
        <span class="usd">$${(t.cost_usd || 0).toFixed(6)}</span></span>
      </div>
      <span class="model">${esc(t.requested_model || "")}${t.turn_index != null ? ` · turn ${t.turn_index}` : ""}</span>
    </div>`;
}

// Groups by turn_index, preserving array order (already chronological — see
// call_detail()'s "ORDER BY id" in app/analytics.py). Rows with no turn_index
// (the end-of-call briefing LLM call, plus the guard screen briefing.py runs
// on the full transcript before it) land together in one trailing group —
// both are genuinely NULL, not a special-cased stage check.
function buildTurnGroups(trace) {
  const groups = new Map();
  for (const t of trace) {
    const key = t.turn_index != null ? t.turn_index : "briefing";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(t);
  }
  return [...groups.entries()].map(([key, rows]) => `
    <div class="trace-group">
      <div class="trace-group-header">${key === "briefing" ? "引き継ぎ" : `ターン ${key}`}</div>
      <div class="trace-turn-cards">${rows.map(traceCard).join("")}</div>
    </div>`).join("");
}

// Combines cost + latency into one card per (stage, model) used in this call
// — a per-call mirror of the 統計 page's コストの内訳 breakdown.
function buildTraceTotals(trace) {
  const groups = new Map();
  for (const t of trace) {
    const model = t.served_model || t.requested_model || "";
    const key = t.stage + " " + model;
    if (!groups.has(key)) groups.set(key, { stage: t.stage, model, count: 0, usd: 0, ms: 0 });
    const g = groups.get(key);
    g.count += 1;
    g.usd += t.cost_usd || 0;
    g.ms += t.latency_ms || 0;
  }
  return [...groups.values()]
    .sort((a, b) => b.usd - a.usd)
    .map((g) => `
      <div class="trace-row trace-total-row stage-${esc(g.stage)}">
        <div class="tr-top">
          <span class="badge">${esc(g.stage)}</span><span class="count">×${g.count}</span>
          <span class="nums"><span class="ms">${g.ms.toLocaleString()} ms</span>
          <span class="usd">$${g.usd.toFixed(6)}</span></span>
        </div>
        <span class="model">${esc(g.model)}</span>
      </div>`).join("");
}

function buildTrace(trace) {
  if (!trace || !trace.length) return "";
  if (traceView === "turn") return buildTurnGroups(trace);
  if (traceView === "total") return buildTraceTotals(trace);
  return trace.map(traceCard).join("");
}

function render(d) {
  const c = d.call || {};
  $("detailTitle").innerHTML =
    `通話 <span class="mono">${esc((c.id || "").slice(0, 8))}</span> ` +
    `<span class="hint">${durationRangeLabel(c.started_at, c.ended_at)} · ${c.turn_count || 0}ターン · ` +
    `¥${(c.jpy || 0).toFixed(2)} ($${(c.total_cost_usd || 0).toFixed(6)})</span>`;

  const turns = (d.turns || []).map((t) => {
    const caller = t.caller_text
      ? `<div class="bubble caller">
           ${t.intent ? `<div><span class="tag intent">${esc(t.intent)}</span></div>` : ""}
           ${esc(t.caller_text)}<span class="ts">#${t.turn_index}</span></div>`
      : "";
    const agent = t.agent_text
      ? `<div class="bubble agent${t.escalated ? " escalated" : ""}">
           ${t.escalated ? `<div><span class="tag escalated">エスカレーション</span></div>` : ""}
           ${esc(t.agent_text)}<span class="ts">${jtime(t.created_at)}</span></div>`
      : "";
    return caller + agent;
  }).join("");

  const trace = buildTrace(d.trace);
  const traceToggle = TRACE_VIEWS.map((v) =>
    `<button type="button" class="mode-btn trace-view-btn${v.key === traceView ? " active" : ""}"
             data-view="${v.key}" aria-pressed="${v.key === traceView}">${v.label}</button>`
  ).join("");

  const b = d.briefing;
  const u = ((b && b.urgency) || "").toLowerCase();
  const uClass = { high: "u-high", normal: "u-normal", low: "u-low", none: "u-none" }[u] || "u-none";
  const uLabel = { high: "高", normal: "中", low: "低", none: "データなし" }[u] || "—";
  const card = b ? `
    <details class="oc-card"${briefingOpen ? " open" : ""}>
      <summary><span class="oc-fold-arrow">▶</span>オペレーター引き継ぎカード</summary>
      <div class="oc-row"><div class="oc-label">要約</div>
        <div class="oc-summary">${esc(b.summary || "—")}</div></div>
      <div class="oc-row" style="display:flex;gap:28px;flex-wrap:wrap">
        <div><div class="oc-label">お名前</div><div class="oc-value">${esc(b.caller_name || "—")}</div></div>
        <div><div class="oc-label">折り返し番号</div><div class="oc-value">${esc(b.callback_phone || "—")}</div></div>
        <div><div class="oc-label">緊急度</div><div class="oc-value"><span class="oc-urgency ${uClass}">${uLabel}</span></div></div>
        ${c.category ? `<div><div class="oc-label">分類</div><div class="oc-value">${esc(c.category)}</div></div>` : ""}
      </div>
      <div class="oc-row"><div class="oc-label">備考</div>
        <div class="oc-value">${esc(b.notes || "—")}</div></div>
    </details>` : `<div class="dim" style="margin-bottom:14px">引き継ぎカードはありません（通話が終了されていません）。</div>`;

  $("detailBody").innerHTML = `
    ${card}
    <div class="detail-cols">
      <div><h3 class="sec">会話</h3><div class="detail-transcript">${turns || '<div class="dim">記録なし</div>'}</div></div>
      <div>
        <div class="sec-row"><h3 class="sec">モデルトレース</h3>
          <div class="mode-toggle" id="traceViewToggle">${traceToggle}</div>
        </div>
        <div class="detail-trace">${trace || '<div class="dim">記録なし</div>'}</div>
      </div>
    </div>
    <div class="readonly-note">※ 閲覧専用の記録です。この画面から会話を続けることはできません。</div>`;
}

function showError(msg) {
  $("banner").textContent = "⚠ " + msg;
  $("banner").classList.remove("hidden");
}

// Delegated from #detail (never replaced — only #detailBody's innerHTML is,
// on every render()) so this survives re-renders without being re-wired.
$("detail").addEventListener("click", (e) => {
  const btn = e.target.closest(".trace-view-btn");
  if (!btn || !lastCallDetail || btn.classList.contains("active")) return;
  traceView = btn.dataset.view;
  render(lastCallDetail);
});

// "toggle" doesn't bubble in every browser, so this listens on the capture
// phase (which always fires regardless) to track open/closed across re-renders
// triggered by the trace-view switch above.
$("detail").addEventListener("toggle", (e) => {
  if (e.target.classList.contains("oc-card")) briefingOpen = e.target.open;
}, true);

loadList(new URLSearchParams(location.search).get("id"));
