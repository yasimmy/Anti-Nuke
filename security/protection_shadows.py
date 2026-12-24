import discord
from discord.ext import commands
from datetime import datetime
from typing import Dict, List, Optional

from security.state_manager import StateManager


class ProtectionShadows:
    def __init__(self, bot: commands.Bot, db, config, task_queue=None, state_manager=None):
        self.bot = bot
        self.db = db
        self.config = config
        self.task_queue = task_queue
        self.state_manager = state_manager or StateManager(task_queue)
        

        self.shadow_channels: Dict[int, Dict] = {}
        self.shadow_roles: Dict[int, Dict] = {}
        self.shadow_categories: Dict[int, Dict] = {}

    async def create_shadow_channel(self, channel: discord.TextChannel):
        """Создание тени канала"""
        shadow_data = {
            "name": channel.name,
            "topic": channel.topic,
            "position": channel.position,
            "nsfw": channel.nsfw,
            "slowmode_delay": channel.slowmode_delay,
            "category_id": channel.category_id,
            "permissions": {},
            "created_at": datetime.utcnow().timestamp()
        }
        

        for target, overwrite in channel.overwrites.items():
            shadow_data["permissions"][str(target.id)] = {
                "allow": overwrite.pair()[0].value,
                "deny": overwrite.pair()[1].value
            }
        
        await self.save_shadow_to_db(channel.guild.id, "channel", channel.id, shadow_data)
        self.shadow_channels[channel.id] = shadow_data

    async def create_shadow_role(self, role: discord.Role):
        """Создание тени роли"""
        shadow_data = {
            "name": role.name,
            "color": role.color.value,
            "hoist": role.hoist,
            "mentionable": role.mentionable,
            "position": role.position,
            "permissions": role.permissions.value,
            "created_at": datetime.utcnow().timestamp()
        }
        
        await self.save_shadow_to_db(role.guild.id, "role", role.id, shadow_data)
        self.shadow_roles[role.id] = shadow_data

    async def create_shadow_category(self, category: discord.CategoryChannel):
        """Создание тени категории"""
        shadow_data = {
            "name": category.name,
            "position": category.position,
            "permissions": {},
            "created_at": datetime.utcnow().timestamp()
        }
        

        for target, overwrite in category.overwrites.items():
            shadow_data["permissions"][str(target.id)] = {
                "allow": overwrite.pair()[0].value,
                "deny": overwrite.pair()[1].value
            }
        
        await self.save_shadow_to_db(category.guild.id, "category", category.id, shadow_data)
        self.shadow_categories[category.id] = shadow_data

    async def restore_channel(self, guild: discord.Guild, channel_id: int) -> Optional[discord.TextChannel]:
        return await self.state_manager.restore_object(
            guild,
            "channel",
            channel_id,
            lambda: self._restore_channel(guild, channel_id),
        )

    async def _restore_channel(self, guild: discord.Guild, channel_id: int) -> Optional[discord.TextChannel]:
        """Восстановление канала из тени"""
        shadow_data = self.shadow_channels.get(channel_id)
        if not shadow_data:
            shadow_data = await self.load_shadow_from_db(guild.id, "channel", channel_id)
            if shadow_data:
                self.shadow_channels[channel_id] = shadow_data
        
        if not shadow_data:
            return None
        
        category = None
        if shadow_data.get("category_id"):
            category = guild.get_channel(shadow_data["category_id"])

        await self._before_recovery_request(guild)
        new_channel = await guild.create_text_channel(
            name=shadow_data["name"],
            topic=shadow_data.get("topic"),
            nsfw=shadow_data.get("nsfw", False),
            slowmode_delay=shadow_data.get("slowmode_delay", 0),
            category=category,
            reason="Protection Shadows: Автовосстановление"
        )

        await self._before_recovery_request(guild)
        await new_channel.edit(position=shadow_data.get("position", 0))

        for target_id_str, perm_data in shadow_data.get("permissions", {}).items():
            target_id = int(target_id_str)
            target = guild.get_member(target_id) or guild.get_role(target_id)
            if target:
                overwrite = discord.PermissionOverwrite.from_pair(
                    discord.Permissions(perm_data["allow"]),
                    discord.Permissions(perm_data["deny"])
                )
                await self._before_recovery_request(guild)
                await new_channel.set_permissions(target, overwrite=overwrite)

        return new_channel

    async def restore_role(self, guild: discord.Guild, role_id: int) -> Optional[discord.Role]:
        return await self.state_manager.restore_object(
            guild,
            "role",
            role_id,
            lambda: self._restore_role(guild, role_id),
        )

    async def _restore_role(self, guild: discord.Guild, role_id: int) -> Optional[discord.Role]:
        """Восстановление роли из тени"""
        shadow_data = self.shadow_roles.get(role_id)
        if not shadow_data:
            shadow_data = await self.load_shadow_from_db(guild.id, "role", role_id)
            if shadow_data:
                self.shadow_roles[role_id] = shadow_data
        
        if not shadow_data:
            return None
        
        await self._before_recovery_request(guild)
        new_role = await guild.create_role(
            name=shadow_data["name"],
            color=discord.Color(shadow_data.get("color", 0)),
            hoist=shadow_data.get("hoist", False),
            mentionable=shadow_data.get("mentionable", False),
            permissions=discord.Permissions(shadow_data.get("permissions", 0)),
            reason="Protection Shadows: Автовосстановление"
        )

        await self._before_recovery_request(guild)
        await new_role.edit(position=shadow_data.get("position", 0))
        return new_role

    async def restore_category(
        self,
        guild: discord.Guild,
        category_id: int,
    ) -> Optional[discord.CategoryChannel]:
        return await self.state_manager.restore_object(
            guild,
            "category",
            category_id,
            lambda: self._restore_category(guild, category_id),
        )

    async def _restore_category(
        self,
        guild: discord.Guild,
        category_id: int,
    ) -> Optional[discord.CategoryChannel]:
        shadow_data = self.shadow_categories.get(category_id)
        if not shadow_data:
            shadow_data = await self.load_shadow_from_db(guild.id, "category", category_id)
            if shadow_data:
                self.shadow_categories[category_id] = shadow_data
        if not shadow_data:
            return None

        overwrites = {}
        for target_id, permission_data in shadow_data.get("permissions", {}).items():
            target = guild.get_member(int(target_id)) or guild.get_role(int(target_id))
            if target:
                overwrites[target] = discord.PermissionOverwrite.from_pair(
                    discord.Permissions(permission_data["allow"]),
                    discord.Permissions(permission_data["deny"]),
                )
        await self._before_recovery_request(guild)
        return await guild.create_category(
            name=shadow_data["name"],
            overwrites=overwrites,
            position=shadow_data.get("position", 0),
            reason="Protection Shadows: Автовосстановление",
        )

    async def _before_recovery_request(self, guild: discord.Guild):
        if self.task_queue:
            await self.task_queue.before_recovery_request(guild.id)

    async def save_shadow_to_db(self, guild_id: int, shadow_type: str, item_id: int, data: Dict):
        await self.db.save_protection_shadow(guild_id, shadow_type, item_id, data)

    async def load_shadow_from_db(self, guild_id: int, shadow_type: str, item_id: int) -> Optional[Dict]:
        return await self.db.get_protection_shadow(guild_id, shadow_type, item_id)


