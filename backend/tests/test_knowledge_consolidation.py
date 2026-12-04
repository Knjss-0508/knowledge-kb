import unittest
from types import SimpleNamespace

from app.models.knowledge import KnowledgeStatus
from app.services.knowledge_consolidation import (
    build_plan,
    knowledge_point_title,
    merge_content,
    suggest_recommended_reply,
    suggest_subtitles,
    suggest_title,
    validate_merge_items,
)


def _item(**overrides):
    values = {
        "id": "A-00001",
        "title": "手机屏幕显示漏液如何判定",
        "subtitles": [],
        "content": {"blocks": [], "recommended_reply": ""},
        "status": KnowledgeStatus.PUBLISHED,
        "knowledge_origin": "business_accumulation",
        "business_type": "self_operated",
        "category_id": "cat-qc-standard",
        "applicable_scenes": [],
        "applicable_categories": ["手机"],
        "applicable_brands": [],
        "applicable_models": [],
        "related_standard_items": [],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class KnowledgeConsolidationTests(unittest.TestCase):
    def test_knowledge_point_title_strips_question_tail(self):
        self.assertEqual(
            knowledge_point_title(
                "手机屏幕显示漏液、外屏碎裂等如何判定"
            ),
            "手机屏幕显示漏液、外屏碎裂",
        )
        self.assertEqual(
            knowledge_point_title("手机屏幕显示漏液怎么核验？"),
            "手机屏幕显示漏液",
        )

    def test_suggest_title_uses_common_knowledge_prefix(self):
        items = [
            _item(title="手机屏幕显示漏液、外屏碎裂等如何判定"),
            _item(title="手机屏幕显示漏液如何判定"),
            _item(title="手机屏幕显示漏液和其中一面不显示如何判定"),
        ]
        self.assertEqual(suggest_title(items), "手机屏幕显示漏液")

    def test_suggest_subtitles_keeps_all_variants_but_not_duplicates(self):
        items = [
            _item(
                title="手机屏幕显示漏液、外屏碎裂等如何判定",
                subtitles=["手机屏幕显示漏液", "外屏碎裂等怎么核验？"],
            ),
            _item(
                title="手机屏幕显示漏液如何判定",
                subtitles=["手机屏幕显示漏液怎么核验？"],
            ),
        ]
        subtitles = suggest_subtitles(items, "手机屏幕显示漏液")
        self.assertIn("手机屏幕显示漏液、外屏碎裂等如何判定", subtitles)
        self.assertIn("手机屏幕显示漏液如何判定", subtitles)
        self.assertIn("外屏碎裂等怎么核验？", subtitles)
        self.assertNotIn("手机屏幕显示漏液", subtitles)
        self.assertEqual(len(subtitles), len(set(subtitles)))

    def test_merge_content_keeps_media_and_adds_supplement_scene(self):
        primary = _item(
            content={
                "blocks": [
                    {"type": "text", "value": "主场景判定。"},
                    {
                        "type": "image",
                        "external_url": "https://example.com/a.jpg",
                    },
                ],
                "recommended_reply": "主回复",
            }
        )
        duplicate = _item(
            id="A-00002",
            title="手机屏幕显示漏液和外屏碎裂如何判定",
            content={
                "blocks": [
                    {"type": "text", "value": "外屏碎裂场景判定。"},
                    {
                        "type": "image",
                        "external_url": "https://example.com/a.jpg",
                    },
                    {
                        "type": "image",
                        "external_url": "https://example.com/b.jpg",
                    },
                ],
                "recommended_reply": "补充回复",
            },
        )
        content = merge_content([primary, duplicate], "唯一回复")
        self.assertEqual(content["recommended_reply"], "唯一回复")
        text_values = [
            block.get("value")
            for block in content["blocks"]
            if block.get("type") == "text"
        ]
        self.assertTrue(
            any(
                "【补充场景：手机屏幕显示漏液和外屏碎裂如何判定】"
                in value
                for value in text_values
            )
        )
        media_urls = [
            block.get("external_url")
            for block in content["blocks"]
            if block.get("type") == "image"
        ]
        self.assertEqual(
            media_urls,
            [
                "https://example.com/a.jpg",
                "https://example.com/b.jpg",
            ],
        )

    def test_recommended_reply_keeps_exactly_one(self):
        items = [
            _item(content={"blocks": [], "recommended_reply": "短回复"}),
            _item(
                id="A-00002",
                content={
                    "blocks": [],
                    "recommended_reply": "这是一条更长、信息更完整的唯一推荐回复。",
                },
            ),
        ]
        self.assertEqual(
            suggest_recommended_reply(items),
            "这是一条更长、信息更完整的唯一推荐回复。",
        )
        self.assertEqual(
            suggest_recommended_reply(items, ""),
            "",
        )

    def test_build_plan_merges_scope_and_keeps_one_title_and_reply(self):
        primary = _item(
            title="手机屏幕显示漏液、外屏碎裂等如何判定",
            subtitles=["手机屏幕显示漏液"],
            applicable_scenes=["标准判定"],
            applicable_categories=["手机"],
            related_standard_items=["标准A"],
            content={
                "blocks": [{"type": "text", "value": "主正文"}],
                "recommended_reply": "主回复",
            },
        )
        duplicate = _item(
            id="A-00002",
            title="手机屏幕显示漏液如何判定",
            applicable_scenes=["标准判定", "屏幕显示"],
            applicable_categories=["手机", "平板电脑"],
            applicable_brands=["Apple"],
            related_standard_items=["标准B"],
            content={
                "blocks": [{"type": "text", "value": "补充正文"}],
                "recommended_reply": "更完整的补充回复",
            },
        )
        plan = build_plan(primary, [duplicate])
        self.assertEqual(plan.title, "手机屏幕显示漏液")
        self.assertIn("手机屏幕显示漏液如何判定", plan.subtitles)
        self.assertNotIn("手机屏幕显示漏液", plan.subtitles)
        self.assertEqual(plan.recommended_reply, "更完整的补充回复")
        self.assertEqual(
            plan.content["recommended_reply"],
            "更完整的补充回复",
        )
        self.assertEqual(plan.applicable_scenes, ["标准判定", "屏幕显示"])
        self.assertEqual(
            plan.applicable_categories,
            ["手机", "平板电脑"],
        )
        self.assertEqual(plan.applicable_brands, ["Apple"])
        self.assertEqual(
            plan.related_standard_items,
            ["标准A", "标准B"],
        )

    def test_validate_allows_published_primary_to_absorb_review_duplicate(self):
        primary = _item(status=KnowledgeStatus.PUBLISHED)
        validate_merge_items(
            primary,
            [_item(id="A-00002", status=KnowledgeStatus.REVIEW)],
        )

    def test_validate_rejects_review_primary_absorbing_published(self):
        primary = _item(status=KnowledgeStatus.REVIEW)
        with self.assertRaisesRegex(ValueError, "待审核主知识不能并入已发布"):
            validate_merge_items(
                primary,
                [_item(id="A-00002", status=KnowledgeStatus.PUBLISHED)],
            )

    def test_validate_rejects_cross_origin_merges(self):
        primary = _item()
        with self.assertRaisesRegex(ValueError, "知识来源"):
            validate_merge_items(
                primary,
                [
                    _item(
                        id="A-00002",
                        knowledge_origin="headquarters_standard",
                    )
                ],
            )


if __name__ == "__main__":
    unittest.main()
