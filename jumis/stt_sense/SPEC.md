# SPEC: stt_sense

## Суть работы

Распознавание речи (ASR) локально на GPU:

- `stt_asr.py` — `FastTranscriber` на `kairos_asr.KairosASR`;
- скачивание голосовых из Telegram Bot API (короткий таймаут) и транскрибация из памяти;
  Bot API — **страховочный** канал: приоритет источника выбирает агент (`VOICE_SOURCE`);
- сериализация доступа к GPU через `asyncio.Lock`.

## Входные данные

- `audio_bytes: bytes` + расширение (по умолчанию `.ogg`).
- `transcribe_telegram_voice(bot, file_id, retries=1, timeout=10)` — файл голосового в Telegram.
- Устройство: `cuda` (по умолчанию; требуется рабочий GPU).
- Модель Kairos ASR грузится синхронно при импорте пакета, выполняется прогрев.

## Выходные данные

- `transcribe(...) -> str` — полный текст (`result.full_text`).
- `transcribe_telegram_voice(...) -> str | None` — `None`, если файл не скачался.
- Глобальный синглтон `stt` из `__init__.py` (модель загружается один раз).

## Логика (Вариации)

1. `__init__`: `KairosASR(device)` + `_warmup()` — нулевой WAV 0.5 с прогоняется через модель.
2. `transcribe`: ожидание `asyncio.Lock` (очередь к GPU) → `run_in_executor` → `_transcribe_sync`.
3. `_transcribe_sync`: байты пишутся во временный файл, `asr.transcribe(path)`, файл удаляется в `finally`.
4. `download_telegram_file`: `bot.get_file(request_timeout=timeout)` и `bot.download_file(timeout=timeout)`;
   по умолчанию **одна попытка на 10 секунд**. Было 3 попытки по 60 с — три минуты тишины;
   такое ожидание признано недопустимым, страховкой служит юзербот (см. [SPEC jumis_agent](../jumis_agent/SPEC.md)).
5. `transcribe_telegram_voice`: скачивание → `transcribe`.
6. Используется в двух местах: голос владельца боту (`JumisAgent`) и голосовые собеседников (`IngestionWorker`).

## Обработка ошибок

- Ошибка скачивания (10 с) → `None`; агент пробует второй источник, и только если оба молчат —
  просит повторить. Ingest по-прежнему пишет заглушку `[Ошибка расшифровки голосового]`.
- Исключение транскрибации в ingest ловится, текст заменяется на `[Ошибка расшифровки голосового]`.
- В обработчике бота ошибка STT не перехвачена локально — уходит в общий `except` агента.
- Временный файл удаляется в `finally`; при сбое `_warmup` приложение не стартует.
