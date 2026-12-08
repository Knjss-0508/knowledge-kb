"""登记人工创建的 Sheets 草稿；不按标题推断修订目标，不修改人工正文。"""

import hashlib
import json
import re
from collections import Counter

from app.core.config import settings
from app.models.feishu_knowledge import FeishuKnowledgeDraft
from app.models.knowledge import Knowledge
from app.services.feishu_sheet import DRAFT_HEADERS, DRAFT_TECH_HEADERS, cell_text, draft_header_index, parse_draft_rows


def signature(row):
    # 技术身份和审核状态可由登记补齐，正文变化必须重新认领。
    fields = {h: row.get(h, "") for h in DRAFT_HEADERS if h not in {"草稿ID", "草稿状态"}}
    fields["变更类型"] = fields["变更类型"] or "新增"
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def register_manual_drafts(db, source, client, token, sheet):
    from app.services.feishu_sync import (
        _read_rows, _write_formal_cell, create_draft, FeishuSyncError, REVIEW_PENDING,
    )
    from app.services.knowledge_governance import knowledge_version

    rows = parse_draft_rows(_read_rows(client, token, sheet), max_rows=settings.FEISHU_SYNC_MAX_ROWS,
                            product_name=source.product_name)
    id_counts = Counter(r["草稿ID"] for r in rows if r["草稿ID"])
    signatures = Counter(signature(r) for r in rows if not r["草稿ID"])
    new_keys = Counter(r.get(DRAFT_TECH_HEADERS[0]) for r in rows if r.get("变更类型") in {"", "新增"} and r.get(DRAFT_TECH_HEADERS[0]))
    counts, errors = {"registered": 0, "blocked": 0}, []
    key_column, base_column = DRAFT_TECH_HEADERS
    for row in rows:
        remote_id = row["草稿ID"]
        draft = db.get(FeishuKnowledgeDraft, remote_id) if remote_id else None
        if draft and draft.source_id == source.id and not (draft.feishu_draft_ref or {}).get("manual_registration_pending"):
            continue
        try:
            if remote_id and id_counts[remote_id] != 1:
                raise FeishuSyncError("人工草稿 ID 重复，不能登记。")
            if not remote_id and signatures[signature(row)] != 1:
                raise FeishuSyncError("存在完全相同且没有 ID 的人工草稿，请在飞书区分后重试。")
            if remote_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", remote_id):
                raise FeishuSyncError("人工草稿 ID 需为 1～64 位字母、数字、下划线或短横线。")
            if draft and draft.source_id != source.id:
                raise FeishuSyncError("草稿 ID 已被另一来源使用。")
            if draft is None:
                change_type = row.get("变更类型") or "新增"
                key = row.get(key_column, "")
                if change_type == "新增" and key and new_keys[key] > 1:
                    raise FeishuSyncError("多个新增草稿共用关联键，请在飞书区分身份。")
                if key and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key):
                    raise FeishuSyncError("知识关联键格式无效。")
                target = None
                base = row.get(base_column, "")
                if change_type != "新增":
                    if not key:
                        raise FeishuSyncError("人工修订必须填写原知识关联键，不能按标题推断目标。")
                    targets = db.query(Knowledge).filter_by(feishu_source_id=source.id, feishu_record_key=key).all()
                    if len(targets) != 1:
                        raise FeishuSyncError("人工修订的关联键未唯一匹配本来源知识。")
                    target = targets[0]
                    if base and base != knowledge_version(target):
                        raise FeishuSyncError("人工修订基准版本已过期，请在飞书重新核对原文。")
                    base = base or knowledge_version(target)
                elif key and db.query(Knowledge).filter_by(feishu_source_id=source.id, feishu_record_key=key).first():
                    raise FeishuSyncError("新增草稿关联键已有正式知识，请明确选择修改或使用新键。")
                identity = remote_id or "manual-" + hashlib.sha256((source.id + signature(row)).encode()).hexdigest()[:40]
                draft = db.get(FeishuKnowledgeDraft, identity)
                if draft is None:
                    draft = create_draft(
                        db, source, fields=row, change_type=change_type,
                        target_knowledge_id=target.id if target else None, base_version=base,
                        actor="feishu-manual", correlation_key=key or None, request_id=identity,
                        draft_id=remote_id or None,
                        reserved_draft_ids=[r["草稿ID"] for r in rows],
                        reserved_correlation_keys=[r.get(key_column, "") for r in rows],
                    )
                    changes = {
                        "草稿ID": draft.id, key_column: draft.correlation_key,
                        base_column: base, "变更类型": change_type,
                    }
                    identity_changed = any(cell_text(row.get(k)) != v for k, v in changes.items())
                    if identity_changed:
                        changes = {"草稿状态": source.config.get("pending_status", REVIEW_PENDING), **changes}
                    draft.feishu_draft_ref = {
                        **(draft.feishu_draft_ref or {}), "manual": True,
                        "manual_signature": signature(row), "manual_registration_pending": True,
                        "registration_values": changes,
                    }
                    draft.note = "飞书人工草稿已登记；补齐身份后需人工确认审核。"
                    db.flush()
            ref = draft.feishu_draft_ref or {}
            for name, value in ref["registration_values"].items():
                raw = _read_rows(client, token, sheet)
                indexes = draft_header_index(raw[0], product_name=source.product_name)
                current_rows = parse_draft_rows(raw, product_name=source.product_name)
                matches = [r for r in current_rows if r["草稿ID"] == draft.id or (
                    not r["草稿ID"] and signature(r) == ref["manual_signature"]
                )]
                if len(matches) != 1 or signature(matches[0]) != ref["manual_signature"]:
                    raise FeishuSyncError("登记期间人工草稿内容或身份变化，已停止补写。")
                if matches[0].get(key_column) not in {"", draft.correlation_key}:
                    raise FeishuSyncError("登记期间关联键变化，已停止补写。")
                if matches[0].get(name, "") != value:
                    _write_formal_cell(client, token, sheet, matches[0]["_row"], indexes[name], value)
            verified = [r for r in parse_draft_rows(_read_rows(client, token, sheet), product_name=source.product_name) if r["草稿ID"] == draft.id]
            if len(verified) != 1 or any(verified[0].get(k, "") != v for k, v in ref["registration_values"].items()):
                raise FeishuSyncError("人工草稿技术身份回读不一致。")
            draft.feishu_draft_ref = {**ref, "manual_registration_pending": False,
                                       "spreadsheet_token": token, "sheet_id": sheet, "row": verified[0]["_row"]}
            draft.status = "awaiting_review"
            counts["registered"] += 1
        except Exception as exc:
            counts["blocked"] += 1
            errors.append(f"第 {row['_row']} 行人工草稿：{exc}")
    return counts, errors
