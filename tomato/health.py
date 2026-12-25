"""The circuit breaker: remembers which models are failing, so callers do not have to find out one by one.

closed   normal. 3 failures in a row open it.
open     the model is skipped for 20 seconds, then 40, 80 ... up to 5 minutes.
trying   the rest is over. One single call may test the model. If it works the breaker closes, if not it opens for longer.

A 429 is not a failure of the model, it only means "not now": the model rests for as long as the provider asks.
The state lives in Postgres so every copy of the gateway shares it. Each copy keeps its own view for 2 seconds.
"""
import asyncio
import time
from datetime import datetime, timedelta, timezone

from . import db
from .catalog import MODELS

LIMIT, REST_S, LONGEST_S, VIEW_S = 3, 20, 300, 2.0
_view: dict[str, dict] = {}
_good: dict[str, list] = {}
_seen_at = 0.0
_refresh: asyncio.Task | None = None


def now() -> datetime:
    return datetime.now(timezone.utc)


async def _load() -> None:
    global _seen_at
    fresh = {r["model"]: r for r in await db.rows("select * from health")}
    _view.clear()
    _view.update(fresh)
    _seen_at = time.monotonic()


async def refresh() -> dict[str, dict]:
    await _load()
    return _view


async def look() -> dict[str, dict]:
    """The current view. The first call waits for it, later ones refresh it in the background."""
    global _refresh
    if not _seen_at:
        await _load()
    elif time.monotonic() - _seen_at > VIEW_S and (_refresh is None or _refresh.done()):
        _refresh = asyncio.create_task(_load())
    return _view


def forget() -> None:
    global _seen_at, _refresh
    _view.clear()
    _good.clear()
    _seen_at, _refresh = 0.0, None


def state(model: str) -> str:
    h = _view.get(model)
    if not h:
        return "closed"
    if not h["enabled"]:
        return "off"
    if used(model) >= MODELS[model].per_day:
        return "spent"
    if h["open_until"] and h["open_until"] > now():
        return "open"
    return "trying" if h["trips"] else "closed"


def rests_for(model: str) -> float:
    """Seconds until an open model may be used again."""
    return max(0.0, (_view[model]["open_until"] - now()).total_seconds())


def used(model: str) -> int:
    h = _view.get(model)
    return h["used"] if h and h["day"] == now().date() else 0


def speed(model: str) -> float:
    h = _view.get(model)
    return (h and h["ewma_ms"]) or MODELS[model].guess_ms


async def may_try(model: str) -> bool:
    """While trying, only the caller that gets this ticket may use the model."""
    return state(model) != "trying" or bool(await db.value(
        "update health set probe_until = now() + interval '15 seconds' where model = $1 and (probe_until is null or probe_until < now()) returning true", model))


async def good(model: str, ms: float) -> None:
    """One success. While all is well these are gathered and written once a second, so busy models do not fight over one row."""
    waiting = _good.setdefault(model, [0, ms, 0.0])
    waiting[0] += 1
    waiting[1] = waiting[1] * 0.8 + ms * 0.2
    if state(model) != "trying" and model in _view and not _view[model]["fails"] and time.monotonic() - waiting[2] < 1:
        return
    times, ms = waiting[0], waiting[1]
    waiting[0], waiting[2] = 0, time.monotonic()
    r = await db.row(
        """insert into health as h (model, used, ewma_ms) values ($1, $3, $2)
           on conflict (model) do update set fails = 0, trips = 0, open_until = null, probe_until = null, updated_at = now(),
             used = case when h.day = current_date then h.used + $3 else $3 end, day = current_date,
             ewma_ms = coalesce(h.ewma_ms * 0.8 + $2 * 0.2, $2) returning *""", model, ms, times)
    _view[model] = r


async def bad(model: str, error: str) -> None:
    """One failure. When it is already open, calls that were still on their way may fail too: those do not make the rest longer."""
    r = await db.row(
        """insert into health as h (model, fails, last_error) values ($1, 1, $2)
           on conflict (model) do update set last_error = $2, updated_at = now(), probe_until = null,
             fails = case when h.open_until > now() then h.fails when h.fails + 1 >= $3 or h.trips > 0 then 0 else h.fails + 1 end,
             open_until = case when h.open_until > now() then h.open_until
               when h.fails + 1 >= $3 or h.trips > 0 then now() + make_interval(secs => least($4 * power(2, least(h.trips, 10)), $5)) else h.open_until end,
             trips = case when h.open_until > now() then h.trips when h.fails + 1 >= $3 or h.trips > 0 then h.trips + 1 else 0 end returning *""",
        model, error[:300], LIMIT, float(REST_S), float(LONGEST_S))
    _view[model] = r


async def busy(model: str, wait_s: float, error: str) -> None:
    until = now() + timedelta(seconds=min(max(wait_s, 2), 3600))
    r = await db.row(
        """insert into health as h (model, open_until, last_error) values ($1, $2, $3)
           on conflict (model) do update set open_until = greatest(h.open_until, $2), last_error = $3, updated_at = now() returning *""",
        model, until, error[:300])
    _view[model] = r
