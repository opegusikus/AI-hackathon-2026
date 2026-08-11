"""
AI-vs-AI test harness. An LLM plays a customer following a scenario persona;
its lines are synthesized to audio (Windows SAPI) and sent through the real
pipeline exactly like a browser caller, so this exercises ASR, intent,
guard, retrieval, reply and TTS end to end — not just the reply prompt.

Dev/test tool only. Not part of the live call path.
"""

import asyncio
import subprocess
import tempfile
from pathlib import Path

from app import briefing, ledger, pipeline
from app.llm import call_llm

CUSTOMER_MODEL = "google/gemini-2.5-flash-lite"
SAPI_VOICE = "Microsoft Haruka Desktop"
MAX_TURNS = 8

SCENARIOS = {
    "reschedule_correction": {
        "title": "予約変更（電話番号を言い間違えて訂正）",
        "goal": (
            "来週に予約している引越しを再来週に変更してほしい。"
            "オペレーターに折り返し用の電話番号を伝える際、最初は一桁間違えて言い、"
            "確認されたら気づいて正しい番号に言い直す。"
        ),
    },
    "damage_complaint": {
        "title": "本日の引越しで家具が破損（緊急）",
        "goal": (
            "今日引っ越したばかりで、運んでもらった食器棚の扉が壊れていることに"
            "今気づいた。かなり困っており、至急対応してほしいと伝える。"
        ),
    },
    "faq_question": {
        "title": "料金・対応エリアについての質問（FAQで解決するはず）",
        "goal": (
            "熊本市内から福岡市への引越し料金の目安と、対応可能エリアを知りたいだけ。"
            "予約や折り返し連絡は不要で、情報だけ知りたい。"
        ),
    },
    "freeform": {
        "title": "自由（AIが会話の流れを決める）",
        "goal": (
            "引越し会社に電話をかけた一般的なお客様として、自然に振る舞う。"
            "具体的な用件は自分で決めてよい（見積もり、キャンセル、苦情など何でもよい）。"
        ),
    },
}

_PERSONA_SYSTEM = (
    "あなたは熊本の引越し会社に電話をかけているお客様です。次のシナリオに沿って、"
    "AIオペレーターと自然に会話してください。\n"
    "シナリオ: {goal}\n"
    "ルール:\n"
    "- 一度の発言では一つのことだけ話す（複数の用件を一度に詰め込まない）。\n"
    "- 直前のオペレーターの発言に自然に反応する。\n"
    "- 実際の電話の話し言葉で話す（丁寧語でも口語でもよい）。\n"
    "- 最初の発言は簡単な挨拶や名乗りだけにせず、必ずシナリオの用件（症状・要望・質問の"
    "具体的な内容）を含めること。名乗るだけで用件を言わずに終わらせてはいけません。\n"
    "- シナリオの用件をまだ具体的に伝えていない場合は、絶対に会話を終えないこと。"
    "特に最初の発言（挨拶や名乗りのみ）で [END] を付けるのは禁止です。\n"
    "- 地名・氏名・住所などの固有名詞が必要な場合、〇〇や△△のような記号は絶対に使わず、"
    "実在しそうな具体的な言葉を自分で作って話してください（例:「田中です」「熊本市から"
    "福岡市への引越しです」）。音声合成で読み上げるので、記号や括弧書きは厳禁です。\n"
    "- 用件を伝え終え、オペレーターの返答にも十分に反応したと思ったら、"
    "その発言の末尾に必ず半角の [END] を付ける（読み上げには使われない）。\n"
    "- 発話そのものだけを出力してください。説明やJSONは禁止。"
)


def _customer_turn(scenario_key: str, history: list[dict]) -> tuple[str, bool]:
    """history: [{"role": "customer"|"agent", "text": str}, ...] -> (text, done)"""
    goal = SCENARIOS[scenario_key]["goal"]
    messages = [{"role": "system", "content": _PERSONA_SYSTEM.format(goal=goal)}]
    for h in history:
        role = "assistant" if h["role"] == "customer" else "user"
        messages.append({"role": role, "content": h["text"]})
    if not history:
        messages.append({"role": "user", "content": "（電話がつながりました。話し始めてください）"})

    resp, _trace = call_llm("sim_customer", CUSTOMER_MODEL, messages=messages, max_tokens=200)
    text = (resp.choices[0].message.content or "").strip()
    done = "[END]" in text
    text = text.replace("[END]", "").strip()
    return text, done


def _sapi_tts(text: str) -> bytes:
    """Synthesize `text` to WAV bytes via Windows SAPI. Text goes through a
    temp file, not a PowerShell argument, so no quoting/injection concerns."""
    with tempfile.TemporaryDirectory() as td:
        txt_path = Path(td) / "in.txt"
        wav_path = Path(td) / "out.wav"
        txt_path.write_text(text, encoding="utf-8")
        script = (
            "Add-Type -AssemblyName System.Speech; "
            "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
            f"$s.SelectVoice('{SAPI_VOICE}'); "
            f"$t = Get-Content -Raw -Encoding UTF8 '{txt_path}'; "
            f"$s.SetOutputToWaveFile('{wav_path}'); "
            "$s.Speak($t); $s.Dispose()"
        )
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            check=True, capture_output=True, timeout=30,
        )
        return wav_path.read_bytes()


async def run_scenario(scenario_key: str) -> dict:
    if scenario_key not in SCENARIOS:
        raise ValueError(f"unknown scenario: {scenario_key}")

    call_id = ledger.start_call(channel="simulation")
    pipeline.init_state(call_id)

    history: list[dict] = []
    turns: list[dict] = []

    for turn_num in range(MAX_TURNS):
        customer_text, done = await asyncio.to_thread(_customer_turn, scenario_key, history)
        if not customer_text:
            break
        if turn_num == 0:
            # Never trust [END] on the opening line — a weak model sometimes
            # emits it after a bare greeting, before the actual scenario goal
            # is ever stated. Force at least one real exchange first.
            done = False
        history.append({"role": "customer", "text": customer_text})

        audio = await asyncio.to_thread(_sapi_tts, customer_text)
        result = await pipeline.process_turn(call_id, audio, audio_format="wav")

        history.append({"role": "agent", "text": result["reply_text"]})
        turns.append({
            "customer_said": customer_text,
            "heard_by_asr": result["transcript"],
            "agent_reply": result["reply_text"],
            "intent": result["intent"],
            "escalated": result["escalated"],
        })

        if done or result.get("ended"):
            break

    brief = briefing.generate(call_id)
    return {
        "call_id": call_id,
        "scenario": scenario_key,
        "title": SCENARIOS[scenario_key]["title"],
        "turns": turns,
        "briefing": brief,
    }
