# つなぎ Tsunagi — AI first-responder for Japanese call centres

[日本語](README.md) | **English**

<!-- TODO(Stage 8): replace with the real demo GIF -->
![Tsunagi demo](docs/demo.gif)

When the queue is long or the office is closed, the call forwards to Tsunagi. It
answers in Japanese, understands the caller, resolves what it can from the
company FAQ, and for everything else records a **structured handoff brief** so a
human operator can call back already knowing everything. **失注防止** — preventing
lost business — not replacing operators.

**Design principle (non-negotiable): the AI receives and relays. It never acts
irreversibly.** No confirming orders, no cancelling contracts, no changing
records. Every state change goes through a human. That is both the security story
and the sales story.

Turn-based (~2–3s), browser as the transport — a deliberate trade-off that lets
us route a different model to each pipeline stage, which is where the measured
cost reduction comes from.

## Architecture

**OrcaRouter is the routing layer.** Every LLM call goes through one `call_llm`
wrapper pointed at `https://api.orcarouter.ai/v1` (OpenAI SDK, changed
`base_url`). Each pipeline stage requests the cheapest model that is good enough
— one key, one bill, prices pulled live from `/v1/models`.

```mermaid
flowchart LR
    Caller[["📞 Caller (browser mic)"]] -->|WAV| API[FastAPI /api/turn]
    API --> ASR
    subgraph Pipeline
      ASR["asr_intent<br/>gemini-2.5-flash-lite"] --> GUARD["guard<br/>qwen3.7-flash · reasoning off"]
      GUARD -->|BLOCK| REFUSE["fixed refusal<br/>(skips reply — cheaper)"]
      GUARD -->|ALLOW| RET["retrieve<br/>text-embedding-3-small"]
      RET -->|cosine ≥ 0.85| DIRECT["FAQ answer<br/>(no LLM, $0)"]
      RET -->|else| REPLY["reply<br/>gemini-2.5-flash-lite"]
      RET -->|no match / action| ESC["escalate + gather slots"]
      DIRECT --> TTS
      REPLY --> TTS
      ESC --> TTS["tts<br/>gpt-4o-mini-tts"]
    end
    TTS -->|audio + trace + cost| API
    API -->|on end| BRIEF["briefing<br/>claude-sonnet-5 → operator card"]
    ASR -.every call.-> LEDGER[("SQLite cost ledger")]
    GUARD -.-> LEDGER
    REPLY -.-> LEDGER
    TTS -.-> LEDGER
```

| Stage | Model | Why this tier |
|---|---|---|
| `asr_intent` | `google/gemini-2.5-flash-lite` | Audio → transcript + intent + slots in one cheap call (0 reasoning) |
| `guard` | `qwen/qwen3.7-flash` (reasoning off) | Injection screen; a BLOCK skips the reply → cheaper than answering |
| `retrieve` | `openai/text-embedding-3-small` | Cosine FAQ match; near-free |
| `reply` | `google/gemini-2.5-flash-lite` | Clean 敬語 reply, no reasoning waste (confident FAQ hits skip it entirely) |
| `tts` | `openai/gpt-4o-mini-tts` | Speech out (Gemini TTS is unavailable via OrcaRouter) |
| `briefing` | `anthropic/claude-sonnet-5` | Once per call — quality where it counts, for the operator card |

Failover: the reply stage retries once on `google/gemini-3.6-flash`.

## Measured cost (実測)

Same 10 recorded utterances, naive `orcarouter/auto` vs. our explicit tiering.
Full method + per-stage table: [`docs/experiment_results.md`](docs/experiment_results.md).

| Mode | Cost / turn | Reasoning tokens | Mean latency |
|---|--:|--:|--:|
| Naive `orcarouter/auto` | $0.001700 (¥0.26) | 7,941 | 24.6 s |
| **Explicit tiering** | **$0.000157 (¥0.02)** | **0** | **9.5 s** |

**90.8% cheaper (10.8×), reasoning tokens 7,941 → 0, and ~2.5× faster** — same 10
utterances. Auto routed the reply to a large reasoning model; explicit tiering +
the FAQ-direct shortcut + reasoning-off eliminate the waste. (Per single-turn
call; a full multi-turn call adds turns and one `claude-sonnet-5` briefing.)

At ~¥8 per call vs ~¥100 of operator time for the same 3 minutes, Tsunagi
replaces overflow capacity, not people.

## Security (機密データを預けられる設計か)

- **Boundary rule** — the AI never confirms, cancels, modifies, or promises. It
  records and relays. This collapses the whole "agent was tricked into doing X"
  risk class; a caller demanding an immediate cancellation gets a handoff, not a
  confirmation (enforced + tested).
- **Prompt-injection guard** — a cheap qwen screen runs before the reply model;
  on BLOCK it returns a fixed refusal and skips the expensive call (the blocked
  path is *cheaper* — this ties security to cost).
- **PII masking before any DB write** — phone numbers (incl. spoken の/space
  forms), postal codes, card-like digit runs, emails. Raw audio is not retained.
- **Budget caps** — per-call and per-day USD/turn limits from `.env`; an
  unbounded agent loop is a denial-of-wallet vulnerability.

## Setup

Requires Python 3.11+ and an OrcaRouter API key.

```bash
cp .env.example .env          # then paste your ORCAROUTER_API_KEY
pip install -r requirements.txt
uvicorn app.main:app          # open http://127.0.0.1:8000
```

Models are warmed on boot so the first call isn't cold; set `WARMUP=0` to skip.
Run the tests with `python -m pytest tests/`.

## Future work

**Warm transfer on operator availability.** When an operator frees up mid-call,
Tsunagi doesn't interrupt — it finishes the exchange, and if the matter is
unresolved, hands over *together with the collected brief* (name, intent, slots)
so the operator opens already knowing everything and the caller never explains
twice. 「途中で切り替えるのではなく、AIが集めた情報ごと引き継ぎます。」

---

_Built for AI HACK 2026. OrcaRouter is the routing layer throughout._
