from typing import Optional
import asyncio
import json
import time
from datetime import datetime

from loguru import logger
from yandex_bot_client import (
    Bot,
    CallbackQuery,
    Keyboard,
    Message,
    State,
    clear_state,
    set_state,
)

from .categories import Catalog, Category
from .pf_client import PlanfixClient
from .settings import Settings
from .store import Store
from .tm_client import TelemostClient

WELCOME = (
    "Здравствуйте! Это бот техподдержки ГК «Инфарс».\n"
    "Выберите категорию обращения:"
)

ASK_TEXT = "Опишите вашу проблему или запрос одним сообщением — по нему будет создана задача."

ANALYSTS_CHAT_NAME = "Аналитики"
PF_UNAVAILABLE_TIMEOUT = 300  # сколько секунд повторяем создание задачи, прежде чем слать алерт
FALLBACK_RETRY_INTERVAL = 60  # пауза между повторными попытками


async def resolve_analysts_chat(tm: TelemostClient, settings: Settings) -> Optional[str]:
    """chat_id чата аналитиков: из env или поиск по имени среди чатов бота."""
    if settings.analysts_chat_id:
        return settings.analysts_chat_id
    chats = await tm.list_chats() or []
    for c in chats:
        name = str(c.get("name") or c.get("title") or "").strip()
        cid = c.get("chat_id") or c.get("id")
        if name == ANALYSTS_CHAT_NAME and cid:
            logger.info("Чат «{}» найден: {}", ANALYSTS_CHAT_NAME, cid)
            return str(cid)
    logger.error("Чат «{}» не найден среди чатов бота", ANALYSTS_CHAT_NAME)
    return None


async def run_pf_fallback(
    *,
    bot: Bot,
    tm: TelemostClient,
    settings: Settings,
    catalog: Catalog,
    login: str,
    cat_key: str,
    item_key: int,
    display_name: str,
    text: str,
    create_task,
    finalize,
    timeout: float = PF_UNAVAILABLE_TIMEOUT,
    interval: float = FALLBACK_RETRY_INTERVAL,
) -> None:
    """Фоновые повторы создания задачи; по таймауту — алерт в чат аналитиков.

    create_task() -> Optional[int], finalize(task_id) -> str (текст подтверждения).
    """
    cat = catalog.categories.get(cat_key)
    item = catalog.find_item(cat_key, item_key)
    if cat is None or item is None:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(interval)
        task_id = await create_task()
        if task_id is not None:
            logger.info("Задача для {} создана повторной попыткой: {}", login, task_id)
            try:
                confirm = await finalize(task_id)
                await bot.send_message(login, confirm, SESSION_KEYBOARD)
            except Exception as e:  # noqa: BLE001
                logger.exception("Финализация повторно созданной задачи {} для {}: {}", task_id, login, e)
            return
    chat_id = await resolve_analysts_chat(tm, settings)
    if chat_id is None:
        return
    when = datetime.now().strftime("%d.%m.%Y %H:%M")
    await tm.send(
        "🚨 Planfix недоступен — заявка в поддержку сотрудников НЕ создана\n"
        f"Обратившийся: {display_name} ({login})\n"
        f"Категория: {cat.title} — {item.title}\n"
        f"Заявка получена: {when}\n\n"
        f"Текст заявки:\n{text}",
        chat_id=chat_id,
    )
    logger.warning(
        "Заявка от {} не создана за {}с — оповещение отправлено в чат «{}»",
        login, timeout, ANALYSTS_CHAT_NAME,
    )


class DialogState(State):
    wait_text = "wait_text"
    in_session = "in_session"
    choose_task = "choose_task"


SESSION_KEYBOARD = (
    Keyboard()
    .row(Keyboard.button("🆕 Новое обращение", cmd="new"))
    .row(Keyboard.button("📋 Мои обращения", cmd="mylist"))
    .build()
)


def _menu_keyboard(catalog: Catalog):
    kb = Keyboard()
    for cat in catalog.categories.values():
        kb.row(Keyboard.button(cat.title, cmd=f"cat_{cat.key}"))
    return kb.build()


def _submenu_keyboard(cat: Category):
    kb = Keyboard()
    for item in cat.submenu:
        kb.row(Keyboard.button(item.title, cmd=f"opt_{cat.key}_{item.key}"))
    kb.row(Keyboard.button("◀ Назад", cmd="back"))
    return kb.build()


def _choose_keyboard(bindings) -> list:
    """Кнопки открытых обращений — куда добавить присланное сообщение."""
    kb = Keyboard()
    for b in bindings:
        label = f"№{b.task_id} {b.title or ''}".strip()[:80]
        kb.row(Keyboard.button(label, cmd=f"pick_{b.task_id}"))
    kb.row(
        Keyboard.button("🆕 Новое обращение", cmd="new"),
        Keyboard.button("✖ Не добавлять", cmd="discard"),
    )
    return kb.build()


def _extract_thread_id(update: dict) -> Optional[int]:
    """Достаёт thread_id из сырого обновления, если сообщение написано в треде."""
    thread_id = update.get("thread_id")
    if thread_id is None:
        thread_id = update.get("threadId")
    return thread_id if isinstance(thread_id, int) else None


def _extract_chat_id(update: dict) -> Optional[str]:
    chat = update.get("chat") if isinstance(update.get("chat"), dict) else {}
    cid = chat.get("id") or update.get("chat_id")
    return cid if isinstance(cid, str) else None


def build_bot(
    settings: Settings,
    catalog: Catalog,
    store: Store,
    pf: PlanfixClient,
    tm: TelemostClient,
) -> Bot:
    bot = Bot(settings.yandex_bot_token)

    async def show_menu(login: str) -> None:
        await bot.send_message(login, WELCOME, _menu_keyboard(catalog))

    async def reopen_if_closed(task_id: int) -> bool:
        """Сообщение по завершённому обращению возвращает задачу в работу.

        Статус меняется только так: обратившийся не может завершить задачу
        сам — закрывает её исполнитель в Planfix.
        """
        binding = store.get_binding(task_id)
        if binding is None or binding.closed_at is None:
            return False
        if not await pf.set_task_status(task_id, catalog.work_status_id):
            logger.warning("Не удалось вернуть задачу {} в работу", task_id)
            return False
        store.set_binding_closed(task_id, None)
        store.set_binding_reopen(task_id, None)
        info = await pf.get_task_status_info(task_id)
        if info:
            store.set_task_status(task_id, info["name"])
        logger.info("Задача {} возвращена в работу сообщением из Телемоста", task_id)
        return True

    async def _resolve_pf_user(login: str, display_name: str) -> str:
        """Сотрудник Planfix по логину/ФИО Телемоста: для постановщика задачи и автора комментариев.

        Ищем по почте, затем по ФИО; при пустом/устаревшем кэше — свежий запрос."""
        uid = catalog.assigner_overrides.get(login.lower())
        if uid is None:
            uid = pf.find_user_id(email=login, name=display_name)
        if uid is None and (not pf.users_loaded or pf.users_cache_age > 300):
            # кэш пуст или устарел (сеть/DNS на старте) — пробуем ещё раз свежим запросом
            await pf.load_users()
            uid = pf.find_user_id(email=login, name=display_name)
        if uid is None:
            uid = catalog.assigner
            logger.warning("Сотрудник {} ({}) не найден в Planfix, автор — {}", display_name, login, uid)
        return uid

    def _short_text(text: str) -> str:
        short = text.splitlines()[0].strip()
        return short[:100].rstrip() + "…" if len(short) > 100 else short

    async def _create_task(login: str, cat: Category, item, display_name: str, text: str) -> Optional[int]:
        return await pf.create_task(
            name=f"{_short_text(text)}. {display_name}",
            description=text,
            template_id=catalog.template_id,
            assigner=await _resolve_pf_user(login, display_name),
            custom_fields=[
                {"field": {"id": catalog.title_field_id}, "value": _short_text(text)},
                {"field": {"id": catalog.problem_field_id}, "value": str(item.key)},
            ],
        )

    async def _finalize_appeal(
        login: str, cat: Category, item, display_name: str, text: str, task_id: int
    ) -> str:
        """После создания задачи: чат обращения, seen-комментарии, сессия. Возвращает текст подтверждения."""
        short_text = _short_text(text)
        link = settings.task_url_template.format(task_id=task_id)
        store.bind_task(task_id, login, 0, title=short_text)
        logger.info("Создана задача {} ({}/{}) для {}", task_id, cat.key, item.key, login)

        # Отдельный чат на обращение — там вся переписка по этой заявке
        chat_name = f"Заявка №{task_id}: {item.title}"
        chat = await tm.create_chat(chat_name, link, [login])
        chat_id = chat["chat_id"] if chat else None
        if chat_id:
            store.bind_chat(chat_id, login, task_id)
            store.set_binding_chat(task_id, chat_id)
            if chat.get("invite_link"):
                store.set_binding_chat_url(task_id, chat["invite_link"])
            await tm.send(
                f"🆕 Обращение от {display_name}\nКатегория: {item.title}\n"
                f"Задача: {link}\nПишите здесь всё по этой заявке.",
                chat_id=chat_id,
            )
            logger.info("Чат обращения {} создан для задачи {} (invite: {})",
                        chat_id, task_id, bool(chat.get("invite_link")))
        else:
            logger.error("Не удалось создать чат обращения для задачи {}", task_id)

        # Сидим комментарии/статус сразу, чтобы поллер не проглатывал первые ответы из PF
        comments = await pf.list_comments(task_id)
        for c in comments or []:
            if c.get("id") is not None:
                store.mark_comment_seen(task_id, c["id"])
        status = await pf.get_task_status(task_id)
        if status:
            store.set_task_status(task_id, status)

        # Сессия обращения: следующие сообщения бот уточняет, в какую заявку
        # добавить (или отправляет сразу, если обращение выбрано явно)
        st = bot.state(login)
        st.pop("category", None)
        st.pop("option", None)
        st["active_task"] = task_id
        st["active_thread"] = None
        set_state(bot, login, DialogState.in_session)

        chat_note = (
            f"Диалог по заявке ведём в отдельном чате «{chat_name}».\n"
            if chat_id
            else "Не удалось создать отдельный чат — переписка будет здесь.\n"
        )
        return (
            f"✅ Обращение принято.\nКатегория: {item.title}\nЗадача в Planfix: {link}\n"
            + chat_note
        )

    _pending_fallbacks: dict[str, asyncio.Task] = {}

    def _schedule_fallback(login: str, cat_key: str, item_key: int, display_name: str, text: str) -> None:
        """Planfix недоступен: повторяем создание задачи в фоне, по таймауту — алерт аналитикам."""
        async def _create() -> Optional[int]:
            cat = catalog.categories.get(cat_key)
            item = catalog.find_item(cat_key, item_key)
            if cat is None or item is None:
                return None
            return await _create_task(login, cat, item, display_name, text)

        async def _finalize(task_id: int) -> str:
            cat = catalog.categories.get(cat_key)
            item = catalog.find_item(cat_key, item_key)
            return await _finalize_appeal(login, cat, item, display_name, text, task_id)

        old = _pending_fallbacks.pop(login, None)
        if old and not old.done():
            old.cancel()
        _pending_fallbacks[login] = asyncio.create_task(
            run_pf_fallback(
                bot=bot, tm=tm, settings=settings, catalog=catalog,
                login=login, cat_key=cat_key, item_key=item_key,
                display_name=display_name, text=text,
                create_task=_create, finalize=_finalize,
            )
        )
        logger.warning(
            "Planfix недоступен: заявка {} будет повторяться {}с, при неудаче — алерт в чат «{}»",
            login, PF_UNAVAILABLE_TIMEOUT, ANALYSTS_CHAT_NAME,
        )

    def _log_update(update: dict) -> bool:
        logger.info("UPDATE: {}", json.dumps(update, ensure_ascii=False)[:600])
        return False

    # Диагностика: логируем все входящие текстовые обновления, не перехватывая их
    bot.message_handler(filters=_log_update)(lambda message: False)

    @bot.message_handler("/start")
    async def start(message: Message):
        await show_menu(bot.current_login())

    @bot.button_handler("back")
    async def on_back(callback: CallbackQuery):
        clear_state(bot, bot.current_login())
        await show_menu(bot.current_login())

    for cat in catalog.categories.values():
        _register_category_submenu(bot, catalog, cat)

    def _appeal_chat_filter(update: dict) -> bool:
        """Сообщения из чатов обращений (групповых чатов бота)."""
        chat = update.get("chat") if isinstance(update.get("chat"), dict) else {}
        if chat.get("type") != "group":
            return False
        cid = _extract_chat_id(update)
        return cid is not None and store.task_by_chat(cid) is not None

    @bot.message_handler(filters=_appeal_chat_filter)
    async def appeal_chat_message(message: Message):
        """Сообщение в чате обращения -> комментарий в соответствующую задачу."""
        chat_id = _extract_chat_id(message.raw)
        login = bot.current_login()
        if not chat_id or not login:
            return
        task_id = store.task_by_chat(chat_id)
        if task_id is None:
            return
        raw_from = message.raw.get("from") or {}
        display_name = (
            message.from_user.display_name or raw_from.get("name") or ""
        ).strip() or login
        if await reopen_if_closed(task_id):
            await tm.send(f"🔄 Задача №{task_id} возвращена в работу.", chat_id=chat_id)
        owner = await _resolve_pf_user(login, display_name)
        ok = await pf.add_comment(task_id, f"[Телемост] {display_name}:\n{message.text}",
                owner=owner, notify_assignee=True)
        if not ok:
            await tm.send("⚠️ Не удалось добавить комментарий в Planfix.", chat_id=chat_id)

    @bot.message_handler(state=DialogState.wait_text)
    async def appeal_text(message: Message):
        b = Bot.current()
        login = b.current_login()
        st = b.state(login)
        cat_key = st.get("category", "")
        item_key = st.get("option", -1)
        cat = catalog.categories.get(cat_key)
        item = catalog.find_item(cat_key, item_key)
        if cat is None or item is None:
            clear_state(b, login)
            await show_menu(login)
            return

        raw_from = message.raw.get("from") or {}
        display_name = (
            message.from_user.display_name or raw_from.get("name") or ""
        ).strip() or login

        task_id = await _create_task(login, cat, item, display_name, message.text)
        if task_id is None:
            await bot.reply(
                "Не удалось создать задачу в Planfix. Попробуйте отправить текст ещё раз "
                "или обратитесь к администратору бота."
            )
            # фоном повторяем попытки; если за 5 минут не вышло — алерт в чат аналитиков
            _schedule_fallback(login, cat_key, item_key, display_name, message.text)
            return

        pending = _pending_fallbacks.pop(login, None)
        if pending and not pending.done():
            pending.cancel()  # задача всё же создалась — повторы не нужны

        # Подтверждение — единственное сообщение после создания, сразу с кнопками сессии
        confirm = await _finalize_appeal(login, cat, item, display_name, message.text, task_id)
        await bot.reply(confirm, SESSION_KEYBOARD)

    @bot.message_handler(state=DialogState.in_session)
    async def session_message(message: Message):
        """Сообщение в личке бота.

        Если обращение выбрано явно (через «Мои обращения») — добавляем сразу;
        иначе спрашиваем, в какое обращение добавить.
        """
        b = Bot.current()
        login = b.current_login()
        st = b.state(login)
        if st.get("direct") and st.get("active_task") and message.text:
            task_id = st["active_task"]
            thread_id = st.get("active_thread")
            raw_from = message.raw.get("from") or {}
            display_name = (
                message.from_user.display_name or raw_from.get("name") or ""
            ).strip() or login
            reopened = await reopen_if_closed(task_id)
            owner = await _resolve_pf_user(login, display_name)
            ok = await pf.add_comment(task_id, f"[Телемост] {display_name}:\n{message.text}",
                owner=owner, notify_assignee=True)
            if ok:
                binding = store.get_binding(task_id)
                if binding and binding.chat_id:
                    await tm.send(f"{display_name}: {message.text}", chat_id=binding.chat_id)
                elif thread_id:
                    await tm.send(message.text, login=login, thread_id=thread_id)
                note = "\n🔄 Задача возвращена в работу." if reopened else ""
                await b.reply(f"✏️ Добавлено в задачу.{note}", SESSION_KEYBOARD)
            else:
                await b.reply(
                    "⚠️ Не удалось добавить комментарий в Planfix, попробуйте ещё раз.",
                    SESSION_KEYBOARD,
                )
            return
        if not message.text:
            await b.reply("Напишите текстом — добавлю в выбранное обращение.", SESSION_KEYBOARD)
            return
        st["pending_text"] = message.text
        raw_from = message.raw.get("from") or {}
        st["pending_from"] = (
            message.from_user.display_name or raw_from.get("name") or ""
        ).strip() or login
        set_state(b, login, DialogState.choose_task)
        bindings = store.open_bindings_by_login(login)
        if not bindings:
            st.pop("pending_text", None)
            clear_state(b, login)
            await show_menu(login)
            return
        await b.reply(
            "В какое обращение добавить это сообщение?",
            _choose_keyboard(bindings),
        )

    @bot.message_handler(state=DialogState.choose_task)
    async def choose_task_text(message: Message):
        """Пользователь прислал ещё сообщение, не выбрав обращение — обновляем текст."""
        b = Bot.current()
        login = b.current_login()
        st = b.state(login)
        if message.text:
            st["pending_text"] = message.text
            raw_from = message.raw.get("from") or {}
            st["pending_from"] = (
                message.from_user.display_name or raw_from.get("name") or ""
            ).strip() or login
        bindings = store.open_bindings_by_login(login)
        if not bindings:
            st.pop("pending_text", None)
            clear_state(b, login)
            await show_menu(login)
            return
        await b.reply("В какое обращение добавить сообщение?", _choose_keyboard(bindings))

    @bot.callback_handler
    async def on_pick_task(callback: CallbackQuery):
        payload = callback.payload or {}
        cmd = payload.get("cmd", "")
        if not isinstance(cmd, str) or not cmd.startswith("/pick_"):
            return False
        b = Bot.current()
        login = b.current_login()
        try:
            task_id = int(cmd.removeprefix("/pick_"))
        except ValueError:
            return False
        binding = store.get_binding(task_id)
        if binding is None or binding.user_login != login:
            await b.reply("Это обращение не найдено среди ваших.", SESSION_KEYBOARD)
            return True
        st = b.state(login)
        text = st.pop("pending_text", None)
        display_name = st.pop("pending_from", None) or login
        if text:
            reopened = await reopen_if_closed(task_id)
            owner = await _resolve_pf_user(login, display_name)
            ok = await pf.add_comment(task_id, f"[Телемост] {display_name}:\n{text}",
                owner=owner, notify_assignee=True)
            if not ok:
                st["pending_text"] = text
                st["pending_from"] = display_name
                await b.reply(
                    "⚠️ Не удалось добавить комментарий в Planfix, попробуйте ещё раз "
                    "(сообщение сохранено).",
                    _choose_keyboard([binding]),
                )
                return True
            if binding.chat_id:
                await tm.send(f"{display_name}: {text}", chat_id=binding.chat_id)
        else:
            reopened = False
        st["active_task"] = task_id
        st["active_thread"] = binding.thread_id
        set_state(b, login, DialogState.in_session)
        link = settings.task_url_template.format(task_id=task_id)
        note = "\n🔄 Задача возвращена в работу." if reopened else ""
        await b.reply(
            f"✅ Добавлено в обращение №{task_id}: {link}{note}",
            SESSION_KEYBOARD,
        )
        return True

    @bot.button_handler("discard")
    async def on_discard(callback: CallbackQuery):
        b = Bot.current()
        login = b.current_login()
        st = b.state(login)
        st.pop("pending_text", None)
        st.pop("pending_from", None)
        clear_state(b, login)
        await b.reply("Сообщение не добавлено.", SESSION_KEYBOARD)

    @bot.button_handler("mylist")
    async def on_mylist(callback: CallbackQuery):
        b = Bot.current()
        login = b.current_login()
        bindings = store.bindings_by_login(login)
        if not bindings:
            await b.reply("У вас пока нет обращений.", SESSION_KEYBOARD)
            return
        kb = Keyboard()
        no_link = []
        for bind in bindings:
            title = bind.title or f"Задача №{bind.task_id}"
            label = f"№{bind.task_id} {title}"[:80]
            if bind.chat_url:
                # invite_link открывает чат обращения сразу в Телемосте
                kb.row(Keyboard.button(label, url=bind.chat_url))
            else:
                no_link.append((label, bind.task_id))
        for label, task_id in no_link:
            kb.row(Keyboard.button(label, cmd=f"appeal_{task_id}"))
        kb.row(Keyboard.button("◀ Назад", cmd="backsess"))
        await b.reply("Ваши обращения (последние 20) — нажмите, чтобы открыть чат заявки:", kb.build())

    @bot.button_handler("backsess")
    async def on_backsess(callback: CallbackQuery):
        b = Bot.current()
        await b.reply("Текущее обращение:", SESSION_KEYBOARD)

    @bot.callback_handler
    async def on_appeal_pick(callback: CallbackQuery):
        payload = callback.payload or {}
        cmd = payload.get("cmd", "")
        if not isinstance(cmd, str) or not cmd.startswith("/appeal_"):
            return False
        b = Bot.current()
        login = b.current_login()
        try:
            task_id = int(cmd.removeprefix("/appeal_"))
        except ValueError:
            return False
        binding = store.get_binding(task_id)
        if binding is None or binding.user_login != login:
            await b.reply("Это обращение не найдено среди ваших.", SESSION_KEYBOARD)
            return True
        st = b.state(login)
        st["active_task"] = task_id
        st["active_thread"] = binding.thread_id
        st["direct"] = True  # обращение выбрано явно — добавляем сообщения без вопроса
        set_state(b, login, DialogState.in_session)
        link = settings.task_url_template.format(task_id=task_id)
        await b.reply(
            f"Продолжаем обращение №{task_id}: {link}\n"
            "Сообщения ниже будут добавляться в эту задачу.",
            SESSION_KEYBOARD,
        )
        return True

    @bot.button_handler("new")
    async def on_new(callback: CallbackQuery):
        b = Bot.current()
        login = b.current_login()
        st = b.state(login)
        st.pop("active_task", None)
        st.pop("active_thread", None)
        st.pop("direct", None)
        st.pop("pending_text", None)
        st.pop("pending_from", None)
        clear_state(b, login)
        await b.reply("Новое обращение — выберите категорию:", _menu_keyboard(catalog))

    @bot.message_handler(filters=lambda upd: _extract_thread_id(upd) is not None)
    async def thread_reply(message: Message):
        """Ответ сотрудника в треде -> комментарий в последнюю задачу этого треда."""
        thread_id = _extract_thread_id(message.raw)
        if thread_id is None:
            return
        login = bot.current_login()
        if not login:
            return
        logger.info("Сообщение в треде: login={} thread_id={}", login, thread_id)
        task_id = store.task_by_message(login, thread_id)
        if task_id is None:
            logger.warning("Для треда {} ({}) нет привязанной задачи", thread_id, login)
            return
        owner = await _resolve_pf_user(login, login)
        ok = await pf.add_comment(task_id, f"[Телемост] {login}:\n{message.text}",
                                  owner=owner, notify_assignee=True)
        if ok:
            logger.info("Комментарий из треда {} добавлен в задачу {}", thread_id, task_id)
        else:
            await tm.send("⚠️ Не удалось добавить комментарий в Planfix.", login=login)

    @bot.message_handler()
    async def anything_else(message: Message):
        """Любое другое сообщение в личке: если есть открытые обращения — спрашиваем,
        куда добавить; иначе показываем меню категорий."""
        b = Bot.current()
        login = b.current_login()
        bindings = store.open_bindings_by_login(login)
        if message.text and bindings:
            st = b.state(login)
            st["pending_text"] = message.text
            raw_from = message.raw.get("from") or {}
            st["pending_from"] = (
                message.from_user.display_name or raw_from.get("name") or ""
            ).strip() or login
            set_state(b, login, DialogState.choose_task)
            await b.reply(
                "В какое обращение добавить это сообщение?",
                _choose_keyboard(bindings),
            )
            return
        await show_menu(login)

    return bot


def _register_category_submenu(bot: Bot, catalog: Catalog, cat: Category) -> None:
    @bot.button_handler(f"cat_{cat.key}")
    async def on_category(callback: CallbackQuery):
        b = Bot.current()
        await b.reply(f"{cat.title} — уточните:", _submenu_keyboard(cat))

    for item in cat.submenu:

        @bot.button_handler(f"opt_{cat.key}_{item.key}")
        async def on_option(callback: CallbackQuery, cat_key=cat.key, item_key=item.key):
            b = Bot.current()
            login = b.current_login()
            st = b.state(login)
            st["category"] = cat_key
            st["option"] = item_key
            set_state(b, login, DialogState.wait_text)
            title = catalog.find_item(cat_key, item_key).title
            await b.reply(f"Выбрано: {title}.\n{ASK_TEXT}")
