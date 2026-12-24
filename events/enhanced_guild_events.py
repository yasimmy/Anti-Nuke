import discord
from discord.ext import commands
from datetime import datetime
from typing import Optional

from security.state_manager import StateManager


class EnhancedGuildEvents(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        db,
        config,
        super_anti_nuke,
        super_anti_webhook,
        protection_shadows,
        shadow_logs,
        server_backup,
        task_queue=None,
        state_manager=None,
        audit_log_finder=None,
    ):
        self.bot = bot
        self.db = db
        self.config = config
        self.super_anti_nuke = super_anti_nuke
        self.super_anti_webhook = super_anti_webhook
        self.protection_shadows = protection_shadows
        self.shadow_logs = shadow_logs
        self.server_backup = server_backup
        self.task_queue = task_queue
        self.state_manager = state_manager or StateManager(task_queue)
        self.audit_log_finder = audit_log_finder

    async def find_recent_audit_entry(self, guild, action, target_id):
        if self.audit_log_finder is None:
            return None
        return await self.audit_log_finder(guild, action, target_id)

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread):
        """Обработка удаления треда"""
        if not self.bot.is_protection_enabled(thread.guild.id):
            return
        if thread.guild.me.guild_permissions.view_audit_log:
            entry = await self.find_recent_audit_entry(
                thread.guild,
                discord.AuditLogAction.thread_delete,
                thread.id,
            )
            if entry and entry.user and entry.user.id != self.bot.user.id:
                if not await self.super_anti_nuke.check_thread_delete(thread, entry.user):
                    await self.shadow_logs.send_shadow_log(
                        "thread_nuke",
                        thread.guild,
                        f"Удалено тредов: {thread.name}",
                        entry.user,
                    )

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel):
        """Обработка обновления канала"""
        if not self.bot.is_protection_enabled(after.guild.id):
            return
        if isinstance(before, discord.TextChannel) and isinstance(after, discord.TextChannel):
            if before.guild.me.guild_permissions.view_audit_log:
                entry = await self.find_recent_audit_entry(
                    before.guild,
                    discord.AuditLogAction.channel_update,
                    after.id,
                )
                if entry and entry.user and entry.user.id != self.bot.user.id:
                    if not await self.super_anti_nuke.check_channel_edit(before, after, entry.user):
                        await self.shadow_logs.send_shadow_log(
                            "mass_channel_edit",
                            before.guild,
                            "Массовое редактирование каналов",
                            entry.user,
                        )

                    if not await self.super_anti_nuke.check_theme_change(before, after, entry.user):
                        await self.shadow_logs.send_shadow_log(
                            "mass_theme_change",
                            before.guild,
                            "Массовая смена тем",
                            entry.user,
                        )

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild):
        """Обработка обновления сервера"""
        if not self.bot.is_protection_enabled(after.id):
            return
        if after.me.guild_permissions.view_audit_log:
            entry = await self.find_recent_audit_entry(
                after,
                discord.AuditLogAction.guild_update,
                after.id,
            )
            if entry and entry.user and entry.user.id != self.bot.user.id:
                if not await self.super_anti_nuke.check_region_change(before, after, entry.user):
                    await self.shadow_logs.send_shadow_log(
                        "region_change",
                        after,
                        "Попытка изменить регион",
                        entry.user,
                    )

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        """Обработка обновления участника (для проверки 2FA)"""
        if not self.bot.is_protection_enabled(after.guild.id):
            return

        if before.guild_permissions.administrator != after.guild_permissions.administrator:

            pass

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel: discord.TextChannel):
        """Обработка обновления вебхуков"""
        if not self.bot.is_protection_enabled(channel.guild.id):
            return
        webhooks = await channel.webhooks()
        for webhook in webhooks:
            await self.super_anti_webhook.check_webhook_creation(webhook)

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel):
        """Создание канала - создание тени"""
        if not self.bot.is_protection_enabled(channel.guild.id):
            return
        if isinstance(channel, discord.TextChannel):
            await self.protection_shadows.create_shadow_channel(channel)
        elif isinstance(channel, discord.CategoryChannel):
            await self.protection_shadows.create_shadow_category(channel)

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role):
        """Создание роли - создание тени"""
        if not self.bot.is_protection_enabled(role.guild.id):
            return
        await self.protection_shadows.create_shadow_role(role)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        """Удаление канала - восстановление из тени"""
        if not self.bot.is_protection_enabled(channel.guild.id):
            return
        object_type = "category" if isinstance(channel, discord.CategoryChannel) else "channel"
        self.state_manager.invalidate_restored_object(
            channel.guild.id,
            object_type,
            channel.id,
        )

        if isinstance(channel, discord.TextChannel):
            async def restore_channel():
                return await self.protection_shadows.restore_channel(channel.guild, channel.id)

            async def log_restore():
                await self.shadow_logs.send_shadow_log(
                    "channel_restored",
                    channel.guild,
                    f"Канал восстановлен: {channel.name}",
                    None,
                )

            await self.state_manager.restore_deleted_object(
                channel.guild,
                "channel",
                channel.id,
                self.server_backup,
                restore_channel,
                log_restore,
            )
        elif isinstance(channel, discord.CategoryChannel):
            async def restore_category():
                return await self.protection_shadows.restore_category(channel.guild, channel.id)

            async def log_restore():
                await self.shadow_logs.send_shadow_log(
                    "channel_restored",
                    channel.guild,
                    f"Категория восстановлена: {channel.name}",
                    None,
                )

            await self.state_manager.restore_deleted_object(
                channel.guild,
                "category",
                channel.id,
                self.server_backup,
                restore_category,
                log_restore,
            )

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        """Удаление роли - восстановление из тени"""
        if not self.bot.is_protection_enabled(role.guild.id):
            return
        self.state_manager.invalidate_restored_object(role.guild.id, "role", role.id)

        async def restore_role():
            return await self.protection_shadows.restore_role(role.guild, role.id)

        async def log_restore():
            await self.shadow_logs.send_shadow_log(
                "role_restored",
                role.guild,
                f"Роль восстановлена: {role.name}",
                None,
            )

        await self.state_manager.restore_deleted_object(
            role.guild,
            "role",
            role.id,
            self.server_backup,
            restore_role,
            log_restore,
        )
