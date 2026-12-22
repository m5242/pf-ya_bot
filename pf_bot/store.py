import sqlite3
import threading
from dataclasses import dataclass
from typing import Optional


@dataclass
class TaskBinding:
    task_id: int
    user_login: str
    thread_id: int  # id сообщения-заголовка треда в личном чате пользователя


class Store:
    """SQLite: связи задач Planfix с тредами Телемоста.

    Треды персональные: у каждого пользователя в личном чате с ботом
    по треду на категорию.
    """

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

    def bind_task(self, task_id: int, user_login: str, thread_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO task_binding (task_id, user_login, thread_id) VALUES (?, ?, ?)",
                (task_id, user_login, thread_id),
            )
            self._conn.execute(
                "INSERT OR REPLACE INTO thread_last_task (user_login, thread_id, task_id) VALUES (?, ?, ?)",
                (user_login, thread_id, task_id),
            )
            self._conn.commit()

    def bind_message(self, user_login: str, message_id: int, task_id: int) -> None:
        """Привязка конкретного сообщения треда к задаче (thread_id в ответах бывает = id родителя)."""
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

    def all_bindings(self) -> List[TaskBinding]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, user_login, thread_id FROM task_binding"
            ).fetchall()
        return [TaskBinding(task_id=r[0], user_login=r[1], thread_id=r[2]) for r in rows]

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

    def get_binding(self, task_id: int) -> Optional[TaskBinding]:
        with self._lock:
            row = self._conn.execute(
                "SELECT task_id, user_login, thread_id FROM task_binding WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if not row:
            return None
        return TaskBinding(task_id=row[0], user_login=row[1], thread_id=row[2])

    def task_by_thread(self, user_login: str, thread_id: int) -> Optional[int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT task_id FROM thread_last_task WHERE user_login = ? AND thread_id = ?",
                (user_login, thread_id),
            ).fetchone()
        return row[0] if row else None
