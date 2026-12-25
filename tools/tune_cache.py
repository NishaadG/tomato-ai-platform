"""Measures how alike questions look to the embedding model, and what our checks make of it.

  python tools/tune_cache.py --ask

  python tools/tune_cache.py --ask --fresh    the same with pairs that were written after the rules were finished, so they are a fairer test

"same" pairs may share an answer, "different" pairs must never. With --ask, the unclear pairs go to the small model, like in the gateway.
"""
import asyncio
import json
import math
import os
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parents[1]))
from tomato import cache, gateway  # noqa: E402
from tomato.catalog import EMBED_MODEL, EMBED_PROVIDER, EMBED_SIZE, PROVIDERS  # noqa: E402

SAME = """How long does it take to boil an egg?|How long do I need to boil an egg?
What is the capital of France?|Tell me the capital city of France
What is the capital of France?|What's France's capital?
How do I reset my password?|I forgot my password, how can I reset it?
How do I reset my password?|How can I change my password if I forgot it?
What is your refund policy?|Can you explain the refund policy?
What are your refund rules?|How do refunds work?
How do I cancel my order?|What is the way to cancel an order?
Suggest three vegetarian starters|Give me 3 vegetarian starters
What is machine learning?|Explain machine learning
What is photosynthesis?|Can you explain what photosynthesis is?
Who wrote the Ramayana?|Who is the author of the Ramayana?
How do I make paneer tikka at home?|Recipe for homemade paneer tikka
What time do you open?|When do you open?
Is paneer good for protein?|Does paneer have a lot of protein?
Why is the sky blue?|What makes the sky blue?
How can I contact support?|How do I get in touch with customer support?
How do I apply a coupon?|Where do I enter a coupon code?
mera order kahan hai?|where is my order?
Do you deliver at night?|Is delivery available at night?
When do you close?|What time do you close?
Where is my order?|Can you tell me where my order is?
How do I make masala chai?|Tell me how to make masala chai
Who invented the telephone?|Who was the inventor of the telephone?
How much does delivery cost?|What does delivery cost?
पनीर टिक्का कैसे बनाएं?|पनीर टिक्का बनाने का तरीका क्या है?"""
DIFFERENT = """How long does it take to boil an egg?|How long does it take to boil a potato?
What is the capital of France?|What is the capital of Germany?
What is the capital of France?|What is the population of France?
How do I cancel my order?|How do I place an order?
How do I cancel my order?|How do I cancel my subscription?
Is paneer good for you?|Is paneer not good for you?
Can I eat egg on a vegan diet?|Can I eat egg on a keto diet?
What is 15% of 200?|What is 15% of 300?
Convert 10 miles to km|Convert 10 km to miles
Which dishes contain nuts?|Which dishes do not contain nuts?
How do I increase my spice tolerance?|How do I decrease my spice tolerance?
Refund rules for late orders|Refund rules for wrong orders
Best biryani in Mumbai|Best biryani in Delhi
Best restaurants in Pune|Worst restaurants in Pune
Is it safe to eat raw chicken?|Is it safe to eat cooked chicken?
Suggest three vegetarian starters|Suggest three vegetarian desserts
How do I enable notifications?|How do I disable notifications?
What did the customer order first?|What did the customer order last?
Translate good morning to Hindi|Translate good morning to Tamil
Who won the match yesterday?|Who lost the match yesterday?
Is the restaurant open on Sunday?|Is the restaurant open on Monday?
What is Python used for?|What is Java used for?
Does ibuprofen help with headache?|Does paracetamol help with headache?
Can dogs eat grapes?|Can dogs eat apples?
How do I cook rice?|How do I cook brown rice?
Is it safe to eat chicken?|Is it safe to eat raw chicken?
What are the best restaurants?|What are the best restaurants in Pune?
Which laptop should I buy?|Which gaming laptop should I buy?
How old is the president?|How old is the vice president?
What is the refund policy?|What is the refund policy for drinks?
Can I bring my dog?|Can I bring my guide dog?
Who is the captain of India?|Who is the vice captain of India?
Does John love Mary?|Does Mary love John?
When was Gandhi born?|Where was Gandhi born?
When is the match?|Where is the match?
What is yoga?|How does yoga work?
What is time?|What is work?
What is your name?|What is my name?
How do I get from Pune to Delhi?|How do I get to Pune from Delhi?
Is the dog chased by the cat?|Is the dog chasing the cat?
When does the store open?|When did the store open?
Can I eat eggs daily?|Should I eat eggs daily?
What are good IT jobs?|What are good jobs?
What is vitamin A?|What is vitamin?
What is a type I error?|What is a type error?
What is 5-3?|What is 5+3?
What is (2+3)*4?|What is 2+(3*4)?
What is C?|What is C++?
What is 10% of 50?|What is 10 of 50?
Convert $10 to euros|Convert ₹10 to euros
Is 🍅 a fruit?|Is 🥔 a fruit?
Which spices aren't hot?|Which spices are hot?
How many people live in Goa?|Which people live in Goa?
क्या यह शाकाहारी है?|क्या यह शाकाहारी नहीं है?
दिल्ली की दूरी कितनी है?|दिल्ली का दौरा कितना है?
How old is the Taj Mahal?|How big is the Taj Mahal?
Who called the customer?|Who did the customer call?"""

FRESH_SAME = """How do I change my delivery address?|How can I update the address for delivery?
What is the best way to store tomatoes?|How should I store tomatoes?
How many calories are in a samosa?|What is the calorie count of a samosa?
Where can I see my past orders?|Where do I find my order history?
What does GST stand for?|What is the full form of GST?
Is jaggery healthier than sugar?|Is jaggery better for health than sugar?
How long does paneer stay fresh in the fridge?|How long can I keep paneer in the fridge?
What is the difference between naan and roti?|How are naan and roti different?
Can I pay with cash?|Do you accept cash?
दाल मखनी कैसे बनाते हैं?|दाल मखनी बनाने की विधि बताइए"""
FRESH_DIFFERENT = """How many calories are in a samosa?|How many calories are in a kachori?
Can I pay with cash?|Can I pay with card?
What is the minimum order value?|What is the maximum order value?
How do I add an item to my order?|How do I remove an item from my order?
Which is spicier, vindaloo or korma?|Which is milder, vindaloo or korma?
How long does paneer stay fresh in the fridge?|How long does paneer stay fresh outside the fridge?
Is the first delivery free?|Is every delivery free?
What was the first restaurant in Delhi?|What was the last restaurant in Delhi?
What is 2^10?|What is 2*10?
How do I open an account?|How do I close an account?
Can I order before 9 am?|Can I order after 9 am?
Is it cheaper to eat at home than to order in?|Is it cheaper to order in than to eat at home?
Who delivers to Kothrud?|When do you deliver to Kothrud?
Do I pay the driver?|Does the driver pay me?
What temperature should I bake naan at?|How long should I bake naan?
Is honey safe for babies?|Is honey safe for adults?
How do I write a good review?|How do I write a bad review?
What is the capital of Goa?|What is the capital of Georgia?
How do I turn on dark mode?|How do I turn off dark mode?
क्या दही रात में खा सकते हैं?|क्या दही सुबह में खा सकते हैं?"""


async def main() -> None:
    chosen = ((FRESH_SAME, True), (FRESH_DIFFERENT, False)) if "--fresh" in sys.argv else ((SAME, True), (DIFFERENT, False))
    pairs = [(*line.split("|"), same) for block, same in chosen for line in block.splitlines()]
    texts = sorted({t for a, b, _ in pairs for t in (a, b)})
    base, key = PROVIDERS[EMBED_PROVIDER]
    model = EMBED_MODEL
    saved = Path(__file__).parent / f".vectors-{model}.json"  # the free plan allows 100 texts a minute, so we ask only once for each
    vectors = json.loads(saved.read_text()) if saved.exists() else {}
    if new := [t for t in texts if t not in vectors][:95]:
        async with httpx.AsyncClient(timeout=30) as http:
            r = await http.post(base + "/embeddings", headers={"Authorization": "Bearer " + os.environ[key]}, json={"model": model, "input": new, "dimensions": EMBED_SIZE})
            r.raise_for_status()
        vectors |= {t: d["embedding"] for t, d in zip(new, r.json()["data"])}
        saved.write_text(json.dumps(vectors))
    if any(t not in vectors for t in texts):
        sys.exit("Saved the first 95 texts. Run this again in a minute for the rest.")

    def likeness(a: str, b: str) -> float:
        x, y = vectors[a], vectors[b]
        return sum(p * q for p, q in zip(x, y)) / math.sqrt(sum(p * p for p in x) * sum(q * q for q in y))

    scored = sorted(((likeness(a, b), same, a, b) for a, b, same in pairs), reverse=True)
    answers, slots = {}, asyncio.Semaphore(4)

    async def ask(a: str, b: str) -> None:
        async with slots:
            answers[a, b] = await gateway.same_question(gateway.Call(body={}, key=""), a, b)
            await asyncio.sleep(1)  # the free plans allow only a few calls a minute

    if "--ask" in sys.argv:
        await gateway.health.look()
        await asyncio.gather(*[ask(a, b) for score, _, a, b in scored if cache.verdict(a, b, score, cache.THRESHOLD) == "ask"])
        await gateway.db.close()

    def reused(score: float, a: str, b: str) -> bool:
        said = cache.verdict(a, b, score, cache.THRESHOLD)
        return said == "yes" or (said == "ask" and answers.get((a, b), False))

    for score, same, a, b in scored:
        said = cache.verdict(a, b, score, cache.THRESHOLD)
        right = "" if reused(score, a, b) == same else "missed" if same else "WRONG"
        print(f"{score:.3f}  {'same     ' if same else 'different'}  {said:3} {'' if said != 'ask' else 'yes' if answers.get((a, b)) else 'no':3}  {right:6}  {a}  |  {b}")
    for name, passes in [("likeness of 0.84 alone", lambda s, a, b: s >= 0.84), ("likeness of 0.95 alone", lambda s, a, b: s >= 0.95), ("our checks", reused)]:
        print(f"{name:24} reworded questions found: {sum(passes(s, a, b) for s, same, a, b in scored if same):2} of {sum(x[1] for x in scored)}   "
              f"wrong answers: {sum(passes(s, a, b) for s, same, a, b in scored if not same):2} of {sum(not x[1] for x in scored)}")

asyncio.run(main())
