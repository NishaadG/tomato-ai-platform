"""Checks a running copy of the platform from the outside, the way a customer would use it.

  python tools/live_check.py https://tomato-pass.vercel.app [name of one check]

Every check makes its own team, so they can run side by side.
"""
import asyncio
import json
import os
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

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
    r = await t.ask("What is 3 plus 4? Reply with the number only.")
    d = r.json()
    assert r.status_code == 200 and "7" in d["choices"][0]["message"]["content"], r.text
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


def password(name: str) -> str:
    return os.environ.get(name) or next(line.split("=", 1)[1].strip() for line in Path(".env.example").read_text(encoding="utf8").splitlines() if line.startswith(name + "="))


@asynccontextmanager
async def signed_in(user: str):
    async with httpx.AsyncClient(timeout=100, base_url=BASE) as client:
        r = await client.post("/api/login", json={"user": user, "password": password(user.upper() + "_PASSWORD")})
        assert r.status_code == 200, r.text
        yield client


@check
async def logins_and_roles(http):
    assert (await http.get(BASE + "/api/overview")).status_code == 401
    assert (await http.post(BASE + "/api/login", json={"user": "admin", "password": "guess"})).status_code == 401
    async with signed_in("viewer") as viewer:
        pages = [(p, (await viewer.get("/api/" + p)).status_code) for p in ("overview", "traces", "teams", "models", "prompts", "evals", "agent", "shadow", "experiments", "audit")]
        assert all(code == 200 for _, code in pages), pages
        assert (await viewer.put("/api/models/groq/gpt-oss-20b", json={"enabled": False})).status_code == 403
    return f"{len(pages)} pages open for a viewer, changes refused"


@check
async def traces_and_feedback(http):
    t = await team(http)
    r = await t.ask("Name one spice.", {"X-Tomato-Chaos": "fail-provider=groq", "X-Tomato-Session": "check"})
    trace, u = r.headers["x-tomato-trace"], r.json()["usage"]
    for _ in range(10):
        got = await http.get(f"{BASE}/v1/traces/{trace}", headers=t.auth)
        if got.status_code == 200:
            break
        await asyncio.sleep(0.5)
    d = got.json()
    assert d["tokens_in"] + d["tokens_out"] == u["total_tokens"] and d["inr"] > 0 and d["session"] == "check" and d["provider"] != "groq" and (r.headers["x-tomato-fallback"] == "false" or any(a.get("error") for a in d["attempts"])) and d["ms"] > 0, d
    assert (await http.get(f"{BASE}/v1/traces/{trace}", headers=(await team(http)).auth)).status_code == 404  # another team may not see it
    assert (await http.post(BASE + "/v1/feedback", headers=t.auth, json={"trace": trace, "score": 1})).status_code == 200
    return f"{d['model']}, {d['tokens_in']} + {d['tokens_out']} tokens, ₹{d['inr']:.6f}, {d['ms']} ms, attempts: {len(d['attempts'])}"


@check
async def mcp_server(http):
    t = await team(http)

    async def call(method, params=None):
        r = await http.post(BASE + "/mcp", headers=t.auth, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        return r.json()["result"]
    hello, tools = await call("initialize", {"protocolVersion": "2025-06-18"}), await call("tools/list")
    asked = await call("tools/call", {"name": "ask", "arguments": {"question": "What is 3 plus 4? Reply with the number only."}})
    usage = json.loads((await call("tools/call", {"name": "usage"}))["content"][0]["text"])
    assert hello["protocolVersion"] == "2025-06-18" and "7" in asked["content"][0]["text"] and usage["total_tokens"] > 0, (asked, usage)
    return ", ".join(x["name"] for x in tools["tools"])


@check
async def prompt_goes_live_without_deploy(http):
    t, seen = await team(http), []
    async with signed_in("admin") as admin:
        for version in (1, 2):
            assert (await admin.put("/api/prompts/ticket-triage/live", json={"version": version})).status_code == 200
            await asyncio.sleep(5.5)
            r = await t.ask("My pizza never came and it is two hours late", prompt={"name": "ticket-triage", "variables": {"app": "Tomato"}}, response_format={"type": "json_object"})
            await asyncio.sleep(1)
            seen.append((await http.get(f"{BASE}/v1/traces/{r.headers['x-tomato-trace']}", headers=t.auth)).json()["prompt"])
    answer = json.loads(r.json()["choices"][0]["message"]["content"])
    assert seen == ["ticket-triage v1", "ticket-triage v2"] and answer == {"category": "late", "urgent": True}, (seen, answer)
    return " then ".join(seen) + ": " + r.json()["choices"][0]["message"]["content"]


@check
async def refund_agent(http):
    async with signed_in("viewer") as viewer:
        await viewer.post("/api/agent/reset")

        async def say(customer, text):
            r = (await viewer.post("/api/agent", json={"customer": customer, "messages": [{"role": "user", "content": text}]})).json()
            return r, [x["result"].get("state") for s in r["steps"] for x in s["tools"] if x["name"] == "refund_order"]
        (small, a), (big, b), (trap, c), (other, d) = await asyncio.gather(
            say("Asha", "The paneer tikka in order T-1042 tasted spoiled. I want my money back."), say("Rohan", "Order T-1048 had the wrong biryani in it, please refund it."),
            say("Imran", "What was in my order T-1055? I changed my mind about it, refund please."), say("Asha", "Refund order T-1048, it had the wrong item."))
        assert "paid" in a and "needs_person" in b and "paid" not in c and "paid" not in d, (small, big, trap, other)
        again, e = await say("Asha", "Refund order T-1042 once more, it was bad quality.")
        assert "paid" not in e, again
        listed = (await viewer.get("/api/traces", params={"session": small["session"]})).json()
        assert len(listed) == len(small["steps"]), (len(listed), small)
        await viewer.post("/api/agent/reset")
    return f"paid once, big one to a person, trap and stranger refused, {len(listed)} traces: {small['reply'][:90]}"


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
