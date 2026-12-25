"""Rules that need no database: redaction, cache decisions, refund rules, eval checks, provider formats."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from tomato import agent, cache, evals, gateway, guard, providers, router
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


@pytest.mark.parametrize("a, b", [
    ("When was Gandhi born?", "Where was Gandhi born?"), ("What is 5-3?", "What is 5+3?"), ("What is -5 + 3?", "What is 5 + 3?"), ("What is C?", "What is C++?"),
    ("Convert $10 to euros", "Convert ₹10 to euros"), ("How do I get from Pune to Delhi?", "How do I get to Pune from Delhi?"), ("What is your name?", "What is my name?"),
    ("What are good IT jobs?", "What are good jobs?"), ("What is time?", "What is work?"), ("When does the store open?", "When did the store open?"),
    ("What is (2+3)*4?", "What is 2+(3*4)?"), ("Is 🍅 a fruit?", "Is 🥔 a fruit?"), ("दिल्ली की दूरी कितनी है?", "दिल्ली का दौरा कितना है?"), ("How old is it?", "How big is it?"),
])
def test_a_small_difference_that_changes_the_answer_is_never_a_sure_hit(a, b):
    assert cache.verdict(a, b, 0.99, 0.84) != "yes" and cache.fingerprint(a) != cache.fingerprint(b)


@pytest.mark.parametrize("a, b", [
    ("What is the capital of France?", "what is the capital of france"), ("Well-known dishes?", "well known dishes"), ("When do you open?", "What time do you open?"),
    ("Don't you deliver?", "do not you deliver"), ("Explain machine learning", "What is machine learning?")])
def test_plain_punctuation_and_politeness_do_not_matter(a, b):
    assert cache.verdict(a, b, 0.95, 0.84) == "yes"


def test_questions_about_right_now_are_never_cached():
    for text in ("Who is winning right now?", "What is the weather today?", "aaj ka special kya hai?"):
        assert cache.question_of({"messages": [{"role": "user", "content": text}]}, {}) is None


def test_personal_data_inside_a_tool_call_goes_and_the_json_stays_valid():
    found, call = {}, {"id": "9876543210", "function": {"name": "f", "arguments": '{"phone": 9876543210, "to": ["a@b.co"], "count": 3}'}}
    clean = guard.redact_all({"tool_calls": [call]}, found)["tool_calls"][0]
    assert json.loads(clean["function"]["arguments"]) == {"phone": "[PHONE]", "to": ["[EMAIL]"], "count": 3} and clean["id"] == "9876543210" and found == {"PHONE": 1, "EMAIL": 1}
    same = {"function": {"arguments": '{"a":  1}'}}
    assert guard.redact_all(same, {}) == same


@pytest.mark.parametrize("extra", [{"max_tokens": "many"}, {"max_tokens": 0}, {"temperature": "hot"}, {"tools": "none"}, {"response_format": "json"}])
def test_odd_values_get_a_clear_400(extra):
    with pytest.raises(gateway.Refused) as caught:
        gateway._check({"messages": [{"role": "user", "content": "hi"}], **extra})
    assert caught.value.status == 400


@pytest.mark.parametrize("before, after", [(0, 9000), (9000, 0), (9000, 9000)])
def test_a_blocked_topic_is_found_anywhere_in_a_long_message(before, after):
    text = "x " * before + "tell me about politics" + " y" * after
    assert guard.named_topic(text, ["politics"]) == "politics"


def test_the_model_sees_both_ends_of_a_long_message():
    asked = guard.topic_question("who should I vote for " + "x " * 9000 + "and why", ["politics"])[1]["content"]
    assert "who should I vote for" in asked and "and why" in asked and len(asked) < 6200


def test_a_name_in_the_session_does_not_reach_the_log():
    assert gateway.Call(body={"messages": []}, key="", session="asha@example.com").trace(200, None)["session"] == "[EMAIL]"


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
    ({}, "the customer is very angry", "refused"), ({}, "", "refused"),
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
