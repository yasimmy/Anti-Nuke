import discord
from components_v2 import send_components_v2
from discord import app_commands
from discord.ext import commands
from datetime import datetime
from typing import Optional


def is_authorized_owner(user_id: int, owner_id: Optional[int], guild: Optional[discord.Guild]) -> bool:
    if owner_id is not None and user_id == owner_id:
        return True
    return guild is not None and user_id == guild.owner_id


class BackupGroup(app_commands.Group):
    """Группа команд для управления бэкапами"""
    def __init__(self, bot: commands.Bot, db, config, server_backup, owner_id: Optional[int]):
        super().__init__(name="backup", description="Управление бэкапами сервера")
        self.bot = bot
        self.db = db
        self.config = config
        self.server_backup = server_backup
        self.owner_id = owner_id

    async def is_owner(self, user: discord.User, guild: discord.Guild) -> bool:
        """Проверка, является ли пользователь владельцем"""
        return is_authorized_owner(user.id, self.owner_id, guild)

    @app_commands.command(name="create", description="Создать резервную копию сервера")
    async def backup_create(self, interaction: discord.Interaction):
        """Создать резервную копию сервера"""
        if not await self.is_owner(interaction.user, interaction.guild):
            await interaction.response.send_message("Эта команда доступна только владельцу бота.", ephemeral=True)
            return
        
        await interaction.response.defer()
        backup_id = await self.server_backup.create_backup(interaction.guild)
        if backup_id is None:
            embed = discord.Embed(
                title="Не удалось сохранить копию",
                description="Проверьте консоль бота и попробуйте ещё раз.",
                color=discord.Color.red(),
                timestamp=datetime.utcnow()
            )
            await send_components_v2(interaction.followup.send, embed=embed)
            return
        
        embed = discord.Embed(
            title="Копия сервера сохранена",
            description=(
                f"**Сервер:** {interaction.guild.name}\n"
                f"**ID копии:** `{backup_id}`\n"
                "Укажите этот ID в поле `backup_id` команды `/backup restore`."
            ),
            color=discord.Color.dark_grey(),
            timestamp=datetime.utcnow()
        )
        await send_components_v2(interaction.followup.send, embed=embed)

    @app_commands.command(name="restore", description="Восстановить структуру сервера")
    @app_commands.describe(backup_id="ID бэкапа (оставьте пустым для последнего)")
    async def backup_restore(self, interaction: discord.Interaction, backup_id: Optional[str] = None):
        """Восстановить структуру сервера"""
        if not await self.is_owner(interaction.user, interaction.guild):
            await interaction.response.send_message("Эта команда доступна только владельцу бота.", ephemeral=True)
            return
        
        await interaction.response.defer()
        
        report = await self.server_backup.restore_from_backup(interaction.guild, backup_id)

        if report.success:
            embed = discord.Embed(
                title="Сверка с копией завершена",
                description=(
                    f"**Сервер:** {interaction.guild.name}\n"
                    f"**Выполнено операций:** {report.completed_operations}\n"
                    "Сервер приведён к выбранной копии: настройки и права синхронизированы, "
                    "лишние роли, категории, каналы и ветки удалены."
                ),
                color=discord.Color.dark_grey(),
                timestamp=datetime.utcnow()
            )
        elif not report.backup_found and not report.failed_operations:
            embed = discord.Embed(
                title="Резервная копия не найдена",
                description=(
                    "Проверьте ID копии или сначала создайте резервную копию."
                    if backup_id and backup_id.strip()
                    else "Для этого сервера пока нет резервных копий."
                ),
                color=discord.Color.red(),
                timestamp=datetime.utcnow()
            )
        else:
            failed_operations = "\n".join(
                f"• {discord.utils.escape_markdown(operation)}"
                for operation in report.failed_operations[:5]
            )
            description = (
                f"Выполнено операций: {report.completed_operations}\n"
                f"Не выполнено: {len(report.failed_operations)}"
            )
            if failed_operations:
                description = f"{description}\n\n{failed_operations}"
            embed = discord.Embed(
                title=(
                    "Восстановление завершилось частично"
                    if report.completed_operations
                    else "Восстановить сервер не удалось"
                ),
                description=description,
                color=discord.Color.red(),
                timestamp=datetime.utcnow()
            )
        await send_components_v2(interaction.followup.send, embed=embed)

    @app_commands.command(name="list", description="Показать доступные бэкапы")
    async def backup_list(self, interaction: discord.Interaction):
        """Показать доступные бэкапы"""
        if not await self.is_owner(interaction.user, interaction.guild):
            await interaction.response.send_message("Эта команда доступна только владельцу бота.", ephemeral=True)
            return
        
        await interaction.response.defer()
        

        try:
            cursor = await self.db.conn.execute("""
                SELECT created_at FROM server_backups
                WHERE guild_id = ?
                ORDER BY created_at DESC
                LIMIT 10
            """, (interaction.guild.id,))
            rows = await cursor.fetchall()
            
            if not rows:
                embed = discord.Embed(
                    title="Резервные копии",
                    description="Резервные копии для этого сервера отсутствуют.",
                    color=discord.Color.dark_grey(),
                    timestamp=datetime.utcnow()
                )
            else:
                backup_list = []
                for idx, row in enumerate(rows, 1):
                    timestamp = datetime.fromtimestamp(row[0])
                    backup_list.append(
                        f"`{idx}.` {timestamp.strftime('%d.%m.%Y %H:%M:%S')} "
                        f"`ID: {row[0]:.6f}`"
                    )
                
                embed = discord.Embed(
                    title="Резервные копии",
                    description=f"Доступно: {len(rows)}\n\n" + "\n".join(backup_list),
                    color=discord.Color.dark_grey(),
                    timestamp=datetime.utcnow()
                )
            
            await send_components_v2(interaction.followup.send, embed=embed)
        except Exception as e:
            embed = discord.Embed(
                title="Список получить не удалось",
                description=f"Причина: {str(e)}",
                color=discord.Color.red(),
                timestamp=datetime.utcnow()
            )
            await send_components_v2(interaction.followup.send, embed=embed)


class OwnerCommands(commands.Cog):
    def __init__(self, bot: commands.Bot, db, config, protection_shadows, lockdown_system, server_backup, owner_lock):
        self.bot = bot
        self.db = db
        self.config = config
        self.protection_shadows = protection_shadows
        self.lockdown_system = lockdown_system
        self.server_backup = server_backup
        self.owner_lock = owner_lock
        self.owner_id = self.config.get_owner_id()
        self.protection_enabled = True
        

        self.backup_group = BackupGroup(bot, db, config, server_backup, self.owner_id)
        self.bot.tree.add_command(self.backup_group)

    async def is_owner(self, user: discord.User, guild: discord.Guild = None) -> bool:
        """Проверка, является ли пользователь владельцем"""
        return is_authorized_owner(user.id, self.owner_id, guild)

    @app_commands.command(name="protectionoff", description="Отключить абсолютно всю защиту (только владелец)")
    async def protection_off(self, interaction: discord.Interaction):
        if not await self.is_owner(interaction.user, interaction.guild):
            await interaction.response.send_message("Эта команда доступна только владельцу бота.", ephemeral=True)
            return

        self.protection_enabled = False
        await self.bot.set_protection_enabled(interaction.guild.id, False)
        
        embed = discord.Embed(
            title="Защита отключена",
            description="Сервер временно не защищён от атак.",
            color=discord.Color.red(),
            timestamp=datetime.utcnow()
        )
        
        await send_components_v2(interaction.response.send_message, embed=embed)

    @app_commands.command(name="protectionon", description="Включить обратно абсолютно всю защиту (только владелец)")
    async def protection_on(self, interaction: discord.Interaction):
        if not await self.is_owner(interaction.user, interaction.guild):
            await interaction.response.send_message("Эта команда доступна только владельцу бота.", ephemeral=True)
            return

        self.protection_enabled = True
        await self.bot.set_protection_enabled(interaction.guild.id, True)
        
        embed = discord.Embed(
            title="Защита включена",
            description="Все доступные системы защиты активны.",
            color=discord.Color.green(),
            timestamp=datetime.utcnow()
        )
        
        await send_components_v2(interaction.response.send_message, embed=embed)

    @app_commands.command(name="restoreall", description="Перепривязать всем роль unverified (только владелец)")
    async def restore_all_roles(self, interaction: discord.Interaction):
        if not await self.is_owner(interaction.user, interaction.guild):
            await interaction.response.send_message("Эта команда доступна только владельцу бота.", ephemeral=True)
            return

        guild = interaction.guild
        unverified_role_id = self.config.get_role("unverified")
        verified_role_id = self.config.get_role("verified")
        
        if not unverified_role_id:
            await interaction.response.send_message("Роль непроверенного участника не настроена.", ephemeral=True)
            return

        unverified_role = guild.get_role(int(unverified_role_id))
        verified_role = guild.get_role(int(verified_role_id)) if verified_role_id else None
        
        if not unverified_role:
            await interaction.response.send_message("Роль непроверенного участника не найдена.", ephemeral=True)
            return

        await interaction.response.defer()
        
        restored_count = 0
        for member in guild.members:
            if member.bot:
                continue
            
            try:

                if verified_role and verified_role in member.roles:
                    await member.remove_roles(verified_role, reason="Перепривязка ролей после атаки")
                

                if unverified_role not in member.roles:
                    await member.add_roles(unverified_role, reason="Перепривязка ролей после атаки")
                    restored_count += 1
            except Exception as e:
                print(f"Ошибка обработки: {e}")

        embed = discord.Embed(
            title="Роли обновлены",
            description=f"Роль «{unverified_role.name}» назначена {restored_count} участникам.",
            color=discord.Color.dark_grey(),
            timestamp=datetime.utcnow()
        )
        
        await send_components_v2(interaction.followup.send, embed=embed)

    @app_commands.command(name="ownerlock", description="Заблокировать всех модераторов (только владелец)")
    async def owner_lock(self, interaction: discord.Interaction):
        if not await self.is_owner(interaction.user, interaction.guild):
            await interaction.response.send_message("Эта команда доступна только владельцу бота.", ephemeral=True)
            return

        if await self.owner_lock.is_locked(interaction.guild.id):
            result = await self.owner_lock.disable_owner_lock(interaction.guild)
        else:
            result = await self.owner_lock.enable_owner_lock(interaction.guild)

        if result.success:
            status = "включён" if result.enabled else "отключён"
            description = f"Состояние: {status}\nСервер: {interaction.guild.name}"
        else:
            status = "Блокировка остаётся активной" if result.enabled else "Не удалось включить блокировку"
            failures = "\n".join(
                f"• {discord.utils.escape_markdown(operation)}"
                for operation in result.failed_operations[:5]
            )
            description = f"{status}\nСервер: {interaction.guild.name}"
            if failures:
                description = f"{description}\n\n{failures}"

        embed = discord.Embed(
            title="Блокировка модераторов",
            description=description,
            color=discord.Color.dark_grey() if result.success else discord.Color.red(),
            timestamp=datetime.utcnow()
        )
        
        await send_components_v2(interaction.response.send_message, embed=embed)
