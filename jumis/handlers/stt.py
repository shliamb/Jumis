# jumis/handlers/stt.py
"""
Админка локальной транскрибации голосовых (Kairos на GPU).

/stt показывает статус и даёт кнопки. Любое переключение меняет флаг в БД
(`settings.stt_enabled`) и перезапускает процесс: только так модель реально
загружается в видеопамять или освобождает её. Модель и веса уже лежат в
образе/`models_cache` — пересборка и интернет не нужны.
"""
import asyncio
import os

from aiogram import F, Router, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from config import ADMIN_ID
from database.settings import DBSettings
from handlers.common import delayed_restart, rights_verification, typing
from logs.set_logger import logger
from stt_sense import stt


router = Router()
db_settings = DBSettings()


def _lang(source) -> str:
    code = getattr(getattr(source, "from_user", None), "language_code", "") or ""
    return "ru" if code.lower().startswith("ru") else "en"


def _gpu_available() -> bool:
    """Есть ли GPU у процесса — без инициализации CUDA.

    `torch.cuda.is_available()` создаёт CUDA-контекст и сразу занимает
    видеопамять, а при выключенной транскрибации она должна оставаться
    свободной. Поэтому смотрим только на устройства, которые Docker
    пробросил в контейнер (или которые есть на хосте при локальном запуске).
    """
    if stt.is_loaded():
        return True
    return os.path.exists("/dev/nvidia0") or os.path.exists("/dev/nvidiactl")


def _status_text(lang: str) -> str:
    loaded = stt.is_loaded()
    gpu = _gpu_available()

    if lang == "ru":
        if stt.enabled:
            state = "включена" + (", модель загружена" if loaded else ", модель не загружена")
        else:
            state = "выключена — Kairos не загружается, видеопамять свободна"
        gpu_text = "доступен" if gpu else "недоступен в контейнере"
        return "\n".join([
            "<b>🎙 ТРАНСКРИБАЦИЯ ГОЛОСОВЫХ</b>",
            "─────────────────",
            f"Сейчас: <b>{state}</b>",
            f"GPU: {gpu_text}",
            "",
            "Локальная модель (Kairos) нужна только для расшифровки голосовых.",
            "Включение займёт видеопамять; выключение освободит её полностью.",
        ])

    if stt.enabled:
        state = "on" + (", model loaded" if loaded else ", model not loaded")
    else:
        state = "off — Kairos is not loaded, VRAM is free"
    gpu_text = "available" if gpu else "not available in the container"
    return "\n".join([
        "<b>🎙 VOICE TRANSCRIPTION</b>",
        "─────────────────",
        f"Now: <b>{state}</b>",
        f"GPU: {gpu_text}",
        "",
        "The local model (Kairos) is only needed to transcribe voice messages.",
        "Enabling it uses VRAM; disabling frees it completely.",
    ])


def _menu_keyboard(lang: str) -> InlineKeyboardMarkup:
    if stt.enabled:
        action = InlineKeyboardButton(
            text="⏹ Выключить" if lang == "ru" else "⏹ Turn off",
            callback_data="stt:disable",
        )
    else:
        action = InlineKeyboardButton(
            text="🎙 Включить" if lang == "ru" else "🎙 Turn on",
            callback_data="stt:enable",
        )
    refresh = InlineKeyboardButton(
        text="🔄 Обновить" if lang == "ru" else "🔄 Refresh",
        callback_data="stt:refresh",
    )
    return InlineKeyboardMarkup(inline_keyboard=[[action], [refresh]])


def _confirm_keyboard(lang: str, yes_callback: str) -> InlineKeyboardMarkup:
    yes = InlineKeyboardButton(
        text="✅ Да, включить" if lang == "ru" else "✅ Yes, turn on",
        callback_data=yes_callback,
    )
    cancel = InlineKeyboardButton(
        text="↩️ Отмена" if lang == "ru" else "↩️ Cancel",
        callback_data="stt:cancel",
    )
    return InlineKeyboardMarkup(inline_keyboard=[[yes], [cancel]])


def _confirm_text(lang: str) -> str:
    if lang == "ru":
        return "\n".join([
            "<b>Включить транскрибацию через GPU?</b>",
            "",
            "• Jumis перезапустится",
            "• Kairos загрузится в видеопамять",
            "",
            "Модель уже лежит в models_cache — ни собирать, ни скачивать ничего не нужно.",
        ])
    return "\n".join([
        "<b>Enable GPU transcription?</b>",
        "",
        "• Jumis will restart",
        "• Kairos will be loaded into VRAM",
        "",
        "The model is already in models_cache — no rebuild or download needed.",
    ])


def _disable_confirm_text(lang: str) -> str:
    if lang == "ru":
        return "\n".join([
            "<b>Выключить локальную транскрибацию?</b>",
            "",
            "• Jumis перезапустится",
            "• Kairos не будет загружен, видеопамять освободится",
            "",
            "Голосовые расшифровываться не будут — их придётся присылать текстом.",
        ])
    return "\n".join([
        "<b>Turn off local transcription?</b>",
        "",
        "• Jumis will restart",
        "• Kairos will not be loaded, VRAM is freed",
        "",
        "Voice messages will not be transcribed — send text instead.",
    ])


def _disable_confirm_keyboard(lang: str) -> InlineKeyboardMarkup:
    yes = InlineKeyboardButton(
        text="✅ Да, выключить" if lang == "ru" else "✅ Yes, turn off",
        callback_data="stt:disable_yes",
    )
    cancel = InlineKeyboardButton(
        text="↩️ Отмена" if lang == "ru" else "↩️ Cancel",
        callback_data="stt:cancel",
    )
    return InlineKeyboardMarkup(inline_keyboard=[[yes], [cancel]])


async def _send_status(target, lang: str, with_keyboard: bool = True) -> None:
    await target.answer(
        _status_text(lang),
        parse_mode="HTML",
        reply_markup=_menu_keyboard(lang) if with_keyboard else None,
    )


@router.message(Command("stt"))
async def stt_menu(message: types.Message):
    """Статус локальной транскрибации и кнопки управления."""
    await typing(message)
    lang = _lang(message)
    if not await rights_verification(message.from_user.id, lang, message):
        return
    logger.info("STT menu requested: user=%s", message.from_user.id)
    await _send_status(message, lang)


@router.callback_query(F.data.startswith("stt:"))
async def stt_callback(callback: types.CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("🔐 Вы не имеете доступа!", show_alert=True)
        return

    lang = _lang(callback)
    action = callback.data.split(":", 1)[1]

    # --- показ подтверждения включения -----------------------------------
    if action == "enable":
        if not _gpu_available():
            text = (
                "GPU недоступен в контейнере — включать нечего. Нужен хост с NVIDIA."
                if lang == "ru"
                else "GPU is not available in the container — nothing to enable."
            )
            await callback.answer(text, show_alert=True)
            return
        await callback.message.edit_text(
            _confirm_text(lang),
            parse_mode="HTML",
            reply_markup=_confirm_keyboard(lang, "stt:enable_yes"),
        )
        await callback.answer()
        return

    # --- подтверждение включения -----------------------------------------
    if action in ("enable_yes", "retry"):
        if not _gpu_available():
            text = (
                "GPU недоступен в контейнере — включать нечего."
                if lang == "ru"
                else "GPU is not available in the container."
            )
            await callback.answer(text, show_alert=True)
            return

        await db_settings.set("stt_enabled", 1)
        await db_settings.set("stt_load_fails", 0)
        await db_settings.set("stt_notice_pending", 1)
        logger.warning("STT enabled via admin, restarting: user=%s", callback.from_user.id)

        text = (
            "⏳ Перезапускаюсь и загружаю модель…"
            if lang == "ru"
            else "⏳ Restarting and loading the model…"
        )
        try:
            await callback.message.edit_text(text)
        except Exception:
            await callback.message.answer(text)
        await callback.answer()
        asyncio.create_task(delayed_restart(callback.bot))
        return

    # --- показ подтверждения выключения ----------------------------------
    if action == "disable":
        await callback.message.edit_text(
            _disable_confirm_text(lang),
            parse_mode="HTML",
            reply_markup=_disable_confirm_keyboard(lang),
        )
        await callback.answer()
        return

    # --- подтверждение выключения ----------------------------------------
    if action == "disable_yes":
        await db_settings.set("stt_enabled", 0)
        await db_settings.set("stt_load_fails", 0)
        await db_settings.set("stt_notice_pending", 0)
        logger.warning("STT disabled via admin, restarting: user=%s", callback.from_user.id)

        text = (
            "⏳ Перезапускаюсь без загрузки модели…"
            if lang == "ru"
            else "⏳ Restarting without loading the model…"
        )
        try:
            await callback.message.edit_text(text)
        except Exception:
            await callback.message.answer(text)
        await callback.answer()
        asyncio.create_task(delayed_restart(callback.bot))
        return

    # --- «оставить выключенной» после сбоя загрузки ----------------------
    if action == "off":
        await db_settings.set("stt_enabled", 0)
        await db_settings.set("stt_load_fails", 0)
        await db_settings.set("stt_notice_pending", 0)
        logger.warning("STT left off after failure: user=%s", callback.from_user.id)

        text = (
            "Оставлено выключенной. Kairos не будет загружаться, видеопамять свободна."
            if lang == "ru"
            else "Left off. Kairos will not be loaded and VRAM stays free."
        )
        try:
            await callback.message.edit_text(text, reply_markup=None)
        except Exception:
            await callback.message.answer(text)
        await callback.answer()
        return

    # --- обновить статус / отмена ----------------------------------------
    if action in ("refresh", "cancel"):
        await callback.message.edit_text(
            _status_text(lang),
            parse_mode="HTML",
            reply_markup=_menu_keyboard(lang),
        )
        await callback.answer()
        return

    await callback.answer()
