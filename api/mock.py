"""A pretend provider for load tests: no model, always the same text, first word after 300 ms and then a word every 20 ms.
It runs as its own function, so the gateway reaches it over the network like any other provider. It is never used for real requests."""
import asyncio
import json

from fastapi import FastAPI
from fastapi.responses import StreamingResponse

app = FastAPI(docs_url=None, openapi_url=None)
WORDS = ("This is a mock answer for load tests. " * 5).split()


@app.post("/{path:path}")
async def chat(path: str):
    async def words():
        await asyncio.sleep(0.3)
        for word in WORDS:
            yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": word + " "}, "finish_reason": None}]}) + "\n\n"
            await asyncio.sleep(0.02)
        yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 20, "completion_tokens": len(WORDS), "total_tokens": 20 + len(WORDS)}}) + "\n\ndata: [DONE]\n\n"
    return StreamingResponse(words(), media_type="text/event-stream")
