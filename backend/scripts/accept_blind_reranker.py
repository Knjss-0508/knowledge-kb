"""仅在断网副本独立验收冻结的召回重排候选，不训练、不发布。"""

import argparse
import hashlib
import hmac
import json
import os
import re
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.services.blind_label_acceptance import TrainingReport, accept_candidate
from app.services.blind_label_replay import ReplayManifest
from scripts._blind_replay_io import controlled_artifact_path, read_manifest, readonly_engine
from scripts.replay_blind_label_retrieval import _local_endpoints


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--training-report", type=Path, required=True)
    parser.add_argument("--frozen-report-sha256", required=True, help="打开独立验收清单前固定的训练报告原字节哈希")
    parser.add_argument("--development-manifest", type=Path, required=True, help="原训练命令的完整清单（含留出集）")
    parser.add_argument("--independent-manifest", type=Path, required=True)
    parser.add_argument("--sealed-sha256", required=True, help="独立保管方在查看模型结果前封存的验收清单原字节哈希")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--confirm-isolated-sanitized", action="store_true")
    args = parser.parse_args()
    if not args.confirm_isolated_sanitized:
        parser.error("仅允许使用断网副本、回环模型及分别复核的脱敏清单。")
    if not all(re.fullmatch(r"[a-f0-9]{64}", digest) for digest in (args.sealed_sha256, args.frozen_report_sha256)):
        parser.error("提供训练报告和验收清单各自预先固定的 SHA-256。")
    try:
        report_path, development_path, independent_path = (
            controlled_artifact_path(p, ".json")
            for p in (args.training_report, args.development_manifest, args.independent_manifest)
        )
        out = controlled_artifact_path(args.out, ".json", new=True)
        database, embedding_url = _local_endpoints()
    except (ArgumentError, OSError, ValueError):
        parser.error("检查仓库外受控文件、回环数据库和模型；输出不可覆盖。")

    candidate_bytes, report = read_manifest(parser, report_path, TrainingReport)
    dev_bytes, development = read_manifest(parser, development_path, ReplayManifest)
    independent_bytes, independent = read_manifest(parser, independent_path, ReplayManifest)
    report_digest, dev_digest, test_digest = _digest(candidate_bytes), _digest(dev_bytes), _digest(independent_bytes)
    if not hmac.compare_digest(report_digest, args.frozen_report_sha256):
        parser.error("训练报告与冻结哈希不匹配。")
    if not hmac.compare_digest(dev_digest, report.inputs.retrieval_manifest_sha256):
        parser.error("开发清单与冻结候选的训练报告不匹配。")
    if not hmac.compare_digest(test_digest, args.sealed_sha256):
        parser.error("验收清单与预封存哈希不匹配。")
    if settings.EMBEDDING_MODEL != report.inputs.embedding_model:
        parser.error("当前嵌入模型与训练报告不匹配。")
    settings.EMBEDDING_BASE_URL = embedding_url
    settings.EMBEDDING_API_KEY = ""
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,::1"

    engine = readonly_engine(database)
    try:
        with engine.begin() as connection:
            connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
            with Session(bind=connection, autoflush=False, join_transaction_mode="create_savepoint") as db:
                result = accept_candidate(db, report.candidate, development, independent)
    except SQLAlchemyError:
        parser.error("隔离数据库连接或查询失败；未输出 SQL 或输入。")
    finally:
        engine.dispose()
    result["inputs"] = {"training_report_sha256": report_digest, "development_manifest_sha256": dev_digest,
                        "independent_manifest_sha256": test_digest, "embedding_model": settings.EMBEDDING_MODEL}
    try:
        fd = os.open(out, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=True, indent=2, allow_nan=False)
    except OSError:
        parser.error("无法写入受控验收报告；未输出输入。")
    print(json.dumps({key: result[key] for key in ("status", "accepted", "independent_requested",
                                                   "independent_evaluated", "published")}))
    return 0 if result["accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
