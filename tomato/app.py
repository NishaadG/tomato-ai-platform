"""The web app. The gateway's own addresses are here, the control plane is in admin.py."""
import os
import secrets
import traceback
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

from . import admin, db, gateway, mcp
from .catalog import MODELS, POLICIES, live_providers
from .gateway import Call, Refused

app = FastAPI(title="Tomato AI Platform", docs_url="/api/docs", openapi_url="/api/openapi.json", redoc_url=None)
app.include_router(admin.api)
app.include_router(mcp.mcp)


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
    except Exception as problem:
        if isinstance(problem, Refused):
            error = problem
        else:  # a mistake of ours: the caller gets a proper answer, the details go to the log
            traceback.print_exception(problem)
            error = Refused(500, "internal_error", "Something went wrong inside the gateway. The trace has been stored.", kind="server_error")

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
    return await gateway.usage_of(bearer(request))


@app.get("/v1/traces")
async def traces(request: Request, limit: int = 20):
    """A team's own requests, newest first."""
    team = (await gateway.usage_of(bearer(request)))["team"]
    return {"data": await admin.find_traces(team, limit=limit)}


@app.get("/v1/traces/{trace_id}")
async def trace(request: Request, trace_id: str):
    team = (await gateway.usage_of(bearer(request)))["team"]
    found = await db.row("select *, inr::float as inr from traces where id = $1 and team_id = $2", trace_id, team)
    if not found:
        raise Refused(404, "no_trace", "Your team has no trace with that id (yet).")
    return found


@app.post("/v1/feedback")
async def feedback(request: Request):
    """Thumbs up (1) or down (-1) for an answer. This is what A/B tests are judged by."""
    team, body = (await gateway.usage_of(bearer(request)))["team"], await admin.body_of(request)
    if body.get("score") not in (1, -1):
        raise Refused(400, "bad_score", "score must be 1 or -1.")
    done = await db.run("update traces set score = $3 where id = $1 and team_id = $2", str(body.get("trace")), team, body["score"])
    if done == "UPDATE 0":
        raise Refused(404, "no_trace", "Your team has no trace with that id (yet).")
    return {"ok": True}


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
    return {"api_key": await gateway.new_key(team, "eval"), "team": team, "rpm": rpm, "budget_inr": budget, "blocked_topics": topics}


@app.get("/api/eval/providers")
async def eval_providers():
    if os.environ.get("EVAL_API") != "on":
        raise Refused(404, "off", "The eval addresses are switched off here.")
    return {"providers": live_providers()}


@app.get("/api/health")
async def alive():
    return {"app": "tomato-pass", "ok": await db.value("select true")}


if not os.environ.get("VERCEL"):  # on Vercel the CDN serves the pages
    app.mount("/", StaticFiles(directory=Path(__file__).parents[1] / "public", html=True))
