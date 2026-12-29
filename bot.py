"""Telegram bot: send it a video link, it sends the video back.

Runs in two modes:
  * webhook  - when WEBHOOK_URL (or Render's RENDER_EXTERNAL_URL) is set
  * polling  - everywhere else (local run, laptop, VPS)

Env vars: see README-ar.md
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from pathlib import Path

from telegram import LinkPreviewOptions, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from downloader import MAX_FILE_MB, DownloadError, download_media

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO"),
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
OWNER_IDS = {
    int(part)
    for part in re.split(r"[,\s]+", os.getenv("OWNER_ID", "").strip())
    if part.isdigit()
}
PORT = int(os.getenv("PORT", "8080"))
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT", "2"))

URL_RE = re.compile(r"https?://[^\s<>\"'،؛]+", re.IGNORECASE)
GLOBAL_SEM = asyncio.Semaphore(MAX_CONCURRENT)

HELP_TEXT = (
    "أرسل لي رابط فيديو وأنا أنزّله وأرسله لك هنا.\n\n"
    "يشتغل مع: يوتيوب، تيك توك، فيسبوك، إنستغرام، إكس/تويتر، ومنتديات ومواقع الفيديو العامة.\n\n"
    "أوامر:\n"
    "/start أو /help — هذه الرسالة\n"
    "/audio رابط — الصوت فقط (mp3)\n"
    "/id — رقم حسابك في تيليجرام\n\n"
    f"الحد الأقصى للملف {MAX_FILE_MB} ميجا (حد تيليجرام)، والفيديو الطويل يُضغط أو يُرسل بأقل جودة."
)


def is_allowed(update: Update) -> bool:
    if not OWNER_IDS:
        return True
    user = update.effective_user
    return bool(user and user.id in OWNER_IDS)


async def deny(update: Update) -> None:
    user = update.effective_user
    who = user.id if user else "؟"
    await update.effective_message.reply_text(
        f"هذا البوت خاص بصاحبه.\nرقم حسابك: {who}"
    )


class Progress:
    """Throttled status-message editor, safe to call from a worker thread."""

    def __init__(self, message, loop: asyncio.AbstractEventLoop, every: float = 4.0):
        self.message = message
        self.loop = loop
        self.every = every
        self.last = 0.0
        self.last_text = ""
        self.edits = 0

    def __call__(self, text: str) -> None:
        now = time.time()
        if text == self.last_text and now - self.last < 15:
            return
        if now - self.last < self.every and self.edits > 0:
            return
        self.last = now
        self.last_text = text
        self.edits += 1
        self.loop.call_soon_threadsafe(
            lambda: asyncio.create_task(self._edit(text))
        )

    async def _edit(self, text: str) -> None:
        try:
            await self.message.edit_text(text)
        except TelegramError:
            pass


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    u = update.effective_user
    log.info("start from user_id=%s chat_id=%s name=%s", u.id if u else None, update.effective_chat.id, u.first_name if u else None)
    if not is_allowed(update):
        await deny(update)
        return
    extra = "" if OWNER_IDS else "\n\n🔒 لتفعيل القفل: أرسل /id وأرسل الرقم لصاحب البوت."
    await update.message.reply_text(HELP_TEXT + extra)


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    await update.message.reply_text(
        f"رقم حسابك: {user.id}\nرقم المحادثة: {chat.id}"
    )


def _caption(media, url: str) -> str:
    title = media.title[:200]
    bits = [title]
    if media.duration:
        bits.append(f"{media.duration // 60}:{media.duration % 60:02d}")
    if media.note:
        bits.append(media.note)
    caption = "\n".join(bits)
    return caption[:1000]


async def run_job(update: Update, context: ContextTypes.DEFAULT_TYPE, url: str, audio_only: bool) -> None:
    message = update.effective_message
    user = update.effective_user
    if context.user_data.get("busy"):
        await message.reply_text("عندك تحميل شغّال. خلصه وأرسل الرابط من جديد.")
        return
    if GLOBAL_SEM.locked():
        status = await message.reply_text("⏳ السيرفر مشغول بتحميل ثاني، رابطك في الانتظار…")
    else:
        status = await message.reply_text("🔎 أفحص الرابط…")

    context.user_data["busy"] = True
    loop = asyncio.get_running_loop()
    progress = Progress(status, loop)
    media = None
    try:
        await message.chat.send_action(ChatAction.TYPING)
        async with GLOBAL_SEM:
            media = await asyncio.to_thread(download_media, url, progress, audio_only)

        await status.edit_text("📤 أرسل الملف…")
        caption = _caption(media, url)
        size = media.path.stat().st_size
        log.info("sending %s (%.1f MB) to %s", media.path.name, size / 1048576, user.id if user else "?")

        with open(media.path, "rb") as fh:
            if media.is_audio:
                await message.reply_audio(
                    audio=fh,
                    caption=caption,
                    title=media.title[:64],
                    duration=media.duration or None,
                    read_timeout=180,
                    write_timeout=600,
                )
            else:
                await message.reply_video(
                    video=fh,
                    caption=caption,
                    duration=media.duration or None,
                    width=media.width or None,
                    height=media.height or None,
                    supports_streaming=True,
                    filename=media.path.name[:64],
                    read_timeout=180,
                    write_timeout=600,
                )
        await status.delete()
    except DownloadError as exc:
        await status.edit_text(f"⚠️ {exc}")
    except TelegramError as exc:
        log.warning("telegram error: %s", exc)
        await status.edit_text(
            "⚠️ نزّلت الملف لكن تيليجرام رفض الإرسال. جرّب رابط ثاني أو اطلب الصوت فقط."
        )
    except Exception:  # noqa: BLE001
        log.exception("job failed for %s", url)
        await status.edit_text("⚠️ صار خطأ غير متوقع. جرّب مرة ثانية.")
    finally:
        if media is not None:
            media.cleanup()
        context.user_data["busy"] = False


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        await deny(update)
        return
    text = update.message.text or ""
    u = update.effective_user
    log.info("message from user_id=%s chat_id=%s", u.id if u else None, update.effective_chat.id)
    urls = URL_RE.findall(text)
    if not urls:
        await update.message.reply_text(
            "أرسل رابط فيديو يبدأ بـ https://\nمثال: https://youtu.be/…",
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        return
    await run_job(update, context, urls[0], audio_only=False)


async def on_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update):
        await deny(update)
        return
    text = update.message.text or ""
    u = update.effective_user
    log.info("message from user_id=%s chat_id=%s", u.id if u else None, update.effective_chat.id)
    urls = URL_RE.findall(text)
    if not urls:
        await update.message.reply_text("اكتب: /audio ثم الرابط")
        return
    await run_job(update, context, urls[0], audio_only=True)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("update error", exc_info=context.error)


def build_app() -> Application:
    app = (
        Application.builder()
        .token(TOKEN)
        .read_timeout(120)
        .write_timeout(600)
        .connect_timeout(30)
        .pool_timeout(30)
        .build()
    )
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("audio", on_audio))
    app.add_handler(CommandHandler("mp3", on_audio))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN غير مضبوط.")
    app = build_app()

    base = WEBHOOK_URL or (RENDER_URL.rstrip("/") + "/webhook" if RENDER_URL else "")
    if base:
        if not base.endswith("/webhook"):
            base = base.rstrip("/") + "/webhook"
        log.info("starting webhook on port %s -> %s", PORT, base)
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path="webhook",
            webhook_url=base,
            secret_token=WEBHOOK_SECRET or None,
            drop_pending_updates=True,
            allowed_updates=Update.ALL_TYPES,
        )
    else:
        log.info("starting polling")
        app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
