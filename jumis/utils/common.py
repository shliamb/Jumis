#! master/utils/common.py
import re
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
# from croniter import croniter
from typing import Any, Dict, Optional
from config import TIME_ZONE





def get_now_datetime() -> datetime:
    """Возвращает текущее время строго в часовом поясе приложения."""
    return datetime.now(ZoneInfo(TIME_ZONE)).replace(tzinfo=None)

def seconds_until_local(hhmm: str, now: datetime | None = None) -> float:
    """Секунды до ближайшего HH:MM по часовому поясу приложения.

    05:00 сегодня, если ещё не наступило, иначе завтра. Используется ночным
    перезапуском контейнера (сброс кэша GPU). `now` — aware datetime (для
    тестов); по умолчанию текущее время в TIME_ZONE.
    """
    hour, minute = (int(part) for part in hhmm.split(":"))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"некорректное время: {hhmm!r}")
    tz = ZoneInfo(TIME_ZONE)
    current = (now or datetime.now(tz)).astimezone(tz)
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return (target - current).total_seconds()


def get_date_str() -> str:
    """Получение текущей даты и времени по настенным часам из TIME_ZONE."""
    return get_now_datetime().strftime("%Y-%m-%d %H:%M:%S")

def to_cleen(dt: datetime) -> datetime:
    """Очищает дополнительно datetime от timezone"""
    return dt.replace(tzinfo=None)

def to_app_tz_naive(dt: datetime) -> datetime:
    """Переводит datetime в нужный часовой пояс и очищает от tzinfo."""
    return dt.astimezone(ZoneInfo(TIME_ZONE)).replace(tzinfo=None)

def get_date_datetime(dt: str) -> datetime:
    """Переводит str в datetime и очищает от tzinfo."""
    return datetime.fromisoformat(dt).replace(tzinfo=None)










def extract_id_from_message(text: str):
    """ Извлечение bot id из формата: 
        [8660011450]: Сообщение боту! """
    match = re.match(r'\[(\d+)\]:', text)
    if match:
        return int(match.group(1))
    return None


def extract_text_after_id(text: str):
    """ Разделяем по ': ' и берём вторую часть """
    parts = text.split(']: ', 1)
    if len(parts) > 1:
        return parts[1]
    return text  # если нет ID, возвращаем как есть





def sanitize_human_text(text: str) -> str:
    """
    Приводит текст к обычному 'человеческому' виду:
    - Заменяет длинные тире ('—', '–') на короткий дефис ('-')
    - Полностью удаляет эмодзи и иконки
    - Снимает Markdown-разметку (#, **, *, _, `)
    - Сохраняет аккуратные абзацы и структуру
    """
    if not text:
        return ""

    # 1. Нормализация переносов строк и тире
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = text.replace("—", "-").replace("–", "-")

    # 2. Удаление ИИ-заголовков (символы # в начале строк)
    text = re.sub(r'^\s*#+\s*', '', text, flags=re.MULTILINE)

    # 3. Удаление всех типов Unicode-эмодзи
    emoji_pattern = re.compile(
        "["
        "\U0001F600-\U0001F64F"
        "\U0001F300-\U0001F5FF"
        "\U0001F680-\U0001F6FF"
        "\U0001F700-\U0001F77F"
        "\U0001F780-\U0001F7FF"
        "\U0001F800-\U0001F8FF"
        "\U0001F900-\U0001F9FF"
        "\U0001FA00-\U0001FA6F"
        "\U0001FA70-\U0001FAFF"
        "\u2600-\u26FF"
        "\u2700-\u27BF"
        "]+", 
        flags=re.UNICODE
    )
    text = emoji_pattern.sub("", text)

    # 4. Удаление Markdown-тегов (**, *, _, `)
    text = re.sub(r'\*{1,2}(.*?)\*{1,2}', r'\1', text)
    text = re.sub(r'_{1,2}(.*?)_{1,2}', r'\1', text)
    text = re.sub(r'`{1,3}(.*?)(`{1,3}|$)', r'\1', text)

    # 5. Построчная очистка: убираем лишние пробелы, сохраняя пустые строки
    lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in text.split('\n')]
    text = '\n'.join(lines)

    # 6. Ограничение подряд идущих пустых строк (не более 1 пустой строки между абзацами)
    text = re.sub(r'\n{3,}', '\n\n', text)

    return text.strip()



def split_html_text(text: str, max_length: int = 4000) -> list[str]:
    """
    Разбивает длинный HTML-текст на куски не более max_length символов,
    не разрывая закрывающие и открывающие HTML-теги.
    """
    if len(text) <= max_length:
        return [text]

    chunks = []
    while text:
        if len(text) <= max_length:
            chunks.append(text)
            break

        # Ищем безопасное место для разреза (перенос строки или пробел)
        split_at = text.rfind('\n', 0, max_length)
        if split_at == -1 or split_at < max_length // 2:
            split_at = text.rfind(' ', 0, max_length)

        if split_at == -1:
            split_at = max_length

        chunk = text[:split_at]
        text = text[split_at:].lstrip('\n')

        chunks.append(chunk)

    return chunks


