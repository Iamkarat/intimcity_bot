from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).isoformat()


def _key_hash(value: str) -> str:
    return hashlib.sha256(value.strip().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class UserAccess:
    telegram_id: int
    username: str
    phone: str
    role: str
    comment: str
    website: str
    first_seen: str
    membership_verified: bool
    status: str
    access_until: str | None
    quota_total: int
    quota_used: int
    revenue: float

    @property
    def quota_remaining(self) -> int | None:
        if self.status == "legacy":
            return None
        return max(0, self.quota_total - self.quota_used)

    @property
    def is_active(self) -> bool:
        if self.status == "legacy":
            return True
        if self.status != "paid" or not self.access_until:
            return False
        try:
            expires = datetime.fromisoformat(self.access_until)
        except ValueError:
            return False
        return expires > _now() and self.quota_used < self.quota_total


@dataclass(frozen=True)
class ActivationResult:
    ok: bool
    message: str
    access_until: str | None = None
    quota: int = 0


class AccessRepository:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, timeout=15, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._create_schema()
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def close(self) -> None:
        self._db.close()

    def _create_schema(self) -> None:
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                username TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT '',
                comment TEXT NOT NULL DEFAULT '',
                website TEXT NOT NULL DEFAULT '',
                first_seen TEXT NOT NULL,
                membership_verified INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'onboarding',
                access_until TEXT,
                quota_total INTEGER NOT NULL DEFAULT 0,
                quota_used INTEGER NOT NULL DEFAULT 0,
                revenue REAL NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone
            ON users(phone) WHERE phone <> '';

            CREATE TABLE IF NOT EXISTS access_keys (
                key_hash TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                duration_days INTEGER NOT NULL,
                quota INTEGER NOT NULL,
                amount REAL NOT NULL,
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                assigned_to INTEGER,
                used_by INTEGER,
                used_at TEXT
            );

            CREATE TABLE IF NOT EXISTS crm_outbox (
                telegram_id INTEGER PRIMARY KEY,
                attempts INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(telegram_id) REFERENCES users(telegram_id)
                    ON DELETE CASCADE
            );
            """
        )
        key_columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(access_keys)").fetchall()
        }
        if "assigned_to" not in key_columns:
            self._db.execute("ALTER TABLE access_keys ADD COLUMN assigned_to INTEGER")

    def _queue_sync(self, telegram_id: int) -> None:
        self._db.execute(
            """
            INSERT INTO crm_outbox(telegram_id, attempts, updated_at)
            VALUES (?, 0, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET updated_at=excluded.updated_at
            """,
            (telegram_id, _iso()),
        )

    def touch_user(self, telegram_id: int, username: str | None) -> None:
        now = _iso()
        self._db.execute(
            """
            INSERT INTO users(telegram_id, username, first_seen, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                username=excluded.username,
                updated_at=excluded.updated_at
            """,
            (telegram_id, username or "", now, now),
        )

    def get_user(self, telegram_id: int) -> UserAccess | None:
        row = self._db.execute(
            "SELECT * FROM users WHERE telegram_id=?", (telegram_id,)
        ).fetchone()
        if row is None:
            return None
        return UserAccess(
            telegram_id=row["telegram_id"],
            username=row["username"],
            phone=row["phone"],
            role=row["role"],
            comment=row["comment"],
            website=row["website"],
            first_seen=row["first_seen"],
            membership_verified=bool(row["membership_verified"]),
            status=row["status"],
            access_until=row["access_until"],
            quota_total=row["quota_total"],
            quota_used=row["quota_used"],
            revenue=float(row["revenue"]),
        )

    def set_membership_verified(self, telegram_id: int, verified: bool = True) -> None:
        self._db.execute(
            "UPDATE users SET membership_verified=?, updated_at=? WHERE telegram_id=?",
            (int(verified), _iso(), telegram_id),
        )
        self._queue_sync(telegram_id)

    def set_contact(self, telegram_id: int, phone: str) -> bool:
        owner = self._db.execute(
            "SELECT telegram_id FROM users WHERE phone=? AND telegram_id<>?",
            (phone, telegram_id),
        ).fetchone()
        if owner is not None:
            return False
        self._db.execute(
            "UPDATE users SET phone=?, updated_at=? WHERE telegram_id=?",
            (phone, _iso(), telegram_id),
        )
        self._queue_sync(telegram_id)
        return True

    def set_profile(
        self,
        telegram_id: int,
        role: str,
        comment: str = "",
        website: str = "",
    ) -> None:
        self._db.execute(
            """
            UPDATE users SET role=?, comment=?, website=?, updated_at=?
            WHERE telegram_id=?
            """,
            (role, comment, website, _iso(), telegram_id),
        )
        self._queue_sync(telegram_id)

    def add_key(
        self,
        raw_key: str,
        *,
        created_by: int,
        assigned_to: int | None = None,
        amount: float = 50,
        duration_days: int = 30,
        quota: int = 300,
    ) -> bool:
        if (
            not raw_key.strip()
            or duration_days <= 0
            or quota <= 0
            or amount < 0
            or (assigned_to is not None and assigned_to <= 0)
        ):
            return False
        cursor = self._db.execute(
            """
            INSERT OR IGNORE INTO access_keys(
                key_hash, kind, duration_days, quota, amount, created_by,
                created_at, assigned_to
            ) VALUES (?, 'paid', ?, ?, ?, ?, ?, ?)
            """,
            (
                _key_hash(raw_key),
                duration_days,
                quota,
                amount,
                created_by,
                _iso(),
                assigned_to,
            ),
        )
        return cursor.rowcount == 1

    def remove_unused_keys_for_user(self, telegram_id: int) -> int:
        cursor = self._db.execute(
            """
            DELETE FROM access_keys
            WHERE assigned_to=? AND used_by IS NULL
            """,
            (telegram_id,),
        )
        return int(cursor.rowcount)

    def activate_key(self, telegram_id: int, raw_key: str) -> ActivationResult:
        user = self.get_user(telegram_id)
        if user is None or not user.phone:
            return ActivationResult(False, "Сначала отправьте свой контакт.")
        key_hash = _key_hash(raw_key)
        self._db.execute("BEGIN IMMEDIATE")
        try:
            row = self._db.execute(
                "SELECT * FROM access_keys WHERE key_hash=?", (key_hash,)
            ).fetchone()
            if row is None:
                self._db.execute("ROLLBACK")
                return ActivationResult(False, "Ключ не найден.")
            if (
                row["assigned_to"] is not None
                and int(row["assigned_to"]) != telegram_id
            ):
                self._db.execute("ROLLBACK")
                return ActivationResult(
                    False,
                    "Этот ключ выпущен для другого пользователя.",
                )
            if row["used_by"] is not None:
                self._db.execute("ROLLBACK")
                return ActivationResult(False, "Этот ключ уже использован.")
            expires = _now() + timedelta(days=int(row["duration_days"]))
            now = _iso()
            self._db.execute(
                "UPDATE access_keys SET used_by=?, used_at=? WHERE key_hash=?",
                (telegram_id, now, key_hash),
            )
            self._db.execute(
                """
                UPDATE users SET status='paid', access_until=?,
                    quota_total=?, quota_used=0, revenue=revenue+?, updated_at=?
                WHERE telegram_id=?
                """,
                (
                    _iso(expires),
                    int(row["quota"]),
                    float(row["amount"]),
                    now,
                    telegram_id,
                ),
            )
            self._db.execute("COMMIT")
        except Exception:
            self._db.execute("ROLLBACK")
            raise
        self._queue_sync(telegram_id)
        return ActivationResult(
            True,
            "Ключ активирован.",
            access_until=_iso(expires),
            quota=int(row["quota"]),
        )

    def consume_request(self, telegram_id: int) -> bool:
        user = self.get_user(telegram_id)
        if user is None or not user.is_active:
            return False
        if user.status == "legacy":
            self._db.execute(
                "UPDATE users SET quota_used=quota_used+1, updated_at=? WHERE telegram_id=?",
                (_iso(), telegram_id),
            )
        else:
            cursor = self._db.execute(
                """
                UPDATE users SET quota_used=quota_used+1, updated_at=?
                WHERE telegram_id=? AND quota_used < quota_total
                """,
                (_iso(), telegram_id),
            )
            if cursor.rowcount != 1:
                return False
        self._queue_sync(telegram_id)
        return True

    def revoke(self, telegram_id: int) -> bool:
        cursor = self._db.execute(
            """
            UPDATE users SET status='revoked', access_until=NULL, updated_at=?
            WHERE telegram_id=?
            """,
            (_iso(), telegram_id),
        )
        if cursor.rowcount:
            self._queue_sync(telegram_id)
        return bool(cursor.rowcount)

    def import_legacy(self, path: Path) -> int:
        if not path.exists():
            return 0
        try:
            values = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return 0
        count = 0
        for value in values if isinstance(values, list) else []:
            if not isinstance(value, int):
                continue
            now = _iso()
            cursor = self._db.execute(
                """
                INSERT OR IGNORE INTO users(
                    telegram_id, first_seen, status, membership_verified, updated_at
                ) VALUES (?, ?, 'legacy', 1, ?)
                """,
                (value, now, now),
            )
            count += cursor.rowcount
        return count

    def pending_sync_users(self, limit: int = 50) -> list[UserAccess]:
        rows = self._db.execute(
            """
            SELECT u.* FROM users u
            JOIN crm_outbox o ON o.telegram_id=u.telegram_id
            ORDER BY o.updated_at LIMIT ?
            """,
            (limit,),
        ).fetchall()
        users: list[UserAccess] = []
        for row in rows:
            user = self.get_user(int(row["telegram_id"]))
            if user is not None:
                users.append(user)
        return users

    def mark_synced(self, telegram_id: int) -> None:
        self._db.execute("DELETE FROM crm_outbox WHERE telegram_id=?", (telegram_id,))

    def mark_sync_failed(self, telegram_id: int) -> None:
        self._db.execute(
            """
            UPDATE crm_outbox SET attempts=attempts+1, updated_at=?
            WHERE telegram_id=?
            """,
            (_iso(), telegram_id),
        )
