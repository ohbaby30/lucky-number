from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from lottery import get_lottery, validate_selection
from security import hash_password, verify_password


PAGE_SIZE = 50
HISTORY_RETENTION = timedelta(hours=240)
USER_ACTIVITY_REFRESH_INTERVAL = timedelta(hours=24)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _now_iso() -> str:
    return _now().isoformat()


def _normalize_iso(value: str | None) -> str:
    if not value:
        return _now_iso()
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


class Database:
    def __init__(self, path: Path, config) -> None:
        self.path = Path(path)
        self.config = config
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()
        self._ensure_admin()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 30000")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextlib.contextmanager
    def _autocommit_connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 30000")
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        return row is not None

    def _recover_orphaned_migration(self) -> None:
        with self._autocommit_connect() as connection:
            if self._table_exists(connection, "recommendations") or not self._table_exists(
                connection, "recommendations_new"
            ):
                return
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("ALTER TABLE recommendations_new RENAME TO recommendations")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS recommendations_user_idx ON recommendations(user_id, created_at)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS recommendations_created_idx ON recommendations(created_at)"
                )
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def _init_schema(self) -> None:
        with self._lock:
            self._recover_orphaned_migration()
            with self._connect() as connection:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS users (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                        nickname TEXT NOT NULL,
                        password_hash TEXT NOT NULL,
                        role TEXT NOT NULL DEFAULT 'user',
                        created_at TEXT NOT NULL,
                        last_active_at TEXT NOT NULL DEFAULT ''
                    );
                    CREATE TABLE IF NOT EXISTS recommendations (
                        id TEXT PRIMARY KEY,
                        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                        guest_label TEXT NOT NULL DEFAULT '',
                        lottery TEXT NOT NULL,
                        play_type TEXT NOT NULL,
                        selection_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS recommendations_user_idx
                        ON recommendations(user_id, created_at);
                    CREATE INDEX IF NOT EXISTS recommendations_created_idx
                        ON recommendations(created_at);
                    CREATE TABLE IF NOT EXISTS rate_events (
                        event_key TEXT NOT NULL,
                        created_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS rate_events_idx ON rate_events(event_key, created_at);
                    CREATE INDEX IF NOT EXISTS rate_events_created_idx ON rate_events(created_at);
                    """
                )
                connection.execute("BEGIN IMMEDIATE")
                user_columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)")}
                if "last_active_at" not in user_columns:
                    connection.execute("ALTER TABLE users ADD COLUMN last_active_at TEXT NOT NULL DEFAULT ''")
                    connection.execute("UPDATE users SET last_active_at = ? WHERE last_active_at = ''", (_now_iso(),))
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS users_role_active_idx ON users(role, last_active_at)"
                )
            self._migrate_recommendations()

    def _migrate_recommendations(self) -> None:
        with self._autocommit_connect() as connection:
            columns = {
                row["name"]: row
                for row in connection.execute("PRAGMA table_info(recommendations)").fetchall()
            }
            needs_nullable_user = columns.get("user_id") is not None and columns["user_id"]["notnull"] == 1
            needs_guest_label = "guest_label" not in columns
            needs_migration = needs_nullable_user or needs_guest_label
            has_temp = self._table_exists(connection, "recommendations_new")
            if not needs_migration:
                if has_temp:
                    raise RuntimeError("检测到残留表 recommendations_new 与正式表 recommendations 并存，请先核对两边数据后再启动")
                return
            if has_temp:
                has_unique_temp = connection.execute(
                    "SELECT 1 FROM recommendations_new WHERE id NOT IN (SELECT id FROM recommendations) LIMIT 1"
                ).fetchone()
                if has_unique_temp is not None:
                    raise RuntimeError("检测到残留表 recommendations_new 含独有历史记录，请先核对两边数据后再启动")
            guest_expr = "COALESCE(guest_label, '')" if "guest_label" in columns else "''"
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute("DROP TABLE IF EXISTS recommendations_new")
                connection.execute(
                    """
                    CREATE TABLE recommendations_new (
                        id TEXT PRIMARY KEY,
                        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                        guest_label TEXT NOT NULL DEFAULT '',
                        lottery TEXT NOT NULL,
                        play_type TEXT NOT NULL,
                        selection_json TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    f"""
                    INSERT INTO recommendations_new
                        (id, user_id, guest_label, lottery, play_type, selection_json, created_at)
                    SELECT id, user_id, {guest_expr}, lottery, play_type, selection_json, created_at
                    FROM recommendations
                    """
                )
                connection.execute("DROP TABLE recommendations")
                connection.execute("ALTER TABLE recommendations_new RENAME TO recommendations")
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS recommendations_user_idx ON recommendations(user_id, created_at)"
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS recommendations_created_idx ON recommendations(created_at)"
                )
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def _ensure_admin(self) -> None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT id, password_hash, role FROM users WHERE username = ?",
                (self.config.admin_username,),
            ).fetchone()
            if self.config.admin_password and row and row["role"] not in {"admin", "inactive_admin"}:
                raise ValueError("管理员用户名与已有普通账号冲突，请另选管理员用户名")
            # Keep former identities and their records. Reactivation always rotates the hash
            # so a prior session cannot revive, even if the self.config.admin_password was reused.
            active_id = row["id"] if self.config.admin_password and row else None
            connection.execute(
                "UPDATE users SET role = 'inactive_admin' WHERE role = 'admin' AND id IS NOT ?",
                (active_id,),
            )
            if not self.config.admin_password:
                return
            if row is None:
                now = _now_iso()
                connection.execute(
                    """INSERT INTO users(username, nickname, password_hash, role, created_at, last_active_at)
                       VALUES (?, '管理员', ?, 'admin', ?, ?)""",
                    (self.config.admin_username, hash_password(self.config.admin_password), now, now),
                )
            elif row["role"] != "admin" or not verify_password(self.config.admin_password, row["password_hash"]):
                connection.execute(
                    "UPDATE users SET password_hash = ?, role = 'admin' WHERE id = ?",
                    (hash_password(self.config.admin_password), row["id"]),
                )

    def can_sign_in(self, user) -> bool:
        return user["role"] == "user" or (
            user["role"] == "admin" and bool(self.config.admin_password)
            and user["username"].lower() == self.config.admin_username.lower()
        )

    def ping(self) -> bool:
        required_tables = ("users", "recommendations", "rate_events")
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('users', 'recommendations', 'rate_events')"
            ).fetchall()
            existing = {row["name"] for row in rows}
            if existing != set(required_tables):
                missing = sorted(set(required_tables) - existing)
                raise RuntimeError(f"missing database tables: {', '.join(missing)}")
            for table in required_tables:
                connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
        return True

    def create_user(self, username: str, nickname: str, password: str) -> dict[str, Any]:
        username = username.strip()
        nickname = nickname.strip() or username
        if not re.fullmatch(r"[A-Za-z0-9_]{3,32}", username):
            raise ValueError("用户名需为3到32位字母、数字或下划线")
        if len(password) < 8:
            raise ValueError("密码至少需要8位")
        try:
            with self._lock, self._connect() as connection:
                registered_at = _now_iso()
                cursor = connection.execute(
                    """
                    INSERT INTO users (username, nickname, password_hash, role, created_at, last_active_at)
                    VALUES (?, ?, ?, 'user', ?, ?)
                    """,
                    (username, nickname[:80], hash_password(password), registered_at, registered_at),
                )
                user_id = cursor.lastrowid
        except sqlite3.IntegrityError as exc:
            raise ValueError("用户名已存在") from exc
        return self.get_user(int(user_id))

    def authenticate(self, username: str, password: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM users WHERE username = ?", (username.strip(),)).fetchone()
        if row is None:
            return None
        if not self.can_sign_in(row):
            return None
        if not verify_password(password, row["password_hash"]):
            return None
        with self._lock, self._connect() as connection:
            active_at = _now_iso()
            updated = connection.execute(
                "UPDATE users SET last_active_at = ? WHERE id = ? AND password_hash = ?",
                (active_at, row["id"], row["password_hash"]),
            )
            if updated.rowcount == 0:
                return None
        return dict(row) | {"last_active_at": active_at}

    def touch_user_active(self, user_id: int, now: datetime | None = None) -> None:
        active_at = (now or _now()).astimezone(timezone.utc)
        cutoff = active_at - USER_ACTIVITY_REFRESH_INTERVAL
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE users SET last_active_at = ? WHERE id = ? AND last_active_at < ?",
                (active_at.isoformat(), user_id, cutoff.isoformat()),
            )

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None

    def list_registered_users(self, *, page: int = 1) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT username, nickname, created_at FROM users WHERE role = 'user' ORDER BY id DESC LIMIT ? OFFSET ?",
                (PAGE_SIZE, (page - 1) * PAGE_SIZE),
            ).fetchall()
        return [dict(row) for row in rows]

    def registered_user_count(self) -> int:
        with self._connect() as connection:
            return connection.execute("SELECT COUNT(*) FROM users WHERE role = 'user'").fetchone()[0]

    def allow_rates(self, event_keys: tuple[str, ...] | list[str], limit: int, window_seconds: int) -> bool:
        keys = list(dict.fromkeys(key for key in event_keys if key))
        if limit <= 0 or not keys:
            return False
        now = _now().timestamp()
        cutoff = now - max(1, window_seconds)
        with self._lock, self._connect() as connection:
            for key in keys:
                connection.execute(
                    "DELETE FROM rate_events WHERE event_key = ? AND created_at < ?",
                    (key, cutoff),
                )
            for key in keys:
                count = connection.execute(
                    "SELECT COUNT(*) FROM rate_events WHERE event_key = ? AND created_at >= ?",
                    (key, cutoff),
                ).fetchone()[0]
                if count >= limit:
                    return False
            for key in keys:
                connection.execute(
                    "INSERT INTO rate_events(event_key, created_at) VALUES (?, ?)",
                    (key, now),
                )
            return True

    def allow_rate(self, event_key: str, limit: int, window_seconds: int) -> bool:
        return self.allow_rates((event_key,), limit, window_seconds)

    def create_recommendation(
        self,
        *,
        user_id: int | None,
        guest_label: str = "",
        lottery: str,
        play_type: str,
        selection: dict[str, Any],
        created_at: str | None = None,
    ) -> dict[str, Any]:
        definition = get_lottery(lottery)
        selection = json.loads(json.dumps(selection, ensure_ascii=False))
        count = len(selection.get("numbers", [])) if definition.key == "kl8" else None
        if not validate_selection(definition.key, selection, count):
            raise ValueError("推荐结果不符合彩票规则")
        clean_guest_label = (guest_label or "").strip()[:80] if user_id is None else ""
        record = {
            "record_id": uuid.uuid4().hex,
            "user_id": user_id,
            "guest_label": clean_guest_label,
            "lottery": definition.key,
            "play_type": play_type,
            "selection": selection,
            "created_at": _normalize_iso(created_at),
        }
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO recommendations
                (id, user_id, guest_label, lottery, play_type, selection_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["record_id"],
                    record["user_id"],
                    record["guest_label"],
                    record["lottery"],
                    record["play_type"],
                    json.dumps(record["selection"], ensure_ascii=False),
                    record["created_at"],
                ),
            )
        return record

    def purge_expired(self, now: datetime | None = None) -> int:
        cutoff = (now or _now()) - HISTORY_RETENTION
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM recommendations WHERE created_at < ?",
                (cutoff.astimezone(timezone.utc).isoformat(),),
            )
            return cursor.rowcount

    def purge_expired_rate_events(self, now: datetime | None = None, window_seconds: int | None = None) -> int:
        window = max(1, window_seconds if window_seconds is not None else self.config.rate_window_seconds)
        cutoff = (now or _now()).timestamp() - window
        with self._lock, self._connect() as connection:
            cursor = connection.execute("DELETE FROM rate_events WHERE created_at < ?", (cutoff,))
            return cursor.rowcount

    def purge_inactive_users(self, now: datetime | None = None, inactive_days: int = 365) -> int:
        cutoff = (now or _now()).astimezone(timezone.utc) - timedelta(days=inactive_days)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM users WHERE role = 'user' AND last_active_at != '' AND last_active_at < ?",
                (cutoff.isoformat(),),
            )
            return cursor.rowcount

    @staticmethod
    def _record(row: sqlite3.Row) -> dict[str, Any]:
        try:
            selection = json.loads(row["selection_json"])
        except (TypeError, ValueError, json.JSONDecodeError):
            selection = {"numbers": []}
        is_guest = row["user_id"] is None
        account = (
            {
                "user_id": None,
                "username": row["guest_label"] or "guest",
                "nickname": "游客",
            }
            if is_guest
            else {
                "user_id": row["user_id"],
                "username": row["username"],
                "nickname": row["nickname"],
            }
        )
        return {
            "record_id": row["id"],
            "lottery": row["lottery"],
            "play_type": row["play_type"],
            "selection": selection,
            "created_at": row["created_at"],
            "is_guest": is_guest,
            "account": account,
        }

    def list_recommendations(
        self,
        *,
        user_id: int | None,
        is_admin: bool,
        lottery: str | None = None,
        page: int = 1,
        limit: int = PAGE_SIZE,
        since: str | None = None,
        before: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["r.created_at >= ?"]
        params: list[Any] = [since or (_now() - HISTORY_RETENTION).isoformat()]
        if before:
            clauses.append("(r.created_at, r.id) < (?, ?)")
            params.extend(before)
        if not is_admin:
            if user_id is None:
                return []
            clauses.append("r.user_id = ?")
            params.append(user_id)
        if lottery:
            clauses.append("r.lottery = ?")
            params.append(get_lottery(lottery).key)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT r.*, u.username, u.nickname
                FROM recommendations r
                LEFT JOIN users u ON u.id = r.user_id
                {where}
                ORDER BY r.created_at DESC, r.id DESC LIMIT ? OFFSET ?
                """,
                [*params, limit, (page - 1) * PAGE_SIZE],
            ).fetchall()
        return [self._record(row) for row in rows]

    def export_batches(self, *, user_id: int, is_admin: bool, lottery: str | None):
        since = (_now() - HISTORY_RETENTION).isoformat()
        before = None
        while True:
            batch = self.list_recommendations(
                user_id=user_id, is_admin=is_admin, lottery=lottery, since=since, before=before,
            )
            if not batch:
                return
            yield batch
            if len(batch) < PAGE_SIZE:
                return
            before = (batch[-1]["created_at"], batch[-1]["record_id"])

    def delete_recommendation(self, record_id: str, *, user_id: int, is_admin: bool) -> bool:
        clauses = ["id = ?", "created_at >= ?"]
        params: list[Any] = [record_id, (_now() - HISTORY_RETENTION).isoformat()]
        if not is_admin:
            clauses.append("user_id = ?")
            params.append(user_id)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                f"DELETE FROM recommendations WHERE {' AND '.join(clauses)}", params
            )
            return cursor.rowcount == 1
