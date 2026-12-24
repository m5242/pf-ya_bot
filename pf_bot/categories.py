import json
from dataclasses import dataclass
from typing import Dict, List


@dataclass
class SubmenuItem:
    key: int  # ключ записи справочника «Категории задач в поддержку сотрудников ГК»
    title: str


@dataclass
class Category:
    key: str
    title: str
    submenu: List[SubmenuItem]


@dataclass
class Catalog:
    template_id: int  # шаблон «Заявка на поддержку сотрудников ГК»
    problem_field_id: int  # «Категория проблемы»
    title_field_id: int  # «Название проблемы»
    assigner: str  # постановщик по умолчанию (служебный)
    assigner_overrides: Dict[str, str]  # логин Телемоста (lower) -> id постановщика
    work_status_id: int  # статус «В работе» — обращение возвращается в него при новом сообщении
    closed_status_ids: List[int]  # статусы, закрывающие обращение
    categories: Dict[str, Category]

    def find_item(self, cat_key: str, item_key: int) -> SubmenuItem | None:
        cat = self.categories.get(cat_key)
        if not cat:
            return None
        for item in cat.submenu:
            if item.key == item_key:
                return item
        return None


def load_catalog(path: str) -> Catalog:
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    cats: Dict[str, Category] = {}
    for key, c in raw["categories"].items():
        cats[key] = Category(
            key=key,
            title=c["title"],
            submenu=[SubmenuItem(key=int(i["key"]), title=i["title"]) for i in c.get("submenu", [])],
        )
    return Catalog(
        template_id=int(raw["template_id"]),
        problem_field_id=int(raw.get("problem_field_id", 22218)),
        title_field_id=int(raw.get("title_field_id", 25958)),
        assigner=str(raw.get("assigner", "user:16")),
        assigner_overrides={k.lower(): v for k, v in (raw.get("assigner_overrides") or {}).items()},
        work_status_id=int(raw.get("work_status_id", 2)),
        closed_status_ids=[int(i) for i in raw.get("closed_status_ids", [3, 5, 6, 7])],
        categories=cats,
    )
