"""Имитация набора текста в личных чатах (MTProto messages.setTyping).

Собеседник видит «печатает…», которое периодически пропадает и появляется
снова, а затем приходит само сообщение. Текст не меняется: это только
индикатор, который шлёт Telethon от имени владельца.

Модуль ничего не знает про LLM и агента — это чистая задержка перед
отправкой, поэтому встраивается в единственную точку исходящих сообщений
(Telethon.send_message).
"""
import asyncio
import random

from logs.set_logger import logger

# Потолок «печати», чтобы ответ не висел минутами: длинные тексты всё равно
# появляются быстрее, чем их печатают, но без мгновенной стены текста.
MAX_TOTAL_SEC = 45.0
MIN_TOTAL_SEC = 2.5

SPEED_RANGE = (4.0, 7.0)        # символов в секунду
THINK_RANGE = (0.5, 2.5)        # «сформулировал мысль» поверх скорости
START_DELAY_RANGE = (1.0, 4.0)  # от входящего до первого «печатает»
PAUSE_RANGE = (1.5, 4.0)        # сколько индикатор молчит между сериями
MIN_BURST_SEC = 1.2             # минимальная осмысленная серия набора


def build_timing(text: str) -> tuple[float, list[tuple[float, float]]]:
    """Строит случайный «человеческий» тайминг.

    Возвращает паузу перед первой серией и список пар
    (сколько печатать, сколько молчать после этой серии). Сумма пар не
    превышает MAX_TOTAL_SEC (плюс стартовая пауза).
    """
    chars = len(text or "")
    speed = random.uniform(*SPEED_RANGE)
    need = chars / speed + random.uniform(*THINK_RANGE)
    total = min(max(need, MIN_TOTAL_SEC), MAX_TOTAL_SEC)

    if total < 7:
        bursts = 1
    elif total < 18:
        bursts = 2
    else:
        bursts = random.choice((2, 3))

    pauses = [random.uniform(*PAUSE_RANGE) for _ in range(bursts - 1)]
    typing_total = total - sum(pauses)

    # Если на все серии остаётся меньше MIN_BURST_SEC, лучше меньше серий,
    # чем дёргающийся на полсекунды индикатор.
    while bursts > 1 and typing_total < MIN_BURST_SEC * bursts:
        bursts -= 1
        pauses = pauses[: bursts - 1]
        typing_total = total - sum(pauses)

    weights = [random.uniform(0.7, 1.3) for _ in range(bursts)]
    weight_sum = sum(weights)
    parts = [typing_total * weight / weight_sum for weight in weights]

    plan: list[tuple[float, float]] = []
    for index, part in enumerate(parts):
        pause = pauses[index] if index < len(pauses) else 0.0
        plan.append((max(part, 0.5), pause))

    return random.uniform(*START_DELAY_RANGE), plan


async def simulate_typing(client, peer, text: str) -> None:
    """Показывает «печатает…» сериями; возвращается перед отправкой.

    ``client.action(peer, "typing")`` сам обновляет индикатор раз в 4 секунды
    и на выходе из контекста шлёт отмену — именно она даёт видимую паузу
    «перестал печатать».
    """
    start_delay, plan = build_timing(text)
    planned = sum(typing for typing, _ in plan) + sum(pause for _, pause in plan)
    logger.info(
        "[Typing] peer=%s chars=%d plan=%.1fs in %d burst(s), start=%.1fs",
        getattr(peer, "id", peer),
        len(text or ""),
        planned,
        len(plan),
        start_delay,
    )

    if start_delay > 0:
        await asyncio.sleep(start_delay)

    for typing_sec, pause_sec in plan:
        async with client.action(peer, "typing"):
            await asyncio.sleep(typing_sec)
        if pause_sec > 0:
            await asyncio.sleep(pause_sec)
