import discord
from components_v2 import send_components_v2
from discord import app_commands
from discord.ext import commands
import io
import secrets
import string
import time
from typing import Optional
from datetime import datetime
from PIL import Image, ImageDraw, ImageFont

class VerificationSystem:
    def __init__(self, bot: commands.Bot, db, config):
        self.bot = bot
        self.db = db
        self.config = config
        self.captcha_cache = {}

    def generate_captcha(self, length: int = 8) -> tuple[str, bytes]:
        length = max(4, min(int(length), 12))
        characters = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        captcha_code = ''.join(secrets.choice(characters) for _ in range(length))
        image_width = max(190, length * 35 + 28)
        image = Image.new("RGB", (image_width, 82), (245, 246, 248))
        draw = ImageDraw.Draw(image)
        font = ImageFont.load_default(size=36)

        for _ in range(length * 2):
            start = (secrets.randbelow(image_width), secrets.randbelow(82))
            end = (secrets.randbelow(image_width), secrets.randbelow(82))
            color = (
                100 + secrets.randbelow(100),
                100 + secrets.randbelow(100),
                100 + secrets.randbelow(100),
            )
            draw.line((start, end), fill=color, width=1)

        bounds = draw.textbbox((0, 0), captcha_code, font=font)
        text_width = bounds[2] - bounds[0]
        text_height = bounds[3] - bounds[1]
        draw.text(
            ((image_width - text_width) / 2, (82 - text_height) / 2 - bounds[1]),
            captcha_code,
            fill=(28, 36, 48),
            font=font,
        )
        image_data = io.BytesIO()
        image.save(image_data, format="PNG")
        return captcha_code, image_data.getvalue()

    async def send_verification_embed(self, channel: discord.TextChannel):
        """Отправка стартового эмбеда верификации"""
        embed = discord.Embed(
            title="Требуется подтверждение",
            description="Пройдите верификацию, чтобы получить доступ к серверу.",
            color=discord.Color.dark_grey()
        )
        
        view = VerificationButtonView(self)
        await send_components_v2(channel.send, embed=embed, view=view)

    async def handle_verification_button(self, interaction: discord.Interaction):
        """Обработка нажатия кнопки верификации"""
        user = interaction.user
        

        if await self.db.is_verified(user.id, interaction.guild.id):
            await interaction.response.send_message(
                "Верификация уже пройдена.",
                ephemeral=True
            )
            return


        verification_config = self.config.get_verification_config()
        captcha_code, captcha_image = self.generate_captcha(
            verification_config.get("captcha_length", 8)
        )
        captcha_timeout = int(verification_config.get("captcha_timeout", 300))
        expires_at = time.time() + captcha_timeout


        await self.db.save_captcha(user.id, captcha_code, expires_at, 0)


        embed = discord.Embed(
            title="Подтверждение",
            description="Введите символы с изображения, нажав кнопку ниже.",
            color=discord.Color.blue()
        )
        embed.set_image(url="attachment://verification-captcha.png")
        embed.set_footer(text=f"Код действителен {captcha_timeout} секунд")

        captcha_file = discord.File(io.BytesIO(captcha_image), filename="verification-captcha.png")
        view = CaptchaButtonView(self, user.id, captcha_timeout)
        await send_components_v2(
            interaction.response.send_message,
            embed=embed,
            view=view,
            files=[captcha_file],
            ephemeral=True,
        )


class VerificationButtonView(discord.ui.View):
    def __init__(self, verification_system):
        super().__init__(timeout=None)
        self.verification_system = verification_system

    @discord.ui.button(label="Проверить", style=discord.ButtonStyle.grey)
    async def verify_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.verification_system.handle_verification_button(interaction)


class CaptchaButtonView(discord.ui.View):
    def __init__(self, verification_system, user_id: int, timeout: int):
        super().__init__(timeout=timeout)
        self.verification_system = verification_system
        self.user_id = user_id

    @discord.ui.button(label="Проверить", style=discord.ButtonStyle.grey)
    async def check_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message(
                "Эта кнопка не для вас!",
                ephemeral=True
            )
            return

        modal = CaptchaModal(self.verification_system, self.user_id)
        await interaction.response.send_modal(modal)


class CaptchaModal(discord.ui.Modal, title="Верификация"):
    def __init__(self, verification_system, user_id: int):
        super().__init__()
        self.verification_system = verification_system
        self.user_id = user_id
        self.add_item(
            discord.ui.TextDisplay(
                "Код находится на изображении в сообщении перед этой формой. "
                "Закройте форму, чтобы посмотреть его, затем откройте снова."
            )
        )
        self.captcha_input = discord.ui.TextInput(
            custom_id="captcha_input",
            placeholder="Введите символы",
            required=True,
            max_length=20,
        )
        self.add_item(
            discord.ui.Label(
                text="Символы с изображения",
                component=self.captcha_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction):
        user_input = self.captcha_input.value.strip()
        

        captcha_data = await self.verification_system.db.get_captcha(self.user_id)
        
        if not captcha_data:
            await interaction.response.send_message(
                "Срок действия кода истёк. Начните верификацию снова.",
                ephemeral=True
            )
            return


        import time
        if time.time() > captcha_data["expires_at"]:
            await self.verification_system.db.delete_captcha(self.user_id)
            await interaction.response.send_message(
                "Срок действия кода истёк. Начните верификацию снова.",
                ephemeral=True
            )
            return


        if user_input.upper() != captcha_data["code"].upper():
            await interaction.response.send_message(
                "Код введён неверно. Проверьте символы и попробуйте снова.",
                ephemeral=True
            )
            return


        guild = interaction.guild
        verified_role_id = self.verification_system.config.get_role("verified")
        unverified_role_id = self.verification_system.config.get_role("unverified")
        log_channel_id = self.verification_system.config.get_channel("verification")

        verified_role = guild.get_role(int(verified_role_id)) if verified_role_id else None
        unverified_role = guild.get_role(int(unverified_role_id)) if unverified_role_id else None

        try:
            member = guild.get_member(self.user_id) or await guild.fetch_member(self.user_id)
            
            if verified_role:
                await member.add_roles(verified_role, reason="Верификация пройдена")
            if unverified_role and unverified_role in member.roles:
                await member.remove_roles(unverified_role, reason="Верификация пройдена")


            await self.verification_system.db.mark_verified(self.user_id, guild.id)
            await self.verification_system.db.delete_captcha(self.user_id)


            log_channel_id = self.verification_system.config.get_channel("verification_logs")
            if log_channel_id:
                log_channel = guild.get_channel(int(log_channel_id))
                if log_channel:
                    from datetime import datetime
                    embed = discord.Embed(
                        title=f"Верификация: {member.name}",
                        description=f"Участник: {member.name}\nID: {member.id}\nВерификация пройдена.",
                        color=discord.Color.dark_grey(),
                        timestamp=datetime.utcnow()
                    )
                    await send_components_v2(log_channel.send, embed=embed)

            await interaction.response.send_message(
                "Верификация пройдена. Доступ к серверу открыт.",
                ephemeral=True
            )
        except Exception as e:
            await interaction.response.send_message(
                f"Не удалось выдать роль: {str(e)}",
                ephemeral=True
            )
