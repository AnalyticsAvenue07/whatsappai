import os

from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from app.config import settings

_db_url = settings.DATABASE_URL or ""
_engine_kwargs: dict = {"pool_pre_ping": True}

if _db_url.startswith("sqlite"):
    if ":memory:" in _db_url or _db_url in ("sqlite://", "sqlite:///"):
        _engine_kwargs["connect_args"] = {"check_same_thread": False}
    else:
        _engine_kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15}
else:
    # Tuned for FastAPI HTTP threadpool + concurrent background schedulers/workers.
    # Low pool_timeout and Postgres statement_timeout ensure stalled queries fail fast
    # instead of starving /health/ready or the API beyond the 5-10s probe budget.
    _engine_kwargs.update(
        {
            "pool_size": int(os.getenv("DB_POOL_SIZE", "15")),
            "max_overflow": int(os.getenv("DB_MAX_OVERFLOW", "20")),
            "pool_timeout": float(os.getenv("DB_POOL_TIMEOUT", "5")),
            "pool_recycle": int(os.getenv("DB_POOL_RECYCLE", "1800")),
        }
    )
    if "postgresql" in _db_url or "postgres://" in _db_url:
        _connect_timeout = int(os.getenv("DB_CONNECT_TIMEOUT_SECONDS", "5"))
        _statement_timeout_ms = int(os.getenv("DB_STATEMENT_TIMEOUT_MS", "15000"))
        _engine_kwargs["connect_args"] = {
            "connect_timeout": _connect_timeout,
            "options": f"-c statement_timeout={_statement_timeout_ms}",
        }

engine = create_engine(_db_url, **_engine_kwargs)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()