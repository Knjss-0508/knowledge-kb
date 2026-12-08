"""只读验收前置检查。仅读取飞书；可选用合成数据检查模型和 Embedding，不输出凭据。"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "backend")]

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.feishu_knowledge import FeishuKnowledgeSource
from app.services.feishu_client import FeishuClient
from app.services.feishu_sheet import parse_draft_rows, parse_formal_rows
from app.services.feishu_sync import _draft_sheet, _formal_sheet, _read_rows


def service_check(kind):
    try:
        if kind == "model":
            from app.services.model_annotation import _call_deepseek_flash
            value = _call_deepseek_flash(
                '只返回 JSON {"ok":true}。这是合成验收输入，不包含业务数据。',
                purpose="统一知识库连接验收", timeout_override=20, max_completion_tokens_override=256,
            )
            return {"status": "passed" if value.get("ok") is True else "invalid_result"}
        from app.services.embedding import embed_texts
        vectors = embed_texts(["合成验收样本：回收前请备份数据。"], timeout_seconds=30)
        return {"status": "passed", "dimensions": len(vectors[0])}
    except Exception as exc:
        # 不输出异常全文，部分第三方异常会包含请求地址或鉴权细节。
        return {"status": "failed", "error_type": type(exc).__name__,
                "error_code": getattr(exc, "error_code", None), "http_status": getattr(exc, "http_status", None)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-services", action="store_true", help="使用合成文本调用模型和 Embedding")
    parser.add_argument("--source-id", default="", help="只读验证指定来源；默认验证所有启用来源")
    args = parser.parse_args()
    report = {"mock_enabled": settings.FEISHU_MOCK_ENABLED,
              "real_feishu_credentials_ready": bool(settings.FEISHU_APP_ID and settings.FEISHU_APP_SECRET),
              "real_feishu": [], "blockers": []}
    if settings.FEISHU_MOCK_ENABLED:
        report["blockers"].append("当前启用 Mock，真实业务验收需在独立环境关闭 Mock。")
    if not report["real_feishu_credentials_ready"]:
        report["blockers"].append("缺少 FEISHU_APP_ID / FEISHU_APP_SECRET，尚不能验收真实飞书。")
    try:
        from app.services.feishu_media import media_base_url
        media_base_url()
        report["media_link_configuration"] = "configured"
    except ValueError:
        report["media_link_configuration"] = "missing_or_invalid"
    with SessionLocal() as db:
        query = db.query(FeishuKnowledgeSource)
        if args.source_id:
            query = query.filter_by(id=args.source_id)
        sources = [s for s in query.all() if s.config.get("enabled", True)]
        if not sources:
            report["blockers"].append("没有可验收的启用品类来源。")
        if report["real_feishu_credentials_ready"]:
            client = FeishuClient(settings.FEISHU_APP_ID, settings.FEISHU_APP_SECRET,
                                  base_url=settings.FEISHU_API_BASE_URL, timeout=min(15, settings.FEISHU_TIMEOUT_SECONDS))
            for source in sources:
                if "mock.feishu.cn" in str(source.config):
                    report["blockers"].append(f"{source.id} 仍绑定模拟来源，需要配置真实品类工作表。")
                    continue
                try:
                    formal_token, formal_sheet, _ = _formal_sheet(client, source)
                    draft_token, draft_sheet, _ = _draft_sheet(client, source)
                    formal = parse_formal_rows(
                        _read_rows(client, formal_token, formal_sheet), product_name=source.product_name,
                    )
                    drafts = parse_draft_rows(
                        _read_rows(client, draft_token, draft_sheet), product_name=source.product_name,
                    )
                    report["real_feishu"].append({"source_id": source.id, "status": "read_passed",
                                                  "formal_rows": len(formal), "draft_rows": len(drafts)})
                except Exception as exc:
                    report["real_feishu"].append({"source_id": source.id, "status": "failed",
                                                  "error_type": type(exc).__name__, "code": getattr(exc, "code", None)})
    if args.check_services:
        with ThreadPoolExecutor(max_workers=2) as executor:
            report["services"] = dict(zip(["model", "embedding"], executor.map(service_check, ["model", "embedding"])))
    report["write_roundtrip_verified"] = False
    report["note"] = "读取和连接检查不能替代真实投递、人工审核、发布、回流、ID 回填与检索验收。"
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not report["blockers"] and all(r["status"] == "read_passed" for r in report["real_feishu"]) and all(
        r["status"] == "passed" for r in report.get("services", {}).values()
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
