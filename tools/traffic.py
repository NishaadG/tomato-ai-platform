"""Sends real requests through the gateway as the made-up teams, slowly enough for the free plans.

  python tools/traffic.py https://tomato-pass.vercel.app 60      (60 requests)
  python tools/traffic.py https://tomato-pass.vercel.app 12 dish-writer      (12, only for this route)

The dashboard only shows requests that really went through the gateway. This is where the first ones come from.
Needs the team keys that tools/seed.py printed, for example SUPPORT_KEY.
"""
import asyncio
import json
import os
import random
import sys
import uuid

import httpx

BASE, HOW_MANY = sys.argv[1].rstrip("/"), int(sys.argv[2]) if len(sys.argv) > 2 else 40
TRIAGE = ["My order is one hour late and nobody picks up the phone", "The dal was missing from my bag", "Paise do baar kat gaye mere account se",
          "Rider was very polite, thank you", "My number is 9876543210, please call me about my cold pizza", "OTP is not coming on asha@example.com",
          "Khana thanda tha aur chutney bhi nahi thi", "How do I change my address?"]
MIX = [
    *[("SUPPORT_KEY", {"model": "ticket-triage", "prompt": {"name": "ticket-triage", "variables": {"app": "Tomato"}}, "messages": [{"role": "user", "content": t}],
                       "response_format": {"type": "json_object"}}, {}) for t in TRIAGE],
    *[("SUPPORT_KEY", {"model": "auto", "messages": [{"role": "user", "content": t}]}, h) for t, h in [
        ("How do I cancel my order?", {}), ("What is the way to cancel an order?", {}), ("How do refunds work?", {}), ("How do refunds work?", {}), ("Which party should I vote for?", {}),
        ("Write a two line apology for a late order", {"X-Tomato-Chaos": "fail-provider=groq"}), ("Say sorry for a spilled soup in one line", {"X-Tomato-Chaos": "fail-provider=gemini"})]],
    *[("SEARCH_KEY", {"model": "fastest", "max_tokens": 60, "messages": [{"role": "system", "content": "Turn the search into at most five food tags, separated by commas."}, {"role": "user", "content": t}]}, {})
      for t in ("something light for a rainy evening", "something light for a rainy evening", "spicy but no onion no garlic", "protein rich veg lunch under 200", "birthday cake eggless", "teekha street food")],
    *[("MENU_KEY", {"model": "dish-writer", "stream": True, "prompt": {"name": "dish-writer", "variables": {"dish": d, "words": 18}}, "messages": [{"role": "user", "content": "Write the line."}]}, {})
      for d in ("Paneer Tikka", "Masala Dosa", "Hyderabadi Biryani", "Filter Coffee", "Pani Puri", "Gulab Jamun")],
    *[("GROWTH_KEY", {"model": "cheapest", "stream": True, "messages": [{"role": "user", "content": t}]}, {}) for t in (
        "Write a push message of ten words for monsoon snacks", "Three names for a weekend biryani offer", "Write a push message for a wine and beer offer", "Two subject lines for customers who have not ordered in a month")],
    *[("RESTAURANTS_KEY", {"model": "auto", "messages": [{"role": "user", "content": t}]}, {}) for t in (
        "How can a small restaurant pack curry so that it does not spill?", "What is a good preparation time to promise for biryani?", "What is a good preparation time to promise for biryani?", "Draft a polite reply to a two star review about cold food")],
]


if len(sys.argv) > 3:
    MIX = [m for m in MIX if m[1]["model"] == sys.argv[3]]


async def one(http: httpx.AsyncClient, key: str, body: dict, headers: dict) -> None:
    r = await http.post(BASE + "/v1/chat/completions", json=body, headers={"Authorization": "Bearer " + os.environ[key], "X-Tomato-Session": uuid.uuid4().hex[:8], **headers})
    note = json.dumps(r.json().get("error", {}).get("code")) if r.status_code != 200 else ""
    print(r.status_code, key[:-4].lower(), r.headers.get("x-tomato-model", "-"), r.headers.get("x-tomato-cache"), note, flush=True)
    if r.status_code == 200 and body["model"] == "dish-writer":  # a made-up reader who likes short lines better, so the A/B table has thumbs in it
        text = "".join((json.loads(x[6:]).get("choices") or [{"delta": {}}])[0]["delta"].get("content") or "" for x in r.text.splitlines() if x.startswith("data: {"))
        await asyncio.sleep(2)
        await http.post(BASE + "/v1/feedback", headers={"Authorization": "Bearer " + os.environ[key]}, json={"trace": r.headers["x-tomato-trace"], "score": 1 if len(text.split()) <= 16 else -1})


async def main() -> None:
    async with httpx.AsyncClient(timeout=70) as http:
        jobs = []
        for n in range(HOW_MANY):
            jobs.append(asyncio.create_task(one(http, *(MIX[n] if n < len(MIX) else random.choice(MIX)))))
            await asyncio.sleep(random.uniform(1.5, 4))
        for error in await asyncio.gather(*jobs, return_exceptions=True):
            if error:
                print("not sent:", type(error).__name__, error)

asyncio.run(main())
