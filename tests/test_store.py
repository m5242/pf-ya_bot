import os
import tempfile
import unittest

from pf_bot.store import Store


class StoreTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.store = Store(self.path)

    def tearDown(self):
        self.store._conn.close()
        os.unlink(self.path)

    def test_user_thread_roundtrip(self):
        self.assertIsNone(self.store.get_user_thread("ivan@infars.ru", "it"))
        self.store.set_user_thread("ivan@infars.ru", "it", 111)
        self.store.set_user_thread("ivan@infars.ru", "hr", 222)
        self.assertEqual(self.store.get_user_thread("ivan@infars.ru", "it"), 111)
        self.assertEqual(self.store.get_user_thread("ivan@infars.ru", "hr"), 222)
        # перезапись треда категории
        self.store.set_user_thread("ivan@infars.ru", "it", 333)
        self.assertEqual(self.store.get_user_thread("ivan@infars.ru", "it"), 333)

    def test_bind_task_and_last_task(self):
        self.store.bind_task(1001, "ivan@infars.ru", 111, title="Не работает почта")
        binding = self.store.get_binding(1001)
        self.assertEqual(binding.user_login, "ivan@infars.ru")
        self.assertEqual(binding.thread_id, 111)
        self.assertEqual(binding.title, "Не работает почта")
        self.assertIsNone(binding.closed_at)
        # task_by_message находит задачу по id треда (фолбэк thread_last_task)
        self.assertEqual(self.store.task_by_message("ivan@infars.ru", 111), 1001)
        # привязка конкретного сообщения треда перекрывает последнюю задачу
        self.store.bind_task(1002, "ivan@infars.ru", 111, title="Принтер")
        self.store.bind_message("ivan@infars.ru", 555, 1001)
        self.assertEqual(self.store.task_by_message("ivan@infars.ru", 555), 1001)
        self.assertEqual(self.store.task_by_message("ivan@infars.ru", 111), 1002)

    def test_open_bindings_and_close(self):
        self.store.bind_task(1, "ivan@infars.ru", 10, title="а")
        self.store.bind_task(2, "ivan@infars.ru", 10, title="б")
        self.store.bind_task(3, "petr@infars.ru", 20, title="чужое")
        self.store.set_binding_closed(2, 1730000000)
        opened = self.store.open_bindings_by_login("ivan@infars.ru")
        self.assertEqual([b.task_id for b in opened], [1])
        self.assertEqual(len(self.store.bindings_by_login("ivan@infars.ru")), 2)
        # повторное открытие
        self.store.set_binding_closed(2, None)
        self.assertEqual(len(self.store.open_bindings_by_login("ivan@infars.ru")), 2)

    def test_pending_close(self):
        self.store.bind_task(1, "ivan@infars.ru", 10)
        self.store.set_binding_reopen(1, 1)  # в прошлом — пора закрывать
        self.store.bind_task(2, "ivan@infars.ru", 10)
        self.store.set_binding_reopen(2, 2**31)  # ещё не время
        pending = self.store.bindings_pending_close()
        self.assertEqual([b.task_id for b in pending], [1])

    def test_chat_binding(self):
        self.store.bind_task(1, "ivan@infars.ru", 10)
        self.store.bind_chat("chat-42", "ivan@infars.ru", 1)
        self.assertEqual(self.store.task_by_chat("chat-42"), 1)
        self.assertIsNone(self.store.task_by_chat("chat-unknown"))
        self.store.set_binding_chat_url(1, "https://t.yandex.ru/xxx")
        self.assertEqual(self.store.get_binding(1).chat_url, "https://t.yandex.ru/xxx")

    def test_comment_dedup_and_status(self):
        self.assertFalse(self.store.is_comment_seen(1, 100))
        self.store.mark_comment_seen(1, 100)
        self.assertTrue(self.store.is_comment_seen(1, 100))
        # повторная маркировка не падает (INSERT OR IGNORE)
        self.store.mark_comment_seen(1, 100)
        self.assertIsNone(self.store.get_task_status(1))
        self.store.set_task_status(1, "В работе")
        self.assertEqual(self.store.get_task_status(1), "В работе")

    def test_migrations_on_old_db(self):
        """Старая база без новых колонок дожна догнаться миграциями."""
        import sqlite3
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE task_binding (task_id INTEGER PRIMARY KEY, user_login TEXT NOT NULL, thread_id INTEGER NOT NULL)"
        )
        conn.commit()
        conn.close()
        store = Store(path)  # не падает, колонки добавились
        self.addCleanup(store._conn.close)
        store.bind_task(5, "ivan@infars.ru", 10, title="тест", chat_id="c1")
        store.set_binding_closed(5, 123)
        store.set_binding_reopen(5, 456)
        store.set_binding_chat_url(5, "url")
        b = store.get_binding(5)
        self.assertEqual((b.closed_at, b.reopen_until, b.chat_url), (123, 456, "url"))


if __name__ == "__main__":
    unittest.main()
