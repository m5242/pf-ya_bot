import unittest
from unittest.mock import AsyncMock

from aiohttp.test_utils import AioHTTPTestCase

from pf_bot.pf_webhook import create_app
from pf_bot.store import Store


class FakeTM:
    def __init__(self):
        self.sent = []
        self.send = AsyncMock(side_effect=self._send)

    async def _send(self, text, **kwargs):
        self.sent.append((text, kwargs))
        return 1


class WebhookTest(AioHTTPTestCase):
    async def get_application(self):
        import tempfile, os
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.store = Store(path)
        self.addCleanup(self.store._conn.close)
        self.tm = FakeTM()
        self.addCleanup(os.unlink, path)
        return create_app(self.store, self.tm)

    async def test_health(self):
        resp = await self.client.get("/health")
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.json(), {"ok": True})

    async def test_invalid_json(self):
        resp = await self.client.post("/pf/event", data="{not json")
        self.assertEqual(resp.status, 400)

    async def test_no_task_id(self):
        resp = await self.client.post("/pf/event", json={"type": "comment"})
        self.assertEqual(resp.status, 400)

    async def test_unknown_task(self):
        resp = await self.client.post("/pf/event", json={"task_id": 777, "type": "comment"})
        self.assertEqual(resp.status, 404)

    async def test_unknown_type(self):
        self.store.bind_task(1, "ivan@infars.ru", 10)
        resp = await self.client.post("/pf/event", json={"task_id": 1, "type": "wat"})
        self.assertEqual(resp.status, 400)
        self.assertEqual(self.tm.sent, [])

    async def test_comment_event_goes_to_thread(self):
        self.store.bind_task(1, "ivan@infars.ru", 10)
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга", "text": "Принято в работу"},
        )
        self.assertEqual(resp.status, 200)
        (text, kwargs), = self.tm.sent
        self.assertIn("Ольга", text)
        self.assertIn("Принято в работу", text)
        self.assertEqual(kwargs, {"login": "ivan@infars.ru", "thread_id": 10})

    async def test_status_event(self):
        self.store.bind_task(1, "ivan@infars.ru", 10)
        resp = await self.client.post(
            "/pf/event", json={"task_id": 1, "type": "status", "status": "Завершена"}
        )
        self.assertEqual(resp.status, 200)
        (text, _), = self.tm.sent
        self.assertIn("Завершена", text)

    async def test_comment_with_appeal_chat_still_goes_to_thread(self):
        """Webhook пишет в тред пользователя, даже если у обращения есть свой чат."""
        self.store.bind_task(1, "ivan@infars.ru", 10)
        self.store.bind_chat("chat-42", "ivan@infars.ru", 1)
        self.store.set_binding_chat(1, "chat-42")
        resp = await self.client.post(
            "/pf/event", json={"task_id": 1, "type": "comment", "author": "Ольга", "text": "hi"}
        )
        self.assertEqual(resp.status, 200)
        (_, kwargs), = self.tm.sent
        self.assertEqual(kwargs, {"login": "ivan@infars.ru", "thread_id": 10})


class FakePF:
    """PF-клиент для webhook: recipients комментария и постановщик задачи."""

    def __init__(self, recipients, assigner_id="user:16"):
        self._recipients = recipients
        self._assigner_id = assigner_id
        self.asked = []

    async def get_comment_recipients(self, comment_id):
        self.asked.append(comment_id)
        return self._recipients

    async def get_task_status_info(self, task_id):
        return {"id": 1, "name": "В работе", "is_active": True, "assigner": self._assigner_id}


class WebhookAssignerFilterTest(AioHTTPTestCase):
    async def get_application(self):
        import tempfile, os
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.store = Store(path)
        self.addCleanup(self.store._conn.close)
        self.store.bind_task(1, "ivan@infars.ru", 10)
        self.tm = FakeTM()
        self.pf = FakePF({"users": [{"id": "user:16"}], "roles": []})
        self.addCleanup(os.unlink, path)
        return create_app(self.store, self.tm, self.pf)

    async def test_comment_notifying_assigner_goes_to_thread(self):
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга",
                  "text": "Принято", "comment_id": 555},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.tm.sent), 1)
        self.assertEqual(self.pf.asked, [555])

    async def test_comment_without_assigner_notification_skipped(self):
        self.pf._recipients = {"users": [{"id": "user:20"}], "roles": ["assignee"]}
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга",
                  "text": "Внутренняя заметка", "comment_id": 555},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.json(), {"ok": True, "skipped": "no_assigner_notification"})
        self.assertEqual(self.tm.sent, [])

    async def test_comment_without_comment_id_keeps_old_behavior(self):
        """Без comment_id в теле сценария фильтровать нечего — сообщение уходит."""
        self.pf._recipients = {"users": [{"id": "user:20"}], "roles": []}
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга", "text": "hi"},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.tm.sent), 1)
        self.assertEqual(self.pf.asked, [])


if __name__ == "__main__":
    unittest.main()
