"use strict";
/* Settings page. No auth — this app has none anywhere else either, and this
 * instance never leaves localhost (explicit user call: a login gate that
 * only covers one page while everything else, including customer PII on
 * /operator, stays wide open is inconsistent theater for a demo that's
 * never shared as a link). */

const $ = (id) => document.getElementById(id);

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function showError(msg) {
  const b = $("banner");
  b.textContent = msg;
  b.classList.remove("hidden");
}
function clearError() { $("banner").classList.add("hidden"); }

function flashSaved(id) {
  const el = $(id);
  el.classList.remove("hidden");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add("hidden"), 2000);
}

// ---- load / render ----------------------------------------------------------

let currentHours = [];
let currentHolidays = [];
let currentContacts = [];

async function loadAll() {
  try {
    const r = await fetch("/api/settings");
    const d = await r.json();
    const s = d.settings || {};
    $("companyName").value = s.company_name || "";
    $("serviceArea").value = s.service_area || "";
    $("additionalNotes").value = s.additional_ai_notes || "";

    $("voiceSelect").innerHTML = (d.valid_voices || [])
      .map((v) => `<option value="${esc(v)}" ${v === s.tts_voice ? "selected" : ""}>${esc(v)}</option>`)
      .join("");

    currentHours = d.business_hours || [];
    renderHours();

    currentHolidays = d.holidays || [];
    renderHolidays();

    currentContacts = d.contacts || [];
    renderContacts();

    await loadFaq();
    await loadAnnouncements();
  } catch (e) {
    showError("設定を取得できませんでした: " + e.message);
  }
}

function renderHours() {
  $("hoursGrid").innerHTML = currentHours.map((h) => `
    <div class="hours-row" data-weekday="${h.weekday}">
      <div class="wd">${esc(h.label)}</div>
      <input type="time" class="open-time" value="${esc(h.open_time || "09:00")}" ${h.is_closed ? "disabled" : ""}>
      <span>〜</span>
      <input type="time" class="close-time" value="${esc(h.close_time || "18:00")}" ${h.is_closed ? "disabled" : ""}>
      <label class="closed-toggle"><input type="checkbox" class="closed-check" ${h.is_closed ? "checked" : ""}>定休日</label>
    </div>`).join("");

  for (const row of document.querySelectorAll(".hours-row")) {
    const checkbox = row.querySelector(".closed-check");
    checkbox.addEventListener("change", () => {
      row.querySelector(".open-time").disabled = checkbox.checked;
      row.querySelector(".close-time").disabled = checkbox.checked;
    });
  }
}

function collectHours() {
  return Array.from(document.querySelectorAll(".hours-row")).map((row) => ({
    weekday: Number(row.dataset.weekday),
    is_closed: row.querySelector(".closed-check").checked,
    open_time: row.querySelector(".open-time").value,
    close_time: row.querySelector(".close-time").value,
  }));
}

// ---- irregular holidays -----------------------------------------------------

function renderHolidays() {
  const sorted = [...currentHolidays].sort((a, b) => a.date.localeCompare(b.date));
  $("holidayList").innerHTML = sorted.map((h) => `
    <div class="list-item" data-date="${esc(h.date)}">
      <input class="label-input" value="${esc(h.date)}" disabled>
      <input class="value-input" value="${esc(h.label || "")}" disabled>
      <span class="hint" style="display:inline">${h.is_closed ? "休業" : "営業"}</span>
      <button class="icon-btn holiday-delete" title="削除">✕</button>
    </div>`).join("") || '<p class="hint">臨時休業日は登録されていません。</p>';

  for (const item of document.querySelectorAll("#holidayList .list-item")) {
    item.querySelector(".holiday-delete").addEventListener("click", () => deleteHoliday(item.dataset.date));
  }
}

async function addHoliday() {
  const date = $("newHolidayDate").value;
  const label = $("newHolidayLabel").value.trim();
  if (!date) { showError("日付を選択してください。"); return; }
  try {
    const r = await fetch("/api/settings/holidays", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ date, label, is_closed: true }),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
    $("newHolidayDate").value = "";
    $("newHolidayLabel").value = "";
    clearError();
    const rr = await fetch("/api/settings/holidays");
    currentHolidays = (await rr.json()).holidays || [];
    renderHolidays();
  } catch (e) {
    showError("休業日の追加に失敗しました: " + e.message);
  }
}

async function deleteHoliday(date) {
  try {
    const r = await fetch(`/api/settings/holidays/${encodeURIComponent(date)}`, { method: "DELETE" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    currentHolidays = currentHolidays.filter((h) => h.date !== date);
    renderHolidays();
  } catch (e) {
    showError("休業日の削除に失敗しました: " + e.message);
  }
}

// ---- labeled phone numbers / addresses --------------------------------------

function renderContacts() {
  for (const type of ["phone", "address"]) {
    const list = type === "phone" ? "phoneList" : "addressList";
    const items = currentContacts.filter((c) => c.type === type);
    $(list).innerHTML = items.map((c) => `
      <div class="list-item" data-id="${esc(c.id)}" data-type="${type}">
        <input class="label-input" value="${esc(c.label)}" placeholder="用途">
        <input class="value-input" value="${esc(c.value)}" placeholder="${type === "phone" ? "電話番号" : "住所"}">
        <button class="icon-btn contact-save" title="保存">保存</button>
        <button class="icon-btn contact-delete" title="削除">✕</button>
      </div>`).join("") || `<p class="hint">${type === "phone" ? "電話番号" : "住所"}は登録されていません。</p>`;
  }

  for (const item of document.querySelectorAll(".list-item[data-id]")) {
    item.querySelector(".contact-save")?.addEventListener("click", () => saveContact(item));
    item.querySelector(".contact-delete")?.addEventListener("click", () => deleteContact(item.dataset.id));
  }
}

async function addContact(type) {
  currentContacts.push({ id: "new-" + Date.now(), type, label: "", value: "" });
  renderContacts();
}

async function saveContact(item) {
  const id = item.dataset.id;
  const type = item.dataset.type;
  const label = item.querySelector(".label-input").value.trim();
  const value = item.querySelector(".value-input").value.trim();
  if (!label || !value) { showError("項目名と内容の両方を入力してください。"); return; }
  try {
    const opts = { headers: { "Content-Type": "application/json" }, body: JSON.stringify({ type, label, value }) };
    const r = id.startsWith("new-")
      ? await fetch("/api/settings/contacts", { method: "POST", ...opts })
      : await fetch(`/api/settings/contacts/${encodeURIComponent(id)}`, { method: "PUT", ...opts });
    if (!r.ok) throw new Error("HTTP " + r.status);
    clearError();
    const rr = await fetch("/api/settings/contacts");
    currentContacts = (await rr.json()).contacts || [];
    renderContacts();
  } catch (e) {
    showError("保存に失敗しました: " + e.message);
  }
}

async function deleteContact(id) {
  if (id.startsWith("new-")) {
    currentContacts = currentContacts.filter((c) => c.id !== id);
    renderContacts();
    return;
  }
  try {
    const r = await fetch(`/api/settings/contacts/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    currentContacts = currentContacts.filter((c) => c.id !== id);
    renderContacts();
  } catch (e) {
    showError("削除に失敗しました: " + e.message);
  }
}

// ---- FAQ --------------------------------------------------------------------

let faqEntries = [];

async function loadFaq() {
  const r = await fetch("/api/settings/faq");
  const d = await r.json();
  faqEntries = d.entries || [];
  renderFaq();
}

function renderFaq() {
  $("faqList").innerHTML = faqEntries.map((e, i) => `
    <div class="faq-item" data-id="${esc(e.id)}">
      <div class="field"><label>質問</label><input class="faq-q" value="${esc(e.q)}"></div>
      <div class="field"><label>回答</label><textarea class="faq-a" rows="2">${esc(e.a)}</textarea></div>
      <div class="faq-item-actions">
        <button class="secondary faq-save">保存</button>
        <button class="secondary danger faq-delete">削除</button>
      </div>
    </div>`).join("") || '<p class="hint">FAQがありません。</p>';

  for (const item of document.querySelectorAll(".faq-item")) {
    const id = item.dataset.id;
    item.querySelector(".faq-save").addEventListener("click", () => saveFaqItem(id, item));
    item.querySelector(".faq-delete").addEventListener("click", () => deleteFaqItem(id));
  }
}

async function saveFaqItem(id, item) {
  const q = item.querySelector(".faq-q").value.trim();
  const a = item.querySelector(".faq-a").value.trim();
  if (!q || !a) { showError("質問と回答の両方を入力してください。"); return; }
  try {
    const opts = { headers: { "Content-Type": "application/json" }, body: JSON.stringify({ q, a, tags: [] }) };
    const r = id === "new"
      ? await fetch("/api/settings/faq", { method: "POST", ...opts })
      : await fetch(`/api/settings/faq/${encodeURIComponent(id)}`, { method: "PUT", ...opts });
    if (!r.ok) throw new Error("HTTP " + r.status);
    clearError();
    await loadFaq();
  } catch (e) {
    showError("FAQの保存に失敗しました: " + e.message);
  }
}

async function deleteFaqItem(id) {
  if (id === "new") { await loadFaq(); return; }
  try {
    const r = await fetch(`/api/settings/faq/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    await loadFaq();
  } catch (e) {
    showError("FAQの削除に失敗しました: " + e.message);
  }
}

function addFaqRow() {
  faqEntries.push({ id: "new", q: "", a: "" });
  renderFaq();
}

// ---- announcement phrases (pre-listen / closing) ---------------------------

let announcementPhrases = { pre_listen: [], closing: [] };

async function loadAnnouncements() {
  const r = await fetch("/api/settings/announcements");
  const d = await r.json();
  const all = d.phrases || [];
  announcementPhrases = {
    pre_listen: all.filter((p) => p.slot === "pre_listen").sort((a, b) => a.sort_order - b.sort_order),
    closing: all.filter((p) => p.slot === "closing").sort((a, b) => a.sort_order - b.sort_order),
  };
  renderAnnouncements("pre_listen");
  renderAnnouncements("closing");
}

function renderAnnouncements(slot) {
  const listId = slot === "pre_listen" ? "preListenList" : "closingList";
  const phrases = announcementPhrases[slot];
  $(listId).innerHTML = phrases.map((p, i) => {
    const ready = !!p.audio_generated_at;
    return `
    <div class="phrase-item" data-id="${esc(p.id)}" data-slot="${slot}">
      <div class="phrase-row">
        <textarea class="phrase-text" rows="2">${esc(p.text)}</textarea>
        <div class="phrase-controls">
          <button class="icon-btn phrase-up" title="上へ" ${i === 0 ? "disabled" : ""}>▲</button>
          <button class="icon-btn phrase-down" title="下へ" ${i === phrases.length - 1 ? "disabled" : ""}>▼</button>
        </div>
      </div>
      <div class="phrase-actions">
        <span class="phrase-badge ${ready ? "ready" : "stale"}">${ready ? "生成済み" : "未生成"}</span>
        <button class="secondary phrase-save">保存</button>
        <button class="secondary phrase-generate">🔊 音声を生成</button>
        <button class="secondary danger phrase-delete">削除</button>
        ${ready ? `<audio controls src="/announcements/${esc(p.id)}.wav?t=${Date.now()}"></audio>` : ""}
      </div>
    </div>`;
  }).join("") || '<p class="hint">登録されているアナウンスはありません。</p>';

  for (const item of $(listId).querySelectorAll(".phrase-item")) {
    const id = item.dataset.id;
    item.querySelector(".phrase-save").addEventListener("click", () => savePhrase(slot, id, item));
    item.querySelector(".phrase-generate").addEventListener("click", () => generatePhraseAudio(slot, id, item));
    item.querySelector(".phrase-delete").addEventListener("click", () => deletePhrase(slot, id));
    item.querySelector(".phrase-up").addEventListener("click", () => movePhrase(slot, id, -1));
    item.querySelector(".phrase-down").addEventListener("click", () => movePhrase(slot, id, 1));
  }
}

async function addPhrase(slot) {
  const inputId = slot === "pre_listen" ? "newPreListenText" : "newClosingText";
  const text = $(inputId).value.trim();
  if (!text) { showError("アナウンス文を入力してください。"); return; }
  try {
    const r = await fetch("/api/settings/announcements", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ slot, text }),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
    $(inputId).value = "";
    clearError();
    await loadAnnouncements();
  } catch (e) {
    showError("アナウンスの追加に失敗しました: " + e.message);
  }
}

async function savePhrase(slot, id, item) {
  const text = item.querySelector(".phrase-text").value.trim();
  if (!text) { showError("アナウンス文を入力してください。"); return; }
  try {
    const r = await fetch(`/api/settings/announcements/${encodeURIComponent(id)}`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
    clearError();
    await loadAnnouncements();
  } catch (e) {
    showError("保存に失敗しました: " + e.message);
  }
}

async function deletePhrase(slot, id) {
  try {
    const r = await fetch(`/api/settings/announcements/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (!r.ok) throw new Error("HTTP " + r.status);
    await loadAnnouncements();
  } catch (e) {
    showError("削除に失敗しました: " + e.message);
  }
}

async function generatePhraseAudio(slot, id, item) {
  const btn = item.querySelector(".phrase-generate");
  btn.disabled = true;
  btn.textContent = "生成中…";
  try {
    const r = await fetch(`/api/settings/announcements/${encodeURIComponent(id)}/generate`, { method: "POST" });
    if (!r.ok) throw new Error("HTTP " + r.status + "（既存の音声は変更されていません）");
    clearError();
    await loadAnnouncements();
  } catch (e) {
    showError("音声の生成に失敗しました: " + e.message);
    btn.disabled = false;
    btn.textContent = "🔊 音声を生成";
  }
}

async function movePhrase(slot, id, direction) {
  const phrases = announcementPhrases[slot];
  const idx = phrases.findIndex((p) => p.id === id);
  const swapIdx = idx + direction;
  if (idx === -1 || swapIdx < 0 || swapIdx >= phrases.length) return;
  [phrases[idx], phrases[swapIdx]] = [phrases[swapIdx], phrases[idx]];
  renderAnnouncements(slot);
  try {
    const r = await fetch(`/api/settings/announcements/${encodeURIComponent(slot)}/order`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ order: phrases.map((p) => p.id) }),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
  } catch (e) {
    showError("並び替えの保存に失敗しました: " + e.message);
    await loadAnnouncements();
  }
}

// ---- save handlers ------------------------------------------------------------

async function saveCompany() {
  try {
    const r = await fetch("/api/settings", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        company_name: $("companyName").value,
        service_area: $("serviceArea").value,
      }),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
    flashSaved("companySaveStatus");
  } catch (e) {
    showError("保存に失敗しました: " + e.message);
  }
}

async function saveNotes() {
  try {
    const r = await fetch("/api/settings", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ additional_ai_notes: $("additionalNotes").value }),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
    flashSaved("notesSaveStatus");
  } catch (e) {
    showError("保存に失敗しました: " + e.message);
  }
}

async function saveVoice() {
  try {
    const r = await fetch("/api/settings", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tts_voice: $("voiceSelect").value }),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
    flashSaved("voiceSaveStatus");
  } catch (e) {
    showError("保存に失敗しました: " + e.message);
  }
}

async function saveHours() {
  try {
    const r = await fetch("/api/settings/hours", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ hours: collectHours() }),
    });
    if (!r.ok) throw new Error("HTTP " + r.status);
    flashSaved("hoursSaveStatus");
  } catch (e) {
    showError("保存に失敗しました: " + e.message);
  }
}

async function regenerateAudio() {
  const btn = $("regenerateAudioBtn");
  btn.disabled = true;
  btn.textContent = "生成中…";
  try {
    const r = await fetch("/api/settings/audio/regenerate", { method: "POST" });
    if (!r.ok) throw new Error("HTTP " + r.status + "（TTS生成に失敗しました。既存の音声は変更されていません）");
    flashSaved("audioSaveStatus");
    $("closedPreview").src = "/audio/closed.wav?t=" + Date.now();  // bust cache
  } catch (e) {
    showError("音声の再生成に失敗しました: " + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "🔊 営業時間外メッセージを再生成";
  }
}

// ---- init -----------------------------------------------------------------

$("saveCompanyBtn").addEventListener("click", saveCompany);
$("saveNotesBtn").addEventListener("click", saveNotes);
$("saveVoiceBtn").addEventListener("click", saveVoice);
$("saveHoursBtn").addEventListener("click", saveHours);
$("regenerateAudioBtn").addEventListener("click", regenerateAudio);
$("addFaqBtn").addEventListener("click", addFaqRow);
$("addPhoneBtn").addEventListener("click", () => addContact("phone"));
$("addAddressBtn").addEventListener("click", () => addContact("address"));
$("addHolidayBtn").addEventListener("click", addHoliday);
$("addPreListenBtn").addEventListener("click", () => addPhrase("pre_listen"));
$("addClosingBtn").addEventListener("click", () => addPhrase("closing"));

loadAll();
