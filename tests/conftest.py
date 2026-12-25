"""The gateway tests use a real Postgres in a schema of their own, and pretend providers. No model is called."""
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

ENV = Path(__file__).parents[1] / ".env.local"
if ENV.exists():
    for line in ENV.read_text(encoding="utf8").splitlines():
        if re.match(r"DATABASE_URL\w*=", line):
            name, _, value = line.partition("=")
            os.environ.setdefault(name, value.strip().strip('"'))
os.environ |= {"GEMINI_API_KEY": "x", "GROQ_API_KEY": "x", "MISTRAL_API_KEY": "x", "PROVIDERS_OFF": "", "EVAL_API": "on", "DB_SCHEMA": "test_" + secrets.token_hex(4)}

import asyncpg  # noqa: E402
import httpx  # noqa: E402
import pytest  # noqa: E402

from tomato import db, gateway, health, providers  # noqa: E402


def words_as_vector(text: str) -> list[float]:
    """Texts with the same words point the same way. Enough meaning for a test."""
    vector = [0.001] * 768
    for word in re.findall(r"\w+", text.lower()):
        vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % 768] += 1
    return vector


class Providers:
    """What each provider should do: "ok", an error status, "slow", "cut" (breaks off halfway), or a function of the request body."""

    def __init__(self):
        self.does, self.calls = {}, []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        name = next(n for n, host in (("gemini", "google"), ("mistral", "mistral"), ("groq", "groq")) if host in request.url.host)
        body = json.loads(request.content)
        if request.url.path.endswith("embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": words_as_vector(body["input"])}]})
        self.calls.append((name, body))
        does = self.does.get(name, "ok")
        if isinstance(does, int):
            return httpx.Response(does, text="try again in 7s" if does == 429 else "broken")
        if does == "slow":
            raise httpx.ReadTimeout("slow")
        said = does(body) if callable(does) else f"hello from {name}"
        delta = said if isinstance(said, dict) else {"content": said}
        lines = [{"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}]
        if does != "cut":
            lines += [{"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 18}}]
        return httpx.Response(200, text="".join(f"data: {json.dumps(x)}\n\n" for x in lines) + "data: [DONE]\n\n")


@pytest.fixture(scope="session", autouse=True)
async def tables():
    conn = await asyncpg.connect(os.environ["DATABASE_URL_UNPOOLED"])
    await conn.execute(f"create schema {os.environ['DB_SCHEMA']}")
    if await db.value("select current_schema()") != os.environ["DB_SCHEMA"]:
        pytest.exit("The tests are not in their own schema. Stopped, so that they cannot touch real data.", 1)
    await db.create_tables()
    yield
    await db.close()
    await conn.execute(f"drop schema {os.environ['DB_SCHEMA']} cascade")
    await conn.close()


@pytest.fixture
async def fake():
    fake = Providers()
    providers.use(httpx.AsyncClient(transport=httpx.MockTransport(fake)))
    await db.run("delete from health")
    health.forget()
    yield fake


@pytest.fixture
def team():
    async def make(**settings) -> str:
        name = "t" + secrets.token_hex(4)
        columns = {"id": name, "name": name, **settings}
        await db.run(f"insert into teams ({', '.join(columns)}) values ({', '.join(f'${n}' for n in range(1, len(columns) + 1))})", *columns.values())
        return await gateway.new_key(name, "test")
    return make


@pytest.fixture
def ask():
    async def send(key: str, text: str = "hi", fail: set | None = None, **body) -> tuple[gateway.Call, dict]:
        call = gateway.Call(body={"messages": [{"role": "user", "content": text}], **body}, key=key, fail=fail or set())
        return call, await gateway.answer(call)
    return send
