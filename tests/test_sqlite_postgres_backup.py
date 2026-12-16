import io
import json
import sqlite3
import tarfile

import pytest

from scripts.backup_sqlite_to_postgres import build_backup, restore_backup


def test_backup_includes_consistent_database_and_pnl_archives(tmp_path):
    database = tmp_path / "trading.db"
    logs = tmp_path / "logs"
    logs.mkdir()
    with sqlite3.connect(database) as connection:
        for table in ("instruments", "trades", "daily_pnl"):
            connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
            connection.execute(f"INSERT INTO {table} VALUES (1)")
    (logs / "daily_pnl 3.json").write_text('{"2026-10": {}}')
    (logs / "test_trading_23.json").write_text('{"trades": [{"pnl": 10}]}')

    payload, metadata = build_backup(database, logs)

    assert metadata["tables"] == {"daily_pnl": 1, "instruments": 1, "trades": 1}
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        assert json.load(archive.extractfile("logs/daily_pnl 3.json")) == {"2026-10": {}}
        restored = tmp_path / "restored.db"
        restored.write_bytes(archive.extractfile("trading.db").read())
    with sqlite3.connect(restored) as connection:
        assert connection.execute("SELECT id FROM trades").fetchall() == [(1,)]

    destination = tmp_path / "restore"
    restore_backup(payload, metadata["sha256"], destination)
    with sqlite3.connect(destination / "trading.db") as connection:
        assert connection.execute("SELECT id FROM trades").fetchall() == [(1,)]
    assert (destination / "logs" / "daily_pnl 3.json").exists()
    assert json.loads((destination / "logs" / "test_trading_23.json").read_text()) == {"trades": [{"pnl": 10}]}
    with pytest.raises(FileExistsError):
        restore_backup(payload, metadata["sha256"], destination)
    with pytest.raises(ValueError, match="checksum"):
        restore_backup(payload, "bad", tmp_path / "bad-restore")


def test_backup_rejects_missing_database_and_invalid_archive(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    with pytest.raises(FileNotFoundError):
        build_backup(tmp_path / "missing.db", logs)
    database = tmp_path / "trading.db"
    with sqlite3.connect(database) as connection:
        for table in ("instruments", "trades", "daily_pnl"):
            connection.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
    (logs / "daily_pnl.json").write_text("invalid")
    with pytest.raises(json.JSONDecodeError):
        build_backup(database, logs)