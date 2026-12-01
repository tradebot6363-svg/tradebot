import os
import pytest
from pathlib import Path
from sqlalchemy import create_engine, inspect
from pydantic import ValidationError
from alembic import command
from alembic.config import Config

from config.settings import AppSettings
from config.settings import global_settings


def test_database_url_accepts_supported_backends():
    assert AppSettings(DATABASE_URL="sqlite+aiosqlite:///data/test.db").DATABASE_URL.startswith("sqlite+aiosqlite")
    assert AppSettings(DATABASE_URL="postgresql+asyncpg://user:pass@localhost:5432/tradebot").DATABASE_URL.startswith("postgresql+asyncpg")
    assert AppSettings(DATABASE_URL="postgresql://user:pass@localhost:5432/tradebot").DATABASE_URL.startswith("postgresql+asyncpg")


def test_database_url_rejects_unsupported_scheme():
    with pytest.raises(ValidationError):
        AppSettings(DATABASE_URL="mysql+pymysql://user:pass@localhost/tradebot")


def test_alembic_upgrade_on_fresh_sqlite(tmp_path):
    db = tmp_path / "fresh.db"
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{db.as_posix()}"
    global_settings.DATABASE_URL = f"sqlite+aiosqlite:///{db.as_posix()}"
    backend = Path(__file__).resolve().parents[2]
    cfg = Config(str(backend / "alembic.ini"))
    command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db.as_posix()}")
    names = set(inspect(engine).get_table_names())
    assert "orders" in names
    assert "fills" in names
    assert "positions" in names
    assert "broker_events" in names
