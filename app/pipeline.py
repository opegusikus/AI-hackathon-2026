"""
Turn orchestration: one caller utterance -> up to a few logged LLM calls ->
a structured turn result (transcript, intent, reply text, reply audio, cost).

Pipeline order (T-03):
  asr_intent  -> real  (audio -> transcript + intent + slots + confidence)
  guard       -> stub  (returns ALLOW; real screen in T-07)
  retrieve    -> stub  (returns []; real RAG in T-05)
  reply       -> real  (Japanese call-centre reply, or a polite escalation)
  tts         -> real  (reply text -> WAV bytes -> base64)

Conversation state is in-memory, keyed by call_id, and dies with the process.
Only the ledger and (later) the handoff brief persist.
"""

import asyncio
import base64
import json
import re
from pathlib import Path

from app import faq, guard, ledger, settings
from app.llm import call_llm

# --- model + tuning constants --------------------------------------------

# ASR is split into two stages (accuracy where it counts, cheap where it doesn't):
#   transcribe: gemini-2.5-flash — genuinely accurate on real voice (flash-lite
#               mis-hears; no dedicated STT exists on OrcaRouter). ~$0.0003/turn.
#   intent:     flash-lite on the TEXT — cheap classification, no audio, no bias.
# Every conversational stage's fallback is on a DIFFERENT provider from its
# primary: a Google upstream outage (seen for real — all three gemini models
# 503'd through OrcaRouter while qwen/OpenAI/Claude were fine) used to kill
# every turn, because the old same-provider fallbacks failed with it.
TRANSCRIBE_MODEL = "google/gemini-2.5-flash"
# The only non-Google audio-input chat model on OrcaRouter, and BEST-EFFORT:
#  - it returns empty content unless asked for text-only output (modalities);
#  - with the Japanese TRANSCRIBE_INSTRUCTION it came back empty most of the
#    time; a short English system prompt + audio-only user turn was the most
#    reliable shape probed (5/8 non-empty across two clips, the rest empty);
#  - it often wraps the text as {"transcript": "..."} or prefixes '<|im_sep|>'
#    (both undone in _clean_transcript).
# An empty result lands on the ask-to-repeat path, not the error path.
TRANSCRIBE_FALLBACK = "openai/gpt-audio-1.5"
TRANSCRIBE_FALLBACK_KWARGS = {"modalities": ["text"], "temperature": 0}
TRANSCRIBE_FALLBACK_INSTRUCTION = (
    "You are a speech-to-text engine. Output only the verbatim transcript of "
    "the user's audio, in the spoken language. No JSON, no quotes."
)
TRANSCRIBE_MAX_TOKENS = 900   # must clear ~290 reasoning tokens + the transcript
INTENT_MODEL = "google/gemini-2.5-flash-lite"
# Same as the guard model; reasoning off (works on qwen, unlike gemini).
INTENT_FALLBACK = "qwen/qwen3.7-flash"
INTENT_FALLBACK_KWARGS = {"reasoning_effort": "minimal"}
# Reply default is flash-lite: clean, ~1.6s, zero reasoning — no truncation leak,
# and it embodies the criterion-#6 "cheapest model that's good enough" thesis.
# gemini-3.6-flash is the "before" tier in the T-08 cost A/B (its heavy
# reasoning is the waste that slide exists to show). The failover is
# gpt-4o-mini: another provider, no reasoning, ~1.5x flash-lite's list price.
REPLY_MODEL = "google/gemini-2.5-flash-lite"
REPLY_FALLBACK = "openai/gpt-4o-mini"
REPLY_QUALITY_MODEL = "google/gemini-3.6-flash"  # for the T-08 experiment / future low-confidence escalation
REPLY_MAX_TOKENS = 512
# TTS: openai/gpt-4o-mini-tts is PRIMARY. Gemini TTS returns 500 not-implemented
# through OrcaRouter (see scratch/FINDINGS.md), so it is not used here.
TTS_MODEL = "openai/gpt-4o-mini-tts"
TTS_VOICE = "alloy"

INTENT_VOCAB = {"reschedule", "faq_aircon", "faq_boxes", "faq_pricing", "other"}
CONFIDENCE_THRESHOLD = 0.5  # below this -> escalate rather than answer
# On a very confident FAQ match we skip the reply LLM entirely and speak the
# canned YAML answer: zero reply cost + latency, and deterministically correct.
FAQ_DIRECT_THRESHOLD = 0.85
# Toggled off by the T-08 experiment to measure the naive baseline (always call
# the reply model, even on a confident FAQ hit).
FAQ_DIRECT_ENABLED = True

# Stage 1: pure transcription (no classification — that biases the transcript
# toward the intent menu). Faithful-transcription rules only.
TRANSCRIBE_INSTRUCTION = (
    "次の音声は、コールセンターに電話をかけてきた『お客様』の発話です。"
    "お客様が実際に話した言葉だけを、話された言語のまま忠実に文字起こししてください。\n"
    "・翻訳・言い換え・要約・存在しない語句の補完は禁止です。\n"
    "・オペレーター側の応答や挨拶(「お電話ありがとうございます」等)を生成してはいけません。\n"
    "・英語など日本語以外の場合も、その言語のまま書き起こしてください。\n"
    "・数字(電話番号など)は必ず算用数字で(例: 090-1234-5678)。\n"
    "・録音の再生位置を示すタイムスタンプ(00:00 00:01 等の連続表記)は出力しないでください。"
    "希望日時はお客様の言葉のまま書き起こします。\n"
    "・聞き取れない/不明瞭/無音の場合は空文字にし、推測で文章を作らないでください。\n"
    "文字起こしテキストだけを出力してください。JSON・マークダウン・説明は不要です。"
)

# Stage 2: classify the transcript (text only, cheap model).
INTENT_INSTRUCTION = (
    "あなたはコールセンターの発話分類APIです。次のお客様の発話を分類してください。\n"
    "intent は次のいずれか一つだけ: "
    "reschedule(見積もり日程の変更), faq_aircon(エアコンの取り外し・取り付け), "
    "faq_boxes(ダンボールの数量・支給), faq_pricing(料金・追加料金), "
    "other(それ以外・不明・日本語以外)。\n"
    "slots: 発話に含まれる お名前・電話番号・希望日時 を抽出(なければ null)。\n"
    "wants_to_end: お客様が明確に通話を終わらせよう・AIとの対応を打ち切ろうとしている場合のみ true"
    "(例:「もう結構です」「AIとは話したくありません、切ります」「オペレーターは要りません、失礼します」)。"
    "単に一つの質問(名前など)に答えたくない、というだけでは true にしないでください。"
    "曖昧な場合や判断に迷う場合は false にしてください。\n"
    "confidence: 分類の自信度 0.0〜1.0(不明瞭なら低く)。\n"
    "厳密なJSONのみを返してください(マークダウン禁止):\n"
    '{"intent": "上記のいずれか", "slots": {"name": null, "phone": null, "date": null}, '
    '"wants_to_end": false, "confidence": 0.0}'
)

# Spoken when the ASR clearly failed (e.g. emitted audio timestamps instead of
# transcribing) — a polite ask-to-repeat, no downstream LLM calls.
ASR_RETRY_MESSAGE = (
    "申し訳ございません。お電話が少し遠いようで、うまく聞き取れませんでした。"
    "恐れ入りますが、もう一度お願いできますでしょうか。"
)

# Spoken when the caller explicitly asks to end the call / stop dealing with
# the AI (classify()'s wants_to_end). Fixed, NOT LLM-generated — same
# reasoning as CLOSED_MESSAGE/BUDGET_CLOSING: a scripted closing line can't
# accidentally re-ask for the info the caller just declined to give, or slip
# in a promise. Whatever contact info was already given stays as-is; nothing
# new is requested here.
END_CALL_MESSAGE = (
    "承知いたしました。本日はお電話いただきありがとうございました。失礼いたします。"
)

# Spoken to close out a call after the AI has already explicitly offered the
# caller a choice (stay on the line / hang up now — see _escalation_note()'s
# `not need` branch) and the caller's next turn doesn't read as a new
# question (see process_turn()'s `handoff_offered` handling). Fixed, NOT
# LLM-generated, for the same reason as END_CALL_MESSAGE/CLOSED_MESSAGE/
# BUDGET_CLOSING — this is the actual exit point for that flow, so it can't
# be left to a model that might keep the conversation going instead. Used
# whether the caller said "wait" or "hang up" or just went quiet — in this
# demo (no live operator transfer) both read the same: the AI's part is
# done and a human will follow up.
HANDOFF_CLOSING_MESSAGE = (
    "かしこまりました。担当者より折り返しご連絡いたします。"
    "本日はお電話いただきありがとうございました。"
)

# Safety-critical rules — NOT settings-editable. These exist because of real
# bugs found on real calls this project: the phone-ownership wording mix-up,
# repeated multi-turn slogs, and the irreversible-action guarantee that is
# this product's core pitch ("the AI receives and relays, never acts
# irreversibly"). A non-engineer editing a free-text prompt field could
# silently undo any of these; only settings.get("additional_ai_notes") gets
# appended on top, in a clearly-delimited block — see _build_reply_system().
_REPLY_SAFETY_RULES = (
    "【応答の長さ】丁寧な敬語で、最大2文・日本語60字以内。"
    "前置きや重複した謝辞は不要です。直前の自分の応答と同じ言い回しは繰り返さないでください。\n"
    "【登場人物】電話をかけてきた相手は『お客様』です。"
    "『担当者』は弊社のスタッフを指します。"
    "折り返し先の電話番号を尋ねるときは必ず『お客様のお電話番号』と言い、"
    "『担当者様のお電話番号』とは絶対に言わないでください。\n"
    "料金・サービス内容・条件などの一般的なご案内は、"
    "提供された情報に基づいて具体的に(金額も含めて)積極的にお答えください。\n"
    "重要な制約: ただし、予約や見積もりの確定・変更・キャンセル、"
    "特別な割引の約束など、後戻りできない対応は一切できません。"
    "そのような確約を求められた場合のみ、担当者より折り返しご連絡する旨をお伝えください。"
)


def _contacts_block() -> str:
    """Labeled phone numbers / addresses (e.g. "問い合わせ用" vs "契約者様
    サポート"), so the reply model can pick the contextually right one
    instead of always reciting a single flat value."""
    phones = settings.list_contacts("phone")
    addresses = settings.list_contacts("address")
    if not phones and not addresses:
        return ""
    lines = []
    if phones:
        lines.append("電話番号:")
        lines += [f"- {c['label']}: {c['value']}" for c in phones]
    if addresses:
        lines.append("住所:")
        lines += [f"- {c['label']}: {c['value']}" for c in addresses]
    return (
        "\n以下の連絡先情報の中から、お客様の状況に最も適したものをご案内してください:\n"
        + "\n".join(lines) + "\n"
    )


def _build_reply_system() -> str:
    company = settings.get("company_name") or "引越し会社"
    area = (settings.get("service_area") or "").strip()
    notes = (settings.get("additional_ai_notes") or "").strip()

    header = f"あなたは{company}のコールセンターの、丁寧なAIオペレーターです。"
    if area:
        header += f"対応エリアは{area}です。"
    header += "\n"

    extra = f"\n【追加ルール（担当者が設定）】\n{notes}\n" if notes else ""
    return header + _REPLY_SAFETY_RULES + _contacts_block() + extra

REPLY_GROUNDING_NOTE = (
    "\n次のFAQ情報を使って、お客様のご質問に具体的に(金額や条件も含めて)お答えください。"
    "回答はFAQの内容に忠実に、簡潔な敬語でまとめてください。"
    "FAQに全く該当がない場合のみ、担当者より折り返す旨をお伝えください。創作は禁止です。\n"
    "【FAQ】\n"
)

# --- in-memory conversation state ----------------------------------------

_STATE: dict[str, dict] = {}


def init_state(call_id: str) -> dict:
    _STATE[call_id] = {
        "call_id": call_id,
        "turns": [],   # [{"role": "caller"|"agent", "text": str}]
        "turn_index": 0,
        "intent": None,
        "slots": {"name": None, "phone": None, "date": None},
        "resolved": False,
        "handoff_offered": False,
        "consecutive_failures": 0,
    }
    return _STATE[call_id]


def get_state(call_id: str) -> dict:
    return _STATE.get(call_id) or init_state(call_id)


def peek_state(call_id: str) -> dict | None:
    """Like get_state(), but never creates a new entry. Used by briefing.py to
    read the raw (unmasked) slot-tracked phone number without accidentally
    fabricating empty state for a call it doesn't recognize."""
    return _STATE.get(call_id)


# --- stubs (replaced in later tickets) -----------------------------------

def should_escalate(intent: str, confidence: float, has_faq_context: bool) -> bool:
    """Escalate (hand off, never confirm) when we cannot or must not answer:
    unknown/action intents, low ASR confidence, or an FAQ-type question with no
    confident match. Pure + deterministic so the boundary rule is testable."""
    is_faq_intent = intent in {"faq_aircon", "faq_boxes", "faq_pricing"}
    return (
        intent in {"other", "reschedule"}
        or confidence < CONFIDENCE_THRESHOLD
        or (is_faq_intent and not has_faq_context)
    )


def _is_new_question(intent: str, confidence: float, blocked: bool) -> bool:
    """Used only once state["handoff_offered"] is already True (see
    process_turn()): does this turn's classification look like the caller
    is asking something new, as opposed to confirming they're done (an
    explicit "wants_to_end", a vague/low-confidence reply, a bare
    acknowledgement like "はい"/"待ちます"/"了解しました") — all of which read
    the same at that point: close the call out. Deliberately reuses the
    classify() output already computed every turn rather than adding a new
    field/context to that (cheap, unbiased) stage."""
    return not blocked and intent != "other" and confidence >= CONFIDENCE_THRESHOLD


def _format_traces(traces: list[dict]) -> list[dict]:
    return [
        {"stage": t["stage"], "model": t["requested_model"],
         "ms": t["latency_ms"], "usd": round(t["cost_usd"], 6)}
        for t in traces
    ]


def _turn_response(call_id, turn_index, transcript, intent, reply_text,
                   reply_audio_b64, escalated, traces, *, blocked=False,
                   ended=False, budget_reason=None, awaiting_operator=False,
                   offering_handoff=False) -> dict:
    resp = {
        "call_id": call_id,
        "turn_index": turn_index,
        "transcript": transcript,
        "intent": intent,
        "reply_text": reply_text,
        "reply_audio_b64": reply_audio_b64,
        "escalated": escalated,
        "blocked": blocked,
        "ended": ended,
        # True when `ended` is because the AI handed off to a human (an
        # operator will follow up) rather than the caller just saying
        # goodbye — lets the frontend show the right alert. See
        # process_turn()'s handoff_offered handling below.
        "awaiting_operator": awaiting_operator,
        # True on the turn where the AI explicitly asks "anything else? you
        # can wait or hang up, we'll call back either way" — lets the
        # frontend skip the normal no-input reprompt loop afterward, since
        # silence at that point is itself a valid answer.
        "offering_handoff": offering_handoff,
        "trace": _format_traces(traces),
        "turn_cost_usd": round(sum(t["cost_usd"] for t in traces), 6),
        "call_cost_usd": round(ledger.recompute_call_totals(call_id), 6),
    }
    if budget_reason:
        resp["budget_reason"] = budget_reason
    return resp


def _missing_slots(state: dict, intent: str) -> list[str]:
    """Which required handoff fields (name / phone / reschedule date) are
    still unfilled. Pure + reusable so both the prompt below and
    process_turn()'s handoff-offer decision share one source of truth."""
    slots = state.get("slots", {}) or {}
    need = []
    if not slots.get("name"):
        need.append("お名前")
    if not slots.get("phone"):
        need.append("お客様のお電話番号")
    if intent == "reschedule" and not slots.get("date"):
        need.append("ご希望の新しい日程")
    return need


def _escalation_note(state: dict, intent: str) -> str:
    """Active info-gathering on the escalation path.

    One-shot collection: on the first escalation turn ask for everything at once
    (fewer turns = less cost, less latency, fewer chances for ASR to trip). After
    that, ask only for what is still MISSING.

    NB: the wording says "not yet OBTAINED", never "not yet asked" — the earlier
    phrasing made the model tick items off as soon as it had asked once, so it
    thanked callers for information they never actually gave.
    """
    need = _missing_slots(state, intent)

    if not need:
        return (
            "\n必要な情報はすべて取得済みです。同じ項目を二度尋ねないでください。"
            "担当者より折り返しご連絡する旨を簡潔にお伝えした上で、"
            "他にご質問がないかを尋ねてください。"
            "その際、質問がなければ、このままお電話でお待ちいただいても、"
            "一旦お電話をお切りいただいても構わない旨(いずれの場合も後ほど"
            "担当者より折り返しご連絡する旨)を必ずお伝えください。"
        )

    slots = state.get("slots", {}) or {}
    got = [k for k in ("name", "phone", "date") if slots.get(k)]
    first_time = not got
    base = (
        "\nこの件はその場では対応できないため、担当者が折り返しご連絡します。"
        "まだ取得できていない情報は次のとおりです: " + "、".join(need) + "。\n"
        "重要: お客様が実際にその情報をお話しになるまで、取得済みとして扱わないでください。"
        "直前の発話に含まれていなかった項目は、お礼を述べずにもう一度お尋ねください。\n"
        "最優先事項: お客様が別の質問をしていても、まずその質問に一言だけ短く触れてから、"
        "必ず上記の不足項目を尋ねてください。質問への回答を優先して不足項目を尋ね忘れることは"
        "絶対に避けてください。"
    )
    if first_time:
        return base + (
            "\n【必須】今回の応答の中で、上記をまとめて一度にお尋ねしてください。"
            "お詫びや折り返しのご案内だけで終わらせず、必ず質問を含めます。"
            "この応答に限り3文・90字まで許容します。"
            "例:「担当者より折り返しご連絡いたします。お名前、お客様のお電話番号、"
            "ご用件をまとめてお聞かせいただけますでしょうか」"
        )
    return base + (
        "\n取得済みの項目は再度尋ねず、不足している項目だけを1文で簡潔にお尋ねください。"
    )


# Deterministic safety net on top of _escalation_note(): observed on a real
# call that the reply LLM kept answering the caller's tangential questions
# and silently dropped the "ask for name" instruction turn after turn (the
# 60-char reply cap makes "answer this" and "also ask two new things" compete,
# and the model doesn't reliably prioritize the meta-instruction). After a
# couple of escalated turns with the name still missing, append a fixed,
# code-authored question — not LLM text — so it gets asked regardless of what
# the model chose to do this turn.
NAME_FALLBACK_QUESTION = "念のため、お名前もお伺いしてもよろしいでしょうか。"
NAME_FALLBACK_AFTER_TURNS = 2


def _ensure_name_ask(state: dict, reply_text: str, escalated: bool, blocked: bool) -> str:
    if blocked or not escalated or state["slots"].get("name"):
        state["missing_name_turns"] = 0
        return reply_text
    state["missing_name_turns"] = state.get("missing_name_turns", 0) + 1
    if state["missing_name_turns"] < NAME_FALLBACK_AFTER_TURNS:
        return reply_text
    if "名前" in reply_text:   # the model already asked this turn
        return reply_text
    return reply_text.rstrip("。") + "。" + NAME_FALLBACK_QUESTION


# Same deterministic-safety-net pattern as NAME_FALLBACK_QUESTION above, for
# the same reason: on a real run of this exact flow, the offer reply came
# back as "ありがとうございます。担当者より、改めてご連絡させていただきます。
# 他に何かご質問はございますでしょうか。" — thanks + "anything else?", but the
# actual "you can wait on the line or hang up, we'll call back either way"
# instruction got squeezed out by the same 60-char reply cap. Without that
# instruction actually being spoken, the caller is back to not knowing what
# to do next — the exact complaint this whole change exists to fix — so it
# can't be left to the model to reliably include.
HANDOFF_OFFER_FALLBACK = (
    "このままお電話でお待ちいただいても、一旦お切りいただいても、"
    "後ほど担当者より折り返しご連絡いたします。"
)


def _ensure_handoff_offer(reply_text: str, offering_handoff: bool) -> str:
    if not offering_handoff:
        return reply_text
    if "お待ち" in reply_text and ("切" in reply_text or "折り返し" in reply_text):
        return reply_text   # the model already covered it this turn
    return reply_text.rstrip("。") + "。" + HANDOFF_OFFER_FALLBACK


def _direct_reply_trace() -> dict:
    """Synthetic trace row for a reply served straight from the FAQ YAML — no LLM
    call, so no ledger row and zero cost. Surfaced in the demo trace as the win
    it is (a confident FAQ hit that never touched a reply model)."""
    return {
        "stage": "reply", "requested_model": "faq/direct (no LLM)",
        "served_model": "faq/direct", "prompt_tokens": 0, "completion_tokens": 0,
        "reasoning_tokens": 0, "cached_tokens": 0, "cost_usd": 0.0,
        "latency_ms": 0, "status": 200, "attempt": 1, "error": None,
        "finish_reason": "faq_direct",
    }


# (retrieve is now real — see app/faq.py, wired into process_turn below.)


# --- JSON parsing helpers ------------------------------------------------

_TIMESTAMP_TOKEN = re.compile(r"\b\d{1,2}:\d{2}\b")


def _looks_like_timestamps(text: str) -> bool:
    """True when the transcript is really a run of audio timestamps (the
    gemini failure mode: '00:00 00:01 00:02 …'), not content. Requires ≥3 time
    tokens AND almost nothing else, so a caller saying a real time (「午後3時」,
    or even '15:00から16:00') is NOT flagged."""
    if not text:
        return False
    if len(_TIMESTAMP_TOKEN.findall(text)) < 3:
        return False
    remainder = _TIMESTAMP_TOKEN.sub("", text)
    remainder = re.sub(r"[\s　、。,.-]", "", remainder)
    return len(remainder) <= 4


_SPECIAL_TOKEN = re.compile(r"<\|[a-z_]+\|>")
# Quotes optional: a live probe returned '{"お電話つながっておりますでしょうか。}'.
_JSON_WRAPPED = re.compile(r'^\{\s*(?:"(?:transcript|transcription|text)"\s*:\s*)?"?(.*?)"?\s*\}$', re.DOTALL)


def _clean_transcript(text) -> str:
    """Undo the gpt-audio fallback's output quirks so they never reach the
    caller-facing text or the DB: a leaked '<|im_sep|>' control token, and the
    transcript wrapped as {"transcript": "..."} despite being told not to."""
    t = _SPECIAL_TOKEN.sub("", text or "").strip()
    m = _JSON_WRAPPED.match(t)
    if m:
        try:
            t = json.loads(f'"{m.group(1)}"')
        except json.JSONDecodeError:
            t = m.group(1)
    return t.strip()


def _extract_json(text: str) -> dict:
    """Parse a JSON object out of a model reply, tolerating markdown fences and
    surrounding prose."""
    if not text:
        raise ValueError("empty model response")
    t = text.strip()
    t = re.sub(r"^```(?:json)?", "", t).strip()
    t = re.sub(r"```$", "", t).strip()
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.DOTALL)
        if m:
            return json.loads(m.group(0))
        raise


# --- pipeline stages -----------------------------------------------------

async def _transcribe(call_id, turn_index, audio_b64, audio_format, traces) -> str:
    """Audio -> faithful transcript text, using the accurate model. No intent
    classification here (that biases the transcript toward the menu)."""
    audio_part = {"type": "input_audio", "input_audio": {"data": audio_b64, "format": audio_format}}
    content = [{"type": "text", "text": TRANSCRIBE_INSTRUCTION}, audio_part]
    # The cross-provider fallback needs its own request shape (see the
    # TRANSCRIBE_FALLBACK comment); messages here overrides the primary's.
    fallback_kwargs = {
        **TRANSCRIBE_FALLBACK_KWARGS,
        "messages": [
            {"role": "system", "content": TRANSCRIBE_FALLBACK_INSTRUCTION},
            {"role": "user", "content": [audio_part]},
        ],
    }
    # NB: gemini-2.5-flash reasons ~260-290 tokens even for plain transcription,
    # so the budget must clear that or the transcript truncates mid-sentence —
    # which silently cuts phone numbers in half. Same trap as the reply stage.
    resp, trace = await asyncio.to_thread(
        call_llm, "transcribe", TRANSCRIBE_MODEL,
        call_id=call_id, turn_index=turn_index, fallback_model=TRANSCRIBE_FALLBACK,
        fallback_kwargs=fallback_kwargs,
        messages=[{"role": "user", "content": content}], max_tokens=TRANSCRIBE_MAX_TOKENS,
    )
    traces.append(trace)
    if trace.get("finish_reason") == "length":
        resp, trace = await asyncio.to_thread(
            call_llm, "transcribe", TRANSCRIBE_MODEL,
            call_id=call_id, turn_index=turn_index, fallback_model=TRANSCRIBE_FALLBACK,
            fallback_kwargs=fallback_kwargs,
            messages=[{"role": "user", "content": content}],
            max_tokens=TRANSCRIBE_MAX_TOKENS * 2,
        )
        traces.append(trace)
    return _clean_transcript(resp.choices[0].message.content)


async def _classify(call_id, turn_index, transcript, traces) -> dict:
    """Transcript text -> {intent, slots, confidence}. Cheap text-only model,
    retried once with a JSON-only reminder on parse failure."""
    instruction = INTENT_INSTRUCTION
    for _attempt in range(2):
        resp, trace = await asyncio.to_thread(
            call_llm, "intent", INTENT_MODEL,
            call_id=call_id, turn_index=turn_index,
            fallback_model=INTENT_FALLBACK, fallback_kwargs=INTENT_FALLBACK_KWARGS,
            messages=[{"role": "user", "content": f"{instruction}\n\n発話:「{transcript}」"}],
            max_tokens=150,
        )
        traces.append(trace)
        try:
            data = _extract_json(resp.choices[0].message.content or "")
            intent = data.get("intent", "other")
            if intent not in INTENT_VOCAB:
                intent = "other"
            return {
                "intent": intent,
                "slots": data.get("slots") or {},
                "wants_to_end": bool(data.get("wants_to_end", False)),
                "confidence": float(data.get("confidence", 0.0) or 0.0),
            }
        except (ValueError, json.JSONDecodeError):
            instruction = INTENT_INSTRUCTION + "\n有効なJSONオブジェクトのみを返してください。"
    return {"intent": "other", "slots": {}, "wants_to_end": False, "confidence": 0.0}


async def _reply(call_id, turn_index, state, intent, faq_context, escalated, traces):
    """Generate the Japanese reply: grounded in FAQ context when answering, or a
    polite escalation that actively collects missing caller info. Never both."""
    system = _build_reply_system()
    if escalated or not faq_context:
        system += _escalation_note(state, intent)
    else:
        system += REPLY_GROUNDING_NOTE + "\n\n".join(faq_context)

    messages = [{"role": "system", "content": system}]
    for t in state["turns"]:
        role = "user" if t["role"] == "caller" else "assistant"
        messages.append({"role": role, "content": t["text"]})

    resp, trace = await asyncio.to_thread(
        call_llm, "reply", REPLY_MODEL,
        call_id=call_id, turn_index=turn_index, fallback_model=REPLY_FALLBACK,
        messages=messages, max_tokens=REPLY_MAX_TOKENS,
    )
    traces.append(trace)
    # Truncation guard: if the reply hit the token ceiling (a reasoning-heavy
    # model can do this and leak its English planning text), retry once with a
    # much larger budget so a fragment never reaches the caller.
    if trace.get("finish_reason") == "length":
        resp, trace = await asyncio.to_thread(
            call_llm, "reply", REPLY_MODEL,
            call_id=call_id, turn_index=turn_index, fallback_model=REPLY_FALLBACK,
            messages=messages, max_tokens=REPLY_MAX_TOKENS * 4,
        )
        traces.append(trace)
    return (resp.choices[0].message.content or "").strip()


async def _tts(call_id, turn_index, text, traces) -> str:
    """Reply text -> WAV bytes -> base64 string."""
    resp, trace = await asyncio.to_thread(
        call_llm, "tts", TTS_MODEL,
        call_id=call_id, turn_index=turn_index, endpoint="speech",
        input=text, voice=TTS_VOICE, response_format="wav",
    )
    traces.append(trace)
    return base64.b64encode(resp.content).decode("ascii")


# --- public entry point --------------------------------------------------

PIPELINE_ERROR_MESSAGE = (
    "申し訳ございません。只今システムが混み合っております。"
    "お手数ですが、少し経ってからもう一度お試しいただけますでしょうか。"
)

# After this many pipeline failures IN A ROW for the same call, stop
# repeating the generic apology (a caller stuck hearing it every turn with
# no resolution is worse than being direct about the outage).
MAX_CONSECUTIVE_FAILURES = 2

# Don't tell the caller to call back — keep them "on the line" for a human.
# This demo has no live-transfer mechanism, so the honest equivalent of
# "hand off to a person" is: don't end the call, and make sure the ticket
# is impossible for an operator to miss.
CONNECTING_MESSAGE = (
    "申し訳ございません、システムに一時的な問題が発生しております。"
    "担当者にお繋ぎいたしますので、少々そのままお待ちください。"
)
# Outside business hours nobody's there to hand off to anyway, so ending the
# call here is fine. Generic on purpose — hours are per-weekday and
# settings-editable now, so a specific time here would drift out of sync.
# The SPOKEN audio (closed.wav) can still mention specific hours since it's
# regenerated from current settings whenever they change (see
# static/audio/closed.wav generation via /api/settings/audio/regenerate) — it's
# pre-recorded, NOT generated live, since this fires exactly when the TTS
# API might also be the thing that's down.
CLOSED_MESSAGE = (
    "申し訳ございません。ただいま営業時間外のため、お電話を承ることができません。"
    "恐れ入りますが、営業時間内に改めておかけ直しください。"
)
_CLOSED_AUDIO_PATH = Path(__file__).resolve().parents[1] / "static" / "audio" / "closed.wav"


def _is_business_hours() -> bool:
    return settings.is_open_now()


def _closed_audio_b64() -> str | None:
    try:
        return base64.b64encode(_CLOSED_AUDIO_PATH.read_bytes()).decode("ascii")
    except OSError:
        return None


def _closed_spoken_text() -> str:
    """The audio-only spoken version of CLOSED_MESSAGE — allowed to mention
    specific hours (unlike the generic on-screen CLOSED_MESSAGE) since this
    is only ever baked into closed.wav via an explicit regenerate action,
    never spoken live from this string directly."""
    hours = [h for h in settings.get_business_hours()
             if not h["is_closed"] and h.get("open_time") and h.get("close_time")]
    hours_text = ""
    if hours:
        # A single shared schedule for the spoken summary — a business
        # needing per-day spoken detail here is out of scope.
        h = hours[0]
        hours_text = f"営業時間は{h['open_time']}から{h['close_time']}です。"
    return (
        "申し訳ございません。ただいまシステムに問題が発生しており、"
        "また営業時間外のため、お電話を承ることができません。"
        f"{hours_text}恐れ入りますが、営業時間内に改めておかけ直しください。"
    )


def regenerate_closed_audio(client=None) -> bool:
    """Regenerate static/audio/closed.wav from current settings (voice + business
    hours). A live TTS call — explicit admin action only, never automatic,
    so a failure here can't silently break the one message that's supposed
    to survive a TTS outage. Returns False (leaving the existing file
    untouched) on any failure."""
    text = _closed_spoken_text()
    voice = settings.get("tts_voice") or TTS_VOICE
    try:
        resp, _trace = call_llm(
            "tts", TTS_MODEL, endpoint="speech", client=client,
            input=text, voice=voice, response_format="wav",
        )
    except Exception:
        return False
    _CLOSED_AUDIO_PATH.write_bytes(resp.content)
    return True


async def process_turn(call_id: str, audio_bytes: bytes, audio_format: str = "wav") -> dict:
    """Run one caller turn end to end. Returns the Stage-2 turn JSON."""
    state = get_state(call_id)
    turn_index = state["turn_index"]
    traces: list[dict] = []

    try:
        # 0) budget caps — end the call politely on breach (denial-of-wallet guard).
        ok, reason = guard.check_budgets(call_id, state)
        if not ok:
            reply_text = guard.BUDGET_CLOSING
            reply_audio_b64 = await _tts(call_id, turn_index, reply_text, traces)
            ledger.log_turn(call_id, turn_index, caller_text=None,
                            agent_text=reply_text, intent="budget", escalated=True)
            state["turn_index"] = turn_index + 1
            return _turn_response(call_id, turn_index, "", "budget", reply_text,
                                  reply_audio_b64, True, traces,
                                  ended=True, budget_reason=reason,
                                  awaiting_operator=True)

        audio_b64 = base64.b64encode(audio_bytes).decode("ascii")

        # 1) transcribe (audio -> text) with the accurate model
        transcript = await _transcribe(call_id, turn_index, audio_b64, audio_format, traces)

        # 1b) ASR-failure guard: empty (couldn't hear) or a run of audio timestamps
        #     ("00:00 00:01 …"). Don't store or act on garbage — ask to repeat, no
        #     classify/guard/retrieve/reply calls.
        if not transcript or _looks_like_timestamps(transcript):
            reply_audio_b64 = await _tts(call_id, turn_index, ASR_RETRY_MESSAGE, traces)
            ledger.log_turn(call_id, turn_index, caller_text=None,
                            agent_text=ASR_RETRY_MESSAGE, intent="unclear", escalated=True)
            state["turn_index"] = turn_index + 1
            return _turn_response(call_id, turn_index, "", "unclear",
                                  ASR_RETRY_MESSAGE, reply_audio_b64, True, traces)

        # 1c) classify intent / slots / confidence on the text (cheap model)
        meta = await _classify(call_id, turn_index, transcript, traces)
        intent = meta["intent"]
        confidence = meta["confidence"]
        asr = meta  # slots consumed below

        # 2) guard — real prompt-injection / abuse screen on the transcript.
        verdict, guard_trace = await asyncio.to_thread(
            guard.screen, transcript, call_id=call_id, turn_index=turn_index,
        )
        if guard_trace:
            traces.append(guard_trace)
        blocked = verdict["verdict"] == "BLOCK"

        # record the caller turn (raw, in-memory) + accumulate slots
        state["turns"].append({"role": "caller", "text": transcript})
        state["intent"] = intent
        for k, v in (asr.get("slots") or {}).items():
            if k in state["slots"] and v:
                state["slots"][k] = v

        # A guard BLOCK takes priority over an end-call request — that's a
        # more serious signal and gets the standard refusal, not a polite
        # goodbye.
        wants_to_end = bool(asr.get("wants_to_end")) and not blocked

        # Was the caller already explicitly offered "anything else? you can
        # wait on the line or hang up, we'll call back either way" on a
        # previous turn (see the `offering_handoff` branch below)? If so and
        # this turn doesn't look like a new question, close the call out now
        # instead of looping — see _is_new_question().
        handoff_offered_before = bool(state.get("handoff_offered"))
        handoff_closing = (
            handoff_offered_before
            and not blocked
            and not wants_to_end
            and not _is_new_question(intent, confidence, blocked)
        )
        offering_handoff = False

        if blocked:
            # Skip retrieve + reply entirely — the blocked path is cheaper than the
            # normal path (ties #7 to #6) and gives no injection surface.
            reply_text = guard.BLOCK_REFUSAL
            escalated = True
        elif wants_to_end:
            # Caller explicitly asked to stop — acknowledge and end, don't
            # re-ask for anything still missing. Whatever was already
            # captured (e.g. a phone number given before they declined to
            # continue) is still enough to keep the ticket actionable — see
            # briefing.py's archive rule (phone alone is enough).
            intent = "end_requested"
            reply_text = END_CALL_MESSAGE
            escalated = True
        elif handoff_closing:
            # Caller isn't asking anything new after being offered the
            # choice to wait or hang up — whichever they picked (or said
            # nothing at all), this demo treats it the same: the AI's part
            # is done and a human will follow up.
            reply_text = HANDOFF_CLOSING_MESSAGE
            escalated = True
            state["handoff_offered"] = False
        else:
            # A genuine new question after an offer — answer it normally
            # below; the offer re-triggers if slots are still all filled
            # once this question is answered.
            state["handoff_offered"] = False

            # 3) retrieve (real RAG)
            faq_hits, retrieve_trace = await asyncio.to_thread(
                faq.search, transcript, 3, call_id=call_id, turn_index=turn_index,
            )
            if retrieve_trace:
                traces.append(retrieve_trace)
            faq_context = [f"Q: {e['q']}\nA: {e['a']}" for e, _score in faq_hits]
            top_score = faq_hits[0][1] if faq_hits else 0.0
            escalated = should_escalate(intent, confidence, bool(faq_context))

            # 4) reply — confident FAQ hit speaks the canned YAML (no LLM); otherwise
            #    a grounded LLM reply or a polite, slot-gathering escalation.
            if FAQ_DIRECT_ENABLED and not escalated and faq_hits and top_score >= FAQ_DIRECT_THRESHOLD:
                reply_text = faq_hits[0][0]["a"]
                traces.append(_direct_reply_trace())
            else:
                reply_text = await _reply(
                    call_id, turn_index, state, intent,
                    [] if escalated else faq_context, escalated, traces,
                )
            if escalated and not _missing_slots(state, intent):
                # Everything needed is collected — this turn's reply is the
                # "anything else? wait or hang up" offer (see
                # _escalation_note()'s `not need` branch).
                offering_handoff = True
                state["handoff_offered"] = True
                reply_text = _ensure_handoff_offer(reply_text, offering_handoff)
        if not wants_to_end:
            # Would otherwise defeat the whole point — appending a "please
            # also give your name" onto the fixed goodbye message.
            reply_text = _ensure_name_ask(state, reply_text, escalated, blocked)
        state["turns"].append({"role": "agent", "text": reply_text})

        # 5) tts
        reply_audio_b64 = await _tts(call_id, turn_index, reply_text, traces)

        # persist the turn — both sides PII-masked before touching the DB. The
        # agent routinely echoes numbers back to confirm them ("090-1234-5678で
        # 承知いたしました"), so agent_text needs the same masking caller_text
        # gets or the caller's own confirmed number leaks straight back into
        # storage. reply_text itself stays unmasked for TTS/the live response —
        # only the copy written here changes.
        ledger.log_turn(
            call_id, turn_index, caller_text=guard.mask_pii(transcript),
            agent_text=guard.mask_pii(reply_text), intent=intent, confidence=confidence,
            escalated=escalated,
        )
        state["turn_index"] = turn_index + 1
        state["consecutive_failures"] = 0  # this turn made it through cleanly

        return _turn_response(call_id, turn_index, transcript, intent, reply_text,
                              reply_audio_b64, escalated, traces, blocked=blocked,
                              ended=wants_to_end or handoff_closing,
                              awaiting_operator=handoff_closing,
                              offering_handoff=offering_handoff)

    except Exception as e:
        # Any stage above can still raise once BOTH the primary and fallback
        # model attempts are exhausted (call_llm retries once, then gives up)
        # — e.g. a sustained OrcaRouter degradation/outage. A live caller
        # can't be left on a request that eventually 500s. Print it — this
        # was previously swallowed silently, which meant diagnosing a real
        # incident required digging through the DB instead of just reading
        # the console.
        print(f"[pipeline] turn {turn_index} for call {call_id} failed: "
              f"{type(e).__name__}: {e}", flush=True)
        state["consecutive_failures"] = state.get("consecutive_failures", 0) + 1

        ended = False
        awaiting_operator = False
        if state["consecutive_failures"] >= MAX_CONSECUTIVE_FAILURES:
            if _is_business_hours():
                # CONNECTING_MESSAGE promises a human callback — actually end
                # the call here instead of leaving the caller looping with
                # nothing happening (same bug as the escalation-handoff case
                # above, same fix: don't say "an operator will handle it"
                # without also ending the call).
                reply_text = CONNECTING_MESSAGE
                reply_audio_b64 = None
                ended = True
                awaiting_operator = True
                try:
                    reply_audio_b64 = await _tts(call_id, turn_index, reply_text, traces)
                except Exception:
                    pass  # even TTS is down — a text-only reply still beats a 500
            else:
                reply_text = CLOSED_MESSAGE
                reply_audio_b64 = _closed_audio_b64()
                ended = True
        else:
            # First failure — might just be a one-off blip, keep it generic.
            reply_text = PIPELINE_ERROR_MESSAGE
            reply_audio_b64 = None
            try:
                reply_audio_b64 = await _tts(call_id, turn_index, reply_text, traces)
            except Exception:
                pass

        ledger.log_turn(call_id, turn_index, caller_text=None,
                        agent_text=reply_text, intent="error", escalated=True)
        state["turn_index"] = turn_index + 1
        return _turn_response(call_id, turn_index, "", "error",
                              reply_text, reply_audio_b64, True, traces,
                              ended=ended, awaiting_operator=awaiting_operator)
