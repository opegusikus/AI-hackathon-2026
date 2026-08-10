"""
T-01 — Audio round-trip spike.

Goal: prove OrcaRouter can take audio IN (-> Japanese transcript) and give
audio OUT (TTS -> WAV). Standalone, no framework, no DB, no error handling
beyond printing. Everything downstream depends on the answer this produces.

Run:
    python scratch/stage0.py

Writes:
    scratch/out.wav          (TTS output, if audio-out works)
Prints:
    which audio-IN request format worked, the transcript, raw response JSON,
    token usage and latency for both directions.
"""

import base64
import json
import os
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv
from openai import OpenAI

# --- config ---------------------------------------------------------------

BASE_URL = "https://api.orcarouter.ai/v1"
ASR_MODEL = "google/gemini-2.5-flash-lite"
TTS_MODEL = "google/gemini-2.5-flash-preview-tts"
TTS_FALLBACK_MODEL = "openai/gpt-4o-mini-tts"
STT_FALLBACK_MODEL = "openai/whisper-1"  # last-resort dedicated STT

HERE = Path(__file__).resolve().parent
IN_WAV = HERE / "test_ja.wav"
OUT_WAV = HERE / "out.wav"

ASR_PROMPT = "この音声を日本語で文字起こししてください。文字起こしのテキストだけを返してください。"
TTS_TEXT = "お電話ありがとうございます。ただいま担当者におつなぎしますので、少々お待ちください。"


def hr(title: str) -> None:
    print("\n" + "=" * 70)
    print(title)
    print("=" * 70)


def dump_usage(usage) -> None:
    """Print token usage defensively — field shapes vary by provider."""
    if usage is None:
        print("  usage: (none returned)")
        return
    try:
        data = usage.model_dump() if hasattr(usage, "model_dump") else dict(usage)
    except Exception:
        data = {"prompt_tokens": getattr(usage, "prompt_tokens", None),
                "completion_tokens": getattr(usage, "completion_tokens", None),
                "total_tokens": getattr(usage, "total_tokens", None)}
    print("  usage:", json.dumps(data, ensure_ascii=False))


# --- audio IN: three approaches, first that works wins --------------------

def attempt_a_input_audio(client: OpenAI, audio_b64: str):
    """(a) OpenAI chat-completions with an input_audio content block."""
    t0 = time.perf_counter()
    resp = client.chat.completions.create(
        model=ASR_MODEL,
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": ASR_PROMPT},
                {"type": "input_audio",
                 "input_audio": {"data": audio_b64, "format": "wav"}},
            ],
        }],
    )
    dt = (time.perf_counter() - t0) * 1000
    transcript = resp.choices[0].message.content
    return transcript, resp.model_dump(), resp.usage, dt


def attempt_b_native_gemini(api_key: str, audio_b64: str):
    """(b) OrcaRouter native gemini endpoint type with inline audio data.

    Gemini generateContent takes inline_data parts. The exact OrcaRouter path
    for the native gemini surface is not documented in the brief, so try the
    most likely candidates and use the first that returns 200.
    """
    body = {
        "contents": [{
            "parts": [
                {"text": ASR_PROMPT},
                {"inline_data": {"mime_type": "audio/wav", "data": audio_b64}},
            ],
        }],
    }
    candidate_paths = [
        f"{BASE_URL}/models/{ASR_MODEL}:generateContent",
        f"{BASE_URL}/gemini/models/{ASR_MODEL}:generateContent",
        f"{BASE_URL}/gemini/v1beta/models/{ASR_MODEL}:generateContent",
    ]
    headers = {"Authorization": f"Bearer {api_key}",
               "Content-Type": "application/json",
               "x-goog-api-key": api_key}
    last_err = None
    for url in candidate_paths:
        t0 = time.perf_counter()
        try:
            r = requests.post(url, headers=headers, json=body, timeout=60)
        except Exception as e:  # network-level
            last_err = f"{url} -> {e!r}"
            continue
        dt = (time.perf_counter() - t0) * 1000
        if r.status_code == 200:
            data = r.json()
            transcript = _extract_gemini_text(data)
            usage = data.get("usageMetadata")
            print(f"  (native gemini path that worked: {url})")
            return transcript, data, usage, dt
        last_err = f"{url} -> HTTP {r.status_code}: {r.text[:200]}"
    raise RuntimeError(f"no native gemini path returned 200. last: {last_err}")


def _extract_gemini_text(data: dict) -> str:
    try:
        parts = data["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts)
    except Exception:
        return ""


def attempt_c_dedicated_stt(client: OpenAI):
    """(c) Dedicated STT model via /v1/audio/transcriptions."""
    t0 = time.perf_counter()
    with open(IN_WAV, "rb") as f:
        resp = client.audio.transcriptions.create(
            model=STT_FALLBACK_MODEL,
            file=f,
            language="ja",
        )
    dt = (time.perf_counter() - t0) * 1000
    raw = resp.model_dump() if hasattr(resp, "model_dump") else {"text": getattr(resp, "text", "")}
    usage = getattr(resp, "usage", None)
    return resp.text, raw, usage, dt


def run_audio_in(client: OpenAI, api_key: str, audio_b64: str):
    attempts = [
        ("a) chat.completions input_audio block", lambda: attempt_a_input_audio(client, audio_b64)),
        ("b) native gemini inline_data",          lambda: attempt_b_native_gemini(api_key, audio_b64)),
        ("c) dedicated STT (whisper)",            lambda: attempt_c_dedicated_stt(client)),
    ]
    for label, fn in attempts:
        hr(f"AUDIO IN — trying {label}")
        try:
            transcript, raw, usage, dt = fn()
        except Exception as e:
            print(f"  FAILED: {type(e).__name__}: {e}")
            continue
        print(f"\n  >>> SUCCESS via {label}")
        print(f"  transcript: {transcript!r}")
        print(f"  latency: {dt:.0f} ms")
        dump_usage(usage)
        print("\n  raw response JSON:")
        print(json.dumps(raw, ensure_ascii=False, indent=2, default=str))
        return label
    print("\n  ALL AUDIO-IN APPROACHES FAILED.")
    return None


# --- audio OUT: TTS via /v1/audio/speech ----------------------------------

def run_audio_out(client: OpenAI):
    for model, voice in [(TTS_MODEL, "Kore"), (TTS_FALLBACK_MODEL, "alloy")]:
        hr(f"AUDIO OUT — trying TTS model {model} (voice={voice})")
        t0 = time.perf_counter()
        try:
            resp = client.audio.speech.create(
                model=model,
                voice=voice,
                input=TTS_TEXT,
                response_format="wav",
            )
            audio = resp.content  # bytes
        except Exception as e:
            print(f"  FAILED: {type(e).__name__}: {e}")
            continue
        dt = (time.perf_counter() - t0) * 1000
        OUT_WAV.write_bytes(audio)
        print(f"\n  >>> SUCCESS via {model}")
        print(f"  wrote {OUT_WAV} ({len(audio)} bytes)")
        print(f"  latency: {dt:.0f} ms")
        print("  usage: (audio/speech typically returns no usage object)")
        return model
    print("\n  ALL TTS APPROACHES FAILED.")
    return None


def main():
    load_dotenv(HERE.parent / ".env")
    api_key = os.environ.get("ORCAROUTER_API_KEY")
    if not api_key:
        sys.exit("ERROR: ORCAROUTER_API_KEY not set. Copy .env.example to .env and fill it in.")
    if not IN_WAV.exists():
        sys.exit(f"ERROR: {IN_WAV} not found. Put a short Japanese WAV there first.")

    client = OpenAI(base_url=BASE_URL, api_key=api_key)
    audio_b64 = base64.b64encode(IN_WAV.read_bytes()).decode("ascii")

    in_result = run_audio_in(client, api_key, audio_b64)
    out_result = run_audio_out(client)

    hr("SUMMARY")
    print(f"  audio IN  : {in_result or 'FAILED'}")
    print(f"  audio OUT : {out_result or 'FAILED'}")
    print("  -> record these in scratch/FINDINGS.md")


if __name__ == "__main__":
    main()
