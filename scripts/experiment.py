"""
T-08 cost A/B experiment. Runs the same recorded utterances through the pipeline
twice:

  - "auto":     every routable stage forced to orcarouter/auto, FAQ-direct off
                (the naive baseline — let the router pick, always call the reply LLM)
  - "explicit": our tier map (flash-lite ASR/reply, qwen guard) + FAQ-direct shortcut

Measures, per mode, from the ledger: total cost, per-stage cost, total reasoning
tokens, and mean wall latency. Prints a comparison table and writes
docs/experiment_results.md.

Guard, TTS and retrieve are held constant across both modes (already optimal /
not auto-routable), so the comparison isolates the ASR + reply routing decision
and the FAQ-direct shortcut — where the cost actually lives.

Run:  python scripts/experiment.py
"""

import asyncio
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import faq, ledger, llm, pipeline  # noqa: E402

SAMPLES_DIR = ROOT / "scratch" / "samples"
DB = ROOT / "scratch" / "experiment.db"
OUT = ROOT / "docs" / "experiment_results.md"

AUTO_OVERRIDE = {"transcribe": "orcarouter/auto", "intent": "orcarouter/auto", "reply": "orcarouter/auto"}


async def run_mode(mode: str, samples: list[Path]) -> list[tuple]:
    if mode == "auto":
        llm.MODEL_OVERRIDE = dict(AUTO_OVERRIDE)
        pipeline.FAQ_DIRECT_ENABLED = False
    else:
        llm.MODEL_OVERRIDE = {}
        pipeline.FAQ_DIRECT_ENABLED = True

    rows = []
    for wav in samples:
        cid = ledger.start_call()
        pipeline.init_state(cid)
        t0 = time.perf_counter()
        await pipeline.process_turn(cid, wav.read_bytes(), audio_format="wav")
        rows.append((wav.stem, int((time.perf_counter() - t0) * 1000), cid))
        print(f"  [{mode:8}] {wav.name} {int((time.perf_counter()-t0)*1000)}ms")
    return rows


def summarize(rows: list[tuple]) -> dict:
    cids = [r[2] for r in rows]
    ph = ",".join("?" * len(cids))
    with ledger._connect() as con:
        tot = con.execute(
            f"SELECT COALESCE(SUM(cost_usd),0) c, COALESCE(SUM(reasoning_tokens),0) r "
            f"FROM llm_calls WHERE call_id IN ({ph})", cids).fetchone()
        by_stage = con.execute(
            f"SELECT stage, COALESCE(SUM(cost_usd),0) c, COALESCE(SUM(reasoning_tokens),0) r "
            f"FROM llm_calls WHERE call_id IN ({ph}) GROUP BY stage ORDER BY c DESC", cids).fetchall()
    return {
        "total_cost": tot["c"] or 0.0,
        "total_reasoning": tot["r"] or 0,
        "by_stage": {row["stage"]: (row["c"] or 0.0, row["r"] or 0) for row in by_stage},
        "mean_wall_ms": round(sum(r[1] for r in rows) / len(rows)),
        "n": len(rows),
    }


def render(auto: dict, exp: dict) -> str:
    n = exp["n"]
    jpy = ledger.JPY_RATE
    reduction = 100 * (auto["total_cost"] - exp["total_cost"]) / auto["total_cost"] if auto["total_cost"] else 0
    stages = sorted(set(auto["by_stage"]) | set(exp["by_stage"]))

    lines = [
        "# Cost experiment — measured (実測)",
        "",
        f"Same **{n}** recorded Japanese utterances through the pipeline twice. "
        "Guard/TTS/retrieve held constant; the difference is ASR+reply routing and "
        "the FAQ-direct shortcut.",
        "",
        "## Headline",
        "",
        "| Mode | Total cost (USD) | Per call (USD) | Per call (¥) | Reasoning tokens | Mean latency |",
        "|---|--:|--:|--:|--:|--:|",
        f"| Naive `orcarouter/auto` | ${auto['total_cost']:.6f} | ${auto['total_cost']/n:.6f} | "
        f"¥{auto['total_cost']/n*jpy:.3f} | {auto['total_reasoning']:,} | {auto['mean_wall_ms']:,} ms |",
        f"| Explicit tiering | ${exp['total_cost']:.6f} | ${exp['total_cost']/n:.6f} | "
        f"¥{exp['total_cost']/n*jpy:.3f} | {exp['total_reasoning']:,} | {exp['mean_wall_ms']:,} ms |",
        "",
        f"**Cost reduction: {reduction:.1f}%** "
        f"({auto['total_cost']/max(exp['total_cost'],1e-9):.1f}× cheaper), "
        f"reasoning tokens {auto['total_reasoning']:,} → {exp['total_reasoning']:,}.",
        "",
        "## Where the money goes (per stage, USD)",
        "",
        "| Stage | Naive auto | Explicit | Reasoning (auto→explicit) |",
        "|---|--:|--:|--:|",
    ]
    for s in stages:
        ac, ar = auto["by_stage"].get(s, (0.0, 0))
        ec, er = exp["by_stage"].get(s, (0.0, 0))
        lines.append(f"| {s} | ${ac:.6f} | ${ec:.6f} | {ar:,} → {er:,} |")
    lines += [
        "",
        "## Reduction measures (削減施策)",
        "",
        "1. **Explicit per-stage model routing** — auto sent the reply to a large "
        "reasoning model; we route it to flash-lite (0 reasoning tokens).",
        "2. **FAQ-direct shortcut** — a confident FAQ hit (cosine ≥ 0.85) skips the "
        "reply LLM entirely and speaks the canned answer (zero reply cost).",
        "3. **Reasoning off where it adds nothing** — the guard runs qwen with "
        "`reasoning_effort=minimal` (0 reasoning tokens).",
        "",
        "_Prices pulled live from OrcaRouter `/v1/models`, not hardcoded. "
        f"USD→¥ at {jpy}._",
        "",
    ]
    return "\n".join(lines)


async def main():
    samples = sorted(SAMPLES_DIR.glob("*.wav"))
    if not samples:
        sys.exit(f"No samples in {SAMPLES_DIR}")
    ledger.init_db(DB)
    ledger.sync_pricing(llm.get_client())
    faq.init(llm.get_client())

    print(f"Running {len(samples)} samples x 2 modes...")
    auto_rows = await run_mode("auto", samples)
    exp_rows = await run_mode("explicit", samples)
    llm.MODEL_OVERRIDE = {}  # restore
    pipeline.FAQ_DIRECT_ENABLED = True

    auto, exp = summarize(auto_rows), summarize(exp_rows)
    md = render(auto, exp)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(md, encoding="utf-8")
    print("\n" + md)
    print(f"\nWrote {OUT}")


if __name__ == "__main__":
    asyncio.run(main())
