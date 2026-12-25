"""Creates or updates the tables:  python tools/tables.py"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from tomato import db  # noqa: E402


async def main() -> None:
    await db.create_tables()
    print("tables ready:", await db.value("select count(*) from information_schema.tables where table_schema = current_schema()"))
    await db.close()

asyncio.run(main())
