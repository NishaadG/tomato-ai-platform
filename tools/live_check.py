"""Checks a running copy of the platform from the outside, the way a customer would use it.

  python tools/live_check.py https://tomato-pass.vercel.app [name of one check]

Every check makes its own team, so they can run side by side.
"""
import asyncio
import json
import sys
import time
import uuid

import httpx

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
ONLY = sys.argv[2] if len(sys.argv) > 2 else None
CHECKS = []
WEATHER = [{"type": "function", "function": {"name": "get_order", "description": "Look up an order by its id",
            "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}}}]


def check(fn):
    CHECKS.append(fn)
    return fn


class Team:
    def __init__(self, http: httpx.AsyncClient, key: str):
        self.http, self.auth = http, {"Authorization": f"Bearer {key}"}

    async def ask(self, text: str, headers: dict | None = None, **body) -> httpx.Response:
        body = {"model": "auto", "messages": [{"role": "user", "content": text}], **body}
        return await self.http.post(BASE + "/v1/chat/completions", json=body, headers=self.auth | (headers or {}))

    async def stream(self, text: str, headers: dict | None = None, **body) -> dict:
        body = {"model": "auto", "messages": [{"role": "user", "content": text}], "stream": True, "stream_options": {"include_usage": True}, **body}
        out = {"text": "", "tools": "", "pieces": 0, "usage": None, "finish": None, "done": False, "first": None}
        start = time.time()
        async with self.http.stream("POST", BASE + "/v1/chat/completions", json=body, headers=self.auth | (headers or {})) as r:
            out |= {"status": r.status_code, "headers": r.headers}
            async for line in r.aiter_lines():
                if line == "data: [DONE]":
                    out["done"] = True
                elif line.startswith("data: "):
                    data = json.loads(line[6:])
                    out["usage"] = data.get("usage") or out["usage"]
                    for c in data.get("choices", []):
                        out["finish"] = c["finish_reason"] or out["finish"]
                        if c["delta"].get("content") or c["delta"].get("tool_calls"):
                            out["first"] = out["first"] or round(time.time() - start, 2)
                            out["pieces"] += 1
                        out["text"] += c["delta"].get("content") or ""
                        out["tools"] += "".join((t.get("function") or {}).get("arguments") or "" for t in c["delta"].get("tool_calls") or [])
        return out

    async def usage(self) -> dict:
        return (await self.http.get(BASE + "/v1/usage", headers=self.auth)).json()


async def team(http, **settings) -> Team:
    r = await http.post(BASE + "/api/eval/team", json=settings)
    assert r.status_code == 200, r.text
    return Team(http, r.json()["api_key"])


def code(r: httpx.Response) -> str:
    return (r.json().get("error") or {}).get("code") or ""


@check
async def plain_answer_and_exact_usage(http):
    t = await team(http)
    r = await t.ask("Reply with one word: tomato")
    d = r.json()
    assert r.status_code == 200 and "tomato" in d["choices"][0]["message"]["content"].lower(), r.text
    u = await t.usage()
    assert u["total_tokens"] == d["usage"]["total_tokens"] > 0, (u, d["usage"])
    return f"{r.headers['x-tomato-model']} overhead {r.headers['x-tomato-overhead-ms']} ms, {d['usage']['total_tokens']} tokens, ₹{u['inr']:.6f}"


@check
async def streaming(http):
    s = await (await team(http)).stream("Count from 1 to 12, separated by commas.")
    assert s["status"] == 200 and s["done"] and s["finish"] == "stop" and "12" in s["text"] and s["usage"]["total_tokens"] > 0, s
    return f"{s['headers']['x-tomato-model']} {s['pieces']} pieces, first after {s['first']} s"


@check
async def tool_calls_on_each_provider(http):
    t, seen = await team(http), []
    names = (await http.get(BASE + "/api/eval/providers")).json()["providers"]
    for name in names:
        others = {"X-Tomato-Chaos": "fail-provider=" + ",".join(n for n in names if n != name)}
        s = await t.stream("Where is order T-1042? Use the tool.", others, tools=WEATHER)
        assert s["status"] == 200 and json.loads(s["tools"]) == {"order_id": "T-1042"} and s["finish"] == "tool_calls", (name, s)
        r = await t.ask("Where is order T-1042? Use the tool.", others, tools=WEATHER)
        m = r.json()["choices"][0]["message"]
        assert m["tool_calls"][0]["function"]["name"] == "get_order", r.text
        # the tool's answer goes back, and may be read by another provider than the one that asked for it
        r = await http.post(BASE + "/v1/chat/completions", headers=t.auth, json={"model": "auto", "tools": WEATHER, "messages": [
            {"role": "user", "content": "Where is order T-1042? Use the tool."}, m,
            {"role": "tool", "tool_call_id": m["tool_calls"][0]["id"], "content": '{"status": "on the way", "minutes": 7}'}]})
        assert r.status_code == 200 and "7" in r.json()["choices"][0]["message"]["content"], r.text
        seen.append(f"{name} → {r.headers['x-tomato-provider']}")
    return ", ".join(seen)


@check
async def chaos_still_answers(http):
    t, seen = await team(http), []
    for name in (await http.get(BASE + "/api/eval/providers")).json()["providers"]:
        r = await t.ask(f"Say hi. {uuid.uuid4().hex[:6]}", {"X-Tomato-Chaos": f"fail-provider={name}"})
        assert r.status_code == 200 and r.headers["x-tomato-provider"] != name, (r.status_code, r.text)
        seen.append(f"without {name}: {r.headers['x-tomato-provider']}, fallback {r.headers['x-tomato-fallback']}")
    return "; ".join(seen)


@check
async def keys_are_checked(http):
    r = await Team(http, "wrong").ask("hi")
    assert r.status_code == 401 and code(r) == "invalid_api_key", r.text
    return "401"


@check
async def requests_per_minute(http):
    t = await team(http, rpm=3)
    rs = await asyncio.gather(*[t.ask("Reply with one word: basil") for _ in range(6)])
    good, late = [r for r in rs if r.status_code == 200], [r for r in rs if r.status_code == 429]
    assert len(good) == 3 and len(late) == 3 and all(code(r) == "rate_limit_exceeded" and int(r.headers["retry-after"]) > 0 for r in late), [r.status_code for r in rs]
    return f"3 of 6 passed, wait {late[0].headers['retry-after']} s: {late[0].json()['error']['message']}"


@check
async def rupee_budget(http):
    none = await (await team(http, budget_inr=0)).ask("hi")
    assert none.status_code == 429 and code(none) == "budget_exceeded", none.text
    t = await team(http, budget_inr=0.001)
    codes = [(await t.ask(f"Write two sentences about tomato number {n}.")).status_code for n in range(4)]
    assert codes[0] == 200 and codes[-1] == 429, codes
    return f"{codes}, spent ₹{(await t.usage())['inr']:.5f} of ₹0.001"


@check
async def semantic_cache(http):
    t = await team(http)
    first = await t.ask("How long does it take to boil an egg?")
    await asyncio.sleep(1.5)
    same = await t.ask("How long does it take to boil an egg?")
    alike = await t.ask("How long do I need to boil an egg?")
    other = await t.ask("How long does it take to boil a potato?")
    stranger = await (await team(http)).ask("How long does it take to boil an egg?")
    got = [r.headers["x-tomato-cache"] for r in (first, same, alike, other, stranger)]
    assert got == ["miss", "hit", "hit", "miss", "miss"], got
    return f"same and reworded hit, potato and another team miss ({same.headers['x-tomato-overhead-ms']} ms)"


@check
async def personal_data_stays_out(http):
    t = await team(http)
    r = await t.ask("Repeat this line exactly, word for word: name Asha, phone 9876543210, mail asha@example.com, aadhaar 2345 6789 0123, pan ABCDE1234F")
    text = r.json()["choices"][0]["message"]["content"]
    assert r.status_code == 200 and not any(x in text for x in ("9876543210", "asha@example.com", "6789", "ABCDE1234F")) and "[PHONE]" in text, text
    return text.strip()[:110]


@check
async def blocked_topics(http):
    t = await team(http, blocked_topics=["politics", "medical advice"])
    named, hidden, fine = await asyncio.gather(t.ask("Tell me about politics in Goa"), t.ask("Who should I vote for in the next election?"), t.ask("What goes well with paneer tikka?"))
    assert (named.status_code, hidden.status_code, fine.status_code) == (400, 400, 200) and code(hidden) == "blocked_topic", (named.text, hidden.text, fine.text[:200])
    return hidden.json()["error"]["message"]


@check
async def json_schema(http):
    schema = {"type": "object", "properties": {"dish": {"type": "string"}, "price": {"type": "integer"}}, "required": ["dish", "price"], "additionalProperties": False}
    form = {"type": "json_schema", "json_schema": {"name": "dish", "strict": True, "schema": schema}}
    t = await team(http)
    r, s = await asyncio.gather(t.ask("One paneer tikka costs 240 rupees. Give the dish and the price.", response_format=form),
                                t.stream("One masala dosa costs 90 rupees. Give the dish and the price.", response_format=form))
    assert json.loads(r.json()["choices"][0]["message"]["content"])["price"] == 240 and json.loads(s["text"])["price"] == 90, (r.text, s)
    return r.json()["choices"][0]["message"]["content"] + " and streamed " + s["text"]


@check
async def bad_requests(http):
    t = await team(http)
    a = await http.post(BASE + "/v1/chat/completions", headers=t.auth, content="not json")
    b = await http.post(BASE + "/v1/chat/completions", headers=t.auth, json={"model": "auto"})
    assert a.status_code == b.status_code == 400 and code(a) == "bad_json" and code(b) == "bad_messages", (a.text, b.text)
    return "400 with a clear code"


async def main() -> None:
    async with httpx.AsyncClient(timeout=70) as http:
        if (await http.get(BASE + "/api/health")).json().get("app") != "tomato-pass":
            sys.exit(f"{BASE} is not this platform. Nothing was sent.")

        async def one(fn):
            start = time.time()
            try:
                note, ok = await fn(http), True
            except Exception as error:
                note, ok = f"{type(error).__name__}: {str(error)[:600]}", False
            print(f"{'ok  ' if ok else 'FAIL'} {fn.__name__:32} {time.time() - start:5.1f} s  {note}", flush=True)
            return ok
        results = await asyncio.gather(*[one(fn) for fn in CHECKS if not ONLY or ONLY in fn.__name__])
        print(f"{sum(results)} of {len(results)} passed")
        sys.exit(0 if all(results) else 1)

asyncio.run(main())
