import discord
from components_v2 import send_components_v2
from dataclasses import dataclass
from discord.ext import commands
from datetime import datetime
from typing import Dict, List

from security.state_manager import StateManager


@dataclass
class OwnerLockResult:
    enabled: bool
    success: bool
    failed_operations: List[str]


class OwnerLock:
    dangerous_permission_names = (
        "manage_guild",
        "manage_roles",
        "manage_channels",
        "administrator",
        "ban_members",
        "kick_members",
        "manage_messages",
    )

    def __init__(self, bot: commands.Bot, db, config, state_manager=None):
        self.bot = bot
        self.db = db
        self.config = config
        self.state_manager = state_manager or StateManager()
        self.owner_id = self.config.get_owner_id()
        self.locked_guilds: Dict[int, bool] = {}
        self.saved_permissions: Dict[int, Dict[int, Dict]] = {}

    async def is_locked(self, guild_id: int) -> bool:
        if guild_id in self.locked_guilds:
            return self.locked_guilds[guild_id]
        snapshot = await self.db.get_owner_lock_snapshot(guild_id)
        if snapshot is None:
            self.locked_guilds[guild_id] = False
            return False
        self.saved_permissions[guild_id] = snapshot
        self.locked_guilds[guild_id] = True
        return True

    async def enable_owner_lock(self, guild: discord.Guild) -> OwnerLockResult:
        async with self.state_manager.lock_objects(guild.id, [("owner-lock", guild.id)]):
            return await self._enable_owner_lock(guild)

    async def _enable_owner_lock(self, guild: discord.Guild) -> OwnerLockResult:
        existing_snapshot = await self.db.get_owner_lock_snapshot(guild.id)
        if existing_snapshot is not None:
            self.saved_permissions[guild.id] = existing_snapshot
            self.locked_guilds[guild.id] = True
            return OwnerLockResult(True, True, [])

        roles = {}
        failed_operations = []
        configured_role_ids = self.config.get("roles", "admin", default=[])
        if isinstance(configured_role_ids, str):
            configured_role_ids = [configured_role_ids]
        elif not isinstance(configured_role_ids, list):
            configured_role_ids = []

        for configured_role_id in configured_role_ids:
            try:
                role_id = int(configured_role_id)
            except (TypeError, ValueError):
                failed_operations.append(f"Некорректный ID роли администратора: {configured_role_id}")
                continue
            role = guild.get_role(role_id)
            if role is None:
                failed_operations.append(f"Роль администратора {role_id} не найдена")
                continue
            roles[role.id] = role

        for member in guild.members:
            if (
                member.guild_permissions.administrator
                and member.id != self.owner_id
                and member.id != guild.owner_id
            ):
                for role in member.roles:
                    roles[role.id] = role

        async with self.state_manager.lock_objects(
            guild.id,
            [("role", role_id) for role_id in roles],
        ):
            existing_snapshot = await self.db.get_owner_lock_snapshot(guild.id)
            if existing_snapshot is not None:
                self.saved_permissions[guild.id] = existing_snapshot
                self.locked_guilds[guild.id] = True
                return OwnerLockResult(True, True, [])

            roles = {
                role_id: role
                for role_id, role in roles.items()
                if self._has_dangerous_permissions(role)
            }
            snapshot = {
                role_id: {
                    "permissions": role.permissions.value,
                    "name": role.name,
                }
                for role_id, role in roles.items()
            }
            await self.db.save_owner_lock_snapshot(guild.id, snapshot)
            self.saved_permissions[guild.id] = snapshot
            self.locked_guilds[guild.id] = True

            for role in roles.values():
                permissions = role.permissions
                permissions.update(**{name: False for name in self.dangerous_permission_names})
                try:
                    await role.edit(
                        permissions=permissions,
                        reason="Owner Lock: Блокировка опасных прав",
                    )
                except discord.HTTPException as error:
                    failed_operations.append(
                        f"{role.name} (ID {role.id}): {error}"
                    )

        details = "Owner Lock активирован"
        if failed_operations:
            details = "Owner Lock активирован не полностью"
        await self.log_owner_lock(guild, "enabled", details)
        return OwnerLockResult(True, not failed_operations, failed_operations)

    async def disable_owner_lock(self, guild: discord.Guild) -> OwnerLockResult:
        async with self.state_manager.lock_objects(guild.id, [("owner-lock", guild.id)]):
            return await self._disable_owner_lock(guild)

    async def _disable_owner_lock(self, guild: discord.Guild) -> OwnerLockResult:
        snapshot = self.saved_permissions.get(guild.id)
        if snapshot is None:
            snapshot = await self.db.get_owner_lock_snapshot(guild.id)
        if snapshot is None:
            is_locked = self.locked_guilds.get(guild.id, False)
            if is_locked:
                return OwnerLockResult(
                    True,
                    False,
                    ["Снимок исходных прав ролей отсутствует; права не изменены."],
                )
            return OwnerLockResult(False, True, [])

        self.saved_permissions[guild.id] = snapshot
        self.locked_guilds[guild.id] = True
        failed_operations = []
        async with self.state_manager.lock_objects(
            guild.id,
            [("role", role_id) for role_id in snapshot],
        ):
            for role_id, saved_data in snapshot.items():
                role = guild.get_role(role_id)
                if role is None:
                    failed_operations.append(f"Роль {saved_data.get('name', role_id)} (ID {role_id}) не найдена")
                    continue
                permissions = discord.Permissions(int(saved_data["permissions"]))
                try:
                    await role.edit(
                        permissions=permissions,
                        reason="Owner Lock: Восстановление исходных прав",
                    )
                except discord.HTTPException as error:
                    failed_operations.append(f"{role.name} (ID {role.id}): {error}")

            if not failed_operations:
                await self.db.delete_owner_lock_snapshot(guild.id)
                self.saved_permissions.pop(guild.id, None)
                self.locked_guilds[guild.id] = False

        if failed_operations:
            await self.log_owner_lock(guild, "restore_failed", "Не все права ролей удалось восстановить")
            return OwnerLockResult(True, False, failed_operations)

        await self.log_owner_lock(guild, "disabled", "Исходные права ролей восстановлены")
        return OwnerLockResult(False, True, [])

    def _has_dangerous_permissions(self, role: discord.Role) -> bool:
        return any(
            getattr(role.permissions, name)
            for name in self.dangerous_permission_names
        )

    async def log_owner_lock(self, guild: discord.Guild, action: str, details: str):
        log_channel_id = self.config.get_channel("security_logs")
        if not log_channel_id:
            return

        log_channel = guild.get_channel(int(log_channel_id))
        if not log_channel:
            return

        embed = discord.Embed(
            title=f"Блокировка модераторов: {action}",
            description=f"Сервер: {guild.name}\nID: {guild.id}\nСведения: {details}",
            color=discord.Color.dark_grey(),
            timestamp=datetime.utcnow()
        )

        await send_components_v2(log_channel.send, embed=embed)
