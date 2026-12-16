"""
Database connection and session management.
Handles SQLAlchemy connection pooling and session lifecycle.
"""

import os
import fcntl
from pathlib import Path
from typing import Optional
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker, Session
from sqlalchemy.pool import QueuePool, StaticPool
import logging

logger = logging.getLogger(__name__)


class DatabaseConnection:
    """Manages database connection and session creation"""
    
    _engine = None
    _session_factory = None
    
    @classmethod
    def initialize(
        cls,
        db_url: Optional[str] = None,
        pool_size: int = 10,
        max_overflow: int = 20,
        echo: bool = False
    ):
        """
        Initialize database connection
        
        Args:
            db_url: SQLAlchemy connection string (uses DB_URL env if not provided)
            pool_size: Number of connections to maintain
            max_overflow: Additional connections allowed when pool exhausted
            echo: Print SQL queries if True
        """
        if cls._engine is not None:
            logger.warning("Database already initialized")
            return
        
        # Use provided URL or fall back to environment variable
        connection_url = db_url or os.getenv("DB_URL")
        
        if not connection_url:
            raise ValueError(
                "Database URL not provided. Set DB_URL environment variable or pass db_url parameter"
            )
        
        try:
            parsed_url = make_url(connection_url)
            if parsed_url.get_backend_name() == "sqlite":
                database = parsed_url.database
                in_memory = not database or database == ":memory:"
                if not in_memory:
                    Path(database).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
                options = {"connect_args": {"check_same_thread": False, "timeout": 30}, "echo": echo}
                if in_memory:
                    options["poolclass"] = StaticPool
                cls._engine = create_engine(connection_url, **options)

                @event.listens_for(cls._engine, "connect")
                def configure_sqlite(dbapi_connection, _connection_record):
                    cursor = dbapi_connection.cursor()
                    try:
                        cursor.execute("PRAGMA busy_timeout=30000")
                        cursor.execute("PRAGMA foreign_keys=ON")
                        if not in_memory:
                            cursor.execute("PRAGMA journal_mode=WAL")
                    finally:
                        cursor.close()
            else:
                cls._engine = create_engine(
                    connection_url,
                    poolclass=QueuePool,
                    pool_size=pool_size,
                    max_overflow=max_overflow,
                    echo=echo,
                    pool_pre_ping=True,
                    pool_recycle=3600,
                )
            
            # Test connection
            with cls._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            
            cls._session_factory = sessionmaker(bind=cls._engine, expire_on_commit=False)
            logger.info(f"✅ Database initialized: {connection_url.split('@')[1] if '@' in connection_url else 'connected'}")
            
        except Exception as e:
            logger.error(f"❌ Failed to initialize database: {str(e)}")
            cls._engine = None
            cls._session_factory = None
            raise

    @classmethod
    def get_session(cls) -> Session:
        """Get a new database session"""
        if cls._session_factory is None:
            db_url = os.getenv("DB_URL", "sqlite:///data/trading.db")
            parsed_url = make_url(db_url)
            database = parsed_url.database
            if (
                parsed_url.get_backend_name() == "sqlite"
                and database not in (None, "", ":memory:")
                and not Path(database).expanduser().is_file()
            ):
                raise RuntimeError("Database not initialized: existing SQLite file is unavailable")
            from core.db_sync import _ready

            _ready()
        if cls._session_factory is None:
            raise RuntimeError("Database not initialized. Call DatabaseConnection.initialize() first")
        return cls._session_factory()

    @classmethod
    def get_engine(cls):
        """Get SQLAlchemy engine"""
        if cls._engine is None:
            raise RuntimeError("Database not initialized. Call DatabaseConnection.initialize() first")
        return cls._engine

    @classmethod
    def close_all(cls):
        """Close all database connections"""
        if cls._engine is not None:
            cls._engine.dispose()
            cls._engine = None
            cls._session_factory = None
            logger.info("Database connections closed")

    @classmethod
    def is_initialized(cls) -> bool:
        """Check if database is initialized"""
        return cls._engine is not None and cls._session_factory is not None


# Context manager for sessions
class DatabaseSession:
    """Context manager for database sessions"""
    
    def __init__(self):
        self.session: Optional[Session] = None
    
    def __enter__(self) -> Session:
        self.session = DatabaseConnection.get_session()
        return self.session
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        if self.session:
            if exc_type:
                self.session.rollback()
            else:
                self.session.commit()
            self.session.close()


def init_db_connection():
    """Initialize database connection (call this at application startup)"""
    from core.db_models import create_all_tables
    
    db_url = os.getenv(
        "DB_URL",
        "sqlite:///data/trading.db"
    )
    
    def initialize_schema():
        try:
            DatabaseConnection.initialize(db_url=db_url)
            create_all_tables(DatabaseConnection.get_engine())
        except Exception:
            DatabaseConnection.close_all()
            raise

    parsed_url = make_url(db_url)
    if parsed_url.get_backend_name() == "sqlite" and parsed_url.database not in (None, "", ":memory:"):
        database_path = Path(parsed_url.database).expanduser().resolve()
        require_existing = os.getenv("SQLITE_REQUIRE_EXISTING", "").lower() in {"1", "true", "yes"}
        allow_create = os.getenv("SQLITE_ALLOW_CREATE", "").lower() in {"1", "true", "yes"}
        if require_existing and not allow_create and not database_path.is_file():
            raise RuntimeError(f"Required existing SQLite database is unavailable: {database_path}")
        database_path.parent.mkdir(parents=True, exist_ok=True)
        with Path(f"{database_path}.init.lock").open("a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            initialize_schema()
    else:
        initialize_schema()


if __name__ == "__main__":
    # Test connection
    init_db_connection()
    
    with DatabaseSession() as session:
        result = session.execute(text("SELECT 1"))
        print(f"✅ Test query passed: {result.scalar()}")
