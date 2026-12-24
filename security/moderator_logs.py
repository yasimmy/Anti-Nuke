import discord
from components_v2 import send_components_v2
from discord.ext import commands
from datetime import datetime
from typing import Optional

class ModeratorLogs:
    def __init__(self, bot: commands.Bot, config):
        self.bot = bot
        self.config = config

    async def log_moderator_action(self, guild: discord.Guild, action_type: str, moderator: discord.Member, 
                                  target: Optional[discord.Member] = None, reason: Optional[str] = None, 
                                  details: Optional[str] = None):
        """Логирование действий модераторов"""
        log_channel_id = self.config.get_channel("moderator_action_logs")
        if not log_channel_id:
            return

        log_channel = guild.get_channel(int(log_channel_id))
        if not log_channel:
            return

        action_names = {
            "mute": "Ограничил",
            "unmute": "Снял ограничение",
            "ban": "Заблокировал",
            "unban": "Разблокировал",
            "kick": "Исключил",
            "warn": "Выдал предупреждение",
            "delete": "Удалил",
            "clear": "Очистил сообщения",
            "role_add": "Выдал роль",
            "role_remove": "Снял роль"
        }

        action_name = action_names.get(action_type, action_type)

        description = f"Модератор: {moderator.name}\nID: {moderator.id}\n"
        
        if target:
            description += f"Участник: {target.name}\nID участника: {target.id}\n"
        
        if reason:
            description += f"Причина: {reason}\n"
        
        if details:
            description += f"Сведения: {details}"

        embed = discord.Embed(
            title=f"{action_name}: {moderator.name}",
            description=description,
            color=discord.Color.dark_grey(),
            timestamp=datetime.utcnow()
        )

        await send_components_v2(log_channel.send, embed=embed)


