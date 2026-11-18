#! jumis/llm/llm_router.py
import os
import copy
import asyncio
import json
import inspect
import litellm
from litellm import acompletion
from litellm.exceptions import Timeout
from dotenv import load_dotenv
from typing import AsyncIterator, Dict, Any, List

from llm.agents import AGENTS
from llm.functions import FUNCTIONS
from config import HISTORY_LIMIT
from llm.token_usege import DBTokenLogger
from config import LLM_TIMEOUT, LLM_TEMPERATURE, DEFAULT_FALLBACK_MODEL, ADMIN_ID

from logs.set_logger import logger



# Инициализируем глобальные настройки LiteLLM один раз при импорте модуля
litellm.cache = litellm.Cache(type="local")  # Включаем локальный в памяти (In-Memory) кэш
litellm.callbacks = [DBTokenLogger()]       # Регистрируем класс-логгер токенов в глобальный список







class LLMWorker:
    ''' Экземпляр работы с LLM через litellm '''

    # Маппинг: Ключ в .env -> Родной `litellm_provider` из метаданных LiteLLM
    ENV_PROVIDER_MAP = {
        "OPENAI_API_KEY": "openai",
        "ANTHROPIC_API_KEY": "anthropic",
        "DEEPSEEK_API_KEY": "deepseek",
        "GEMINI_API_KEY": "gemini",
        "XAI_API_KEY": "xai",
    }

    # Исключаем только прокси-шлюзы, если их модели пролезают под видом родных
    BLOCKED_PREFIXES = (
        "openrouter/", "vercel_ai_gateway/", "deepinfra/", "cloudflare/",
        "databricks/", "groq/", "bedrock/", "vertex_ai/", "azure/", "together_ai/"
    )


    def __init__(
            self, 
            db_memory, 
            db_users, 
            db_messages, 
            db_tasks, 
            scheduler, 
            mytelethon, 
            queue_new_mess
        ):

        load_dotenv('.env.llm')
        
        # Проверяем наличие ключей в окружении (не вызовет KeyError, если какого-то ключа пока нет)
        self._check_env_keys()

        # LiteLLM MODELS
        self.active_providers: set[str] = self._get_active_providers()
        self.available_models: list[str] = []
        self.model_prices: dict[str, dict] = {}

        self.current_model = None
        self.model_default = None
        self.model_cheap = None
        self.model_smart = None

        # Инициализируем данные при старте
        self.refresh_catalog()
        
        # AGENT 
        self.jumis_agent = None
        self.old_dialog: List[Dict[str, Any]] = []
        self.dialog: List[Dict[str, Any]] = []
        self.history_limit = HISTORY_LIMIT
        self.agents = AGENTS
        self.functions = FUNCTIONS
        self.llm_timeout = LLM_TIMEOUT
        self.llm_temperature = LLM_TEMPERATURE

        # SERVICE DB
        self.db_memory = db_memory
        self.db_users = db_users
        self.db_messages = db_messages
        self.db_tasks=db_tasks
        self.scheduler=scheduler

        # TELETHON & QUEUE
        self.mytelethon = mytelethon
        self.queue_new_mess = queue_new_mess

        # Модуль чистки истории (устанавливается в run_bot после создания)
        self.cleaner = None

        # Модуль бэкапа БД (устанавливается в run_bot после создания)
        self.backups = None

        # Модуль мировых новостей (устанавливается в run_bot после создания)
        self.rss = None

        # Модуль памяти: блоки промпта и подхват (устанавливается в run_bot)
        self.memory = None

        self.admin_id = ADMIN_ID


    def _get_active_providers(self) -> set[str]:
        """Определяет активные провайдеры по наличию API-ключей в .env"""
        active = set()
        for env_key, provider_name in self.ENV_PROVIDER_MAP.items():
            key_val = os.getenv(env_key)
            if key_val and key_val.strip():
                active.add(provider_name)
        return active


    def _check_env_keys(self):
        """ Безопасная проверка загрузки API-ключей из .env """
        # Подгружаем переменные окружения
        required_keys = ["DEEPSEEK_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "XAI_API_KEY"]
        missing = [key for key in required_keys if not os.getenv(key)]
        if missing:
            logger.warning("Missing API keys in .env.llm: %s", ", ".join(missing))


    def refresh_catalog(self) -> None:
        """
        Сканирует реестр LiteLLM и формирует список доступных чат-моделей 
        и словарь их цен на основе активных API-ключей.
        """
        self.active_providers = self._get_active_providers()
        
        if not self.active_providers:
            self.available_models = []
            self.model_prices = {}
            return

        clean_models = set()
        prices = {}

        # Работаем напрямую со структурированной базой моделей LiteLLM
        for model_name, meta in litellm.model_cost.items():
            model_lower = model_name.lower()

            # 1. Отбрасываем сторонние прокси-шлюзы
            if any(model_lower.startswith(bp) for bp in self.BLOCKED_PREFIXES):
                continue

            # 2. Оставляем ТОЛЬКО текстовые/чат модели (автоматически убирает tts, whisper, embed, sora)
            mode = meta.get("mode")
            if mode != "chat":
                continue

            # 3. Проверяем, принадлежит ли модель одному из наших активных провайдеров
            provider = meta.get("litellm_provider")
            if provider not in self.active_providers:
                continue

            # 4. Фильтруем редкий мусор или алиасы со специальными символами
            if ":" in model_name or "anthropic." in model_lower:
                continue

            # Сохраняем модель
            clean_models.add(model_name)

            # Сохраняем ценовую информацию
            prices[model_name] = {
                "input_cost_per_token": meta.get("input_cost_per_token", 0.0),
                "output_cost_per_token": meta.get("output_cost_per_token", 0.0),
                "max_tokens": meta.get("max_tokens"),
                "max_input_tokens": meta.get("max_input_tokens"),
                "max_output_tokens": meta.get("max_output_tokens"),
                "provider": provider,
            }

        self.available_models = sorted(list(clean_models))
        self.model_prices = prices


    def get_model_cost_info(self, model_name: str) -> dict:
        """Получение цены конкретной модели"""
        return self.model_prices.get(model_name, {
            "input_cost_per_token": 0.0,
            "output_cost_per_token": 0.0,
            "provider": "unknown"
        })


    async def refresh_llm_models(self) -> bool:
        """Достает из профиля админа выбранные модели и обновляет их в воркере."""
        if not self.db_users:
            logger.error("DB Users service is not initialized in LLMWorker.")
            return False

        admin_data = await self.db_users.search_users(tg_id=self.admin_id)

        # Если поиск возвращает список результатов — берем первого
        if isinstance(admin_data, list):
            admin_data = admin_data[0] if admin_data else None

        if not admin_data:
            logger.warning(f"Admin profile (tg_id={self.admin_id}) not found in DB. Press - /start")
            self.model_default = DEFAULT_FALLBACK_MODEL
            self.current_model = self.model_default
            return False

        # Извлекаем модели с фоллбэками
        self.model_default = admin_data.get("model_default") or DEFAULT_FALLBACK_MODEL
        self.model_cheap = admin_data.get("model_cheap")
        self.model_smart = admin_data.get("model_smart")

        self.current_model = self.model_default

        logger.info(
            f"LLM models refreshed from DB for admin {self.admin_id}: "
            f"default='{self.model_default}', cheap='{self.model_cheap}', smart='{self.model_smart}'"
        )
        return True



    def change_model(self, name_model: str = "default") -> bool:
        """Динамическое переключение текущей активной модели (default, cheap, smart)."""
        level = (name_model or "default").strip().lower()
        old_model = getattr(self, "current_model", None)

        if level == "default" and self.model_default:
            self.current_model = self.model_default
            logger.info(f"⚡ [LLM] Модель переключена: {old_model} ➡️ {self.current_model} (DEFAULT)")
            return True

        elif level == "cheap" and self.model_cheap:
            self.current_model = self.model_cheap
            logger.info(f"💡 [LLM] Модель переключена: {old_model} ➡️ {self.current_model} (CHEAP)")
            return True

        elif level == "smart" and self.model_smart:
            self.current_model = self.model_smart
            logger.info(f"🧠 [LLM] Модель переключена: {old_model} ➡️ {self.current_model} (SMART)")
            return True

        # Доп-вариант: если передали прямое имя модели (например, "anthropic/claude-3-5-sonnet")
        elif "/" in name_model:
            requested = name_model.strip()
            # Каталог мог не собраться (нет ключей) — тогда не мешаем.
            if self.available_models and requested not in self.available_models:
                logger.warning(
                    "⚠️ [LLM] Модель '%s' отсутствует в каталоге доступных — переключаю как есть.",
                    requested,
                )
            self.current_model = requested
            logger.info(f"🎯 [LLM] Модель кастомно переключена: {old_model} ➡️ {self.current_model}")
            return True

        else:
            logger.error(
                f"❌ [LLM] Не удалось переключить модель на '{name_model}'. "
                f"Запрошенный уровень не настроен или передан неверный алиас."
            )
            return False
        


    @staticmethod
    async def _error_net(text_err: str):
        """Заглушка для ошибок сети. Возвращает объект в формате ответа API, 
        чтобы основной код не сломался. Внутри будет текст ошибки вместо ответа модели."""
        from types import SimpleNamespace
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=text_err
                    )
                )
            ]
        )


    @staticmethod
    def _make_stream_chunk(text_err: str):
        """Формирует имитацию чанка стрима для вывода ошибки в UI."""
        from types import SimpleNamespace
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=text_err)
                )
            ]
        )


    def set_jumis_agent(self, jumis_agent):
        self.jumis_agent = jumis_agent


    async def get_tools_for_agent(self, function_names: list) -> list:
        """Формирует tools из self.functions с динамической подстановкой категорий"""
        tools = []

        # 1. Достаем категории ФАКТОВ из db_memory
        fact_category_names = (
            [c["name"] for c in self.db_memory.fact_categories] 
            if self.db_memory.fact_categories 
            else ["fact"]
        )

        # 2. Достаем категории users_categories
        users_category_names = (
            [c["name"] for c in self.db_users.users_categories] 
            if hasattr(self.db_users, 'users_categories') and self.db_users.users_categories 
            else ["not_defined"]
        )

        for func_name in function_names:
            if func_name in self.functions:
                func_info = self.functions[func_name]
                
                description = (
                    func_info.get("description", "") 
                    if isinstance(func_info, dict) 
                    else getattr(func_info, "__doc__", "")
                )
                
                raw_schema = func_info.get("schema", {}) if isinstance(func_info, dict) else {}
                schema = copy.deepcopy(raw_schema)
                properties = schema.get("properties", {})

                # --- Подстановка категорий ФАКТОВ ---
                if "facts_category" in properties:
                    properties["facts_category"]["enum"] = fact_category_names

                # --- Подстановка категорий ПОЛЬЗОВАТЕЛЕЙ ---
                if "user_category" in properties:
                    properties["user_category"]["enum"] = users_category_names

                # search_users фильтрует по полке пользователей тем же именем,
                # что и update_user, — подставляем тот же enum.
                if func_name == "search_users" and "category" in properties:
                    properties["category"]["enum"] = users_category_names

                tools.append({
                    "type": "function",
                    "function": {
                        "name": func_name,
                        "description": description,
                        "parameters": schema
                    }
                })

        return tools


    async def get_tools(self, agent: str = "jumis_agent") -> tuple:
            """ Получает системный промпт и tools для указанного агента """
            try:
                system = self.agents[agent]["system"]
                function_names = self.agents[agent].get("tools", [])
                tools = await self.get_tools_for_agent(function_names)

                # Память добавляется только главному агенту: правила, стили,
                # паспорт и карта архива собираются из БД на каждый запрос,
                # поэтому правка факта видна уже в следующем ответе.
                if agent == "jumis_agent" and self.memory:
                    try:
                        blocks = await self.memory.prompt_blocks()
                    except Exception as e:
                        blocks = ""
                        logger.error("Memory blocks failed: %s", e, exc_info=True)
                    if blocks:
                        system = f"{system.rstrip()}\n\n{blocks}"

                return system, tools
            
            except KeyError as e:
                raise KeyError(f"Агент '{agent}' не найден. Доступные агенты: {list(self.agents.keys())}") from e
                    
                    # Позже доделаем память для каждого диалога с пользователем своя + векторизируем..
                    # # Намертво изолируем воспоминания только для главного агента
                    # if agent == "jumis_agent":
                    #     memories = await self.load_memories()
                    #     if memories:
                    #         system = f"{system.rstrip()}\n\n**Важные воспоминания агента:**\n{memories}"
                            

    async def call_function(self, func_name: str, arguments: dict):
            """ Вызывает зарегистрированную функцию с переданными аргументами.
                Автоматически передаёт  db_memory, если функция их ожидает.
                Поддерживает два формата регистрации:
                - прямая функция (callable)
                - словарь с ключом 'function' (для сложных случаев с описанием)
            """
            entry = self.functions.get(func_name)
            if entry is None:
                logger.error("Tool '%s' is not registered in FUNCTIONS", func_name)
                return {"error": f"Function '{func_name}' not found"}

            # Определяем вызываемый объект
            if callable(entry):
                func = entry
            elif isinstance(entry, dict) and 'function' in entry:
                func = entry['function']
            else:
                logger.error("Invalid registration for tool '%s': %s", func_name, type(entry))
                return {"error": f"Invalid registration for function '{func_name}': {type(entry)}"}

            try:
                sig = inspect.signature(func)
                call_kwargs = dict(arguments)  # копируем аргументы

                # Автоматическая подстановка всех сервисов
                if 'db_memory' in sig.parameters: call_kwargs['db_memory'] = self.db_memory
                if 'db_users' in sig.parameters: call_kwargs['db_users'] = self.db_users
                if 'db_messages' in sig.parameters: call_kwargs['db_messages'] = self.db_messages
                if 'mytelethon' in sig.parameters: call_kwargs['mytelethon'] = self.mytelethon
                if 'jumis_agent' in sig.parameters: call_kwargs['jumis_agent'] = self.jumis_agent
                if 'queue_new_mess' in sig.parameters: call_kwargs['queue_new_mess'] = self.queue_new_mess
                if 'db_tasks' in sig.parameters: call_kwargs['db_tasks'] = self.db_tasks
                if 'scheduler' in sig.parameters: call_kwargs['scheduler'] = self.scheduler
                if 'llm' in sig.parameters: call_kwargs['llm'] = self
                if 'cleaner' in sig.parameters: call_kwargs['cleaner'] = self.cleaner
                if 'backups' in sig.parameters: call_kwargs['backups'] = self.backups
                if 'rss' in sig.parameters: call_kwargs['rss'] = self.rss
                if 'memory' in sig.parameters: call_kwargs['memory'] = self.memory


                # Вызов в зависимости от типа функции (async/sync)
                if inspect.iscoroutinefunction(func):
                    return await func(**call_kwargs)
                else:
                    return func(**call_kwargs)

            except Exception as e:
                logger.error("Tool '%s' failed: %s", func_name, e, exc_info=True)
                return {"error": f"Function '{func_name}' failed: {str(e)}"}


    async def get_agent_info(self, agent: str) -> dict:
        """Полная информация об агенте (опционально)"""
        agent_config = self.agents[agent].copy()  # Копируем, чтобы не менять оригинал
        agent_config["tools_for_api"] = await self.get_tools_for_agent(agent_config.get("tools", []))
        return agent_config




    @staticmethod
    async def json_validation(dialog: list) -> bool:
        """
        Проверяет целостность и валидность структуры диалога.
        Возвращает True, если диалог чист, или False, если найден битый JSON/структура.
        """
        if not isinstance(dialog, list):
            logger.error("❌ [Validation] Диалог не является списком (list).")
            return False

        try:
            # 1. Проверяем общую сериализуемость структуры в JSON
            json.dumps(dialog, ensure_ascii=False, default=str)

            # 2. Поэлементная проверка сообщений
            for idx, msg in enumerate(dialog):
                if not isinstance(msg, dict):
                    logger.error(f"❌ [Validation] Элемент #{idx} не является словарем.")
                    return False

                role = msg.get("role")
                if not role or not isinstance(role, str):
                    logger.error(f"❌ [Validation] В сообщении #{idx} отсутствует валидное поле 'role'.")
                    return False

                # 3. Глубокая проверка tool_calls (главное место обрывов)
                if role == "assistant" and "tool_calls" in msg:
                    tool_calls = msg.get("tool_calls")
                    
                    if tool_calls is not None:
                        if not isinstance(tool_calls, list):
                            logger.error(f"❌ [Validation] 'tool_calls' в msg #{idx} не является списком.")
                            return False

                        for tc_idx, tc in enumerate(tool_calls):
                            if not isinstance(tc, dict):
                                logger.error(f"❌ [Validation] Tool call #{tc_idx} в msg #{idx} — не dict.")
                                return False

                            func = tc.get("function", {})
                            args = func.get("arguments") if isinstance(func, dict) else None

                            # Парсим строку аргументов инструмента
                            if isinstance(args, str):
                                try:
                                    json.loads(args)
                                except json.JSONDecodeError as err:
                                    logger.error(
                                        f"❌ [Validation] Битый JSON аргументов в msg #{idx} (tool #{tc_idx}): {err}\n"
                                        f"Строка: {args}"
                                    )
                                    return False

                        # 4. Пары tool_calls -> tool. API отвечает 400, если после
                        # assistant с tool_calls нет tool-ответов с теми же id
                        # (так ломался диалог 9 ноября). Проверяем до запроса.
                        call_ids = [
                            tc.get("id") for tc in tool_calls
                            if isinstance(tc, dict) and tc.get("id")
                        ]
                        if call_ids:
                            answered = set()
                            nxt = idx + 1
                            while (
                                nxt < len(dialog)
                                and isinstance(dialog[nxt], dict)
                                and dialog[nxt].get("role") == "tool"
                            ):
                                answered.add(dialog[nxt].get("tool_call_id"))
                                nxt += 1

                            missing = [cid for cid in call_ids if cid not in answered]
                            if missing:
                                logger.error(
                                    f"❌ [Validation] В msg #{idx} нет tool-ответов для id: {missing}"
                                )
                                return False

            return True

        except Exception as e:
            logger.error(f"❌ [Validation] Критическая ошибка проверки диалога: {e}")
            return False



    async def _call_request(
            self,
            system: str,
            question: str = None,
            stream: bool = True,
            tools: list = None,
            dialog: list = None,
            timeout: float = None
        ):
        """Чистый вызов LLM через LiteLLM с безопасным откатом и поддержкой стрима.

        timeout — необязательный персональный лимит на этот вызов (по умолчанию
        общий LLM_TIMEOUT). Нужен длинным задачам: сводка новостей генерируется
        в разы дольше обычного ответа, а 30 секунд её обрывают.
        """

        # 1. ВАЛИДАЦИЯ И ОТКАТ НА ВХОДЕ
        is_subagent = dialog is not None
        target_dialog = dialog if is_subagent else self.dialog

        if target_dialog is not None:
            is_valid = await self.json_validation(target_dialog)
            
            # Если JSON битый — разделяем реакцию
            if not is_valid:
                if not is_subagent:
                    logger.warning("⚠️ [LLM] Обнаружен битый JSON диалога! Откатываемся к old_dialog.")
                    self.dialog = copy.deepcopy(self.old_dialog) if self.old_dialog else []
                    target_dialog = self.dialog
                else:
                    logger.warning("⚠️ [LLM] Обнаружен битый JSON диалога для Субагента! Сбрасываем контекст.")
                    target_dialog = []

        # System идёт первым, история — после него: правила и стили должны
        # читаться до диалога, а не после тридцати сообщений переписки.
        temp_messages = [{"role": "system", "content": system}]
        if target_dialog:
            temp_messages.extend(copy.deepcopy(target_dialog))

        if question:
            temp_messages.append({"role": "user", "content": question})

        # Сохраняем слепок перед запросом ТОЛЬКО для главного агента
        backup_dialog = copy.deepcopy(self.dialog) if not is_subagent else None

        # Метаданные запроса без содержимого диалога (приватность)
        logger.info(
            "LLM request: model=%s messages=%d tools=%d temperature=%s",
            self.current_model, len(temp_messages), len(tools or []), self.llm_temperature,
        )

        request_timeout = timeout or self.llm_timeout

        # Единая температура для всех вызовов. None — параметр не передаётся.
        request_kwargs = {}
        if self.llm_temperature is not None:
            request_kwargs["temperature"] = self.llm_temperature

        # 2. ЕСЛИ ВКЛЮЧЕН СТРИМИНГ
        if stream:
            async def stream_wrapper():
                try:
                    response = await acompletion(
                        model=self.current_model,
                        messages=temp_messages,
                        tools=tools,
                        stream=True,
                        timeout=request_timeout,
                        **request_kwargs,
                    )

                    async for chunk in response:
                        yield chunk

                    # Если поток дошел до конца — фиксируем успешное состояние Юмис
                    if not is_subagent:
                        self.old_dialog = copy.deepcopy(self.dialog)

                except (Timeout, asyncio.TimeoutError):
                    logger.error("⏳ [LiteLLM] Таймаут ответа модели (%.0f сек). Запрос сброшен.", request_timeout)
                    if not is_subagent and backup_dialog is not None:
                        self.dialog = copy.deepcopy(backup_dialog)
                    yield self._make_stream_chunk("\n\n⏳ *[Ошибка: Таймаут ответа сети. Попробуйте еще раз.]*")

                except (json.JSONDecodeError, ValueError) as e:
                    logger.error(f"⚠️ [LiteLLM] Ошибка структуры JSON: {e}")
                    if not is_subagent and backup_dialog is not None:
                        self.dialog = copy.deepcopy(backup_dialog)
                    yield self._make_stream_chunk("\n\n⚠️ *[Ошибка структуры данных. Запрос отменен, попробуйте еще раз.]*")

                except Exception as e:
                    logger.error(f"💥 [LiteLLM] Ошибка API/Стриминга: {e}")
                    if not is_subagent and backup_dialog is not None:
                        self.dialog = copy.deepcopy(backup_dialog)
                    yield self._make_stream_chunk(f"\n\n💥 *[Ошибка связи с моделью: {e}]*")

            return stream_wrapper()

        # 3. ЕСЛИ ОБЫЧНЫЙ ВЫЗОВ (без стриминга)
        try:
            response = await acompletion(
                model=self.current_model,
                messages=temp_messages,
                tools=tools,
                stream=False,
                timeout=request_timeout,
                **request_kwargs,
            )
            if not is_subagent:
                self.old_dialog = copy.deepcopy(self.dialog)
            return response

        except Exception as e:
            logger.error(f"💥 [LiteLLM] Ошибка синхронного запроса: {e}")
            if not is_subagent and backup_dialog is not None:
                self.dialog = copy.deepcopy(backup_dialog)
            return await self._error_net(f"Ошибка сети: {e}")



    async def add_tool_response(self, tool_call_id: str, content: str) -> None:
        """ Добавить ответ функции в историю диалога """
        self.dialog.append({
            "role": "tool",
            "tool_call_id": tool_call_id,
            "content": content
        })
        # БЕЗ обрезки здесь — trim вызывается явно после добавления всего блока


    async def add_assistant_message(self, content: str = "", tool_calls: list = None):
        """ Добавляет сообщение ассистента в диалог. tool_calls — список в формате API """
        msg = {"role": "assistant"}
        if content:
            msg["content"] = content
        if tool_calls:
            msg["tool_calls"] = tool_calls
        self.dialog.append(msg)
        
        # Обрезаем только если это assistant БЕЗ tool_calls (финальный ответ)
        if not tool_calls:
            self._safe_trim()



    async def add_user_message(self, content: str):
        """ Добавление в диалог только сообщения/вопроса пользователя """
        self.dialog.append({"role": "user", "content": content})

    async def _add_dialog(self, question: str = None, answer: str = None):
        """ Добавляет пару вопрос-ответ в общую историю диалога """
        if question:
            await self.add_user_message(question)
        if answer:
            await self.add_assistant_message(content=answer)



    def _safe_trim(self):
        """Обрезает диалог до history_limit, гарантируя начало с сообщения 'user'."""
        if len(self.dialog) <= self.history_limit:
            return

        # Рассчитываем сдвиг
        cut = len(self.dialog) - self.history_limit

        # Ищем ближайший 'user' справа, чтобы не разорвать tool_calls 
        # и гарантировать правильный порядок сообщений для API
        while cut < len(self.dialog):
            if self.dialog[cut].get("role") == "user":
                break
            cut += 1

        # Если 'user' не найден (крайний случай), режем по расчёту
        if cut >= len(self.dialog):
            cut = len(self.dialog) - self.history_limit

        logger.debug("Dialog trimmed: removed %d messages", cut)
        self.dialog = self.dialog[cut:]




    async def _clear_dialog(self) -> None:
        """ Очистка диалога """
        self.dialog = []



    async def simple_call(
            self,
            system: str,
            dialog: list = None,
            question: str = None,
            timeout: float = None
        ) -> dict:
        """
        Простой запрос к LLM без вызова функций.
        Возвращает словарь с текстом и usage.
        Диалог свой личный!
        """
        if not system:
            raise ValueError("System content is required")

        response = await self._call_request(
            system=system,
            question=question,
            dialog=dialog,
            stream=False,
            timeout=timeout,
        )

        message = response.choices[0].message
        result = {
            'type': 'text',
            'content': message.content or '',
        }

        return result



    async def refine_stream(
            self,
            system: str,
            question: str = None,
        ) -> AsyncIterator[dict]:
        """ Простой стрим ответ от LLM без вызова функций + сохранение диалога"""

        if not system:
            logger.error("System content is required")
            return

        collected_content = ""

        stream = await self._call_request(
            system=system,
            question=question,
            stream=True
        )
        
        async for chunk in stream:
            delta = chunk.choices[0].delta
            
            if delta.content:
                collected_content += delta.content
                yield {'type': 'text', 'content': delta.content}

        ########### Сохранение диалога #############
        await self._add_dialog(question=question, answer=collected_content)




    async def refine_stream_tools(
            self,
            system: str,
            question: str = None,
            tools: list = None,
        ) -> AsyncIterator[dict]:
        """ Запрос к LLM с вызовом функций и выводом стрима БЕЗ СОХРАНЕНИЯ ДИАЛОГА (вручную для контроля) """

        collected_content = ""
        tool_calls_buffer = {}  # Сборщик вызовов по index чанка

        try:
            stream = await self._call_request(
                system=system,
                question=question,
                tools=tools,
                stream=True
            )
            if not hasattr(stream, '__aiter__'):
                yield {'type': 'error', 'content': f"Ошибка API: неожиданный ответ {type(stream)}"}
                return
        except Exception as e:
            yield {'type': 'error', 'content': f"Ошибка API: {e}"}
            return

        async for chunk in stream:
            delta = chunk.choices[0].delta
            
            # 1. Текстовый ответ stream
            if delta.content:
                collected_content += delta.content
                yield {'type': 'text', 'content': delta.content}

            # 2. Функции - надежное накопление по index чанка
            #if delta.tool_calls:
            if getattr(delta, "tool_calls", None):
                for tool_call in delta.tool_calls:
                    idx = tool_call.index
                    if idx not in tool_calls_buffer:
                        tool_calls_buffer[idx] = {
                            "id": tool_call.id or "",
                            "name": "",
                            "arguments": ""
                        }
                    
                    if tool_call.id:
                        tool_calls_buffer[idx]["id"] = tool_call.id
                    if tool_call.function:
                        if tool_call.function.name:
                            tool_calls_buffer[idx]["name"] += tool_call.function.name
                        if tool_call.function.arguments:
                            tool_calls_buffer[idx]["arguments"] += tool_call.function.arguments

        # 3. Отдаем накопленные вызовы функций разом после завершения стрима
        if tool_calls_buffer:
            # Преобразуем буфер в обычный словарь для отправки наружу
            formatted_tools = {
                tc["id"]: {"name": tc["name"], "arguments": tc["arguments"], "id": tc["id"]}
                for tc in tool_calls_buffer.values()
            }
            yield {'type': 'tool', 'data': formatted_tools}




    async def call_with_tools(
            self,
            system: str,
            dialog: list = None,
            question: str = None,
            tools: list = None,
        ) -> dict:
        """Простой запрос к LLM с поддержкой Tool Calls (без стрима)"""

        if not system:
            raise ValueError("System content is required")

        try:
            response = await self._call_request(
                system=system,
                question=question,
                dialog=dialog,
                tools=tools,
                stream=False
            )
        except Exception as e:
            return {'type': 'error', 'content': f"API request failed: {e}"}

        # Если _call_request сам обработал ошибку и вернул dict/ошибку вместо объекта response
        if isinstance(response, dict) and response.get('type') == 'error':
            return response

        if not hasattr(response, 'choices') or not response.choices:
            return {'type': 'error', 'content': f"Empty or invalid response from API: {response}"}

        message = response.choices[0].message
        
        result = {
            'type': 'text',
            'content': message.content or '',
            'raw_message': message  # Сохраняем оригинальный объект для истории диалога
        }

        # Вызовы инструментов
        tool_calls = getattr(message, 'tool_calls', None)
        if tool_calls:
            result['type'] = 'tool_calls'
            result['tool_calls'] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments  # JSON-строка
                    }
                }
                for tc in tool_calls
            ]

        return result

