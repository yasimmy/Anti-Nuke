import discord
from components_v2 import send_components_v2
from discord.ext import commands
from datetime import datetime
from typing import Optional

class ShadowLogs:
    def __init__(self, bot: commands.Bot, config):
        self.bot = bot
        self.config = config
        self.owner_id = self.config.get_owner_id()

    async def send_shadow_log(self, event_type: str, guild: Optional[discord.Guild], details: str, user: Optional[discord.Member] = None):
        """Отправка невидимого лога владельцу в ЛС"""
        owner_id = self.owner_id
        if guild is not None and owner_id is None:
            owner_id = guild.owner_id
        owner = self.bot.get_user(owner_id) if owner_id is not None else None
        if not owner:
            return
        
        try:
            embed = discord.Embed(
                title=f"Событие безопасности: {event_type}",
                description=f"Событие: {event_type}\n" +
                           (f"Сервер: {guild.name}\nID сервера: {guild.id}\n" if guild else "") +
                           (f"Участник: {user.name}\nID участника: {user.id}\n" if user else "") +
                           f"Сведения: {details}",
                color=discord.Color.dark_grey(),
                timestamp=datetime.utcnow()
            )
            
            await send_components_v2(owner.send, embed=embed)
        except Exception as e:
            print(f"Ошибка отправки shadow log: {e}")


