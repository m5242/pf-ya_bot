import asyncio
import html
import re
from typing import Optional

from loguru import logger

from .pf_client import PlanfixClient
from .store import Store, TaskBinding
from .tm_client import TelemostClient

TAG_RE = re.compile(r"<[^>]+>")
TELEmost_PREFIX = "[Телемост]"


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

    def __init__(self, store: Store, pf: PlanfixClient, tm: TelemostClient, interval: int = 60):
        self._store = store
        self._pf = pf
        self._tm = tm
        self._interval = interval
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

        for c in new_comments:
            text = _strip_html(c.get("description") or "")
            if not text or text.startswith(TELEmost_PREFIX):
                continue  # свои комментарии из Телемоста не дублируем обратно
            author = (c.get("owner") or {}).get("name") or "Planfix"
            await self._post(binding, f"💬 {author}:\n{text}")

        status = await self._pf.get_task_status(task_id)
        if status is None:
            return
        prev = self._store.get_task_status(task_id)
        self._store.set_task_status(task_id, status)
        if prev is not None and prev != status:
            await self._post(binding, f"📋 Статус задачи: {status}")
