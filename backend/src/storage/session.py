"""
src/storage/session.py
Async database engine & session factory with SQLite WAL mode pragma support.
"""
from pathlib import Path
from typing import AsyncGenerator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy import event, text
from config.settings import global_settings, BASE_DIR
from src.storage.models import Base

# Anchor relative paths to the project root so the DB is the same wherever the bot is launched from.
(BASE_DIR / "data").mkdir(parents=True, exist_ok=True)
(BASE_DIR / "data" / "ticks").mkdir(parents=True, exist_ok=True)


def prepare_async_engine_target(database_url: str) -> tuple[str, dict]:
    """Translate libpq sslmode query parameters into asyncpg connect_args.

    Alembic's synchronous psycopg2 URL retains sslmode in DATABASE_URL, while
    SQLAlchemy's asyncpg dialect rejects sslmode as an unknown keyword arg.
    """
    if not database_url.startswith("postgresql+asyncpg://"):
        return database_url, {}
    parsed = urlsplit(database_url)
    if not parsed.query:
        return database_url, {}
    params = parse_qsl(parsed.query, keep_blank_values=True)
    connect_args: dict = {}
    remaining: list[tuple[str, str]] = []
    for key, value in params:
        lowered = key.lower()
        if lowered == "sslmode":
            if value:
                connect_args["ssl"] = value
        elif lowered == "channel_binding":
            # libpq/psycopg2 (Alembic) accepts channel_binding, while asyncpg.connect rejects it.
            continue
        else:
            remaining.append((key, value))
    clean_url = urlunsplit(parsed._replace(query=urlencode(remaining)))
    return clean_url, connect_args


DATABASE_URL = global_settings.DATABASE_URL
_PREFIX = "sqlite+aiosqlite:///"
if DATABASE_URL.startswith(_PREFIX) and not Path(DATABASE_URL[len(_PREFIX):]).is_absolute() \
        and ":memory:" not in DATABASE_URL:
    DATABASE_URL = _PREFIX + str(BASE_DIR / DATABASE_URL[len(_PREFIX):])
_ASYNC_DATABASE_URL, _connect_args = prepare_async_engine_target(DATABASE_URL)
engine_kwargs = {"echo": False, "future": True}
if _connect_args:
    engine_kwargs["connect_args"] = _connect_args
if "postgresql+asyncpg://" in _ASYNC_DATABASE_URL:
    engine_kwargs.update(
        pool_size=10,
        max_overflow=20,
        pool_pre_ping=True,
        pool_recycle=1800,
    )
elif "sqlite+aiosqlite://" in _ASYNC_DATABASE_URL:
    engine_kwargs.update(pool_pre_ping=True)
engine = create_async_engine(_ASYNC_DATABASE_URL, **engine_kwargs)

# Apply SQLite WAL and performance pragmas if using SQLite
if "sqlite" in DATABASE_URL:
    @event.listens_for(engine.sync_engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=10000;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.close()

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False
)

async def init_db() -> None:
    """Run Alembic migrations; create_all is restricted to fresh SQLite test/dev DBs."""
    try:
        import asyncio
        from alembic import command
        from alembic.config import Config
        alembic_cfg = Config(str(BASE_DIR / "alembic.ini"))
        await asyncio.to_thread(command.upgrade, alembic_cfg, "head")
    except Exception as exc:
        raise RuntimeError("Database migration failed; trading startup blocked") from exc
    async with engine.begin() as conn:
        if "sqlite" in DATABASE_URL:
            await conn.run_sync(Base.metadata.create_all)
        
        # Ensure new dynamic columns exist in existing settings_versions table
        if "sqlite" in DATABASE_URL:
            def _migrate_sqlite_schema(sync_conn):
                from sqlalchemy import text
                res = sync_conn.execute(text("PRAGMA table_info(settings_versions)"))
                columns = [row[1] for row in res.fetchall()]
                new_columns = [
                    ("exchange", "VARCHAR(16) DEFAULT 'NFO' NOT NULL"),
                    ("strike_step", "INTEGER DEFAULT 50 NOT NULL"),
                    ("trigger_window_start", "VARCHAR(8) DEFAULT '09:15' NOT NULL"),
                    ("trigger_window_end", "VARCHAR(8) DEFAULT '09:20' NOT NULL"),
                ]
                for col_name, col_def in new_columns:
                    if col_name not in columns:
                        sync_conn.execute(text(f"ALTER TABLE settings_versions ADD COLUMN {col_name} {col_def}"))
            await conn.run_sync(_migrate_sqlite_schema)

            def _migrate_positions(sync_conn):
                from sqlalchemy import text
                cols = [r[1] for r in sync_conn.execute(text("PRAGMA table_info(positions)")).fetchall()]
                if cols and "charges" not in cols:
                    sync_conn.execute(text("ALTER TABLE positions ADD COLUMN charges NUMERIC(10,2) DEFAULT 0"))
            await conn.run_sync(_migrate_positions)

            def _migrate_position_initial_quantity(sync_conn):
                from sqlalchemy import text
                cols = {r[1] for r in sync_conn.execute(text("PRAGMA table_info(positions)")).fetchall()}
                if cols and "initial_quantity" not in cols:
                    sync_conn.execute(text("ALTER TABLE positions ADD COLUMN initial_quantity INTEGER"))
                    sync_conn.execute(text("UPDATE positions SET initial_quantity = quantity WHERE initial_quantity IS NULL"))
            await conn.run_sync(_migrate_position_initial_quantity)

            # Expand existing databases safely. create_all creates new tables but does not
            # add columns to tables already present.
            def _add_missing_columns(sync_conn):
                from sqlalchemy import text
                additions = {
                    "orders": [
                        ("broker_name", "VARCHAR(24)"), ("exchange", "VARCHAR(16)"),
                        ("instrument_token", "BIGINT"), ("trading_mode", "VARCHAR(16) NOT NULL DEFAULT 'PAPER'"),
                        ("filled_quantity", "INTEGER NOT NULL DEFAULT 0"),
                        ("average_fill_price", "NUMERIC(10,2)"),
                        ("trigger_window_start", "VARCHAR(8)"),
                        ("trigger_window_end", "VARCHAR(8)"),
                    ],
                    "positions": [
                        ("exchange", "VARCHAR(16)"), ("instrument_token", "BIGINT"),
                        ("option_type", "VARCHAR(2)"), ("strike", "NUMERIC(10,2)"),
                        ("expiry", "VARCHAR(16)"), ("lot_size", "INTEGER"),
                        ("entry_order_id", "INTEGER"), ("exit_order_id", "INTEGER"),
                        ("trading_mode", "VARCHAR(16) NOT NULL DEFAULT 'PAPER'"),
                    ],
                }
                for table, columns_to_add in additions.items():
                    present = {row[1] for row in sync_conn.execute(text(f"PRAGMA table_info({table})")).fetchall()}
                    for name, definition in columns_to_add:
                        if name not in present:
                            sync_conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {definition}"))
            await conn.run_sync(_add_missing_columns)
async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """Dependency provider for FastAPI / tasks."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()

async def database_health_check() -> bool:
    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
        return True
    except Exception:
        return False

async def close_database() -> None:
    await engine.dispose()

