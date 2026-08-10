# Stage 0 / T-01 — Audio round-trip findings

**Date:** 2026-08-09
**Question:** Can OrcaRouter take audio IN (→ Japanese transcript) and give audio
OUT (TTS → WAV)? Everything downstream depends on these two answers.

**Verdict: YES, both directions work** — but TTS must use the OpenAI model, not
Gemini. Details below.

---

## Audio IN — ✅ approach (a): OpenAI `input_audio` content block

The very first approach worked. **No native-Gemini fallback needed.**

- **Endpoint:** `POST /v1/chat/completions`
- **Model:** `google/gemini-2.5-flash-lite`
- **Format:** an `input_audio` content block, base64 WAV + `"format": "wav"`
- **Result:** exact transcript — `もしもし、見積もりの日程を変更したいのですが。`

Token accounting (this matters for the cost ledger):
- Audio is billed as **prompt audio tokens**: `prompt_tokens_details.audio_tokens = 125`
  for a ~4-second clip. `reasoning_tokens = 0` (good — no reasoning on ASR).
- `prompt_tokens = 144`, `completion_tokens = 11`, `total = 155`.
- The served model comes back as `"model": "gemini-2.5-flash-lite"` (note: no
  `google/` prefix in the response — read pricing off the served name).

**Latency: ~19,000 ms on the cold first call.** High. Likely cold-start /
first-token. Must re-measure warm before trusting it; if it stays high, that's a
demo risk worth a note. Not a blocker for T-01.

### Working example (bash/curl)

```bash
# build the JSON body with a base64-encoded WAV, then POST it
B64=$(base64 -w0 scratch/test_ja.wav)   # macOS: base64 -i scratch/test_ja.wav
cat > /tmp/body.json <<JSON
{
  "model": "google/gemini-2.5-flash-lite",
  "messages": [{
    "role": "user",
    "content": [
      {"type": "text", "text": "この音声を日本語で文字起こししてください。"},
      {"type": "input_audio", "input_audio": {"data": "$B64", "format": "wav"}}
    ]
  }]
}
JSON

curl -s https://api.orcarouter.ai/v1/chat/completions \
  -H "Authorization: Bearer $ORCAROUTER_API_KEY" \
  -H "Content-Type: application/json" \
  -d @/tmp/body.json
```

Python (what the pipeline will actually use):

```python
client.chat.completions.create(
    model="google/gemini-2.5-flash-lite",
    messages=[{"role": "user", "content": [
        {"type": "text", "text": "..."},
        {"type": "input_audio", "input_audio": {"data": b64, "format": "wav"}},
    ]}],
)
```

---

## Audio OUT — ✅ `/v1/audio/speech`, but ⚠️ ONLY the OpenAI model

- **Endpoint:** `POST /v1/audio/speech`
- **Working model:** `openai/gpt-4o-mini-tts`, `voice="alloy"`,
  `response_format="wav"` → wrote a valid 319 KB WAV in ~4,300 ms.
- **Gemini TTS is NOT usable via OrcaRouter right now.**
  `google/gemini-2.5-flash-preview-tts` returns:

  ```
  HTTP 500 — {"error": {"message": "not implemented",
    "type": "orcarouter_api_error", "code": "convert_request_failed"}}
  ```

  OrcaRouter cannot convert an `/v1/audio/speech` request for the Gemini TTS
  model. This failed at the request-conversion layer, so voice choice is
  irrelevant — the model simply isn't wired to that endpoint.

### Working example (curl)

```bash
curl -s https://api.orcarouter.ai/v1/audio/speech \
  -H "Authorization: Bearer $ORCAROUTER_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "openai/gpt-4o-mini-tts",
    "voice": "alloy",
    "input": "お電話ありがとうございます。少々お待ちください。",
    "response_format": "wav"
  }' --output scratch/out.wav
```

- `/v1/audio/speech` returns **no usage object** — cost for TTS must be derived
  another way (character count × the model's per-char/token price from the
  pricing table), or logged as a flat per-call estimate. Flag for T-02/ledger.

---

## Architectural consequences (feeds back into `01_ARCHITECTURE.md`)

1. **Audio IN** — plan (a) is confirmed. Drop the native-Gemini and separate-STT
   fallbacks from the critical path; keep (c) whisper only as an emergency.
2. **TTS tier changes.** `01_ARCHITECTURE.md` lists `tts` as
   `google/gemini-2.5-flash-preview-tts` with `openai/gpt-4o-mini-tts` as
   fallback. **Reality: swap them.** `openai/gpt-4o-mini-tts` is now the
   **primary** TTS ($0.60 / $12.00 per 1M); Gemini TTS is unavailable. Update the
   tier map and the cost slide accordingly.
3. **Ledger note:** ASR audio cost is straightforward (prompt audio_tokens exist
   and are priced). **TTS cost is not returned** by the API — the ledger needs a
   deterministic estimate for the `tts` stage rather than parsing `usage`.
4. **Latency watch:** first ASR call was ~19 s. Re-measure warm; if consistently
   slow, consider it in the demo pacing and the "考え中…" UX.

## What was NOT built (per ticket scope)

No server, no DB, no error handling beyond printing. Approaches (b) and (c) were
coded but never needed — (a) won on the first try.
