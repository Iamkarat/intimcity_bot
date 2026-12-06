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
    video_note_file_id: str = ""
    application_anchors: str = ""
    plan: str = ""
    billing_owner_id: int | None = None
    promo_used: bool = False

    @property
    def quota_remaining(self) -> int | None:
        if self.status == "legacy":
            return None
        return max(0, self.quota_total - self.quota_used)

    @property
    def is_active(self) -> bool:
        if self.status == "legacy":
            return True
        if self.status != "paid":
            return False
        if self.billing_owner_id:
            return True
        if self.plan and not self.access_until:
            return self.quota_used < self.quota_total
        if not self.access_until:
            return False
        try:
            expires = datetime.fromisoformat(self.access_until)
        except ValueError:
            return False
        return expires > _now() and self.quota_used < self.quota_total


@dataclass(frozen=True)
class WaitingItem:
    id: int
    telegram_id: int
    chat_id: int
    message_text: str
    parse_mode: str
    report_json: str
    created_at: str
    remind_at: str
    reminded_at: str | None
    resolved_at: str | None


@dataclass(frozen=True)
class ActivationResult:
    ok: bool
    message: str
    access_until: str | None = None
    quota: int = 0
    plan: str = ""
    shared: bool = False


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
                plan TEXT NOT NULL DEFAULT '',
                billing_owner_id INTEGER,
                promo_used INTEGER NOT NULL DEFAULT 0,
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
                used_at TEXT,
                plan TEXT NOT NULL DEFAULT '',
                pool_owner INTEGER
            );

            CREATE TABLE IF NOT EXISTS crm_outbox (
                telegram_id INTEGER PRIMARY KEY,
                attempts INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(telegram_id) REFERENCES users(telegram_id)
                    ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS waiting_list (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL,
                message_text TEXT NOT NULL,
                parse_mode TEXT NOT NULL DEFAULT '',
                report_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                remind_at TEXT NOT NULL,
                reminded_at TEXT,
                resolved_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_waiting_open
            ON waiting_list(telegram_id, remind_at)
            WHERE resolved_at IS NULL;

            CREATE TABLE IF NOT EXISTS check_claims (
                telegram_id INTEGER NOT NULL,
                dedupe_key TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (telegram_id, dedupe_key)
            );
            """
        )
        key_columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(access_keys)").fetchall()
        }
        if "assigned_to" not in key_columns:
            self._db.execute("ALTER TABLE access_keys ADD COLUMN assigned_to INTEGER")
        if "plan" not in key_columns:
            self._db.execute(
                "ALTER TABLE access_keys ADD COLUMN plan TEXT NOT NULL DEFAULT ''"
            )
        if "pool_owner" not in key_columns:
            self._db.execute("ALTER TABLE access_keys ADD COLUMN pool_owner INTEGER")
        user_columns = {
            str(row["name"])
            for row in self._db.execute("PRAGMA table_info(users)").fetchall()
        }
        if "video_note_file_id" not in user_columns:
            self._db.execute(
                "ALTER TABLE users ADD COLUMN video_note_file_id TEXT NOT NULL DEFAULT ''"
            )
        if "application_anchors" not in user_columns:
            self._db.execute(
                "ALTER TABLE users ADD COLUMN application_anchors TEXT NOT NULL DEFAULT ''"
            )
        if "plan" not in user_columns:
            self._db.execute(
                "ALTER TABLE users ADD COLUMN plan TEXT NOT NULL DEFAULT ''"
            )
        if "billing_owner_id" not in user_columns:
            self._db.execute("ALTER TABLE users ADD COLUMN billing_owner_id INTEGER")
        if "promo_used" not in user_columns:
            self._db.execute(
                "ALTER TABLE users ADD COLUMN promo_used INTEGER NOT NULL DEFAULT 0"
            )

    def queue_sheet_refresh(self) -> None:
        rows = self._db.execute(
            "SELECT telegram_id FROM users WHERE phone <> ''"
        ).fetchall()
        for row in rows:
            self._queue_sync(int(row["telegram_id"]))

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
            video_note_file_id=str(row["video_note_file_id"] or ""),
            application_anchors=str(row["application_anchors"] or ""),
            plan=str(row["plan"] or ""),
            billing_owner_id=(
                int(row["billing_owner_id"]) if row["billing_owner_id"] else None
            ),
            promo_used=bool(row["promo_used"]),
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

    def set_role(self, telegram_id: int, role: str) -> None:
        self._db.execute(
            "UPDATE users SET role=?, updated_at=? WHERE telegram_id=?",
            (role, _iso(), telegram_id),
        )
        self._queue_sync(telegram_id)

    def set_video_note(self, telegram_id: int, file_id: str) -> None:
        self._db.execute(
            "UPDATE users SET video_note_file_id=?, updated_at=? WHERE telegram_id=?",
            (file_id, _iso(), telegram_id),
        )

    def set_application_anchors(
        self,
        telegram_id: int,
        anchors: list[tuple[int, int]],
    ) -> None:
        self._db.execute(
            "UPDATE users SET application_anchors=?, updated_at=? WHERE telegram_id=?",
            (json.dumps(anchors), _iso(), telegram_id),
        )

    def application_anchors_for(self, telegram_id: int) -> list[tuple[int, int]]:
        access = self.get_user(telegram_id)
        if access is None or not access.application_anchors:
            return []
        try:
            raw = json.loads(access.application_anchors)
        except (TypeError, ValueError):
            return []
        anchors: list[tuple[int, int]] = []
        for item in raw:
            if (
                isinstance(item, list)
                and len(item) == 2
                and isinstance(item[0], int)
                and isinstance(item[1], int)
            ):
                anchors.append((item[0], item[1]))
        return anchors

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

    def promo_allowed(self, telegram_id: int) -> bool:
        user = self.get_user(telegram_id)
        if user is None:
            return False
        if user.promo_used or user.plan:
            return False
        return user.status not in {"paid", "legacy", "revoked"}

    def billing_account(self, telegram_id: int) -> UserAccess | None:
        user = self.get_user(telegram_id)
        if user is None:
            return None
        if user.billing_owner_id:
            owner = self.get_user(user.billing_owner_id)
            if owner is not None:
                return owner
        return user

    def business_member_count(self, owner_id: int) -> int:
        row = self._db.execute(
            """
            SELECT COUNT(*) AS total FROM users
            WHERE telegram_id=? OR billing_owner_id=?
            """,
            (owner_id, owner_id),
        ).fetchone()
        return int(row["total"]) if row is not None else 0

    def add_key(
        self,
        raw_key: str,
        *,
        created_by: int,
        assigned_to: int | None = None,
        amount: float = 50,
        duration_days: int = 30,
        quota: int = 300,
        plan: str = "",
        pool_owner: int | None = None,
    ) -> bool:
        plan = plan.strip().upper()
        if plan and plan not in {"PROMO", "LITE", "PRO", "BUSINESS"}:
            return False
        open_ended = bool(plan) and duration_days == 0
        if (
            not raw_key.strip()
            or amount < 0
            or (duration_days <= 0 and not open_ended)
            or (quota <= 0 and pool_owner is None)
            or quota < 0
            or (assigned_to is not None and assigned_to <= 0)
            or (pool_owner is not None and (plan != "BUSINESS" or pool_owner <= 0))
        ):
            return False
        cursor = self._db.execute(
            """
            INSERT OR IGNORE INTO access_keys(
                key_hash, kind, duration_days, quota, amount, created_by,
                created_at, assigned_to, plan, pool_owner
            ) VALUES (?, 'paid', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _key_hash(raw_key),
                duration_days,
                quota,
                amount,
                created_by,
                _iso(),
                assigned_to,
                plan,
                pool_owner,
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
            plan = str(row["plan"] or "")
            pool_owner = int(row["pool_owner"]) if row["pool_owner"] else None
            if plan == "BUSINESS" and user.role != "agency":
                self._db.execute("ROLLBACK")
                return ActivationResult(
                    False,
                    "Тариф BUSINESS доступен только агентствам.",
                )
            if plan == "PROMO" and not self.promo_allowed(telegram_id):
                self._db.execute("ROLLBACK")
                return ActivationResult(
                    False,
                    "PROMO можно активировать один раз и только новому пользователю.",
                )
            now = _iso()
            duration_days = int(row["duration_days"])
            access_until = (
                _iso(_now() + timedelta(days=duration_days))
                if duration_days > 0
                else None
            )
            shared = False
            granted_quota = int(row["quota"])
            if pool_owner is not None:
                owner = self.get_user(pool_owner)
                if (
                    owner is None
                    or owner.plan != "BUSINESS"
                    or owner.status != "paid"
                    or owner.billing_owner_id
                ):
                    self._db.execute("ROLLBACK")
                    return ActivationResult(
                        False,
                        "Основной аккаунт BUSINESS не найден.",
                    )
                if pool_owner == telegram_id:
                    self._db.execute("ROLLBACK")
                    return ActivationResult(
                        False,
                        "Этот ключ подключает дополнительный аккаунт, не основной.",
                    )
                already_linked = user.billing_owner_id == pool_owner
                if not already_linked and self.business_member_count(pool_owner) >= 10:
                    self._db.execute("ROLLBACK")
                    return ActivationResult(
                        False,
                        "В тарифе BUSINESS уже 10 аккаунтов.",
                    )
                shared = True
                granted_quota = owner.quota_total
                self._db.execute(
                    "UPDATE access_keys SET used_by=?, used_at=? WHERE key_hash=?",
                    (telegram_id, now, key_hash),
                )
                self._db.execute(
                    """
                    UPDATE users SET status='paid', access_until=NULL, plan='BUSINESS',
                        billing_owner_id=?, quota_total=0, quota_used=0, updated_at=?
                    WHERE telegram_id=?
                    """,
                    (pool_owner, now, telegram_id),
                )
            else:
                self._db.execute(
                    "UPDATE access_keys SET used_by=?, used_at=? WHERE key_hash=?",
                    (telegram_id, now, key_hash),
                )
                self._db.execute(
                    """
                    UPDATE users SET status='paid', access_until=?,
                        quota_total=?, quota_used=0, revenue=revenue+?,
                        plan=?, billing_owner_id=NULL,
                        promo_used=CASE WHEN ? = 'PROMO' THEN 1 ELSE promo_used END,
                        updated_at=?
                    WHERE telegram_id=?
                    """,
                    (
                        access_until,
                        granted_quota,
                        float(row["amount"]),
                        plan,
                        plan,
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
            access_until=access_until,
            quota=granted_quota,
            plan=plan,
            shared=shared,
        )

    def has_request(self, telegram_id: int) -> bool:
        account = self.billing_account(telegram_id)
        if account is None or not account.is_active:
            return False
        if account.quota_remaining is None:
            return True
        return account.quota_remaining > 0

    def claim_check(self, telegram_id: int, dedupe_key: str) -> bool:
        """False when this Telegram update already produced a check result."""
        row = self._db.execute(
            """
            SELECT status FROM check_claims
            WHERE telegram_id=? AND dedupe_key=?
            """,
            (telegram_id, dedupe_key),
        ).fetchone()
        if row is not None and row["status"] == "done":
            return False
        now = _iso()
        self._db.execute(
            """
            INSERT INTO check_claims(telegram_id, dedupe_key, status, created_at)
            VALUES (?, ?, 'started', ?)
            ON CONFLICT(telegram_id, dedupe_key) DO UPDATE SET
                status='started',
                created_at=excluded.created_at
            WHERE check_claims.status <> 'done'
            """,
            (telegram_id, dedupe_key, now),
        )
        return True

    def finish_check(self, telegram_id: int, dedupe_key: str) -> None:
        self._db.execute(
            """
            INSERT INTO check_claims(telegram_id, dedupe_key, status, created_at)
            VALUES (?, ?, 'done', ?)
            ON CONFLICT(telegram_id, dedupe_key) DO UPDATE SET status='done'
            """,
            (telegram_id, dedupe_key, _iso()),
        )

    def consume_request(self, telegram_id: int) -> bool:
        account = self.billing_account(telegram_id)
        if account is None or not account.is_active:
            return False
        payer_id = account.telegram_id
        if account.status == "legacy":
            self._db.execute(
                "UPDATE users SET quota_used=quota_used+1, updated_at=? WHERE telegram_id=?",
                (_iso(), payer_id),
            )
        else:
            cursor = self._db.execute(
                """
                UPDATE users SET quota_used=quota_used+1, updated_at=?
                WHERE telegram_id=? AND quota_used < quota_total
                """,
                (_iso(), payer_id),
            )
            if cursor.rowcount != 1:
                return False
        self._queue_sync(payer_id)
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

    def add_waiting_item(
        self,
        telegram_id: int,
        chat_id: int,
        message_text: str,
        report_json: str,
        parse_mode: str = "",
        *,
        remind_at: datetime | None = None,
    ) -> int:
        created = _now()
        due = remind_at or (created + timedelta(hours=3))
        cursor = self._db.execute(
            """
            INSERT INTO waiting_list(
                telegram_id, chat_id, message_text, parse_mode, report_json,
                created_at, remind_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                telegram_id,
                chat_id,
                message_text,
                parse_mode,
                report_json,
                _iso(created),
                _iso(due),
            ),
        )
        return int(cursor.lastrowid)

    def update_waiting_report(self, item_id: int, report_json: str) -> None:
        self._db.execute(
            """
            UPDATE waiting_list SET report_json=?
            WHERE id=? AND resolved_at IS NULL
            """,
            (report_json, item_id),
        )

    def resolve_waiting_item(self, item_id: int) -> None:
        self._db.execute(
            """
            UPDATE waiting_list SET resolved_at=?
            WHERE id=? AND resolved_at IS NULL
            """,
            (_iso(), item_id),
        )

    def reopen_waiting_item(self, item_id: int) -> None:
        self._db.execute(
            "UPDATE waiting_list SET resolved_at=NULL WHERE id=?",
            (item_id,),
        )

    def _waiting_item(self, row: sqlite3.Row) -> WaitingItem:
        return WaitingItem(
            id=int(row["id"]),
            telegram_id=int(row["telegram_id"]),
            chat_id=int(row["chat_id"]),
            message_text=row["message_text"],
            parse_mode=row["parse_mode"],
            report_json=row["report_json"],
            created_at=row["created_at"],
            remind_at=row["remind_at"],
            reminded_at=row["reminded_at"],
            resolved_at=row["resolved_at"],
        )

    def open_waiting_items(self, telegram_id: int) -> list[WaitingItem]:
        rows = self._db.execute(
            """
            SELECT * FROM waiting_list
            WHERE telegram_id=? AND resolved_at IS NULL
            ORDER BY id
            """,
            (telegram_id,),
        ).fetchall()
        return [self._waiting_item(row) for row in rows]

    def waiting_blocks(self, telegram_id: int) -> list[WaitingItem]:
        """All open contacts once any of them is due for a reminder."""
        items = self.open_waiting_items(telegram_id)
        now = _now()
        for item in items:
            try:
                due = datetime.fromisoformat(item.remind_at)
            except ValueError:
                continue
            if due <= now:
                return items
        return []

    def due_unreminded_waiting_items(self) -> list[WaitingItem]:
        rows = self._db.execute(
            """
            SELECT * FROM waiting_list
            WHERE resolved_at IS NULL
              AND reminded_at IS NULL
              AND remind_at <= ?
            ORDER BY telegram_id, id
            """,
            (_iso(),),
        ).fetchall()
        return [self._waiting_item(row) for row in rows]

    def mark_waiting_reminded(self, item_ids: list[int]) -> None:
        now = _iso()
        for item_id in item_ids:
            self._db.execute(
                """
                UPDATE waiting_list SET reminded_at=?
                WHERE id=? AND reminded_at IS NULL
                """,
                (now, item_id),
            )

    def mark_sync_failed(self, telegram_id: int) -> None:
        self._db.execute(
            """
            UPDATE crm_outbox SET attempts=attempts+1, updated_at=?
            WHERE telegram_id=?
            """,
            (_iso(), telegram_id),
        )
