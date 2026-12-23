"""
The single entry point for all LLM traffic. No direct API calls anywhere else.

`call_llm` times the request, extracts token usage defensively (fields vary by
provider), computes cost from the synced pricing table, writes exactly one
`llm_calls` ledger row per attempt (including failures), and retries once
against a fallback model on error. Returns (response, trace_dict).
"""

import os
import time

from dotenv import load_dotenv
from openai import OpenAI

from app import ledger

BASE_URL = "https://api.orcarouter.ai/v1"

# Bounds every request. Without this the SDK's own default (~10 minutes) is
# what actually limits a hung call — seen for real: a single transcribe call
# took 439s while OrcaRouter was degraded, and the next turn then sat for
# 15+ minutes with no failure, no retry, nothing. call_llm() already retries
# once on a fallback model on error, so a bounded timeout here turns "block
# for up to 10 minutes" into "worst case ~2x this, then fail over." That's
# not just a dev-tool nicety — on a REAL phone call nobody waits 7 minutes
# for a reply, they hang up.
REQUEST_TIMEOUT_S = float(os.environ.get("ORCAROUTER_TIMEOUT_S", "25"))

_client: OpenAI | None = None

# Stage -> model override, used ONLY by the T-08 cost A/B experiment to force
# every routable stage onto e.g. "orcarouter/auto". Empty in normal operation.
MODEL_OVERRIDE: dict[str, str] = {}


def get_client() -> OpenAI:
    """Lazily build the shared OrcaRouter client from the environment."""
    global _client
    if _client is None:
        load_dotenv()
        api_key = os.environ.get("ORCAROUTER_API_KEY")
        if not api_key:
            raise RuntimeError("ORCAROUTER_API_KEY not set (see .env.example).")
        # max_retries=0: the SDK's own default (2) silently retries the SAME
        # request against the SAME model before raising — which compounds
        # with the timeout (25s became ~75s in practice) and duplicates what
        # call_llm() already does deliberately: retry once on a DIFFERENT,
        # fallback model. Let call_llm own all retry decisions.
        _client = OpenAI(
            base_url=BASE_URL, api_key=api_key,
            timeout=REQUEST_TIMEOUT_S, max_retries=0,
        )
    return _client


def _get(obj, name, default=0):
    """Read `name` from a dict or a pydantic-like object, defensively."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        val = obj.get(name, default)
    else:
        val = getattr(obj, name, default)
    return default if val is None else val


def _extract_usage(usage):
    """Return (prompt, completion, reasoning, cached) tokens. Every one of these
    nested fields is optional and provider-dependent, so read each defensively."""
    prompt = int(_get(usage, "prompt_tokens", 0))
    completion = int(_get(usage, "completion_tokens", 0))
    ctd = _get(usage, "completion_tokens_details", None)
    reasoning = int(_get(ctd, "reasoning_tokens", 0)) if ctd is not None else 0
    ptd = _get(usage, "prompt_tokens_details", None)
    cached = int(_get(ptd, "cached_tokens", 0)) if ptd is not None else 0
    return prompt, completion, reasoning, cached


def compute_cost(requested_model, served_model, prompt_tokens, completion_tokens) -> float:
    """Cost in USD from the pricing table. Prefer the served model (what
    OrcaRouter actually billed); fall back to the requested model, since the
    served name sometimes drops the provider prefix (e.g. 'gemini-2.5-flash-lite'
    vs 'google/gemini-2.5-flash-lite'). Never crash a call over pricing."""
    row = ledger.pricing_lookup(served_model) or ledger.pricing_lookup(requested_model)
    if row is None or row["prompt_per_million"] is None:
        return 0.0
    return (prompt_tokens / 1_000_000) * row["prompt_per_million"] \
        + (completion_tokens / 1_000_000) * (row["completion_per_million"] or 0.0)


def _attempt(client, endpoint, stage, model, attempt, call_id, turn_index, openai_kwargs):
    """Run one request, log exactly one ledger row, return
    (response, trace, error, ledger_row_id)."""
    t0 = time.perf_counter()
    response = None
    usage = None
    served_model = None
    status = None
    error = None
    finish_reason = None
    try:
        if endpoint == "embeddings":
            response = client.embeddings.create(model=model, **openai_kwargs)
        elif endpoint == "speech":
            response = client.audio.speech.create(model=model, **openai_kwargs)
        else:  # "chat"
            response = client.chat.completions.create(model=model, **openai_kwargs)
            try:
                finish_reason = response.choices[0].finish_reason
            except (AttributeError, IndexError):
                finish_reason = None
        status = 200
        served_model = getattr(response, "model", None) or model
        usage = getattr(response, "usage", None)
    except Exception as e:  # noqa: BLE001 — we log every failure, then decide
        error = f"{type(e).__name__}: {e}"
        status = getattr(e, "status_code", None)

    latency_ms = int((time.perf_counter() - t0) * 1000)
    prompt_tokens, completion_tokens, reasoning_tokens, cached_tokens = _extract_usage(usage)
    if endpoint == "speech" and error is None:
        # /v1/audio/speech returns NO usage object (confirmed in T-01 FINDINGS).
        # Estimate input-text tokens from the character count so the tts stage
        # still produces a non-zero, priced ledger row. Audio-OUTPUT tokens are
        # not reported by the API, so this is a lower bound on true TTS cost.
        prompt_tokens = len(openai_kwargs.get("input", "") or "")
    cost_usd = compute_cost(model, served_model, prompt_tokens, completion_tokens)

    row_id = ledger.log_llm_call(
        call_id=call_id, turn_index=turn_index, stage=stage,
        requested_model=model, served_model=served_model,
        prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        reasoning_tokens=reasoning_tokens, cached_tokens=cached_tokens,
        cost_usd=cost_usd, latency_ms=latency_ms, status=status,
        attempt=attempt, error=error,
    )

    trace = {
        "stage": stage,
        "requested_model": model,
        "served_model": served_model,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "reasoning_tokens": reasoning_tokens,
        "cached_tokens": cached_tokens,
        "cost_usd": cost_usd,
        "latency_ms": latency_ms,
        "status": status,
        "attempt": attempt,
        "error": error,
        "finish_reason": finish_reason,
    }
    return response, trace, error, row_id


def call_llm(stage, model, *, call_id=None, turn_index=None, fallback_model=None,
             fallback_kwargs=None, client=None, endpoint="chat", **openai_kwargs):
    """Wrap a single LLM interaction.

    stage         : ledger stage label (guard|asr_intent|retrieve|reply|tts|briefing)
    model         : requested model id, e.g. 'google/gemini-2.5-flash-lite'
    fallback_model: retried once as attempt=2 if the first attempt errors
    fallback_kwargs: extra/overriding SDK kwargs for the fallback attempt only —
                    needed when the fallback is a different provider whose
                    request shape differs (e.g. gpt-audio needs modalities=['text'])
    endpoint      : 'chat' (default) or 'embeddings'
    **openai_kwargs: forwarded to the OpenAI SDK call (messages=, input=, ...)

    Returns (response, trace_dict) on success. If the first attempt fails and a
    fallback succeeds, returns the fallback's (response, trace). If everything
    fails, the failure(s) are logged and the last exception is re-raised.
    """
    client = client or get_client()
    model = MODEL_OVERRIDE.get(stage, model)  # T-08 experiment hook (no-op normally)

    response, trace, error, row_id = _attempt(
        client, endpoint, stage, model, 1, call_id, turn_index, openai_kwargs
    )
    if error is None:
        return response, trace

    if fallback_model:
        response2, trace2, error2, _row_id2 = _attempt(
            client, endpoint, stage, fallback_model, 2, call_id, turn_index,
            {**openai_kwargs, **(fallback_kwargs or {})},
        )
        if error2 is None:
            # The stage succeeded, so attempt 1 must not count as an outage
            # signal (it would trip the /api/call degraded gate during e.g. a
            # Google outage the cross-provider fallback is fully absorbing).
            ledger.mark_rescued(row_id)
            return response2, trace2
        raise RuntimeError(f"call_llm failed on both attempts: {error} | {error2}")

    raise RuntimeError(f"call_llm failed: {error}")
