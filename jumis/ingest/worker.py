# jumis/ingest/worker.py
from config import ADMIN_ID
import asyncio
from vector import embedder
from stt_sense import stt
from cleaner.rules import is_searchable
from logs.set_logger import logger





class IngestionWorker:

    def __init__(self, db_messages, db_users, queue_messages: asyncio.Queue, queue_new_mess: asyncio.Queue, telethon_client):
        self.db_messages = db_messages
        self.db_users = db_users
        self.embedder = embedder
        self.queue_messages = queue_messages
        self.queue_new_mess = queue_new_mess
        self.admin_id = ADMIN_ID
        self.telethon_client = telethon_client

        # Множество для хранения ссылок на активные фоновые задачи (защита от GC в Python 3.11+)
        self.background_tasks = set()


    async def run(self):
        """Основной фоновый цикл обработки сообщений из очереди."""
        logger.info("[IngestionWorker] Запущен и ожидает сообщения...")
        try:
            while True:
                # Ждем появление нового элемента в очереди (не забирает CPU)
                message_data = await self.queue_messages.get()

                try:
                    # Запуск сохранения входящие/исходящие
                    await self._process_and_save(message_data)

                except Exception as e:
                    logger.error(f"[IngestionWorker] Ошибка сохранения: {e}", exc_info=True)
                finally:
                    # Обязательно сообщаем очереди, что задача обработана
                    self.queue_messages.task_done()

        except asyncio.CancelledError:
            logger.info("[IngestionWorker] Завершение работы воркера.")



    async def _background_vectorize(self, message_id: int, content: str):
        """Фоновая векторизация сообщения и обновление его записи в БД."""
        try:
            # 1. Получаем вектор
            embedding = await self.embedder.get_embedding(content)
            if not embedding:
                logger.error(f"[BG Embedding] Failed to generate embedding for message_id={message_id}")
                return

            # 2. Обновляем вектор в базе
            success = await self.db_messages.update_embedding(message_id=message_id, embedding=embedding)
            if success:
                logger.info(f"[BG Embedding] Message ID {message_id} successfully vectorized and updated.")
            else:
                logger.error(f"[BG Embedding] Failed to update embedding in DB for message_id={message_id}")

        except Exception as e:
            logger.error(f"[BG Embedding] Critical error vectorizing message_id={message_id}: {e}", exc_info=True)




    async def _process_and_save(self, data: dict):
        """Внутренняя логика разбора и записи в БД."""

        msg_info = data.get("message", {})
        user_info = data.get("user", {})
        
        chat_id = msg_info.get("chat_id", "unknown")
        recipient_id = chat_id
        sender_id = user_info.get("tg_id")
        tg_msg_id = msg_info.get("tg_msg_id")

        if not chat_id or not sender_id:
            logger.warning(f"[Ingest] Пропущено сообщение: отсутствует chat_id ({chat_id}) или tg_id ({sender_id}).")
            return

        msg_type = msg_info.get("msg_type", "text")
        content = msg_info.get("content")
        audio_bytes = msg_info.get("audio_bytes")
        direction = "outbound_owner" if sender_id == self.admin_id else "inbound_peer"
        is_favourites = (sender_id == self.admin_id and chat_id == self.admin_id)

        # Расшифровка голосовых: при выключенной локальной STT аудио даже не
        # скачивается (см. telethoner) — в историю идёт понятная заглушка.
        voice_ready = False
        if msg_type == "voice":
            if not stt.enabled:
                content = "[Голосовое: транскрибация выключена]"
                logger.info("[STT] Голосовое chat_id=%s: транскрибация выключена", chat_id)
            elif audio_bytes:
                try:
                    logger.info(f"[STT] Расшифровка голосового из RAM для chat_id={chat_id}...")
                    transcribed_text = await stt.transcribe(audio_bytes, file_extension=".ogg")
                    content = transcribed_text.strip() if (transcribed_text and transcribed_text.strip()) else "[Голосовое сообщение без речи]"
                    voice_ready = True
                    logger.info("[STT] Transcribed chat_id=%s chars=%d", chat_id, len(content or ""))
                except Exception as e:
                    logger.error(f"[STT] Ошибка расшифровки аудио для chat_id={chat_id}: {e}")
                    content = "[Ошибка расшифровки голосового]"
            else:
                content = "[Голосовое: не удалось получить аудио]"
                logger.warning("[STT] Голосовое chat_id=%s без аудио", chat_id)

        # VOICE + FAVORITES MESSAGES
        if is_favourites:
            if msg_type == "voice":
                if voice_ready:
                    logger.info("[STT] Favorites voice transcribed: chat_id=%s chars=%d", chat_id, len(content or ""))
                    # Отправляем расшифрованный текст обратно в Избранное
                    await self.telethon_client.send_message(message_text=content, telegram_id=chat_id, username=None)
                else:
                    logger.info("[STT] Favorites voice skipped (%s)", content)
            return

        # 1. ADD USER (входящие) Admin нажимает в первые /start
        username = user_info.get("username").lower() if user_info.get("username") else None
        first_name = user_info.get("first_name") or ""
        last_name = user_info.get("last_name") or ""
        full_name = f"{first_name} {last_name}".strip() or "Unnamed"

        if sender_id != self.admin_id:
            new_user_data = {
                "tg_id": sender_id,
                "username": username, # @
                "full_name": full_name,
                "phone": user_info.get("phone"),
                "lang_code": user_info.get("lang_code")
            }
            # Если пользователя нет - сохранит, если есть - ничего
            await self.db_users.add_user(new_user_data)

        # Типы, которые сохраняем в БД и векторизуем
        white_type = ["voice", "text"]

        msg_db_id = None

        # 2. ADD MESSAGE (входящие + исходящие только для реальных сообщений)
        if msg_type in white_type:
            data_message = {
                "chat_id": chat_id,
                "sender_id": sender_id,
                "recipient_id": chat_id,
                "tg_msg_id": tg_msg_id,
                "direction": direction,
                "content": content,
                "msg_type": msg_type,
                "media_file_id": msg_info.get("media_file_id"),
                "media_local_path": msg_info.get("media_local_path"),
                "created_at": msg_info.get("created_at"),
            }

            msg_db_id = await self.db_messages.add_message(data_message)
            if not msg_db_id:
                logger.error(f"[Ingest] Не удалось сохранить сообщение для chat_id={chat_id}")
                return

            # 3. VECTORIZATION
            #    Мусор («ок», «)», «привет», сервисные заглушки) вектора не получает:
            #    поиск по истории не должен тонуть в подтверждениях.
            if msg_db_id and is_searchable(content, msg_type):
                task = asyncio.create_task(self._background_vectorize(message_id=msg_db_id, content=content))
                self.background_tasks.add(task)
                task.add_done_callback(self.background_tasks.discard)


        # 4. ЧЁРНЫЙ СПИСОК: сообщение уже сохранено в историю (и векторизуется),
        #    но в виджет входящих не попадает и агенту не инжектится.
        #    Белый список не фильтрует — он про приоритеты, а не про игнор.
        if direction == "inbound_peer":
            if await self.db_users.is_blocked(sender_id):
                logger.info(
                    "[Ingest] Сообщение от заблокированного tg_id=%s сохранено, но скрыто из виджета",
                    sender_id,
                )
                return

        # 5. ADD QUEUE RESPONSE (входящие + исходящие + избранное)
        task_payload = {
            "chat_id": chat_id,
            "sender_id": sender_id,
            "recipient_id": recipient_id,

            "tg_msg_id": tg_msg_id,
            "msg_db_id": msg_db_id,

            "username": username,
            "content": content,
            "direction": direction,
            "msg_type": msg_type,
            "created_at": msg_info.get("created_at")
        }

        # Формируем читаемый и уникальный ID для логов
        if msg_db_id:
            msg_label = f"db:{msg_db_id}"
        elif tg_msg_id:
            msg_label = f"tg:{tg_msg_id} [{msg_type}]"
        else:
            msg_label = f"chat:{chat_id}"
        
        # В очередь передаем, далее вылавливаем в jumis/jumis_agent/jumis_agent.py
        await self.queue_new_mess.put(task_payload)
        logger.info(f"[IngestWorker] Сообщение [{msg_label}] (chat_id={chat_id}, type={msg_type}) передано в queue_new_mess")





