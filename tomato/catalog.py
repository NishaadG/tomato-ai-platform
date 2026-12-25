"""The models we can call, what they cost and what they can do. Prices are the providers' list prices in US dollars
per million tokens (read on 25 Dec 2026). We use free plans, so the rupees shown are what the calls would cost."""
import os
from dataclasses import dataclass

INR_PER_USD = float(os.environ.get("INR_PER_USD", "90"))

PROVIDERS = {
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "mock": (os.environ.get("MOCK_URL", ""), "MOCK_KEY"),  # for load tests only: answers with fixed text, see api/mock.py
}


@dataclass(frozen=True)
class Model:
    provider: str
    name: str            # the provider's own name for it
    price_in: float
    price_out: float
    quality: int         # our own ranking, 1 to 5, used by the "best" policy
    guess_ms: int        # expected time to answer, until we have measured it
    per_day: int         # how many calls a day we allow ourselves on the free plan

    @property
    def id(self) -> str:
        return f"{self.provider}/{self.name.split('/')[-1]}"

    def inr(self, tokens_in: int, tokens_out: int) -> float:
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1_000_000 * INR_PER_USD


MODELS = {m.id: m for m in [
    Model("gemini", "gemini-3.5-flash-lite", 0.30, 2.50, 3, 900, 450),
    Model("gemini", "gemini-3.1-flash-lite", 0.25, 1.50, 2, 1500, 450),
    Model("gemini", "gemini-4-hydrogen", 1.50, 7.50, 5, 5000, 200),
    Model("mistral", "ministral-3b-latest", 0.10, 0.10, 1, 500, 5000),
    Model("mistral", "ministral-8b-latest", 0.15, 0.15, 2, 600, 5000),
    Model("mistral", "mistral-small-latest", 0.15, 0.60, 4, 800, 5000),
    Model("groq", "openai/gpt-oss-20b", 0.17, 0.36, 3, 600, 60),
    Model("groq", "openai/gpt-oss-120b", 0.33, 0.71, 4, 600, 60),
    Model("groq", "qwen/qwen3.8-27b", 0.80, 4.00, 4, 700, 60),
    Model("mock", "mock-tomato", 0, 0, 0, 300, 10**9),
]}

POLICIES = ("cheapest", "fastest", "best")
EMBED_PROVIDER, EMBED_MODEL, EMBED_SIZE = "gemini", "gemini-embedding-2", 768


def live_providers() -> list[str]:
    """Real providers we have a key for."""
    return [name for name, (_, key) in PROVIDERS.items() if name != "mock" and os.environ.get(key) and name not in os.environ.get("PROVIDERS_OFF", "").split(",")]
