import discord
from discord.ext import commands
from datetime import datetime
from typing import Optional

class AntiPermissionElevation:
    def __init__(self, bot: commands.Bot, db, config, moderator_logs):
        self.bot = bot
        self.db = db
        self.config = config
        self.moderator_logs = moderator_logs
        self.owner_id = self.config.get_owner_id()

    async def check_role_update(
        self,
        before: discord.Role,
        after: discord.Role,
        moderator: discord.User,
    ) -> bool:
        """Проверка обновления роли на повышение прав"""
        configured_owner_id = self.owner_id
        guild_owner_id = before.guild.owner_id
        if moderator.id in (configured_owner_id, guild_owner_id, self.bot.user.id):
            return True

        if await self.is_permission_elevation(before, after, moderator):
            try:
                await after.edit(permissions=before.permissions, reason="Anti-Permission Elevation: Отмена повышения прав")
                await self.moderator_logs.log_moderator_action(
                    after.guild,
                    "permission_elevation_blocked",
                    moderator,
                    None,
                    "Попытка повышения прав",
                    f"Роль: {after.name}"
                )
                return False
            except Exception as e:
                print(f"Ошибка обработки: {e}")
        return True

    async def check_member_role_add(self, member: discord.Member, role: discord.Role, moderator: discord.Member) -> bool:
        """Проверка выдачи роли на повышение прав"""
        if moderator.id == self.owner_id or moderator.id == moderator.guild.owner_id:
            return True
        

        if role.permissions.administrator or role.permissions.manage_guild:

            try:
                await member.remove_roles(role, reason="Anti-Permission Elevation: Отмена повышения прав")
                await self.moderator_logs.log_moderator_action(
                    member.guild,
                    "permission_elevation_blocked",
                    moderator,
                    member,
                    "Попытка выдать опасную роль",
                    f"Роль: {role.name}"
                )
                return False
            except Exception as e:
                print(f"Ошибка обработки: {e}")
        
        return True

    async def is_permission_elevation(self, before: discord.Role, after: discord.Role, user: discord.Member) -> bool:
        """Проверка, является ли это повышением прав"""

        dangerous_perms = [
            'administrator',
            'manage_guild',
            'manage_roles',
            'manage_channels'
        ]
        
        before_perms = before.permissions
        after_perms = after.permissions
        
        for perm in dangerous_perms:
            if not getattr(before_perms, perm) and getattr(after_perms, perm):

                return True
        
        return False


