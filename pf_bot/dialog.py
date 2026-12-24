from typing import Optional
import json
import time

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


class DialogState(State):
    wait_text = "wait_text"
    in_session = "in_session"
    choose_task = "choose_task"


SESSION_KEYBOARD = (
    Keyboard()
    .row(Keyboard.button("✅ Завершить обращение", cmd="finish"))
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

    def _log_update(update: dict) -> bool:
        logger.info("UPDATE: {}", json.dumps(update, ensure_ascii=False)[:600])
        return False

    # Диагностика: логируем все входящие текстовые обновления, не перехватывая их
    bot.message_handler(filters=_log_update)(lambda message: False)

    async def get_or_create_thread(login: str, cat: Category) -> Optional[int]:
        """Тред категории в личном чате пользователя (создаётся при первом обращении)."""
        thread_id = store.get_user_thread(login, cat.key)
        if thread_id is not None:
            return thread_id
        mid = await tm.send(
            f"🗂 {cat.title}\nВаши обращения по этой категории — в тред под этим сообщением.",
            login=login,
        )
        if mid is not None:
            store.set_user_thread(login, cat.key, mid)
            logger.info("Тред «{}» создан для {}", cat.title, login)
        return mid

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
        ok = await pf.add_comment(task_id, f"[Телемост] {display_name}:\n{message.text}",
                owner=catalog.assigner, notify_assignee=True)
        if not ok:
            await tm.send("⚠️ Не удалось добавить комментарий в Planfix.", chat_id=chat_id)

    @bot.message_handler(state=DialogState.wait_text)
    async def appeal_text(message: Message):
        b = Bot.current()
        login = b.current_login()
        st = b.state(login)
        cat = catalog.categories.get(st.get("category", ""))
        item = catalog.find_item(st.get("category", ""), st.get("option", -1))
        if cat is None or item is None:
            clear_state(b, login)
            await show_menu(login)
            return

        raw_from = message.raw.get("from") or {}
        display_name = (
            message.from_user.display_name or raw_from.get("name") or ""
        ).strip() or login

        # Постановщик — сотрудник, написавший в бота: ищем в Planfix по почте, затем по ФИО
        assigner = catalog.assigner_overrides.get(login.lower())
        if assigner is None:
            assigner = pf.find_user_id(email=login, name=display_name)
        if assigner is None and (not pf.users_loaded or pf.users_cache_age > 300):
            # кэш пуст или устарел (сеть/DNS на старте) — пробуем ещё раз свежим запросом
            await pf.load_users()
            assigner = pf.find_user_id(email=login, name=display_name)
        if assigner is None:
            assigner = catalog.assigner
            logger.warning("Сотрудник {} ({}) не найден в Planfix, постановщик — {}", display_name, login, assigner)

        short_text = message.text.splitlines()[0].strip()
        if len(short_text) > 100:
            short_text = short_text[:100].rstrip() + "…"

        task_id = await pf.create_task(
            name=f"{short_text}. {display_name}",
            description=message.text,
            template_id=catalog.template_id,
            assigner=assigner,
            custom_fields=[
                {"field": {"id": catalog.title_field_id}, "value": short_text},
                {"field": {"id": catalog.problem_field_id}, "value": str(item.key)},
            ],
        )
        if task_id is None:
            await bot.reply(
                "Не удалось создать задачу в Planfix. Попробуйте отправить текст ещё раз "
                "или обратитесь к администратору бота."
            )
            return

        clear_state(b, login)
        link = settings.task_url_template.format(task_id=task_id)
        thread_id = await get_or_create_thread(login, cat)
        if thread_id is not None:
            store.bind_task(task_id, login, thread_id, title=short_text)
        logger.info("Создана задача {} ({}/{}) для {}", task_id, cat.key, item.key, login)

        # Отдельный чат на обращение — там вся переписка по этой заявке
        chat_name = f"Заявка №{task_id}: {item.title}"
        chat_id = await tm.create_chat(chat_name, link, [login])
        if chat_id:
            store.bind_chat(chat_id, login, task_id)
            store.set_binding_chat(task_id, chat_id)
            await tm.send(
                f"🆕 Обращение от {display_name}\nКатегория: {item.title}\n"
                f"Задача: {link}\nПишите здесь всё по этой заявке.",
                chat_id=chat_id,
            )
            logger.info("Чат обращения {} создан для задачи {}", chat_id, task_id)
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
        st["active_task"] = task_id
        st["active_thread"] = thread_id
        set_state(b, login, DialogState.in_session)

        chat_note = (
            f"Диалог по заявке ведём в отдельном чате «{chat_name}».\n"
            if chat_id
            else "Не удалось создать отдельный чат — переписка будет здесь.\n"
        )
        # Сообщение в тред (ретроспектива категории) — до подтверждения,
        # чтобы клавиатура сессии осталась на последнем сообщении бота
        if thread_id is not None:
            appeal_mid = await tm.send(
                f"🆕 {item.title}\n{message.text}\nЗадача: {link}",
                login=login,
                thread_id=thread_id,
            )
            if appeal_mid is not None:
                store.bind_message(login, appeal_mid, task_id)

        # Подтверждение — последнее сообщение, сразу с кнопками сессии
        await bot.reply(
            f"✅ Обращение принято.\nКатегория: {item.title}\nЗадача в Planfix: {link}\n"
            + chat_note,
            SESSION_KEYBOARD,
        )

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
            ok = await pf.add_comment(task_id, f"[Телемост] {display_name}:\n{message.text}",
                owner=catalog.assigner, notify_assignee=True)
            if ok:
                binding = store.get_binding(task_id)
                if binding and binding.chat_id:
                    await tm.send(f"{display_name}: {message.text}", chat_id=binding.chat_id)
                elif thread_id:
                    await tm.send(message.text, login=login, thread_id=thread_id)
                await b.reply("✏️ Добавлено в задачу.", SESSION_KEYBOARD)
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
            ok = await pf.add_comment(task_id, f"[Телемост] {display_name}:\n{text}",
                owner=catalog.assigner, notify_assignee=True)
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
        st["active_task"] = task_id
        st["active_thread"] = binding.thread_id
        set_state(b, login, DialogState.in_session)
        link = settings.task_url_template.format(task_id=task_id)
        await b.reply(
            f"✅ Добавлено в обращение №{task_id}: {link}",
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
        for bind in bindings:
            title = bind.title or f"Задача №{bind.task_id}"
            label = f"№{bind.task_id} {title}"[:80]
            kb.row(Keyboard.button(label, cmd=f"appeal_{bind.task_id}"))
        kb.row(Keyboard.button("◀ Назад", cmd="backsess"))
        await b.reply("Ваши обращения (последние 20) — нажмите, чтобы продолжить переписку:", kb.build())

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

    @bot.button_handler("finish")
    async def on_finish(callback: CallbackQuery):
        b = Bot.current()
        login = b.current_login()
        st = b.state(login)
        task_id = st.pop("active_task", None)
        st.pop("active_thread", None)
        st.pop("direct", None)
        st.pop("pending_text", None)
        st.pop("pending_from", None)
        clear_state(b, login)
        text = "Обращение завершено."
        if task_id:
            ok = await pf.set_task_status(task_id, catalog.done_status_id)
            if ok:
                store.set_binding_closed(task_id, int(time.time()))
                store.set_binding_reopen(task_id, None)
                text += f" Задача №{task_id} переведена в статус «Выполненная»."
            else:
                text += (
                    f" ⚠️ Не удалось сменить статус задачи №{task_id} в Planfix — "
                    "переведите вручную."
                )
            text += f" Задача: {settings.task_url_template.format(task_id=task_id)}"
        text += "\nЧтобы создать новое обращение — выберите категорию:"
        await b.reply(text, _menu_keyboard(catalog))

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
        ok = await pf.add_comment(task_id, f"[Телемост] {login}:\n{message.text}",
                                  owner=catalog.assigner, notify_assignee=True)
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
