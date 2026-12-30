import asyncio
import html
import re
import time
from typing import List, Optional

from loguru import logger

from .pf_client import PlanfixClient, assigner_notified
from .store import Store, TaskBinding
from .tm_client import TelemostClient

TAG_RE = re.compile(r"<[^>]+>")
TELEmost_PREFIX = "[Телемост]"
# через сколько после комментария по завершённому обращению оно закроется снова
REOPEN_SECONDS = 3 * 86400


def _strip_html(text: str) -> str:
    # теги вырезаем, сущности (&nbsp; &amp; ...) декодируем, nbsp -> обычный пробел
    text = html.unescape(TAG_RE.sub("", text or ""))
    return text.replace("\xa0", " ").strip()


class PlanfixPoller:
    """Дублирует комментарии и статусы задач Planfix в треды Телемоста.

    Опрашивает все привязанные задачи с заданным интервалом; при первом
    проходе по задаче помечает существующие комментарии прочитанными,
    чтобы не спамить историей.
    """

    def __init__(self, store: Store, pf: PlanfixClient, tm: TelemostClient,
                 interval: int = 60, closed_status_ids: Optional[List[int]] = None):
        self._store = store
        self._pf = pf
        self._tm = tm
        self._interval = interval
        self._closed_status_ids = set(closed_status_ids or [])
        self._running = False

    async def run(self) -> None:
        self._running = True
        logger.info("Planfix poller запущен (интервал {}с)", self._interval)
        while self._running:
            try:
                await self._cycle()
            except Exception as e:
                logger.exception("Poller cycle: {}", e)
            await asyncio.sleep(self._interval)

    def stop(self) -> None:
        self._running = False

    async def _cycle(self) -> None:
        # авто-закрытие обращений, открытых комментарием по завершённой задаче
        for binding in self._store.bindings_pending_close():
            self._store.set_binding_closed(binding.task_id, int(time.time()))
            self._store.set_binding_reopen(binding.task_id, None)
            await self._post(binding, f"🔒 Обращение №{binding.task_id} автоматически завершено (3 суток после последнего комментария).")
        for binding in self._store.all_bindings():
            await self._sync_task(binding)

    async def _post(self, binding: TaskBinding, text: str) -> None:
        if binding.chat_id:
            await self._tm.send(text, chat_id=binding.chat_id)
        else:
            await self._tm.send(text, login=binding.user_login, thread_id=binding.thread_id or None)

    async def _sync_task(self, binding: TaskBinding) -> None:
        task_id = binding.task_id
        first = self._store.get_task_status(task_id) is None

        info = await self._pf.get_task_status_info(task_id)
        assigner_id = (info or {}).get("assigner")

        comments = await self._pf.list_comments(task_id)
        new_comments = []
        for c in comments or []:
            cid = c.get("id")
            if cid is None:
                continue
            if not self._store.is_comment_seen(task_id, cid):
                self._store.mark_comment_seen(task_id, cid)
                if not first:
                    new_comments.append(c)

        # list_comments отдаёт новые первыми (Desc) — перед отправкой разворачиваем,
        # чтобы в Телемосте сообщения шли в хронологическом порядке
        def _ts(c: dict) -> str:
            dt = c.get("dateTime")
            if isinstance(dt, dict):
                return str(dt.get("datetime") or dt.get("dateTimeUtcSeconds") or "")
            return str(dt or "")
        new_comments.sort(key=lambda c: (_ts(c), c.get("id") or 0))

        prev = self._store.get_task_status(task_id)
        if info is not None:
            self._store.set_task_status(task_id, info["name"])

        # Информационную смену статуса публикуем ДО новых комментариев: время
        # смены статуса API не отдаёт, а принятие задачи обычно предшествует
        # ответу. Завершение/возврат в работу — после комментариев (ниже).
        status_posted = False
        if info is not None and binding.closed_at is None and binding.reopen_until is None:
            is_closed_now = (
                info["id"] in self._closed_status_ids
                if info["id"] is not None else not info["is_active"]
            )
            if prev is not None and prev != info["name"] and not is_closed_now:
                await self._post(binding, f"📋 Статус задачи: {info['name']}")
                status_posted = True

        reopened = False
        for c in new_comments:
            text = _strip_html(c.get("description") or "")
            if not text or text.startswith(TELEmost_PREFIX):
                continue  # свои комментарии из Телемоста не дублируем обратно
            author = (c.get("owner") or {}).get("name") or "Planfix"
            # в Телемост уходит только то, что адресовано постановщику задачи
            if not assigner_notified(c.get("recipients"), assigner_id):
                logger.info(
                    "Комментарий {} задачи {} не уведомляет постановщика — в Телемост не уходит",
                    c.get("id"), task_id,
                )
                continue
            # комментарий по завершённому обращению открывает его снова на 3 суток
            if binding.closed_at is not None and not reopened:
                reopened = True
                binding.closed_at = None
                binding.reopen_until = int(time.time()) + REOPEN_SECONDS
                self._store.set_binding_closed(task_id, None)
                self._store.set_binding_reopen(task_id, binding.reopen_until)
                await self._post(
                    binding,
                    f"💬 Новый комментарий по завершённому обращению №{task_id} — оно открыто снова, "
                    "автоматически завершится через 3 суток.",
                )
            await self._post(binding, f"💬 {author}:\n{text}")

        if info is None:
            return

        is_closed = (
            info["id"] in self._closed_status_ids if info["id"] is not None
            else not info["is_active"]
        )
        closing = is_closed and binding.closed_at is None and binding.reopen_until is None
        reopening = not is_closed and binding.closed_at is not None
        if prev is not None and prev != info["name"] and not closing and not reopening and not status_posted:
            # смена статуса без смены состояния обращения — просто информируем;
            # при закрытии/возврате в работу статус уже в финальном сообщении
            await self._post(binding, f"📋 Статус задачи: {info['name']}")

        if closing:
            # задача завершена/отклонена в Planfix — обращение закрывается
            binding.closed_at = int(time.time())
            self._store.set_binding_closed(task_id, binding.closed_at)
            await self._post(
                binding,
                f"✅ Обращение №{task_id} завершено (статус в Planfix: {info['name']}).",
            )
        elif reopening:
            # задачу вернули в работу — обращение снова открыто
            binding.closed_at = None
            binding.reopen_until = None
            self._store.set_binding_closed(task_id, None)
            self._store.set_binding_reopen(task_id, None)
            await self._post(binding, f"🔄 Задача №{task_id} снова в работе — обращение открыто.")
