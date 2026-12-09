"""存量接管清单：只读预览、摘要确认、按稳定身份初始化，不提升待审核知识。"""

import hashlib
import json
from collections import Counter
from copy import deepcopy
from datetime import datetime

from app.models.feishu_knowledge import FeishuKnowledgeSource
from app.models.knowledge import Category, Knowledge, KnowledgeStatus
from app.services.feishu_sheet import FORMAL_HEADERS, cell_text, parse_formal_rows, formal_header_index, encode_scope
from app.services.knowledge_excel import _export_content
from app.services.knowledge_governance import knowledge_version
from app.services.feishu_scope import aggregated_category_names, is_aggregated_source, source_includes_categories
from app.services.feishu_formal_tables import read_formal_tables, table_rows, publication_table


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def in_source_scope(item, source):
    return source_includes_categories(source, item.applicable_categories)


def effective_items(db, source):
    candidates = db.query(Knowledge).filter(
        Knowledge.business_type == source.business_type,
        Knowledge.knowledge_origin.in_(["headquarters_standard", "business_accumulation"]),
        Knowledge.status == KnowledgeStatus.PUBLISHED,
    ).order_by(Knowledge.id).all()
    return [item for item in candidates if in_source_scope(item, source)]


def require_manifest_coverage(db, source, manifest):
    records = {record["id"]: record for record in manifest["records"]}
    for item in effective_items(db, source):
        # 回流可以新增清单中原本仅在飞书的记录；本地新增和新的共享记录必须重新确认。
        if item.id not in records and item.feishu_source_id != source.id:
            raise ValueError(f"{item.id}：初始化清单确认后新增了有效知识，请重新预览对账。")
    for record in records.values():
        item = db.get(Knowledge, record["id"])
        expected_owner = record.get("owner_source_id") if record["action"] == "shared" else source.id
        confirmed_inactive = record["action"] != "shared" and any(
            row.get("生效状态") == source.config.get("inactive_status", "已停用")
            and (row.get("答疑中台知识ID") == record["id"]
                 or (record.get("key") and row.get("知识关联键") == record["key"]))
            for row in manifest["formal"]
        )
        valid_status = item and (
            item.status == KnowledgeStatus.PUBLISHED
            or (confirmed_inactive and item.status == KnowledgeStatus.DEPRECATED
                and item.feishu_source_id == source.id)
        )
        if (not valid_status
                or item.business_type != source.business_type or not in_source_scope(item, source)
                or (item.feishu_source_id and item.feishu_source_id != expected_owner)):
            raise ValueError("初始化清单中的知识身份、状态或范围变化，请重新预览对账。")


def require_baseline_ready(db, source, *, items=None, require_owner_baseline=True):
    from app.services.feishu_tasks import TaskWaiting
    from app.routes.knowledge import _vector_task_for_current_content

    if not source.config.get("last_pull_complete"):
        raise TaskWaiting("正式库尚未完整回流，不能完成初始化或开启接管。")
    for item in effective_items(db, source) if items is None else items:
        if not item.feishu_source_id or not item.feishu_record_key:
            raise ValueError(f"{item.id}：有效知识尚未完成初始化绑定，请重新预览对账。")
        owner = db.get(FeishuKnowledgeSource, item.feishu_source_id)
        if (not owner or not owner.config.get("enabled", True)
                or owner.business_type != source.business_type or not in_source_scope(item, owner)):
            raise ValueError(f"{item.id}：知识所属来源不可用，请重新对账。")
        if owner.id != source.id:
            if not owner.config.get("last_pull_complete"):
                raise TaskWaiting("共享知识的所属来源尚未完成正式库回流。")
            # 初始化只核验共享记录就绪，避免各来源互相等待；开启接管仍要求完整基线。
            if require_owner_baseline and (
                not owner.config.get("baseline_confirmed_at")
                or owner.config.get("baseline_status") != "complete"
            ):
                raise TaskWaiting("共享知识的所属来源尚未完成初始化。")
        metadata = item.feishu_metadata or {}
        if metadata.get("remote_missing"):
            raise ValueError(f"{item.id}：正式记录缺失，请先完成飞书对账。")
        if metadata.get("backfill_status") != "success":
            raise TaskWaiting("等待初始化 ID 回填回读。")
        if metadata.get("audience") not in {"answer", "both", "baixiaosheng"}:
            raise ValueError(f"{item.id}：知识使用对象尚未确认。")
        if item.status == KnowledgeStatus.PUBLISHED and metadata["audience"] in {"answer", "both"}:
            task = _vector_task_for_current_content(db, item)
            if task and task.status == "failed":
                raise ValueError("初始化有当前内容的索引失败，请先重试向量任务。")
            if not task or task.status != "completed":
                raise TaskWaiting("等待初始化当前内容的检索索引完成。")


def media_blockers(content, db=None, knowledge_id=None):
    if isinstance(content, str):
        return []
    if not isinstance(content, dict):
        return ["正文格式无法无损导出"]
    blockers = []
    for block in content.get("blocks", []):
        if not isinstance(block, dict) or block.get("type") not in {"text", "image", "video"}:
            blockers.append("存在尚未支持的内容块")
        elif block.get("type") in {"image", "video"} and not block.get("external_url") and db is None:
            blockers.append("存在仅保存在中台的媒体，需要先完成媒体迁移")
    if db is not None and not blockers:
        from app.services.feishu_media import export_content
        try:
            export_content(db, content, knowledge_id=knowledge_id)
        except ValueError as exc:
            blockers.append(str(exc))
    return sorted(set(blockers))


def item_fields(db, source, item):
    """保留已有推荐回复；已有 ID 绑定更新仍保留中台的机型/场景等扩展范围。"""
    category = db.get(Category, item.category_id)
    content = item.content or {}
    old = item.source_fields or {}
    from app.services.feishu_media import export_content
    try:
        body = export_content(db, content, knowledge_id=item.id)
    except ValueError:
        # 预览仍展示记录，media_blockers 会阻止确认，不能带占位符写入。
        body = _export_content(content)
    return {
        "百晓生知识ID": cell_text(old.get("百晓生知识ID")),
        "答疑中台知识ID": item.id,
        "适用范围": encode_scope(item.applicable_brands, item.applicable_models, item.applicable_scenes,
                              categories=item.applicable_categories if is_aggregated_source(source) else None),
        "主标题": item.title,
        "副标题": "\n".join(item.subtitles or []),
        "知识内容": body,
        "推荐回复": cell_text(content.get("recommended_reply") if isinstance(content, dict) else old.get("推荐回复")),
        "校验备注": cell_text(old.get("校验备注")),
        "生效状态": (source.config or {}).get("active_status", "生效中"),
        "知识分类": category.name if category else item.category_id,
        "知识来源": {"headquarters_standard": "总部标准", "business_accumulation": "业务沉淀"}[item.knowledge_origin],
        "关联标准项": "\n".join(item.related_standard_items or []),
        "适用类目": "\n".join(aggregated_category_names(item.applicable_categories) if is_aggregated_source(source)
                          else [cell_text(value) for value in (item.applicable_categories or [])]),
        "来源版本": cell_text(old.get("来源版本")) or knowledge_version(item),
        # 存量权限明确继承答疑，不推断成双方可用。
        "使用对象": "答疑",
        "失效原因": "",
    }


def preview_baseline(db, source, *, client):
    from app.services.feishu_sync import _business_fields_hash
    tables = read_formal_tables(client, source)
    formal = table_rows(tables)
    keys = [r["知识关联键"] for r in formal if r["知识关联键"]]
    ids = [r["答疑中台知识ID"] for r in formal if r["答疑中台知识ID"]]
    blockers = []
    bxs_ids = [r["百晓生知识ID"] for r in formal if r["百晓生知识ID"]]
    if len(keys) != len(set(keys)) or len(ids) != len(set(ids)) or len(bxs_ids) != len(set(bxs_ids)):
        blockers.append("飞书正式库存在重复关联键、中台 ID 或百晓生 ID")
    records, pending = [], []
    candidates = db.query(Knowledge).filter(
        Knowledge.business_type == source.business_type,
        Knowledge.knowledge_origin.in_(["headquarters_standard", "business_accumulation"]),
    ).order_by(Knowledge.id).all()
    for item in candidates:
        if not in_source_scope(item, source):
            continue
        if item.status != KnowledgeStatus.PUBLISHED:
            if item.status in {KnowledgeStatus.DRAFT, KnowledgeStatus.REVIEW}:
                pending.append({"id": item.id, "title": item.title, "version": knowledge_version(item),
                                "status": item.status.value, "disposition": "保留原状态；可单独确认转飞书待审核草稿"})
            continue
        if item.feishu_source_id and item.feishu_source_id != source.id:
            # 跨品类共享记录已有唯一所有者；清单列明复用，不再次导出绑定。
            records.append({"id": item.id, "title": item.title, "version": knowledge_version(item),
                            "action": "shared", "owner_source_id": item.feishu_source_id})
            continue
        key = item.feishu_record_key or ""
        matches = [r for r in formal if (key and r["知识关联键"] == key) or r["答疑中台知识ID"] == item.id]
        if not key and len(matches) == 1:
            key = matches[0]["知识关联键"]
        fields = item_fields(db, source, item)
        table = (next(t for t in tables if t["name"] == matches[0]["_sheet"])
                 if matches else publication_table(tables, fields))
        indexes = table["indexes"]
        errors = media_blockers(item.content, db, item.id)
        if table["role"] == "legacy":
            errors.append("知识仍在历史正文表，请保留关联键和 ID，将原记录移入知识库主表后重新对账")
        if (not item.applicable_categories
                or any(not isinstance(value, str) for value in item.applicable_categories)):
            errors.append("通用或结构化适用类目无法自动无损初始化，请先人工对账确认范围")
        elif not is_aggregated_source(source) and "适用类目" not in indexes and set(item.applicable_categories) != {source.product_name}:
            errors.append("正式表未设置“适用类目”列，不能承载跨品类知识；请先补充该列或人工对账")
        if item.feishu_source_id == source.id and not matches:
            errors.append("已绑定的正式记录缺失，需要在飞书对账，不能重新新增")
        if not matches and any(r["主标题"] == item.title and not r["答疑中台知识ID"] for r in formal):
            errors.append("正式库有同标题且未绑定 ID 的行，需先在飞书明确身份")
        if len(matches) > 1:
            errors.append("正式库有多个匹配身份")
        elif matches:
            row = matches[0]
            if row["知识关联键"] not in {"", key} or row["答疑中台知识ID"] != item.id:
                errors.append("正式库身份不一致")
            if not item.feishu_source_id and _business_fields_hash(row) != _business_fields_hash(fields):
                errors.append("飞书和中台正文或范围存在差异，需要在飞书对账")
        if errors:
            blockers.extend(f"{item.id}：{e}" for e in errors)
        records.append({
            "id": item.id, "title": item.title, "version": knowledge_version(item),
            "key": key, "action": "existing" if matches else "append",
            "sheet": table["name"],
            "fields": fields, "blockers": errors,
        })
    # 摘要不包含展示时间；包括完整内容和身份，确认后任一变动都需重新预览。
    manifest = {
        "source_id": source.id, "business_type": source.business_type, "product_name": source.product_name,
        "binding": {k: source.config.get(k) for k in ("formal_url", "formal_sheet", "nonstandard_sheet", "inactive_sheet", "draft_url", "draft_sheet")},
        "records": records, "pending": pending, "formal": formal, "blockers": blockers,
    }
    return {**manifest, "digest": digest(manifest), "total": len(records),
            "pending_total": len(pending), "ready": not blockers}


def apply_baseline(db, source, payload, *, client):
    from app.services.feishu_sync import _read_rows, _write_formal_cell, import_formal, a1_column
    from app.services.feishu_tasks import enqueue_task
    original = deepcopy(payload["manifest"])
    if original.get("blockers"):
        raise ValueError("初始化清单仍有阻塞项。")
    if (original["business_type"] != source.business_type
            or original["product_name"] != source.product_name
            or any(original["binding"].get(k) != source.config.get(k) for k in original["binding"])):
        raise ValueError("来源绑定在清单确认后变化，请重新验证并预览。")
    require_manifest_coverage(db, source, original)
    tables = read_formal_tables(client, source)
    current_rows = table_rows(tables)
    from app.services.feishu_identifiers import new_correlation_key
    reserved_keys = dict(source.config.get("baseline_reserved_keys") or {})
    occupied = {r["知识关联键"] for r in current_rows} | set(reserved_keys.values())
    occupied.update(r.get("key") for r in original["records"] if r.get("key"))
    for record in original["records"]:
        if record["action"] == "shared" or record.get("key"):
            continue
        item = db.get(Knowledge, record["id"])
        if not item or (item.feishu_source_id and item.feishu_source_id != source.id):
            raise ValueError("初始化目标身份变化，请重新生成清单。")
        remote = [r for r in current_rows if r["答疑中台知识ID"] == item.id]
        # 完成写入后进程可能在事务提交前退出；以原中台 ID 和完整签名恢复远端短号。
        key = item.feishu_record_key or reserved_keys.get(item.id)
        if not key and len(remote) == 1:
            key = remote[0]["知识关联键"]
        if not key:
            key = new_correlation_key(db, reserved=occupied)
        record["key"] = reserved_keys[item.id] = key
        occupied.add(key)
    source.config = {**source.config, "baseline_reserved_keys": reserved_keys}
    records_by_id = {r["id"]: r for r in original["records"] if r["action"] != "shared"}

    def signature(row):
        values = {k: v for k, v in row.items() if not k.startswith("_")}
        values["_sheet"] = row.get("_sheet") or tables[0]["name"]
        record = records_by_id.get(values.get("答疑中台知识ID"))
        if record and not values.get("知识关联键"):
            values["知识关联键"] = record["key"]
        return digest(values)

    expected_rows = Counter(signature(row) for row in original["formal"])
    appended = {
        signature({**r["fields"], "知识关联键": r["key"], "_sheet": r.get("sheet") or tables[0]["name"]})
        for r in original["records"] if r["action"] == "append"
    }
    actual_rows = Counter(signature(row) for row in current_rows)
    if expected_rows - actual_rows or any(
        count > 1 or key not in appended for key, count in (actual_rows - expected_rows).items()
    ):
        raise ValueError("确认后正式库发生变化，请重新预览完整清单；已写入的相同初始化记录可恢复。")
    for record in original["records"]:
        if record["action"] == "shared":
            continue
        item = db.get(Knowledge, record["id"])
        if not item or (not item.feishu_source_id and knowledge_version(item) != record["version"]):
            raise ValueError("初始化期间中台内容变化，请重新生成清单。")
        latest = read_formal_tables(client, source)
        from app.services.feishu_formal_tables import require_unique_identity
        require_unique_identity(table_rows(latest))
        if any(
            (r["知识关联键"] == record["key"] or r["答疑中台知识ID"] == record["id"])
            and r["_sheet"] != (record.get("sheet") or tables[0]["name"])
            for r in table_rows(latest)
        ):
            raise ValueError("初始化期间目标知识迁移到了其他 Sheet，请重新预览对账。")
        table = next(t for t in latest if t["name"] == (record.get("sheet") or tables[0]["name"]))
        token, sheet = table["token"], table["sheet"]
        raw = _read_rows(client, token, sheet)
        indexes = formal_header_index(raw[0], product_name=source.product_name)
        if not is_aggregated_source(source) and "适用类目" not in indexes and set(record["fields"]["适用类目"].splitlines()) != {source.product_name}:
            raise ValueError("正式表缺少“适用类目”列，无法完整保留知识范围，请重新预览对账。")
        rows = parse_formal_rows(raw, product_name=source.product_name)
        matches = [r for r in rows if r["知识关联键"] == record["key"] or r["答疑中台知识ID"] == record["id"]]
        if len(matches) > 1:
            raise ValueError("初始化期间出现重复身份，已停止。")
        if not matches:
            if record["action"] != "append":
                raise ValueError("清单中的既有正式记录被移除，请重新对账。")
            values = {**record["fields"], "知识关联键": record["key"]}
            client.append_row(token, sheet, [values.get(cell_text(h), "") for h in raw[0]],
                              header_range=f"A1:{a1_column(len(raw[0])-1)}1")
        elif matches[0]["知识关联键"] not in {"", record["key"]} or matches[0]["答疑中台知识ID"] != item.id:
            raise ValueError("初始化目标身份变化，已停止。")
        elif not matches[0]["知识关联键"]:
            _write_formal_cell(client, token, sheet, matches[0]["_row"], indexes["知识关联键"], record["key"])
    result = import_formal(db, source, client=client, actor=payload["actor"], defer_backfill=True)
    if result["errors"]:
        raise ValueError("；".join(result["errors"]))
    task = enqueue_task(db, source.id, "baseline_finalize", payload["digest"], payload)
    source.config = {**source.config, "baseline_status": "waiting_index", "baseline_task_id": task.id}


def finalize_baseline(db, source, payload):
    require_manifest_coverage(db, source, payload["manifest"])
    items = {i.id: i for i in db.query(Knowledge).filter_by(feishu_source_id=source.id).all()}
    for record in payload["manifest"]["records"]:
        item = db.get(Knowledge, record["id"])
        items[item.id] = item
    require_baseline_ready(db, source, items=items.values(), require_owner_baseline=False)
    config = dict(source.config)
    config.pop("baseline_reserved_keys", None)
    source.config = {**config, "baseline_confirmed_at": datetime.utcnow().isoformat() + "Z",
                     "baseline_digest": payload["digest"], "baseline_status": "complete"}
