"""Настройки проактивных уведомлений в личном чате."""

import contextlib
import uuid

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app import cities
from app.notification_store import NotificationStore

router = Router(name="notifications")
router.message.filter(F.chat.type == "private")
router.callback_query.filter(F.message.chat.type == "private")


class CityCallback(CallbackData, prefix="city"):
    decision: str
    token: str


@router.message(Command("city"))
async def on_city(message: Message, command: CommandObject, notifications: NotificationStore):
    if not message.from_user:
        return
    user_id = message.from_user.id
    await notifications.remember_private(user_id, message.chat.id)
    query = (command.args or "").strip()
    try:
        city, token = await cities.propose(notifications, user_id, query)
    except cities.CityError as exc:
        await message.answer(str(exc), parse_mode=None)
        return
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Подтвердить",
                    callback_data=CityCallback(decision="ok", token=token.hex).pack(),
                ),
                InlineKeyboardButton(
                    text="Отмена", callback_data=CityCallback(decision="no", token=token.hex).pack()
                ),
            ]
        ]
    )
    await message.answer(
        f"Сохранить {city['name']}, {city.get('region') or 'область не указана'}, "
        f"{city['country']}?",
        reply_markup=keyboard,
        parse_mode=None,
    )


@router.callback_query(CityCallback.filter())
async def on_city_button(
    callback: CallbackQuery, callback_data: CityCallback, notifications: NotificationStore
):
    try:
        token = uuid.UUID(hex=callback_data.token)
    except ValueError:
        await callback.answer("Кнопка устарела.")
        return
    if callback_data.decision == "ok":
        try:
            saved = await cities.confirm(notifications, callback.from_user.id, token)
        except cities.CityError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        text = "Город сохранён." if saved else "Подтверждение устарело."
    elif callback_data.decision == "no":
        await notifications.cancel_city(callback.from_user.id, token)
        text = "Выбор города отменён."
    else:
        await callback.answer("Кнопка устарела.")
        return
    with contextlib.suppress(TelegramBadRequest):
        await callback.answer()
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(text, parse_mode=None)


@router.message(Command("briefing_on", "briefing_off"))
async def on_briefing(message: Message, command: CommandObject, notifications: NotificationStore):
    if not message.from_user:
        return
    user_id = message.from_user.id
    await notifications.remember_private(user_id, message.chat.id)
    enabled = command.command == "briefing_on"
    if not await notifications.set_briefing(user_id, enabled):
        await message.answer("Сначала настройте /timezone и подтвердите /city.")
        return
    await message.answer(
        "Ежедневная сводка включена." if enabled else "Ежедневная сводка выключена."
    )


@router.message(Command("notifications"))
async def on_notifications(message: Message, notifications: NotificationStore):
    if not message.from_user:
        return
    user_id = message.from_user.id
    await notifications.remember_private(user_id, message.chat.id)
    settings = await notifications.get_settings(user_id)
    city = settings["city"]
    city_name = f"{city['name']}, {city['country']}" if city else "не выбран"
    await message.answer(
        f"Город: {city_name}\nЧасовой пояс: {settings['timezone'] or 'не задан'}\n"
        f"Сводка в 08:00: {'включена' if settings['briefing_enabled'] else 'выключена'}",
        parse_mode=None,
    )
