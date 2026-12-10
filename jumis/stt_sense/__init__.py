#! worker/stt_sense/__init__.py
from config import STT_ENABLED
from stt_sense.stt_asr import FastTranscriber

# Модель грузится не здесь, а на старте бота (run_bot) после чтения настройки
# из БД: при выключенной транскрибации Kairos не инициализируется вовсе.
stt = FastTranscriber()
stt.enabled = STT_ENABLED

__all__ = ['stt']
