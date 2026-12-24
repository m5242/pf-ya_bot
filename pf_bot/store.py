import sqlite3
import threading
from dataclasses import dataclass
from typing import List, Optional


@dataclass
class TaskBinding:
    task_id: int
    user_login: str
    thread_id: int  # id сообщения-заголовка треда в личном чате пользователя
    title: str = ""
    chat_id: Optional[str] = None  # отдельный чат обращения (если создан)
    closed_at: Optional[int] = None  # когда обращение завершилось (NULL = открыто)
    reopen_until: Optional[int] = None  # авто-закрытие после комментария по закрытой задаче
    chat_url: Optional[str] = None  # invite_link чата обращения (переход из «Моих обращений»)


class Store:
    """SQLite: связи задач Planfix с чатами/тредами Телемоста."""

    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS user_thread (
                user_login  TEXT NOT NULL,
                cat_key     TEXT NOT NULL,
                thread_id   INTEGER NOT NULL,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_login, cat_key)
            );
            CREATE TABLE IF NOT EXISTS task_binding (
                task_id     INTEGER PRIMARY KEY,
                user_login  TEXT NOT NULL,
                thread_id   INTEGER NOT NULL,
                title       TEXT NOT NULL DEFAULT '',
                chat_id     TEXT,
                created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS thread_last_task (
                user_login TEXT NOT NULL,
                thread_id  INTEGER NOT NULL,
                task_id    INTEGER NOT NULL,
                PRIMARY KEY (user_login, thread_id)
            );
            CREATE TABLE IF NOT EXISTS message_task (
                user_login TEXT NOT NULL,
                message_id INTEGER NOT NULL,
                task_id    INTEGER NOT NULL,
                PRIMARY KEY (user_login, message_id)
            );
            CREATE TABLE IF NOT EXISTS chat_task (
                chat_id    TEXT PRIMARY KEY,
                user_login TEXT NOT NULL,
                task_id    INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS seen_comment (
                task_id    INTEGER NOT NULL,
                comment_id INTEGER NOT NULL,
                PRIMARY KEY (task_id, comment_id)
            );
            CREATE TABLE IF NOT EXISTS task_status (
                task_id INTEGER PRIMARY KEY,
                status  TEXT NOT NULL
            );
            """
        )
        # миграции для баз, созданных ранними версиями
        for stmt in (
            "ALTER TABLE task_binding ADD COLUMN title TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE task_binding ADD COLUMN chat_id TEXT",
            "ALTER TABLE task_binding ADD COLUMN closed_at INTEGER",
            "ALTER TABLE task_binding ADD COLUMN reopen_until INTEGER",
            "ALTER TABLE task_binding ADD COLUMN chat_url TEXT",
        ):
            try:
                self._conn.execute(stmt)
            except sqlite3.OperationalError:
                pass
        self._conn.commit()

    # --- треды пользователей ---

    def get_user_thread(self, user_login: str, cat_key: str) -> Optional[int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT thread_id FROM user_thread WHERE user_login = ? AND cat_key = ?",
                (user_login, cat_key),
            ).fetchone()
        return row[0] if row else None

    def set_user_thread(self, user_login: str, cat_key: str, thread_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO user_thread (user_login, cat_key, thread_id) VALUES (?, ?, ?)",
                (user_login, cat_key, thread_id),
            )
            self._conn.commit()

    # --- задачи ---

    def bind_task(
        self,
        task_id: int,
        user_login: str,
        thread_id: int,
        title: str = "",
        chat_id: Optional[str] = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO task_binding (task_id, user_login, thread_id, title, chat_id)"
                " VALUES (?, ?, ?, ?, ?)",
                (task_id, user_login, thread_id, title, chat_id),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO thread_last_task (user_login, thread_id, task_id) VALUES (?, ?, ?)",
                (user_login, thread_id, task_id),
            )
            self._conn.commit()

    def set_binding_chat(self, task_id: int, chat_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE task_binding SET chat_id = ? WHERE task_id = ?", (chat_id, task_id)
            )
            self._conn.commit()

    def get_binding(self, task_id: int) -> Optional[TaskBinding]:
        with self._lock:
            row = self._conn.execute(
                "SELECT task_id, user_login, thread_id, title, chat_id, closed_at, reopen_until, chat_url"
                " FROM task_binding WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if not row:
            return None
        return TaskBinding(
            task_id=row[0], user_login=row[1], thread_id=row[2], title=row[3],
            chat_id=row[4], closed_at=row[5], reopen_until=row[6], chat_url=row[7])

    def bindings_by_login(self, user_login: str) -> List[TaskBinding]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, user_login, thread_id, title, chat_id, closed_at, reopen_until, chat_url"
                " FROM task_binding WHERE user_login = ? ORDER BY task_id DESC LIMIT 20",
                (user_login,),
            ).fetchall()
        return [TaskBinding(
            task_id=r[0], user_login=r[1], thread_id=r[2], title=r[3],
            chat_id=r[4], closed_at=r[5], reopen_until=r[6], chat_url=r[7]) for r in rows]

    def open_bindings_by_login(self, user_login: str) -> List[TaskBinding]:
        """Открытые (незавершённые) обращения — для выбора, куда добавить сообщение."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, user_login, thread_id, title, chat_id, closed_at, reopen_until, chat_url"
                " FROM task_binding WHERE user_login = ? AND closed_at IS NULL"
                " ORDER BY task_id DESC LIMIT 20",
                (user_login,),
            ).fetchall()
        return [TaskBinding(
            task_id=r[0], user_login=r[1], thread_id=r[2], title=r[3],
            chat_id=r[4], closed_at=r[5], reopen_until=r[6], chat_url=r[7]) for r in rows]

    def set_binding_closed(self, task_id: int, closed_at: Optional[int]) -> None:
        """NULL = обращение открыто; иначе unix-time завершения."""
        with self._lock:
            self._conn.execute(
                "UPDATE task_binding SET closed_at = ? WHERE task_id = ?",
                (closed_at, task_id),
            )
            self._conn.commit()

    def set_binding_chat_url(self, task_id: int, chat_url: Optional[str]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE task_binding SET chat_url = ? WHERE task_id = ?",
                (chat_url, task_id),
            )
            self._conn.commit()

    def set_binding_reopen(self, task_id: int, reopen_until: Optional[int]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE task_binding SET reopen_until = ? WHERE task_id = ?",
                (reopen_until, task_id),
            )
            self._conn.commit()

    def bindings_pending_close(self) -> List[TaskBinding]:
        """Обращения с истёкшим reopen_until — пора автоматически закрыть."""
        import time
        now = int(time.time())
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, user_login, thread_id, title, chat_id, closed_at, reopen_until, chat_url"
                " FROM task_binding WHERE closed_at IS NULL AND reopen_until IS NOT NULL"
                " AND reopen_until <= ?",
                (now,),
            ).fetchall()
        return [TaskBinding(
            task_id=r[0], user_login=r[1], thread_id=r[2], title=r[3],
            chat_id=r[4], closed_at=r[5], reopen_until=r[6], chat_url=r[7]) for r in rows]

    def bind_message(self, user_login: str, message_id: int, task_id: int) -> None:
        """Привязка конкретного сообщения треда к задаче."""
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO message_task (user_login, message_id, task_id) VALUES (?, ?, ?)",
                (user_login, message_id, task_id),
            )
            self._conn.commit()

    def task_by_message(self, user_login: str, message_id: int) -> Optional[int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT task_id FROM message_task WHERE user_login = ? AND message_id = ?",
                (user_login, message_id),
            ).fetchone()
            if row:
                return row[0]
            row = self._conn.execute(
                "SELECT task_id FROM thread_last_task WHERE user_login = ? AND thread_id = ?",
                (user_login, message_id),
            ).fetchone()
        return row[0] if row else None

    # --- чаты обращений ---

    def bind_chat(self, chat_id: str, user_login: str, task_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO chat_task (chat_id, user_login, task_id) VALUES (?, ?, ?)",
                (chat_id, user_login, task_id),
            )
            self._conn.commit()

    def task_by_chat(self, chat_id: str) -> Optional[int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT task_id FROM chat_task WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        return row[0] if row else None

    def all_bindings(self) -> List[TaskBinding]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, user_login, thread_id, title, chat_id, closed_at, reopen_until, chat_url"
                " FROM task_binding"
            ).fetchall()
        return [TaskBinding(
            task_id=r[0], user_login=r[1], thread_id=r[2], title=r[3],
            chat_id=r[4], closed_at=r[5], reopen_until=r[6], chat_url=r[7]) for r in rows]

    # --- статусы и комментарии (поллер) ---

    def get_task_status(self, task_id: int) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT status FROM task_status WHERE task_id = ?", (task_id,)
            ).fetchone()
        return row[0] if row else None

    def set_task_status(self, task_id: int, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO task_status (task_id, status) VALUES (?, ?)",
                (task_id, status),
            )
            self._conn.commit()

    def is_comment_seen(self, task_id: int, comment_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM seen_comment WHERE task_id = ? AND comment_id = ?",
                (task_id, comment_id),
            ).fetchone()
        return row is not None

    def mark_comment_seen(self, task_id: int, comment_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO seen_comment (task_id, comment_id) VALUES (?, ?)",
                (task_id, comment_id),
            )
            self._conn.commit()
