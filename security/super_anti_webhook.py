import discord
from components_v2 import send_components_v2
from discord.ext import commands
from datetime import datetime
import time
from typing import Dict, List

class SuperAntiWebhook:
    def __init__(self, bot: commands.Bot, db, config):
        self.bot = bot
        self.db = db
        self.config = config
        self.owner_id = self.config.get_owner_id()
        

        self.webhook_messages: Dict[int, List[float]] = {}
        self.suspicious_webhooks: set = set()

    async def check_webhook_creation(self, webhook: discord.Webhook):
        """Проверка создания вебхука"""

        if await self.is_suspicious_webhook(webhook):
            try:
                await webhook.delete(reason="Super Anti-Webhook: Подозрительный вебхук")
                await self.log_webhook_event(webhook.guild, "webhook_deleted", webhook, "Подозрительный вебхук удалён")
            except Exception as e:
                print(f"Ошибка обработки: {e}")

    async def check_webhook_message(self, webhook: discord.Webhook):
        """Проверка сообщений от вебхука"""
        webhook_id = webhook.id
        now = time.time()
        
        if webhook_id not in self.webhook_messages:
            self.webhook_messages[webhook_id] = []
        

        self.webhook_messages[webhook_id] = [ts for ts in self.webhook_messages[webhook_id] if now - ts < 5]
        self.webhook_messages[webhook_id].append(now)
        

        if len(self.webhook_messages[webhook_id]) > 10:
            try:
                await webhook.delete(reason="Super Anti-Webhook: Спам вебхука (>10 сообщений за 5 сек)")
                await self.log_webhook_event(webhook.guild, "webhook_spam", webhook, f"{len(self.webhook_messages[webhook_id])} сообщений за 5 секунд")
                del self.webhook_messages[webhook_id]
            except Exception as e:
                print(f"Ошибка обработки: {e}")

    async def is_suspicious_webhook(self, webhook: discord.Webhook) -> bool:
        """Проверка, является ли вебхук подозрительным"""

        suspicious_patterns = [
            'raid', 'nuke', 'spam', 'bot', 'hack', 'crack',
            'discord.gg', 'http', 'www', 'free', 'nitro'
        ]
        
        webhook_name_lower = webhook.name.lower()
        for pattern in suspicious_patterns:
            if pattern in webhook_name_lower:
                return True
        
        return False

    async def log_webhook_event(self, guild: discord.Guild, event_type: str, webhook: discord.Webhook, details: str):
        """Логирование событий вебхуков"""
        log_channel_id = self.config.get_channel("security_logs")
        if not log_channel_id:
            return

        log_channel = guild.get_channel(int(log_channel_id))
        if not log_channel:
            return

        embed = discord.Embed(
            title=f"Событие вебхука: {event_type}",
            description=f"Вебхук: {webhook.name}\nID: {webhook.id}\nКанал: {webhook.channel.mention if webhook.channel else 'Неизвестно'}\nСведения: {details}",
            color=discord.Color.dark_grey(),
            timestamp=datetime.utcnow()
        )

        await send_components_v2(log_channel.send, embed=embed)


