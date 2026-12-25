"""The web app. The gateway's own addresses are here, the control plane is in admin.py."""
import os
import secrets

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask

from . import db, gateway
from .catalog import MODELS, POLICIES, live_providers
from .gateway import Call, Refused

app = FastAPI(title="Tomato AI Platform", docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None)


def bearer(request: Request) -> str:
    return request.headers.get("authorization", "").removeprefix("Bearer ").strip()


@app.exception_handler(Refused)
async def refused(_: Request, error: Refused):
    return JSONResponse(error.body(), error.status, headers={"Retry-After": str(int(error.wait))} if error.wait else None)


@app.post("/v1/chat/completions")
async def chat(request: Request):
    try:
        body = await request.json()
        assert isinstance(body, dict)
    except (ValueError, AssertionError):
        raise Refused(400, "bad_json", "The request body must be a JSON object.") from None
    h = request.headers
    call = Call(body=body, key=bearer(request), fail=gateway.fail_list(h.get("x-tomato-chaos")), use_cache=h.get("x-tomato-cache") != "off",
                session=(h.get("x-tomato-session") or body.get("user") or None), kind=h.get("x-tomato-kind", "chat")[:20])
    try:
        answer = await gateway.prepare(call)
        call.out_now()
        if body.get("stream"):
            return StreamingResponse(gateway.sse(call, answer), media_type="text/event-stream",
                                     headers=call.headers() | {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})
        await gateway.settle(call)
        return JSONResponse(gateway.answer_body(call, answer), headers=call.headers(), background=BackgroundTask(gateway.afterwards, call))
    except Refused as error:
        async def store():
            await gateway.settle(call, error.status, error.code)
            await gateway.afterwards(call, worked=False)
        headers = call.headers() | ({"Retry-After": str(int(error.wait))} if error.wait else {})
        return JSONResponse(error.body(), error.status, headers=headers, background=BackgroundTask(store))


@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": name, "object": "model", "owned_by": "tomato"} for name in ("auto", *POLICIES)] +
            [{"id": m.id, "object": "model", "owned_by": m.provider} for m in MODELS.values() if m.provider in live_providers()]}


@app.get("/v1/usage")
async def usage(request: Request):
    """What the key's team has used this month, and what is left."""
    r = await db.row("""select t.id as team, t.name, t.policy, least(coalesce(k.rpm, t.rpm), t.rpm) as rpm, t.budget_tokens, t.budget_inr::float, t.blocked_topics,
                          coalesce(u.requests, 0) as requests, coalesce(u.tokens_in, 0) as tokens_in, coalesce(u.tokens_out, 0) as tokens_out, coalesce(u.inr, 0)::float as inr
                        from api_keys k join teams t on t.id = k.team_id left join usage u on u.team_id = t.id and u.month = date_trunc('month', now())
                        where k.hash = $1 and k.revoked_at is null""", gateway.key_hash(bearer(request)))
    if not r:
        raise Refused(401, "invalid_api_key", "This API key is not known or was switched off.", kind="authentication_error")
    return r | {"total_tokens": r["tokens_in"] + r["tokens_out"]}


async def new_key(team_id: str, name: str, rpm: int | None = None) -> str:
    key = "tmt_" + secrets.token_urlsafe(24)
    await db.run("insert into api_keys (hash, team_id, name, prefix, rpm) values ($1, $2, $3, $4, $5)", gateway.key_hash(key), team_id, name, key[:10], rpm)
    return key


@app.post("/api/eval/team")
async def eval_team(request: Request):
    """Makes a fresh team with its own key, for automatic checks. Only when EVAL_API is on."""
    if os.environ.get("EVAL_API") != "on":
        raise Refused(404, "off", "The eval addresses are switched off here.")
    raw = await request.body()
    try:
        asked = (await request.json()) if raw.strip() else {}
        rpm = 60 if asked.get("rpm") is None else max(0, min(int(asked["rpm"]), 100_000))
        budget = None if asked.get("budget_inr") is None else max(0.0, float(asked["budget_inr"]))
        topics = [str(t).strip()[:100] for t in asked.get("blocked_topics") or [] if str(t).strip()][:20]
    except (ValueError, TypeError, AttributeError):
        raise Refused(400, "bad_json", 'Send JSON like {"rpm": 60, "budget_inr": 50, "blocked_topics": ["politics"]}. All three are optional.') from None
    if (await db.value("select count(*) from teams where is_eval and created_at > now() - interval '1 hour'")) >= 300:
        raise Refused(429, "too_many_teams", "Too many eval teams in the last hour. Try again later.", 600, "rate_limit_error")
    team = "eval-" + secrets.token_hex(4)
    await db.run("insert into teams (id, name, rpm, budget_inr, blocked_topics, is_eval) values ($1, $2, $3, $4, $5, true)", team, "Eval " + team[5:], rpm, budget, topics)
    return {"api_key": await new_key(team, "eval"), "team": team, "rpm": rpm, "budget_inr": budget, "blocked_topics": topics}


@app.get("/api/eval/providers")
async def eval_providers():
    if os.environ.get("EVAL_API") != "on":
        raise Refused(404, "off", "The eval addresses are switched off here.")
    return {"providers": live_providers()}


@app.get("/api/health")
async def alive():
    return {"ok": await db.value("select true")}
