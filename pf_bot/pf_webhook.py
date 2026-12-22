from aiohttp import web
from loguru import logger

from .store import Store
from .tm_client import TelemostClient


async def _handle_event(request: web.Request) -> web.Response:
    """Событие от сценария Planfix: комментарий или смена статуса задачи."""
    store: Store = request.app["store"]
    tm: TelemostClient = request.app["tm"]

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

    event_type = (data.get("type") or "").lower()
    if event_type == "comment":
        author = data.get("author") or "Planfix"
        text = data.get("text") or ""
        out = f"💬 {author}:\n{text}"
    elif event_type == "status":
        status = data.get("status") or "?"
        out = f"📋 Статус задачи: {status}"
    else:
        return web.json_response({"ok": False, "error": "unknown type"}, status=400)

    await tm.send(out, login=binding.user_login, thread_id=binding.thread_id or None)
    return web.json_response({"ok": True})


def create_app(store: Store, tm: TelemostClient) -> web.Application:
    app = web.Application()
    app["store"] = store
    app["tm"] = tm
    app.router.add_get("/health", lambda r: web.json_response({"ok": True}))
    app.router.add_post("/pf/event", _handle_event)
    return app
