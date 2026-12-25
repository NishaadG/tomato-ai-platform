"""The prompt registry: prompts live in the database with versions, so a new one goes live without a deploy."""
import re
import time

from . import db

SLOT = re.compile(r"\{\{\s*(\w+)\s*\}\}")
_seen: dict[tuple, tuple[float, tuple]] = {}


class PromptError(Exception):
    pass


async def _load(name: str, version: int | None) -> tuple[int, str]:
    """A prompt from the database, remembered for 5 seconds. So a promoted version is live everywhere within 5 seconds."""
    at, found = _seen.get((name, version), (0.0, None))
    if not found or time.monotonic() - at > 5:
        r = await db.row("""select v.version, v.template from prompts p join prompt_versions v on v.name = p.name and v.version = coalesce($2, p.live_version)
                            where p.name = $1""", name, version)
        if not r:
            raise PromptError(f"There is no prompt called {name}" + (f" with version {version}." if version else "."))
        found = (r["version"], r["template"])
        _seen[(name, version)] = (time.monotonic(), found)
    return found


def fill(template: str, variables: dict) -> str:
    missing = sorted({name for name in SLOT.findall(template) if name not in variables})
    if missing:
        raise PromptError("The prompt needs these variables: " + ", ".join(missing) + ".")
    return SLOT.sub(lambda m: str(variables[m.group(1)]), template)


async def render(name: str, variables: dict, version: int | None = None) -> tuple[int, str]:
    number, template = await _load(name, int(version) if version else None)
    return number, fill(template, variables)


async def promote(name: str, version: int) -> None:
    if not await db.value("select 1 from prompt_versions where name = $1 and version = $2", name, version):
        raise PromptError(f"{name} has no version {version}.")
    await db.run("update prompts set live_version = $2 where name = $1", name, version)
    _seen.clear()


async def add_version(name: str, template: str, note: str = "") -> int:
    await db.run("insert into prompts (name) values ($1) on conflict do nothing", name)
    return await db.value("""insert into prompt_versions (name, version, template, note)
                             select $1, coalesce(max(version), 0) + 1, $2, $3 from prompt_versions where name = $1 returning version""", name, template, note)
