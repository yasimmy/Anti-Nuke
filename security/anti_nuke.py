import asyncio
import logging
import math
import discord
from components_v2 import send_components_v2
from discord.ext import commands
from datetime import datetime
from typing import Optional
from weakref import WeakValueDictionary


logger = logging.getLogger(__name__)


class AntiNuke:
    default_risk_points = {
        "channels_delete": 2,
        "roles_delete": 5,
        "roles_create": 4,
        "bans": 3,
        "kicks": 2,
        "permissions": 3,
        "webhooks_create": 4,
    }

    dangerous_permission_names = (
        "administrator",
        "manage_guild",
        "manage_roles",
        "manage_channels",
        "manage_webhooks",
        "ban_members",
        "kick_members",
        "manage_messages",
    )

    def __init__(self, bot: commands.Bot, db, config, task_queue=None):
        self.bot = bot
        self.db = db
        self.config = config
        self.task_queue = task_queue
        self._risk_locks = WeakValueDictionary()

    async def check_action(
        self,
        user: discord.User,
        action_type: str,
        guild: Optional[discord.Guild] = None,
    ) -> bool:
        """Проверка действия на подозрительность. Возвращает True если действие разрешено"""
        guild = guild or getattr(user, "guild", None)
        if guild is None:
            raise ValueError("Для проверки Anti-Nuke необходимо указать сервер.")
        if not self.bot.is_protection_enabled(guild.id):
            return True
        if not self.config.is_enabled("security", "anti_nuke"):
            return True


        if user.id == guild.owner_id or user.id == self.bot.user.id:
            return True

        config = self.config.get_security_config("anti_nuke")
        max_actions = config.get(f"max_{action_type}", 3)
        time_window = config.get("time_window", 10)
        if isinstance(max_actions, bool) or not isinstance(max_actions, int) or max_actions < 1:
            max_actions = 3
        if (
            isinstance(time_window, bool)
            or not isinstance(time_window, (int, float))
            or not math.isfinite(time_window)
            or time_window <= 0
        ):
            time_window = 10
        risk_window = config.get("risk_window", 60)
        if (
            isinstance(risk_window, bool)
            or not isinstance(risk_window, (int, float))
            or not math.isfinite(risk_window)
            or risk_window <= 0
        ):
            risk_window = 60
        risk_threshold = config.get("risk_threshold", 15)
        if (
            isinstance(risk_threshold, bool)
            or not isinstance(risk_threshold, (int, float))
            or not math.isfinite(risk_threshold)
            or risk_threshold <= 0
        ):
            risk_threshold = 15
        ban_risk_threshold = config.get("ban_risk_threshold", 30)
        if (
            isinstance(ban_risk_threshold, bool)
            or not isinstance(ban_risk_threshold, (int, float))
            or not math.isfinite(ban_risk_threshold)
            or ban_risk_threshold <= 0
        ):
            ban_risk_threshold = 30
        configured_risk_points = config.get("risk_points", {})
        if not isinstance(configured_risk_points, dict):
            configured_risk_points = {}
        risk_points = configured_risk_points.get(
            action_type,
            self.default_risk_points.get(action_type, 1),
        )
        if (
            isinstance(risk_points, bool)
            or not isinstance(risk_points, (int, float))
            or not math.isfinite(risk_points)
            or risk_points < 0
        ):
            risk_points = self.default_risk_points.get(action_type, 1)

        count = await self.db.track_nuke_action(
            user.id,
            guild.id,
            action_type,
            time_window,
        )
        risk_score = await self.track_risk_action(
            user.id,
            guild.id,
            risk_points,
            risk_window,
        )
        action_limit_exceeded = count > max_actions
        risk_limit_exceeded = risk_score >= risk_threshold

        if action_limit_exceeded or risk_limit_exceeded:
            await self.handle_nuke_attempt(
                user,
                action_type,
                count,
                guild,
                risk_score,
                ban_user=risk_score >= ban_risk_threshold,
            )
            return False

        return True

    async def track_risk_action(
        self,
        user_id: int,
        guild_id: int,
        risk_points: float,
        time_window: float,
    ) -> float:
        key = (guild_id, user_id)
        lock = self._risk_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._risk_locks[key] = lock

        async with lock:
            return await self.db.track_nuke_risk(
                user_id,
                guild_id,
                risk_points,
                time_window,
            )

    async def handle_nuke_attempt(
        self,
        user: discord.User,
        action_type: str,
        count: int,
        guild: Optional[discord.Guild] = None,
        risk_score: float = 0,
        ban_user: bool = True,
    ):
        """Обработка попытки нюка"""
        guild = guild or getattr(user, "guild", None)
        if guild is None:
            raise ValueError("Для обработки Anti-Nuke необходимо указать сервер.")
        operation = lambda: self._contain_nuke_attempt(
            user,
            guild,
            action_type,
            count,
            risk_score,
            ban_user,
        )
        if self.task_queue:
            future = await self.task_queue.enqueue_security(
                guild.id,
                ("anti-nuke", user.id, ban_user),
                operation,
            )
            await future
            return
        await operation()

    async def _contain_nuke_attempt(
        self,
        user: discord.User,
        guild: discord.Guild,
        action_type: str,
        count: int,
        risk_score: float = 0,
        ban_user: bool = True,
    ):
        member = guild.get_member(user.id)
        if member is None:
            try:
                member = await guild.fetch_member(user.id)
            except discord.NotFound:
                logger.warning("Нарушитель %s уже покинул сервер %s.", user.id, guild.id)
            except discord.HTTPException:
                logger.exception("Не удалось получить участника %s для снятия прав.", user.id)

        permissions_frozen = False
        if member is not None and guild.me is not None:
            removable_roles = [
                role
                for role in member.roles
                if role.id != guild.id
                and not role.managed
                and role < guild.me.top_role
                and any(
                    getattr(role.permissions, permission)
                    for permission in self.dangerous_permission_names
                )
            ]
            if removable_roles:
                try:
                    await member.remove_roles(
                        *removable_roles,
                        reason="Anti-Nuke: Экстренное снятие прав при атаке",
                        atomic=False,
                    )
                    permissions_frozen = True
                except discord.HTTPException:
                    logger.exception("Не удалось снять опасные роли с нарушителя %s.", user.id)

        try:
            webhooks = await guild.webhooks()
        except discord.HTTPException:
            logger.exception("Не удалось получить вебхуки сервера %s для блокировки.", guild.id)
        else:
            for webhook in webhooks:
                if getattr(webhook.user, "id", None) != user.id:
                    continue
                try:
                    await webhook.delete(reason="Anti-Nuke: Блокировка вебхука нарушителя")
                except discord.HTTPException:
                    logger.exception("Не удалось удалить вебхук %s нарушителя %s.", webhook.id, user.id)

        if ban_user:
            punishment = "Нарушитель заблокирован."
            try:
                await guild.ban(
                    user,
                    reason=f"Anti-Nuke: Подозрительная активность ({action_type})",
                    delete_message_seconds=0,
                )
            except discord.HTTPException:
                logger.exception("Не удалось заблокировать нарушителя %s.", user.id)
                if member is None:
                    punishment = "Не удалось заблокировать нарушителя."
                else:
                    try:
                        await member.kick(reason=f"Anti-Nuke: Подозрительная активность ({action_type})")
                        punishment = "Нарушитель исключён."
                    except discord.HTTPException:
                        logger.exception("Не удалось исключить нарушителя %s.", user.id)
                        punishment = "Не удалось заблокировать или исключить нарушителя."
        elif permissions_frozen:
            punishment = "Опасные роли сняты; блокировка не применялась."
        else:
            punishment = "Порог риска превышен, но опасные роли снять не удалось."

        await self.log_nuke_attempt(
            user,
            action_type,
            count,
            guild,
            punishment,
            risk_score,
        )

    async def log_nuke_attempt(
        self,
        user: discord.User,
        action_type: str,
        count: int,
        guild: Optional[discord.Guild] = None,
        result: str = "Нарушитель заблокирован.",
        risk_score: float = 0,
    ):
        """Логирование попытки нюка"""
        log_channel_id = self.config.get_channel("security_logs")
        if not log_channel_id:
            return

        guild = guild or getattr(user, "guild", None)
        if guild is None:
            raise ValueError("Для записи события Anti-Nuke необходимо указать сервер.")
        log_channel = guild.get_channel(int(log_channel_id))
        if not log_channel:
            return

        action_names = {
            "channels_delete": "Массовое удаление каналов",
            "roles_delete": "Удаление ролей",
            "roles_create": "Массовое создание ролей",
            "bans": "Массовые баны",
            "kicks": "Массовые кики",
            "webhooks_create": "Создание вебхуков",
            "permissions": "Изменение прав ролей"
        }

        embed = discord.Embed(
            title="Обнаружена подозрительная серия действий",
            description=f"Участник: {user.mention}\nID: {user.id}\nДействие: {action_names.get(action_type, action_type)}\nКоличество: {count}",
            color=discord.Color.red(),
            timestamp=datetime.utcnow()
        )
        embed.set_author(name=str(user), icon_url=user.display_avatar.url)
        embed.add_field(name="Результат", value=result, inline=False)
        embed.add_field(name="Сумма риска", value=f"{risk_score:g}", inline=True)

        await send_components_v2(log_channel.send, embed=embed)

    async def handle_role_delete(self, role: discord.Role):
        """Обработка удаления роли (для восстановления)"""
        if not self.config.is_enabled("security", "anti_nuke"):
            return


        if role.guild.me.top_role <= role:

            await self.log_nuke_attempt(
                role.guild.me,
                "role_delete_bot",
                1
            )


