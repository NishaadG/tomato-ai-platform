"""Keys, budgets and what is counted."""
import asyncio

import pytest

from tomato import db, gateway
from tomato.gateway import Refused


async def test_usage_is_exactly_what_the_provider_counted(fake, team, ask):
    key = await team()
    call, _ = await ask(key)
    used = await gateway.usage_of(key)
    assert (used["tokens_in"], used["tokens_out"], used["requests"]) == (10, 8, 1)  # 18 in total, thinking tokens included
    assert used["inr"] == pytest.approx(call.cost) and call.cost > 0


async def test_too_many_requests_at_the_same_moment(fake, team, ask):
    key = await team(rpm=3)
    results = await asyncio.gather(*[ask(key, f"question {n}") for n in range(8)], return_exceptions=True)
    refused = [r for r in results if isinstance(r, Refused)]
    assert len(refused) == 5 and all(r.status == 429 and r.code == "rate_limit_exceeded" and 1 <= r.wait <= 60 for r in refused)


async def test_the_window_moves_on(fake, team, ask):
    key = await team(rpm=1)
    await ask(key)
    with pytest.raises(Refused):
        await ask(key)
    await db.run("update api_keys set last_sec = last_sec - 60 where hash = $1", gateway.key_hash(key))
    await ask(key)


async def test_calls_at_once_cannot_slip_past_a_budget(fake, team, ask):
    key = await team(budget_tokens=700, rpm=1000)
    tickets = await asyncio.gather(*[db.value("select admit($1, $2, 300, 0.1)", gateway.key_hash(key), f"at-once-{n}") for n in range(12)])
    assert sum("refuse" not in t for t in tickets) == 3  # nothing is used yet, but 3 x 300 is put aside
    assert {t.get("refuse") for t in tickets} == {None, "tokens"}
    with pytest.raises(Refused) as caught:
        await ask(key)
    assert (caught.value.status, caught.value.code) == (429, "budget_exceeded")


async def test_a_finished_call_gives_back_what_it_did_not_use(fake, team, ask):
    key = await team(budget_tokens=320)
    for n in range(3):
        await ask(key, f"question {n}")
    assert (await gateway.usage_of(key))["total_tokens"] == 54


async def test_settling_twice_charges_once(fake, team, ask):
    key = await team()
    name = (await gateway.usage_of(key))["team"]
    await db.value("select admit($1, 'hold-1', 100, 0.1)", gateway.key_hash(key))
    for _ in range(2):
        await db.run("select settle('hold-1', $1, 10, 5, 0.5)", name)
    assert (await gateway.usage_of(key))["inr"] == 0.5


async def test_unknown_and_stopped_keys(fake, team, ask):
    key = await team()
    await db.run("update api_keys set revoked_at = now() where hash = $1", gateway.key_hash(key))
    for bad in (key, "nonsense"):
        with pytest.raises(Refused) as caught:
            await ask(bad)
        assert caught.value.status == 401
