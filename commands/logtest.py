import discord
from components_v2 import send_components_v2
from discord import app_commands
from discord.ext import commands
from datetime import datetime

class LogTestCommands(commands.Cog):
    def __init__(self, bot: commands.Bot, config):
        self.bot = bot
        self.config = config

    async def check_permissions(self, interaction: discord.Interaction) -> bool:
        """Проверка прав на использование команд"""
        admin_role_id = self.config.get_role("admin")
        if admin_role_id:
            if isinstance(admin_role_id, list):
                for role_id in admin_role_id:
                    admin_role = interaction.guild.get_role(int(role_id))
                    if admin_role and admin_role in interaction.user.roles:
                        return True
            else:
                admin_role = interaction.guild.get_role(int(admin_role_id))
                if admin_role and admin_role in interaction.user.roles:
                    return True
        
        if interaction.user.guild_permissions.administrator:
            return True
        
        return False

    @app_commands.command(name="logtest", description="Отправить тест-лог каждого типа для проверки")
    async def logtest(self, interaction: discord.Interaction):
        """Отправить тест-лог каждого типа"""
        if not await self.check_permissions(interaction):
            await interaction.response.send_message(
                "Недостаточно прав для выполнения этой команды.",
                ephemeral=True
            )
            return
        
        await interaction.response.defer(ephemeral=True)
        
        guild = interaction.guild
        test_user = interaction.user
        

        logs_sent = []
        

        verification_logs_id = self.config.get_channel("verification_logs")
        if verification_logs_id:
            channel = guild.get_channel(int(verification_logs_id))
            if channel:
                embed = discord.Embed(
                    title=f"Проверка журнала верификации: {test_user.name}",
                    description=f"Участник: {test_user.name}\nID: {test_user.id}\nВерификация проверена.",
                    color=discord.Color.dark_grey(),
                    timestamp=datetime.utcnow()
                )
                await send_components_v2(channel.send, embed=embed)
                logs_sent.append("Верификация")
        

        join_logs_id = self.config.get_channel("join_logs")
        if join_logs_id:
            channel = guild.get_channel(int(join_logs_id))
            if channel:
                embed = discord.Embed(
                    title=f"Проверка журнала входа: {test_user.name}",
                    description=f"Участник: {test_user.name}\nID: {test_user.id}\nВход записан.",
                    color=discord.Color.dark_grey(),
                    timestamp=datetime.utcnow()
                )
                await send_components_v2(channel.send, embed=embed)
                logs_sent.append("Присоединения")
        

        security_logs_id = self.config.get_channel("security_logs")
        if security_logs_id:
            channel = guild.get_channel(int(security_logs_id))
            if channel:
                embed = discord.Embed(
                    title="Проверка журнала безопасности",
                    description=f"Участник: {test_user.name}\nID: {test_user.id}\nОтправлено тестовое событие безопасности.",
                    color=discord.Color.dark_grey(),
                    timestamp=datetime.utcnow()
                )
                await send_components_v2(channel.send, embed=embed)
                logs_sent.append("Безопасность")
        

        moderation_logs_id = self.config.get_channel("moderation_logs")
        if moderation_logs_id:
            channel = guild.get_channel(int(moderation_logs_id))
            if channel:
                embed = discord.Embed(
                    title=f"Проверка журнала модерации: {test_user.name}",
                    description=f"Участник: {test_user.name}\nID: {test_user.id}\nОтправлено тестовое событие модерации.",
                    color=discord.Color.dark_grey(),
                    timestamp=datetime.utcnow()
                )
                await send_components_v2(channel.send, embed=embed)
                logs_sent.append("Модерация")
        

        moderator_action_logs_id = self.config.get_channel("moderator_action_logs")
        if moderator_action_logs_id:
            channel = guild.get_channel(int(moderator_action_logs_id))
            if channel:
                embed = discord.Embed(
                    title="Проверка журнала действий модераторов",
                    description=f"Модератор: {test_user.name}\nID: {test_user.id}\nОтправлено тестовое действие.",
                    color=discord.Color.dark_grey(),
                    timestamp=datetime.utcnow()
                )
                await send_components_v2(channel.send, embed=embed)
                logs_sent.append("Действия модераторов")
        

        blacklist_logs_id = self.config.get_channel("blacklist_logs")
        if blacklist_logs_id:
            channel = guild.get_channel(int(blacklist_logs_id))
            if channel:
                embed = discord.Embed(
                    title="Проверка журнала чёрного списка",
                    description=f"Участник: {test_user.name}\nID: {test_user.id}\nОтправлено тестовое событие чёрного списка.",
                    color=discord.Color.dark_grey(),
                    timestamp=datetime.utcnow()
                )
                await send_components_v2(channel.send, embed=embed)
                logs_sent.append("Чёрный список")
        

        if logs_sent:
            result_embed = discord.Embed(
                title="Проверка журналов завершена",
                description="Тестовые записи отправлены.\n" + "\n".join(logs_sent),
                color=discord.Color.dark_grey(),
                timestamp=datetime.utcnow()
            )
        else:
            result_embed = discord.Embed(
                title="Проверить журналы не удалось",
                description="Каналы журналирования не настроены.",
                color=discord.Color.red(),
                timestamp=datetime.utcnow()
            )
        
        await send_components_v2(interaction.followup.send, embed=result_embed)
