"""Copy the application database into a new SQLite file."""

import argparse
import os
import tempfile
from pathlib import Path

from sqlalchemy import MetaData, Table, create_engine, func, inspect, select, text
from sqlalchemy.engine import make_url

from core.db_models import Base, create_all_tables


def copy_database(source_url: str, target_path: Path) -> dict[str, int]:
    target_path = Path(target_path).expanduser().resolve()
    if target_path.exists():
        raise FileExistsError(f"Destination already exists: {target_path}")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    parsed_url = make_url(source_url)
    if parsed_url.drivername == "postgresql":
        parsed_url = parsed_url.set(drivername="postgresql+psycopg")
    source = create_engine(parsed_url)
    counts = {}
    try:
        with tempfile.TemporaryDirectory(prefix=".sqlite-migration-", dir=target_path.parent) as temp_dir:
            temporary_path = Path(temp_dir) / "trading.db"
            target = create_engine(f"sqlite:///{temporary_path}")
            try:
                create_all_tables(target)
                with source.connect() as source_connection:
                    if source.dialect.name == "postgresql":
                        source_connection = source_connection.execution_options(isolation_level="REPEATABLE READ")
                    with source_connection.begin():
                        if source.dialect.name == "postgresql":
                            source_connection.execute(text("SET TRANSACTION READ ONLY"))
                        source_tables = set(inspect(source_connection).get_table_names())
                        if "instruments" not in source_tables:
                            raise ValueError("Source does not contain the instruments table")
                        with target.begin() as target_connection:
                            for target_table in Base.metadata.sorted_tables:
                                if target_table.name not in source_tables:
                                    continue
                                source_table = Table(target_table.name, MetaData(), autoload_with=source_connection)
                                unknown_columns = set(source_table.c.keys()) - set(target_table.c.keys())
                                if unknown_columns:
                                    raise ValueError(f"Unsupported columns in {target_table.name}: {sorted(unknown_columns)}")
                                columns = [column.name for column in target_table.columns if column.name in source_table.c]
                                result = source_connection.execute(select(*(source_table.c[name] for name in columns)))
                                count = 0
                                while batch := result.fetchmany(500):
                                    rows = [dict(row._mapping) for row in batch]
                                    target_connection.execute(target_table.insert(), rows)
                                    count += len(rows)
                                target_count = target_connection.execute(select(func.count()).select_from(target_table)).scalar_one()
                                if count != target_count:
                                    raise RuntimeError(f"Row count mismatch for {target_table.name}")
                                counts[target_table.name] = count
                            if target_connection.execute(text("PRAGMA foreign_key_check")).first():
                                raise RuntimeError("Migrated database has invalid foreign keys")
            finally:
                target.dispose()
            os.chmod(temporary_path, 0o600)
            os.link(temporary_path, target_path)
    finally:
        source.dispose()
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="Copy app tables to a new SQLite database")
    parser.add_argument("--target", default="data/trading.db", help="New SQLite database path")
    args = parser.parse_args()
    source_url = os.getenv("SOURCE_DB_URL")
    if not source_url:
        parser.error("SOURCE_DB_URL must point to the existing PostgreSQL database")
    counts = copy_database(source_url, Path(args.target))
    print(f"Copied {sum(counts.values())} rows across {len(counts)} tables to {args.target}")
    for name, count in sorted(counts.items()):
        print(f"{name}: {count}")


if __name__ == "__main__":
    main()