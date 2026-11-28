import os
import logging
import sqlite3
from datetime import datetime, timezone
from urllib.parse import urlparse

import discord
from discord import app_commands
from discord.ext import commands
from aiohttp import web
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)
ADMIN_ROLE_ID = int(os.getenv("ADMIN_ROLE_ID", "0") or 0)
DATABASE_PATH = os.getenv("DATABASE_PATH", "/tmp/direawards.sqlite3")
PORT = int(os.getenv("PORT", "10000"))

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
CATEGORY_NAME = "DIREAWARDS"
SUGGESTION_CHANNEL_NAME = "dire-предложка"
ARCHIVE_CHANNEL_NAME = "dire-архив"
SUGGESTION_CHANNEL_ID = 0
ARCHIVE_CHANNEL_ID = 0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
log = logging.getLogger("DireAwards")

intents = discord.Intents.default()
intents.guilds = True


def connect_db():
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with connect_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                category TEXT NOT NULL,
                description TEXT NOT NULL,
                attachment_url TEXT NOT NULL,
                attachment_name TEXT NOT NULL,
                video_url TEXT NOT NULL DEFAULT '',
                review_message_id INTEGER,
                status TEXT NOT NULL DEFAULT 'На рассмотрении',
                submitted_at TEXT NOT NULL
            )
        """)
        # Миграция для баз, созданных предыдущими версиями бота.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(submissions)").fetchall()}
        if "video_url" not in columns:
            conn.execute("ALTER TABLE submissions ADD COLUMN video_url TEXT NOT NULL DEFAULT ''")


def is_admin(interaction: discord.Interaction) -> bool:
    if interaction.user.guild_permissions.administrator:
        return True
    if ADMIN_ROLE_ID and isinstance(interaction.user, discord.Member):
        return any(role.id == ADMIN_ROLE_ID for role in interaction.user.roles)
    return False


class ReviewView(discord.ui.View):
    def __init__(self, submission_id: int):
        super().__init__(timeout=None)
        self.submission_id = submission_id

    async def change_status(self, interaction: discord.Interaction, status: str):
        if not is_admin(interaction):
            await interaction.response.send_message(
                "Эти кнопки доступны только организаторам.", ephemeral=True
            )
            return

        with connect_db() as conn:
            conn.execute(
                "UPDATE submissions SET status = ? WHERE id = ?",
                (status, self.submission_id)
            )

        embed = interaction.message.embeds[0] if interaction.message.embeds else discord.Embed()
        embed.color = discord.Color.green() if status == "Одобрено" else discord.Color.red()
        embed.add_field(name="Статус", value=f"{status} — {interaction.user.mention}", inline=False)

        for child in self.children:
            child.disabled = True

        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(
        label="Одобрить", style=discord.ButtonStyle.success,
        custom_id="direawards:approve"
    )
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_status(interaction, "Одобрено")

    @discord.ui.button(
        label="Отклонить", style=discord.ButtonStyle.danger,
        custom_id="direawards:reject"
    )
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_status(interaction, "Отклонено")


async def ensure_awards_channels(guild: discord.Guild):
    """Create/update public submission and private organizer channels once connected."""
    global SUGGESTION_CHANNEL_ID, ARCHIVE_CHANNEL_ID

    bot_member = guild.me
    if bot_member is None:
        raise RuntimeError("Не удалось определить участника-бота на сервере.")

    # Category is visible as a container; each channel has its own access rules.
    category_overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=True),
        bot_member: discord.PermissionOverwrite(view_channel=True, manage_channels=True),
    }
    category = discord.utils.get(guild.categories, name=CATEGORY_NAME)
    if category is None:
        category = await guild.create_category(
            CATEGORY_NAME,
            overwrites=category_overwrites,
            reason="Автоматическая настройка DireAwards"
        )
    # Reuse an existing category without editing its permission overwrites.
    # This keeps the bot's required server permissions limited to Manage Channels.

    suggestion_overwrites = {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=False
        ),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            embed_links=True,
            manage_channels=True
        ),
    }
    suggestion = discord.utils.get(guild.text_channels, name=SUGGESTION_CHANNEL_NAME)
    suggestion_created = suggestion is None
    if suggestion is None:
        suggestion = await guild.create_text_channel(
            SUGGESTION_CHANNEL_NAME,
            category=category,
            overwrites=suggestion_overwrites,
            topic="Предлагай участников и моменты для DireAwards командой /submit. Сообщения участников здесь закрыты; заявки видны только организаторам."
        )
    # Existing channel is reused as-is; newly created channels receive the secure overwrites above.

    archive_overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        bot_member: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            embed_links=True,
            manage_channels=True
        ),
    }
    if guild.owner:
        archive_overwrites[guild.owner] = discord.PermissionOverwrite(
            view_channel=True, read_message_history=True, send_messages=True
        )
    if ADMIN_ROLE_ID:
        admin_role = guild.get_role(ADMIN_ROLE_ID)
        if admin_role:
            archive_overwrites[admin_role] = discord.PermissionOverwrite(
                view_channel=True, read_message_history=True, send_messages=True
            )
        else:
            log.warning("ADMIN_ROLE_ID=%s не найден на сервере; роль не добавлена в права архива.", ADMIN_ROLE_ID)

    archive = discord.utils.get(guild.text_channels, name=ARCHIVE_CHANNEL_NAME)
    if archive is None:
        archive = await guild.create_text_channel(
            ARCHIVE_CHANNEL_NAME,
            category=category,
            overwrites=archive_overwrites,
            topic="Закрытый архив заявок DireAwards. Доступ только у владельца сервера, организаторов и бота.",
            reason="Автоматическая настройка DireAwards"
        )
    # Existing channel is reused as-is; newly created archives receive private overwrites above.

    SUGGESTION_CHANNEL_ID = suggestion.id
    ARCHIVE_CHANNEL_ID = archive.id

    if suggestion_created:
        welcome = discord.Embed(
            title="🏆 DIREAWARDS 2026 — предложка",
            description=(
                "Здесь собираются предложения для будущей премии.\n\n"
                "**`/submit`** — выбери номинацию, участника и опиши ситуацию. "
                "Видео или ссылка на него необязательны.\n"
                "**`/addnomination`** — предложи собственную номинацию и объясни её смысл.\n\n"
                "Твои заявки приватны: их содержимое увидят только организаторы в закрытом архиве."
            ),
            color=discord.Color.gold()
        )
        await suggestion.send(embed=welcome)

    log.info(
        "Каналы DireAwards готовы: предложка=%s (%s), архив=%s (%s)",
        suggestion.name, suggestion.id, archive.name, archive.id
    )


class DireAwards(commands.Bot):
    async def setup_hook(self):
        init_db()
        # Restore button handlers for still-pending review messages after a restart.
        with connect_db() as conn:
            pending_rows = conn.execute(
                "SELECT id, review_message_id FROM submissions "
                "WHERE status = 'На рассмотрении' AND review_message_id IS NOT NULL"
            ).fetchall()
        for row in pending_rows:
            self.add_view(ReviewView(row["id"]), message_id=row["review_message_id"])

        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Slash-команды синхронизированы для сервера %s", GUILD_ID)
        else:
            await self.tree.sync()
            log.info("Глобальные slash-команды синхронизированы")


bot = DireAwards(command_prefix="!", intents=intents)


@bot.event
async def on_ready():
    log.info("DireAwards запущен как %s (%s)", bot.user, bot.user.id)
    if not GUILD_ID:
        log.error("GUILD_ID не задан: невозможно автоматически создать каналы DireAwards.")
        return
    guild = bot.get_guild(GUILD_ID)
    if guild is None:
        log.error("Сервер с GUILD_ID=%s не найден в кеше бота.", GUILD_ID)
        return
    try:
        await ensure_awards_channels(guild)
    except discord.Forbidden:
        log.exception(
            "Не хватает прав для создания/настройки каналов. Выдай боту Manage Channels."
        )
    except discord.HTTPException:
        log.exception("Discord не позволил создать или настроить каналы DireAwards.")


@bot.tree.command(name="submit", description="Номинировать участника и предложить момент для DireAwards")
@app_commands.describe(
    category="Выбери номинацию",
    nominee="Выбери участника, которого номинируешь",
    description="Опиши, почему этот участник достоин номинации и что произошло",
    attachment="Необязательное видео или изображение, загруженное в Discord",
    video_url="Необязательная ссылка на видео в Google Диске, Яндекс Диске или другом облаке"
)
@app_commands.choices(category=[
    app_commands.Choice(name="Токсик года", value="Токсик года"),
    app_commands.Choice(name="Залётный чел года", value="Залётный чел года"),
    app_commands.Choice(name="Фраза года", value="Фраза года"),
    app_commands.Choice(name="Рейджбейт года", value="Рейджбейт года"),
    app_commands.Choice(name="Душа сервера", value="Душа сервера"),
    app_commands.Choice(name="Мем года", value="Мем года"),
    app_commands.Choice(name="Человек-мем года", value="Человек-мем года"),
    app_commands.Choice(name="Пара года", value="Пара года"),
    app_commands.Choice(name="Конфликт года", value="Конфликт года"),
    app_commands.Choice(name="Самый загадочный участник", value="Самый загадочный участник"),
    app_commands.Choice(name="Dire King", value="Dire King"),
    app_commands.Choice(name="Задрот года", value="Задрот года"),
    app_commands.Choice(name="Dire Queen", value="Dire Queen"),
    app_commands.Choice(name="Открытие года", value="Открытие года"),
    app_commands.Choice(name="Ивент года", value="Ивент года"),
])
async def submit(
    interaction: discord.Interaction,
    category: app_commands.Choice[str],
    nominee: discord.Member,
    description: str,
    attachment: discord.Attachment = None,
    video_url: str = None
):
    if not interaction.guild:
        await interaction.response.send_message(
            "Эту команду можно использовать только на сервере.", ephemeral=True
        )
        return

    if nominee.bot:
        await interaction.response.send_message(
            "Нельзя номинировать бота. Выбери участника сервера.", ephemeral=True
        )
        return

    if interaction.channel_id != SUGGESTION_CHANNEL_ID or not ARCHIVE_CHANNEL_ID:
        await interaction.response.send_message(
            "Используй `/submit` в канале #dire-предложка. Если каналы ещё не создались, сообщи организатору.",
            ephemeral=True
        )
        return

    video_url = (video_url or "").strip()
    if video_url:
        parsed_url = urlparse(video_url)
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            await interaction.response.send_message(
                "Ссылка должна начинаться с https:// или http:// и быть полной.",
                ephemeral=True
            )
            return
        if len(video_url) > 1000:
            await interaction.response.send_message(
                "Ссылка слишком длинная. Пришли более короткую ссылку на файл или папку.",
                ephemeral=True
            )
            return

    if attachment:
        if attachment.size > MAX_UPLOAD_BYTES:
            await interaction.response.send_message(
                "Файл слишком большой для текущего лимита бота (25 МБ).",
                ephemeral=True
            )
            return
        if not (attachment.content_type or "").startswith(("image/", "video/")):
            await interaction.response.send_message(
                "Можно прикреплять только видео или изображения. "
                "Либо отправь описание без файла.",
                ephemeral=True
            )
            return

    await interaction.response.defer(ephemeral=True, thinking=True)

    review_channel = interaction.guild.get_channel(ARCHIVE_CHANNEL_ID)
    if review_channel is None:
        try:
            review_channel = await interaction.guild.fetch_channel(ARCHIVE_CHANNEL_ID)
        except discord.HTTPException:
            review_channel = None

    if not isinstance(review_channel, discord.TextChannel):
        await interaction.followup.send(
            "Не удалось найти закрытый канал организаторов. Сообщи администратору.",
            ephemeral=True
        )
        return

    now = datetime.now(timezone.utc).isoformat()
    attachment_url = attachment.url if attachment else ""
    attachment_name = attachment.filename if attachment else "Файл не приложен"
    full_description = f"Номинируемый: {nominee} ({nominee.id})\n\n{description}"

    with connect_db() as conn:
        cur = conn.execute("""
            INSERT INTO submissions
            (guild_id, user_id, username, category, description,
             attachment_url, attachment_name, video_url, submitted_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            interaction.guild.id,
            interaction.user.id,
            str(interaction.user),
            category.value,
            full_description[:1000],
            attachment_url,
            attachment_name,
            video_url,
            now
        ))
        submission_id = cur.lastrowid

    embed = discord.Embed(
        title=f"📥 Новая номинация #{submission_id}",
        description=description[:4000],
        color=discord.Color.gold(),
        timestamp=datetime.now(timezone.utc)
    )
    embed.add_field(name="Номинация", value=category.value, inline=True)
    embed.add_field(name="Кого номинируют", value=f"{nominee.mention}\n`{nominee}`", inline=True)
    embed.add_field(
        name="Кто предложил",
        value=f"{interaction.user.mention}\n`{interaction.user}`",
        inline=True
    )
    if attachment:
        embed.add_field(
            name="Вложение",
            value=f"[{attachment.filename}]({attachment.url})",
            inline=False
        )
        if (attachment.content_type or "").startswith("image/"):
            embed.set_image(url=attachment.url)
    else:
        embed.add_field(name="Вложение Discord", value="Файл не приложен.", inline=False)

    if video_url:
        embed.add_field(name="🔗 Ссылка на видео", value=f"[Открыть видео / облачный файл]({video_url})", inline=False)
    else:
        embed.add_field(name="🔗 Ссылка на видео", value="Не указана.", inline=False)

    embed.set_footer(text="DireAwards • Закрытый архив материалов")

    try:
        message = await review_channel.send(
            content=f"**Отправка #{submission_id}**",
            embed=embed,
            view=ReviewView(submission_id)
        )
        with connect_db() as conn:
            conn.execute(
                "UPDATE submissions SET review_message_id = ? WHERE id = ?",
                (message.id, submission_id)
            )
    except discord.Forbidden:
        await interaction.followup.send(
            "У бота нет прав отправлять сообщения в закрытый канал. "
            "Проверь права бота и ID канала.",
            ephemeral=True
        )
        return
    except discord.HTTPException:
        log.exception("Не удалось отправить материал в канал организаторов")
        await interaction.followup.send(
            "Не получилось передать материал организаторам. Попробуй ещё раз позже.",
            ephemeral=True
        )
        return

    await interaction.followup.send(
        f"Номинация отправлена! Ты предложил кандидатуру {nominee.mention} "
        f"в категории **{category.value}**. Другие участники твою отправку не увидят.",
        ephemeral=True
    )


@bot.tree.command(name="addnomination", description="Предложить новую номинацию для DireAwards")
@app_commands.describe(
    name="Название новой номинации",
    description="Объясни, что означает номинация и за что в ней будут голосовать"
)
async def addnomination(
    interaction: discord.Interaction,
    name: str,
    description: str
):
    if not interaction.guild:
        await interaction.response.send_message(
            "Эту команду можно использовать только на сервере.", ephemeral=True
        )
        return

    if interaction.channel_id != SUGGESTION_CHANNEL_ID or not ARCHIVE_CHANNEL_ID:
        await interaction.response.send_message(
            "Используй `/addnomination` в канале #dire-предложка. Если каналы ещё не создались, сообщи организатору.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    review_channel = interaction.guild.get_channel(ARCHIVE_CHANNEL_ID)
    if review_channel is None:
        try:
            review_channel = await interaction.guild.fetch_channel(ARCHIVE_CHANNEL_ID)
        except discord.HTTPException:
            review_channel = None

    if not isinstance(review_channel, discord.TextChannel):
        await interaction.followup.send(
            "Не удалось найти закрытый канал организаторов.", ephemeral=True
        )
        return

    embed = discord.Embed(
        title="💡 Предложение новой номинации",
        description=description[:4000],
        color=discord.Color.blurple(),
        timestamp=datetime.now(timezone.utc)
    )
    embed.add_field(name="Название", value=name[:256], inline=False)
    embed.add_field(
        name="Предложил",
        value=f"{interaction.user.mention}\n`{interaction.user}`",
        inline=False
    )
    embed.set_footer(text="DireAwards • Предложения номинаций")

    try:
        await review_channel.send(embed=embed)
    except discord.Forbidden:
        await interaction.followup.send(
            "У бота нет прав отправлять сообщения в закрытый канал.",
            ephemeral=True
        )
        return

    await interaction.followup.send(
        "Предложение новой номинации отправлено организаторам на рассмотрение!",
        ephemeral=True
    )


@bot.tree.command(name="pending", description="Показать последние отправки на рассмотрении")
async def pending(interaction: discord.Interaction):
    if not is_admin(interaction):
        await interaction.response.send_message("Команда только для организаторов.", ephemeral=True)
        return

    with connect_db() as conn:
        rows = conn.execute("""
            SELECT id, username, category, status, submitted_at
            FROM submissions
            ORDER BY id DESC LIMIT 15
        """).fetchall()

    if not rows:
        await interaction.response.send_message("Пока отправок нет.", ephemeral=True)
        return

    lines = [
        f"**#{r['id']}** · {discord.utils.escape_markdown(r['username'])} "
        f"· {r['category']} · **{r['status']}**"
        for r in rows
    ]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(name="direhelp", description="Как отправить материал на DireAwards")
async def direhelp(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🏆 DireAwards — приём материалов",
        description=(
            "Чтобы предложить момент или историю, используй `/submit`.\n\n"
            "Можно прикрепить видео/скриншот, вставить ссылку на Google Диск или Яндекс Диск, "
            "либо отправить только текстовое описание. Укажи номинацию и участника, "
            "расскажи, что произошло.\n\n"
            "Чтобы предложить новую номинацию, используй `/addnomination` и добавь её описание. "
            "Все предложения видны только организаторам в закрытом канале."
        ),
        color=discord.Color.gold()
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


async def health(request):
    return web.json_response({
        "status": "ok",
        "bot_connected": bot.is_ready(),
        "bot": "DireAwards"
    })


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Health endpoint запущен на порту %s", PORT)
    return runner


async def main():
    if not TOKEN:
        raise RuntimeError("Не задан DISCORD_TOKEN в переменных окружения.")
    runner = await start_web_server()
    try:
        async with bot:
            await bot.start(TOKEN)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
