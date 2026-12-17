"""JSON chat with the configured models (Groq first, then Gemini), for harness stages other than ticket intent.

Shares intent.py's 429 cooldown table. Returns (data, meta) where meta = {model, elapsed_s, usage} so callers can
record cost and time (PLAN_FINALS step 8). Raises RuntimeError if every model fails.
"""
from __future__ import annotations

import asyncio, json, logging, time

import httpx

from . import config
from .intent import cooling, note_429

log = logging.getLogger("llm")


async def _post(name: str, url: str, headers: dict, body: dict, timeout: float) -> httpx.Response:
    async with httpx.AsyncClient(timeout=timeout) as c:
        r = await asyncio.wait_for(c.post(url, headers=headers, json=body), timeout)
    if r.status_code == 429:
        note_429(name, r)
    r.raise_for_status()
    return r


async def _groq(system: str, user: str, timeout: float) -> tuple[dict, dict]:
    r = await _post("groq", "https://api.groq.com/openai/v1/chat/completions",
                    {"Authorization": f"Bearer {config.GROQ_API_KEY}"},
                    {"model": config.GROQ_MODEL, "temperature": 0, "response_format": {"type": "json_object"},
                     "max_completion_tokens": 6000,
                     "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}, timeout)
    j = r.json()
    return json.loads(j["choices"][0]["message"]["content"]), {"model": f"groq/{config.GROQ_MODEL}",
                                                               "usage": j.get("usage") or {}}


async def _gemini(system: str, user: str, timeout: float) -> tuple[dict, dict]:
    last = None
    for model in config.GEMINI_MODELS:
        if cooling(f"gemini:{model}"):
            continue
        try:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            r = await _post(f"gemini:{model}", url, {"x-goog-api-key": config.GEMINI_API_KEY},
                            {"systemInstruction": {"parts": [{"text": system}]},
                             "contents": [{"role": "user", "parts": [{"text": user}]}],
                             "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}, timeout)
            j = r.json()
            return (json.loads(j["candidates"][0]["content"]["parts"][0]["text"]),
                    {"model": f"gemini/{model}", "usage": j.get("usageMetadata") or {}})
        except Exception as e:  # noqa: BLE001
            log.warning("gemini %s failed: %s", model, type(e).__name__)
            last = e
    raise last or RuntimeError("no gemini model")


async def json_chat(system: str, user: str, timeout: float = 90.0) -> tuple[dict, dict]:
    from .ledger import usage_tokens
    from .routing import back_if_cooled, record_call
    order = [("groq", _groq, config.GROQ_API_KEY), ("gemini", _gemini, config.GEMINI_API_KEY)]
    back_if_cooled("groq", cooling("groq"), "groq", "gemini")
    if cooling("groq"):
        order = order[1:]
    errors = []
    for name, fn, key in order:
        if not key:
            continue
        t0 = time.time()
        try:
            data, meta = await fn(system, user, timeout)
            meta["elapsed_s"] = round(time.time() - t0, 2)
            record_call("mold", meta["model"], True, meta["elapsed_s"], *usage_tokens(meta))
            return data, meta
        except Exception as e:  # noqa: BLE001
            log.warning("json_chat via %s failed: %s: %s", name, type(e).__name__, str(e)[:200])
            record_call("mold", f"groq/{config.GROQ_MODEL}" if name == "groq" else "gemini", False,
                        time.time() - t0, error=type(e).__name__)
            errors.append(f"{name}: {type(e).__name__}")
    raise RuntimeError("all models failed: " + ", ".join(errors) if errors else "no model key configured")
