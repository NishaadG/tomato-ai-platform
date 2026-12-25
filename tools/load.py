"""Load test: many streams at once against the mock provider, so no real model is used and the gateway's own time is all that counts.

  python tools/load.py https://tomato-pass.vercel.app 50 25      (50 streams at once, for 25 seconds)

"Added by the gateway" is measured on the server: from the request coming in until the first word goes out, without the time spent
waiting for the provider. Needs LOAD_TEST_KEY from tools/seed.py.
"""
import asyncio
import json
import os
import statistics
import sys
import time

import httpx

BASE, AT_ONCE, SECONDS = sys.argv[1].rstrip("/"), int(sys.argv[2]), int(sys.argv[3])


def line(name: str, values: list[float], unit: str = "ms") -> None:
    cuts = statistics.quantiles(values, n=100, method="inclusive")
    print(f"{name:34} p50 {cuts[49]:7.1f}   p95 {cuts[94]:7.1f}   p99 {cuts[98]:7.1f} {unit}")


async def main() -> None:
    added, first, whole, wrong, laps = [], [], [], [], {}
    limits = httpx.Limits(max_connections=AT_ONCE + 5, max_keepalive_connections=AT_ONCE + 5)
    async with httpx.AsyncClient(timeout=40, limits=limits, headers={"Authorization": "Bearer " + os.environ["LOAD_TEST_KEY"]}) as http:
        async def lane(end: float, keep: bool) -> None:
            while time.perf_counter() < end:
                start, began, done = time.perf_counter(), None, False
                try:
                    async with http.stream("POST", BASE + "/v1/chat/completions", json={"model": "mock/mock-tomato", "stream": True, "messages": [{"role": "user", "content": f"Load test {time.time_ns()}"}]}) as r:
                        async for text in r.aiter_lines():
                            if began is None and '"content": "This' in text:
                                began = time.perf_counter()
                            done = done or text == "data: [DONE]"
                    if r.status_code != 200 or not done or began is None:
                        raise RuntimeError(f"status {r.status_code}, finished: {done}")
                    if keep:
                        for part in r.headers.get("server-timing", "").split(", "):
                            name, _, ms = part.partition(";dur=")
                            laps.setdefault(name, []).append(float(ms or 0))
                        added.append(float(r.headers["x-tomato-overhead-ms"])), first.append((began - start) * 1000), whole.append((time.perf_counter() - start) * 1000)
                except (httpx.HTTPError, RuntimeError) as error:
                    wrong.append(f"{type(error).__name__} {error}")
                    await asyncio.sleep(0.2)

        await asyncio.gather(*[lane(time.perf_counter() + 5, False) for _ in range(AT_ONCE)])  # warm up, not counted
        wrong_before, start = len(wrong), time.perf_counter()
        await asyncio.gather(*[lane(start + SECONDS, True) for _ in range(AT_ONCE)])
        took = time.perf_counter() - start
    if wrong:
        print("failures:", json.dumps(sorted(set(wrong))[:3]))
    print(f"{AT_ONCE} streams at once for {took:.0f} s: {len(added)} answers, {len(added) / took:.0f} a second, {len(wrong) - wrong_before} failed (warm-up: {wrong_before})")
    line("added by the gateway", added)
    for name, values in laps.items():
        line("  of that: " + name, values)
    line("first word, seen from here", first)
    line("whole answer, seen from here", whole)

asyncio.run(main())
