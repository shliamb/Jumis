# jumis/llm/token_usege.py
"""Учёт расхода токенов LiteLLM.

Пишет компактную строку в общий лог на каждый успешный вызов модели.
Стоимость, привязка к чату и запись в БД — в Roadmap (MEMORY.md).
"""
from litellm.integrations.custom_logger import CustomLogger
from logs.set_logger import logger


class DBTokenLogger(CustomLogger):
    """Callback LiteLLM: расход токенов успешного вызова."""

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        model = kwargs.get("model", "")
        usage = getattr(response_obj, "usage", None)

        if not usage:
            logger.warning("LLM usage unavailable: model=%s", model)
            return

        try:
            usage_dict = usage.model_dump()
        except AttributeError:
            usage_dict = getattr(usage, "__dict__", {})

        # or 0 — на случай, если провайдер прислал None вместо числа
        prompt_tokens = usage_dict.get("prompt_tokens") or 0
        completion_tokens = usage_dict.get("completion_tokens") or 0
        total_tokens = usage_dict.get("total_tokens") or 0

        prompt_details = usage_dict.get("prompt_tokens_details") or {}
        cached_tokens = prompt_details.get("cached_tokens") or 0

        logger.info(
            "LLM usage: model=%s prompt=%d cached=%d completion=%d total=%d",
            model, prompt_tokens, cached_tokens, completion_tokens, total_tokens,
        )
