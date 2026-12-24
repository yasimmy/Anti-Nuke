import asyncio
import hashlib
import logging
import math
import re
import time
import unicodedata
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Deque, Dict, List, Optional, Sequence, Tuple

import discord
from discord.ext import commands

from components_v2 import send_components_v2


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JoinFingerprint:
    observed_at: float
    member_id: int
    normalized_name: str
    created_on: date
    account_age_days: float
    avatar_key: Optional[str]


@dataclass
class MemberActivity:
    last_message_at: float


@dataclass(frozen=True)
class MessageFingerprint:
    observed_at: float
    channel_id: int
    normalized_content: str
    content_hash: str


class AntiRaid:
    spam_rule_name = "Anti-Nuke Anti-Raid: server-side spam filter"
    mention_rule_name = "Anti-Nuke Anti-Raid: mention raid protection"
    max_tracked_joins = 200
    max_tracked_users = 5000
    max_messages_per_user = 20

    def __init__(self, bot: commands.Bot, db, config):
        self.bot = bot
        self.db = db
        self.config = config
        self.join_tracking: Dict[int, Deque[JoinFingerprint]] = {}
        self._guild_locks: Dict[int, asyncio.Lock] = {}
        self._active_raids: Dict[int, float] = {}
        self._member_activity: OrderedDict[Tuple[int, int], MemberActivity] = OrderedDict()
        self._message_tracking: OrderedDict[
            Tuple[int, int],
            Deque[MessageFingerprint],
        ] = OrderedDict()
        self._message_mitigation_cooldowns: Dict[Tuple[int, int], float] = {}
        self._newcomer_violations: Dict[Tuple[int, int], Deque[float]] = {}
        self._incident_automod_rules: Dict[int, set[int]] = {}
        self._invite_paused_by_bot: Dict[int, float] = {}
        self._original_invite_pause: Dict[int, Optional[datetime]] = {}

    async def check_join(self, member: discord.Member) -> bool:
        if not self.bot.is_protection_enabled(member.guild.id):
            return True
        if not self.config.is_enabled("security", "anti_raid"):
            return True
        if member.bot:
            return True

        guild_id = member.guild.id
        config = self.config.get_security_config("anti_raid")
        now = time.monotonic()
        now_utc = discord.utils.utcnow()
        time_window = self._positive_number(config.get("time_window"), 10)
        pattern_window = self._positive_number(config.get("pattern_window"), 60)
        retention_window = max(time_window, pattern_window)
        max_joins = self._positive_integer(config.get("max_joins"), 5)
        pattern_min_accounts = max(
            3,
            self._positive_integer(config.get("pattern_min_accounts"), 3),
        )
        registration_min_accounts = max(
            pattern_min_accounts,
            self._positive_integer(config.get("registration_date_min_accounts"), 5),
        )
        recent_account_days = self._positive_number(config.get("recent_account_days"), 7)
        similarity_threshold = self._bounded_number(
            config.get("name_similarity_threshold"),
            0.86,
            0.5,
            1.0,
        )
        fingerprint = self._fingerprint(member, now, now_utc)

        lock = self._guild_locks.setdefault(guild_id, asyncio.Lock())
        async with lock:
            self._remember_member(member, now)
            history = self.join_tracking.setdefault(guild_id, deque())
            while history and now - history[0].observed_at > retention_window:
                history.popleft()
            history.append(fingerprint)
            while len(history) > self.max_tracked_joins:
                history.popleft()

            active_until = self._active_raids.get(guild_id, 0)
            if now < active_until:
                return False
            if active_until:
                self._active_raids.pop(guild_id, None)

            burst_count = sum(
                now - item.observed_at <= time_window
                for item in history
            )
            reasons = self._detect_patterns(
                list(history),
                fingerprint,
                now,
                pattern_window,
                pattern_min_accounts,
                registration_min_accounts,
                recent_account_days,
                similarity_threshold,
            )
            if burst_count <= max_joins and not reasons:
                return True

            lockdown_duration = min(
                self._positive_number(config.get("lockdown_duration"), 300),
                86400,
            )
            self._active_raids[guild_id] = now + lockdown_duration

        await self.handle_raid(
            member.guild,
            burst_count,
            reasons or ("массовый вход",),
        )
        return False

    def _remember_member(self, member: discord.Member, now: float) -> None:
        key = (member.guild.id, member.id)
        if key not in self._member_activity:
            self._member_activity[key] = MemberActivity(last_message_at=now)
        self._member_activity.move_to_end(key)
        while len(self._member_activity) > self.max_tracked_users:
            expired_key, _ = self._member_activity.popitem(last=False)
            self._message_tracking.pop(expired_key, None)
            self._message_mitigation_cooldowns.pop(expired_key, None)
            self._newcomer_violations.pop(expired_key, None)

    @staticmethod
    def _normalize_message(content: str) -> str:
        normalized = unicodedata.normalize("NFKC", content).casefold()
        normalized = "".join(
            character
            for character in normalized
            if unicodedata.category(character) not in {"Cf", "Cs"}
            and (unicodedata.category(character) != "Cc" or character in "\n\t")
        )
        return re.sub(r"\s+", " ", normalized).strip()

    @staticmethod
    def _unicode_anomalies(content: str) -> Tuple[str, ...]:
        if not content:
            return ()

        stealth_characters = {
            "\u200b",
            "\u2060",
            "\ufeff",
            "\u202a",
            "\u202b",
            "\u202c",
            "\u202d",
            "\u202e",
            "\u2066",
            "\u2067",
            "\u2068",
            "\u2069",
        }
        invisible_count = sum(character in stealth_characters for character in content)
        visible_count = sum(not character.isspace() for character in content)
        reasons = []
        if invisible_count >= 2 and invisible_count / max(visible_count, 1) >= 0.04:
            reasons.append("невидимые управляющие символы")

        scripts: Dict[str, int] = {}
        for character in content:
            if not character.isalpha():
                continue
            unicode_name = unicodedata.name(character, "")
            for script in ("LATIN", "CYRILLIC", "GREEK"):
                if script in unicode_name:
                    scripts[script] = scripts.get(script, 0) + 1
                    break
        if (
            scripts.get("LATIN", 0) >= 2
            and (scripts.get("CYRILLIC", 0) >= 2 or scripts.get("GREEK", 0) >= 2)
        ):
            reasons.append("смешение похожих алфавитов")
        return tuple(reasons)

    @staticmethod
    def _messages_are_similar(first: MessageFingerprint, second: MessageFingerprint) -> bool:
        if min(len(first.normalized_content), len(second.normalized_content)) < 8:
            return False
        if first.content_hash == second.content_hash:
            return True
        return SequenceMatcher(
            None,
            first.normalized_content[:512],
            second.normalized_content[:512],
        ).ratio() >= 0.88

    async def check_message(self, message: discord.Message) -> bool:
        guild = message.guild
        member = message.author
        if (
            guild is None
            or member.bot
            or not self.bot.is_protection_enabled(guild.id)
            or not self.config.is_enabled("security", "anti_raid")
        ):
            return True

        now = time.monotonic()
        key = (guild.id, member.id)
        self._remember_member(member, now)
        activity = self._member_activity[key]

        config = self.config.get_security_config("anti_raid")
        time_window = self._positive_number(config.get("message_window"), 10)
        required_messages = max(
            3,
            self._positive_integer(config.get("cross_channel_message_count"), 4),
        )
        required_channels = max(
            2,
            self._positive_integer(config.get("cross_channel_min_channels"), 3),
        )
        normalized_content = self._normalize_message(message.content)
        content_hash = hashlib.sha256(normalized_content.encode("utf-8")).hexdigest()
        fingerprint = MessageFingerprint(
            observed_at=now,
            channel_id=message.channel.id,
            normalized_content=normalized_content[:512],
            content_hash=content_hash,
        )
        history = self._message_tracking.setdefault(key, deque())
        self._message_tracking.move_to_end(key)
        while history and now - history[0].observed_at > time_window:
            history.popleft()
        matching_messages = [
            item
            for item in history
            if self._messages_are_similar(item, fingerprint)
        ]
        event_messages = matching_messages + [fingerprint]
        event_channels = {item.channel_id for item in event_messages}
        cross_channel_spam = (
            len(event_messages) >= required_messages
            and len(event_channels) >= required_channels
        )

        anomalies = self._unicode_anomalies(message.content)
        invite_link = bool(
            re.search(
                r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/[A-Za-z0-9-]+",
                message.content,
                re.IGNORECASE,
            )
        )
        dormant_hours = self._positive_number(config.get("sleeper_quiet_hours"), 3)
        aged_account_days = self._positive_number(
            config.get("sleeper_min_account_days"),
            365,
        )
        account_age_days = max(
            0.0,
            (discord.utils.utcnow() - member.created_at).total_seconds() / 86400,
        )
        dormant_aged_account = (
            account_age_days >= aged_account_days
            and now - activity.last_message_at >= dormant_hours * 3600
        )
        sleeper_invite = (
            dormant_aged_account
            and invite_link
        )

        history.append(fingerprint)
        while len(history) > self.max_messages_per_user:
            history.popleft()
        activity.last_message_at = now

        if cross_channel_spam:
            reason = "похожие сообщения за короткое время в нескольких каналах"
            await self._mitigate_message(
                message,
                reason,
                timeout_seconds=self._positive_integer(
                    config.get("cross_channel_timeout_seconds"),
                    600,
                ),
                activate_raid=True,
                count=len(event_messages),
            )
            return False

        if sleeper_invite:
            await self._mitigate_message(
                message,
                "ссылка-приглашение от давно созданного неактивного аккаунта",
                timeout_seconds=self._positive_integer(
                    config.get("sleeper_timeout_seconds"),
                    600,
                ),
                activate_raid=False,
                count=1,
            )
            return False

        if (
            "невидимые управляющие символы" in anomalies
            or (
                "смешение похожих алфавитов" in anomalies
                and invite_link
            )
        ):
            await self._delete_message(message, ", ".join(anomalies))
            await self.log_silent_incident(
                guild,
                "Удалено сообщение с подозрительной Unicode-обфускацией",
                ", ".join(anomalies),
                member_ids=(),
            )
            return False

        return True

    async def _mitigate_message(
        self,
        message: discord.Message,
        reason: str,
        timeout_seconds: int,
        activate_raid: bool,
        count: int,
    ) -> None:
        member = message.author
        guild = message.guild
        if guild is None:
            return
        if member.guild_permissions.administrator or member.guild_permissions.manage_messages:
            logger.warning(
                "Anti-Raid detected suspicious messages from moderator %s on guild %s: %s",
                member.id,
                guild.id,
                reason,
            )
            return

        now = time.monotonic()
        key = (guild.id, member.id)
        if now < self._message_mitigation_cooldowns.get(key, 0):
            await self._delete_message(message, reason)
            return
        self._message_mitigation_cooldowns[key] = now + min(
            max(timeout_seconds, 60),
            3600,
        )
        deleted = await self._delete_message(message, reason)
        timed_out = await self._timeout_member(
            member,
            timeout_seconds,
            reason,
        )
        member_ids = (member.id,) if timed_out else ()
        if activate_raid:
            await self.handle_raid(
                guild,
                count,
                (reason,),
                suspect_ids=member_ids,
            )
        else:
            await self.log_silent_incident(
                guild,
                "Подозрительная активность ограничена",
                f"{reason}; сообщение {'удалено' if deleted else 'не удалось удалить'}; "
                f"тайм-аут {'выдан' if timed_out else 'не удалось выдать'}",
                member_ids=member_ids,
            )

    async def _delete_message(self, message: discord.Message, reason: str) -> bool:
        try:
            await message.delete(reason=f"Anti-Raid: {reason}")
        except discord.NotFound:
            return True
        except discord.HTTPException:
            logger.exception(
                "Не удалось удалить подозрительное сообщение %s на сервере %s.",
                message.id,
                message.guild.id,
            )
            return False
        return True

    async def _timeout_member(
        self,
        member: discord.Member,
        duration_seconds: int,
        reason: str,
    ) -> bool:
        duration = min(max(duration_seconds, 60), 86400)
        try:
            await member.timeout(
                timedelta(seconds=duration),
                reason=f"Anti-Raid: {reason}",
            )
        except discord.HTTPException:
            logger.exception(
                "Не удалось временно ограничить участника %s на сервере %s.",
                member.id,
                member.guild.id,
            )
            return False
        return True

    async def check_newcomer_message(self, message: discord.Message) -> bool:
        member = message.author
        guild = message.guild
        if (
            guild is None
            or member.bot
            or not self.bot.is_protection_enabled(guild.id)
            or not self.config.is_enabled("security", "anti_raid")
        ):
            return True

        config = self.config.get_security_config("anti_raid")
        newcomer_hours = self._positive_number(
            config.get("newcomer_restriction_hours"),
            24,
        )
        if not self._is_newcomer(member, newcomer_hours):
            return True
        if getattr(message, "poll", None) is None:
            return True

        await self._delete_message(
            message,
            "опросы временно запрещены для новых участников",
        )
        await self._record_newcomer_violation(
            member,
            "попытка создать опрос",
            config,
        )
        return False

    async def check_newcomer_thread(self, thread: discord.Thread) -> bool:
        guild = thread.guild
        owner_id = thread.owner_id
        if (
            guild is None
            or owner_id is None
            or thread.type != discord.ChannelType.public_thread
            or not self.bot.is_protection_enabled(guild.id)
            or not self.config.is_enabled("security", "anti_raid")
        ):
            return True

        member = guild.get_member(owner_id)
        if member is None or member.bot:
            return True
        config = self.config.get_security_config("anti_raid")
        newcomer_hours = self._positive_number(
            config.get("newcomer_restriction_hours"),
            24,
        )
        if not self._is_newcomer(member, newcomer_hours):
            return True

        try:
            await thread.delete(reason="Anti-Raid: публичные ветки временно запрещены новичкам")
        except discord.NotFound:
            pass
        except discord.HTTPException:
            logger.exception(
                "Не удалось удалить публичную ветку %s на сервере %s.",
                thread.id,
                guild.id,
            )
        await self._record_newcomer_violation(
            member,
            "попытка создать публичную ветку",
            config,
        )
        return False

    @staticmethod
    def _is_newcomer(member: discord.Member, newcomer_hours: float) -> bool:
        joined_at = member.joined_at
        if joined_at is None:
            return False
        if joined_at.tzinfo is None:
            joined_at = joined_at.replace(tzinfo=timezone.utc)
        age_seconds = (discord.utils.utcnow() - joined_at).total_seconds()
        return 0 <= age_seconds <= newcomer_hours * 3600

    async def _record_newcomer_violation(
        self,
        member: discord.Member,
        reason: str,
        config: Dict,
    ) -> None:
        now = time.monotonic()
        self._remember_member(member, now)
        key = (member.guild.id, member.id)
        violations = self._newcomer_violations.setdefault(key, deque())
        window = self._positive_number(config.get("newcomer_violation_window"), 600)
        while violations and now - violations[0] > window:
            violations.popleft()
        violations.append(now)
        required_violations = self._positive_integer(
            config.get("newcomer_timeout_after_violations"),
            2,
        )
        member_ids = ()
        timeout_status = "не применялся"
        if len(violations) >= required_violations:
            duration = self._positive_integer(
                config.get("newcomer_timeout_seconds"),
                300,
            )
            timed_out = await self._timeout_member(member, duration, reason)
            if timed_out:
                member_ids = (member.id,)
                timeout_status = f"выдан на {min(max(duration, 60), 86400)} сек."
            else:
                timeout_status = "не удалось выдать"

        await self.log_silent_incident(
            member.guild,
            "Ограничено действие нового участника",
            f"{reason}; нарушений в окне: {len(violations)}; тайм-аут: {timeout_status}",
            member_ids=member_ids,
        )

    @staticmethod
    def _positive_number(value, default: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        if not math.isfinite(value) or value <= 0:
            return default
        return float(value)

    @staticmethod
    def _positive_integer(value, default: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return default
        return value

    @staticmethod
    def _bounded_number(value, default: float, minimum: float, maximum: float) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        if not math.isfinite(value):
            return default
        return min(max(float(value), minimum), maximum)

    @staticmethod
    def _normalize_name(name: str) -> str:
        normalized = "".join(
            character
            for character in unicodedata.normalize("NFKC", name).casefold()
            if character.isalnum()
        )
        return re.sub(r"\d+$", "", normalized)

    @classmethod
    def _fingerprint(
        cls,
        member: discord.Member,
        observed_at: float,
        now: datetime,
    ) -> JoinFingerprint:
        created_at = member.created_at
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        account_age = max(0.0, (now - created_at).total_seconds() / 86400)
        avatar_key = member.avatar.key if member.avatar else None
        return JoinFingerprint(
            observed_at=observed_at,
            member_id=member.id,
            normalized_name=cls._normalize_name(member.display_name),
            created_on=created_at.date(),
            account_age_days=account_age,
            avatar_key=avatar_key,
        )

    @staticmethod
    def _detect_patterns(
        history: Sequence[JoinFingerprint],
        current: JoinFingerprint,
        now: float,
        pattern_window: float,
        pattern_min_accounts: int,
        registration_min_accounts: int,
        recent_account_days: float,
        similarity_threshold: float,
    ) -> Tuple[str, ...]:
        cohort = [
            item
            for item in history
            if now - item.observed_at <= pattern_window
        ]
        reasons = []

        if current.avatar_key:
            matching_avatars = {
                item.member_id
                for item in cohort
                if item.avatar_key == current.avatar_key
            }
            if len(matching_avatars) >= pattern_min_accounts:
                reasons.append("совпадают пользовательские аватары")

        if len(current.normalized_name) >= 4:
            similar_names = {
                item.member_id
                for item in cohort
                if len(item.normalized_name) >= 4
                and SequenceMatcher(
                    None,
                    current.normalized_name,
                    item.normalized_name,
                ).ratio() >= similarity_threshold
            }
            if len(similar_names) >= pattern_min_accounts:
                reasons.append("похожие имена участников")

        recent_same_day = {
            item.member_id
            for item in cohort
            if item.created_on == current.created_on
            and item.account_age_days <= recent_account_days
        }
        if (
            current.account_age_days <= recent_account_days
            and len(recent_same_day) >= registration_min_accounts
        ):
            reasons.append("совпадает дата регистрации молодых аккаунтов")

        return tuple(reasons)

    async def handle_raid(
        self,
        guild: discord.Guild,
        join_count: int,
        reasons: Sequence[str] = (),
        suspect_ids: Sequence[int] = (),
    ) -> None:
        config = self.config.get_security_config("anti_raid")
        lockdown_duration = min(
            self._positive_number(config.get("lockdown_duration"), 300),
            86400,
        )
        self._active_raids[guild.id] = time.monotonic() + lockdown_duration
        invite_status = "отключена настройкой"
        automod_status = "отключена настройкой"

        if config.get("pause_invites", True):
            if guild.id not in self._original_invite_pause:
                self._original_invite_pause[guild.id] = getattr(
                    guild,
                    "invites_disabled_until",
                    None,
                )
            try:
                await guild.edit(
                    invites_disabled_until=discord.utils.utcnow()
                    + timedelta(seconds=lockdown_duration),
                    reason="Anti-Raid: временная пауза приглашений",
                )
                invite_status = f"активна {lockdown_duration} сек."
                self._invite_paused_by_bot[guild.id] = (
                    time.monotonic() + lockdown_duration
                )
            except discord.HTTPException:
                logger.exception("Не удалось приостановить приглашения сервера %s.", guild.id)
                invite_status = "не удалось включить; проверьте право Manage Server"

        if config.get("auto_moderation", True):
            automod_status = (
                "активна"
                if await self.ensure_automod_rules(guild, config)
                else "не настроена полностью; проверьте права и существующие правила"
            )

        try:
            await self.log_raid(
                guild,
                join_count,
                reasons,
                invite_status,
                automod_status,
                suspect_ids,
            )
        except discord.HTTPException:
            logger.exception("Не удалось отправить уведомление о рейде сервера %s.", guild.id)

    async def ensure_automod_rules(self, guild: discord.Guild, config: Dict) -> bool:
        try:
            rules = await guild.fetch_automod_rules()
        except discord.HTTPException:
            logger.exception("Не удалось получить AutoMod-правила сервера %s.", guild.id)
            return False

        mention_limit = min(
            max(self._positive_integer(config.get("mention_limit"), 5), 1),
            50,
        )
        rule_specs = (
            (
                self.spam_rule_name,
                discord.AutoModRuleTriggerType.spam,
                discord.AutoModTrigger(type=discord.AutoModRuleTriggerType.spam),
            ),
            (
                self.mention_rule_name,
                discord.AutoModRuleTriggerType.mention_spam,
                discord.AutoModTrigger(
                    type=discord.AutoModRuleTriggerType.mention_spam,
                    mention_limit=mention_limit,
                    mention_raid_protection=True,
                ),
            ),
        )
        actions = [
            discord.AutoModRuleAction(
                type=discord.AutoModRuleActionType.block_message,
            ),
        ]
        success = True

        for rule_name, trigger_type, trigger in rule_specs:
            existing_rule = next(
                (
                    rule
                    for rule in rules
                    if rule.trigger.type == trigger_type
                ),
                None,
            )
            if existing_rule is not None:
                if existing_rule.creator_id != getattr(self.bot.user, "id", None):
                    has_block_action = any(
                        action.type == discord.AutoModRuleActionType.block_message
                        for action in existing_rule.actions
                    )
                    mention_raid_enabled = (
                        trigger_type != discord.AutoModRuleTriggerType.mention_spam
                        or existing_rule.trigger.mention_raid_protection
                    )
                    if not existing_rule.enabled or not has_block_action or not mention_raid_enabled:
                        success = False
                    continue
                if not existing_rule.enabled:
                    self._incident_automod_rules.setdefault(guild.id, set()).add(
                        existing_rule.id
                    )
                try:
                    await existing_rule.edit(
                        name=rule_name,
                        event_type=discord.AutoModRuleEventType.message_send,
                        trigger=trigger,
                        actions=actions,
                        enabled=True,
                        reason="Anti-Raid: включение серверной AutoMod-защиты",
                    )
                except discord.HTTPException:
                    success = False
                    logger.exception(
                        "Не удалось обновить AutoMod-правило %s на сервере %s.",
                        rule_name,
                        guild.id,
                    )
                continue

            try:
                created_rule = await guild.create_automod_rule(
                    name=rule_name,
                    event_type=discord.AutoModRuleEventType.message_send,
                    trigger=trigger,
                    actions=actions,
                    enabled=True,
                    reason="Anti-Raid: создание серверной AutoMod-защиты",
                )
                rules.append(created_rule)
                created_rule_id = getattr(created_rule, "id", None)
                if created_rule_id is not None:
                    self._incident_automod_rules.setdefault(guild.id, set()).add(
                        created_rule_id
                    )
            except discord.HTTPException:
                success = False
                logger.exception(
                    "Не удалось создать AutoMod-правило %s на сервере %s.",
                    rule_name,
                    guild.id,
                )
        return success

    async def log_raid(
        self,
        guild: discord.Guild,
        join_count: int,
        reasons: Sequence[str] = (),
        invite_status: str = "неизвестно",
        automod_status: str = "неизвестно",
        suspect_ids: Sequence[int] = (),
    ) -> None:
        log_channel = self._private_moderator_channel(guild)
        if log_channel is None:
            return

        details = ", ".join(reasons) if reasons else "массовый вход"
        embed = discord.Embed(
            title="Обнаружена волна подозрительных входов",
            description=(
                f"Сервер: {guild.name}\n"
                f"Участников в окне: {join_count}\n"
                f"Признаки: {details}\n"
                f"Пауза приглашений: {invite_status}\n"
                f"Серверный AutoMod: {automod_status}."
            ),
            color=discord.Color.red(),
            timestamp=discord.utils.utcnow(),
        )
        view = AntiRaidIncidentView(
            self,
            guild.id,
            suspect_ids,
            allow_rollback=True,
        )
        await send_components_v2(log_channel.send, embed=embed, view=view)

    def _private_moderator_channel(self, guild: discord.Guild):
        channel_id = self.config.get_channel("moderator_action_logs")
        if not channel_id:
            logger.warning(
                "Anti-Raid не отправил инцидент сервера %s: не настроен moderator_action_logs.",
                guild.id,
            )
            return None

        channel = guild.get_channel(int(channel_id))
        if (
            channel is None
            or not hasattr(channel, "permissions_for")
            or not hasattr(channel, "send")
        ):
            logger.warning(
                "Anti-Raid не отправил инцидент сервера %s: канал moderator_action_logs недоступен.",
                guild.id,
            )
            return None
        permissions = channel.permissions_for(guild.default_role)
        if permissions.view_channel:
            logger.error(
                "Anti-Raid не отправил инцидент сервера %s: moderator_action_logs виден @everyone.",
                guild.id,
            )
            return None
        return channel

    async def log_silent_incident(
        self,
        guild: discord.Guild,
        title: str,
        details: str,
        member_ids: Sequence[int],
    ) -> None:
        log_channel = self._private_moderator_channel(guild)
        if log_channel is None:
            return
        member_list = ", ".join(str(member_id) for member_id in member_ids)
        description = details
        if member_list:
            description = f"{details}\nЗатронутые участники: {member_list}"
        embed = discord.Embed(
            title=title,
            description=description[:4000],
            color=discord.Color.orange(),
            timestamp=discord.utils.utcnow(),
        )
        await send_components_v2(
            log_channel.send,
            embed=embed,
            view=AntiRaidIncidentView(self, guild.id, member_ids),
        )

    async def _disable_incident_automod_rules(self, guild: discord.Guild) -> int:
        rule_ids = self._incident_automod_rules.get(guild.id, set())
        if not rule_ids:
            return 0
        try:
            rules = await guild.fetch_automod_rules()
        except discord.HTTPException:
            logger.exception(
                "Не удалось получить AutoMod-правила для отката рейда сервера %s.",
                guild.id,
            )
            raise

        disabled = 0
        for rule in rules:
            if rule.id not in rule_ids or rule.creator_id != getattr(self.bot.user, "id", None):
                continue
            try:
                await rule.edit(
                    enabled=False,
                    reason="Anti-Raid: модератор откатил режим инцидента",
                )
            except discord.HTTPException:
                logger.exception(
                    "Не удалось отключить AutoMod-правило %s на сервере %s.",
                    rule.id,
                    guild.id,
                )
                raise
            disabled += 1
        self._incident_automod_rules.pop(guild.id, None)
        return disabled

    async def rollback_incident_mode(self, guild: discord.Guild) -> None:
        if guild.id in self._original_invite_pause:
            original_pause = self._original_invite_pause[guild.id]
            if original_pause is not None and original_pause <= discord.utils.utcnow():
                original_pause = None
            await guild.edit(
                invites_disabled_until=original_pause,
                reason="Anti-Raid: модератор откатил режим инцидента",
            )
        await self._disable_incident_automod_rules(guild)
        self._original_invite_pause.pop(guild.id, None)
        self._invite_paused_by_bot.pop(guild.id, None)
        self._active_raids.pop(guild.id, None)


class AntiRaidIncidentView(discord.ui.View):
    def __init__(
        self,
        anti_raid: AntiRaid,
        guild_id: int,
        member_ids: Sequence[int],
        allow_rollback: bool = False,
    ):
        super().__init__(timeout=86400)
        self.anti_raid = anti_raid
        self.guild_id = guild_id
        self.member_ids = tuple(dict.fromkeys(member_ids))
        if not self.member_ids:
            release_button = next(
                (
                    item
                    for item in self.children
                    if getattr(item, "custom_id", None) == "anti_raid:release_timeouts"
                ),
                None,
            )
            if release_button is not None:
                self.remove_item(release_button)
        if not allow_rollback:
            rollback_button = next(
                (
                    item
                    for item in self.children
                    if getattr(item, "custom_id", None) == "anti_raid:rollback_mode"
                ),
                None,
            )
            if rollback_button is not None:
                self.remove_item(rollback_button)

    async def _authorize(self, interaction: discord.Interaction, permission: str) -> bool:
        guild = interaction.guild
        configured_channel = self.anti_raid.config.get_channel("moderator_action_logs")
        if (
            guild is None
            or guild.id != self.guild_id
            or configured_channel is None
            or interaction.channel_id != int(configured_channel)
            or self.anti_raid._private_moderator_channel(guild) is None
            or not getattr(interaction.user.guild_permissions, permission, False)
        ):
            await interaction.response.send_message(
                "Это действие доступно только модераторам в закрытом канале инцидентов.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(
        label="Снять тайм-ауты",
        style=discord.ButtonStyle.success,
        custom_id="anti_raid:release_timeouts",
    )
    async def release_timeouts(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if not await self._authorize(interaction, "moderate_members"):
            return
        guild = interaction.guild
        if guild is None:
            return

        released = 0
        failures = 0
        for member_id in self.member_ids:
            member = guild.get_member(member_id)
            if member is None or member.timed_out_until is None:
                continue
            try:
                await member.timeout(
                    None,
                    reason="Anti-Raid: модератор снял тайм-аут по инциденту",
                )
            except discord.HTTPException:
                failures += 1
                logger.exception(
                    "Не удалось снять тайм-аут участника %s на сервере %s.",
                    member_id,
                    guild.id,
                )
            else:
                released += 1
        result = f"Снято тайм-аутов: {released}."
        if failures:
            result += f" Не удалось снять: {failures}."
        await interaction.response.send_message(result, ephemeral=True)

    @discord.ui.button(
        label="Откатить режим",
        style=discord.ButtonStyle.secondary,
        custom_id="anti_raid:rollback_mode",
    )
    async def rollback_mode(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if not await self._authorize(interaction, "manage_guild"):
            return
        guild = interaction.guild
        if guild is None:
            return
        try:
            await self.anti_raid.rollback_incident_mode(guild)
        except discord.HTTPException:
            await interaction.response.send_message(
                "Не удалось полностью откатить режим. Проверьте права бота и журнал ошибок.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "Режим инцидента отключён; исходные настройки приглашений восстановлены.",
            ephemeral=True,
        )
