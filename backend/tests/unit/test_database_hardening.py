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


def test_prepare_async_engine_target_translates_sslmode():
    from src.storage.session import prepare_async_engine_target

    url, kwargs = prepare_async_engine_target(
        "postgresql+asyncpg://user:pass@host:5432/tradebot?sslmode=require&channel_binding=require&application_name=tb"
    )
    assert url == "postgresql+asyncpg://user:pass@host:5432/tradebot?application_name=tb"
    assert kwargs == {"ssl": "require"}

    sqlite_url, sqlite_kwargs = prepare_async_engine_target("sqlite+aiosqlite:///data/tradebot.db")
    assert sqlite_url == "sqlite+aiosqlite:///data/tradebot.db"
    assert sqlite_kwargs == {}


def test_alembic_get_url_uses_psycopg_for_postgresql():
    from pathlib import Path

    env_path = Path(__file__).resolve().parents[2] / "alembic" / "env.py"
    text = env_path.read_text(encoding="utf-8")
    assert 'url.replace("postgresql+asyncpg", "postgresql+psycopg")' in text


def test_alembic_widens_market_open_and_expiry_columns(tmp_path):
    db = tmp_path / "widen.db"
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{db.as_posix()}"
    global_settings.DATABASE_URL = f"sqlite+aiosqlite:///{db.as_posix()}"
    backend = Path(__file__).resolve().parents[2]
    cfg = Config(str(backend / "alembic.ini"))
    command.upgrade(cfg, "head")
    engine = create_engine(f"sqlite:///{db.as_posix()}")
    insp = inspect(engine)
    mop_cols = {c["name"]: c for c in insp.get_columns("market_open_prices")}
    pos_cols = {c["name"]: c for c in insp.get_columns("positions")}
    assert mop_cols["determined_bias"]["type"].length == 32
    assert pos_cols["expiry"]["type"].length == 32


