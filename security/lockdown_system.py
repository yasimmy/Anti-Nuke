import discord
from components_v2 import send_components_v2
from discord.ext import commands
from datetime import datetime
from typing import Optional

class LockdownSystem:
    def __init__(self, bot: commands.Bot, db, config):
        self.bot = bot
        self.db = db
        self.config = config
        self.owner_id = self.config.get_owner_id()
        

        self.full_lockdown_active: Dict[int, bool] = {}
        self.raid_lockdown_active: Dict[int, bool] = {}

    async def enable_full_lockdown(self, guild: discord.Guild):
        """Включение FULL LOCKDOWN MODE"""
        self.full_lockdown_active[guild.id] = True
        

        try:
            await guild.default_role.edit(permissions=discord.Permissions(
                create_instant_invite=False,
                manage_channels=False,
                manage_roles=False,
                send_messages=False,
                send_messages_in_threads=False,
                create_public_threads=False,
                create_private_threads=False
            ))
        except Exception as e:
            print(f"Ошибка обработки: {e}")
        

        for channel in guild.channels:
            if isinstance(channel, discord.TextChannel):
                try:
                    await channel.set_permissions(guild.default_role, send_messages=False)
                except Exception as e:
                    print(f"Ошибка обработки: {e}")
        
        await self.log_lockdown_event(guild, "full_lockdown_enabled", "Полная блокировка сервера активирована")

    async def disable_full_lockdown(self, guild: discord.Guild):
        """Отключение FULL LOCKDOWN MODE"""
        self.full_lockdown_active[guild.id] = False
        

        try:
            await guild.default_role.edit(permissions=discord.Permissions.all())
        except Exception as e:
            print(f"Ошибка обработки: {e}")
        

        for channel in guild.channels:
            if isinstance(channel, discord.TextChannel):
                try:
                    await channel.set_permissions(guild.default_role, send_messages=True)
                except Exception as e:
                    print(f"Ошибка обработки: {e}")
        
        await self.log_lockdown_event(guild, "full_lockdown_disabled", "Полная блокировка сервера отключена")

    async def enable_raid_lockdown(self, guild: discord.Guild):
        """Включение RAID LOCKDOWN MODE"""
        self.raid_lockdown_active[guild.id] = True
        

        for channel in guild.channels:
            if isinstance(channel, discord.TextChannel):
                try:
                    await channel.set_permissions(guild.default_role, send_messages=False)
                except Exception as e:
                    print(f"Ошибка обработки: {e}")
        
        await self.log_lockdown_event(guild, "raid_lockdown_enabled", "RAID блокировка активирована")

    async def disable_raid_lockdown(self, guild: discord.Guild):
        """Отключение RAID LOCKDOWN MODE"""
        self.raid_lockdown_active[guild.id] = False
        

        for channel in guild.channels:
            if isinstance(channel, discord.TextChannel):
                try:
                    await channel.set_permissions(guild.default_role, send_messages=True)
                except Exception as e:
                    print(f"Ошибка обработки: {e}")
        
        await self.log_lockdown_event(guild, "raid_lockdown_disabled", "RAID блокировка отключена")

    async def check_lockdown(self, guild: discord.Guild) -> bool:
        """Проверка, активна ли блокировка"""
        return self.full_lockdown_active.get(guild.id, False) or self.raid_lockdown_active.get(guild.id, False)

    async def log_lockdown_event(self, guild: discord.Guild, event_type: str, details: str):
        """Логирование событий блокировки"""
        log_channel_id = self.config.get_channel("security_logs")
        if not log_channel_id:
            return

        log_channel = guild.get_channel(int(log_channel_id))
        if not log_channel:
            return

        embed = discord.Embed(
            title=f"Блокировка сервера: {event_type}",
            description=f"Сервер: {guild.name}\nID: {guild.id}\nСведения: {details}",
            color=discord.Color.dark_grey(),
            timestamp=datetime.utcnow()
        )

        await send_components_v2(log_channel.send, embed=embed)


