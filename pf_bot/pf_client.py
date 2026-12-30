import asyncio
import time
from typing import Any, Dict, List, Optional

import aiohttp
from loguru import logger


def _recipient_ids(value: Any) -> set:
    """ids из произвольного представления списка получателей Planfix (строка/список/объекты)."""
    ids = set()
    if not value:
        return ids
    if isinstance(value, str):
        return {v for v in value.split() if v}
    if isinstance(value, dict):
        value = [value]
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                if item:
                    ids.add(item)
            elif isinstance(item, dict):
                i = item.get("id")
                if i:
                    ids.add(str(i))
    return ids


def assigner_notified(recipients: Any, assigner_id: Optional[str]) -> bool:
    """Уведомлён ли постановщик задачи: напрямую (его id) или через роль assigner.

    Planfix возвращает recipients=null, когда комментарий никого не уведомляет
    (проверено на боевом аккаунте), — такой комментарий в Телемост не уходит.
    """
    if recipients is None:
        return False
    if isinstance(recipients, dict):
        users = _recipient_ids(recipients.get("users"))
        roles = _recipient_ids(recipients.get("roles"))
    else:
        # плоский список/строка: роли от пользователей неотличимы
        users, roles = _recipient_ids(recipients), set()
    if "assigner" in roles:
        return True
    if assigner_id and str(assigner_id) in users:
        return True
    return False


class PlanfixClient:
    """Клиент Planfix REST API (только платные/премиум аккаунты)."""
    def __init__(self, base_url: str, token: str):
        self._base = base_url.rstrip("/")
        self._session = aiohttp.ClientSession(
            headers={"Authorization": f"Bearer {token}"}
        )
        self._users_by_email: Dict[str, str] = {}
        self._users_by_name: Dict[str, str] = {}
        self._user_first_name: Dict[str, str] = {}
        self._users_loaded_at: float = 0.0

    @property
    def users_loaded(self) -> bool:
        return bool(self._users_by_email)

    @property
    def users_cache_age(self) -> float:
        return time.monotonic() - self._users_loaded_at if self._users_loaded_at else float("inf")

    async def close(self) -> None:
        await self._session.close()

    async def _load_users_once(self) -> bool:
        """Один полный проход загрузки кэша.

        Возвращает True только если пагинация прошла до конца и список непустой —
        неполный кэш не коммитим, иначе часть сотрудников не сможет стать постановщиком.
        """
        by_email: Dict[str, str] = {}
        by_name: Dict[str, str] = {}
        first_name: Dict[str, str] = {}
        offset = 0
        complete = False
        while True:
            data = None
            for attempt in range(3):
                data = await self._request(
                    "POST", "/user/list", {"offset": offset, "pageSize": 100, "fields": "id,name,email"}
                )
                if data:
                    break
                logger.warning("user/list offset={} недоступен, попытка {}", offset, attempt + 1)
                await asyncio.sleep(2)
            if not data:
                break
            users = data.get("users", [])
            for u in users:
                uid = u.get("id")
                if uid is None:
                    continue
                uid = uid if isinstance(uid, str) else f"user:{uid}"
                name = str(u.get("name") or "").strip()
                if u.get("email"):
                    by_email[str(u["email"]).strip().lower()] = uid
                if name:
                    by_name[name.lower()] = uid
                    first_name[uid] = name.split()[0].lower()
            if len(users) < 100:
                complete = True
                break
            offset += 100
        if not complete or not by_email:
            return False
        self._users_by_email = by_email
        self._users_by_name = by_name
        self._user_first_name = first_name
        self._users_loaded_at = time.monotonic()
        logger.info("Загружено сотрудников Planfix: {}", len(self._users_by_name))
        return True

    async def load_users(self) -> None:
        """Кэш сотрудников: email/ФИО -> id вида user:N (для определения постановщика).

        При неудаче повторяет загрузку с паузой — пустой кэш означал бы, что
        все задачи создаются от служебного постановщика вместо автора.
        """
        for round_ in range(10):
            if await self._load_users_once():
                return
            logger.warning("Кэш сотрудников пуст (раунд {}), повтор через 15 с", round_ + 1)
            await asyncio.sleep(15)
        logger.error("Не удалось загрузить сотрудников Planfix, постановщик будет служебный")

    async def users_refresher(self, interval: int = 86400) -> None:
        """Фоновое обновление кэша сотрудников (раз в сутки; подхватывает новых сотрудников и смену почт)."""
        while True:
            await asyncio.sleep(interval)
            try:
                await self.load_users()
            except Exception as e:
                logger.warning("Обновление кэша сотрудников: {}", e)

    def find_user_id(self, *, email: str = "", name: str = "") -> Optional[str]:
        """Сопоставление сотрудника: точная почта -> точное имя -> префикс почты + имя."""
        e = email.strip().lower()
        if e:
            uid = self._users_by_email.get(e)
            if uid:
                return uid
        n = name.strip().lower()
        if n:
            uid = self._users_by_name.get(n)
            if uid:
                return uid
        local = e.split("@", 1)[0] if "@" in e else e
        if len(local) >= 5:
            cands = []
            for em, uid in self._users_by_email.items():
                em_local = em.split("@", 1)[0]
                if em_local.startswith(local) or local.startswith(em_local):
                    if uid not in cands:
                        cands.append(uid)
            if len(cands) == 1:
                return cands[0]
            first = n.split()[0] if n else ""
            if first and len(cands) > 1:
                matched = [uid for uid in cands if self._user_first_name.get(uid) == first]
                if len(matched) == 1:
                    return matched[0]
        return None

    async def _request(
        self, method: str, path: str, payload: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        try:
            # GET с телом ломает Planfix: он игнорирует fields и возвращает только id
            kwargs: Dict[str, Any] = {}
            if method.upper() != "GET":
                kwargs["json"] = payload or {}
            async with self._session.request(
                method, f"{self._base}{path}", **kwargs
            ) as resp:
                body = await resp.text()
                if not (200 <= resp.status < 300):
                    logger.error("Planfix {} {}: {} {}", method, path, resp.status, body)
                    return None
                import json

                return json.loads(body) if body else {}
        except Exception as e:
            logger.exception("Planfix {} {}: {}", method, path, e)
            return None

    @staticmethod
    def _users(ids: List[str]) -> List[Dict[str, str]]:
        return [{"id": i} for i in ids]

    async def create_task(
        self,
        *,
        name: str,
        description: str,
        template_id: Optional[int] = None,
        project_id: Optional[int] = None,
        process_id: Optional[int] = None,
        assigner: Optional[str] = None,
        custom_fields: Optional[List[Dict[str, Any]]] = None,
        assignees: Optional[List[str]] = None,
        participants: Optional[List[str]] = None,
    ) -> Optional[int]:
        payload: Dict[str, Any] = {"name": name, "description": description}
        if project_id:
            payload["project"] = {"id": project_id}
        if template_id:
            payload["template"] = {"id": template_id}
        if process_id:
            payload["processId"] = process_id
        if assigner:
            payload["assigner"] = {"id": assigner}
        if custom_fields:
            payload["customFieldData"] = custom_fields
        if assignees:
            payload["assignees"] = {"users": self._users(assignees)}
        if participants:
            payload["participants"] = {"users": self._users(participants)}

        for attempt in range(3):
            data = await self._request("POST", "/task/", payload)
            if data:
                task_id = data.get("id")
                if task_id is None and isinstance(data.get("task"), dict):
                    task_id = data["task"].get("id")
                if isinstance(task_id, int):
                    return task_id
            logger.warning("create_task: попытка {} не удалась", attempt + 1)
            await asyncio.sleep(3 * (attempt + 1))
        return None

    async def add_comment(
        self,
        task_id: int,
        text: str,
        owner: Optional[str] = None,
        notify_assignee: bool = False,
    ) -> bool:
        """Комментарий в задачу.

        owner — автор (например user:16 «PlanFix System»), по умолчанию —
        владелец токена. notify_assignee — уведомить исполнителей задачи.
        """
        payload: Dict[str, Any] = {"description": text}
        if owner:
            payload["owner"] = {"id": owner}
        if notify_assignee:
            payload["recipients"] = {"roles": ["assignee"]}
        last_err = None
        for attempt in range(3):
            try:
                data = await self._request(
                    "POST", f"/task/{task_id}/comments/", payload
                )
                if data is not None:
                    return True
            except Exception as e:  # noqa: BLE001
                last_err = e
            logger.warning("add_comment {}: попытка {} не удалась: {}", task_id, attempt + 1, last_err)
            await asyncio.sleep(2 * (attempt + 1))
        return False

    async def get_task_status_info(self, task_id: int) -> Optional[Dict[str, Any]]:
        """Статус задачи: {"id", "name", "is_active", "assigner"} (isActive из Planfix)."""
        data = await self._request("GET", f"/task/{task_id}?fields=status,assigner")
        if not data:
            return None
        t = data.get("task", data)
        assigner = t.get("assigner")
        assigner_id = assigner.get("id") if isinstance(assigner, dict) else None
        status = t.get("status")
        if isinstance(status, dict):
            return {
                "id": status.get("id"),
                "name": status.get("name") or str(status.get("id")),
                "is_active": bool(status.get("isActive")),
                "assigner": assigner_id,
            }
        if isinstance(status, str):
            return {"id": None, "name": status, "is_active": True, "assigner": assigner_id}
        return None

    async def set_task_status(self, task_id: int, status_id: int) -> bool:
        for attempt in range(3):
            data = await self._request(
                "POST", f"/task/{task_id}", {"status": {"id": status_id}}
            )
            if data is not None:
                return True
            logger.warning("set_task_status {} -> {}: попытка {} не удалась",
                           task_id, status_id, attempt + 1)
            await asyncio.sleep(2 * (attempt + 1))
        return False

    async def list_comments(self, task_id: int) -> Optional[List[Dict[str, Any]]]:
        data = await self._request("POST", f"/task/{task_id}/comments/list", {
            "offset": 0,
            "pageSize": 50,
            "fields": "id,description,owner,dateTime,recipients",
            "typeList": "Comments",
            "resultOrder": [{"field": "dateTime", "direction": "Desc"}, {"field": "id", "direction": "Desc"}],
        })
        if not data:
            return None
        return data.get("comments", [])

    async def get_comment_recipients(self, comment_id: Any) -> Optional[Any]:
        """Поле recipients комментария (кто уведомлён) или None при ошибке."""
        cid = str(comment_id).strip()
        if not cid.isdigit():
            return None
        data = await self._request("GET", f"/comment/{cid}?fields=recipients")
        if not data:
            return None
        c = data.get("comment", data)
        if not isinstance(c, dict):
            return None
        return c.get("recipients")

    async def get_task_status(self, task_id: int) -> Optional[str]:
        data = await self._request("GET", f"/task/{task_id}?fields=status")
        if not data:
            return None
        t = data.get("task", data)
        status = t.get("status")
        if isinstance(status, dict):
            return status.get("name") or str(status.get("id"))
        return status if isinstance(status, str) else None
