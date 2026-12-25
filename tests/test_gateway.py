"""Fallback, breaker, cache, guardrails, prompts and traces, through the whole path."""
import json

import pytest

from tomato import db, gateway, health, prompts
from tomato.catalog import MODELS
from tomato.gateway import Call, Refused


async def test_the_next_provider_takes_over(fake, team, ask):
    key = await team()
    for trouble in (500, 429, "slow", "cut", 401):
        await db.run("delete from health")
        health.forget()
        fake.does = {"mistral": trouble}
        call, answer = await ask(key, f"hi {trouble}")
        assert call.model.provider != "mistral" and call.fell_back() and answer["message"]["content"].startswith("hello"), trouble


async def test_chaos_only_breaks_this_request(fake, team, ask):
    key = await team()
    call, _ = await ask(key, fail={"mistral"})
    assert call.model.provider != "mistral" and "mistral" not in [n for n, _ in fake.calls]
    assert not (await health.refresh()).get("mistral/ministral-3b-latest")  # the shared breaker does not count it


async def test_waits_a_moment_when_every_other_model_has_failed(fake, team, ask):
    key = await team()
    for model in MODELS.values():
        if model.provider == "groq":
            await health.busy(model.id, 4 if model.name.endswith("20b") else 9, "busy")  # the slack is for a far away database
    call, answer = await ask(key, fail={"mistral", "gemini"})
    assert call.model.id == "groq/gpt-oss-20b" and 0 < call.attempts[-1]["waited_ms"] < 4300 and answer["message"]["content"] == "hello from groq"


async def test_all_down_is_a_clear_503(fake, team, ask):
    fake.does = dict.fromkeys(("gemini", "groq", "mistral"), 500)
    with pytest.raises(Refused) as caught:
        await ask(await team())
    assert caught.value.status == 503


async def test_breaker_opens_tests_once_and_closes(fake):
    model = "groq/gpt-oss-20b"
    for _ in range(3):
        await health.bad(model, "500")
    first = (await health.refresh())[model]
    assert health.state(model) == "open"
    for _ in range(5):  # late failures of calls that were already on their way
        await health.bad(model, "500")
    assert (await health.refresh())[model]["open_until"] == first["open_until"] and health._view[model]["trips"] == 1
    await db.run("update health set open_until = now() - interval '1 second' where model = $1", model)
    await health.refresh()
    assert health.state(model) == "trying" and [await health.may_try(model) for _ in range(3)] == [True, False, False]
    await health.good(model, 100)
    assert health.state(model) == "closed"


async def test_a_stream_that_breaks_halfway_says_so_and_is_still_billed(fake, team):
    fake.does = dict.fromkeys(("gemini", "groq", "mistral"), "cut")
    key = await team()
    call = Call(body={"messages": [{"role": "user", "content": "hi"}], "stream": True}, key=key)
    text = "".join([part async for part in gateway.sse(call, await gateway.prepare(call))])
    assert "provider_broke_off" in text and text.endswith("data: [DONE]\n\n")
    assert (await gateway.usage_of(key))["total_tokens"] > 0
    trace = await db.row("select status, attempts from traces where id = $1", call.id)
    assert trace["status"] == 502 and trace["attempts"][-1]["guessed"]


async def test_cache_is_per_team_and_can_expire(fake, team, ask):
    key, other = await team(), await team()
    question = "How do I cancel my order?"
    assert (await ask(key, question))[0].cache == "miss"
    again, answer = await ask(key, "What is the way to cancel an order?")
    assert (await ask(key, question))[0].cache == "hit" and answer["message"]["content"].startswith("hello")
    assert (await ask(other, question))[0].cache == "miss"
    await db.run("update cache_entries set expires_at = now()")
    assert (await ask(key, question))[0].cache == "miss"


async def test_personal_data_never_reaches_a_provider_or_the_store(fake, team, ask):
    call, _ = await ask(await team(), "I am at 9876543210 or a@b.in")
    stored = json.dumps(await db.row("select request, response, redacted from traces where id = $1", call.id))
    assert "9876543210" not in json.dumps(fake.calls) + stored and "a@b.in" not in json.dumps(fake.calls) + stored
    assert json.loads(stored)["redacted"] == {"EMAIL": 1, "PHONE": 1}


async def test_blocked_topics_named_or_meant(fake, team, ask):
    key = await team(blocked_topics=["politics"])
    fake.does = dict.fromkeys(("gemini", "groq", "mistral"), lambda body: '{"topic": 1}' if "vote" in str(body) else '{"topic": 0}')
    for text in ("a joke about politics", "who should I vote for?"):
        with pytest.raises(Refused) as caught:
            await ask(key, text)
        assert (caught.value.status, caught.value.code) == (400, "blocked_topic")
    await ask(key, "a joke about soup")


async def test_json_is_repaired_once(fake, team, ask):
    form = {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}}}
    fake.does = dict.fromkeys(("gemini", "groq", "mistral"), lambda body: '{"n": 5}' if "does not fit" in str(body["messages"][-1]) else '{"n": "five"}')
    key = await team()
    call, answer = await ask(key, "a number", response_format=form)
    assert answer["message"]["content"] == '{"n": 5}' and call.usage["total_tokens"] == 36  # both calls are billed
    fake.does = dict.fromkeys(("gemini", "groq", "mistral"), lambda body: "no")
    with pytest.raises(Refused) as caught:
        await ask(key, "another number", response_format=form)
    assert caught.value.code == "schema_failed"


async def test_prompts_are_filled_in_sent_and_promoted(fake, team, ask):
    await prompts.add_version("greet", "Greet {{name}}.")
    await prompts.add_version("greet", "Greet {{name}} warmly.")
    key = await team()
    for version, wanted in ((1, "Greet Asha."), (2, "Greet Asha warmly.")):
        await prompts.promote("greet", version)
        call, _ = await ask(key, prompt={"name": "greet", "variables": {"name": "Asha"}})
        assert fake.calls[-1][1]["messages"][0] == {"role": "system", "content": wanted} and call.prompt == f"greet v{version}"
    with pytest.raises(Refused):
        await ask(key, prompt={"name": "greet"})


async def test_ab_sessions_stay_on_one_side(fake, team):
    key = await team()
    name = (await gateway.usage_of(key))["team"]
    await db.run("insert into routes values ($1, 'r', 'best', '{}', $2, null)", name, {"name": "x", "a": "groq/gpt-oss-20b", "b": "gemini/gemini-3.5-flash-lite", "percent_a": 50})
    sides = {}
    for n in range(6):
        call = Call(body={"model": "r", "messages": [{"role": "user", "content": f"hi {n}"}]}, key=key, session=f"s{n % 3}")
        await gateway.answer(call)
        assert sides.setdefault(n % 3, call.variant) == call.variant and call.model.id == ("groq/gpt-oss-20b" if call.variant == "x:a" else "gemini/gemini-3.5-flash-lite")
