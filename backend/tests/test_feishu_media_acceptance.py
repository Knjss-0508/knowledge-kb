"""用户提供的 CDN 标记：正文解析及飞书回流保持图文顺序。"""

import unittest

from backend.tests import test_feishu_safety as safety
from app.models.knowledge import Knowledge
from app.services import feishu_sync as sync
from app.services.feishu_media import export_content


IMAGE_URLS = [
    "https://pic1.zhuanstatic.com/zhuanzh/e4037636-5ed0-4642-a320-51c6a3857f98.png",
    "https://pic3.zhuanstatic.com/zhuanzh/9e29c661-5887-4ddd-bea3-1550d3e8f02d.png",
    "https://pic2.zhuanstatic.com/zhuanzh/23529e27-f3f6-442e-818f-ce14f1102fbf.png",
    "https://pic5.zhuanstatic.com/zhuanzh/3ce44068-b8b0-4eae-a063-1e3ea6a22eed.png",
]


def device_model_body(*, markdown=False):
    def image(url):
        return f"[img:[{url}]({url})]" if markdown else f"[img:{url}]"

    return (
        "【标准说明】1.机型即设备的官方名称 "
        "2.勾选机型时以设备实物特征（外观样式、功能配置、处理器型号）相符的机型为准，"
        "如查询（官网/爬虫/公众号）的出厂机型与实物机型不符，需要勾选【设备机况不支持回收】。 "
        "【检测方法】【苹果】实物查看：打开设置-通用-关于本机-型号名称。 "
        + image(IMAGE_URLS[0])
        + " 3.【苹果】：苹果设备可连接验机工具（一根线/验机侠）查看机型。 "
        + image(IMAGE_URLS[1])
        + " 4.出厂信息查询：使用设备的IMEI或SN到对应品牌官网/爬虫/公众号查询出厂机型。 "
        + image(IMAGE_URLS[2]) + " " + image(IMAGE_URLS[3])
        + " 5.通过实物特征（外观样式、功能配置、处理器型号）到官网的产品介绍页进行比对。 "
        "6.各品牌查询出厂信息官网链接：【苹果】：https://checkcoverage.apple.com/cn/zh"
    )


class FeishuMediaParserTests(unittest.TestCase):
    def test_inline_four_images_in_both_supplied_forms(self):
        for markdown in (False, True):
            with self.subTest(markdown=markdown):
                content = sync._content_from_text(device_model_body(markdown=markdown))
                blocks = content["blocks"]
                images = [b for b in blocks if b["type"] == "image"]
                self.assertEqual([b["external_url"] for b in images], IMAGE_URLS)
                self.assertTrue(blocks[0]["value"].startswith("【标准说明】"))
                self.assertIn("https://checkcoverage.apple.com/cn/zh", blocks[-1]["value"])
                self.assertEqual(
                    [b["type"] for b in blocks],
                    ["text", "image", "text", "image", "text", "image", "image", "text"],
                )

    def test_wrapped_video_and_plain_image_keep_order_and_query(self):
        video = "https://cdn.example.com/demo(check).mp4?version=2&token=public"
        text = f"图示[img:{IMAGE_URLS[0]}]操作视频[video:[视频说明]({video})]操作结束"
        content = sync._content_from_text(text)
        self.assertEqual(
            [b["type"] for b in content["blocks"]],
            ["text", "image", "text", "video", "text"],
        )
        self.assertEqual(content["blocks"][3]["external_url"], video)

    def test_unmarked_links_and_invalid_marked_links_stay_text(self):
        text = (
            "[官网](https://checkcoverage.apple.com/cn/zh) "
            "[img:[图片](http://cdn.example.com/a.png)] "
            "[video:[视频](javascript:alert(1))] "
            "[img:[图片](https://user@example.com/a.png)]"
        )
        self.assertEqual(sync._content_from_text(text), {"blocks": [{"type": "text", "value": text}]})

    def test_exported_wrapped_markers_reimport_without_losing_media_or_text(self):
        first = sync._content_from_text(device_model_body(markdown=True))
        exported = export_content(None, first)
        second = sync._content_from_text(exported)
        self.assertEqual(
            [b["external_url"] for b in second["blocks"] if b["type"] == "image"],
            IMAGE_URLS,
        )
        for phrase in ("设备机况不支持回收", "一根线/验机侠", "出厂信息", "https://checkcoverage.apple.com/cn/zh"):
            self.assertIn(phrase, exported)


class FeishuMediaFlowTests(unittest.TestCase):
    def setUp(self):
        self.fixture = safety.FeishuSafetyTests()
        self.fixture.setUp()
        self.db, self.source, self.fake = self.fixture.db, self.fixture.source, self.fixture.fake
        self.addCleanup(self.fixture.tearDown)

    def test_formal_import_keeps_raw_snapshot_and_four_renderable_images(self):
        body = device_model_body(markdown=True)
        rows = self.fake.rows(("formal-token", "formal-sheet"))
        rows[1][rows[0].index("知识内容")] = body
        self.fake.seed(("formal-token", "formal-sheet"), rows)
        result = sync.import_formal(self.db, self.source, client=self.fake, actor="tester")
        self.assertEqual(result["counts"]["blocked"], 0)
        item = self.db.query(Knowledge).one()
        self.assertEqual(item.feishu_metadata["fields"]["知识内容"], body)
        self.assertEqual(
            [b["external_url"] for b in item.content["blocks"] if b["type"] == "image"],
            IMAGE_URLS,
        )
        again = sync.import_formal(self.db, self.source, client=self.fake, actor="tester")
        self.assertEqual(again["counts"]["unchanged"], 1)
