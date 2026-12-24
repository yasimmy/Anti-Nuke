import asyncio
import ipaddress
import json
import logging
import re
import socket
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlsplit

import aiohttp
import discord
from discord.ext import commands

from security.state_manager import StateManager


logger = logging.getLogger(__name__)


@dataclass
class BackupRestoreReport:
    backup_found: bool = False
    completed_operations: int = 0
    failed_operations: List[str] = field(default_factory=list)
    guild_id: Optional[int] = None

    @property
    def success(self) -> bool:
        return self.backup_found and not self.failed_operations

class ServerBackupManager:
    def __init__(self, bot: commands.Bot, db, config, task_queue=None, state_manager=None):
        self.bot = bot
        self.db = db
        self.config = config
        self.task_queue = task_queue
        self.state_manager = state_manager or StateManager(task_queue)
        self.backup_interval = 30
        self.last_backup: Dict[int, float] = {}

    async def start_backup_task(self):
        """Запуск фоновой задачи бэкапов"""
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                for guild in self.bot.guilds:
                    await self.create_backup(guild)
                await asyncio.sleep(self.backup_interval * 60)
            except Exception as e:
                print(f"Ошибка при создании бэкапа: {e}")
                await asyncio.sleep(60)

    async def create_backup(self, guild: discord.Guild) -> Optional[str]:
        """Создание бэкапа сервера"""
        try:
            backup_data = {
                "guild_id": guild.id,
                "guild_name": guild.name,
                "guild_icon": guild.icon.url if guild.icon else None,
                "guild_banner": guild.banner.url if guild.banner else None,
                "guild_splash": guild.splash.url if guild.splash else None,
                "guild_discovery_splash": guild.discovery_splash.url if guild.discovery_splash else None,
                "timestamp": datetime.utcnow().timestamp(),
                "roles": [],
                "channels": [],
                "categories": [],
                "threads": []
            }


            for role in guild.roles:
                if role.name == "@everyone":
                    continue
                role_data = {
                    "id": role.id,
                    "name": role.name,
                    "color": role.color.value,
                    "hoist": role.hoist,
                    "mentionable": role.mentionable,
                    "position": role.position,
                    "permissions": role.permissions.value
                }
                backup_data["roles"].append(role_data)


            for category in guild.categories:
                category_data = {
                    "id": category.id,
                    "name": category.name,
                    "position": category.position,
                    "nsfw": getattr(category, "nsfw", False),
                    "permissions": {}
                }
                for target, overwrite in category.overwrites.items():
                    category_data["permissions"][str(target.id)] = {
                        "allow": overwrite.pair()[0].value,
                        "deny": overwrite.pair()[1].value
                    }
                backup_data["categories"].append(category_data)


            for channel in guild.channels:
                channel_data = {
                    "id": channel.id,
                    "name": channel.name,
                    "position": channel.position,
                    "category_id": channel.category_id,
                    "permissions": {}
                }
                if isinstance(channel, discord.TextChannel):
                    channel_data.update({
                        "type": "news" if getattr(channel, "is_news", lambda: False)() else "text",
                        "topic": channel.topic,
                        "nsfw": channel.nsfw,
                        "slowmode_delay": channel.slowmode_delay,
                        "default_auto_archive_duration": channel.default_auto_archive_duration,
                        "default_thread_slowmode_delay": channel.default_thread_slowmode_delay
                    })
                elif isinstance(channel, discord.VoiceChannel):
                    channel_data.update({
                        "type": "voice",
                        "bitrate": channel.bitrate,
                        "user_limit": channel.user_limit,
                        "rtc_region": str(channel.rtc_region) if channel.rtc_region else None,
                        "video_quality_mode": getattr(channel.video_quality_mode, "value", None),
                        "nsfw": channel.nsfw
                    })
                elif isinstance(channel, discord.StageChannel):
                    channel_data.update({
                        "type": "stage",
                        "topic": channel.topic,
                        "bitrate": channel.bitrate,
                        "user_limit": channel.user_limit,
                        "rtc_region": str(channel.rtc_region) if channel.rtc_region else None,
                        "video_quality_mode": getattr(channel.video_quality_mode, "value", None),
                        "nsfw": channel.nsfw
                    })
                elif hasattr(discord, "ForumChannel") and isinstance(channel, discord.ForumChannel):
                    tags = []
                    for tag in getattr(channel, "available_tags", []):
                        emoji = getattr(tag, "emoji", None)
                        tags.append({
                            "name": tag.name,
                            "moderated": tag.moderated,
                            "emoji_id": getattr(emoji, "id", None),
                            "emoji_name": getattr(emoji, "name", None)
                        })
                    channel_data.update({
                        "type": "forum",
                        "topic": channel.topic,
                        "slowmode_delay": channel.slowmode_delay,
                        "nsfw": channel.nsfw,
                        "media": getattr(channel, "is_media", lambda: False)(),
                        "default_auto_archive_duration": channel.default_auto_archive_duration,
                        "default_thread_slowmode_delay": channel.default_thread_slowmode_delay,
                        "available_tags": tags
                    })
                else:
                    continue
                for target, overwrite in channel.overwrites.items():
                    channel_data["permissions"][str(target.id)] = {
                        "allow": overwrite.pair()[0].value,
                        "deny": overwrite.pair()[1].value
                    }
                backup_data["channels"].append(channel_data)

            threads_by_id = {thread.id: thread for thread in guild.threads}
            for channel in guild.channels:
                if isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
                    try:
                        if hasattr(channel, "archived_threads"):
                            async for thread in channel.archived_threads(limit=None):
                                threads_by_id[thread.id] = thread
                    except (AttributeError, discord.HTTPException) as e:
                        print(f"Ошибка получения архивных веток: {e}")

            for thread in threads_by_id.values():
                backup_data["threads"].append({
                    "id": thread.id,
                    "parent_id": getattr(thread, "parent_id", None),
                    "name": thread.name,
                    "type": str(thread.type),
                    "archived": thread.archived,
                    "locked": thread.locked,
                    "invitable": getattr(thread, "invitable", True),
                    "slowmode_delay": getattr(thread, "slowmode_delay", 0),
                    "auto_archive_duration": thread.auto_archive_duration
                })
            backup_id = await self.save_backup_to_db(guild.id, backup_data)
            if backup_id is None:
                return None
            self.last_backup[guild.id] = datetime.utcnow().timestamp()
            return backup_id

        except Exception as e:
            print(f"Ошибка при создании бэкапа для {guild.name}: {e}")
            return None

    async def save_backup_to_db(self, guild_id: int, backup_data: Dict) -> Optional[str]:
        """Сохранение бэкапа в БД"""
        try:
            backup_json = json.dumps(backup_data, separators=(",", ":"), ensure_ascii=False)
            created_at = datetime.utcnow().timestamp()
            await self.db.conn.execute("""
                INSERT OR REPLACE INTO server_backups (guild_id, backup_data, created_at)
                VALUES (?, ?, ?)
            """, (guild_id, backup_json, created_at))
            return f"{created_at:.6f}"
        except Exception as e:
            print(f"Ошибка сохранения бэкапа в БД: {e}")
            return None

    async def get_latest_backup(self, guild_id: int) -> Optional[Dict]:
        """Получение последнего бэкапа"""
        async with self.db.conn.execute("""
            SELECT backup_data FROM server_backups
            WHERE guild_id = ?
            ORDER BY created_at DESC
            LIMIT 1
        """, (guild_id,)) as cursor:
            row = await cursor.fetchone()
        return json.loads(row[0]) if row else None

    async def get_backup(self, guild_id: int, backup_id: str) -> Optional[Dict]:
        if not isinstance(backup_id, str) or not re.fullmatch(r"[0-9]{1,20}\.[0-9]{6}", backup_id):
            return None
        backup_timestamp = float(backup_id)
        async with self.db.conn.execute("""
            SELECT backup_data, created_at FROM server_backups
            WHERE guild_id = ? AND created_at BETWEEN ? AND ?
        """, (
            guild_id,
            backup_timestamp - 0.000001,
            backup_timestamp + 0.000001,
        )) as cursor:
            rows = await cursor.fetchall()
        matching_rows = [
            row for row in rows
            if f"{row[1]:.6f}" == backup_id
        ]
        if len(matching_rows) != 1:
            return None
        return json.loads(matching_rows[0][0])

    async def download_asset(self, url: Optional[str]) -> Optional[bytes]:
        if not url:
            return None
        if not isinstance(url, str):
            raise ValueError("Ссылка на ресурс сервера должна быть текстом.")

        parsed_url = urlsplit(url)
        allowed_hosts = {"cdn.discordapp.com", "media.discordapp.net"}
        if (
            parsed_url.scheme != "https"
            or parsed_url.hostname not in allowed_hosts
            or parsed_url.port not in (None, 443)
            or parsed_url.username is not None
            or parsed_url.password is not None
        ):
            raise ValueError("Разрешены только HTTPS-ссылки на CDN Discord.")

        loop = asyncio.get_running_loop()
        addresses = await loop.getaddrinfo(
            parsed_url.hostname,
            443,
            type=socket.SOCK_STREAM,
        )
        resolved_ips = {
            ipaddress.ip_address(address[4][0])
            for address in addresses
        }
        if not resolved_ips or any(not address.is_global for address in resolved_ips):
            raise ValueError("CDN Discord разрешился в недопустимый IP-адрес.")

        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            async with session.get(url, allow_redirects=False) as response:
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    content.extend(chunk)
                    if len(content) > 10 * 1024 * 1024:
                        raise ValueError("Размер ресурса сервера превышает 10 МБ.")
                return bytes(content)

    async def _attempt_restore(
        self,
        report: BackupRestoreReport,
        label: str,
        operation: Callable[[], Awaitable[Any]],
    ) -> tuple[bool, Any]:
        try:
            if self.task_queue and report.guild_id is not None:
                await self.task_queue.before_recovery_request(report.guild_id)
            result = await operation()
        except Exception as e:
            report.failed_operations.append(label)
            print(f"Не удалось восстановить {label}: {e}")
            return False, None
        report.completed_operations += 1
        return True, result

    def _record_restore_failure(
        self,
        report: BackupRestoreReport,
        label: str,
        error: Exception,
    ):
        report.failed_operations.append(label)
        print(f"Не удалось восстановить {label}: {error}")

    async def restore_from_backup(
        self,
        guild: discord.Guild,
        backup_id: Optional[str] = None,
    ) -> BackupRestoreReport:
        if self.task_queue:
            future = await self.task_queue.enqueue_recovery(
                guild.id,
                ("manual-backup", backup_id or "latest"),
                lambda: self._restore_backup(guild, backup_id),
                priority=self.task_queue.BACKUP_PRIORITY,
            )
            return await future
        return await self._restore_backup(guild, backup_id)

    async def _restore_backup(
        self,
        guild: discord.Guild,
        backup_id: Optional[str],
    ) -> BackupRestoreReport:
        report = BackupRestoreReport(guild_id=guild.id)
        if backup_id is not None and not isinstance(backup_id, str):
            return await self._restore_backup_data(guild, backup_id, report)

        requested_id = backup_id.strip() if isinstance(backup_id, str) else None
        if not requested_id:
            requested_id = None

        try:
            backup_data = (
                await self.get_backup(guild.id, requested_id)
                if requested_id is not None
                else await self.get_latest_backup(guild.id)
            )
        except Exception as e:
            self._record_restore_failure(report, "чтение резервной копии", e)
            return report
        if backup_data is None:
            return report

        async with self.state_manager.lock_objects(
            guild.id,
            self._backup_restore_objects(guild.id, backup_data),
        ):
            try:
                return await self._restore_backup_data(
                    guild,
                    backup_id,
                    report,
                    backup_data,
                )
            except Exception as e:
                self._record_restore_failure(report, "восстановление сервера", e)
                return report

    async def _restore_backup_data(
        self,
        guild: discord.Guild,
        backup_id: Optional[str],
        report: BackupRestoreReport,
        backup_data: Optional[Dict] = None,
    ) -> BackupRestoreReport:
        if backup_id is not None and not isinstance(backup_id, str):
            self._record_restore_failure(
                report,
                "проверка ID резервной копии",
                TypeError("ID резервной копии должен быть текстом."),
            )
            return report

        if backup_data is None:
            return report
        if not isinstance(backup_data, dict):
            self._record_restore_failure(
                report,
                "проверка структуры резервной копии",
                ValueError("Ожидался объект резервной копии."),
            )
            return report
        if not isinstance(backup_data.get("guild_name"), str) or not backup_data["guild_name"]:
            self._record_restore_failure(
                report,
                "проверка структуры резервной копии",
                ValueError("В резервной копии нет названия сервера."),
            )
            return report
        if backup_data.get("guild_id") not in (None, guild.id):
            self._record_restore_failure(
                report,
                "проверка сервера резервной копии",
                ValueError("ID сервера в резервной копии не совпадает."),
            )
            return report
        report.backup_found = True

        safe_to_delete_sections = {
            key: key in backup_data and isinstance(backup_data.get(key), list)
            for key in ("roles", "categories", "channels", "threads")
        }
        for key in ("roles", "categories", "channels", "threads"):
            if not isinstance(backup_data.get(key, []), list):
                self._record_restore_failure(
                    report,
                    f"проверка списка {key}",
                    ValueError("В резервной копии указан неверный формат списка."),
                )
                backup_data[key] = []

        original_roles = list(guild.roles)
        original_categories = list(guild.categories)
        original_channels = [
            channel
            for channel in guild.channels
            if not isinstance(channel, discord.CategoryChannel)
        ]

        guild_edit = {}
        if getattr(guild, "name", None) != backup_data["guild_name"]:
            guild_edit["name"] = backup_data["guild_name"]
        for backup_key, edit_key in (
            ("guild_icon", "icon"),
            ("guild_banner", "banner"),
            ("guild_splash", "splash"),
            ("guild_discovery_splash", "discovery_splash"),
        ):
            if backup_key not in backup_data:
                continue
            asset_url = backup_data[backup_key]
            current_asset = getattr(guild, edit_key, None)
            current_asset_url = getattr(current_asset, "url", None)
            if current_asset_url == asset_url:
                continue
            if not asset_url:
                guild_edit[edit_key] = None
                continue
            try:
                asset = await self.download_asset(asset_url)
            except Exception as error:
                self._record_restore_failure(report, f"загрузка {edit_key}", error)
                continue
            if asset is None:
                self._record_restore_failure(
                    report,
                    f"загрузка {edit_key}",
                    ValueError("Ссылка на ресурс отсутствует."),
                )
                continue
            guild_edit[edit_key] = asset

        if guild_edit:
            await self._attempt_restore(
                report,
                "настройки сервера",
                lambda: guild.edit(
                    reason="Server Backup: Восстановление настроек сервера",
                    **guild_edit,
                ),
            )

        role_map = {role.id: role for role in guild.roles}
        matched_role_ids = set()
        for role_data in backup_data["roles"]:
            if not isinstance(role_data, dict):
                safe_to_delete_sections["roles"] = False
                self._record_restore_failure(
                    report,
                    "данные роли",
                    ValueError("Элемент списка роли имеет неверный формат."),
                )
                continue
            role_id = role_data.get("id")
            label = f"роль «{role_data.get('name', role_id)}»"
            if role_id is None or not isinstance(role_data.get("name"), str):
                safe_to_delete_sections["roles"] = False
                self._record_restore_failure(
                    report,
                    label,
                    ValueError("В резервной копии не хватает ID или имени роли."),
                )
                continue
            role = role_map.get(role_id)
            if role is None:
                role = self.state_manager.get_restored_object(
                    guild,
                    "role",
                    role_id,
                )
            if role is None:
                role = next(
                    (
                        existing_role
                        for existing_role in guild.roles
                        if existing_role.id not in matched_role_ids
                        and existing_role.name == role_data.get("name")
                    ),
                    None,
                )
            if role is not None:
                matched_role_ids.add(role.id)
            role_options = {
                "name": role_data["name"],
                "color": discord.Color(role_data["color"]),
                "hoist": role_data["hoist"],
                "mentionable": role_data["mentionable"],
                "permissions": discord.Permissions(role_data["permissions"]),
                "reason": "Server Backup: Восстановление роли",
            }
            if role is None:
                succeeded, role = await self._attempt_restore(
                    report,
                    label,
                    lambda role_options=role_options: guild.create_role(**role_options),
                )
            elif getattr(role, "managed", False):
                role_matches_backup = (
                    role.name == role_options["name"]
                    and role.color.value == role_options["color"].value
                    and role.hoist == role_options["hoist"]
                    and role.mentionable == role_options["mentionable"]
                    and role.permissions.value == role_options["permissions"].value
                    and (
                        role_data.get("position") is None
                        or role.position == role_data["position"]
                    )
                )
                if not role_matches_backup:
                    self._record_restore_failure(
                        report,
                        label,
                        ValueError("Управляемую роль нельзя изменить вручную."),
                    )
                succeeded = True
            else:
                succeeded, updated_role = await self._attempt_restore(
                    report,
                    label,
                    lambda role=role, role_options=role_options: role.edit(**role_options),
                )
                role = updated_role or role
            if not succeeded or role is None:
                continue
            role_map[role_id] = role
            matched_role_ids.add(role.id)
            self.state_manager.remember_restored_object(
                guild.id,
                "role",
                role_id,
                role,
            )
            role_position = role_data.get("position")
            if (
                role_position is not None
                and role.position != role_position
                and not getattr(role, "managed", False)
            ):
                await self._attempt_restore(
                    report,
                    f"позицию {label}",
                    lambda role=role, role_position=role_position: role.edit(
                        position=role_position,
                        reason="Server Backup: Восстановление позиции роли",
                    ),
                )

        category_map = {category.id: category for category in guild.categories}
        matched_category_ids = set()
        for category_data in backup_data["categories"]:
            if not isinstance(category_data, dict):
                safe_to_delete_sections["categories"] = False
                self._record_restore_failure(
                    report,
                    "данные категории",
                    ValueError("Элемент списка категорий имеет неверный формат."),
                )
                continue
            category_id = category_data.get("id")
            category_label = f"категорию «{category_data.get('name', category_id)}»"
            if category_id is None or not isinstance(category_data.get("name"), str):
                safe_to_delete_sections["categories"] = False
                self._record_restore_failure(
                    report,
                    category_label,
                    ValueError("В резервной копии не хватает ID или имени категории."),
                )
                continue
            category = category_map.get(category_id)
            if category is None:
                category = self.state_manager.get_restored_object(
                    guild,
                    "category",
                    category_id,
                )
            if category is None:
                category = next(
                    (
                        existing_category
                        for existing_category in guild.categories
                        if existing_category.id not in matched_category_ids
                        and existing_category.name == category_data.get("name")
                    ),
                    None,
                )
            if category is not None:
                category_map[category_id] = category
                matched_category_ids.add(category.id)
                self.state_manager.remember_restored_object(
                    guild.id,
                    "category",
                    category_id,
                    category,
                )

            if category is None:
                category_options = {
                    "name": category_data["name"],
                    "reason": "Server Backup: Восстановление категории",
                }
                if category_data.get("position") is not None:
                    category_options["position"] = category_data["position"]
                succeeded, category = await self._attempt_restore(
                    report,
                    category_label,
                    lambda category_options=category_options: guild.create_category(
                        **category_options
                    ),
                )
            else:
                category_options = {
                    "name": category_data["name"],
                    "reason": "Server Backup: Восстановление категории",
                }
                if category_data.get("position") is not None:
                    category_options["position"] = category_data["position"]
                succeeded, updated_category = await self._attempt_restore(
                    report,
                    category_label,
                    lambda category=category, category_options=category_options: category.edit(
                        **category_options
                    ),
                )
                category = updated_category or category
            if not succeeded or category is None:
                continue
            category_map[category_id] = category
            matched_category_ids.add(category.id)
            self.state_manager.remember_restored_object(
                guild.id,
                "category",
                category_id,
                category,
            )
            if "permissions" in category_data:
                await self._restore_overwrites_exact(
                    guild,
                    role_map,
                    category,
                    category_data["permissions"],
                    category_label,
                    report,
                )

        channel_map = {channel.id: channel for channel in guild.channels}
        matched_channel_ids = set()
        protected_channel_ids = set()
        for channel_data in backup_data["channels"]:
            if not isinstance(channel_data, dict):
                safe_to_delete_sections["channels"] = False
                self._record_restore_failure(
                    report,
                    "данные канала",
                    ValueError("Элемент списка каналов имеет неверный формат."),
                )
                continue
            channel_id = channel_data.get("id")
            channel_type = channel_data.get("type", "text")
            channel_label = f"канал «{channel_data.get('name', channel_id)}»"
            if channel_id is None or not isinstance(channel_data.get("name"), str):
                safe_to_delete_sections["channels"] = False
                self._record_restore_failure(
                    report,
                    channel_label,
                    ValueError("В резервной копии не хватает ID или имени канала."),
                )
                continue
            channel = channel_map.get(channel_id)
            if channel is None:
                channel = self.state_manager.get_restored_object(
                    guild,
                    "channel",
                    channel_id,
                )
            category_id = channel_data.get("category_id")
            category = category_map.get(category_id) if category_id is not None else None
            if channel is None:
                expected_category_name = next(
                    (
                        data.get("name")
                        for data in backup_data["categories"]
                        if isinstance(data, dict) and data.get("id") == category_id
                    ),
                    None,
                )
                candidates = [
                        existing_channel
                        for existing_channel in guild.channels
                        if existing_channel.id not in matched_channel_ids
                        and existing_channel.name == channel_data.get("name")
                        and self._channel_matches_type(existing_channel, channel_type)
                ]
                if category is not None:
                    same_category = [
                        candidate
                        for candidate in candidates
                        if candidate.category_id == category.id
                    ]
                    if same_category:
                        candidates = same_category
                elif category_id is None:
                    root_channels = [
                        candidate
                        for candidate in candidates
                        if candidate.category_id is None
                    ]
                    if root_channels:
                        candidates = root_channels
                elif expected_category_name is not None:
                    same_category = [
                        candidate
                        for candidate in candidates
                        if getattr(candidate.category, "name", None)
                        == expected_category_name
                    ]
                    if same_category:
                        candidates = same_category
                if len(candidates) == 1:
                    channel = candidates[0]
                elif len(candidates) > 1:
                    protected_channel_ids.update(
                        candidate.id for candidate in candidates
                    )
                    self._record_restore_failure(
                        report,
                        channel_label,
                        ValueError("Найдено несколько подходящих каналов; сопоставление неоднозначно."),
                    )
                    continue
            if channel is not None and not self._channel_matches_type(channel, channel_type):
                self._record_restore_failure(
                    report,
                    channel_label,
                    TypeError("Тип существующего канала не совпадает с резервной копией."),
                )
                matched_channel_ids.add(channel.id)
                continue
            if (
                channel_type == "forum"
                and channel is not None
                and channel.is_media() != channel_data.get("media", False)
            ):
                self._record_restore_failure(
                    report,
                    channel_label,
                    TypeError("Нельзя изменить тип существующего форумного канала."),
                )
                matched_channel_ids.add(channel.id)
                continue
            if channel is not None:
                channel_map[channel_id] = channel
                matched_channel_ids.add(channel.id)
                self.state_manager.remember_restored_object(
                    guild.id,
                    "channel",
                    channel_id,
                    channel,
                )
            if category_id is not None and category is None:
                self._record_restore_failure(
                    report,
                    f"категория канала «{channel_data.get('name', channel_id)}»",
                    LookupError("Категория из резервной копии не восстановлена."),
                )
                continue

            try:
                channel_options = self._channel_restore_options(
                    channel_data,
                    channel_type,
                    category,
                )
            except (KeyError, TypeError, ValueError) as e:
                self._record_restore_failure(report, channel_label, e)
                continue

            if channel is None:
                create_method = self._channel_create_method(guild, channel_type)
                if create_method is None:
                    self._record_restore_failure(
                        report,
                        channel_label,
                        ValueError(f"Тип канала «{channel_type}» не поддерживается."),
                    )
                    continue
                create_options = dict(channel_options)
                create_options.pop("position", None)
                if channel_type in ("text", "news"):
                    create_options["news"] = channel_type == "news"
                elif channel_type == "forum":
                    create_options["media"] = channel_data.get("media", False)
                elif channel_type == "stage":
                    create_options.pop("topic", None)
                succeeded, channel = await self._attempt_restore(
                    report,
                    channel_label,
                    lambda create_method=create_method, create_options=create_options: create_method(
                        **create_options
                    ),
                )
            else:
                succeeded, updated_channel = await self._attempt_restore(
                    report,
                    channel_label,
                    lambda channel=channel, channel_options=channel_options: channel.edit(
                        **channel_options
                    ),
                )
                channel = updated_channel or channel
            if not succeeded or channel is None:
                continue
            channel_map[channel_id] = channel
            matched_channel_ids.add(channel.id)
            self.state_manager.remember_restored_object(
                guild.id,
                "channel",
                channel_id,
                channel,
            )
            if channel_type == "stage" and channel.topic != channel_data.get("topic"):
                await self._attempt_restore(
                    report,
                    f"тему {channel_label}",
                    lambda channel=channel, channel_data=channel_data: channel.edit(
                        topic=channel_data.get("topic"),
                        reason="Server Backup: Восстановление темы stage-канала",
                    ),
                )
            if "permissions" in channel_data:
                await self._restore_overwrites_exact(
                    guild,
                    role_map,
                    channel,
                    channel_data["permissions"],
                    channel_label,
                    report,
                )

        if safe_to_delete_sections["channels"]:
            for channel in original_channels:
                if (
                    channel.id in matched_channel_ids
                    or channel.id in protected_channel_ids
                ):
                    continue
                await self._attempt_restore(
                    report,
                    f"удаление лишнего канала «{channel.name}»",
                    lambda channel=channel: channel.delete(
                        reason="Server Backup: Удаление отсутствующего в копии канала",
                    ),
                )

        if safe_to_delete_sections["categories"]:
            for category in original_categories:
                if category.id in matched_category_ids:
                    continue
                await self._attempt_restore(
                    report,
                    f"удаление лишней категории «{category.name}»",
                    lambda category=category: category.delete(
                        reason="Server Backup: Удаление отсутствующей в копии категории",
                    ),
                )

        if safe_to_delete_sections["roles"]:
            for role in original_roles:
                if role.id in matched_role_ids or role.id == guild.id:
                    continue
                if getattr(role, "managed", False):
                    self._record_restore_failure(
                        report,
                        f"удаление лишней роли «{role.name}»",
                        ValueError("Управляемую роль нельзя удалить вручную."),
                    )
                    continue
                await self._attempt_restore(
                    report,
                    f"удаление лишней роли «{role.name}»",
                    lambda role=role: role.delete(
                        reason="Server Backup: Удаление отсутствующей в копии роли",
                    ),
                )

        matched_thread_ids = set()
        archived_threads_by_parent = {}
        unavailable_archived_parents = set()
        existing_threads_by_id = {
            thread.id: thread
            for thread in getattr(guild, "threads", ())
            if thread.parent_id in matched_channel_ids
        }
        backup_parents = {
            channel.id: channel
            for channel in channel_map.values()
            if channel.id in matched_channel_ids
            and isinstance(channel, (discord.TextChannel, discord.ForumChannel))
        }
        if safe_to_delete_sections["threads"]:
            for parent in backup_parents.values():
                archived_threads_by_parent[parent.id] = []
                try:
                    if self.task_queue:
                        await self.task_queue.before_recovery_request(guild.id)
                    if isinstance(parent, discord.TextChannel):
                        for is_private in (False, True):
                            async for archived_thread in parent.archived_threads(
                                limit=None,
                                private=is_private,
                            ):
                                archived_threads_by_parent[parent.id].append(
                                    archived_thread
                                )
                    else:
                        async for archived_thread in parent.archived_threads(limit=None):
                            archived_threads_by_parent[parent.id].append(archived_thread)
                except discord.HTTPException as error:
                    unavailable_archived_parents.add(parent.id)
                    self._record_restore_failure(
                        report,
                        f"проверку архивных веток канала «{parent.name}»",
                        error,
                    )

        for thread_data in backup_data["threads"]:
            if not isinstance(thread_data, dict):
                safe_to_delete_sections["threads"] = False
                self._record_restore_failure(
                    report,
                    "данные ветки",
                    ValueError("Элемент списка веток имеет неверный формат."),
                )
                continue
            thread_id = thread_data.get("id")
            thread_name = thread_data.get("name")
            parent_id = thread_data.get("parent_id")
            thread_label = f"ветку «{thread_name or thread_id}»"
            if thread_id is None or not isinstance(thread_name, str):
                safe_to_delete_sections["threads"] = False
                self._record_restore_failure(
                    report,
                    thread_label,
                    ValueError("В резервной копии не хватает ID или имени ветки."),
                )
                continue

            parent = channel_map.get(parent_id)
            thread = guild.get_thread(thread_id) or existing_threads_by_id.get(thread_id)
            parent_threads = (
                list(existing_threads_by_id.values())
                + archived_threads_by_parent.get(getattr(parent, "id", None), [])
            )
            if thread is None:
                candidates = [
                    existing_thread
                    for existing_thread in parent_threads
                    if existing_thread.id not in matched_thread_ids
                    and existing_thread.parent_id == getattr(parent, "id", parent_id)
                    and str(existing_thread.type) == thread_data.get("type")
                    and (
                        existing_thread.id == thread_id
                        or existing_thread.name == thread_name
                    )
                ]
                thread = candidates[0] if len(candidates) == 1 else None
                if len(candidates) > 1:
                    safe_to_delete_sections["threads"] = False
                    self._record_restore_failure(
                        report,
                        thread_label,
                        ValueError("Найдено несколько подходящих веток; сопоставление неоднозначно."),
                    )
                    continue

            if thread is not None:
                if parent is not None and thread.parent_id != parent.id:
                    safe_to_delete_sections["threads"] = False
                    self._record_restore_failure(
                        report,
                        thread_label,
                        ValueError("Родительский канал ветки не совпадает с резервной копией."),
                    )
                    matched_thread_ids.add(thread.id)
                    continue
                if str(thread.type) != thread_data.get("type"):
                    safe_to_delete_sections["threads"] = False
                    self._record_restore_failure(
                        report,
                        thread_label,
                        ValueError("Тип существующей ветки не совпадает с резервной копией."),
                    )
                    matched_thread_ids.add(thread.id)
                    continue
            elif getattr(parent, "id", None) in unavailable_archived_parents:
                continue
            elif not isinstance(parent, (discord.TextChannel, discord.ForumChannel)):
                self._record_restore_failure(
                    report,
                    thread_label,
                    LookupError("Родительский текстовый или форумный канал не найден."),
                )
                continue

            if thread is None:
                if isinstance(parent, discord.ForumChannel):
                    succeeded, created = await self._attempt_restore(
                        report,
                        thread_label,
                        lambda parent=parent, thread_data=thread_data: parent.create_thread(
                            name=thread_data["name"],
                            auto_archive_duration=thread_data.get("auto_archive_duration", 1440),
                            slowmode_delay=thread_data.get("slowmode_delay", 0),
                            reason="Server Backup: Восстановление ветки",
                        ),
                    )
                    thread = created.thread if succeeded and created else None
                else:
                    thread_type = (
                        discord.ChannelType.private_thread
                        if str(thread_data.get("type")).endswith("private_thread")
                        else discord.ChannelType.public_thread
                    )
                    succeeded, thread = await self._attempt_restore(
                        report,
                        thread_label,
                        lambda parent=parent, thread_data=thread_data, thread_type=thread_type: parent.create_thread(
                            name=thread_data["name"],
                            auto_archive_duration=thread_data.get("auto_archive_duration", 1440),
                            type=thread_type,
                            invitable=thread_data.get("invitable", True),
                            slowmode_delay=thread_data.get("slowmode_delay", 0),
                            reason="Server Backup: Восстановление ветки",
                        ),
                    )
                    if not succeeded:
                        continue
            if thread is None:
                continue
            matched_thread_ids.add(thread.id)

            thread_options = {
                "name": thread_data["name"],
                "archived": thread_data.get("archived", False),
                "locked": thread_data.get("locked", False),
                "slowmode_delay": thread_data.get("slowmode_delay", 0),
                "auto_archive_duration": thread_data.get("auto_archive_duration", 1440),
                "reason": "Server Backup: Восстановление состояния ветки",
            }
            if thread.type == discord.ChannelType.private_thread:
                thread_options["invitable"] = thread_data.get("invitable", True)
            await self._attempt_restore(
                report,
                f"состояние {thread_label}",
                lambda thread=thread, thread_options=thread_options: thread.edit(**thread_options),
            )

        if safe_to_delete_sections["threads"]:
            current_threads = {
                **existing_threads_by_id,
                **{
                    thread.id: thread
                    for threads in archived_threads_by_parent.values()
                    for thread in threads
                },
            }
            for thread in current_threads.values():
                if (
                    thread.parent_id not in backup_parents
                    or thread.parent_id in unavailable_archived_parents
                    or thread.id in matched_thread_ids
                ):
                    continue
                await self._attempt_restore(
                    report,
                    f"удаление лишней ветки «{thread.name}»",
                    lambda thread=thread: thread.delete(
                        reason="Server Backup: Удаление отсутствующей в копии ветки",
                    ),
                )

        return report

    @staticmethod
    def _backup_restore_objects(guild_id: int, backup_data: Any):
        objects = [("guild", guild_id)]
        if not isinstance(backup_data, dict):
            return objects

        for section, object_type in (
            ("roles", "role"),
            ("categories", "category"),
            ("channels", "channel"),
            ("threads", "thread"),
        ):
            values = backup_data.get(section, [])
            if not isinstance(values, list):
                continue
            objects.extend(
                (object_type, item["id"])
                for item in values
                if isinstance(item, dict) and item.get("id") is not None
            )
        return objects

    def _channel_matches_type(self, channel: discord.abc.GuildChannel, channel_type: str) -> bool:
        if channel_type in ("text", "news"):
            return (
                isinstance(channel, discord.TextChannel)
                and channel.is_news() == (channel_type == "news")
            )
        if channel_type == "voice":
            return isinstance(channel, discord.VoiceChannel)
        if channel_type == "stage":
            return isinstance(channel, discord.StageChannel)
        if channel_type == "forum":
            return isinstance(channel, discord.ForumChannel)
        return False

    def _channel_restore_options(
        self,
        channel_data: Dict,
        channel_type: str,
        category: Optional[discord.CategoryChannel],
    ) -> Dict[str, Any]:
        options = {
            "name": channel_data["name"],
            "position": channel_data.get("position", 0),
            "category": category,
            "reason": "Server Backup: Восстановление канала",
        }
        if channel_type in ("text", "news"):
            options.update({
                "topic": channel_data.get("topic"),
                "nsfw": channel_data.get("nsfw", False),
                "slowmode_delay": channel_data.get("slowmode_delay", 0),
                "default_auto_archive_duration": channel_data.get(
                    "default_auto_archive_duration",
                    1440,
                ),
                "default_thread_slowmode_delay": channel_data.get(
                    "default_thread_slowmode_delay",
                    0,
                ),
            })
        elif channel_type in ("voice", "stage"):
            options.update({
                "bitrate": channel_data.get("bitrate"),
                "user_limit": channel_data.get("user_limit", 0),
                "rtc_region": channel_data.get("rtc_region"),
                "video_quality_mode": (
                    discord.VideoQualityMode(channel_data["video_quality_mode"])
                    if channel_data.get("video_quality_mode") is not None
                    else None
                ),
                "nsfw": channel_data.get("nsfw", False),
            })
            if channel_type == "stage":
                options["topic"] = channel_data.get("topic")
        elif channel_type == "forum":
            options.update({
                "topic": channel_data.get("topic"),
                "slowmode_delay": channel_data.get("slowmode_delay", 0),
                "nsfw": channel_data.get("nsfw", False),
                "default_auto_archive_duration": channel_data.get(
                    "default_auto_archive_duration",
                    1440,
                ),
                "default_thread_slowmode_delay": channel_data.get(
                    "default_thread_slowmode_delay",
                    0,
                ),
                "available_tags": self._forum_tags(channel_data.get("available_tags", [])),
            })
        else:
            raise ValueError(f"Тип канала «{channel_type}» не поддерживается.")
        return options

    def _channel_create_method(self, guild: discord.Guild, channel_type: str):
        create_methods = {
            "text": guild.create_text_channel,
            "news": guild.create_text_channel,
            "voice": guild.create_voice_channel,
            "stage": guild.create_stage_channel,
            "forum": guild.create_forum,
        }
        return create_methods.get(channel_type)

    def _forum_tags(self, tag_data: List[Dict]) -> List[discord.ForumTag]:
        tags = []
        for tag in tag_data:
            emoji_id = tag.get("emoji_id")
            emoji_name = tag.get("emoji_name")
            emoji = (
                discord.PartialEmoji(name=emoji_name or "emoji", id=emoji_id)
                if emoji_id
                else emoji_name
            )
            tags.append(
                discord.ForumTag(
                    name=tag["name"],
                    moderated=tag.get("moderated", False),
                    emoji=emoji,
                )
            )
        return tags

    async def _restore_overwrite(
        self,
        guild: discord.Guild,
        role_map: Dict[int, discord.Role],
        target_obj: Any,
        target_id_str: str,
        perm_data: Dict,
        label: str,
        report: BackupRestoreReport,
    ):
        try:
            target_id = int(target_id_str)
            overwrite = discord.PermissionOverwrite.from_pair(
                discord.Permissions(perm_data["allow"]),
                discord.Permissions(perm_data["deny"]),
            )
        except (KeyError, TypeError, ValueError) as e:
            self._record_restore_failure(report, f"права {label}", e)
            return

        target = (
            guild.get_member(target_id)
            or role_map.get(target_id)
            or guild.get_role(target_id)
            or next(
                (
                    existing_target
                    for existing_target in getattr(target_obj, "overwrites", {})
                    if existing_target.id == target_id
                ),
                None,
            )
        )
        if target is None:
            self._record_restore_failure(
                report,
                f"права {label}",
                LookupError(f"Цель с ID {target_id} не найдена на сервере."),
            )
            return
        await self._attempt_restore(
            report,
            f"права {label}",
            lambda: target_obj.set_permissions(
                target,
                overwrite=overwrite,
                reason="Server Backup: Восстановление прав",
            ),
        )

    async def _restore_overwrites_exact(
        self,
        guild: discord.Guild,
        role_map: Dict[int, discord.Role],
        target_obj: Any,
        permissions: Any,
        label: str,
        report: BackupRestoreReport,
    ):
        if not isinstance(permissions, dict):
            self._record_restore_failure(
                report,
                f"права {label}",
                ValueError("Список разрешений имеет неверный формат."),
            )
            return

        current_overwrites = getattr(target_obj, "overwrites", {})
        current_targets = {target.id: target for target in current_overwrites}
        expected_target_ids = set()
        for target_id, permission_data in permissions.items():
            try:
                numeric_target_id = int(target_id)
            except (TypeError, ValueError) as error:
                self._record_restore_failure(report, f"права {label}", error)
                continue
            target = (
                guild.get_member(numeric_target_id)
                or role_map.get(numeric_target_id)
                or guild.get_role(numeric_target_id)
                or current_targets.get(numeric_target_id)
            )
            if target is not None:
                expected_target_ids.add(target.id)
            await self._restore_overwrite(
                guild,
                role_map,
                target_obj,
                str(target_id),
                permission_data,
                label,
                report,
            )

        for target_id, target in current_targets.items():
            if target_id in expected_target_ids:
                continue
            await self._attempt_restore(
                report,
                f"удаление лишних прав {label}",
                lambda target=target: target_obj.set_permissions(
                    target,
                    overwrite=None,
                    reason="Server Backup: Удаление лишних прав",
                ),
            )

    async def check_suspicious_changes(self, guild: discord.Guild) -> bool:
        """Проверка подозрительных изменений"""

        backup_data = await self.get_latest_backup(guild.id)
        if not backup_data:
            return False
        

        backup_channels_count = len(backup_data.get("channels", []))
        current_channels_count = len(guild.channels)
        

        if backup_channels_count > 0 and current_channels_count < backup_channels_count * 0.7:
            return True
        

        backup_roles_count = len(backup_data.get("roles", []))
        current_roles_count = len([r for r in guild.roles if r.name != "@everyone"])
        

        if backup_roles_count > 0 and current_roles_count < backup_roles_count * 0.7:
            return True
        
        return False

    async def auto_restore_if_needed(self, guild: discord.Guild) -> bool:
        if not await self.check_suspicious_changes(guild):
            return False

        if not self.task_queue:
            await self.restore_from_backup(guild)
            return True

        await self.task_queue.cancel_pending_recovery(
            guild.id,
            lower_priority_than=self.task_queue.BACKUP_PRIORITY,
        )

        async def restore_backup():
            report = await self._restore_backup(guild, None)
            if not report.success:
                logger.warning(
                    "Автовосстановление сервера %s завершилось с ошибками: %s",
                    guild.id,
                    report.failed_operations,
                )
            return report

        await self.task_queue.enqueue_recovery(
            guild.id,
            ("automatic-backup",),
            restore_backup,
            priority=self.task_queue.BACKUP_PRIORITY,
        )
        return True
