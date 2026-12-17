import os
import subprocess
import sys
from datetime import datetime
from decimal import Decimal
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
import pytest

from core.db_models import Instrument, create_all_tables
from core.db_connection import DatabaseConnection


def test_sqlite_database_uses_persistent_wal_and_busy_timeout(tmp_path):
    database_path = tmp_path / "database" / "trading.db"
    DatabaseConnection.close_all()
    try:
        DatabaseConnection.initialize(db_url=f"sqlite:///{database_path}")
        engine = DatabaseConnection.get_engine()
        create_all_tables(engine)
        with engine.connect() as connection:
            assert connection.execute(text("PRAGMA journal_mode")).scalar() == "wal"
            assert connection.execute(text("PRAGMA busy_timeout")).scalar() >= 5000
        assert database_path.exists()
        assert "instruments" in inspect(engine).get_table_names()
    finally:
        DatabaseConnection.close_all()


def test_sqlite_schema_initializes_concurrently_across_processes(tmp_path):
    database_path = tmp_path / "database" / "concurrent.db"
    environment = {**os.environ, "DB_URL": f"sqlite:///{database_path}"}
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", "from core.db_connection import init_db_connection; init_db_connection()"],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for _ in range(4)
    ]
    results = [process.communicate(timeout=45) for process in processes]
    assert all(process.returncode == 0 for process in processes), results
    engine = create_engine(f"sqlite:///{database_path}")
    assert "instruments" in inspect(engine).get_table_names()
    engine.dispose()


def test_background_persistence_uses_default_sqlite_when_url_unset(monkeypatch, tmp_path):
    from core import db_sync

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DB_URL", raising=False)
    monkeypatch.setattr(db_sync, "_next_init_attempt", 0.0)
    DatabaseConnection.close_all()
    try:
        assert db_sync._ready() is True
        assert (tmp_path / "data" / "trading.db").exists()
    finally:
        DatabaseConnection.close_all()


def test_database_session_recovers_after_startup_failure(monkeypatch, tmp_path):
    from core import db_sync
    from core.db_connection import init_db_connection

    database_path = tmp_path / "existing.db"
    monkeypatch.setenv("DB_URL", f"sqlite:///{database_path}")
    DatabaseConnection.close_all()
    try:
        init_db_connection()
        DatabaseConnection.close_all()
        monkeypatch.setattr(db_sync, "_next_init_attempt", 0.0)
        with DatabaseConnection.get_session() as session:
            assert session.execute(text("SELECT count(*) FROM instruments")).scalar_one() == 0
    finally:
        DatabaseConnection.close_all()


def test_database_session_does_not_create_missing_sqlite_on_recovery(monkeypatch, tmp_path):
    database_path = tmp_path / "missing.db"
    monkeypatch.setenv("DB_URL", f"sqlite:///{database_path}")
    DatabaseConnection.close_all()
    with pytest.raises(RuntimeError, match="not initialized"):
        DatabaseConnection.get_session()
    assert not database_path.exists()


def test_required_sqlite_database_cannot_be_silently_created_on_startup(monkeypatch, tmp_path):
    from core.db_connection import init_db_connection

    database_path = tmp_path / "missing.db"
    monkeypatch.setenv("DB_URL", f"sqlite:///{database_path}")
    monkeypatch.setenv("SQLITE_REQUIRE_EXISTING", "true")
    DatabaseConnection.close_all()
    try:
        with pytest.raises(RuntimeError, match="existing SQLite"):
            init_db_connection()
        assert not database_path.exists()
        monkeypatch.setenv("SQLITE_ALLOW_CREATE", "true")
        init_db_connection()
        assert database_path.exists()
    finally:
        DatabaseConnection.close_all()


def test_instrument_api_round_trip_on_sqlite(monkeypatch, tmp_path):
    import api_server
    from core.db_connection import init_db_connection

    monkeypatch.setenv("DB_URL", f"sqlite:///{tmp_path / 'api.db'}")
    monkeypatch.delenv("DASHBOARD_API_TOKEN", raising=False)
    DatabaseConnection.close_all()
    try:
        init_db_connection()
        client = api_server.app.test_client()
        response = client.post("/api/instruments", json={
            "name": "NIFTY", "brokerSymbol": "NIFTY", "strategy": "21EMA",
            "monitoringStartTime": "09:20", "monitoringEndTime": "15:00",
            "calculatedLotSize": 130, "executionMode": "LIVE", "maxLosingTradesPerDay": 2,
        })
        assert response.status_code == 201
        instrument = client.get("/api/instruments").get_json()["instruments"][0]
        assert instrument["executionMode"] == "LIVE"
        assert instrument["maxLosingTradesPerDay"] == 2
        assert instrument["calculatedLotSize"] == 130
    finally:
        DatabaseConnection.close_all()


def test_symbol_lot_size_api_uses_current_broker_contract(monkeypatch):
    import api_server
    from core.angel_instruments import Instrument, InstrumentMaster
    from datetime import date

    expiry = date(2026, 12, 29)
    instrument = Instrument("1", "BANKNIFTY29DEC2650000CE", "BANKNIFTY", "NFO", "OPTIDX", expiry, 50000, 30)
    master = InstrumentMaster([instrument])
    monkeypatch.setattr(api_server, "_today_ist", lambda: date(2026, 12, 17))
    monkeypatch.setattr(InstrumentMaster, "load", lambda **kwargs: master)
    client = api_server.app.test_client()

    response = client.get("/api/symbols/lot-size?symbol=BANKNIFTY")
    assert response.status_code == 200
    assert response.get_json() == {"symbol": "BANKNIFTY", "lotSize": 30, "expiry": "2026-12-29", "exchange": "NFO"}
    assert client.get("/api/symbols/lot-size?symbol=UNKNOWN").status_code == 404
    assert client.get("/api/symbols/lot-size").status_code == 400


def test_trade_history_api_returns_all_dates_with_pagination(monkeypatch, tmp_path):
    import api_server
    from core.db_connection import init_db_connection
    from core.db_models import OrderSide, Trade, TradeStatus

    monkeypatch.setenv("DB_URL", f"sqlite:///{tmp_path / 'history.db'}")
    DatabaseConnection.close_all()
    try:
        init_db_connection()
        with DatabaseConnection.get_session() as session:
            for index in range(3):
                session.add(Trade(
                    strategy_name="EMA21", symbol=f"TEST{index}CE",
                    entry_time=datetime(2020, 1, index + 1, 10), entry_price=100,
                    entry_qty=65, entry_side=OrderSide.BUY,
                    exit_time=datetime(2020, 1, index + 1, 11), exit_price=100,
                    exit_qty=65, pnl=0, status=TradeStatus.EXIT,
                    trade_date=datetime(2020, 1, index + 1),
                ))
            session.commit()
        client = api_server.app.test_client()
        first = client.get("/api/db/trades?days=0&limit=2&offset=0").get_json()
        second = client.get("/api/db/trades?days=0&limit=2&offset=2").get_json()
        assert [row["symbol"] for row in first["trades"]] == ["TEST2CE", "TEST1CE"]
        assert first["has_more"] is True
        assert first["trades"][0]["pnl"] == 0.0
        assert first["trades"][0]["exit_time"].startswith("2020-01-03T11:00")
        assert [row["symbol"] for row in second["trades"]] == ["TEST0CE"]
        assert second["has_more"] is False
    finally:
        DatabaseConnection.close_all()


def test_database_copy_preserves_instruments_and_refuses_overwrite(tmp_path):
    from scripts.migrate_postgres_to_sqlite import copy_database

    source_path = tmp_path / "source.db"
    target_path = tmp_path / "target.db"
    source = create_engine(f"sqlite:///{source_path}")
    create_all_tables(source)
    with Session(source) as session:
        session.add(Instrument(
            name="NIFTY", broker_symbol="NIFTY", strategy="21EMA",
            monitoring_start_time="09:20", monitoring_end_time="15:00",
            calculated_lot_size=130, execution_mode="LIVE", max_losing_trades_per_day=2,
        ))
        session.commit()
    source.dispose()

    counts = copy_database(f"sqlite:///{source_path}", target_path)

    assert counts["instruments"] == 1
    target = create_engine(f"sqlite:///{target_path}")
    with Session(target) as session:
        instrument = session.query(Instrument).one()
        assert (instrument.name, instrument.strategy, instrument.execution_mode) == ("NIFTY", "21EMA", "LIVE")
        assert instrument.max_losing_trades_per_day == 2
    target.dispose()
    with pytest.raises(FileExistsError):
        copy_database(f"sqlite:///{source_path}", target_path)


def test_database_copy_does_not_publish_when_source_has_unknown_columns(tmp_path):
    from scripts.migrate_postgres_to_sqlite import copy_database

    source_path = tmp_path / "source.db"
    target_path = tmp_path / "target.db"
    source = create_engine(f"sqlite:///{source_path}")
    create_all_tables(source)
    with source.begin() as connection:
        connection.execute(text("ALTER TABLE instruments ADD COLUMN custom_setting VARCHAR(50)"))
    source.dispose()

    with pytest.raises(ValueError, match="custom_setting"):
        copy_database(f"sqlite:///{source_path}", target_path)
    assert not target_path.exists()


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="requires isolated PostgreSQL test database")
def test_postgres_copy_preserves_trade_types_and_ids(tmp_path):
    from core.db_models import OrderSide, Trade, TradeStatus
    from scripts.migrate_postgres_to_sqlite import copy_database

    source_url = os.environ["TEST_POSTGRES_URL"]
    source = create_engine(source_url)
    create_all_tables(source)
    with Session(source) as session:
        session.add(Trade(
            id=42, strategy_name="EMA21", symbol="TESTCE",
            entry_time=datetime(2026, 12, 11, 10, 0), entry_price=Decimal("123.45"),
            entry_qty=130, entry_side=OrderSide.BUY, status=TradeStatus.ENTRY,
        ))
        session.commit()
    source.dispose()

    target_path = tmp_path / "postgres-copy.db"
    counts = copy_database(source_url, target_path)
    assert counts["trades"] == 1
    target = create_engine(f"sqlite:///{target_path}")
    with Session(target) as session:
        trade = session.query(Trade).one()
        assert (trade.id, trade.entry_price, trade.entry_side, trade.status) == (
            42, Decimal("123.45"), OrderSide.BUY, TradeStatus.ENTRY,
        )
    target.dispose()


def test_legacy_instrument_name_constraint_migrates_to_name_strategy_pair():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("""
            CREATE TABLE instruments (
                id INTEGER PRIMARY KEY,
                name VARCHAR(100) NOT NULL,
                broker_symbol VARCHAR(100) NOT NULL,
                strategy VARCHAR(50) NOT NULL,
                monitoring_start_time VARCHAR(5) NOT NULL,
                monitoring_end_time VARCHAR(5) NOT NULL,
                entry_cutoff_time VARCHAR(5),
                lot_size_adjustment FLOAT NOT NULL DEFAULT 1.0,
                calculated_lot_size INTEGER NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'ACTIVE',
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                CONSTRAINT uq_instrument_name UNIQUE (name)
            )
        """))
        connection.execute(text(
            "CREATE UNIQUE INDEX ix_instruments_name ON instruments (name)"
        ))
        connection.execute(text("""
            INSERT INTO instruments (
                id, name, broker_symbol, strategy, monitoring_start_time,
                monitoring_end_time, calculated_lot_size, created_at, updated_at
            ) VALUES (
                1, 'NIFTY', 'NIFTY', '21EMA', '09:15', '15:30', 65,
                '2026-11-23', '2026-11-23'
            )
        """))

    create_all_tables(engine)

    constraints = inspect(engine).get_unique_constraints("instruments")
    assert any(
        constraint["column_names"] == ["name", "strategy"]
        for constraint in constraints
    )
    assert not any(
        constraint["column_names"] == ["name"]
        for constraint in constraints
    )

    with Session(engine) as session:
        session.add(Instrument(
            name="NIFTY",
            broker_symbol="NIFTY",
            strategy="HD",
            monitoring_start_time="09:15",
            monitoring_end_time="15:30",
            calculated_lot_size=65,
        ))
        session.commit()

        session.add(Instrument(
            name="NIFTY",
            broker_symbol="NIFTY",
            strategy="HD",
            monitoring_start_time="09:15",
            monitoring_end_time="15:30",
            calculated_lot_size=65,
        ))
        with pytest.raises(IntegrityError):
            session.commit()
