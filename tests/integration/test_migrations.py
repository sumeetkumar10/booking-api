from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.alembic_utils import run_alembic


async def test_migrations_roundtrip_and_models_match(engine: AsyncEngine) -> None:
    """downgrade -> upgrade works, and models have no drift from the migrations."""
    await run_alembic("downgrade", "base")
    async with engine.connect() as conn:
        tables = await conn.scalar(
            text(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'public' AND table_name <> 'alembic_version'"
            )
        )
    assert tables == 0

    await run_alembic("upgrade", "head")
    await run_alembic("check")  # raises if autogenerate would produce any operations
