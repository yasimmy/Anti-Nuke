import discord
from components_v2 import send_components_v2
from discord.ext import commands
from datetime import datetime
from typing import Optional

class AntiBot:
    def __init__(self, bot: commands.Bot, db, config):
        self.bot = bot
        self.db = db
        self.config = config

    async def check_bot_join(self, member: discord.Member) -> bool:
        """Проверка бота при присоединении. Возвращает True если бот разрешён"""
        if not self.bot.is_protection_enabled(member.guild.id):
            return True
        if not self.config.is_enabled("security", "anti_bot"):
            return True

        if not member.bot:
            return True

        bot_id = member.id
        is_whitelisted = await self.db.is_bot_whitelisted(bot_id)

        if not is_whitelisted:

            await self.log_bot_attempt(member, "Неавторизованный бот попытался присоединиться")
            

            try:
                await member.ban(reason="Неавторизованный бот (Anti-Bot система)")
            except Exception as e:
                try:
                    await member.kick(reason="Неавторизованный бот (Anti-Bot система)")
                except Exception as e:
                    print(f"Ошибка обработки: {e}")

            return False

        return True

    async def log_bot_attempt(self, member: discord.Member, reason: str):
        """Логирование попытки добавления бота"""
        log_channel_id = self.config.get_channel("security_logs")
        if not log_channel_id:
            return

        guild = member.guild
        log_channel = guild.get_channel(int(log_channel_id))
        if not log_channel:
            return

        embed = discord.Embed(
            title="Бот заблокирован",
            description=f"Бот: {member.mention}\nID: {member.id}\nПричина: {reason}",
            color=discord.Color.red(),
            timestamp=datetime.utcnow()
        )
        embed.set_author(name=str(member), icon_url=member.display_avatar.url)
        embed.add_field(name="Результат", value="Бот заблокирован.", inline=False)

        await send_components_v2(log_channel.send, embed=embed)

    async def add_to_whitelist(self, bot_id: int, added_by: int):
        """Добавление бота в whitelist"""
        await self.db.add_bot_to_whitelist(bot_id, added_by)


