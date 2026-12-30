import asyncio

from aiohttp import web
from loguru import logger

from .pf_client import PlanfixClient, assigner_notified
from .poller import _strip_html
from .store import Store
from .tm_client import TelemostClient

_UNKNOWN = object()  # маркер «комментарий определить не удалось»


async def _resolve_comment(pf: PlanfixClient, task_id: int, data: dict):
    """Комментарий задачи, соответствующий событию, или _UNKNOWN.

    Сценарий Planfix шлёт только автора и текст — находим комментарий сами
    по последним комментариям задачи. recipients у найденного комментария
    может быть None — Planfix так отдаёт «никого не уведомлено».
    """
    if pf is None:
        return _UNKNOWN
    comment_id = data.get("comment_id") or data.get("commentId")
    if comment_id is not None:
        recipients = await pf.get_comment_recipients(comment_id)
        if recipients is None:
            return _UNKNOWN
        return {"id": comment_id, "recipients": recipients}
    comments = await pf.list_comments(task_id)
    if not comments:
        return _UNKNOWN
    author = (data.get("author") or "").strip()
    text = _strip_html(data.get("text") or "")
    for c in comments:  # список от новых к старым
        owner = ((c.get("owner") or {}).get("name") or "").strip()
        body = _strip_html(c.get("description") or "")
        if owner and owner == author and body == text:
            return c
    # автора/текст не нашли (например, в сценарии и API текст отличается) —
    # судим по самому свежему комментарию задачи
    logger.info("Комментарий задачи {} не найден по автору/тексту — берём последний", task_id)
    return comments[0]


async def _comment_notifies_assigner(pf: PlanfixClient, task_id: int, comment: dict) -> bool:
    """False, если по данным Planfix постановщик не входит в получатели комментария."""
    recipients = comment.get("recipients")
    info = await pf.get_task_status_info(task_id)
    assigner_id = (info or {}).get("assigner")
    return assigner_notified(recipients, assigner_id)


async def _handle_event(request: web.Request) -> web.Response:
    """Событие от сценария Planfix: комментарий или смена статуса задачи."""
    store: Store = request.app["store"]
    tm: TelemostClient = request.app["tm"]
    pf: PlanfixClient = request.app["pf"]

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)

    logger.info("Planfix event: {}", data)

    task_id = data.get("task_id") or data.get("taskId")
    if not isinstance(task_id, int):
        try:
            task_id = int(task_id)
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "error": "no task_id"}, status=400)

    binding = store.get_binding(task_id)
    if binding is None:
        return web.json_response({"ok": False, "error": "unknown task"}, status=404)

    # события по одной задаче обрабатываем строго по очереди — Planfix шлёт
    # webhook'и в хронологическом порядке, а параллельная обработка нарушала
    # порядок сообщений в треде
    locks: dict = request.app["task_locks"]
    lock = locks.setdefault(task_id, asyncio.Lock())

    async with lock:
        event_type = (data.get("type") or "").lower()
        if event_type == "comment":
            author = data.get("author") or "Planfix"
            text = data.get("text") or ""
            try:
                comment = await _resolve_comment(pf, task_id, data)
                notifies = (
                    await _comment_notifies_assigner(pf, task_id, comment)
                    if comment is not _UNKNOWN else True
                )
            except Exception as e:
                logger.warning(
                    "Не удалось проверить получателей комментария задачи {}: {}", task_id, e
                )
                comment, notifies = _UNKNOWN, True
            if isinstance(comment, dict) and comment.get("id") is not None:
                # поллер этот комментарий уже не дублирует
                store.mark_comment_seen(task_id, comment["id"])
            if not notifies:
                logger.info(
                    "Комментарий задачи {} не уведомляет постановщика — в Телемост не уходит",
                    task_id,
                )
                return web.json_response({"ok": True, "skipped": "no_assigner_notification"})
            out = f"💬 {author}:\n{text}"
        elif event_type == "status":
            status = data.get("status") or "?"
            # поллер это изменение уже не дублирует
            store.set_task_status(task_id, status)
            out = f"📋 Статус задачи: {status}"
        else:
            return web.json_response({"ok": False, "error": "unknown type"}, status=400)

        await tm.send(out, login=binding.user_login, thread_id=binding.thread_id or None)
        return web.json_response({"ok": True})


def create_app(store: Store, tm: TelemostClient, pf: PlanfixClient = None) -> web.Application:
    app = web.Application()
    app["store"] = store
    app["tm"] = tm
    app["pf"] = pf
    app["task_locks"] = {}
    app.router.add_get("/health", lambda r: web.json_response({"ok": True}))
    app.router.add_post("/pf/event", _handle_event)
    return app
