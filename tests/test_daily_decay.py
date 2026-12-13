"""Exercise daily settlement against real SQLite, including reload and migration."""
import importlib
import ast
import asyncio
import logging
import sqlite3
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch, AsyncMock
from zoneinfo import ZoneInfo

import pytest


@pytest.mark.asyncio
async def test_daily_decay_survives_reload_and_rolls_over(tmp_path):
    root = Path(__file__).resolve().parents[1]
    pkg = types.ModuleType("daily_decay_plugin")
    pkg.__path__ = [str(root)]
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("daily-decay-test")
    with patch.dict(sys.modules, {"daily_decay_plugin": pkg, "astrbot.api": api}):
        storage = importlib.import_module("daily_decay_plugin.storage")
    db = storage.FavourDBManager(tmp_path, -200, 1000)
    await db.init_db()
    await db.update_favour("10001", "bot:10001", favour=2)
    old = datetime.now() - timedelta(days=8)
    with sqlite3.connect(db.db_path) as con:
        con.execute("UPDATE favour_records SET last_interaction = ?", (old.isoformat(" "),))
    config = {"enabled": True, "mode": "linear", "decay_amount": 5}
    assert len(await db.get_decay_candidates(7, config)) == 1
    assert await db.apply_decay("10001", "bot:10001", 5) == -3
    assert await db.apply_decay("10001", "bot:10001", 5) is None
    assert await db.get_decay_candidates(7, config) == []
    await db.engine.dispose()

    db = storage.FavourDBManager(tmp_path, -200, 1000)
    assert await db.apply_decay("10001", "bot:10001", 5) is None
    record = await db.get_favour("10001", "bot:10001")
    assert record.last_interaction == old
    today = datetime.now(ZoneInfo("Asia/Taipei"))

    class Tomorrow(datetime):
        @classmethod
        def now(cls, tz=None):
            return (today + timedelta(days=1)).astimezone(tz) if tz else datetime.now() + timedelta(days=1)

    with patch.object(storage, "datetime", Tomorrow):
        assert await db.apply_decay("10001", "bot:10001", 5) == -8
        assert await db.apply_decay("10001", "bot:10001", 5) is None
    await db.engine.dispose()

    # Simulate the existing schema; upgrading must preserve data and take a backup.
    with sqlite3.connect(db.db_path) as con:
        con.execute("ALTER TABLE favour_records DROP COLUMN last_decay_date")
    db = storage.FavourDBManager(tmp_path, -200, 1000)
    await db.init_db()
    assert list(tmp_path.glob("favour.before-daily-decay-v1-*.db"))
    record = await db.get_favour("10001", "bot:10001")
    assert record.favour == -8
    assert record.last_interaction == old
    assert await db.apply_decay("10001", "bot:10001", 5) is None
    await db.engine.dispose()


@pytest.mark.asyncio
async def test_scheduler_waits_until_taipei_midnight():
    root = Path(__file__).resolve().parents[1]
    tree = ast.parse((root / "main.py").read_text(encoding="utf-8"))
    method = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_decay_scheduler")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 26, 23, 30, tzinfo=ZoneInfo("Asia/Taipei"))

    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    namespace = {"datetime": Clock, "timedelta": timedelta, "ZoneInfo": ZoneInfo,
                 "asyncio": types.SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError)}
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(root / "main.py"), "exec"), namespace)
    await namespace["_decay_scheduler"](types.SimpleNamespace())
    sleep.assert_awaited_once_with(1800)
