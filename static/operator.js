"use strict";
/* Operator ticket board. Finished calls only, grouped into new/processing/
 * archived, one list visible at a time via tabs (left half of the screen is
 * the detail workzone, right half is the list). Since only one list is on
 * screen at once, dragging a ticket onto one of the OTHER tab buttons is
 * what files it into that status — not dropping into a column body. Click a
 * ticket to load its full record in the workzone. No mic, no talk. */

const $ = (id) => document.getElementById(id);
const COLS = ["new", "processing", "archived"];
const COL_EL = { new: $("colNew"), processing: $("colProcessing"), archived: $("colArchived") };
const COUNT_EL = { new: $("countNew"), processing: $("countProcessing"), archived: $("countArchived") };
const TAB_EL = {};
for (const el of document.querySelectorAll(".op-tab")) TAB_EL[el.dataset.status] = el;

const URGENCY_LABEL = { high: "高", normal: "中", low: "低", none: "データなし" };
const OUTCOME_LABEL = { resolved: "解決", escalated: "引き継ぎ", abandoned: "切断" };

let selectedId = null;
let isDragging = false;
let activeTab = "new";
let lastBoard = null;
let pollTimer = null;

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function timeLabel(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d)) return "—";
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  return sameDay
    ? d.toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleString("ja-JP", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

function durationLabel(startedAt, endedAt) {
  if (!startedAt || !endedAt) return "—";
  const start = new Date(startedAt), end = new Date(endedAt);
  if (isNaN(start) || isNaN(end)) return "—";
  const secs = Math.max(0, Math.round((end - start) / 1000));
  const startStr = start.toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit" });
  const endStr = end.toLocaleTimeString("ja-JP", { hour: "2-digit", minute: "2-digit" });
  const dur = secs < 60 ? `${secs}秒` : `${Math.round(secs / 60)}分`;
  return `${startStr}–${endStr} (${dur})`;
}

function showError(msg) {
  const b = $("banner");
  b.textContent = msg;
  b.classList.remove("hidden");
}

function clearError() {
  $("banner").classList.add("hidden");
}

// ---- board ---------------------------------------------------------------

async function loadBoard() {
  if (isDragging) return;
  try {
    const r = await fetch("/api/operator/board");
    if (!r.ok) throw new Error("HTTP " + r.status);
    lastBoard = await r.json();
    render(lastBoard);
  } catch (e) {
    showError("チケットを取得できませんでした: " + e.message);
  }
}

function ticketCard(t) {
  const u = (t.urgency || "").toLowerCase();
  const uBadge = u ? `<span class="badge badge-${u || "none"}">${URGENCY_LABEL[u] || u}</span>` : "";
  const oBadge = t.outcome ? `<span class="badge badge-${esc(t.outcome)}">${OUTCOME_LABEL[t.outcome] || t.outcome}</span>` : "";
  const cBadge = t.category ? `<span class="badge badge-category">${esc(t.category)}</span>` : "";
  const name = t.caller_name ? esc(t.caller_name) + " 様" : "不明な発信者";
  const summary = t.summary ? esc(t.summary) : "（要約なし）";
  return `
    <div class="ticket${t.id === selectedId ? " selected" : ""}" draggable="true" data-id="${esc(t.id)}">
      <div class="ticket-top">
        <span class="ticket-name">${name}</span>
        <span class="ticket-time">${timeLabel(t.ended_at)}</span>
      </div>
      <div class="ticket-sum">${summary}</div>
      <div class="ticket-tags">${cBadge}${uBadge}${oBadge}</div>
    </div>`;
}

function render(board) {
  for (const col of COLS) {
    const tickets = board[col] || [];
    COUNT_EL[col].textContent = tickets.length;
    COL_EL[col].innerHTML = tickets.length
      ? tickets.map(ticketCard).join("")
      : `<div class="op-empty">なし</div>`;
  }
  wireTickets();
}

function wireTickets() {
  for (const el of document.querySelectorAll(".ticket")) {
    el.addEventListener("click", () => selectTicket(el.dataset.id));
    el.addEventListener("dragstart", (ev) => {
      isDragging = true;
      el.classList.add("dragging");
      ev.dataTransfer.setData("text/plain", el.dataset.id);
      ev.dataTransfer.effectAllowed = "move";
    });
    el.addEventListener("dragend", () => {
      isDragging = false;
      el.classList.remove("dragging");
    });
  }
}

function showTab(status) {
  activeTab = status;
  for (const col of COLS) {
    TAB_EL[col].classList.toggle("active", col === status);
    document.querySelector(`.op-col[data-status="${col}"]`).classList.toggle("hidden", col !== status);
  }
}

function moveTicketLocally(id, fromStatus, toStatus) {
  if (!lastBoard) return;
  const idx = (lastBoard[fromStatus] || []).findIndex((t) => t.id === id);
  if (idx === -1) return;
  const [t] = lastBoard[fromStatus].splice(idx, 1);
  t.review_status = toStatus;
  lastBoard[toStatus].unshift(t);
  render(lastBoard);
}

async function setStatus(id, fromStatus, toStatus) {
  moveTicketLocally(id, fromStatus, toStatus);
  try {
    const r = await fetch(`/api/call/${encodeURIComponent(id)}/status`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status: toStatus }),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
  } catch (e) {
    showError("ステータスの更新に失敗しました: " + e.message);
    loadBoard();
  }
}

function wireTabs() {
  for (const col of COLS) {
    const tab = TAB_EL[col];
    tab.addEventListener("click", () => showTab(col));
    tab.addEventListener("dragover", (ev) => {
      if (col === activeTab) return; // dropping on the tab you're already viewing is a no-op
      ev.preventDefault();
      tab.classList.add("drag-over");
    });
    tab.addEventListener("dragleave", () => tab.classList.remove("drag-over"));
    tab.addEventListener("drop", (ev) => {
      ev.preventDefault();
      tab.classList.remove("drag-over");
      if (col === activeTab) return;
      const id = ev.dataTransfer.getData("text/plain");
      if (!id) return;
      setStatus(id, activeTab, col);
    });
  }
}

// ---- workzone (detail) ---------------------------------------------------

async function selectTicket(id) {
  selectedId = id;
  for (const el of document.querySelectorAll(".ticket")) {
    el.classList.toggle("selected", el.dataset.id === id);
  }
  try {
    const r = await fetch("/api/call/" + encodeURIComponent(id));
    if (!r.ok) throw new Error("HTTP " + r.status);
    renderWorkzone(await r.json());
  } catch (e) {
    showError("詳細を取得できませんでした: " + e.message);
  }
}

// Shortest -> most detailed: quick-glance facts, then the summary paragraph,
// then notes/caveats, then the full transcript folded away at the bottom.
function renderWorkzone(d) {
  const c = d.call || {};
  const b = d.briefing || {};
  const u = (b.urgency || "").toLowerCase();
  const uBadge = u ? `<span class="badge badge-${u}">${URGENCY_LABEL[u] || u}</span>` : "";
  const oBadge = c.outcome ? `<span class="badge badge-${esc(c.outcome)}">${OUTCOME_LABEL[c.outcome] || c.outcome}</span>` : "";
  const cBadge = c.category ? `<span class="badge badge-category">${esc(c.category)}</span>` : "";

  const transcript = (d.turns || []).map((t) => {
    const caller = t.caller_text ? `<div class="wz-bubble caller">${esc(t.caller_text)}</div>` : "";
    const agent = t.agent_text ? `<div class="wz-bubble agent">${esc(t.agent_text)}</div>` : "";
    return caller + agent;
  }).join("");

  $("op-workzone").innerHTML = `
    <h2 class="wz-title">${b.caller_name ? esc(b.caller_name) + " 様" : "不明な発信者"}</h2>

    <div class="wz-quickrow">
      <div class="wz-quick"><div class="wz-label">時間</div>
        <div class="wz-value wz-duration">${durationLabel(c.started_at, c.ended_at)}</div></div>
      ${c.category ? `<div class="wz-quick"><div class="wz-label">分類</div>
        <div class="wz-value">${cBadge}</div></div>` : ""}
      <div class="wz-quick"><div class="wz-label">緊急度</div>
        <div class="wz-value">${uBadge || "—"}</div></div>
      <div class="wz-quick"><div class="wz-label">結果</div>
        <div class="wz-value">${oBadge || "—"}</div></div>
      <div class="wz-quick"><div class="wz-label">折り返し先</div>
        <div class="wz-value">${b.callback_phone ? esc(b.callback_phone) : "—"}</div></div>
    </div>

    <div class="wz-section">
      <div class="wz-label">要約</div>
      <div class="wz-value">${b.summary ? esc(b.summary) : "—"}</div>
    </div>

    <div class="wz-section">
      <div class="wz-label">備考</div>
      <div class="wz-value">${b.notes ? esc(b.notes) : "—"}</div>
    </div>

    <div class="wz-section">
      <details class="wz-transcript-toggle">
        <summary class="wz-label">会話記録</summary>
        <div class="wz-transcript">${transcript || '<div class="wz-value">記録なし</div>'}</div>
      </details>
    </div>`;
}

// ---- system health banner (visible instead of only a console print) ----

const HEALTH_POLL_MS = 30000;
let healthDegraded = false;

async function pollHealth() {
  try {
    const r = await fetch("/api/health");
    const d = await r.json();
    const degraded = d.status === "degraded";
    if (degraded && !healthDegraded) {
      showError(`⚠ システムに問題が発生している可能性があります（直近${d.recent_errors}件のエラー）。新規の通話が制限される場合があります。`);
    } else if (!degraded && healthDegraded) {
      clearError();
    }
    healthDegraded = degraded;
  } catch (_) {
    // health poll itself failing isn't worth alarming the operator over
  }
}

// ---- hamburger menu -------------------------------------------------------

function openMenu() {
  $("sideMenu").classList.add("open");
  $("menuBackdrop").classList.add("open");
}
function closeMenu() {
  $("sideMenu").classList.remove("open");
  $("menuBackdrop").classList.remove("open");
}
function wireMenu() {
  $("menuToggle")?.addEventListener("click", openMenu);
  $("menuBackdrop")?.addEventListener("click", closeMenu);
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeMenu(); });
}

// ---- init -----------------------------------------------------------------

wireTabs();
wireMenu();
loadBoard();
pollTimer = setInterval(loadBoard, 12000);
pollHealth();
setInterval(pollHealth, HEALTH_POLL_MS);
