from typing import Any, Dict, List, Optional

import aiohttp
from loguru import logger

BASE_URL = "https://botapi.messenger.yandex.net/bot/v1"


class TelemostClient:
    """Тонкий клиент Bot API Телемоста: отправка сообщений в чат/тред.

    Используется для обратного канала (Planfix -> тред). Для диалога с
    пользователем задействован yandex_bot_client (см. dialog.py).
    """

    def __init__(self, token: str):
        self._session = aiohttp.ClientSession(
            headers={"Authorization": f"OAuth {token}"}
        )

    async def close(self) -> None:
        await self._session.close()

    async def send(
        self,
        text: str,
        *,
        login: Optional[str] = None,
        chat_id: Optional[str] = None,
        thread_id: Optional[int] = None,
        reply_message_id: Optional[int] = None,
        disable_notification: bool = False,
    ) -> Optional[int]:
        payload: Dict[str, Any] = {"text": text}
        if login:
            payload["login"] = login
        elif chat_id:
            payload["chat_id"] = chat_id
        else:
            raise ValueError("Нужен login или chat_id")
        if thread_id:
            payload["thread_id"] = thread_id
        if reply_message_id:
            payload["reply_message_id"] = reply_message_id
        if disable_notification:
            payload["disable_notification"] = True

        try:
            async with self._session.post(
                f"{BASE_URL}/messages/sendText", json=payload
            ) as resp:
                body = await resp.text()
                if resp.status != 200:
                    logger.error("Telemost send {}: {}", resp.status, body)
                    return None
                data = await resp.json(content_type=None)
                mid = data.get("message_id")
                return mid if isinstance(mid, int) else None
        except Exception as e:
            logger.exception("Telemost send: {}", e)
            return None

    async def post_to_thread(self, chat_id: str, thread_id: int, text: str) -> Optional[int]:
        return await self.send(text, chat_id=chat_id, thread_id=thread_id)

    async def list_chats(self) -> Optional[List[Dict[str, Any]]]:
        """Чаты бота (GET /chats/get/) — для поиска служебных чатов по имени."""
        try:
            async with self._session.get(f"{BASE_URL}/chats/get/") as resp:
                body = await resp.text()
                if resp.status != 200:
                    logger.error("Telemost list_chats {}: {}", resp.status, body)
                    return None
                data = await resp.json(content_type=None)
                if isinstance(data, list):
                    return data
                if isinstance(data, dict):
                    # ответ вида {"ok": true, "data": [...]}
                    return data.get("chats") or data.get("data") or []
        except Exception as e:
            logger.exception("Telemost list_chats: {}", e)
        return None

    async def create_chat(self, name: str, description: str, logins: List[str]) -> Optional[Dict[str, Any]]:
        """Создаёт групповой чат с участниками; бот становится администратором.

        Чат создаётся публичным — в ответе приходит invite_link для перехода
        прямо в чат (кнопки-ссылки в «Моих обращениях»). Возвращает
        {"chat_id": ..., "invite_link": ...} или None.
        """
        payload: Dict[str, Any] = {
            "name": name[:200],
            "description": description[:500],
            "members": [{"login": l} for l in logins],
            "public": True,
        }
        try:
            async with self._session.post(f"{BASE_URL}/chats/create/", json=payload) as resp:
                body = await resp.text()
                if resp.status != 200:
                    logger.error("Telemost create_chat {}: {}", resp.status, body)
                    return None
                data = await resp.json(content_type=None)
                cid = data.get("chat_id")
                if not isinstance(cid, str):
                    return None
                link = data.get("invite_link")
                return {"chat_id": cid, "invite_link": link if isinstance(link, str) else None}
        except Exception as e:
            logger.exception("Telemost create_chat: {}", e)
            return None
