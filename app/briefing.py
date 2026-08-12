"""
End-of-call handoff briefing. Takes the full conversation and asks
anthropic/claude-sonnet-5 for a strict-JSON operator card so a human can call
back competently without hearing the recording. This is the demo's differentiator:
we hand over to the operator, we do not replace them.
"""

import json
import re

from app import ledger, pipeline
from app.llm import call_llm

BRIEFING_MODEL = "anthropic/claude-sonnet-5"

_SYSTEM = (
    "あなたは引越し会社のコールセンターの引き継ぎ担当です。"
    "AI一次対応とお客様の通話記録を読み、人間のオペレーターが折り返し電話を"
    "かける際に必要な情報を、簡潔な引き継ぎカードにまとめます。"
    "録音を聞かなくても対応できる内容にしてください。\n"
    "urgency（緊急度）は次の基準で厳密に判定してください:\n"
    "- high: 破損・事故・安全に関わる訴え、当日/明日の引越しに関するトラブル、"
    "催促やキャンセルの示唆、同じ苦情を複数ターン繰り返している場合\n"
    "- normal: 折り返しが必要な一般的な予約変更・見積もり依頼・質問\n"
    "- low: 情報提供のみで折り返しが本質的に不要、またはFAQで解決済みの場合\n"
    "category（分類）は次のいずれか一つを選んでください: "
    "苦情, 予約変更, 新規予約・見積もり, キャンセル, 問い合わせ, その他。\n"
    "notes（備考）には、折り返し対応をするオペレーターへの一言メモを書いてください。"
    "オペレーターは折り返し電話のかけ方は分かっているので、話し方の提案は不要です。"
    "代わりに、通話中に生じた矛盾点・訂正（例:電話番号を言い直した）・"
    "曖昧なまま確認できなかった点など、記録を読むだけでは見落としやすいことに絞って書いてください。"
    "特に無ければ null にしてください。\n"
    "次のキーを持つ厳密なJSONのみを出力してください（前後の説明やマークダウンは禁止）:\n"
    '{"summary": "2〜3文の日本語の要約", '
    '"caller_name": "分かれば氏名、なければnull", '
    '"callback_phone": "分かれば折り返し番号、なければnull", '
    '"urgency": "high|normal|lowのいずれか", '
    '"category": "上記6分類のいずれか", '
    '"notes": "オペレーター向けの備考、特になければnull"}'
)

# Deterministic safety net on top of the LLM's own urgency call: if the
# caller's own words contain one of these, force "high" regardless of what
# the model returned. Catches cases where the model under-calls urgency on
# a short/ambiguous transcript. Only scans caller_text, never agent_text
# (the agent itself says things like "明日ご連絡します" routinely).
_URGENT_KEYWORDS = (
    "今日", "明日", "壊れ", "破損", "事故", "危険", "怪我",
    "苦情", "クレーム", "キャンセルします", "今すぐ", "至急",
)

_VALID_URGENCY = {"high", "normal", "low"}

_VALID_CATEGORIES = {"苦情", "予約変更", "新規予約・見積もり", "キャンセル", "問い合わせ", "その他"}


def _extract_json(text: str) -> dict:
    if not text:
        raise ValueError("empty briefing response")
    t = re.sub(r"^```(?:json)?", "", text.strip())
    t = re.sub(r"```$", "", t.strip()).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.DOTALL)
        if m:
            return json.loads(m.group(0))
        raise


def _build_transcript(turns) -> str:
    lines = []
    for t in turns:
        if t["caller_text"]:
            lines.append(f"お客様: {t['caller_text']}")
        if t["agent_text"]:
            lines.append(f"AI: {t['agent_text']}")
    return "\n".join(lines)


def _empty_brief(call_id: str, status: str) -> dict:
    return {
        "call_id": call_id, "status": status, "summary": None,
        "caller_name": None, "callback_phone": None, "urgency": None,
        "category": None, "notes": None,
    }


def _no_data_brief(call_id: str) -> dict:
    """The call connected and has turns, but the caller never actually said
    anything usable (silence/no-input timeouts only). Distinct from "low"
    urgency, which means "we looked at this and it's genuinely low
    priority" — here there's nothing to assess at all."""
    return {
        "call_id": call_id, "status": "no_data",
        "summary": "お客様の発話が記録されていません（応答なし、または通話がすぐに終了しました）。",
        "caller_name": None, "callback_phone": None, "urgency": "none",
        "category": None, "notes": None,
    }


def _has_urgent_keywords(caller_blob: str) -> bool:
    return any(k in caller_blob for k in _URGENT_KEYWORDS)


def _validate_urgency(value) -> str:
    urgency = str(value or "normal").lower()
    return urgency if urgency in _VALID_URGENCY else "normal"


def _validate_category(value) -> str:
    category = str(value or "").strip()
    return category if category in _VALID_CATEGORIES else "その他"


def _resolve_callback_phone(live_state: dict | None, llm_guess) -> str | None:
    """agent_text is PII-masked before it reaches the DB, so the stored
    transcript the briefing LLM reads has no real digits left — its own
    guess would just echo the mask. Prefer the raw number the pipeline
    already tracked in memory during the call (self-correcting: a caller
    re-stating a number overwrites it). Falls back to the LLM's guess only
    if the in-memory state is gone (e.g. a server restart mid-call)."""
    if live_state and live_state.get("slots", {}).get("phone"):
        return live_state["slots"]["phone"]
    return llm_guess


def generate(call_id: str) -> dict:
    """Build the operator card, persist it, close the call, return it for the UI."""
    turns = ledger.get_turns(call_id)
    if not turns:
        ledger.end_call(call_id, outcome="abandoned")
        return _empty_brief(call_id, "empty")

    caller_blob = "\n".join(t["caller_text"] or "" for t in turns)
    if not caller_blob.strip():
        brief = _no_data_brief(call_id)
        ledger.save_briefing(
            call_id, summary=brief["summary"], caller_name=None,
            callback_phone=None, urgency=brief["urgency"], notes=None,
        )
        ledger.end_call(call_id, outcome="abandoned")
        ledger.set_review_status(call_id, "archived")  # nothing an operator can act on
        return brief

    outcome = "escalated" if any(t["escalated"] for t in turns) else "resolved"
    transcript = _build_transcript(turns)

    resp, _trace = call_llm(
        "briefing", BRIEFING_MODEL,
        messages=[
            {"role": "system", "content": _SYSTEM},
            {"role": "user", "content": f"通話記録:\n{transcript}\n\n上記を引き継ぎカードのJSONにしてください。"},
        ],
        max_tokens=800,
    )
    text = resp.choices[0].message.content or ""
    try:
        data = _extract_json(text)
    except (ValueError, json.JSONDecodeError):
        data = {}

    urgency = _validate_urgency(data.get("urgency"))
    if urgency != "high" and _has_urgent_keywords(caller_blob):
        urgency = "high"
    category = _validate_category(data.get("category"))

    callback_phone = _resolve_callback_phone(pipeline.peek_state(call_id), data.get("callback_phone"))

    brief = {
        "call_id": call_id,
        "status": "ok",
        "summary": data.get("summary"),
        "caller_name": data.get("caller_name"),
        "callback_phone": callback_phone,
        "urgency": urgency,
        "category": category,
        "notes": data.get("notes"),
    }

    ledger.save_briefing(
        call_id, summary=brief["summary"], caller_name=brief["caller_name"],
        callback_phone=brief["callback_phone"], urgency=brief["urgency"],
        notes=brief["notes"],
    )
    ledger.end_call(call_id, outcome=outcome, category=category)
    if not brief["caller_name"] and not brief["callback_phone"]:
        # Nothing actionable at all — no name AND no phone, so an operator
        # can't call back on this. A phone number alone is still actionable
        # (the whole point of a callback), so it must NOT trigger this: a
        # name-only gap belongs in 新着, not アーカイブ.
        ledger.set_review_status(call_id, "archived")
    return brief
