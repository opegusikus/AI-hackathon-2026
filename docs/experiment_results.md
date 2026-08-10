# Cost experiment — measured (実測)

Same **10** recorded Japanese utterances through the pipeline twice. Guard/TTS/retrieve held constant; the difference is ASR+reply routing and the FAQ-direct shortcut.

## Headline

| Mode | Total cost (USD) | Per call (USD) | Per call (¥) | Reasoning tokens | Mean latency |
|---|--:|--:|--:|--:|--:|
| Naive `orcarouter/auto` | $0.024225 | $0.002423 | ¥0.375 | 8,034 | 30,358 ms |
| Explicit tiering | $0.008450 | $0.000845 | ¥0.131 | 2,465 | 23,540 ms |

**Cost reduction: 65.1%** (2.9× cheaper), reasoning tokens 8,034 → 2,465.

## Where the money goes (per stage, USD)

| Stage | Naive auto | Explicit | Reasoning (auto→explicit) |
|---|--:|--:|--:|
| guard | $0.000081 | $0.000082 | 0 → 0 |
| intent | $0.007864 | $0.000334 | 3,368 → 0 |
| reply | $0.014016 | $0.000284 | 4,399 → 0 |
| retrieve | $0.000003 | $0.000003 | 0 → 0 |
| transcribe | $0.001753 | $0.007274 | 267 → 2,465 |
| tts | $0.000508 | $0.000473 | 0 → 0 |

## Reduction measures (削減施策)

1. **Explicit per-stage model routing** — auto sent the reply to a large reasoning model; we route it to flash-lite (0 reasoning tokens).
2. **FAQ-direct shortcut** — a confident FAQ hit (cosine ≥ 0.85) skips the reply LLM entirely and speaks the canned answer (zero reply cost).
3. **Reasoning off where it adds nothing** — the guard runs qwen with `reasoning_effort=minimal` (0 reasoning tokens).

_Prices pulled live from OrcaRouter `/v1/models`, not hardcoded. USD→¥ at 155._
