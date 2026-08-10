"""
End-of-call handoff briefing. Takes the full conversation and asks
anthropic/claude-sonnet-5 for a strict-JSON operator card so a human can call
back competently without hearing the recording. This is the demo's differentiator:
we hand over to the operator, we do not replace them.
"""

import json
import re

from app import ledger
from app.llm import call_llm

BRIEFING_MODEL = "anthropic/claude-sonnet-5"

_SYSTEM = (
    "あなたは引越し会社のコールセンターの引き継ぎ担当です。"
    "AI一次対応とお客様の通話記録を読み、人間のオペレーターが折り返し電話を"
    "かける際に必要な情報を、簡潔な引き継ぎカードにまとめます。"
    "録音を聞かなくても対応できる内容にしてください。\n"
    "次のキーを持つ厳密なJSONのみを出力してください（前後の説明やマークダウンは禁止）:\n"
    '{"summary": "2〜3文の日本語の要約", '
    '"caller_name": "分かれば氏名、なければnull", '
    '"callback_phone": "分かれば折り返し番号、なければnull", '
    '"urgency": "high|normal|lowのいずれか", '
    '"key_facts": ["重要事実を短く箇条書き"], '
    '"suggested_reply": "折り返し時にオペレーターが言うべき一言"}'
)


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
        "key_facts": [], "suggested_reply": None,
    }


def generate(call_id: str) -> dict:
    """Build the operator card, persist it, close the call, return it for the UI."""
    turns = ledger.get_turns(call_id)
    if not turns:
        ledger.end_call(call_id, outcome="abandoned")
        return _empty_brief(call_id, "empty")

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

    urgency = str(data.get("urgency") or "normal").lower()
    if urgency not in {"high", "normal", "low"}:
        urgency = "normal"
    key_facts = data.get("key_facts") or []
    if not isinstance(key_facts, list):
        key_facts = [str(key_facts)]

    brief = {
        "call_id": call_id,
        "status": "ok",
        "summary": data.get("summary"),
        "caller_name": data.get("caller_name"),
        "callback_phone": data.get("callback_phone"),
        "urgency": urgency,
        "key_facts": key_facts,
        "suggested_reply": data.get("suggested_reply"),
    }

    ledger.save_briefing(
        call_id, summary=brief["summary"], caller_name=brief["caller_name"],
        callback_phone=brief["callback_phone"], urgency=brief["urgency"],
        suggested_reply=brief["suggested_reply"],
    )
    ledger.end_call(call_id, outcome=outcome)
    return brief
