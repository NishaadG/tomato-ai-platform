# Tomato AI Platform

One gateway for every AI call of a food company with 40 product teams. Teams use it like OpenAI. It picks a model, keeps each team inside its limits, takes personal data out, reuses answers it can trust, and carries on when a provider goes down.

**Live:** https://tomato-pass.vercel.app

| Test login | Password | Can |
|---|---|---|
| `viewer` | `just-looking-26` | see everything, try the gateway and the refund agent |
| `admin` | `taste-the-tomato-26` | also change teams, keys, routes, prompts and models |

![The overview page](docs/overview.png)

## Try it in one minute

```bash
URL=https://tomato-pass.vercel.app
KEY=$(curl -s -X POST $URL/api/eval/team -H 'Content-Type: application/json' -d '{"rpm": 20, "blocked_topics": ["politics"]}' | python -c 'import sys, json; print(json.load(sys.stdin)["api_key"])')

# an answer, with what the gateway did in the headers
curl -i $URL/v1/chat/completions -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Name three spices."}]}'

# the same with a provider broken on purpose: another one answers
curl -i $URL/v1/chat/completions -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -H 'X-Tomato-Chaos: fail-provider=groq' \
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Name three spices."}]}'
```

Or open **Try the gateway** in the app and pick a provider to break.

### Addresses

| Address | What it does |
|---|---|
| `POST /v1/chat/completions` | OpenAI format, with `stream` and `tools`. `model` is a model, a route, `cheapest`, `fastest`, `best`, or anything else for the team's own policy |
| `GET /v1/models`, `/v1/usage`, `/v1/traces`, `/v1/traces/{id}` | for a team, with its key |
| `POST /v1/feedback` | `{"trace": "tr_...", "score": 1}` or `-1`, counted in A/B tests |
| `POST /mcp` | MCP server over the platform, with a team's key |
| `POST /api/eval/team`, `GET /api/eval/providers` | for automatic checks, open when `EVAL_API=on` |

Extra headers: `X-Tomato-Chaos: fail-provider=<name>`, `X-Tomato-Cache: off`, `X-Tomato-Session: <id>`. A saved prompt is used with `"prompt": {"name": "ticket-triage", "variables": {"app": "Tomato"}}` in the body.
Every answer has `X-Tomato-Trace`, `-Provider`, `-Model`, `-Cache`, `-Fallback` and `-Overhead-Ms`, and `-Redacted` when personal data was taken out.

## What works

Everything below works on the live link. `tools/live_check.py` tests it from the outside.

| | Feature | Status |
|---|---|---|
| M1 | Streaming and tool calls over Gemini (3 models) and Groq (3 models), a key per team | works. A third adapter, Mistral, is written and unit tested, but switched off on the live link until its account is active |
| M2 | Policy per route, fallback on 429, 5xx and timeouts, retries with backoff, circuit breaker | works |
| M3 | Token and rupee budgets per team, requests per minute per key, clear 429s | works. Usage is the provider's own count |
| M4 | Semantic cache per team, threshold and time to live per team, hit rate | works |
| M5 | Phone, email, Aadhaar and PAN out before the provider and the logs, blocked topics, JSON schema with one repair | works |
| M6 | Versioned prompts with variables, eval sets, versions against models, promote without a deploy | works |
| M7 | A trace per request, dashboard with p50, p95, error rate and spend by team | works |
| M8 | Refund agent with tools, only through the gateway | works |
| G1 | Admin pages | works |
| G2 | 50 streams at once, under 50 ms added at p95 | works, 21 ms, see below |
| G3 | Shadow traffic with a report | works |
| Bonus | MCP server, A/B routing with live numbers, personal data in Hindi and Hinglish | works |

**What it does not do:** it does not find names or street addresses in text, only the four kinds above and numbers said as words. A stream that breaks off halfway cannot be moved to another provider, the caller gets a clear error. Answers that must fit a JSON schema are checked first, so they do not arrive word by word.

![One request, with every attempt behind it](docs/trace.png)

## Measured

**Load** (`python tools/load.py https://tomato-pass.vercel.app 50 20`, 25 Dec 2026): 50 streams at once, 645 answers in 21 seconds, none failed. We ran it twice on the final version, this is the slower run.

| Added by the gateway, before the first word | p50 | p95 | p99 |
|---|---|---|---|
| Total | 12.0 ms | **20.6 ms** | 28.1 ms |
| of that: key, limits and budget | 2.7 ms | 6.5 ms | 10.7 ms |
| of that: cache search | 8.5 ms | 15.7 ms | 21.0 ms |

The test talks to a mock provider that runs as its own function (`api/mock.py`), so no real model's speed is in these numbers. Time spent waiting for the provider and for the embedding is left out. On real traffic the embedding adds a few hundred milliseconds when a question is not in the cache word for word.

The dashboard shows more for the real requests, about 40 ms at p95. There are only a few hundred of them, and nearly all the slow ones came in bursts, often after a quiet time, when the app probably has to open new database connections first. The load test warms up before it measures.

**Cache** (`python tools/tune_cache.py --ask`, and again with `--fresh`): pairs of questions that mean the same, and pairs that only look alike, such as "When is the match?" and "Where is the match?".

| | Rewordings found | Wrong answers | Fresh pairs: found | Fresh pairs: wrong |
|---|---|---|---|---|
| Likeness of 0.84 alone | 26 of 26 | 48 of 57 | 10 of 10 | 17 of 20 |
| Likeness of 0.95 alone | 16 of 26 | 7 of 57 | 8 of 10 | 4 of 20 |
| Our checks | 25 of 26 | **0 of 57** | 9 of 10 | **0 of 20** |

We chose the rules while looking at the first 83 pairs. The 30 fresh ones were written after the rules were finished and run once, so they are the fairer test. The small model that settles unclear pairs does not always say the same, so a rewording more or less may be found.

**Prompt eval** (made-up customer messages, in the app under Prompts and evals):

| Prompt | Model | First 12 messages | 12 fresh messages | Per 1,000 calls |
|---|---|---|---|---|
| `ticket-triage` v1 | gemini-3.5-flash-lite | 10 | 11 | ₹5.29 |
| `ticket-triage` v1 | gemini-3.1-flash-lite | 8 | 12 | ₹2.90 |
| `ticket-triage` v2 | gemini-3.5-flash-lite | 12 | 12 | ₹7.83 |
| `ticket-triage` v2 | gemini-3.1-flash-lite | 12 | 12 | ₹5.48 |

Version 2 was written after seeing where version 1 went wrong on the first 12, so that column flatters it. The fresh messages were written later, with the answers committed before the first run. Version 2 still gets all of them, but version 1 misses only one and costs about half to two thirds as much. So version 2 is the safer choice for unclear messages, not a clear win, and 12 messages are too few to say more.

**About the dashboard:** the teams, customers and orders are made up. The requests are not: each one went through this gateway to a real model, most of them sent by `tools/traffic.py`. Spend is what they would cost at list price, we use free plans. The likes in the A/B table come from that script too: it plays a reader who prefers short lines. Free plans also mean about 15 calls a minute for a Gemini model, and 10 a minute and 100 a day for a Groq model. When all models rest, the gateway waits up to 25 seconds for one before it gives up.

## Run it yourself

You need Python 3.12 or newer and a Postgres with pgvector (Neon's free plan works).

```bash
pip install -r requirements-dev.txt
cp .env.example .env.local          # fill in two provider keys and the database
set -a; . ./.env.local; set +a
python tools/seed.py                # makes the tables and demo data, prints each team's key once
export AGENT_KEY=<the REFUNDS_KEY it printed>
python -m uvicorn tomato.app:app --port 8000
```

Then open http://127.0.0.1:8000. On Vercel (`vercel deploy`) the pages in `public/` are served by the CDN instead.

```bash
python -m pytest                                    # the gateway tests need the database, in a schema of their own
python tools/live_check.py http://127.0.0.1:8000    # the same checks we run against the live link
```

## Where things are

`tomato/gateway.py` is the hot path, read it first. `router.py` and `health.py` choose models and hold the breaker, `providers.py` hides the differences between providers, `guard.py` and `cache.py` do what they say, `schema.sql` has the tables and the one function that checks key, limits and budget. The control plane is `admin.py`, `prompts.py`, `evals.py`, `agent.py` and `mcp.py`. How it fits together is in [ARCHITECTURE.md](ARCHITECTURE.md).

## AI usage log

This project was built with an AI coding assistant, Claude Code, in one day. It wrote the design, the code, the tests and these documents. I chose the challenge, set the rules (free plans only, real numbers only, no invented features), created the provider accounts and keys, and decided what to build and publish.

What the checks caught in the AI's work, all fixed and in the commit history:

- Saved prompts were logged but never sent to the model. The request succeeded, only reading the answer showed it.
- Under load the circuit breaker counted late failures again and again, until the rest time overflowed.
- The similarity search read the question's vector once per stored row. It added 1.1 seconds at p95. One read instead brought the total down to 17 ms, and stricter cache rules later made it 21.
- The first tests ran in the live database, because the host ignored a connection setting. The tests now check where they are before they start.
- The cache's first version trusted likeness. Measuring it showed 28 wrong answers in 33. The rules that followed had none, until 24 harder pairs found 16 more: they ignored "when" and "where", the signs in 5-3 and 5+3, and Hindi vowel signs.

AI is also part of the product: models answer requests, settle unclear cache matches and judge blocked topics. They never decide about money, limits or refunds, that is plain code.
