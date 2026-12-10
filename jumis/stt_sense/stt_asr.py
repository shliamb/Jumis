import asyncio
import time
from typing import Optional
import tempfile
import os

from logs.set_logger import logger


class FastTranscriber:
    """Локальная транскрибация Kairos ASR.

    Модель НЕ грузится при импорте: включение/выключение решается на старте
    (`configure` + `load`). Это позволяет ставить всё заранее, но не занимать
    видеопамять, пока локальная расшифровка не нужна: при выключенном флаге
    `kairos_asr` и CUDA-контекст не инициализируются вовсе.

    Загрузка/выгрузка — по требованию, транскрибация — в отдельном потоке под
    asyncio-локом (очередь к GPU).
    """

    def __init__(self, device: str = "cuda"):
        self.device = device
        self.asr = None
        self.enabled = False          # эффективный режим этого процесса
        self.load_error: Optional[str] = None
        self._lock: Optional[asyncio.Lock] = None   # очередь доступа к GPU
        self._loading = False

    # ------------------------------------------------------------------ режим
    def configure(self, enabled: bool) -> None:
        """Задать режим процесса. Саму модель не грузит — только флаг."""
        self.enabled = bool(enabled)
        logger.info("[STT] Локальная транскрибация: %s", "включена" if self.enabled else "выключена")

    def is_loaded(self) -> bool:
        return self.asr is not None

    # ----------------------------------------------------------------- загрузка
    async def load(self) -> bool:
        """Загрузить модель и прогреть её. True — готова, False — не вышло.

        Ошибка не пробрасывается: вызывающая сторона решает, что делать
        (бот должен подняться и без голосовых, а владельцу уходит сообщение).
        """
        if not self.enabled:
            return False
        if self.asr is not None:
            return True
        if self._loading:
            while self._loading:
                await asyncio.sleep(0.2)
            return self.asr is not None

        self._loading = True
        try:
            loop = asyncio.get_running_loop()
            self.asr = await loop.run_in_executor(None, self._load_sync)
            self.load_error = None
            logger.info("Kairos ASR model ready")
            return True
        except Exception as e:
            self.asr = None
            self.load_error = f"{type(e).__name__}: {e}"
            logger.error("[STT] Не удалось загрузить Kairos: %s", self.load_error, exc_info=True)
            return False
        finally:
            self._loading = False

    def _load_sync(self) -> object:
        """Тяжёлая часть: импорт и прогрев модели (в отдельном потоке)."""
        import numpy as np
        import soundfile as sf
        from kairos_asr import KairosASR

        logger.info("Loading Kairos ASR model (device=%s)", self.device)
        asr = KairosASR(device=self.device)

        # Синхронный прогрев видеокарты при старте.
        dummy_audio = np.zeros(8000, dtype=np.float32)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=True) as tmp:
            sf.write(tmp.name, dummy_audio, 16000)
            _ = asr.transcribe(tmp.name)
        return asr

    def unload(self) -> None:
        """Освободить модель и (если получится) кэш видеопамяти."""
        self.asr = None
        try:
            import torch
            torch.cuda.empty_cache()
        except Exception as e:
            logger.debug("[STT] empty_cache пропущен: %s", e)
        logger.info("[STT] Модель выгружена")

    # -------------------------------------------------------------- транскрибация
    async def _get_lock(self) -> asyncio.Lock:
        """Ленивая инициализация Lock в правильном Event Loop."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    async def transcribe(self, audio_bytes: bytes, file_extension: str = ".ogg") -> Optional[str]:
        """Сырые байты → текст. None, если локальная расшифровка выключена."""
        if not self.enabled or self.asr is None:
            logger.debug("[STT] Расшифровка пропущена: модель не активна")
            return None

        lock = await self._get_lock()
        async with lock:
            start = time.perf_counter()
            loop = asyncio.get_running_loop()
            result_text = await loop.run_in_executor(
                None, self._transcribe_sync, audio_bytes, file_extension
            )
            logger.info(f"[STT] Транскрибация заняла {time.perf_counter() - start:.2f} сек.")
            return result_text

    def _transcribe_sync(self, audio_bytes: bytes, file_extension: str) -> str:
        """Синхронная вырезка (выполняется в отдельном потоке)."""
        with tempfile.NamedTemporaryFile(suffix=file_extension, delete=False) as tmp:
            tmp.write(audio_bytes)
            tmp_path = tmp.name

        try:
            result = self.asr.transcribe(tmp_path)
            return result.full_text if hasattr(result, "full_text") else str(result)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    # ------------------------------------------------------------------------
    # Хелперы для работы с Telegram (Aiogram / Bot API)
    # ------------------------------------------------------------------------

    @staticmethod
    async def download_telegram_file(
        bot,
        file_id: str,
        retries: int = 1,
        delay: float = 1.5,
        timeout: int = 10,
    ) -> Optional[bytes]:
        """
        Скачивает файл через Bot API с коротким таймаутом.

        Раньше здесь было 3 попытки по 60 секунд — три минуты тишины, пока
        владелец ждёт. Теперь по умолчанию одна попытка на 10 секунд:
        не успели — агент возьмёт то же голосовое через юзербота (MTProto).
        Возвращает байты файла или None при неудаче.
        """
        file_info = None

        # 1. Получаем путь к файлу
        for attempt in range(1, retries + 1):
            try:
                file_info = await bot.get_file(file_id, request_timeout=timeout)
                break
            except Exception as e:
                logger.warning(f"[STT] get_file error (попытка {attempt}/{retries}): {e}")
                if attempt == retries:
                    return None
                await asyncio.sleep(delay)

        # 2. Скачиваем байты
        for attempt in range(1, retries + 1):
            try:
                stream = await bot.download_file(file_info.file_path, timeout=timeout)
                return stream.read()
            except Exception as e:
                logger.warning(f"[STT] download_file error (попытка {attempt}/{retries}): {e}")
                if attempt == retries:
                    return None
                await asyncio.sleep(delay)

        return None

    async def transcribe_telegram_voice(
        self,
        bot,
        file_id: str,
        retries: int = 1,
        timeout: int = 10,
    ) -> Optional[str]:
        """
        Высокоуровневый метод «все-в-одном» для хэндлеров Telegram.
        Скачивает голосовое сообщение через Bot API и отдаёт текст.
        Приоритет источника выбирает агент (см. VOICE_SOURCE).

        При выключенной локальной расшифровке аудио даже не скачивается.
        """
        if not self.enabled or self.asr is None:
            return None

        audio_bytes = await self.download_telegram_file(
            bot, file_id, retries=retries, timeout=timeout
        )
        if not audio_bytes:
            return None

        return await self.transcribe(audio_bytes, file_extension=".ogg")
