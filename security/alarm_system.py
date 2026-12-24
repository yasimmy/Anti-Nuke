import discord
from components_v2 import send_components_v2
from discord.ext import commands
from datetime import datetime
from typing import List

class AlarmSystem:
    def __init__(self, bot: commands.Bot, db, config, lockdown_system):
        self.bot = bot
        self.db = db
        self.config = config
        self.lockdown_system = lockdown_system
        self.owner_id = self.config.get_owner_id()

    async def trigger_alarm(self, guild: discord.Guild, alarm_type: str, details: str):
        """Активация Alarm Mode"""

        await self.notify_moderators(guild, alarm_type, details)
        

        await self.lockdown_system.enable_full_lockdown(guild)
        

        try:

            pass
        except Exception as e:
            print(f"Ошибка обработки: {e}")
        

        await self.log_alarm(guild, alarm_type, details)

    async def notify_moderators(self, guild: discord.Guild, alarm_type: str, details: str):
        """Уведомление модераторов"""
        admin_role_id = self.config.get_role("admin")
        moderators = []
        
        if admin_role_id:
            admin_role = guild.get_role(int(admin_role_id))
            if admin_role:
                moderators = [member for member in guild.members if admin_role in member.roles]
        

        for member in guild.members:
            if member.guild_permissions.administrator and member not in moderators:
                moderators.append(member)
        
        embed = discord.Embed(
            title="Тревога активирована",
            description=f"Тип: {alarm_type}\nСведения: {details}\nСервер: {guild.name}",
            color=discord.Color.red(),
            timestamp=datetime.utcnow()
        )
        
        for moderator in moderators:
            try:
                await send_components_v2(moderator.send, embed=embed)
            except Exception as e:
                print(f"Ошибка обработки: {e}")

    async def log_alarm(self, guild: discord.Guild, alarm_type: str, details: str):
        """Логирование тревоги"""
        log_channel_id = self.config.get_channel("security_logs")
        if not log_channel_id:
            return

        log_channel = guild.get_channel(int(log_channel_id))
        if not log_channel:
            return

        embed = discord.Embed(
            title="Тревога безопасности",
            description=f"Тип: {alarm_type}\nСервер: {guild.name}\nID сервера: {guild.id}\nСведения: {details}",
            color=discord.Color.red(),
            timestamp=datetime.utcnow()
        )

        await send_components_v2(log_channel.send, embed=embed)


