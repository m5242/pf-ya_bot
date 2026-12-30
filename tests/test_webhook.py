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
    """PF-клиент для webhook: список комментариев задачи и постановщик."""

    def __init__(self, comments, assigner_id="user:16", fail=False, delay=0):
        self._comments = comments
        self._assigner_id = assigner_id
        self._fail = fail
        self._delay = delay

    async def list_comments(self, task_id):
        if self._delay:
            import asyncio
            await asyncio.sleep(self._delay)
        if self._fail:
            return None
        return self._comments

    async def get_comment_recipients(self, comment_id):
        for c in self._comments or []:
            if c.get("id") == comment_id:
                return c.get("recipients")
        return None

    async def get_task_status_info(self, task_id):
        return {"id": 1, "name": "В работе", "is_active": True, "assigner": self._assigner_id}


def _comment(cid, author, text, recipients):
    return {"id": cid, "description": text, "owner": {"name": author}, "recipients": recipients}


class WebhookAssignerFilterTest(AioHTTPTestCase):
    async def get_application(self):
        import tempfile, os
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.store = Store(path)
        self.addCleanup(self.store._conn.close)
        self.store.bind_task(1, "ivan@infars.ru", 10)
        self.tm = FakeTM()
        self.pf = FakePF([_comment(555, "Ольга", "Принято", {"users": [{"id": "user:16"}], "groups": []})])
        self.addCleanup(os.unlink, path)
        return create_app(self.store, self.tm, self.pf)

    async def test_comment_notifying_assigner_goes_to_thread(self):
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга", "text": "Принято"},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.tm.sent), 1)

    async def test_comment_found_by_author_and_text(self):
        """Сценарий присылает HTML-текст — сопоставление идёт по очищенному тексту."""
        self.pf._comments = [
            _comment(556, "Ольга", "Внутренняя заметка", {"users": [{"id": "user:20"}], "groups": []}),
            _comment(555, "Ольга", "Принято", {"users": [{"id": "user:16"}], "groups": []}),
        ]
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга",
                  "text": "<p>Внутренняя заметка</p>"},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.json(), {"ok": True, "skipped": "no_assigner_notification"})
        self.assertEqual(self.tm.sent, [])

    async def test_comment_without_assigner_notification_skipped(self):
        self.pf._comments = [_comment(555, "Ольга", "Внутренняя заметка",
                                      {"users": [{"id": "user:20"}], "groups": []})]
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга",
                  "text": "Внутренняя заметка"},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(await resp.json(), {"ok": True, "skipped": "no_assigner_notification"})
        self.assertEqual(self.tm.sent, [])

    async def test_null_recipients_means_not_notified(self):
        self.pf._comments = [_comment(555, "Ольга", "Никому не адресовано", None)]
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга",
                  "text": "Никому не адресовано"},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.tm.sent, [])

    async def test_author_not_found_falls_back_to_latest(self):
        """Не нашли автора/текст — судим по самому свежему комментарию."""
        self.pf._comments = [_comment(555, "Ольга", "Внутренняя заметка",
                                      {"users": [{"id": "user:20"}], "groups": []})]
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Неизвестный", "text": "??"},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.tm.sent, [])

    async def test_api_failure_keeps_old_behavior(self):
        """Planfix недоступен — не теряем ответ, сообщение уходит."""
        self.pf._fail = True
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга", "text": "hi"},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(self.tm.sent), 1)

    async def test_comment_id_still_honored_if_sent(self):
        """Если сценарий когда-нибудь пришлёт comment_id — используем его."""
        self.pf._comments = [_comment(555, "Ольга", "Внутренняя заметка",
                                      {"users": [{"id": "user:20"}], "groups": []})]
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга",
                  "text": "другой текст", "comment_id": 555},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.tm.sent, [])

    async def test_comment_marked_seen_so_poller_does_not_duplicate(self):
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга", "text": "Принято"},
        )
        self.assertEqual(resp.status, 200)
        self.assertTrue(self.store.is_comment_seen(1, 555))

    async def test_skipped_comment_also_marked_seen(self):
        self.pf._comments = [_comment(555, "Ольга", "Внутренняя заметка",
                                      {"users": [{"id": "user:20"}], "groups": []})]
        resp = await self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга",
                  "text": "Внутренняя заметка"},
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.tm.sent, [])
        self.assertTrue(self.store.is_comment_seen(1, 555))

    async def test_status_event_recorded_so_poller_does_not_duplicate(self):
        resp = await self.client.post(
            "/pf/event", json={"task_id": 1, "type": "status", "status": "В работе"}
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(self.store.get_task_status(1), "В работе")

    async def test_events_of_one_task_serialize_in_arrival_order(self):
        """Медленный webhook с комментарием пришёл первым — его сообщение тоже первое."""
        import asyncio
        self.pf._delay = 0.2
        first = asyncio.create_task(self.client.post(
            "/pf/event",
            json={"task_id": 1, "type": "comment", "author": "Ольга", "text": "Принято"},
        ))
        await asyncio.sleep(0.05)  # комментарий уже обрабатывается (внутри API-вызова)
        second = asyncio.create_task(self.client.post(
            "/pf/event", json={"task_id": 1, "type": "status", "status": "В работе"}
        ))
        for resp in await asyncio.gather(first, second):
            self.assertEqual(resp.status, 200)
        texts = [t for t, _ in self.tm.sent]
        self.assertEqual(texts, [
            "💬 Ольга:\nПринято",
            "📋 Статус задачи: В работе",
        ])


if __name__ == "__main__":
    unittest.main()
