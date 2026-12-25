"""Rules that need no database: redaction, cache decisions, refund rules, eval checks, provider formats."""
from datetime import datetime, timedelta, timezone

import pytest

from tomato import agent, cache, evals, guard, providers, router
from tomato.catalog import MODELS


@pytest.mark.parametrize("text, kinds", [
    ("call 9876543210", {"PHONE"}), ("call +91 98765 43210 now", {"PHONE"}), ("call 098765-43210", {"PHONE"}), ("919876543210", {"PHONE"}),
    ("mail asha.k+1@example.co.in", {"EMAIL"}), ("mail asha at example dot com", {"EMAIL"}), ("aadhaar 2345 6789 0123", {"AADHAAR"}), ("234567890123", {"AADHAAR"}),
    ("PAN abcde1234f", {"PAN"}), ("नंबर ९८७६५४३२१० है", {"PHONE"}), ("नौ आठ सात छह पांच चार तीन दो एक शून्य पर", {"PHONE"}),
    ("nau aath saat 6 5 4 double three do ek", {"PHONE"}), ("nine eight seven six five four three two one zero", {"PHONE"}),
])
def test_personal_data_is_taken_out(text, kinds):
    clean, found = guard.redact(text)
    assert set(found) == kinds and not any(c.isdigit() for c in clean.translate(guard.HINDI_DIGITS)) and "@" not in clean


@pytest.mark.parametrize("text", ["order T-1042 cost 450 rupees", "on 2026-12-25 at 10:30", "do char samose do", "2 pizzas, 3 colas and 1 cake", "version 1.2.3.4", "one two three go"])
def test_ordinary_numbers_stay(text):
    assert guard.redact(text) == (text, {})


@pytest.mark.parametrize("a, b, likeness, said", [
    ("How long to boil an egg?", "How long do I need to boil an egg?", 0.98, "yes"), ("What is the capital of France?", "What's France's capital?", 0.96, "yes"),
    ("What is 15% of 200?", "What is 15% of 300?", 0.99, "no"), ("Is it safe?", "Is it not safe?", 0.99, "no"), ("10 miles to km", "10 km to miles", 0.99, "no"),
    ("Who won the match?", "Who lost the match?", 0.95, "ask"), ("Who won the match?", "Who lost the match?", 0.86, "no"), ("Same words here", "Same words here", 0.5, "no"),
])
def test_when_a_cached_answer_may_be_used(a, b, likeness, said):
    assert cache.verdict(a, b, likeness, 0.84) == said


def test_some_requests_are_never_cached():
    ask = {"messages": [{"role": "user", "content": "hi"}], "model": "auto"}
    assert cache.question_of(ask, {}) and not cache.question_of(ask, {"PHONE": 1}) and not cache.question_of({**ask, "tools": [{}]}, {})
    assert cache.question_of(ask, {})[1] != cache.question_of({**ask, "model": "best"}, {})[1]


ORDER = {"id": "T-1", "status": "delivered", "total_inr": 300}
NOW = datetime(2026, 12, 25, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("change, reason, state", [
    ({}, "bad_quality", "paid"), ({"total_inr": 501}, "bad_quality", "needs_person"), ({}, "changed_mind", "refused"), ({}, "never_arrived", "needs_person"), ({}, "very_late", "refused"),
    ({"placed_at": NOW - timedelta(days=9), "delivered_at": NOW - timedelta(days=8)}, "bad_quality", "refused"), ({"status": "on_the_way"}, "never_arrived", "paid"),
    ({"status": "on_the_way", "placed_at": NOW - timedelta(minutes=20)}, "never_arrived", "refused"), ({"status": "cancelled"}, "bad_quality", "refused"),
])
def test_code_decides_refunds(change, reason, state):
    order = {**ORDER, "placed_at": NOW - timedelta(minutes=140), "delivered_at": NOW - timedelta(minutes=100), **change}
    assert agent.decide(order, reason, NOW)[0] == state


def test_eval_checks():
    want = {"json": {"category": "late", "urgent": True}}
    assert evals.check('```json\n{"category": "late", "urgent": true}\n```', want)[0]
    assert not evals.check('{"category": "late", "urgent": false}', want)[0] and not evals.check("late", want)[0]


def test_mistral_gets_short_ids_and_gemini_a_signature():
    call = {"id": "call_abcdef123456", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    body = {"messages": [{"role": "assistant", "tool_calls": [call]}, {"role": "tool", "tool_call_id": call["id"], "content": "ok"}]}
    a, b = providers.shape(MODELS["mistral/mistral-small-latest"], body)["messages"]
    assert len(a["tool_calls"][0]["id"]) == 9 and a["tool_calls"][0]["id"] == b["tool_call_id"]
    assert "extra_content" in providers.shape(MODELS["gemini/gemini-3.5-flash-lite"], body)["messages"][0]["tool_calls"][0]


def test_unknown_model_names_follow_the_teams_policy():
    assert router.plan("auto", "best", {})["policy"] == "best" and router.plan("gpt-9", "fastest", {})["policy"] == "fastest" and router.plan("cheapest", "best", {})["policy"] == "cheapest"
    assert router.plan("gpt-oss-20b", "best", {})["first"].provider == "groq"
