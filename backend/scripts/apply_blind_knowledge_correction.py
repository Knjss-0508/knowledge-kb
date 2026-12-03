"""Apply an independently approved correction to a dedicated disconnected PostgreSQL clone."""

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.services.blind_label_writeback import (
    ApprovedCorrection, CorrectionRefused, ReviewedCorrectionProof, apply_approved_correction,
)
from scripts._blind_replay_io import LOOPBACK_IPS, controlled_artifact_path, read_manifest


def _isolated_database():
    url = make_url(os.environ.get("BLIND_WRITEBACK_DATABASE_URL", ""))
    if (sys.platform != "linux" or {p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}
            or url.drivername not in {"postgresql", "postgresql+psycopg2"} or url.host not in LOOPBACK_IPS
            or not url.port or url.query or url.username != "blind_replay_writeback"
            or not re.fullmatch(r"blind_replay_writeback_[a-z0-9_]{1,35}", url.database or "")):
        raise ValueError("requires a dedicated PostgreSQL clone with only the loopback interface")
    return url


def _verify_connection(conn, url) -> None:
    db_name, username, loopback, privileged = conn.execute(text("""
        SELECT current_database(), current_user, inet_server_addr()::text,
               rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls
        FROM pg_catalog.pg_roles
        WHERE rolname = current_user
    """)).one()
    if db_name != url.database or username != url.username or not loopback or loopback.split("/")[0] not in LOOPBACK_IPS:
        raise CorrectionRefused("database_identity_mismatch")
    if privileged:
        raise CorrectionRefused("database_role_overprivileged")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--proof", type=Path, required=True, help="独立审核保管的脱敏证据文件")
    parser.add_argument("--approved-plan-sha256", required=True, help="独立审核保管方提供的已批准计划哈希")
    parser.add_argument("--confirm-disconnected-clone", action="store_true")
    parser.add_argument("--apply", action="store_true", help="未添加时只检查，不写入")
    args = parser.parse_args()
    if not args.confirm_disconnected_clone or not re.fullmatch(r"[a-f0-9]{64}", args.approved_plan_sha256):
        parser.error("须确认断网专用副本，并提供审核保管方固定的计划哈希。")
    try:
        plan_path = controlled_artifact_path(args.plan, ".json")
        proof_path = controlled_artifact_path(args.proof, ".json")
        if plan_path == proof_path:
            raise ValueError("approval and reviewed proof are distinct artifacts")
        url = _isolated_database()
    except (ArgumentError, OSError, ValueError):
        parser.error("须使用仓库外的计划与证据文件，以及仅有回环接口的专用 PostgreSQL 容器。")
    raw, plan = read_manifest(parser, plan_path, ApprovedCorrection)
    proof_raw, proof = read_manifest(parser, proof_path, ReviewedCorrectionProof)
    proof_digest = hashlib.sha256(proof_raw).hexdigest()
    digest = hashlib.sha256(raw).hexdigest()
    if not hmac.compare_digest(digest, args.approved_plan_sha256) or not hmac.compare_digest(proof_digest, plan.proof_sha256):
        parser.error("计划或证据哈希与已批准版本不匹配。")
    if not proof.matches(plan):
        parser.error("独立证据未确认计划中的同一工单、知识版本和精确修订。")
    engine = create_engine(url, hide_parameters=True, connect_args={"hostaddr": url.host, "connect_timeout": 5})
    try:
        with engine.begin() as conn:
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE " + ("READ WRITE" if args.apply else "READ ONLY")))
            conn.execute(text("SET LOCAL lock_timeout='3s'"))
            conn.execute(text("SET LOCAL statement_timeout='15s'"))
            _verify_connection(conn, url)
            with Session(bind=conn, autoflush=False) as db:
                result = apply_approved_correction(db, plan, digest, apply=args.apply)
                db.flush()
    except CorrectionRefused as exc:
        print(json.dumps({"status": "refused", "reason": str(exc), "production_write": False}))
        return 1
    except SQLAlchemyError:
        parser.error("隔离数据库事务失败；未输出 SQL、凭据或正文。")
    finally:
        engine.dispose()
    print(json.dumps({**result, "approved_plan_sha256": digest, "production_write": False}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
