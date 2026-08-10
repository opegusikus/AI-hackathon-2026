# Cost experiment — measured (実測)

Same **10** recorded Japanese utterances through the pipeline twice. Guard/TTS/retrieve held constant; the difference is ASR+reply routing and the FAQ-direct shortcut.

## Headline

| Mode | Total cost (USD) | Per call (USD) | Per call (¥) | Reasoning tokens | Mean latency |
|---|--:|--:|--:|--:|--:|
| Naive `orcarouter/auto` | $0.016997 | $0.001700 | ¥0.263 | 7,941 | 24,561 ms |
| Explicit tiering | $0.001569 | $0.000157 | ¥0.024 | 0 | 9,523 ms |

**Cost reduction: 90.8%** (10.8× cheaper), reasoning tokens 7,941 → 0.

## Where the money goes (per stage, USD)

| Stage | Naive auto | Explicit | Reasoning (auto→explicit) |
|---|--:|--:|--:|
| asr_intent | $0.001713 | $0.000632 | 0 → 0 |
| guard | $0.000075 | $0.000081 | 0 → 0 |
| reply | $0.014684 | $0.000310 | 7,941 → 0 |
| retrieve | $0.000003 | $0.000003 | 0 → 0 |
| tts | $0.000523 | $0.000543 | 0 → 0 |

## Reduction measures (削減施策)

1. **Explicit per-stage model routing** — auto sent the reply to a large reasoning model; we route it to flash-lite (0 reasoning tokens).
2. **FAQ-direct shortcut** — a confident FAQ hit (cosine ≥ 0.85) skips the reply LLM entirely and speaks the canned answer (zero reply cost).
3. **Reasoning off where it adds nothing** — the guard runs qwen with `reasoning_effort=minimal` (0 reasoning tokens).

_Prices pulled live from OrcaRouter `/v1/models`, not hardcoded. USD→¥ at 155._
