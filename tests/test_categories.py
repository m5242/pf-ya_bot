import json
import os
import tempfile
import unittest

from pf_bot.categories import load_catalog


def write_catalog(tmpdir, raw):
    path = os.path.join(tmpdir, "categories.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(raw, f)
    return path


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.raw = {
            "template_id": 72905,
            "categories": {
                "it": {
                    "title": "Оборудование",
                    "submenu": [{"key": "3", "title": "Проблема с 1С"}],
                }
            },
            "assigner_overrides": {"IVAN@INFARS.RU": "user:99"},
        }

    def test_defaults_applied(self):
        catalog = load_catalog(write_catalog(self.tmpdir, self.raw))
        self.assertEqual(catalog.template_id, 72905)
        self.assertEqual(catalog.problem_field_id, 22218)
        self.assertEqual(catalog.title_field_id, 25958)
        self.assertEqual(catalog.assigner, "user:16")
        self.assertEqual(catalog.work_status_id, 2)
        self.assertEqual(sorted(catalog.closed_status_ids), [3, 5, 6, 7])
        # логины приводятся к нижнему регистру
        self.assertEqual(catalog.assigner_overrides, {"ivan@infars.ru": "user:99"})

    def test_explicit_values(self):
        self.raw.update({
            "problem_field_id": 1,
            "title_field_id": 2,
            "assigner": "user:5",
            "work_status_id": 9,
            "closed_status_ids": [10],
        })
        catalog = load_catalog(write_catalog(self.tmpdir, self.raw))
        self.assertEqual(
            (catalog.problem_field_id, catalog.title_field_id,
             catalog.assigner, catalog.work_status_id, catalog.closed_status_ids),
            (1, 2, "user:5", 9, [10]),
        )

    def test_find_item(self):
        catalog = load_catalog(write_catalog(self.tmpdir, self.raw))
        item = catalog.find_item("it", 3)
        self.assertIsNotNone(item)
        self.assertEqual(item.title, "Проблема с 1С")
        self.assertIsNone(catalog.find_item("it", 999))
        self.assertIsNone(catalog.find_item("unknown", 3))

    def test_real_catalog_file_loads(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        catalog = load_catalog(os.path.join(repo_root, "categories.json"))
        self.assertEqual(catalog.template_id, 72905)
        self.assertEqual(len(catalog.categories), 5)
        for cat in catalog.categories.values():
            self.assertTrue(cat.title)
            self.assertTrue(cat.submenu, cat.key)
            for item in cat.submenu:
                self.assertIsInstance(item.key, int)
                self.assertTrue(item.title)


if __name__ == "__main__":
    unittest.main()
