import asyncio
import os
from pathlib import Path

from alembic import command
from alembic.config import Config

ROOT = Path(__file__).resolve().parent.parent
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://booking:booking@localhost:5432/booking_test"
)


def make_alembic_config(database_url: str = TEST_DATABASE_URL) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", database_url)
    cfg.attributes["configure_logger"] = False
    return cfg


async def run_alembic(fn_name: str, *args: str) -> None:
    """Run an Alembic command in a worker thread (env.py calls asyncio.run itself)."""
    fn = getattr(command, fn_name)
    await asyncio.to_thread(fn, make_alembic_config(), *args)
