"""The control plane: what the admin pages and the MCP server use. Nothing here is on the hot path."""
import hmac
import os
import secrets

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse

from . import agent, cache, db, evals, gateway, health, prompts, router
from .catalog import MODELS, POLICIES, live_providers
from .gateway import Refused

api = APIRouter(prefix="/api")
HOURS = {"1h": 1, "24h": 24, "7d": 168, "30d": 720}


async def who(request: Request, change: bool = False) -> str:
    """The role of whoever is asking. Viewers may look at everything and change nothing."""
    ticket = request.cookies.get("tomato") or request.headers.get("authorization", "").removeprefix("Bearer ")
    role = await db.value("select role from sessions where hash = $1 and expires_at > now()", gateway.key_hash(ticket)) if ticket else None
    if not role:
        raise Refused(401, "sign_in", "Please sign in.")
    if change and role != "admin":
        raise Refused(403, "viewer", "You are signed in as a viewer. Viewers can look at everything but not change it.")
    return role


async def noted(role: str, what: str) -> None:
    await db.run("insert into audit (who, what) values ($1, $2)", role, what)


async def body_of(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise Refused(400, "bad_json", "Send a JSON object.")
    return body


@api.post("/login")
async def login(request: Request):
    body = await body_of(request)
    for role in ("admin", "viewer"):
        wanted = os.environ.get(role.upper() + "_PASSWORD", "")
        if wanted and body.get("user") == role and hmac.compare_digest(str(body.get("password", "")).encode(), wanted.encode()):
            ticket = secrets.token_urlsafe(32)
            await db.run("delete from sessions where expires_at < now()")
            await db.run("insert into sessions values ($1, $2, now() + interval '7 days')", gateway.key_hash(ticket), role)
            out = JSONResponse({"role": role})
            out.set_cookie("tomato", ticket, max_age=7 * 86400, httponly=True, samesite="strict", secure=request.url.scheme == "https" or "vercel" in request.headers.get("host", ""), path="/")
            return out
    raise Refused(401, "wrong_login", "That user name and password do not match.")


@api.post("/logout")
async def logout(request: Request):
    await db.run("delete from sessions where hash = $1", gateway.key_hash(request.cookies.get("tomato", "")))
    out = JSONResponse({"ok": True})
    out.delete_cookie("tomato", path="/")
    return out


@api.get("/me")
async def me(request: Request):
    return {"role": await who(request)}


# ---- dashboard

@api.get("/overview")
async def overview(request: Request, period: str = "24h", team: str = ""):
    await who(request)
    return await numbers(period, team)


async def numbers(period: str = "24h", team: str = "") -> dict:
    hours = HOURS.get(period, 24)
    bucket = {1: "2 minutes", 24: "1 hour", 168: "6 hours", 720: "1 day"}[hours]
    # Load tests run against a mock model. They would drown the real numbers, so they only show when their own team is chosen.
    where, args = "at > now() - make_interval(hours => $1) and (team_id = $2 or ($2 = '' and team_id <> 'load-test'))", (hours, team)
    totals = await db.row(f"""select count(*) as requests, count(*) filter (where status >= 500 or status = 499) as errors, count(*) filter (where status = 429) as limited,
          count(*) filter (where status = 400 and error = 'blocked_topic') as blocked, count(*) filter (where fallback and status = 200) as rescued,
          coalesce(sum(inr), 0)::float as inr, coalesce(sum(tokens_in), 0) as tokens_in, coalesce(sum(tokens_out), 0) as tokens_out,
          percentile_cont(array[0.5, 0.95, 0.99]) within group (order by ms) filter (where status = 200) as ms,
          percentile_cont(array[0.5, 0.95, 0.99]) within group (order by overhead_ms) filter (where status = 200) as overhead,
          percentile_cont(array[0.5, 0.95]) within group (order by first_ms) filter (where status = 200 and stream) as first_ms,
          count(*) filter (where cache = 'hit') as cache_hits, count(*) filter (where cache in ('hit', 'miss')) as cache_asked,
          count(*) filter (where redacted <> '{{}}') as redacted from traces where {where}""", *args)
    series = await db.rows(f"""select date_bin($3::text::interval, at, 'epoch'::timestamptz) as at, count(*) as requests, count(*) filter (where status >= 500 or status = 499) as errors,
          percentile_cont(0.5) within group (order by ms) filter (where status = 200) as p50, percentile_cont(0.95) within group (order by ms) filter (where status = 200) as p95,
          count(*) filter (where cache = 'hit') as hits, sum(inr)::float as inr from traces where {where} group by 1 order by 1""", *args, bucket)
    teams = await db.rows(f"""select case when t.is_eval then 'eval' else t.id end as id, case when t.is_eval then 'Eval teams' else t.name end as name, count(*) as requests, sum(x.inr)::float as inr, sum(x.tokens_in + x.tokens_out) as tokens from traces x join teams t on t.id = x.team_id
          where {where} group by 1, 2 order by inr desc, requests desc limit 12""", *args)
    models = await db.rows(f"""select provider, model, count(*) as requests, percentile_cont(0.5) within group (order by ms)::int as p50, percentile_cont(0.95) within group (order by ms)::int as p95,
          sum(inr)::float as inr from traces where {where} and model is not null and status = 200 group by 1, 2 order by requests desc""", *args)
    # A caller rarely sees a provider's failure, because the next one answers. So failures are counted from the attempts.
    failures = await db.rows(f"""select split_part(a->>'model', '/', 1) as provider, split_part(a->>'error', ':', 1) as kind, count(*) as times
          from traces, jsonb_array_elements(attempts) a where {where} and a ? 'error' group by 1, 2 order by times desc""", *args)
    saved = await db.value(f"""select coalesce(sum(o.inr), 0)::float from traces x join traces o on o.id = x.attempts->0->>'from' where x.cache = 'hit' and {where.replace("at >", "x.at >").replace("team_id", "x.team_id")}""", *args)
    return {"totals": totals | {"saved_inr": saved}, "series": series, "bucket": bucket, "teams": teams, "models": models, "failures": failures}


@api.get("/traces")
async def traces(request: Request, team: str = "", session: str = "", show: str = "", before: str = "", limit: int = 50):
    await who(request)
    return await find_traces(team, session, show, before, limit)


async def find_traces(team: str = "", session: str = "", show: str = "", before: str = "", limit: int = 50) -> list[dict]:
    kinds = {"errors": "x.status >= 400", "fallback": "x.fallback", "cached": "x.cache = 'hit'", "redacted": "x.redacted <> '{}'", "agent": "x.kind = 'agent'"}
    return await db.rows(f"""select x.id, x.at, x.team_id, t.name as team, x.kind, x.session, x.route, x.policy, x.status, x.error, x.provider, x.model, x.tokens_in, x.tokens_out,
          x.inr::float, x.ms, x.first_ms, x.overhead_ms, x.cache, x.fallback, x.stream, x.redacted, x.prompt, x.variant from traces x left join teams t on t.id = x.team_id
          where (x.team_id = $1 or ($1 = '' and x.team_id <> 'load-test')) and ($2 = '' or x.session = $2) and ($3 = '' or x.at < (select at from traces where id = $3)) and {kinds.get(show, 'true')}
          order by x.at desc limit $4""", team, session, before, max(1, min(limit, 200)))


@api.get("/traces/{trace_id}")
async def one_trace(request: Request, trace_id: str):
    await who(request)
    found = await db.row("select x.*, x.inr::float as inr, t.name as team from traces x left join teams t on t.id = x.team_id where x.id = $1", trace_id)
    if not found:
        raise Refused(404, "no_trace", "There is no trace with that id (yet).")
    return found


# ---- teams, keys, routes

@api.get("/teams")
async def teams(request: Request):
    await who(request)
    return {"policies": POLICIES, "teams": await team_list(), "models": [m for m in MODELS if MODELS[m].provider in live_providers()]}


async def team_list() -> list[dict]:
    return await db.rows("""select t.*, t.budget_inr::float as budget_inr, coalesce(u.requests, 0) as requests, coalesce(u.tokens_in + u.tokens_out, 0) as tokens, coalesce(u.inr, 0)::float as inr,
          (select coalesce(jsonb_agg(jsonb_build_object('prefix', k.prefix, 'name', k.name, 'rpm', k.rpm, 'revoked', k.revoked_at is not null) order by k.created_at), '[]') from api_keys k where k.team_id = t.id) as keys,
          (select coalesce(jsonb_agg(to_jsonb(r) order by r.name), '[]') from routes r where r.team_id = t.id) as routes
        from teams t left join usage u on u.team_id = t.id and u.month = date_trunc('month', now()) where not t.is_eval order by t.name""")


def _team_values(body: dict) -> dict:
    def number(name, low, high, whole=True):
        v = body.get(name)
        if v in (None, ""):
            return None
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = -1.0
        if not low <= v <= high:
            raise Refused(400, "bad_value", f"{name} must be a number from {low} to {high}.")
        return int(v) if whole else v
    if body.get("policy", "cheapest") not in POLICIES:
        raise Refused(400, "bad_value", "policy must be cheapest, fastest or best.")
    return {"name": str(body.get("name") or "").strip()[:60], "policy": body.get("policy", "cheapest"), "rpm": number("rpm", 0, 100_000) if body.get("rpm") not in (None, "") else 60,
            "budget_tokens": number("budget_tokens", 0, 10**12), "budget_inr": number("budget_inr", 0, 10**9, False),
            "blocked_topics": [str(t).strip()[:100] for t in body.get("blocked_topics") or [] if str(t).strip()][:20], "cache_on": bool(body.get("cache_on", True)),
            "cache_threshold": number("cache_threshold", 0.5, 1, False) or cache.THRESHOLD, "cache_ttl_s": number("cache_ttl_s", 1, 30 * 86400) or 3600}


@api.post("/teams")
async def add_team(request: Request):
    role = await who(request, change=True)
    v = _team_values(await body_of(request))
    team_id = "-".join("".join(c if c.isalnum() else " " for c in v["name"].lower()).split())[:40]
    if not team_id or await db.value("select 1 from teams where id = $1", team_id):
        raise Refused(400, "bad_name", "Give the team a name that is not used yet.")
    await db.run(f"insert into teams (id, {', '.join(v)}) values ($1, {', '.join(f'${n}' for n in range(2, len(v) + 2))})", team_id, *v.values())
    await noted(role, f"added team {team_id}")
    return {"id": team_id}


@api.put("/teams/{team_id}")
async def change_team(request: Request, team_id: str):
    role = await who(request, change=True)
    v = _team_values(await body_of(request))
    v["name"] = v["name"] or team_id
    done = await db.run(f"update teams set {', '.join(f'{k} = ${n}' for n, k in enumerate(v, 2))} where id = $1", team_id, *v.values())
    if done == "UPDATE 0":
        raise Refused(404, "no_team", "There is no such team.")
    await noted(role, f"changed team {team_id}: " + ", ".join(f"{k}={x}" for k, x in v.items()))
    return {"ok": True}


@api.post("/teams/{team_id}/keys")
async def add_key(request: Request, team_id: str):
    role = await who(request, change=True)
    body = await body_of(request)
    if not await db.value("select 1 from teams where id = $1", team_id):
        raise Refused(404, "no_team", "There is no such team.")
    key = await gateway.new_key(team_id, str(body.get("name") or "key")[:40], int(body["rpm"]) if str(body.get("rpm") or "").isdigit() else None)
    await noted(role, f"made key {key[:10]}… for {team_id}")
    return {"api_key": key}


@api.delete("/teams/{team_id}/keys/{prefix}")
async def stop_key(request: Request, team_id: str, prefix: str):
    role = await who(request, change=True)
    await db.run("update api_keys set revoked_at = now() where team_id = $1 and prefix = $2 and revoked_at is null", team_id, prefix)
    await noted(role, f"switched off key {prefix}… of {team_id}")
    return {"ok": True}


@api.put("/teams/{team_id}/cache/clear")
async def clear_cache(request: Request, team_id: str):
    role = await who(request, change=True)
    await db.run("delete from cache_entries where team_id = $1", team_id)
    await noted(role, f"emptied the cache of {team_id}")
    return {"ok": True}


@api.put("/teams/{team_id}/routes/{name}")
async def set_route(request: Request, team_id: str, name: str):
    role = await who(request, change=True)
    body = await body_of(request)
    if body.get("policy") not in POLICIES or router.by_name(name) or name in (*POLICIES, "auto") or not name.replace("-", "").replace("_", "").isalnum():
        raise Refused(400, "bad_route", "A route needs a simple name that is not a model or a policy, and a policy.")
    models = [m.id for x in body.get("models") or [] if (m := router.by_name(x))]
    test, shadow = body.get("experiment") or None, body.get("shadow") or None
    if test and not (test.get("name") and router.by_name(test.get("a", "")) and router.by_name(test.get("b", ""))):
        raise Refused(400, "bad_route", "An A/B test needs a name and two known models.")
    if shadow and not router.by_name(shadow.get("model", "")):
        raise Refused(400, "bad_route", "Shadow traffic needs a known model.")
    await db.run("""insert into routes values ($1, $2, $3, $4, $5, $6) on conflict (team_id, name) do update set policy = excluded.policy, models = excluded.models,
                    experiment = excluded.experiment, shadow = excluded.shadow""", team_id, name, body["policy"], models, test, shadow)
    await noted(role, f"set route {name} of {team_id}")
    return {"ok": True}


# ---- models and their health

@api.get("/models")
async def models(request: Request):
    await who(request)
    return await model_list()


async def model_list() -> list[dict]:
    view = await health.refresh()
    return [{"id": m.id, "provider": m.provider, "state": health.state(m.id) if m.provider in live_providers() else "no key", "quality": m.quality, "usd_in": m.price_in, "usd_out": m.price_out,
             "speed_ms": round(health.speed(m.id)), "used_today": health.used(m.id), "per_day": m.per_day, "fails": (h := view.get(m.id) or {}).get("fails", 0), "trips": h.get("trips", 0),
             "open_until": h.get("open_until"), "last_error": h.get("last_error"), "enabled": h.get("enabled", True)} for m in MODELS.values() if m.provider != "mock"]


@api.put("/models/{provider}/{name}")
async def switch_model(request: Request, provider: str, name: str):
    role = await who(request, change=True)
    model, on = f"{provider}/{name}", bool((await body_of(request)).get("enabled"))
    if model not in MODELS:
        raise Refused(404, "no_model", "There is no such model.")
    await db.run("insert into health (model, enabled) values ($1, $2) on conflict (model) do update set enabled = $2, fails = 0, trips = 0, open_until = null", model, on)
    await noted(role, f"switched {model} {'on' if on else 'off'}")
    return {"ok": True}


# ---- prompts and evals

@api.get("/prompts")
async def prompt_list(request: Request):
    await who(request)
    return await db.rows("""select p.*, (select jsonb_agg(to_jsonb(v) order by v.version desc) from prompt_versions v where v.name = p.name) as versions,
                            (select coalesce(jsonb_agg(s.name), '[]') from eval_sets s where s.prompt = p.name) as sets from prompts p order by p.name""")


@api.post("/prompts/{name}/versions")
async def add_version(request: Request, name: str):
    role = await who(request, change=True)
    body = await body_of(request)
    if not str(body.get("template") or "").strip() or len(name) > 60:
        raise Refused(400, "bad_prompt", "The prompt is empty.")
    version = await prompts.add_version(name, str(body["template"])[:20000], str(body.get("note") or "")[:200])
    await noted(role, f"saved {name} v{version}")
    return {"version": version}


@api.put("/prompts/{name}/live")
async def promote(request: Request, name: str):
    role = await who(request, change=True)
    try:
        version = int((await body_of(request)).get("version"))
        await prompts.promote(name, version)
    except (prompts.PromptError, TypeError, ValueError) as error:
        raise Refused(400, "bad_prompt", str(error)) from error
    await noted(role, f"made {name} v{version} live")
    return {"ok": True}


@api.get("/evals")
async def eval_list(request: Request):
    await who(request)
    return {"sets": await db.rows("select s.*, (select count(*) from eval_cases c where c.set_name = s.name) as cases from eval_sets s order by name"),
            "runs": await db.rows("""select r.*, (select count(*) from eval_results e where e.run_id = r.id) as done,
                                       (select count(*) from eval_cases c where c.set_name = r.set_name) * cardinality(r.versions) * cardinality(r.models) as total from eval_runs r order by created_at desc limit 20""")}


@api.post("/evals")
async def start_eval(request: Request, later: BackgroundTasks):
    role = await who(request, change=True)
    body = await body_of(request)
    run = await evals.start(str(body.get("set")), [int(v) for v in body.get("versions") or [] if str(v).isdigit()], [str(m) for m in body.get("models") or []][:4])
    later.add_task(evals.work, run)
    await noted(role, f"started eval {run}")
    return {"id": run}


@api.get("/evals/{run_id}")
async def eval_report(request: Request, run_id: str, later: BackgroundTasks):
    await who(request)
    found = await evals.report(run_id)
    if found["status"] != "done":
        later.add_task(evals.work, run_id)  # looking at a run also wakes it up, if its worker has gone
    return found


# ---- refund agent, shadow traffic, A/B tests, log of changes

@api.get("/agent")
async def agent_data(request: Request):
    await who(request)
    await agent.lay_out_orders()
    return {"customers": await db.rows("select customer, jsonb_agg(to_jsonb(o) - 'customer' order by placed_at desc) as orders from orders o group by customer order by customer"),
            "refunds": await db.rows("select r.*, o.customer, o.restaurant from refunds r join orders o on o.id = r.order_id order by r.at desc limit 50")}


@api.post("/agent")
async def agent_turn(request: Request):
    await who(request)
    body = await body_of(request)
    messages = [{"role": m["role"], "content": str(m["content"])[:2000]} for m in body.get("messages") or [] if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content")][-12:]
    if not messages or not body.get("customer"):
        raise Refused(400, "bad_messages", "Choose a customer and write a message.")
    return await agent.talk(messages, str(body["customer"]), str(body["session"])[:60] if body.get("session") else None, base_url(request), str(body["chaos"])[:60] if body.get("chaos") else None)


@api.post("/agent/reset")
async def reset_orders(request: Request):
    """Lays the made-up orders out again and forgets their refunds. Viewers may do this too: it is only demo data."""
    await who(request)
    await agent.lay_out_orders(force=True)
    return {"ok": True}


def base_url(request: Request) -> str:
    return os.environ.get("PUBLIC_URL") or str(request.base_url).rstrip("/")


@api.put("/refunds/{order_id}")
async def decide_refund(request: Request, order_id: str):
    role = await who(request, change=True)
    state = "paid" if (await body_of(request)).get("approve") else "declined"
    done = await db.run("update refunds set state = $2 where order_id = $1 and state = 'needs_person'", order_id, state)
    if done == "UPDATE 0":
        raise Refused(409, "decided", "This refund was already decided.")
    await noted(role, f"refund for {order_id}: {state}")
    return {"ok": True}


@api.get("/shadow")
async def shadow_report(request: Request):
    await who(request)
    return {"pairs": await db.rows("""select route, main_model, shadow_model, count(*) as requests, count(error) as failed, avg(likeness)::float as likeness,
               percentile_cont(0.5) within group (order by main_ms)::int as main_ms, percentile_cont(0.5) within group (order by shadow_ms)::int as shadow_ms,
               (sum(main_inr) / count(*) * 1000)::float as main_inr, (sum(shadow_inr) / count(*) * 1000)::float as shadow_inr from shadow_runs group by 1, 2, 3 order by requests desc"""),
            "latest": await db.rows("select *, main_inr::float, shadow_inr::float from shadow_runs order by at desc limit 30")}


@api.get("/experiments")
async def experiments(request: Request):
    await who(request)
    return await db.rows("""select team_id, split_part(variant, ':', 1) as test, split_part(variant, ':', 2) as side, mode() within group (order by model) as model, count(*) as requests, count(*) filter (where fallback) as fell_back,
               count(distinct session) as sessions, avg((status <> 200)::int)::float as error_rate, percentile_cont(0.5) within group (order by ms) filter (where status = 200)::int as p50, (avg(inr) * 1000)::float as inr_per_1000,
               count(*) filter (where score = 1) as liked, count(*) filter (where score = -1) as disliked from traces where variant is not null group by 1, 2, 3 order by 1, 2, 3""")


@api.get("/audit")
async def audit(request: Request):
    await who(request)
    return await db.rows("select at, who, what from audit order by id desc limit 100")
