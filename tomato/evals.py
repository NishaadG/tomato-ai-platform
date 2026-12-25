"""Prompt evals: every case, against every prompt version, on every model. Runs in the background.

A run is a list of small pieces of work, all visible in the database. The worker does the pieces that have no result yet, so when it
is stopped halfway (a deploy, a time limit) the next one simply carries on. A heartbeat keeps two workers from doing one run together.
"""
import asyncio
import json
import re
import secrets
import time

from . import db, gateway, guard, prompts, router
from .gateway import Call, Refused

BEAT_S, LONGEST_S, AT_ONCE = 25, 240, 3


async def start(set_name: str, versions: list[int], models: list[str]) -> str:
    if not await db.value("select 1 from eval_sets where name = $1", set_name):
        raise Refused(404, "no_such_set", f"There is no eval set called {set_name}.")
    known = [m.id for name in models if (m := router.by_name(name))]
    there = {r["version"] for r in await db.rows("select v.version from prompt_versions v join eval_sets s on s.prompt = v.name where s.name = $1", set_name)}
    if not versions or not set(versions) <= there or not known or len(known) != len(models):
        raise Refused(400, "bad_run", "Choose at least one saved prompt version and one known model.")
    run = "run_" + secrets.token_hex(5)
    await db.run("insert into eval_runs (id, set_name, versions, models) values ($1, $2, $3, $4)", run, set_name, sorted(set(versions)), known)
    return run


async def work(run_id: str) -> None:
    """Does the open pieces of one run. Safe to call at any time, by anyone."""
    run = await db.row("""update eval_runs set status = 'running', beat_at = now(), error = null where id = $1 and status in ('queued', 'running', 'paused')
                          and (beat_at is null or beat_at < now() - make_interval(secs => $2)) returning *""", run_id, float(BEAT_S))
    if not run:
        return
    prompt = await db.value("select prompt from eval_sets where name = $1", run["set_name"])
    todo = await db.rows("""select c.id, c.variables, c.checks, v.version, m.model from eval_cases c cross join unnest($2::int[]) as v(version) cross join unnest($3::text[]) as m(model)
                            where c.set_name = $1 and not exists (select 1 from eval_results r where r.run_id = $4 and r.case_id = c.id and r.version = v.version and r.model = m.model)
                            order by c.id, v.version, m.model""", run["set_name"], run["versions"], run["models"], run_id)
    lanes = {model: asyncio.Semaphore(AT_ONCE) for model in run["models"]}
    end, troubles = time.monotonic() + LONGEST_S, []

    async def beat() -> None:
        while True:
            await asyncio.sleep(BEAT_S / 3)
            await db.run("update eval_runs set beat_at = now() where id = $1", run_id)

    async def one(piece: dict) -> None:
        async with lanes[piece["model"]]:
            for wait in (0, 8, 20, 35):  # the free plans allow only a few calls a minute, so a busy model gets more time
                await asyncio.sleep(wait)
                if time.monotonic() > end:
                    return
                trouble = await _judge(run_id, prompt, piece)
                if not trouble:
                    return
            troubles.append(trouble)

    pulse = asyncio.create_task(beat())
    try:
        await asyncio.gather(*[one(piece) for piece in todo])
    finally:
        pulse.cancel()
    left = await db.value("""select count(*) from eval_cases where set_name = $1""", run["set_name"]) * len(run["versions"]) * len(run["models"]) - \
        await db.value("select count(*) from eval_results where run_id = $1", run_id)
    await db.run("""update eval_runs set status = $2, error = $3, beat_at = null, finished_at = case when $2 = 'done' then now() end where id = $1""",
                 run_id, "done" if left <= 0 else "paused", None if left <= 0 else f"{left} answers are still missing. " + (troubles[0] if troubles else "Out of time.")[:300])


async def _judge(run_id: str, prompt: str, piece: dict) -> str | None:
    """One case, one version, one model. Goes through the same model code as real traffic, but only to the model under test."""
    model = router.by_name(piece["model"])
    checks = piece["checks"]
    variables = dict(piece["variables"])
    question = variables.pop("message", "")
    _, system = await prompts.render(prompt, variables, piece["version"])
    call = Call(body={}, key="")
    body = guard.redact_all({"messages": [{"role": "system", "content": system}, {"role": "user", "content": question}], "temperature": 0, "max_tokens": 400}, {})
    try:
        events = [e async for e in gateway.only(call, model, body)]
    except gateway.ProviderError as error:
        return f"{model.id}: {error}"[:300]
    text = gateway.whole(call, events)["message"]["content"] or ""
    passed, why = check(text, checks)
    await db.run("insert into eval_results values ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) on conflict do nothing", run_id, piece["id"], piece["version"], model.id,
                 passed, text[:4000], why, call.attempts[0]["ms"], call.cost, call.usage["total_tokens"])
    return None


def check(text: str, checks: dict) -> tuple[bool, str]:
    """Plain rules, no model as the judge: the same answer always gets the same mark."""
    data = None
    if "json" in checks:
        bare, problem = guard.json_problem(text, {})
        if problem:
            return False, problem
        data = json.loads(bare)
        for name, wanted in checks["json"].items():
            got = data.get(name) if isinstance(data, dict) else None
            if str(got).strip().lower() != str(wanted).strip().lower():
                return False, f"{name} should be {wanted}, got {got}"
    low = text.lower()
    for word in checks.get("has", []):
        if word.lower() not in low:
            return False, f"should mention {word}"
    for word in checks.get("lacks", []):
        if re.search(rf"(?<!\w){re.escape(word.lower())}(?!\w)", low):
            return False, f"should not mention {word}"
    if checks.get("max_words") and len(text.split()) > checks["max_words"]:
        return False, f"{len(text.split())} words, at most {checks['max_words']} allowed"
    return True, "ok"


async def report(run_id: str) -> dict:
    run = await db.row("select r.*, s.prompt from eval_runs r join eval_sets s on s.name = r.set_name where r.id = $1", run_id)
    if not run:
        raise Refused(404, "no_such_run", "There is no such run.")
    table = await db.rows("""select version, model, count(*) as cases, count(*) filter (where passed) as passed, round(100.0 * avg(passed::int), 1)::float as accuracy,
                               percentile_cont(0.5) within group (order by ms)::int as p50_ms, percentile_cont(0.95) within group (order by ms)::int as p95_ms,
                               sum(inr)::float as inr, (sum(inr) / count(*) * 1000)::float as inr_per_1000, sum(tokens) as tokens
                             from eval_results where run_id = $1 group by version, model order by version, model""", run_id)
    details = await db.rows("""select e.case_id, e.version, e.model, e.passed, e.why, e.output, e.ms, c.variables, c.checks from eval_results e join eval_cases c on c.id = e.case_id
                               where e.run_id = $1 order by e.case_id, e.version, e.model""", run_id)
    total = await db.value("select count(*) from eval_cases where set_name = $1", run["set_name"]) * len(run["versions"]) * len(run["models"])
    return run | {"total": total, "done": len(details), "table": table, "details": details}
