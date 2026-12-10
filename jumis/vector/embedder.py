#! jumis/vector/embedder.py
import os
import asyncio
import threading
import torch
from sentence_transformers import SentenceTransformer
from typing import List, Union
from logs.set_logger import logger

# Путь к папке models в корне проекта Jumis
BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MODELS_DIR = os.path.join(BASE_DIR, "models_cache", "embeddings")

# Модель по умолчанию (отличный выбор для русского языка)
DEFAULT_MODEL = "intfloat/multilingual-e5-base"


class TextEmbedder:
    """
    Асинхронный класс для генерации векторов (эмбеддингов).
    Вычисления вынесены в отдельный тред, чтобы не блокировать event loop.

    Модель грузится лениво, при первом обращении. Это позволяет на старте
    выбрать устройство: если локальная транскрибация выключена, эмбеддинги
    считаются на CPU (`set_force_cpu(True)`) и видеопамять остаётся свободной.
    """
    def __init__(self, model_name: str = DEFAULT_MODEL):
        self.model_name = model_name
        self.cache_dir = MODELS_DIR
        self.model = None
        self.device = None
        self.force_cpu = False
        self._load_lock = threading.Lock()

    def set_force_cpu(self, flag: bool) -> None:
        """Принудительно CPU (когда GPU нужен только для STT, а STT выключена)."""
        self.force_cpu = bool(flag)
        if self.model is not None and self.force_cpu and self.device == "cuda":
            logger.warning("Embedder уже загружен на GPU — смена устройства применится после перезапуска")

    def _ensure_model(self):
        """Загрузка модели ровно один раз (потокобезопасно, может идти в треде)."""
        if self.model is not None:
            return self.model
        with self._load_lock:
            if self.model is None:
                if self.force_cpu:
                    device = "cpu"
                else:
                    device = "cuda" if torch.cuda.is_available() else "cpu"
                logger.info("Embedder init: model=%s device=%s", self.model_name, device)
                self.model = SentenceTransformer(
                    model_name_or_path=self.model_name,
                    device=device,
                    cache_folder=self.cache_dir
                )
                self.device = device
                logger.info("Embedder ready: model=%s device=%s", self.model_name, device)
        return self.model

    def _encode_sync(self, texts: Union[str, List[str]]) -> List[List[float]]:
        """ Внутренний синхронный метод генерации векторов """
        embeddings = self._ensure_model().encode(
            texts, 
            convert_to_numpy=True, 
            normalize_embeddings=True  # Нормализуем для удобного поиска по косинусу
        )
        return embeddings.tolist()

    async def get_embedding(self, text: str, is_query: bool = False) -> List[float]:
            """
            Получить вектор для одного текста (асинхронно).
            is_query=True — если это поисковый запрос пользователя.
            is_query=False — если это сохраняемый факт/сообщение в базу.
            """
            prefix = "query: " if is_query else "passage: "
            formatted_text = f"{prefix}{text}"
            
            # Передаем список [formatted_text], чтобы модель вернула полноценную матрицу
            embeddings = await asyncio.to_thread(self._encode_sync, [formatted_text])
            return embeddings[0]

    async def get_embeddings_batch(self, texts: List[str], is_query: bool = False) -> List[List[float]]:
        """ Пакетированная асинхронная векторизация списка текстов """
        if not texts:
            return []
            
        prefix = "query: " if is_query else "passage: "
        formatted_texts = [f"{prefix}{t}" for t in texts]
        
        return await asyncio.to_thread(self._encode_sync, formatted_texts)




# Использование

# from vector.embedder import TextEmbedder

# embedder = TextEmbedder()

# # 1. Записать факт в базу (создаем вектор)
# vector_to_save = await embedder.get_embedding("У клиента Alex не работает экран HP", is_query=False)

# # 2. Найти факт по вопросу пользователя
# query_vector = await embedder.get_embedding("Почему не горит дисплей?", is_query=True)










# import time
# import torch
# from sentence_transformers import SentenceTransformer

# # 1. Загружаем модель сразу на твоем GPU (cuda)
# device = "cuda" if torch.cuda.is_available() else "cpu"
# print(f"Используем устройство: {device}")

# # Модель весит ~1.1 GB, скачается автоматически при первом запуске
# model = SentenceTransformer("intfloat/multilingual-e5-base", device=device)

# # 2. База сохраненных сообщений/фактов клиентов
# database_chunks = [
#     "passage: Клиент Alex: не работает подсветка экрана на ноутбуке HP",
#     "passage: Клиент Иван: залил клавиатуру кофе на Lenovo ThinkPad",
#     "passage: Клиент Сергей: нужно восстановить данные с флешки 32 ГБ",
# ]

# # Векторизуем базу
# db_vectors = model.encode(database_chunks, convert_to_tensor=True)

# # 3. Новое входящее сообщение от клиента
# user_query = "query: Перестали гореть диоды на дисплее ноутбука ЭйчПи"

# # Замеряем скорость поиска
# start_time = time.time()

# # Превращаем запрос в вектор
# query_vector = model.encode(user_query, convert_to_tensor=True)

# # Считаем смысловое сходство (Косинусное сходство)
# from sentence_transformers import util
# search_results = util.cos_sim(query_vector, db_vectors)

# # Находим самый похожий индекс
# best_match_idx = torch.argmax(search_results).item()

# execution_time = (time.time() - start_time) * 1000

# print(f"\n⏱ Время поиска на GPU: {execution_time:.2f} мс")
# print(f"🎯 Самый релевантный контекст из базы:\n  -> {database_chunks[best_match_idx]}")