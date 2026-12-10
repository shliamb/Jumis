# database/settings.py
"""
Системные настройки в БД: пары ключ → значение.

Нужны там, где выбор делается из админки и должен пережить перезапуск
(сейчас — включение локальной транскрибации). `.env` задаёт значение по
умолчанию, БД — осознанный выбор владельца и перекрывает его.

Ключи и значения — обычные строки; булевы/int читаются хелперами.
"""
from typing import Optional

from logs.set_logger import logger
from database import db


class DBSettings:

    def __init__(self):
        self.db = db

    async def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        try:
            value = await self.db.fetchval("SELECT value FROM settings WHERE key = $1;", key)
        except Exception as e:
            # Таблицы ещё нет (самый первый старт до ensure_schema) или БД
            # недоступна — не роняем бота, отдаём значение по умолчанию.
            logger.warning("[Settings] Не удалось прочитать %s: %s", key, e)
            return default
        return default if value is None else value

    async def set(self, key: str, value) -> bool:
        try:
            await self.db.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES ($1, $2, NOW())
                ON CONFLICT (key) DO UPDATE
                   SET value = EXCLUDED.value,
                       updated_at = NOW();
                """,
                key, str(value),
            )
            return True
        except Exception as e:
            logger.error("[Settings] Не удалось записать %s=%s: %s", key, value, e, exc_info=True)
            return False

    async def delete(self, key: str) -> bool:
        try:
            await self.db.execute("DELETE FROM settings WHERE key = $1;", key)
            return True
        except Exception as e:
            logger.error("[Settings] Не удалось удалить %s: %s", key, e)
            return False

    async def get_bool(self, key: str, default: bool = False) -> bool:
        raw = await self.get(key)
        if raw is None:
            return default
        return str(raw).strip().lower() in ("1", "true", "yes", "on", "да")

    async def get_int(self, key: str, default: int = 0) -> int:
        raw = await self.get(key)
        if raw is None or not str(raw).strip():
            return default
        try:
            return int(str(raw).strip())
        except (TypeError, ValueError):
            return default
