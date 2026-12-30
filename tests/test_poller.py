import asyncio
import os
import tempfile
import unittest

from pf_bot.pf_client import assigner_notified
from pf_bot.poller import _strip_html, PlanfixPoller
from pf_bot.store import Store, TaskBinding


class StripHtmlTest(unittest.TestCase):
    def test_plain_text(self):
        self.assertEqual(_strip_html("Привет, мир"), "Привет, мир")

    def test_tags_removed(self):
        self.assertEqual(_strip_html("<b>Жирный</b> текст"), "Жирный текст")

    def test_entities_decoded(self):
        self.assertEqual(_strip_html("Tom &amp; Jerry&nbsp;— ок"), "Tom & Jerry — ок")

    def test_nbsp_normalized(self):
        self.assertEqual(_strip_html("10\xa0кг"), "10 кг")

    def test_none_and_empty(self):
        self.assertEqual(_strip_html(None), "")
        self.assertEqual(_strip_html(""), "")


class AssignerNotifiedTest(unittest.TestCase):
    def test_none_recipients_means_not_notified(self):
        # Planfix отдаёт recipients=null, когда комментарий никого не уведомляет
        self.assertFalse(assigner_notified(None, "user:16"))

    def test_assigner_user_notified(self):
        rec = {"users": [{"id": "user:16"}, {"id": "user:20"}], "roles": []}
        self.assertTrue(assigner_notified(rec, "user:16"))

    def test_assigner_role_notified(self):
        rec = {"users": [], "roles": ["assigner"]}
        self.assertTrue(assigner_notified(rec, "user:16"))

    def test_roles_as_space_string(self):
        rec = {"users": "", "roles": "auditor assigner"}
        self.assertTrue(assigner_notified(rec, None))

    def test_users_list_without_roles_key(self):
        # боевой формат Planfix: roles может отсутствовать
        rec = {"users": [{"id": "user:16", "name": "Иван"}], "groups": []}
        self.assertTrue(assigner_notified(rec, "user:16"))

    def test_other_users_only(self):
        rec = {"users": [{"id": "user:20"}], "roles": ["assignee"]}
        self.assertFalse(assigner_notified(rec, "user:16"))

    def test_empty_recipients(self):
        self.assertFalse(assigner_notified({"users": [], "roles": []}, "user:16"))

    def test_unknown_assigner_and_no_role(self):
        self.assertFalse(assigner_notified({"users": [{"id": "user:20"}], "roles": []}, None))


class FakePF:
    def __init__(self, comments, info):
        self._comments = comments
        self._info = info

    async def list_comments(self, task_id):
        return self._comments

    async def get_task_status_info(self, task_id):
        return self._info


class FakeTM:
    def __init__(self):
        self.sent = []

    async def send(self, text, **kwargs):
        self.sent.append((text, kwargs))
        return 1


class PollerFilterTest(unittest.TestCase):
    """Комментарий без уведомления постановщика в Телемост не уходит."""

    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        self.store = Store(path)
        self.addCleanup(self.store._conn.close)

    def _binding(self, task_id=1):
        return TaskBinding(task_id=task_id, user_login="ivan@infars.ru", thread_id=10)

    def _run(self, poller, binding):
        asyncio.run(poller._sync_task(binding))

    def test_comment_without_assigner_notification_skipped(self):
        self.store.set_task_status(1, "В работе")
        comments = [
            {"id": 101, "description": "Внутренняя заметка без постановщика",
             "owner": {"name": "Ольга"},
             "recipients": {"users": [{"id": "user:20"}], "roles": ["assignee"]}},
        ]
        poller = PlanfixPoller(self.store, FakePF(comments, {"id": 1, "name": "В работе", "is_active": True, "assigner": "user:16"}), FakeTM())
        self._run(poller, self._binding())
        self.assertEqual(poller._tm.sent, [])

    def test_comment_notifying_assigner_goes_to_telemost(self):
        self.store.set_task_status(1, "В работе")
        comments = [
            {"id": 101, "description": "Ответ постановщику",
             "owner": {"name": "Ольга"},
             "recipients": {"users": [{"id": "user:16"}], "roles": []}},
        ]
        poller = PlanfixPoller(self.store, FakePF(comments, {"id": 1, "name": "В работе", "is_active": True, "assigner": "user:16"}), FakeTM())
        self._run(poller, self._binding())
        self.assertEqual(len(poller._tm.sent), 1)
        text, kwargs = poller._tm.sent[0]
        self.assertIn("Ответ постановщику", text)
        self.assertEqual(kwargs, {"login": "ivan@infars.ru", "thread_id": 10})

    def test_comment_with_role_assigner_goes_to_telemost(self):
        self.store.set_task_status(1, "В работе")
        comments = [
            {"id": 101, "description": "Ответ",
             "owner": {"name": "Ольга"},
             "recipients": {"users": "", "roles": "assigner"}},
        ]
        poller = PlanfixPoller(self.store, FakePF(comments, {"id": 1, "name": "В работе", "is_active": True, "assigner": "user:16"}), FakeTM())
        self._run(poller, self._binding())
        self.assertEqual(len(poller._tm.sent), 1)

    def test_missing_recipients_skipped(self):
        # Planfix отдаёт recipients=null, когда никого не уведомили — не дублируем
        self.store.set_task_status(1, "В работе")
        comments = [
            {"id": 101, "description": "Комментарий без уведомлений",
             "owner": {"name": "Ольга"}},
        ]
        poller = PlanfixPoller(self.store, FakePF(comments, {"id": 1, "name": "В работе", "is_active": True, "assigner": "user:16"}), FakeTM())
        self._run(poller, self._binding())
        self.assertEqual(poller._tm.sent, [])

    def test_own_telemost_comment_still_skipped(self):
        self.store.set_task_status(1, "В работе")
        comments = [
            {"id": 101, "description": "[Телемост] Иван: спасибо",
             "owner": {"name": "Иван"},
             "recipients": {"users": [{"id": "user:16"}], "roles": []}},
        ]
        poller = PlanfixPoller(self.store, FakePF(comments, {"id": 1, "name": "В работе", "is_active": True, "assigner": "user:16"}), FakeTM())
        self._run(poller, self._binding())
        self.assertEqual(poller._tm.sent, [])

    def test_status_change_posted_before_new_comments(self):
        """Принял задачу, потом написал комментарий — в Телемосте тот же порядок."""
        self.store.set_task_status(1, "Новая")
        comments = [
            {"id": 101, "description": "пф - телемост",
             "owner": {"name": "Валентин"},
             "recipients": {"users": [{"id": "user:16"}], "groups": []}},
        ]
        pf = FakePF(comments, {"id": 2, "name": "В работе", "is_active": True, "assigner": "user:16"})
        poller = PlanfixPoller(self.store, pf, FakeTM())
        self._run(poller, self._binding())
        texts = [t for t, _ in poller._tm.sent]
        self.assertEqual(texts, [
            "📋 Статус задачи: В работе",
            "💬 Валентин:\nпф - телемост",
        ])

    def test_no_status_message_without_change(self):
        self.store.set_task_status(1, "В работе")
        comments = [
            {"id": 101, "description": "просто комментарий",
             "owner": {"name": "Валентин"},
             "recipients": {"users": [{"id": "user:16"}], "groups": []}},
        ]
        pf = FakePF(comments, {"id": 2, "name": "В работе", "is_active": True, "assigner": "user:16"})
        poller = PlanfixPoller(self.store, pf, FakeTM())
        self._run(poller, self._binding())
        texts = [t for t, _ in poller._tm.sent]
        self.assertEqual(texts, ["💬 Валентин:\nпросто комментарий"])


if __name__ == "__main__":
    unittest.main()
