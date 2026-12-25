"""The hot path: what happens between a request coming in and the answer going out.

  1 read the request          5 look in the cache
  2 take out personal data    6 call a model, and the next one if it fails
  3 key, limits, money aside  7 check JSON answers, repair once
  4 blocked topics            8 settle the money, queue the trace  <- the hot path ends here
Storing the trace, filling the cache and shadow calls happen after the caller has the answer.
"""
import asyncio
import hashlib
import json
import random
import re
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import cache, db, guard, health, prompts, providers, router
from .catalog import Model, live_providers
from .providers import ProviderError

MAX_TRIES, FIRST_WORD_S, TOTAL_S = 6, 8, 50
WAIT_S = 25  # when every other model has failed, we wait this long for one that rests, rather than give up


class Refused(Exception):
    """An answer that is an error, in the shape OpenAI clients understand."""

    def __init__(self, status: int, code: str, message: str, wait: float | None = None, kind: str = "invalid_request_error"):
        super().__init__(message)
        self.status, self.code, self.message, self.wait, self.kind = status, code, message, wait, kind

    def body(self) -> dict:
        return {"error": {"message": self.message, "type": self.kind, "param": None, "code": self.code}}


@dataclass
class Call:
    """Everything we know about one request. At the end it becomes the trace."""
    body: dict
    key: str
    fail: set[str] = field(default_factory=set)      # providers that must act broken for this request
    use_cache: bool = True
    session: str | None = None
    kind: str = "chat"
    id: str = field(default_factory=lambda: "tr_" + secrets.token_hex(10))
    began: float = field(default_factory=time.perf_counter)
    waited: float = 0.0                               # seconds spent waiting for providers
    team: dict = field(default_factory=dict)
    plan: dict = field(default_factory=dict)
    held: bool = False
    redacted: dict = field(default_factory=dict)
    attempts: list = field(default_factory=list)
    laps: dict = field(default_factory=dict)
    model: Model | None = None
    cache: str = "off"
    usage: dict = field(default_factory=lambda: {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
    cost: float = 0.0
    first_ms: int | None = None
    overhead_ms: float | None = None
    prompt: str | None = None
    variant: str | None = None
    left: int | None = None
    limit: int | None = None
    keep: tuple | None = None                         # what to put into the cache afterwards
    worked: list = field(default_factory=list)        # models that answered, for the breaker
    answer: dict | None = None

    def ms(self) -> int:
        return round((time.perf_counter() - self.began) * 1000)

    def lap(self, name: str) -> None:
        """Notes how much of our own time a step took."""
        ours = (time.perf_counter() - self.began - self.waited) * 1000
        self.laps[name] = ours - sum(self.laps.values())

    def out_now(self) -> None:
        """The first piece of the answer leaves: from here on we only pass things through."""
        if self.overhead_ms is None:
            self.first_ms = self.ms()
            self.lap("model")
            self.overhead_ms = round((time.perf_counter() - self.began - self.waited) * 1000, 1)

    def headers(self) -> dict[str, str]:
        out = {"X-Tomato-Trace": self.id, "X-Tomato-Cache": self.cache, "X-Tomato-Fallback": str(self.fell_back()).lower(),
               "X-Tomato-Overhead-Ms": str(self.overhead_ms if self.overhead_ms is not None else "")}
        if self.laps:
            out["Server-Timing"] = ", ".join(f"{name};dur={ms:.1f}" for name, ms in self.laps.items())
        if self.model:
            out |= {"X-Tomato-Provider": self.model.provider, "X-Tomato-Model": self.model.id}
        if self.redacted:
            out["X-Tomato-Redacted"] = ", ".join(f"{kind.lower()} {n}" for kind, n in self.redacted.items())
        if self.limit is not None:
            out |= {"X-RateLimit-Limit-Requests": str(self.limit), "X-RateLimit-Remaining-Requests": str(self.left)}
        return out

    def fell_back(self) -> bool:
        return any(a.get("error") for a in self.attempts)

    def charge(self, model: Model, usage: dict) -> None:
        """Adds the tokens exactly as the provider counted them. The total also holds thinking tokens, which cost money too."""
        for name in self.usage:
            self.usage[name] += usage.get(name) or 0
        spent_in = usage.get("prompt_tokens") or 0
        self.cost += model.inr(spent_in, (usage.get("total_tokens") or 0) - spent_in)

    def trace(self, status: int, error: str | None) -> dict:
        def short(value):
            return redacted(value if len(json.dumps(value, ensure_ascii=False)) < 12000 else json.dumps(value, ensure_ascii=False)[:12000])
        return {"id": self.id, "at": datetime.now(timezone.utc).isoformat(), "team_id": self.team.get("id", "?"), "kind": self.kind, "session": redacted(self.session),
                "route": self.plan.get("route"), "policy": self.plan.get("policy"), "status": status, "error": error,
                "provider": self.model.provider if self.model else None, "model": self.model.id if self.model else None,
                "tokens_in": self.usage["prompt_tokens"], "tokens_out": self.usage["total_tokens"] - self.usage["prompt_tokens"], "inr": round(self.cost, 8),
                "ms": self.ms(), "first_ms": self.first_ms, "overhead_ms": self.overhead_ms, "cache": self.cache, "fallback": self.fell_back(),
                "stream": bool(self.body.get("stream")), "attempts": self.attempts, "redacted": self.redacted, "prompt": self.prompt, "variant": self.variant,
                "request": short({k: v for k, v in self.body.items() if k not in ("stream", "stream_options")}), "response": short(self.answer), "score": None}


def redacted(value):
    return guard.redact_all(value, {})


async def prepare(call: Call) -> AsyncIterator[dict] | dict:
    """Steps 1 to 6. Returns a whole answer (a dict), or a stream of pieces whose first one is already here."""
    _check(call.body)
    if call.body.get("prompt"):
        await _fill_prompt(call)
    call.body = body = {**call.body, **{part: guard.redact_all(call.body[part], call.redacted) for part in ("messages", "tools") if call.body.get(part)}}

    size = len(json.dumps(body["messages"], ensure_ascii=False)) // 4 + len(json.dumps(body.get("tools") or "")) // 4
    room = min(body.get("max_tokens") or body.get("max_completion_tokens") or 300, 300)
    ticket = await db.value("select admit($1, $2, $3, $4)", key_hash(call.key), call.id, size + room, router.by_name("gemini-3.5-flash-lite").inr(size, room))
    _admitted(call, ticket)
    call.lap("limits")

    try:
        call.plan = router.plan(str(body.get("model") or "auto"), call.team["policy"], ticket.get("routes") or {})
        _pick_variant(call)
        if call.team["blocked_topics"]:
            await _stop_blocked_topics(call)
        await health.look()
        call.lap("guard")
        found = await _from_cache(call)
        call.lap("cache")
        if found:
            return found
        schema = guard.wanted_schema(body.get("response_format"))
        if schema is not None and not body.get("tools"):
            return await _checked_json(call, schema)
        if not body.get("stream"):
            return whole(call, [e async for e in run_models(call, call.body, all_at_once=True)])
        pieces = run_models(call, call.body, all_at_once=False)
        first = await anext(pieces)
        return _join(first, pieces)
    except BaseException:
        if call.held and not call.usage["total_tokens"]:
            await db.run("delete from holds where id = $1", call.id)
            call.held = False
        raise


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def _check(body: dict) -> None:
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages or not all(isinstance(m, dict) and m.get("role") for m in messages):
        raise Refused(400, "bad_messages", "messages must be a list with at least one message, and every message needs a role.")
    for name, kinds in (("max_tokens", int), ("max_completion_tokens", int), ("temperature", (int, float)), ("top_p", (int, float)), ("tools", list), ("response_format", dict)):
        if body.get(name) is not None and (not isinstance(body[name], kinds) or isinstance(body[name], bool) or name.startswith("max") and body[name] < 1):
            raise Refused(400, "bad_value", f"{name} has a value this gateway cannot use.")
    if (body.get("n") or 1) != 1:
        raise Refused(400, "one_answer_only", "This gateway gives one answer per request. Leave n out or set it to 1.")
    if len(json.dumps(messages)) > 400_000:
        raise Refused(413, "too_long", "The messages are too long for this gateway (400,000 characters at most).")


def _admitted(call: Call, ticket: dict) -> None:
    refuse = ticket.get("refuse")
    if refuse == "key":
        raise Refused(401, "invalid_api_key", "This API key is not known or was switched off.", kind="authentication_error")
    call.team = ticket["team"]
    if refuse == "rpm":
        wait = max(1, int(ticket["wait"]))
        raise Refused(429, "rate_limit_exceeded", f"This key may make {ticket['limit']} requests a minute. Try again in {wait} seconds.", wait, "rate_limit_error")
    if refuse:
        what = f"₹{float(ticket['limit']):g}" if refuse == "inr" else f"{ticket['limit']} tokens"
        raise Refused(429, "budget_exceeded", f"{call.team['name']} has used up its monthly budget of {what}.", kind="insufficient_quota")
    call.held, call.left, call.limit = True, ticket["left"], ticket["limit"]


async def _fill_prompt(call: Call) -> None:
    asked = call.body["prompt"]
    if not isinstance(asked, dict) or not asked.get("name") or not isinstance(asked.get("variables") or {}, dict) or not str(asked.get("version") or 1).isdigit():
        raise Refused(400, "bad_prompt", 'prompt must look like {"name": "...", "variables": {...}}.')
    try:
        version, text = await prompts.render(str(asked["name"]), asked.get("variables") or {}, asked.get("version"))
    except prompts.PromptError as error:
        raise Refused(400, "bad_prompt", str(error)) from error
    call.prompt = f"{asked['name']} v{version}"
    call.body = {**{k: v for k, v in call.body.items() if k != "prompt"}, "messages": [{"role": "system", "content": text}, *call.body["messages"]]}


def _pick_variant(call: Call) -> None:
    """An A/B test on a route. The same session always lands on the same side."""
    test = call.plan["config"].get("experiment")
    if not test:
        return
    draw = int(hashlib.sha256(f"{test['name']}:{call.session or call.id}".encode()).hexdigest()[:8], 16) % 100
    side = "a" if draw < test.get("percent_a", 50) else "b"
    call.variant = f"{test['name']}:{side}"
    call.body["variant"] = call.variant  # keeps the two sides apart in the cache
    call.plan["first"] = router.by_name(test[side])


async def _stop_blocked_topics(call: Call) -> None:
    topics = call.team["blocked_topics"]
    said = " ".join(m["content"] if isinstance(m.get("content"), str) else json.dumps(m.get("content"), ensure_ascii=False)
                    for m in call.body["messages"] if m["role"] == "user")[-3000:]
    topic = guard.named_topic(said, topics) or guard.read_topic(await _small_question(call, guard.topic_question(said, topics)), topics)
    if topic:
        raise Refused(400, "blocked_topic", f"{call.team['name']} does not allow questions about: {topic}.", kind="guardrail_error")


async def _small_question(call: Call, messages: list[dict]) -> str:
    """A yes or no kind of question for our own use, to whichever model is fastest now. The team does not pay for it."""
    side = Call(body={}, key="", fail=call.fail)
    try:
        ask = {"messages": messages, "temperature": 0, "max_tokens": 60}
        return "".join([e["delta"].get("content", "") async for e in run_models(side, ask, all_at_once=True, policy="fastest")])
    finally:
        call.waited += side.waited
        call.worked += side.worked


async def same_question(call: Call, new: str, old: str) -> bool:
    try:
        async with asyncio.timeout(3):
            return bool(re.search(r'"same"\s*:\s*true', await _small_question(call, cache.same_question(new, old))))
    except (Refused, TimeoutError):
        return False


async def _from_cache(call: Call) -> dict | None:
    team = call.team
    if not (team["cache_on"] and call.use_cache) or call.fail:  # a broken provider has to show the fallback, not an old answer
        return None
    question = cache.question_of(call.body, call.redacted)
    if not question:
        call.cache = "skipped"
        return None
    text, scope = question
    hit, vector = await cache.exact(team["id"], scope, text), None
    if not hit:
        start = time.perf_counter()
        vector = await providers.embed(text, mock=bool(call.plan["first"] and call.plan["first"].provider == "mock"))
        call.waited += time.perf_counter() - start
        if vector:
            hit, clear = await cache.similar(team["id"], scope, text, vector, team["cache_threshold"])
            if hit and not clear and not await same_question(call, text, hit["question"]):
                hit = None
            elif hit:
                await cache.count_hit(hit["id"])
    if hit:
        call.cache = "hit"
        call.attempts.append({"cache": hit["question"], "from": hit["trace_id"], "likeness": round(hit.get("likeness", 1.0), 4)})
        call.answer = hit["answer"]
        return hit["answer"]
    call.cache, call.keep = "miss", (text, scope, vector)
    return None


async def _checked_json(call: Call, schema: dict) -> dict:
    """Waits for the whole answer, checks it, and gives the model one chance to repair it."""
    body = call.body
    for last_chance in (False, True):
        answer = whole(call, [e async for e in run_models(call, body, all_at_once=True)])
        text, problem = guard.json_problem(answer["message"].get("content") or "", schema)
        call.attempts[-1]["schema"] = problem or "ok"
        if not problem:
            answer["message"]["content"] = text
            return answer
        body = {**body, "messages": [*body["messages"], {"role": "assistant", "content": text or "(empty)"},
                                     {"role": "user", "content": f"That does not fit the JSON schema: {problem}. Send the corrected JSON only."}]}
    raise Refused(502, "schema_failed", f"The model's answer did not fit the schema, also after one repair: {problem}", kind="guardrail_error")


async def run_models(call: Call, body: dict, all_at_once: bool, policy: str | None = None) -> AsyncIterator[dict]:
    """Tries the candidates in order until one answers. Once the first piece is passed on we cannot switch any more,
    so with all_at_once nothing is passed on before the answer is complete."""
    plan = call.plan or {"policy": "cheapest", "first": None, "allowed": []}
    waiting = router.order(policy or plan["policy"], plan["first"], plan["allowed"])
    tries, refusal, end, rested = 0, None, time.perf_counter() + TOTAL_S, None
    while tries < MAX_TRIES and time.perf_counter() < end:
        if not waiting:
            if rested is not None or not (soonest := router.wakes_next(plan["first"], plan["allowed"], call.fail)):
                break
            waiting, rested = [soonest[0]], soonest[1] + 0.2 if soonest[1] <= WAIT_S else 0
            call.waited += rested
            await asyncio.sleep(rested)
        model = waiting.pop(0)
        if model.provider in call.fail:
            call.attempts.append({"model": model.id, "error": "told to fail by X-Tomato-Chaos", "ms": 0})
            waiting = [m for m in waiting if m.provider != model.provider]
            continue
        if not await health.may_try(model.id):
            continue
        for again in (False, True):
            tries += 1
            start, note = time.perf_counter(), {"model": model.id} | ({"waited_ms": round(rested * 1000)} if rested else {})
            call.attempts.append(note)
            events, head = providers.stream(model, body), []
            try:
                async with asyncio.timeout(FIRST_WORD_S) as clock:
                    async for event in events:
                        head.append(event)
                        if event["delta"] or event["finish"]:
                            clock.reschedule(None)
                            note.setdefault("first_ms", round((time.perf_counter() - start) * 1000))
                            if not all_at_once:
                                break
            except (ProviderError, TimeoutError) as caught:
                error = caught if isinstance(caught, ProviderError) else ProviderError("down", f"no first word in {FIRST_WORD_S} seconds")
                call.waited += time.perf_counter() - start
                note |= {"error": f"{error.kind}: {error}"[:300], "status": error.status, "ms": round((time.perf_counter() - start) * 1000)}
                if await _after_error(model, error) and not again and time.perf_counter() < end:
                    pause = random.uniform(0.2, 0.5)
                    call.waited += pause
                    await asyncio.sleep(pause)
                    continue
                if error.kind == "refused":
                    if refusal and refusal[0] != model.provider:  # two providers say no: it is the request, not the provider
                        raise Refused(400, "request_refused", f"The providers did not accept this request: {error}") from error
                    refusal = (model.provider, error)
                if error.kind != "busy":
                    waiting = router.after_failure(waiting, model.provider)
                if error.kind == "account":
                    waiting = [m for m in waiting if m.provider != model.provider]
                break
            call.waited += time.perf_counter() - start
            call.model = model
            async for event in _pass_on(call, model, events, head, note, start):
                yield event
            call.worked.append((model.id, note["first_ms"]))
            return
    if refusal:
        raise Refused(400, "request_refused", f"The provider did not accept this request: {refusal[1]}")
    raise Refused(503, "no_model_available", "No model could answer. " + "; ".join(f"{a['model']}: {a['error'][:80]}" for a in call.attempts if a.get("error"))[:600],
                  10, "server_error")


async def _pass_on(call: Call, model: Model, events, head: list, note: dict, start: float) -> AsyncIterator[dict]:
    usage, letters = {}, 0
    try:
        for event in head:
            usage, letters = event["usage"] or usage, letters + len(event["delta"].get("content", "") or str(event["delta"]))
            yield event
        async for event in events:
            usage, letters = event["usage"] or usage, letters + len(event["delta"].get("content", "") or str(event["delta"]))
            yield event
    except ProviderError as error:
        note["error"] = f"broke off halfway: {error}"[:300]
        await health.bad(model.id, str(error))
        raise
    finally:
        if not usage:  # the caller hung up, or the line broke: our best guess, marked as one
            asked = len(json.dumps(call.body.get("messages", ""), ensure_ascii=False)) // 4
            usage, note["guessed"] = {"prompt_tokens": asked, "completion_tokens": letters // 4, "total_tokens": asked + letters // 4}, True
        note |= {"ms": round((time.perf_counter() - start) * 1000), "tokens": usage.get("total_tokens")}
        call.charge(model, usage)


async def _after_error(model: Model, error: ProviderError) -> bool:
    """Tells the breaker. Returns True when the same model is worth one more try right away."""
    if error.kind == "busy":
        await health.busy(model.id, error.wait, str(error))
        return False
    if error.kind == "account":
        await health.busy(model.id, 600, str(error))
        return False
    if error.kind == "refused":
        return False
    await health.bad(model.id, str(error))
    return error.status in (500, 502, 503) and health.state(model.id) == "closed"


def whole(call: Call, events: list[dict]) -> dict:
    """Puts the pieces of a stream together into one message."""
    message, finish, calls = {"role": "assistant", "content": None}, "stop", {}
    for event in events:
        if "content" in event["delta"]:
            message["content"] = (message["content"] or "") + event["delta"]["content"]
        for piece in event["delta"].get("tool_calls", []):
            made = calls.setdefault(piece["index"], {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            made["id"] = piece.get("id") or made["id"]
            if piece.get("extra_content"):
                made["extra_content"] = piece["extra_content"]
            for part in ("name", "arguments"):
                made["function"][part] += (piece.get("function") or {}).get(part) or ""
        finish = event["finish"] or finish
    if calls:
        message["tool_calls"] = [calls[n] for n in sorted(calls)]
    call.answer = {"message": message, "finish_reason": "tool_calls" if calls else finish}
    return call.answer


async def _join(first: dict, rest: AsyncIterator[dict]) -> AsyncIterator[dict]:
    try:
        yield first
        async for event in rest:
            yield event
    finally:
        await rest.aclose()


async def settle(call: Call, status: int = 200, error: str | None = None) -> None:
    """Step 8. For a refused request nothing was put aside, so only the trace is stored."""
    if call.team:
        if call.held or call.usage["total_tokens"]:
            await db.run("select finish($1, $2, $3, $4, $5, $6)", call.id, call.team["id"], call.usage["prompt_tokens"],
                         call.usage["total_tokens"] - call.usage["prompt_tokens"], call.cost, call.trace(status, error))
            call.held = False
        else:
            await db.run("insert into trace_queue (body) values ($1)", call.trace(status, error))


_drain = {"busy": False, "more": False}


async def drain() -> None:
    """Moves waiting traces into the store. One worker per copy of the app is enough: it goes round again if more came in."""
    _drain["more"] = True
    if _drain["busy"]:
        return
    _drain["busy"] = True
    try:
        while _drain["more"]:
            _drain["more"] = False
            await db.value("select drain()")
    finally:
        _drain["busy"] = False


async def afterwards(call: Call, worked: bool = True) -> None:
    """Work the caller does not wait for."""
    try:
        for model, ms in call.worked:
            await health.good(model, ms)
        await drain()
        if not worked:
            return
        if call.keep and call.answer and call.answer["finish_reason"] == "stop" and call.answer["message"].get("content"):
            text, scope, vector = call.keep
            await cache.keep(call.team["id"], scope, text, vector, call.answer, call.id, call.team["cache_ttl_s"])
        shadow = call.plan.get("config", {}).get("shadow")
        if shadow and call.cache != "hit" and call.model and call.answer and not call.fail and random.random() * 100 < shadow.get("percent", 100):
            await _shadow(call, router.by_name(shadow["model"]))
    except Exception as error:  # the caller already has a good answer
        print("afterwards:", type(error).__name__, error)


async def _shadow(call: Call, model: Model | None) -> None:
    """Sends the same request to another model, only to compare. Its answer never reaches the caller."""
    main = call.answer["message"].get("content")
    if not model or not main or model.provider not in live_providers() or health.state(model.id) != "closed":
        return
    side, start, problem, text = Call(body=call.body, key=""), time.perf_counter(), None, None
    try:
        text = whole(side, [e async for e in only(side, model, call.body)])["message"]["content"]
        await health.good(model.id, side.attempts[0].get("first_ms", 0))
    except ProviderError as error:
        problem = str(error)[:300]
    vectors = [await providers.embed(t[:4000], 4) for t in (main, text)] if text else [None, None]
    likeness = await db.value("select 1 - ($1::text::vector <=> $2::text::vector)", *vectors) if all(vectors) else None
    question = next((m["content"] for m in reversed(call.body["messages"]) if m["role"] == "user" and isinstance(m["content"], str)), "")
    await db.run("insert into shadow_runs values ($1, now(), $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14) on conflict do nothing",
                 call.id, call.team["id"], call.plan["route"], call.model.id, model.id, question[:2000], redacted(main), redacted(text), call.ms(),
                 round((time.perf_counter() - start) * 1000), call.cost, side.cost, likeness, problem)


async def only(call: Call, model: Model, body: dict) -> AsyncIterator[dict]:
    """One model, no second choice. For shadow calls and evals, where the point is what this model says."""
    start, note = time.perf_counter(), {"model": model.id}
    call.attempts.append(note)
    async for event in _pass_on(call, model, providers.stream(model, body), [], note, start):
        note.setdefault("first_ms", round((time.perf_counter() - start) * 1000))
        yield event


async def answer(call: Call) -> dict:
    """The whole path for callers inside the app, such as the MCP server."""
    try:
        found = await prepare(call)
        call.out_now()
    except Refused as error:
        await settle(call, error.status, error.code)
        await afterwards(call, worked=False)
        raise
    await settle(call)
    await afterwards(call)
    return found


async def usage_of(key: str) -> dict:
    """What a key's team has used this month, and what it may use."""
    r = await db.row("""select t.id as team, t.name, t.policy, least(coalesce(k.rpm, t.rpm), t.rpm) as rpm, t.budget_tokens, t.budget_inr::float, t.blocked_topics,
                          coalesce(u.requests, 0) as requests, coalesce(u.tokens_in, 0) as tokens_in, coalesce(u.tokens_out, 0) as tokens_out, coalesce(u.inr, 0)::float as inr
                        from api_keys k join teams t on t.id = k.team_id left join usage u on u.team_id = t.id and u.month = date_trunc('month', now())
                        where k.hash = $1 and k.revoked_at is null""", key_hash(key))
    if not r:
        raise Refused(401, "invalid_api_key", "This API key is not known or was switched off.", kind="authentication_error")
    return r | {"total_tokens": r["tokens_in"] + r["tokens_out"]}


async def new_key(team_id: str, name: str, rpm: int | None = None) -> str:
    """Only the hash is stored, so the key can be shown just this once."""
    key = "tmt_" + secrets.token_urlsafe(24)
    await db.run("insert into api_keys (hash, team_id, name, prefix, rpm) values ($1, $2, $3, $4, $5)", key_hash(key), team_id, name, key[:10], rpm)
    return key


def answer_body(call: Call, answer: dict) -> dict:
    return {"id": "chatcmpl-" + call.id, "object": "chat.completion", "created": int(time.time()), "model": call.model.id if call.model else "cache",
            "choices": [{"index": 0, "message": answer["message"], "finish_reason": answer["finish_reason"], "logprobs": None}], "usage": call.usage}


def fail_list(header: str | None) -> set[str]:
    match = re.search(r"fail-provider\s*=\s*([\w, -]+)", header or "")
    return {name.strip().lower() for name in match.group(1).split(",")} if match else set()


async def sse(call: Call, answer) -> AsyncIterator[str]:
    """The answer as an OpenAI stream."""
    def piece(delta: dict, finish: str | None = None, **more) -> str:
        return "data: " + json.dumps({"id": "chatcmpl-" + call.id, "object": "chat.completion.chunk", "created": made, "model": call.model.id if call.model else "cache",
                                      "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **more}, ensure_ascii=False) + "\n\n"
    made, status, problem, events, done = int(time.time()), 200, None, [], False
    try:
        yield piece({"role": "assistant", "content": ""})
        if isinstance(answer, dict):  # from the cache, or checked JSON: the whole text is here already
            message = answer["message"]
            for part in re.findall(r"\S+\s*|\s+", message.get("content") or ""):
                yield piece({"content": part})
            if message.get("tool_calls"):
                yield piece({"tool_calls": [{"index": n, **c} for n, c in enumerate(message["tool_calls"])]})
            finish = answer["finish_reason"]
        else:
            finish = "stop"
            async for event in answer:
                events.append(event)
                finish = event["finish"] or finish
                if event["delta"]:
                    yield piece(event["delta"])
            finish = whole(call, events)["finish_reason"]
        yield piece({}, finish)
        if (call.body.get("stream_options") or {}).get("include_usage"):
            yield "data: " + json.dumps({"id": "chatcmpl-" + call.id, "object": "chat.completion.chunk", "created": made,
                                         "model": call.model.id if call.model else "cache", "choices": [], "usage": call.usage}) + "\n\n"
        done = True
    except ProviderError as error:
        status, problem = 502, f"the provider broke off halfway: {error}"
        yield "data: " + json.dumps(Refused(502, "provider_broke_off", "The provider broke off in the middle of the answer. Please ask again.", kind="server_error").body()) + "\n\n"
    finally:
        if not done and not problem:
            status, problem = 499, "the caller hung up"
        # As its own task: when the caller hangs up, this function is cancelled, but the bill still has to be written.
        last = asyncio.create_task(_close(call, answer, events, status, problem))
        _closing.add(last)
        last.add_done_callback(_closing.discard)
        await asyncio.shield(last)
    yield "data: [DONE]\n\n"
    await afterwards(call, not problem)


_closing: set[asyncio.Task] = set()


async def _close(call: Call, answer, events: list[dict], status: int, problem: str | None) -> None:
    if hasattr(answer, "aclose"):
        await answer.aclose()
    if events and not call.answer:
        whole(call, events)
    await settle(call, status, problem)

