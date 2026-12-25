"""The semantic cache: a question that means the same as an earlier one gets the earlier answer.

A wrong answer from a cache is worse than no cache, so an answer is only reused when
  1. it belongs to the same team, and everything around the question is the same (system prompt, earlier messages, model choice, format);
  2. the meaning is close enough (cosine likeness at or above the team's threshold);
  3. the facts match: the same numbers and the same "not". If each question has a word the other one lacks, like
     "capital of France" and "capital of Peru", it must be almost identical.
Questions with personal data or tools are never cached.
"""
import hashlib
import json
import re

from . import db

SWAP_MARGIN = 0.06
STOP = set("""a an the is are was were be been do does did can could will would should shall may might i me my we our you your it its this that these those of in on at to
for from by with about as and or if so then than what which who whom when where why how please tell give show explain know want need help there here s t m re ll ve
kya hai hain ka ki ke ko se me mein main mera meri mujhe batao bataye kaise aur""".split())
NOT = {"not", "no", "never", "without", "dont", "cant", "cannot", "wont", "isnt", "doesnt", "didnt", "nahi", "nahin", "mat", "नहीं", "मत", "ना", "बिना", "except", "un"}


def words(text: str) -> list[str]:
    return re.findall(r"\w+(?:[.,]\d+)*", re.sub(r"['’](?=t\b)", "", text.lower()))


def _stem(word: str) -> str:
    return re.sub(r"(ing|ies|es|ed|s)$", "", word) if len(word) > 4 else word


def needed_likeness(a: str, b: str, threshold: float) -> float | None:
    """How alike the two questions must be. None means never."""
    wa, wb = words(a), words(b)
    if sorted(w for w in wa if any(c.isdigit() for c in w)) != sorted(w for w in wb if any(c.isdigit() for c in w)):
        return None
    if (NOT & set(wa)) != (NOT & set(wb)) and bool(NOT & set(wa)) != bool(NOT & set(wb)):
        return None
    ka, kb = ({_stem(w) for w in ws} - STOP for ws in (wa, wb))
    return min(threshold + SWAP_MARGIN, 0.995) if ka - kb and kb - ka else threshold


def question_of(body: dict, redacted: dict) -> tuple[str, str] | None:
    """The question, and a fingerprint of everything around it. None when this request must not be cached."""
    messages = body["messages"]
    last = messages[-1]
    if redacted or body.get("tools") or last["role"] != "user" or not isinstance(last.get("content"), str) or not 0 < len(last["content"]) <= 2000:
        return None
    if (body.get("temperature") or 0) > 1 or any(m.get("role") == "tool" for m in messages):
        return None
    around = [messages[:-1], body.get("model"), body.get("response_format"), body.get("max_tokens") or body.get("max_completion_tokens"), body.get("stop"), body.get("variant")]
    return last["content"].strip(), hashlib.sha256(json.dumps(around, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:32]


def fingerprint(question: str) -> str:
    return hashlib.sha256(" ".join(words(question)).encode()).hexdigest()[:32]


async def exact(team: str, scope: str, question: str) -> dict | None:
    return await db.row("""update cache_entries set hits = hits + 1 where team_id = $1 and scope = $2 and question_hash = $3 and expires_at > now()
                           returning answer, trace_id, question""", team, scope, fingerprint(question))


async def similar(team: str, scope: str, question: str, vector: str, threshold: float) -> dict | None:
    near = await db.rows("""select id, question, answer, trace_id, 1 - (embedding <=> $3::text::vector) as likeness from cache_entries
                            where team_id = $1 and scope = $2 and expires_at > now() and embedding is not null
                            order by embedding <=> $3::text::vector limit 5""", team, scope, vector)
    for entry in near:
        need = needed_likeness(question, entry["question"], threshold)
        if need is not None and entry["likeness"] >= need:
            await db.run("update cache_entries set hits = hits + 1 where id = $1", entry["id"])
            return entry
    return None


async def keep(team: str, scope: str, question: str, vector: str | None, answer: dict, trace_id: str, ttl_s: int) -> None:
    await db.run("""insert into cache_entries (team_id, scope, question_hash, question, embedding, answer, trace_id, expires_at)
                    values ($1, $2, $3, $4, $5::text::vector, $6, $7, now() + make_interval(secs => $8))
                    on conflict (team_id, scope, question_hash) do update set answer = excluded.answer, trace_id = excluded.trace_id,
                      expires_at = excluded.expires_at, embedding = coalesce(excluded.embedding, cache_entries.embedding)""",
                 team, scope, fingerprint(question), question, vector, answer, trace_id, float(ttl_s))
