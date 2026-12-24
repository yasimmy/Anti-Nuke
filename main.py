import discord
from components_v2 import send_components_v2
from discord.ext import commands
import asyncio
import signal
import sys
from datetime import datetime
from typing import Optional

from config import Config
from database import Database
from security import VerificationSystem, AntiBot, AntiNuke, AntiSpam, AntiRaid
from security.advanced_protection import AdvancedProtection
from security.super_anti_nuke import SuperAntiNuke
from security.super_anti_webhook import SuperAntiWebhook
from security.lockdown_system import LockdownSystem
from security.trust_system import TrustSystem
from security.protection_shadows import ProtectionShadows
from security.alarm_system import AlarmSystem
from security.shadow_logs import ShadowLogs
from security.moderator_logs import ModeratorLogs
from security.server_backup import ServerBackupManager
from security.owner_lock import OwnerLock
from security.state_manager import StateManager
from security.task_queue import DiscordTaskQueue
from security.anti_permission_elevation import AntiPermissionElevation
from commands.moderation import ModerationCommands
from commands.blacklist import BlacklistCommands
from commands.help import HelpCommands
from commands.utility import UtilityCommands
from commands.audit import AuditCommands
from commands.logtest import LogTestCommands
from commands.owner_commands import OwnerCommands
from commands.security_dashboard import SecurityDashboard
from events.member_events import MemberEvents
from events.guild_events import GuildEvents
from events.message_events import MessageEvents
from events.enhanced_guild_events import EnhancedGuildEvents


def create_intents() -> discord.Intents:
    intents = discord.Intents.default()
    intents.guilds = True
    intents.members = True
    intents.moderation = True
    intents.webhooks = True
    intents.guild_messages = True
    intents.guild_reactions = True
    intents.message_content = True
    intents.guild_polls = True
    return intents


class SecurityBot(commands.Bot):
    def __init__(self) -> None:
        intents = create_intents()
        
        super().__init__(
            command_prefix='!',
            intents=intents,
            help_command=None
        )
        
        self.config: Config = Config()
        self.db: Database = Database()
        self.task_queue: Optional[DiscordTaskQueue] = None
        self.state_manager: Optional[StateManager] = None
        

        self.verification_system: Optional[VerificationSystem] = None
        self.anti_bot: Optional[AntiBot] = None
        self.anti_nuke: Optional[AntiNuke] = None
        self.anti_spam: Optional[AntiSpam] = None
        self.anti_raid: Optional[AntiRaid] = None
        self.advanced_protection: Optional[AdvancedProtection] = None
        self.super_anti_nuke: Optional[SuperAntiNuke] = None
        self.super_anti_webhook: Optional[SuperAntiWebhook] = None
        self.lockdown_system: Optional[LockdownSystem] = None
        self.trust_system: Optional[TrustSystem] = None
        self.protection_shadows: Optional[ProtectionShadows] = None
        self.alarm_system: Optional[AlarmSystem] = None
        self.shadow_logs: Optional[ShadowLogs] = None
        self.moderator_logs: Optional[ModeratorLogs] = None
        self.server_backup: Optional[ServerBackupManager] = None
        self.owner_lock: Optional[OwnerLock] = None
        self.anti_permission_elevation: Optional[AntiPermissionElevation] = None
        self.owner_commands: Optional[OwnerCommands] = None
        self.guild_events: Optional[GuildEvents] = None
        self.protection_states: dict[int, bool] = {}
        self.background_tasks: list[asyncio.Task[None]] = []

    def is_protection_enabled(self, guild_id: int) -> bool:
        return self.protection_states.get(guild_id, True)

    async def set_protection_enabled(self, guild_id: int, enabled: bool) -> None:
        self.protection_states[guild_id] = enabled
        await self.db.set_protection_enabled(guild_id, enabled)

    async def setup_hook(self) -> None:
        """Настройка бота при запуске"""

        await self.db.connect()
        self.task_queue = DiscordTaskQueue()
        await self.task_queue.start()
        self.state_manager = StateManager(self.task_queue)
        

        self.verification_system = VerificationSystem(self, self.db, self.config)
        self.anti_bot = AntiBot(self, self.db, self.config)
        self.anti_nuke = AntiNuke(self, self.db, self.config, self.task_queue)
        self.anti_spam = AntiSpam(self, self.db, self.config)
        self.anti_raid = AntiRaid(self, self.db, self.config)
        self.advanced_protection = AdvancedProtection(self, self.db, self.config)
        self.super_anti_nuke = SuperAntiNuke(self, self.db, self.config)
        self.super_anti_webhook = SuperAntiWebhook(self, self.db, self.config)
        self.lockdown_system = LockdownSystem(self, self.db, self.config)
        self.trust_system = TrustSystem(self, self.db, self.config)
        self.protection_shadows = ProtectionShadows(
            self,
            self.db,
            self.config,
            self.task_queue,
            self.state_manager,
        )
        self.shadow_logs = ShadowLogs(self, self.config)
        self.moderator_logs = ModeratorLogs(self, self.config)
        self.server_backup = ServerBackupManager(
            self,
            self.db,
            self.config,
            self.task_queue,
            self.state_manager,
        )
        self.owner_lock = OwnerLock(self, self.db, self.config, self.state_manager)
        self.alarm_system = AlarmSystem(self, self.db, self.config, self.lockdown_system)
        self.anti_permission_elevation = AntiPermissionElevation(self, self.db, self.config, self.moderator_logs)
        

        await self.load_cogs()
        

        await self.sync_commands()
        

        self.background_tasks = [
            self.loop.create_task(self.check_mutes_task()),
            self.loop.create_task(self.server_backup.start_backup_task()),
        ]
    
    async def sync_commands(self) -> None:
        """Синхронизация всех зарегистрированных команд при запуске."""
        server_sync_id = self.config.get("bot", "serversynh", default=None)

        if server_sync_id in (None, "", "YOUR_SERVER_ID_FOR_SYNC"):
            synced = await self.tree.sync()
            print(f"Синхронизировано глобально: {len(synced)} команд.")
            return

        try:
            guild_id = int(server_sync_id)
        except (TypeError, ValueError) as e:
            raise ValueError(
                "Параметр bot.serversynh должен содержать числовой ID сервера "
                "или быть пустым для глобальной синхронизации."
            ) from e

        guild = discord.Object(id=guild_id)
        self.tree.copy_global_to(guild=guild)
        synced = await self.tree.sync(guild=guild)
        print(f"Синхронизировано на сервере {guild_id}: {len(synced)} команд.")

    async def load_cogs(self) -> None:
        """Загрузка всех когов"""

        await self.add_cog(ModerationCommands(self, self.db, self.config, self.moderator_logs))
        

        await self.add_cog(BlacklistCommands(self, self.db, self.config))
        

        await self.add_cog(HelpCommands(self, self.config))
        

        await self.add_cog(UtilityCommands(self, self.config))
        

        await self.add_cog(AuditCommands(self, self.config))
        

        await self.add_cog(LogTestCommands(self, self.config))
        

        owner_cog = OwnerCommands(self, self.db, self.config, self.protection_shadows, self.lockdown_system, self.server_backup, self.owner_lock)
        await self.add_cog(owner_cog)
        self.owner_commands = owner_cog
        

        await self.add_cog(SecurityDashboard(self, self.db, self.config, self.trust_system))
        

        await self.add_cog(MemberEvents(
            self, self.db, self.config,
            self.verification_system, self.anti_bot, self.anti_raid, self.advanced_protection,
            self.alarm_system, self.shadow_logs, self.anti_permission_elevation
        ))
        self.guild_events = GuildEvents(
            self, self.db, self.config,
            self.anti_nuke, self.advanced_protection, self.anti_permission_elevation,
            self.state_manager,
        )
        await self.add_cog(self.guild_events)
        await self.add_cog(EnhancedGuildEvents(
            self, self.db, self.config,
            self.super_anti_nuke,
            self.super_anti_webhook,
            self.protection_shadows,
            self.shadow_logs,
            self.server_backup,
            self.task_queue,
            self.state_manager,
            self.guild_events.find_recent_audit_entry,
        ))
        await self.add_cog(MessageEvents(
            self, self.db, self.config,
            self.anti_spam, self.advanced_protection, self.moderator_logs,
            self.anti_raid,
        ))

    async def on_ready(self) -> None:
        """Событие готовности бота"""
        print(f"{self.user} готов к работе!")
        print(f"Бот подключён к {len(self.guilds)} серверам")
        

        await self.update_bot_status()
        

        verification_channel_id = self.config.get_channel("verification")
        if verification_channel_id:
            for guild in self.guilds:
                channel = guild.get_channel(int(verification_channel_id))
                if channel:

                    async for message in channel.history(limit=10):
                        if message.author == self.user and (
                            message.embeds or message.flags.components_v2
                        ):
                            break
                    else:

                        await self.verification_system.send_verification_embed(channel)
        

        for guild in self.guilds:
            await self.db.save_server_backup(
                guild.id,
                guild.name,
                guild.icon.url if guild.icon else None
            )
            protection_enabled = await self.db.get_protection_enabled(guild.id)
            self.protection_states[guild.id] = True if protection_enabled is None else protection_enabled

    async def on_message(self, message: discord.Message) -> None:
        """Обработка сообщений"""

        if message.content.startswith(self.config.get_prefix()):

            if message.content.startswith(f"{self.config.get_prefix()}addl"):
                await self.handle_addl_command(message)
                return
            

            if message.content.startswith(f"{self.config.get_prefix()}logs"):
                await self.handle_logs_command(message)
                return
            

            if message.content.startswith(f"{self.config.get_prefix()}vfy"):
                await self.handle_vfy_command(message)
                return

        await self.process_commands(message)

    async def handle_addl_command(self, message: discord.Message) -> None:
        """Обработка команды !addl"""

        admin_role_id = self.config.get_role("admin")
        has_permission = False
        
        if admin_role_id:
            admin_role = message.guild.get_role(int(admin_role_id))
            if admin_role and admin_role in message.author.roles:
                has_permission = True
        
        if not has_permission and not message.author.guild_permissions.administrator:
            await message.channel.send("Недостаточно прав для выполнения этой команды.")
            return


        parts = message.content.split()
        if len(parts) < 2:
            await message.channel.send("Укажите ID бота: `!addl <ID бота>`.")
            return

        try:
            bot_id = int(parts[1])
            await self.anti_bot.add_to_whitelist(bot_id, message.author.id)
            
            embed = discord.Embed(
                title="Бот добавлен в список разрешённых",
                description=f"ID бота: {bot_id}\nКем добавлен: {message.author.mention}",
                color=discord.Color.green(),
                timestamp=datetime.utcnow()
            )
            await message.delete()
            await send_components_v2(message.channel.send, embed=embed)
        except ValueError:
            await message.channel.send("Укажите числовой ID бота.")
        except Exception as e:
            await message.channel.send(f"Не удалось добавить бота: {str(e)}")

    async def handle_vfy_command(self, message: discord.Message) -> None:
        """Обработка команды !vfy - отправка эмбеда верификации"""

        admin_role_id = self.config.get_role("admin")
        has_permission = False
        
        if admin_role_id:
            if isinstance(admin_role_id, list):
                for role_id in admin_role_id:
                    admin_role = message.guild.get_role(int(role_id))
                    if admin_role and admin_role in message.author.roles:
                        has_permission = True
                        break
            else:
                admin_role = message.guild.get_role(int(admin_role_id))
                if admin_role and admin_role in message.author.roles:
                    has_permission = True
        
        if not has_permission and not message.author.guild_permissions.administrator:
            await message.channel.send("Недостаточно прав для выполнения этой команды.")
            return
        

        if self.verification_system:
            await self.verification_system.send_verification_embed(message.channel)
            await message.delete()
        else:
            await message.channel.send("Система верификации не готова к работе.")

    async def handle_logs_command(self, message: discord.Message) -> None:
        """Обработка команды !logs - вывод эмбеда"""
        embed = discord.Embed(
            title="Система журналирования",
            description="Журналы важных событий сервера.",
            color=discord.Color.blue(),
            timestamp=datetime.utcnow()
        )
        
        embed.add_field(
            name="Каналы журналов",
            value=f"**Верификация:** <#{self.config.get_channel('verification')}>\n"
                  f"**Присоединения:** <#{self.config.get_channel('join_logs')}>\n"
                  f"**Безопасность:** <#{self.config.get_channel('security_logs')}>\n"
                  f"**Модерация:** <#{self.config.get_channel('moderation_logs')}>",
            inline=False
        )
        
        embed.add_field(
            name="Активные системы защиты",
            value=            f"**Анти-бот:** {'Включено' if self.config.is_enabled('security', 'anti_bot') else 'Выключено'}\n"
            f"**Анти-нюк:** {'Включено' if self.config.is_enabled('security', 'anti_nuke') else 'Выключено'}\n"
            f"**Анти-спам:** {'Включено' if self.config.is_enabled('security', 'anti_spam') else 'Выключено'}\n"
            f"**Анти-рейд:** {'Включено' if self.config.is_enabled('security', 'anti_raid') else 'Выключено'}\n"
            f"**Верификация:** {'Включено' if self.config.is_enabled('verification') else 'Выключено'}",
            inline=False
        )
        
        embed.set_footer(text=f"Запросил: {message.author}", icon_url=message.author.display_avatar.url)
        
        await send_components_v2(message.channel.send, embed=embed)

    async def close(self) -> None:
        """Закрытие бота"""
        if self.is_closed():
            return

        for task in self.background_tasks:
            task.cancel()
        if self.background_tasks:
            await asyncio.gather(*self.background_tasks, return_exceptions=True)
            self.background_tasks.clear()

        try:
            if self.task_queue:
                await self.task_queue.close()
        finally:
            try:
                await super().close()
            finally:
                await self.db.close()

    async def update_bot_status(self) -> None:
        """Обновление статуса бота из конфига"""

        discord_status_str = self.config.get("bot", "status", default="online")

        activity_type = self.config.get("bot", "activity_type", default="playing")
        activity_text = self.config.get("bot", "activity", default="Защита сервера")
        stream_url = self.config.get("bot", "stream_url", default=None)
        

        activity = None
        if activity_type == "stream" and stream_url:
            activity = discord.Streaming(name=activity_text, url=stream_url)
        elif activity_type == "playing":
            activity = discord.Game(name=activity_text)
        elif activity_type == "listening":
            activity = discord.Activity(type=discord.ActivityType.listening, name=activity_text)
        elif activity_type == "watching":
            activity = discord.Activity(type=discord.ActivityType.watching, name=activity_text)
        elif activity_type == "competing":
            activity = discord.Activity(type=discord.ActivityType.competing, name=activity_text)
        else:
            activity = discord.Game(name=activity_text)
        

        discord_status = discord.Status.online
        if discord_status_str == "idle":
            discord_status = discord.Status.idle
        elif discord_status_str == "dnd":
            discord_status = discord.Status.dnd
        elif discord_status_str == "invisible":
            discord_status = discord.Status.invisible
        elif discord_status_str == "offline":
            discord_status = discord.Status.offline
        
        await self.change_presence(status=discord_status, activity=activity)
        print(f"Статус бота обновлён: {discord_status_str}; активность: {activity_type} — {activity_text}")

    async def check_mutes_task(self) -> None:
        """Фоновая задача для проверки и снятия истёкших мутов"""
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                import time
                current_time = time.time()
                

                expired_mutes = await self.db.get_all_expired_mutes(current_time)
                
                for mute_data in expired_mutes:
                    guild = self.get_guild(mute_data["guild_id"])
                    if not guild:
                        continue
                    
                    member = guild.get_member(mute_data["user_id"])
                    if not member:

                        await self.db.remove_mute(mute_data["user_id"], mute_data["guild_id"])
                        continue
                    
                    mute_role = discord.utils.get(guild.roles, name="Muted")
                    if mute_role and mute_role in member.roles:
                        try:
                            await member.remove_roles(mute_role, reason="Автоматическое снятие мута")
                            await self.db.remove_mute(mute_data["user_id"], mute_data["guild_id"])
                        except Exception as e:
                            print(f"Ошибка при снятии мута с {member}: {e}")
                
                await asyncio.sleep(60)
            except Exception as e:
                print(f"Ошибка при проверке мутов: {e}")
                await asyncio.sleep(60)


async def run_bot(bot: SecurityBot, token: str) -> None:
    loop = asyncio.get_running_loop()
    shutdown_requested = asyncio.Event()
    signal_handler_installed = False
    try:
        loop.add_signal_handler(signal.SIGTERM, shutdown_requested.set)
        signal_handler_installed = True
    except NotImplementedError:
        pass

    bot_task = asyncio.create_task(bot.start(token))
    shutdown_task = asyncio.create_task(shutdown_requested.wait())
    try:
        done, _ = await asyncio.wait(
            (bot_task, shutdown_task),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if shutdown_task in done and not bot_task.done():
            bot_task.cancel()
            await asyncio.gather(bot_task, return_exceptions=True)
        else:
            await bot_task
    finally:
        for task in (bot_task, shutdown_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(bot_task, shutdown_task, return_exceptions=True)
        try:
            await bot.close()
        finally:
            if signal_handler_installed:
                loop.remove_signal_handler(signal.SIGTERM)


async def main() -> None:
    """Главная функция"""
    bot = SecurityBot()
    
    token = bot.config.get_bot_token()
    if not token or token == "YOUR_BOT_TOKEN_HERE":
        print("Задайте токен в переменной окружения DISCORD_BOT_TOKEN.")
        sys.exit(1)
    
    await run_bot(bot, token)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nБот остановлен.")
