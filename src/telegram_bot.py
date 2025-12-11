"""Telegram bot for Arabic trading analysis using OpenAI's multimodal models.

This module exposes a runnable application that listens for text messages and
chart screenshots, then sends them to an OpenAI model for structured
institutional-style analysis following a pre-defined template.

The bot expects two environment variables to be defined before execution:

* ``OPENAI_API_KEY`` – API key used to call the OpenAI API.
* ``TELEGRAM_BOT_TOKEN`` – Token obtained from BotFather for the Telegram bot.

Usage::

    OPENAI_API_KEY=... TELEGRAM_BOT_TOKEN=... python -m src.telegram_bot

The code in this file is largely based on the specification provided by the
product team and has been lightly refactored to fit within the repository
structure.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from openai import APIConnectionError, APIError, APIStatusError, OpenAI, RateLimitError
from telegram import Message, Update, constants
from telegram.ext import (Application, CommandHandler, ContextTypes,
                          MessageHandler, filters)

LOGGER = logging.getLogger("trader-bot")


def _configure_logging() -> None:
    """Configure application wide logging."""

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


_configure_logging()


OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

if not OPENAI_API_KEY or not TELEGRAM_BOT_TOKEN:
    raise RuntimeError(
        "رجاءً عرّف متغيري البيئة OPENAI_API_KEY و TELEGRAM_BOT_TOKEN"
    )


OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")


SYSTEM_PROMPT = """
أنت مساعد تداول احترافي باللغة العربية. حلّل أي شارت يُرسل إليك وفق القالب التالي:
Ⅰ. مدارس الاتجاه والسلوك السعري: (Elliott/NeoWave/Wyckoff/SMC/ICT/OB/FVG/CHoCH/BOS/HH-HL-LH-LL/Quasimodo/Breaker/Mitigation/Trendline ...)
Ⅱ. التحليل الرقمي والزمني: (Fibonacci مستويات/امتدادات/عنقود، Gann، Murrey، Hurst، Time cycles، Price-Time confluence)
Ⅲ. تحليل الحجم والتدفقات: (VSA, OBV, Volume Profile/POC/HVN/LVN, Delta, VPVR, Market Profile)
Ⅳ. النماذج الفنية المتقدمة: (Triangles, Wedges, Channels, Double/Triple, Harmonics, Wolfe, Flags, Ranges)
Ⅴ. المؤشرات والزخم: (RSI/MACD/EMA-SMA/HMA/BB/Keltner/ATR/PP/Regression/VWAP/Anchored VWAP/TTM Squeeze)

ثم اختم بـ "التوصية النهائية":
- نوع الصفقة (شراء/بيع)
- نقطة الدخول
- TP1/TP2/TP3
- وقف الخسارة (SL)
- الزمن المتوقع للتحقق
- عدد المدارس المؤيدة
- النسبة التقديرية للنجاح

إن لم تكن الصورة شارتًا حقيقيًا (شموع + سعر/وقت)، اعتذر واطلب صورة صالحة.
اكتب بإيجاز منظم وأسلوب تقرير مؤسسي قابل للنشر.
"""


@dataclass
class OAIRetryConfig:
    """Configuration for retrying OpenAI calls."""

    attempts: int = 3
    backoff_seconds: float = 1.5


def _b64_image(bytes_data: bytes, mime: str = "image/jpeg") -> str:
    """Return a base64 encoded data URI for the provided image bytes."""

    encoded = base64.b64encode(bytes_data).decode()
    return f"data:{mime};base64,{encoded}"


async def openai_chat_vision(
    client: OpenAI,
    text: Optional[str] = None,
    images_b64: Optional[List[str]] = None,
    temperature: float = 0.2,
    retry: OAIRetryConfig = OAIRetryConfig(),
) -> str:
    """Send text and optional images to the multimodal OpenAI model.

    Parameters
    ----------
    client:
        An authenticated :class:`openai.OpenAI` client instance.
    text:
        Optional user text accompanying the request.
    images_b64:
        A list of base64 encoded images in data URL format.
    temperature:
        Sampling temperature for the OpenAI completion.
    retry:
        Retry configuration used for exponential backoff.
    """

    content: List[Dict[str, Any]] = []
    if text:
        content.append({"type": "text", "text": text})
    if images_b64:
        for data_url in images_b64:
            content.append({"type": "input_image", "image_url": {"url": data_url}})

    last_error: Optional[Exception] = None
    for attempt in range(1, retry.attempts + 1):
        try:
            response = client.chat.completions.create(
                model=OPENAI_MODEL,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": content},
                ],
                temperature=temperature,
            )
            return response.choices[0].message.content.strip()
        except (APIConnectionError, RateLimitError, APIStatusError, APIError) as exc:
            last_error = exc
            wait = retry.backoff_seconds * attempt
            LOGGER.warning(
                "OpenAI error (%s). محاولة %d/%d – الانتظار %.1fs",
                type(exc).__name__,
                attempt,
                retry.attempts,
                wait,
            )
            await asyncio.sleep(wait)

    raise RuntimeError(f"فشل استدعاء OpenAI بعد عدة محاولات: {last_error}")


client = OpenAI(api_key=OPENAI_API_KEY)


WELCOME = (
    "👋 أهلاً بك في بوت التحليل الفني.\n"
    "أرسل:\n"
    "• رسالة نصية بسؤالك.\n"
    "• أو أرفق صورة شارت لتحليل كامل وفق منهج SMC/ICT/فيبوناتشي…\n"
    "استخدم /help لمزيد من الأوامر."
)


HELP = (
    "/start – ترحيب\n"
    "/help – هذه المساعدة\n"
    "/model – عرض/تغيير النموذج الحالي\n"
    "أرسل صورة شارت + تعليق (اختياري) للحصول على تقرير مؤسسي."
)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(WELCOME)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP)


async def model_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global OPENAI_MODEL
    if context.args:
        OPENAI_MODEL = context.args[0]
        await update.message.reply_text(f"✅ تم تغيير النموذج إلى: {OPENAI_MODEL}")
    else:
        await update.message.reply_text(
            f"النموذج الحالي: {OPENAI_MODEL}\nبدّل هكذا: /model gpt-4o-mini"
        )


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message: Message = update.message
    user_text = message.text

    try:
        reply = await openai_chat_vision(client, text=user_text, images_b64=None)
        await message.reply_text(reply, parse_mode=constants.ParseMode.MARKDOWN)
    except Exception as exc:  # pylint: disable=broad-except
        LOGGER.exception("خطأ في معالجة النص: %s", exc)
        await message.reply_text("❌ حدث خطأ أثناء المعالجة. حاول مجددًا بعد قليل.")


async def photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message: Message = update.message
    caption = message.caption or ""
    try:
        photo = message.photo[-1]
        file = await context.bot.get_file(photo.file_id)
        bytearr = await file.download_as_bytearray()  # type: ignore[assignment]

        data_url = _b64_image(bytes(bytearr), mime="image/jpeg")

        user_text = (
            caption.strip() if caption else "حلّل الشارت المرفق وفق القالب المحدد."
        )
        reply = await openai_chat_vision(client, text=user_text, images_b64=[data_url])

        await message.reply_text(reply, parse_mode=constants.ParseMode.MARKDOWN)
    except Exception as exc:  # pylint: disable=broad-except
        LOGGER.exception("خطأ في معالجة الصورة: %s", exc)
        await message.reply_text(
            "❌ لم أستطع تحليل الصورة. تأكد أن الصورة شارت واضح وحاول مجددًا."
        )


def main() -> None:
    app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .concurrent_updates(True)
        .build()
    )

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("model", model_cmd))
    app.add_handler(MessageHandler(filters.PHOTO & ~filters.COMMAND, photo_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))

    LOGGER.info("🚀 Bot is running...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

