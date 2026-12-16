"""Create consistent, restorable SQLite backups without changing the source."""

import argparse
import hashlib
import io
import json
import logging
import os
import sqlite3
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

logger = logging.getLogger("sqlite_backup")


def build_backup(database: Path, logs: Path) -> tuple[bytes, dict]:
    database = Path(database).resolve()
    logs = Path(logs)
    if not database.is_file():
        raise FileNotFoundError(f"SQLite database is unavailable: {database}")
    if not logs.is_dir():
        raise FileNotFoundError(f"Logs directory is unavailable: {logs}")

    with tempfile.TemporaryDirectory(prefix="trading-backup-") as temporary_dir:
        snapshot = Path(temporary_dir) / "trading.db"
        source = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10)
        try:
            target = sqlite3.connect(snapshot)
            try:
                source.backup(target)
                result = target.execute("PRAGMA quick_check").fetchall()
                if result != [("ok",)]:
                    raise ValueError(f"SQLite integrity check failed: {result}")
                tables = [row[0] for row in target.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )]
                if "instruments" not in tables or "trades" not in tables or "daily_pnl" not in tables:
                    raise ValueError("SQLite database is missing required trading tables")
                counts = {
                    table: target.execute('SELECT count(*) FROM "' + table.replace('"', '""') + '"').fetchone()[0]
                    for table in tables
                }
            finally:
                target.close()
        finally:
            source.close()

        files = {"trading.db": snapshot.read_bytes()}
        for pattern in ("daily_pnl*.json", "test_trading*.json"):
            for path in sorted(logs.glob(pattern)):
                content = path.read_bytes()
                json.loads(content)
                files[f"logs/{path.name}"] = content
        for name in ("analytics_trades.csv", "analytics_reset.txt", "instruments_config.json"):
            path = logs / name
            if path.exists():
                files[f"logs/{name}"] = path.read_bytes()

        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            for name, content in files.items():
                entry = tarfile.TarInfo(name)
                entry.size = len(content)
                entry.mode = 0o600
                archive.addfile(entry, io.BytesIO(content))
        payload = output.getvalue()
        return payload, {
            "sha256": hashlib.sha256(payload).hexdigest(),
            "tables": counts,
            "files": sorted(files),
            "compressed_bytes": len(payload),
        }


def backup_engine():
    password_file = Path(os.environ["BACKUP_POSTGRES_PASSWORD_FILE"])
    password = password_file.read_text(encoding="utf-8").strip()
    if not password:
        raise ValueError("PostgreSQL backup password is empty")
    url = URL.create(
        "postgresql+psycopg",
        username=os.getenv("BACKUP_POSTGRES_USER", "trading_backup"),
        password=password,
        host=os.getenv("BACKUP_POSTGRES_HOST", "backup_postgres"),
        port=int(os.getenv("BACKUP_POSTGRES_PORT", "5432")),
        database=os.getenv("BACKUP_POSTGRES_DATABASE", "trading_backup"),
    )
    return create_engine(url, connect_args={"connect_timeout": 10}, hide_parameters=True)


def save_backup(engine, payload: bytes, metadata: dict) -> int:
    if hashlib.sha256(payload).hexdigest() != metadata["sha256"]:
        raise ValueError("Backup checksum does not match")
    with engine.begin() as connection:
        connection.execute(text("CREATE SCHEMA IF NOT EXISTS openalgo_sqlite_backup"))
        connection.execute(text("""
            CREATE TABLE IF NOT EXISTS openalgo_sqlite_backup.snapshots (
                id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                sha256 TEXT NOT NULL,
                metadata JSONB NOT NULL,
                payload BYTEA NOT NULL
            )
        """))
        return connection.execute(text("""
            INSERT INTO openalgo_sqlite_backup.snapshots (sha256, metadata, payload)
            VALUES (:sha256, CAST(:metadata AS jsonb), :payload)
            RETURNING id
        """), {"sha256": metadata["sha256"], "metadata": json.dumps(metadata), "payload": payload}).scalar_one()


def restore_backup(payload: bytes, expected_sha256: str, destination: Path) -> None:
    if hashlib.sha256(payload).hexdigest() != expected_sha256:
        raise ValueError("Backup checksum does not match")
    destination = Path(destination)
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        members = archive.getmembers()
        names = [member.name for member in members]
        if len(names) != len(set(names)) or "trading.db" not in names:
            raise ValueError("Backup archive has missing or duplicate files")
        for member in members:
            name = Path(member.name)
            if not member.isfile() or not (member.name == "trading.db" or (
                len(name.parts) == 2 and name.parts[0] == "logs" and name.name not in (".", "..")
            )):
                raise ValueError(f"Invalid backup archive member: {member.name}")
        destination.mkdir(mode=0o700)
        for member in members:
            target = destination / member.name
            target.parent.mkdir(mode=0o700, exist_ok=True)
            with archive.extractfile(member) as source, target.open("xb") as output:
                os.chmod(target, 0o600)
                while chunk := source.read(1024 * 1024):
                    output.write(chunk)
    with sqlite3.connect((destination / "trading.db").resolve().as_uri() + "?mode=ro", uri=True) as connection:
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Restored SQLite integrity check failed")


def write_status(path: Path, status: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(status, handle)
            handle.flush()
            os.fsync(handle.fileno())
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Back up SQLite into PostgreSQL or restore a snapshot")
    parser.add_argument("--once", action="store_true", help="Create one backup and exit")
    parser.add_argument("--list", action="store_true", help="List available snapshots")
    parser.add_argument("--restore", type=int, metavar="ID", help="Restore a snapshot to a new directory")
    parser.add_argument("--target", type=Path, help="New directory for restored files")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    engine = backup_engine()
    try:
        if args.list:
            with engine.connect() as connection:
                for row in connection.execute(text("SELECT id, created_at, metadata FROM openalgo_sqlite_backup.snapshots ORDER BY id DESC")):
                    print(json.dumps({"id": row.id, "created_at": row.created_at.isoformat(), "metadata": row.metadata}))
            return
        if args.restore is not None:
            if not args.target:
                parser.error("--restore requires --target")
            with engine.connect() as connection:
                row = connection.execute(text("SELECT sha256, payload FROM openalgo_sqlite_backup.snapshots WHERE id = :id"), {"id": args.restore}).one()
            restore_backup(bytes(row.payload), row.sha256, args.target)
            print(f"Restored backup {args.restore} to {args.target}")
            return
        interval = int(os.getenv("BACKUP_INTERVAL_SECONDS", "3600"))
        if interval < 60:
            raise ValueError("BACKUP_INTERVAL_SECONDS must be at least 60")
        status_path = Path(os.getenv("BACKUP_STATUS_PATH", "/backup/status/sqlite_backup_status.json"))
        status = {"state": "starting", "last_success": None}
        while True:
            try:
                payload, metadata = build_backup(
                    Path(os.getenv("BACKUP_SQLITE_PATH", "/backup/data/trading.db")),
                    Path(os.getenv("BACKUP_LOGS_PATH", "/backup/logs")),
                )
                backup_id = save_backup(engine, payload, metadata)
                status = {"state": "ok", "last_success": datetime.now(timezone.utc).isoformat(), "interval_seconds": interval,
                          "backup_id": backup_id, "compressed_bytes": metadata["compressed_bytes"],
                          "tables": metadata["tables"]}
                logger.info("Saved backup %s (%s compressed bytes)", backup_id, len(payload))
            except Exception:
                logger.exception("Backup failed")
                status = {**status, "state": "error", "last_error_at": datetime.now(timezone.utc).isoformat()}
                if args.once:
                    raise
            finally:
                try:
                    write_status(status_path, status)
                except Exception:
                    logger.exception("Could not update backup status")
            if args.once:
                return
            time.sleep(60 if status["state"] == "error" else interval)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()