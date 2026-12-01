import os, tempfile, pathlib
_db = pathlib.Path(tempfile.gettempdir()) / "tradebot_pytest.db"
if _db.exists():
    _db.unlink()
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_db.as_posix()}"
