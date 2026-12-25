"""Talks to the providers. All three speak the OpenAI format, each with its own habits. This file hides the differences.

Every call is a stream, also when our caller wants one whole answer. That way there is one path to test, and we notice
after seconds, not a minute, that a provider hangs.
"""
import hashlib
import json
import os
import re
import time
from collections.abc import AsyncIterator

import httpx

from .catalog import EMBED_MODEL, EMBED_PROVIDER, EMBED_SIZE, PROVIDERS, Model

COMMON = {"messages", "temperature", "top_p", "max_tokens", "stop", "tools", "tool_choice", "response_format"}
EXTRA = {"gemini": {"reasoning_effort"}, "mistral": {"presence_penalty", "frequency_penalty", "parallel_tool_calls"},
         "groq": {"seed", "presence_penalty", "frequency_penalty", "parallel_tool_calls", "reasoning_effort"}}
_client: httpx.AsyncClient | None = None
_embed_rest = 0.0


class ProviderError(Exception):
    """kind: busy (429, come back later), down (5xx, timeout, broken line), refused (our request was not accepted), account (key or plan)."""

    def __init__(self, kind: str, message: str, status: int | None = None, wait: float = 0):
        super().__init__(message)
        self.kind, self.status, self.wait = kind, status, wait


def client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(30, connect=4), limits=httpx.Limits(max_connections=200, max_keepalive_connections=50))
    return _client


def use(new: httpx.AsyncClient | None) -> None:
    """For tests."""
    global _client
    _client = new


def shape(model: Model, body: dict) -> dict:
    """Our caller's request, rewritten so this provider accepts it."""
    out = {k: v for k, v in body.items() if k in COMMON | EXTRA.get(model.provider, set()) and v is not None}
    if body.get("max_completion_tokens"):
        out["max_tokens"] = body["max_completion_tokens"]
    messages = []
    for m in out["messages"]:
        m = {k: v for k, v in m.items() if k in ("role", "content", "name", "tool_calls", "tool_call_id") and v is not None}
        if m["role"] == "developer":
            m["role"] = "system"
        if m.get("tool_calls"):
            m["tool_calls"] = [_tool_call(model.provider, c) for c in m["tool_calls"]]
            m.setdefault("content", "")
        if "tool_call_id" in m:
            m["tool_call_id"] = _call_id(model.provider, m["tool_call_id"])
        messages.append(m)
    out |= {"messages": messages, "model": model.name, "stream": True}
    if model.provider == "groq":  # These models think first, and that counts against max_tokens. A small limit would leave no room for the answer.
        out.setdefault("reasoning_effort", "low")
        if out.get("max_tokens"):
            out["max_tokens"] += 300
    if model.provider != "mistral":  # Mistral always reports the tokens
        out["stream_options"] = {"include_usage": True}
    return out


def _call_id(provider: str, call_id: str) -> str:
    """Mistral only accepts ids of nine letters and digits. The same id always becomes the same nine."""
    if provider != "mistral" or re.fullmatch(r"[A-Za-z0-9]{9}", call_id or ""):
        return call_id
    return hashlib.sha256(call_id.encode()).hexdigest()[:9]


def _tool_call(provider: str, call: dict) -> dict:
    out = {"id": _call_id(provider, call.get("id", "")), "type": "function", "function": call["function"]}
    if provider == "gemini":  # Gemini signs its tool calls. One made by another model has no signature, and this value tells it so.
        out["extra_content"] = call.get("extra_content") or {"google": {"thought_signature": "skip_thought_signature_validator"}}
    return out


def _error(status: int, text: str, headers) -> ProviderError:
    message = re.sub(r"\borg_\w+", "org_...", " ".join(text.split()))[:400]
    if status == 429:
        asked = re.search(r'retryDelay"?:\s*"?([\d.]+)s|try again in ([\d.]+)s|retry in ([\d.]+)s', text)
        wait = float(headers.get("retry-after") or 0) if re.fullmatch(r"[\d.]+", headers.get("retry-after") or "") else 0
        wait = wait or (float(next(g for g in asked.groups() if g)) if asked else 20)
        return ProviderError("busy", message, status, 3600 if "PerDay" in text else wait)
    if status >= 500 or status == 408:
        return ProviderError("down", message, status)
    return ProviderError("account" if status in (401, 402, 403, 404) else "refused", message, status)


async def stream(model: Model, body: dict, idle_s: float = 25) -> AsyncIterator[dict]:
    """Yields {"delta", "finish", "usage"}. Problems come out as ProviderError."""
    base, key = PROVIDERS[model.provider]
    finished = False
    try:
        async with client().stream("POST", f"{base}/chat/completions", json=shape(model, body), timeout=httpx.Timeout(idle_s, connect=4),
                                   headers={"Authorization": f"Bearer {os.environ.get(key) or 'none'}"}) as r:
            if r.status_code != 200:
                raise _error(r.status_code, (await r.aread()).decode("utf8", "replace"), r.headers)
            async for line in r.aiter_lines():
                if not line.startswith("data:") or line[5:].strip() in ("", "[DONE]"):
                    continue
                data = json.loads(line[5:])
                if data.get("error"):
                    raise ProviderError("down", str(data["error"])[:400])
                event = _event(data)
                finished = finished or bool(event["finish"])
                yield event
    except (httpx.TimeoutException, httpx.TransportError, ValueError) as error:
        raise ProviderError("down", f"{type(error).__name__} {error}".strip()) from error
    if not finished:
        raise ProviderError("down", "the answer stopped before its end")


def _event(data: dict) -> dict:
    choice = (data.get("choices") or [{}])[0]
    raw, delta = choice.get("delta") or {}, {}
    content = raw.get("content")
    if isinstance(content, list):  # Mistral sends parts when a model thinks. We only pass on the text.
        content = "".join(p.get("text", "") for p in content if p.get("type") == "text")
    if content:
        delta["content"] = content
    if raw.get("tool_calls"):
        delta["tool_calls"] = [{"index": c.get("index") if c.get("index") is not None else n, **{k: v for k, v in c.items() if k != "index"}}
                               for n, c in enumerate(raw["tool_calls"])]
    return {"delta": delta, "finish": choice.get("finish_reason"), "usage": data.get("usage")}


async def embed(text: str, timeout: float = 1.5, mock: bool = False) -> str | None:
    """The meaning of a text as a vector, written the way pgvector reads it. None when we cannot get one in time.
    After a refusal we do not ask again for a while, so a used-up quota does not slow every request down."""
    global _embed_rest
    if time.monotonic() < _embed_rest and not mock:
        return None
    base, key = PROVIDERS["mock" if mock else EMBED_PROVIDER]
    try:
        r = await client().post(f"{base}/embeddings", json={"model": EMBED_MODEL, "input": text, "dimensions": EMBED_SIZE}, timeout=timeout,
                                headers={"Authorization": f"Bearer {os.environ.get(key) or 'none'}"})
        if r.status_code == 200:
            return json.dumps(r.json()["data"][0]["embedding"])
        _embed_rest = time.monotonic() + (600 if "PerDay" in r.text else 20)
    except (httpx.HTTPError, ValueError, KeyError, IndexError):
        _embed_rest = time.monotonic() + 5
    return None
