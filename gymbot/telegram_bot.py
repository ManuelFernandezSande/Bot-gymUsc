"""Capa fina sobre python-telegram-bot. La lógica está en `gymbot.app`."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    TypeHandler,
    filters,
)

from gymbot.app import GymBot, Reply
from gymbot.domain.timeutil import TZ

log = logging.getLogger(__name__)


def keyboard(reply: Reply) -> InlineKeyboardMarkup | None:
    if not reply.buttons:
        return None
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(b.text, callback_data=b.data) for b in row] for row in reply.buttons]
    )


async def send(bot: Bot, chat_id: int, replies: list[Reply]) -> None:
    for reply in replies:
        await bot.send_message(chat_id, reply.text, reply_markup=keyboard(reply))


TYPING_EVERY_S = 4  # Telegram mantiene «escribiendo…» unos 5 s


async def while_typing(bot: Bot, chat_id: int, work):
    """Repite «escribiendo…» mientras dura `work` (una orden real puede tardar 10-30 s)."""

    async def keep_typing() -> None:
        while True:
            with contextlib.suppress(TelegramError):
                await bot.send_chat_action(chat_id, ChatAction.TYPING)
            await asyncio.sleep(TYPING_EVERY_S)

    task = asyncio.create_task(keep_typing())
    try:
        return await work
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def build_application(gym: GymBot, chat_id: int, *, token: str | None = None, bot: Bot | None = None) -> Application:
    builder = Application.builder()
    if bot is not None:  # tests: bot sin red (PTB no admite defaults con un bot ya creado)
        builder = builder.bot(bot).updater(None)
    else:
        # Defaults(tzinfo): las horas sin zona del programador serían UTC (en una VM de EE. UU., otras).
        builder = builder.token(token).defaults(Defaults(tzinfo=TZ))
    app = builder.build()

    async def only_my_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Grupo -1: corre antes que cualquier otro handler y corta todo lo que no
        # venga de TELEGRAM_CHAT_ID (mensajes, botones y cualquier otro update).
        chat = update.effective_chat
        if chat is None or chat.id != chat_id:
            raise ApplicationHandlerStop

    async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        replies = await while_typing(context.bot, chat_id, gym.handle_text(update.effective_message.text))
        await send(context.bot, chat_id, replies)

    async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()
        try:
            # Quita los botones del mensaje pulsado para que no se reutilicen.
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass
        replies = await while_typing(context.bot, chat_id, gym.handle_button(query.data or ""))
        await send(context.bot, chat_id, replies)

    async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        log.error("Error procesando un update", exc_info=context.error)

    app.add_handler(TypeHandler(Update, only_my_chat), group=-1)
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT, on_text))
    app.add_error_handler(on_error)
    return app
