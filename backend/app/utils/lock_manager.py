import logging
import asyncio
from datetime import datetime, timedelta, timezone
from sqlalchemy import text
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from app import models

logger = logging.getLogger(__name__)

class DBLockManager:
    """
    Database-based locking manager.
    Provides distributed locking without Redis using PostgreSQL advisory locks
    and time-expiring table-based locks (JobLocks) as a fallback/portable mechanism.
    """

    @staticmethod
    def acquire_advisory_lock_xact(db: Session, lock_key: str) -> bool:
        """
        Acquire a transaction-level PostgreSQL advisory lock.
        Automatically released when the current database transaction commits or rolls back.
        Uses hashtext to convert the string lock_key to a 64-bit integer.
        Returns True on success, False if already locked by another transaction.
        """
        try:
            # check if pg_try_advisory_xact_lock is supported (PostgreSQL only)
            if db.bind and "postgresql" in str(db.bind.url):
                res = db.execute(
                    text("SELECT pg_try_advisory_xact_lock(hashtext(:lock_key))"),
                    {"lock_key": lock_key}
                ).scalar()
                return bool(res)
        except Exception as e:
            logger.warning(f"Advisory lock failed (falling back to table lock): {e}")
        return False

    @staticmethod
    def _clean_expired_job_locks(db: Session, ttl_seconds: int = 60) -> None:
        """Helper to clear locks that have exceeded their TTL."""
        try:
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=ttl_seconds)
            db.query(models.JobLock).filter(models.JobLock.acquired_at < cutoff).delete()
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning(f"Failed to clear expired job locks: {e}")

    @classmethod
    async def acquire_job_lock(
        cls,
        db: Session,
        lock_key: str,
        ttl_seconds: int = 60,
        timeout_seconds: int = 10
    ) -> bool:
        """
        Acquire a row-based lock in the database.
        Cleans up expired locks first. Retries at intervals if locked, up to timeout_seconds.
        """
        cls._clean_expired_job_locks(db, ttl_seconds)

        start_time = datetime.now(timezone.utc)
        elapsed = 0.0
        retries = 0

        while True:
            # Try PostgreSQL advisory lock first if transaction-level scope is acceptable
            if cls.acquire_advisory_lock_xact(db, lock_key):
                # Also persist row in JobLock for cross-transaction visibility and arbiter checks
                try:
                    exists = db.query(models.JobLock).filter(models.JobLock.lock_key == lock_key).first()
                    if not exists:
                        db_lock = models.JobLock(
                            lock_key=lock_key,
                            acquired_at=datetime.now(timezone.utc),
                            expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
                        )
                        db.add(db_lock)
                        db.commit()
                except Exception:
                    db.rollback()
                lock_wait_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
                logger.info(f"Acquired pg_advisory_xact_lock for key: {lock_key} | lock_wait_ms={lock_wait_ms} | contention={retries > 0}")
                return True

            # Fallback to table-based locking (independent of transaction scope)
            try:
                # Direct check if exists first to avoid unnecessary transaction rollbacks
                exists = db.query(models.JobLock).filter(models.JobLock.lock_key == lock_key).first()
                if not exists:
                    db_lock = models.JobLock(
                        lock_key=lock_key,
                        acquired_at=datetime.now(timezone.utc),
                        expires_at=datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
                    )
                    db.add(db_lock)
                    db.commit()
                    lock_wait_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
                    logger.info(f"Acquired table-based JobLock for key: {lock_key} | lock_wait_ms={lock_wait_ms} | contention={retries > 0}")
                    return True
            except IntegrityError:
                db.rollback()
            except Exception as e:
                db.rollback()
                logger.warning(f"Failed table-based lock attempt for key {lock_key}: {e}")

            elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
            if elapsed >= timeout_seconds:
                break

            # Sleep and retry
            retries += 1
            await asyncio.sleep(0.5)
            elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
            
            # Recheck and clean expired job locks periodically during retry
            cls._clean_expired_job_locks(db, ttl_seconds)

        lock_wait_ms = int((datetime.now(timezone.utc) - start_time).total_seconds() * 1000)
        logger.warning(f"Failed to acquire database lock for key: {lock_key} after {timeout_seconds}s | lock_wait_ms={lock_wait_ms} | retries={retries}")
        return False


    @classmethod
    def release_job_lock(cls, db: Session, lock_key: str) -> None:
        """
        Release the table-based job lock.
        Advisory locks are automatically released by the transaction rollback/commit.
        """
        try:
            db.query(models.JobLock).filter(models.JobLock.lock_key == lock_key).delete()
            db.commit()
            logger.info(f"Released table-based JobLock for key: {lock_key}")
        except Exception as e:
            db.rollback()
            logger.warning(f"Failed to release lock {lock_key}: {e}")

    @classmethod
    def is_locked(cls, db: Session, lock_key: str, ttl_seconds: int = 60) -> bool:
        """
        Check if lock_key is currently held (active JobLock within TTL or active advisory lock).
        """
        try:
            # 1. Check table lock
            cutoff = datetime.now(timezone.utc) - timedelta(seconds=ttl_seconds)
            lock = db.query(models.JobLock).filter(
                models.JobLock.lock_key == lock_key,
                models.JobLock.acquired_at >= cutoff
            ).first()
            if lock is not None:
                return True

            # 2. Check PostgreSQL advisory lock if connected to PostgreSQL
            if db.bind and "postgresql" in str(db.bind.url):
                res = db.execute(
                    text("SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND objid = (hashtext(:lock_key)::bigint & 4294967295) LIMIT 1"),
                    {"lock_key": lock_key}
                ).scalar()
                if bool(res):
                    return True

            return False
        except Exception as e:
            logger.warning(f"Error checking job lock status for {lock_key}: {e}")
            return False
