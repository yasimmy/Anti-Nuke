import asyncio
import os
import aiosqlite
import json
import time
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Union

from config.loader import resolve_project_path

class Database:
    def __init__(self, db_path: Optional[Union[str, os.PathLike]] = None):
        configured_path = db_path
        if configured_path is None:
            configured_path = os.environ.get("ANTI_NUKE_DB") or "bot.db"
        if os.fspath(configured_path) == ":memory:":
            self.db_path = ":memory:"
        else:
            self.db_path = str(resolve_project_path(configured_path))
        self.conn: Optional[aiosqlite.Connection] = None
        self._risk_tracking_lock = asyncio.Lock()
        self._risk_cleanup_interval = 60.0
        self._next_risk_cleanup = 0.0

    async def connect(self):
        """Подключение к базе данных"""
        if self.db_path != ":memory:":
            database_path = Path(self.db_path)
            parent = database_path.parent
            if not parent.is_dir():
                raise FileNotFoundError(f"Каталог базы данных не найден: {parent}")
            if database_path.exists() and not database_path.is_file():
                raise IsADirectoryError(f"Путь базы данных не является файлом: {database_path}")
            if not os.access(parent, os.W_OK):
                raise PermissionError(f"Нет прав на запись в каталог базы данных: {parent}")
            if database_path.exists() and not os.access(database_path, os.R_OK | os.W_OK):
                raise PermissionError(f"Нет прав на чтение и запись базы данных: {database_path}")
        try:
            self.conn = await aiosqlite.connect(
                self.db_path,
                timeout=30,
                isolation_level=None,
                cached_statements=256,
            )
        except (OSError, aiosqlite.Error) as error:
            raise RuntimeError(f"Не удалось открыть базу данных {self.db_path}: {error}") from error
        if self.db_path != ":memory:":
            async with self.conn.execute("PRAGMA journal_mode = WAL") as cursor:
                await cursor.fetchone()
        await self.conn.execute("PRAGMA synchronous = NORMAL")
        await self.conn.execute("PRAGMA busy_timeout = 30000")
        await self.conn.execute("PRAGMA cache_size = -16000")
        await self.conn.execute("PRAGMA temp_store = MEMORY")
        if self.db_path != ":memory:":
            await self.conn.execute("PRAGMA wal_autocheckpoint = 1000")
        await self.conn.execute("PRAGMA foreign_keys = ON")
        await self.create_tables()

    async def close(self):
        """Закрытие соединения"""
        if self.conn:
            await self.conn.close()

    async def create_tables(self):
        """Создание всех необходимых таблиц"""

        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS captcha_cache (
                user_id INTEGER PRIMARY KEY,
                captcha_code TEXT NOT NULL,
                expires_at REAL NOT NULL,
                message_id INTEGER
            )
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS warnings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                moderator_id INTEGER NOT NULL,
                reason TEXT,
                timestamp REAL NOT NULL
            )
        """)
        await self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_warnings_user_timestamp
            ON warnings (user_id, timestamp DESC)
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS mutes (
                user_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                expires_at REAL,
                reason TEXT,
                moderator_id INTEGER,
                PRIMARY KEY (user_id, guild_id)
            )
        """)
        await self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_mutes_expiration
            ON mutes (expires_at)
            WHERE expires_at IS NOT NULL
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS spam_tracking (
                user_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                message_count INTEGER DEFAULT 1,
                first_message_time REAL NOT NULL,
                PRIMARY KEY (user_id, guild_id)
            )
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS nuke_tracking (
                user_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                action_type TEXT NOT NULL,
                count INTEGER DEFAULT 1,
                first_action_time REAL NOT NULL,
                PRIMARY KEY (user_id, guild_id, action_type)
            )
        """)

        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS nuke_risk_tracking (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                risk_points REAL NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        await self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_nuke_risk_user_guild_time
            ON nuke_risk_tracking (user_id, guild_id, created_at)
        """)
        await self.conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_nuke_risk_created_at
            ON nuke_risk_tracking (created_at)
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS verified_users (
                user_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                verified_at REAL NOT NULL
            )
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS server_backup (
                guild_id INTEGER PRIMARY KEY,
                server_name TEXT,
                server_icon TEXT,
                updated_at REAL NOT NULL
            )
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS admin_activity (
                user_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                last_activity REAL NOT NULL,
                PRIMARY KEY (user_id, guild_id)
            )
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS bot_whitelist (
                bot_id INTEGER PRIMARY KEY,
                added_by INTEGER NOT NULL,
                added_at REAL NOT NULL
            )
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS blacklist (
                user_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                added_by INTEGER NOT NULL,
                added_at REAL NOT NULL,
                expires_at REAL,
                reason TEXT,
                PRIMARY KEY (user_id, guild_id)
            )
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS protection_shadows (
                guild_id INTEGER NOT NULL,
                item_type TEXT NOT NULL,
                item_id INTEGER NOT NULL,
                shadow_data TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (guild_id, item_type, item_id)
            )
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS trust_levels (
                user_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                trust_score INTEGER NOT NULL,
                last_updated REAL NOT NULL,
                PRIMARY KEY (user_id, guild_id)
            )
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS security_stats (
                guild_id INTEGER PRIMARY KEY,
                nuke_attempts INTEGER DEFAULT 0,
                blocked_attacks INTEGER DEFAULT 0,
                raid_detections INTEGER DEFAULT 0,
                last_updated REAL NOT NULL
            )
        """)


        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS server_backups (
                guild_id INTEGER NOT NULL,
                backup_data TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (guild_id, created_at)
            )
        """)

        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS protection_state (
                guild_id INTEGER PRIMARY KEY,
                enabled INTEGER NOT NULL,
                updated_at REAL NOT NULL
            )
        """)

        await self.conn.execute("""
            CREATE TABLE IF NOT EXISTS owner_lock_snapshots (
                guild_id INTEGER PRIMARY KEY,
                snapshot_data TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
        """)

        await self.conn.execute("PRAGMA optimize")


    async def save_captcha(self, user_id: int, captcha_code: str, expires_at: float, message_id: int):
        """Сохранение капчи в кэш"""
        await self.conn.execute("""
            INSERT OR REPLACE INTO captcha_cache (user_id, captcha_code, expires_at, message_id)
            VALUES (?, ?, ?, ?)
        """, (user_id, captcha_code, expires_at, message_id))

    async def get_captcha(self, user_id: int) -> Optional[Dict]:
        """Получение капчи из кэша"""
        cursor = await self.conn.execute("""
            SELECT captcha_code, expires_at, message_id
            FROM captcha_cache
            WHERE user_id = ?
        """, (user_id,))
        row = await cursor.fetchone()
        if row:
            return {
                "code": row[0],
                "expires_at": row[1],
                "message_id": row[2]
            }
        return None

    async def delete_captcha(self, user_id: int):
        """Удаление капчи из кэша"""
        await self.conn.execute("DELETE FROM captcha_cache WHERE user_id = ?", (user_id,))


    async def add_warning(self, user_id: int, moderator_id: int, reason: str):
        """Добавление предупреждения"""
        await self.conn.execute("""
            INSERT INTO warnings (user_id, moderator_id, reason, timestamp)
            VALUES (?, ?, ?, ?)
        """, (user_id, moderator_id, reason, datetime.now().timestamp()))

    async def get_warnings(self, user_id: int) -> List[Dict]:
        """Получение всех предупреждений пользователя"""
        cursor = await self.conn.execute("""
            SELECT id, moderator_id, reason, timestamp
            FROM warnings
            WHERE user_id = ?
            ORDER BY timestamp DESC
        """, (user_id,))
        rows = await cursor.fetchall()
        return [
            {
                "id": row[0],
                "moderator_id": row[1],
                "reason": row[2],
                "timestamp": row[3]
            }
            for row in rows
        ]

    async def remove_warning(self, warning_id: int):
        """Удаление предупреждения"""
        await self.conn.execute("DELETE FROM warnings WHERE id = ?", (warning_id,))


    async def add_mute(self, user_id: int, guild_id: int, expires_at: Optional[float], reason: str, moderator_id: int):
        """Добавление мута"""
        await self.conn.execute("""
            INSERT OR REPLACE INTO mutes (user_id, guild_id, expires_at, reason, moderator_id)
            VALUES (?, ?, ?, ?, ?)
        """, (user_id, guild_id, expires_at, reason, moderator_id))

    async def get_mute(self, user_id: int, guild_id: int) -> Optional[Dict]:
        """Получение мута"""
        cursor = await self.conn.execute("""
            SELECT expires_at, reason, moderator_id
            FROM mutes
            WHERE user_id = ? AND guild_id = ?
        """, (user_id, guild_id))
        row = await cursor.fetchone()
        if row:
            return {
                "expires_at": row[0],
                "reason": row[1],
                "moderator_id": row[2]
            }
        return None

    async def remove_mute(self, user_id: int, guild_id: int):
        """Удаление мута"""
        await self.conn.execute("DELETE FROM mutes WHERE user_id = ? AND guild_id = ?", (user_id, guild_id))

    async def get_all_expired_mutes(self, current_time: float) -> List[Dict]:
        """Получение всех истёкших мутов"""
        cursor = await self.conn.execute("""
            SELECT user_id, guild_id, expires_at, reason, moderator_id
            FROM mutes
            WHERE expires_at IS NOT NULL AND expires_at <= ?
        """, (current_time,))
        rows = await cursor.fetchall()
        return [
            {
                "user_id": row[0],
                "guild_id": row[1],
                "expires_at": row[2],
                "reason": row[3],
                "moderator_id": row[4]
            }
            for row in rows
        ]


    async def track_message(self, user_id: int, guild_id: int, time_window: int) -> int:
        """Отслеживание сообщения для анти-спама"""
        now = datetime.now().timestamp()
        cutoff = now - time_window
        async with self.conn.execute("""
            INSERT INTO spam_tracking (user_id, guild_id, message_count, first_message_time)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(user_id, guild_id) DO UPDATE SET
                message_count = CASE
                    WHEN first_message_time <= ? THEN 1
                    ELSE message_count + 1
                END,
                first_message_time = CASE
                    WHEN first_message_time <= ? THEN excluded.first_message_time
                    ELSE first_message_time
                END
            RETURNING message_count
        """, (user_id, guild_id, now, cutoff, cutoff)) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("Не удалось получить обновлённый счётчик сообщений.")
        return int(row[0])

    async def get_spam_count(self, user_id: int, guild_id: int, time_window: int) -> int:
        """Получение количества сообщений за период"""
        cutoff = datetime.now().timestamp() - time_window
        async with self.conn.execute("""
            SELECT message_count, first_message_time
            FROM spam_tracking
            WHERE user_id = ? AND guild_id = ?
        """, (user_id, guild_id)) as cursor:
            row = await cursor.fetchone()
        if not row:
            return 0
        if row[1] <= cutoff:
            await self.conn.execute("""
                DELETE FROM spam_tracking
                WHERE user_id = ? AND guild_id = ? AND first_message_time <= ?
            """, (user_id, guild_id, cutoff))
            return 0
        return row[0]

    async def reset_spam_tracking(self, user_id: int, guild_id: int):
        """Сброс отслеживания спама"""
        await self.conn.execute("""
            DELETE FROM spam_tracking
            WHERE user_id = ? AND guild_id = ?
        """, (user_id, guild_id))


    async def track_nuke_action(
        self,
        user_id: int,
        guild_id: int,
        action_type: str,
        time_window: int,
    ) -> int:
        """Отслеживание действия для анти-нюка"""
        now = datetime.now().timestamp()
        cutoff = now - time_window
        async with self.conn.execute("""
            INSERT INTO nuke_tracking (user_id, guild_id, action_type, count, first_action_time)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(user_id, guild_id, action_type) DO UPDATE SET
                count = CASE
                    WHEN first_action_time <= ? THEN 1
                    ELSE count + 1
                END,
                first_action_time = CASE
                    WHEN first_action_time <= ? THEN excluded.first_action_time
                    ELSE first_action_time
                END
            RETURNING count
        """, (user_id, guild_id, action_type, now, cutoff, cutoff)) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("Не удалось получить обновлённый счётчик действий.")
        return int(row[0])

    async def track_nuke_risk(
        self,
        user_id: int,
        guild_id: int,
        risk_points: float,
        time_window: float,
    ) -> float:
        now = datetime.now().timestamp()
        cutoff = now - time_window
        async with self._risk_tracking_lock:
            cleanup_time = time.monotonic()
            if cleanup_time >= self._next_risk_cleanup:
                await self.conn.execute(
                    "DELETE FROM nuke_risk_tracking WHERE created_at <= ?",
                    (cutoff,),
                )
                self._next_risk_cleanup = cleanup_time + self._risk_cleanup_interval
            await self.conn.execute("""
                INSERT INTO nuke_risk_tracking (user_id, guild_id, risk_points, created_at)
                VALUES (?, ?, ?, ?)
            """, (user_id, guild_id, risk_points, now))
            async with self.conn.execute("""
                SELECT COALESCE(SUM(risk_points), 0)
                FROM nuke_risk_tracking
                WHERE user_id = ? AND guild_id = ? AND created_at > ?
            """, (user_id, guild_id, cutoff)) as cursor:
                row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("Не удалось получить сумму риска Anti-Nuke.")
        return float(row[0])

    async def get_nuke_count(self, user_id: int, guild_id: int, action_type: str, time_window: int) -> int:
        """Получение количества действий за период"""
        cutoff = datetime.now().timestamp() - time_window
        async with self.conn.execute("""
            SELECT count, first_action_time
            FROM nuke_tracking
            WHERE user_id = ? AND guild_id = ? AND action_type = ?
        """, (user_id, guild_id, action_type)) as cursor:
            row = await cursor.fetchone()
        if not row:
            return 0
        if row[1] <= cutoff:
            await self.conn.execute("""
                DELETE FROM nuke_tracking
                WHERE user_id = ? AND guild_id = ? AND action_type = ?
                    AND first_action_time <= ?
            """, (user_id, guild_id, action_type, cutoff))
            return 0
        return row[0]

    async def reset_nuke_tracking(self, user_id: int, guild_id: int, action_type: str):
        """Сброс отслеживания нюка"""
        await self.conn.execute("""
            DELETE FROM nuke_tracking
            WHERE user_id = ? AND guild_id = ? AND action_type = ?
        """, (user_id, guild_id, action_type))


    async def mark_verified(self, user_id: int, guild_id: int):
        """Отметка пользователя как верифицированного"""
        await self.conn.execute("""
            INSERT OR REPLACE INTO verified_users (user_id, guild_id, verified_at)
            VALUES (?, ?, ?)
        """, (user_id, guild_id, datetime.now().timestamp()))

    async def is_verified(self, user_id: int, guild_id: int) -> bool:
        """Проверка верификации"""
        cursor = await self.conn.execute("""
            SELECT 1 FROM verified_users
            WHERE user_id = ? AND guild_id = ?
        """, (user_id, guild_id))
        return await cursor.fetchone() is not None


    async def save_server_backup(self, guild_id: int, server_name: str, server_icon: Optional[str]):
        """Сохранение бэкапа сервера"""
        await self.conn.execute("""
            INSERT OR REPLACE INTO server_backup (guild_id, server_name, server_icon, updated_at)
            VALUES (?, ?, ?, ?)
        """, (guild_id, server_name, server_icon, datetime.now().timestamp()))

    async def get_server_backup(self, guild_id: int) -> Optional[Dict]:
        """Получение бэкапа сервера"""
        cursor = await self.conn.execute("""
            SELECT server_name, server_icon
            FROM server_backup
            WHERE guild_id = ?
        """, (guild_id,))
        row = await cursor.fetchone()
        if row:
            return {
                "name": row[0],
                "icon": row[1]
            }
        return None

    async def set_protection_enabled(self, guild_id: int, enabled: bool):
        await self.conn.execute("""
            INSERT OR REPLACE INTO protection_state (guild_id, enabled, updated_at)
            VALUES (?, ?, ?)
        """, (guild_id, 1 if enabled else 0, datetime.now().timestamp()))

    async def get_protection_enabled(self, guild_id: int) -> Optional[bool]:
        cursor = await self.conn.execute("""
            SELECT enabled
            FROM protection_state
            WHERE guild_id = ?
        """, (guild_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return bool(row[0])


    async def add_bot_to_whitelist(self, bot_id: int, added_by: int):
        """Добавление бота в whitelist"""
        await self.conn.execute("""
            INSERT OR REPLACE INTO bot_whitelist (bot_id, added_by, added_at)
            VALUES (?, ?, ?)
        """, (bot_id, added_by, datetime.now().timestamp()))

    async def is_bot_whitelisted(self, bot_id: int) -> bool:
        """Проверка whitelist"""
        cursor = await self.conn.execute("""
            SELECT 1 FROM bot_whitelist WHERE bot_id = ?
        """, (bot_id,))
        return await cursor.fetchone() is not None

    async def remove_bot_from_whitelist(self, bot_id: int):
        """Удаление бота из whitelist"""
        await self.conn.execute("DELETE FROM bot_whitelist WHERE bot_id = ?", (bot_id,))


    async def update_admin_activity(self, user_id: int, guild_id: int):
        """Обновление активности администратора"""
        await self.conn.execute("""
            INSERT OR REPLACE INTO admin_activity (user_id, guild_id, last_activity)
            VALUES (?, ?, ?)
        """, (user_id, guild_id, datetime.now().timestamp()))

    async def get_admin_activity(self, user_id: int, guild_id: int) -> Optional[float]:
        """Получение последней активности"""
        cursor = await self.conn.execute("""
            SELECT last_activity FROM admin_activity
            WHERE user_id = ? AND guild_id = ?
        """, (user_id, guild_id))
        row = await cursor.fetchone()
        return row[0] if row else None


    async def add_to_blacklist(self, user_id: int, guild_id: int, added_by: int, expires_at: Optional[float], reason: str):
        """Добавление пользователя в чёрный список"""
        await self.conn.execute("""
            INSERT OR REPLACE INTO blacklist (user_id, guild_id, added_by, added_at, expires_at, reason)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (user_id, guild_id, added_by, datetime.now().timestamp(), expires_at, reason))

    async def is_blacklisted(self, user_id: int, guild_id: int) -> Optional[Dict]:
        """Проверка, находится ли пользователь в чёрном списке"""
        current_time = time.time()
        cursor = await self.conn.execute("""
            SELECT added_by, added_at, expires_at, reason
            FROM blacklist
            WHERE user_id = ? AND guild_id = ? AND (expires_at IS NULL OR expires_at > ?)
        """, (user_id, guild_id, current_time))
        row = await cursor.fetchone()
        if row:
            return {
                "added_by": row[0],
                "added_at": row[1],
                "expires_at": row[2],
                "reason": row[3]
            }
        return None

    async def remove_from_blacklist(self, user_id: int, guild_id: int):
        """Удаление пользователя из чёрного списка"""
        await self.conn.execute("DELETE FROM blacklist WHERE user_id = ? AND guild_id = ?", (user_id, guild_id))

    async def get_blacklist_info(self, user_id: int, guild_id: int) -> Optional[Dict]:
        """Получение информации о пользователе в чёрном списке"""
        cursor = await self.conn.execute("""
            SELECT added_by, added_at, expires_at, reason
            FROM blacklist
            WHERE user_id = ? AND guild_id = ?
        """, (user_id, guild_id))
        row = await cursor.fetchone()
        if row:
            return {
                "added_by": row[0],
                "added_at": row[1],
                "expires_at": row[2],
                "reason": row[3]
            }
        return None

    async def save_protection_shadow(
        self,
        guild_id: int,
        item_type: str,
        item_id: int,
        shadow_data: Dict,
    ):
        if item_type not in {"channel", "role", "category"}:
            raise ValueError(f"Недопустимый тип тени: {item_type}")
        if not isinstance(shadow_data, dict):
            raise TypeError("Данные тени должны быть словарём.")
        serialized = json.dumps(shadow_data, ensure_ascii=False)
        created_at = float(shadow_data.get("created_at", datetime.now().timestamp()))
        await self.conn.execute("""
            INSERT INTO protection_shadows (guild_id, item_type, item_id, shadow_data, created_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, item_type, item_id) DO UPDATE SET
                shadow_data = excluded.shadow_data,
                created_at = excluded.created_at
        """, (guild_id, item_type, item_id, serialized, created_at))

    async def get_protection_shadow(
        self,
        guild_id: int,
        item_type: str,
        item_id: int,
    ) -> Optional[Dict]:
        if item_type not in {"channel", "role", "category"}:
            raise ValueError(f"Недопустимый тип тени: {item_type}")
        cursor = await self.conn.execute("""
            SELECT shadow_data
            FROM protection_shadows
            WHERE guild_id = ? AND item_type = ? AND item_id = ?
        """, (guild_id, item_type, item_id))
        row = await cursor.fetchone()
        if row is None:
            return None
        shadow_data = json.loads(row[0])
        if not isinstance(shadow_data, dict):
            raise ValueError("Сохранённые данные тени имеют неверный формат.")
        return shadow_data

    async def save_owner_lock_snapshot(self, guild_id: int, snapshot: Dict[int, Dict]):
        if not isinstance(snapshot, dict):
            raise TypeError("Снимок Owner Lock должен быть словарём.")
        serialized = json.dumps(snapshot, ensure_ascii=False)
        await self.conn.execute("""
            INSERT INTO owner_lock_snapshots (guild_id, snapshot_data, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                snapshot_data = excluded.snapshot_data,
                updated_at = excluded.updated_at
        """, (guild_id, serialized, datetime.now().timestamp()))

    async def get_owner_lock_snapshot(self, guild_id: int) -> Optional[Dict[int, Dict]]:
        cursor = await self.conn.execute("""
            SELECT snapshot_data
            FROM owner_lock_snapshots
            WHERE guild_id = ?
        """, (guild_id,))
        row = await cursor.fetchone()
        if row is None:
            return None
        snapshot = json.loads(row[0])
        if not isinstance(snapshot, dict):
            raise ValueError("Сохранённый снимок Owner Lock имеет неверный формат.")
        parsed_snapshot = {}
        for role_id, data in snapshot.items():
            if not isinstance(data, dict):
                raise ValueError("Снимок Owner Lock содержит неверные данные роли.")
            try:
                parsed_snapshot[int(role_id)] = data
            except (TypeError, ValueError) as error:
                raise ValueError("Сохранённый снимок Owner Lock содержит неверный ID роли.") from error
        return parsed_snapshot

    async def delete_owner_lock_snapshot(self, guild_id: int):
        await self.conn.execute(
            "DELETE FROM owner_lock_snapshots WHERE guild_id = ?",
            (guild_id,),
        )
