"""Fills a new database with teams, prompts, eval cases and orders, and prints the keys once:  python tools/seed.py

Everything here is made up. Running it again keeps what is there and only adds what is missing.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from tomato import agent, db, gateway, prompts  # noqa: E402

TEAMS = [  # id, name, policy, rpm, rupees a month, blocked topics
    ("support", "Customer Support", "fastest", 120, 500, ["politics", "medical advice"]),
    ("search", "Search", "fastest", 300, 300, []),
    ("menu", "Menu Writing", "best", 60, 400, []),
    ("refunds", "Refund Agent", "best", 120, 500, []),
    ("growth", "Growth", "cheapest", 60, 150, ["alcohol", "gambling"]),
    ("restaurants", "Restaurant Partners", "cheapest", 60, 200, []),
    ("load-test", "Load Test", "cheapest", 100000, None, []),
]
ROUTES = [  # team, route, policy, models, A/B test, shadow
    ("refunds", "refund-agent", "best", ["gemini/gemini-3.5-flash-lite", "mistral/mistral-small-latest", "groq/gpt-oss-120b", "groq/qwen3.8-27b", "gemini/gemini-3.1-flash-lite"], None, None),
    ("support", "ticket-triage", "cheapest", [], None, {"model": "gemini/gemini-3.5-flash-lite", "percent": 50}),
    ("menu", "dish-writer", "best", ["gemini/gemini-3.5-flash-lite", "gemini/gemini-3.1-flash-lite", "groq/gpt-oss-120b"], {"name": "dish-words", "a": "gemini/gemini-3.5-flash-lite", "b": "gemini/gemini-3.1-flash-lite", "percent_a": 50}, None),
]
TRIAGE_1 = """You sort customer messages for {{app}}, a food delivery app.
Answer with JSON: {"category": one of "late", "missing", "quality", "payment", "account", "other", "urgent": true or false}"""
TRIAGE_2 = """You sort customer messages for {{app}}, a food delivery app. Choose by what the customer needs now, not by the first word that fits.

category:
- late: the food has not arrived yet
- missing: the order arrived, but items are missing or wrong
- quality: the food arrived cold, spoiled, spilled or unsafe
- payment: charged twice, refund not received, coupon or price problem
- account: login, address, phone number or app settings
- other: everything else, also praise and questions

urgent is true only if someone's health is at risk, or the food has not arrived and more than 60 minutes have passed. Being angry is not urgent.

Answer with JSON only: {"category": "...", "urgent": true or false}"""
CASES = [
    ("My order was supposed to come at 8, it is 9:30 now and still nothing.", "late", True),
    ("Where is my food? The app says 10 more minutes.", "late", False),
    ("I got the biryani but the raita is not in the bag.", "missing", False),
    ("You sent chicken instead of paneer!!! I am furious!!!", "missing", False),
    ("The curry smells bad and my son is vomiting after eating it.", "quality", True),
    ("The pizza was stone cold when it came.", "quality", False),
    ("Money was taken twice for the same order.", "payment", False),
    ("It has been two weeks and the refund for my late order is still not in my bank.", "payment", False),
    ("I moved house, how do I put in the new address?", "account", False),
    ("OTP nahi aa raha, login nahi ho raha", "account", False),
    ("Your rider was so kind in the rain, please thank him.", "other", False),
    ("Khana do ghante se nahi aaya, bacche bhooke hain", "late", True),
]
FRESH_CASES = [  # written after version 2 was finished, answers fixed before the first run: a fairer test than the messages it was written on
    ("Ordered at 1 pm, it is 2:45 and the rider has not moved on the map.", "late", True),
    ("It has been 20 minutes, is my dosa on the way?", "late", False),
    ("There was a piece of glass in my daal.", "quality", True),
    ("The box had leaked and the gravy was all over the bag.", "quality", False),
    ("We all have stomach cramps since we ate the fish curry last night.", "quality", True),
    ("I paid for two lassis and only one came.", "missing", False),
    ("Mujhe paneer roll chahiye tha, aapne egg roll bhej diya", "missing", False),
    ("The app took 340 rupees but the bill says 290.", "payment", False),
    ("Coupon laga nahi, poora paisa kat gaya", "payment", False),
    ("I have a new phone number, now I can't sign in.", "account", False),
    ("How do I stop the app from sending me so many notifications?", "account", False),
    ("Do you deliver in Nashik?", "other", False),
]
DISH = "Write one menu line of at most {{words}} words for this dish: {{dish}}. Say what it tastes like. No prices, no claims about health."

async def main() -> None:
    await db.create_tables()
    for team, name, policy, rpm, rupees, topics in TEAMS:
        await db.run("insert into teams (id, name, policy, rpm, budget_inr, blocked_topics) values ($1, $2, $3, $4, $5, $6) on conflict do nothing", team, name, policy, rpm, rupees, topics)
        if not await db.value("select 1 from api_keys where team_id = $1", team):
            print(f"{team.upper().replace('-', '_')}_KEY={await gateway.new_key(team, 'first key')}")
    for route in ROUTES:
        await db.run("insert into routes (team_id, name, policy, models, experiment, shadow) values ($1, $2, $3, $4, $5, $6) on conflict do nothing", *route)
    if not await db.value("select 1 from prompts where name = 'ticket-triage'"):
        await prompts.add_version("ticket-triage", TRIAGE_1, "First try")
        await prompts.add_version("ticket-triage", TRIAGE_2, "Says what each category means and when something is urgent")
        await prompts.add_version("dish-writer", DISH, "First try")
        await db.run("update prompts set about = 'Sorts customer messages for the support team' where name = 'ticket-triage'")
        await db.run("update prompts set about = 'Writes one line for a menu' where name = 'dish-writer'")
        await db.run("insert into eval_sets values ('support-messages', 'ticket-triage', '12 made-up customer messages, in English and Hinglish')")
        for message, category, urgent in CASES:
            await db.run("insert into eval_cases (set_name, variables, checks) values ('support-messages', $1, $2)", {"app": "Tomato", "message": message}, {"json": {"category": category, "urgent": urgent}})
    if not await db.value("select 1 from eval_sets where name = 'support-messages-fresh'"):
        await db.run("insert into eval_sets values ('support-messages-fresh', 'ticket-triage', '12 more, written after version 2 was finished')")
        for message, category, urgent in FRESH_CASES:
            await db.run("insert into eval_cases (set_name, variables, checks) values ('support-messages-fresh', $1, $2)", {"app": "Tomato", "message": message}, {"json": {"category": category, "urgent": urgent}})
    await agent.lay_out_orders()
    print("seeded:", await db.row("select (select count(*) from teams) as teams, (select count(*) from orders) as orders, (select count(*) from eval_cases) as cases"))
    await db.close()

asyncio.run(main())
