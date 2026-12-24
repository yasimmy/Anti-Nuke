import asyncio
import discord
from discord.ext import commands
import aiohttp
from datetime import timedelta
import time
from typing import Optional
from weakref import WeakValueDictionary

from security.state_manager import StateManager


class GuildEvents(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        db,
        config,
        anti_nuke,
        advanced_protection,
        anti_permission_elevation,
        state_manager=None,
    ):
        self.bot = bot
        self.db = db
        self.config = config
        self.anti_nuke = anti_nuke
        self.advanced_protection = advanced_protection
        self.anti_permission_elevation = anti_permission_elevation
        self.state_manager = state_manager or StateManager()
        self.audit_log_cache = {}
        self.processed_audit_entries = {}
        self.audit_log_locks = WeakValueDictionary()

    async def find_recent_audit_entry(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int,
    ) -> Optional[discord.AuditLogEntry]:
        now = time.monotonic()
        cutoff = discord.utils.utcnow() - timedelta(seconds=30)
        cached = self.audit_log_cache.get(guild.id)
        if cached and now - cached[0] <= 0.5:
            match = self._find_audit_match(cached[1], action, target_id, cutoff)
            if match:
                return match

        lock = self.audit_log_locks.get(guild.id)
        if lock is None:
            lock = asyncio.Lock()
            self.audit_log_locks[guild.id] = lock

        async with lock:
            now = time.monotonic()
            cutoff = discord.utils.utcnow() - timedelta(seconds=30)
            cached = self.audit_log_cache.get(guild.id)
            if cached and now - cached[0] <= 0.5:
                match = self._find_audit_match(cached[1], action, target_id, cutoff)
                if match:
                    return match

            entries = await self._fetch_recent_audit_entries(guild, cutoff)
            match = self._find_audit_match(entries, action, target_id, cutoff)
            self.audit_log_cache[guild.id] = (time.monotonic(), entries)
            return match

    async def _fetch_recent_audit_entries(self, guild: discord.Guild, cutoff):
        return [
            entry
            async for entry in guild.audit_logs(limit=100, after=cutoff)
        ]

    def _find_audit_match(self, entries, action, target_id, cutoff):
        for entry in entries:
            if entry.action != action:
                continue
            if entry.created_at < cutoff:
                continue
            if getattr(entry.target, "id", None) != target_id:
                continue
            if not entry.user or entry.user.id == self.bot.user.id:
                continue
            return entry
        return None

    def claim_audit_entry(self, guild_id: int, entry: discord.AuditLogEntry) -> bool:
        now = time.monotonic()
        expired = [
            key
            for key, claimed_at in self.processed_audit_entries.items()
            if now - claimed_at > 120
        ]
        for key in expired:
            self.processed_audit_entries.pop(key, None)

        key = self._audit_entry_key(guild_id, entry)
        if key in self.processed_audit_entries:
            return False
        self.processed_audit_entries[key] = now
        return True

    def release_audit_entry(self, guild_id: int, entry: discord.AuditLogEntry):
        self.processed_audit_entries.pop(self._audit_entry_key(guild_id, entry), None)

    @staticmethod
    def _audit_entry_key(guild_id: int, entry: discord.AuditLogEntry):
        entry_id = getattr(entry, "id", None)
        if entry_id is None:
            entry_id = (
                entry.action,
                getattr(entry.target, "id", None),
                entry.created_at.timestamp(),
                getattr(entry.user, "id", None),
            )
        return guild_id, entry_id

    async def check_audit_action(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: int,
        action_type: str,
    ) -> Optional[bool]:
        if (
            not self.config.is_enabled("security", "anti_nuke")
            or not guild.me.guild_permissions.view_audit_log
        ):
            return None
        entry = await self.find_recent_audit_entry(guild, action, target_id)
        if entry is None or not self.claim_audit_entry(guild.id, entry):
            return None
        try:
            return await self.anti_nuke.check_action(entry.user, action_type, guild)
        except BaseException:
            self.release_audit_entry(guild.id, entry)
            raise

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel):
        """Обработка создания канала"""
        if not self.bot.is_protection_enabled(channel.guild.id):
            return

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        """Обработка удаления канала"""
        if not self.bot.is_protection_enabled(channel.guild.id):
            return

        await self.check_audit_action(
            channel.guild,
            discord.AuditLogAction.channel_delete,
            channel.id,
            "channels_delete",
        )

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role):
        """Обработка создания роли"""
        if not self.bot.is_protection_enabled(role.guild.id):
            return

        allowed = await self.check_audit_action(
            role.guild,
            discord.AuditLogAction.role_create,
            role.id,
            "roles_create",
        )
        if allowed is False:
            try:
                await role.delete(reason="Anti-Nuke: Массовое создание ролей")
            except discord.HTTPException as e:
                print(f"Не удалось удалить роль {role.id}: {e}")

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        """Обработка удаления роли"""
        if not self.bot.is_protection_enabled(role.guild.id):
            return

        await self.check_audit_action(
            role.guild,
            discord.AuditLogAction.role_delete,
            role.id,
            "roles_delete",
        )
        if role.guild.me.top_role <= role:
            await self.anti_nuke.handle_role_delete(role)

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role):
        """Обработка обновления роли"""
        if not self.bot.is_protection_enabled(after.guild.id):
            return

        if before.permissions != after.permissions:
            if not after.guild.me.guild_permissions.view_audit_log:
                return
            entry = await self.find_recent_audit_entry(
                after.guild,
                discord.AuditLogAction.role_update,
                after.id,
            )
            if entry is None or not self.claim_audit_entry(after.guild.id, entry):
                return

            try:
                allowed = await self.anti_nuke.check_action(
                    entry.user,
                    "permissions",
                    after.guild,
                )
            except BaseException:
                self.release_audit_entry(after.guild.id, entry)
                raise
            if allowed is False:
                try:
                    async with self.state_manager.lock_objects(
                        after.guild.id,
                        [("role", after.id)],
                    ):
                        await after.edit(
                            permissions=before.permissions,
                            reason="Anti-Nuke: Изменение прав роли",
                        )
                except discord.HTTPException as e:
                    print(f"Не удалось восстановить права роли {after.id}: {e}")
                return

            async with self.state_manager.lock_objects(
                after.guild.id,
                [("role", after.id)],
            ):
                await self.anti_permission_elevation.check_role_update(
                    before,
                    after,
                    entry.user,
                )

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.User):
        """Обработка бана пользователя"""
        if not self.bot.is_protection_enabled(guild.id):
            return

        allowed = await self.check_audit_action(
            guild,
            discord.AuditLogAction.ban,
            user.id,
            "bans",
        )
        if allowed is False:
            try:
                await guild.unban(user, reason="Anti-Nuke: Массовые баны")
            except discord.HTTPException as e:
                print(f"Не удалось отменить бан пользователя {user.id}: {e}")

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        """Обработка удаления участника (кик)"""
        if not self.bot.is_protection_enabled(member.guild.id):
            return

        await self.check_audit_action(
            member.guild,
            discord.AuditLogAction.kick,
            member.id,
            "kicks",
        )

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild):
        """Обработка обновления сервера"""
        if not self.bot.is_protection_enabled(after.id):
            return

        if self.config.is_enabled("security", "server_name_protection"):
            if before.name != after.name:
                try:
                    async with self.state_manager.lock_objects(
                        after.id,
                        [("guild", after.id)],
                    ):
                        backup = await self.db.get_server_backup(after.id)
                        if backup and backup["name"]:
                            await after.edit(name=backup["name"], reason="Защита от изменения названия")
                        else:
                            await self.db.save_server_backup(
                                after.id,
                                after.name,
                                after.icon.url if after.icon else None,
                            )
                except discord.HTTPException as e:
                    print(f"Не удалось восстановить название сервера {after.id}: {e}")


        if self.config.is_enabled("security", "server_icon_protection"):
            if before.icon != after.icon:
                try:
                    async with self.state_manager.lock_objects(
                        after.id,
                        [("guild", after.id)],
                    ):
                        backup = await self.db.get_server_backup(after.id)
                        if backup and backup["icon"]:
                            async with aiohttp.ClientSession() as session:
                                async with session.get(backup["icon"]) as response:
                                    response.raise_for_status()
                                    icon_bytes = await response.read()
                            await after.edit(
                                icon=icon_bytes,
                                reason="Защита от изменения иконки сервера"
                            )
                        else:
                            await self.db.save_server_backup(
                                after.id,
                                after.name,
                                after.icon.url if after.icon else None,
                            )
                except (discord.HTTPException, aiohttp.ClientError, OSError) as e:
                    print(f"Не удалось восстановить иконку сервера {after.id}: {e}")

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.TextChannel):
        """Обработка обновления вебхуков"""
        if not self.bot.is_protection_enabled(channel.guild.id):
            return

        anti_nuke_enabled = self.config.is_enabled("security", "anti_nuke")
        anti_webhook_enabled = self.config.is_enabled("security", "anti_webhook")
        if anti_nuke_enabled or anti_webhook_enabled:
            webhooks = await channel.webhooks()
            for webhook in webhooks:
                created_at = discord.utils.snowflake_time(webhook.id)
                if anti_nuke_enabled and created_at >= discord.utils.utcnow() - timedelta(seconds=30):
                    await self.check_audit_action(
                        channel.guild,
                        discord.AuditLogAction.webhook_create,
                        webhook.id,
                        "webhooks_create",
                    )
                if anti_webhook_enabled:
                    await self.advanced_protection.log_webhook_creation(webhook)
