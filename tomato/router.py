"""Decides which models may answer a request, and in which order they are tried."""
from . import health
from .catalog import MODELS, POLICIES, Model, live_providers


def by_name(name: str) -> Model | None:
    """A model asked for by name: gemini/gemini-3.5-flash-lite, or just gemini-3.5-flash-lite."""
    return MODELS.get(name) or next((m for m in MODELS.values() if name in (m.name, m.name.split("/")[-1])), None)


def plan(asked: str, team_policy: str, routes: dict) -> dict:
    """What the word in "model" means: a model, one of the team's routes, a policy, or (anything else, like "auto") the team's own policy."""
    if model := by_name(asked):
        return {"route": None, "policy": team_policy, "first": model, "allowed": [], "config": {}}
    if asked in routes:
        config = routes[asked]
        return {"route": asked, "policy": config["policy"], "first": None, "allowed": config["models"], "config": config}
    return {"route": None, "policy": asked if asked in POLICIES else team_policy, "first": None, "allowed": [], "config": {}}


def order(policy: str, first: Model | None = None, allowed: list[str] = ()) -> list[Model]:
    """The candidates, best one first by the policy. Models that rest are left out, see wakes_next()."""
    ranks = {"cheapest": lambda m: (m.inr(500, 200), health.speed(m.id)),
             "fastest": lambda m: (health.speed(m.id), m.inr(500, 200)),
             "best": lambda m: (-m.quality, m.inr(500, 200))}
    if first and first.provider == "mock":
        return [first]  # a load test must never spill over to a real provider
    ranked = sorted(_usable(first, allowed), key=ranks[policy])
    if first in ranked:
        ranked.remove(first)
        ranked.insert(0, first)
    awake = [m for m in ranked if health.state(m.id) in ("closed", "trying")]
    reserve = [m for m in ranked if health.state(m.id) == "spent" and health.used(m.id) < m.per_day * 1.5]  # kept back for when others fail
    return awake + reserve


def _usable(first: Model | None, allowed: list[str]) -> list[Model]:
    mine = live_providers()
    return [m for m in MODELS.values() if m.provider in mine and (not allowed or m.id in allowed or m is first)]


def wakes_next(first: Model | None, allowed: list[str], broken: set[str]) -> tuple[Model, float] | None:
    """The resting model that is free again soonest, and in how many seconds. For when everything else has failed."""
    resting = [(health.rests_for(m.id), m) for m in _usable(first, allowed) if m.provider not in broken and health.state(m.id) == "open"]
    seconds, model = min(resting, key=lambda r: r[0], default=(0, None))
    return (model, seconds) if model else None


def after_failure(rest: list[Model], provider: str) -> list[Model]:
    """When a provider is down, its other models go to the back of the line."""
    return [m for m in rest if m.provider != provider] + [m for m in rest if m.provider == provider]
