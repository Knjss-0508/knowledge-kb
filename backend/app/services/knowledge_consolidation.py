"""把同一知识点的多个知识条目整合为一个可检索知识点。

线上知识库长期按“每次答疑沉淀一条知识”的方式写入，导致同一个问题会出现
多个标题、多条推荐回复。这个模块负责把多条知识收敛为一个知识点：

* 只保留一个主标题；
* 其余标题和已有问法全部变为副标题；
* 正文按来源场景合并，保留图片、视频和来源信息；
* 只保留一条推荐回复；
* 被并入的条目废弃，而不是删除，便于追溯和回滚。

这里只做纯数据计算，数据库写入由路由层完成。
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.knowledge import (
    Knowledge,
    KnowledgeEmbedding,
    KnowledgeStatus,
)


_QUESTION_TAILS: tuple[str, ...] = (
    "应该如何处理",
    "应该怎么处理",
    "应该如何判定",
    "应该如何判断",
    "应该如何核验",
    "应该怎么判定",
    "应该怎么判断",
    "应该怎么核验",
    "应该如何查看",
    "应该怎么查看",
    "应如何处理",
    "应怎么处理",
    "应如何判定",
    "应如何判断",
    "应如何核验",
    "应怎么判定",
    "应怎么判断",
    "应怎么核验",
    "如何处理",
    "怎么处理",
    "如何判定",
    "如何判断",
    "如何核验",
    "如何检测",
    "如何查看",
    "如何检查",
    "如何区分",
    "如何操作",
    "怎么判定",
    "怎么判断",
    "怎么核验",
    "怎么检测",
    "怎么查看",
    "怎么检查",
    "怎么区分",
    "怎么操作",
    "是什么意思",
    "是什么",
    "怎么办",
    "怎么样",
    "的判定",
    "的核验",
)

_TRAILING_PUNCTUATION = re.compile(r"[\s?？!！。；;，,、：:]+$")


def _strip_trailing_punctuation(value: str) -> str:
    return _TRAILING_PUNCTUATION.sub("", str(value or "")).strip()


def knowledge_point_title(value: str) -> str:
    """把标题收敛为不带提问语气的知识点名称。

    例如：
    ``手机屏幕显示漏液、外屏碎裂等如何判定`` -> ``手机屏幕显示漏液、外屏碎裂``
    ``手机屏幕显示漏液如何判定`` -> ``手机屏幕显示漏液``
    """

    original = str(value or "").strip()
    result = _strip_trailing_punctuation(original)
    changed = True
    while changed and result:
        changed = False
        for tail in sorted(_QUESTION_TAILS, key=len, reverse=True):
            if result.endswith(tail):
                candidate = _strip_trailing_punctuation(
                    result[: -len(tail)]
                )
                if len(candidate) >= 2:
                    result = candidate
                    changed = True
                    break
        if result.endswith("等") and len(result) > 3:
            result = _strip_trailing_punctuation(result[:-1])
            changed = True
    return result or original


def _alias_key(value: str) -> str:
    """识别仅标点、空格不同的重复问法，保留提问语气差异。"""

    return re.sub(r"[\s\W_]+", "", str(value or ""), flags=re.UNICODE).lower()


def _common_prefix(values: Sequence[str]) -> str:
    normalized = [value for value in values if value]
    if not normalized:
        return ""
    prefix = normalized[0]
    for value in normalized[1:]:
        while prefix and not value.startswith(prefix):
            prefix = prefix[:-1]
        if not prefix:
            break
    return _strip_trailing_punctuation(prefix)


def suggest_title(
    items: Sequence[Knowledge],
    explicit_title: str | None = None,
) -> str:
    """优先使用人工标题，其次取所有标题的共同知识点前缀。"""

    if explicit_title is not None and str(explicit_title).strip():
        return str(explicit_title).strip()
    cores = [knowledge_point_title(item.title) for item in items]
    cores = [value for value in cores if value]
    if not cores:
        return ""
    prefix = _common_prefix(cores)
    shortest = min(cores, key=len)
    # 共同前缀太短（例如只剩“手机”），说明标题差异过大，改用最短标题。
    if len(prefix) >= 6 and len(prefix) >= len(shortest) * 0.5:
        return prefix
    return shortest


def suggest_subtitles(
    items: Sequence[Knowledge],
    canonical_title: str,
    explicit_subtitles: Sequence[str] | None = None,
) -> list[str]:
    """把其余标题和已有副标题收敛成知识点问法。"""

    if explicit_subtitles is not None:
        source_values = list(explicit_subtitles)
        canonical_key = _alias_key(canonical_title)
        result: list[str] = []
        seen: set[str] = set()
        for value in source_values:
            text = str(value or "").strip()
            key = _alias_key(text)
            if not text or key == canonical_key or key in seen:
                continue
            seen.add(key)
            result.append(text)
        return result[:200]

    canonical_key = _alias_key(canonical_title)
    result = []
    seen: set[str] = set()
    for item in items:
        candidates = [item.title, *(getattr(item, "subtitles", None) or [])]
        for value in candidates:
            text = str(value or "").strip()
            key = _alias_key(text)
            if not text or key == canonical_key or key in seen:
                continue
            seen.add(key)
            result.append(text)
    return result[:200]


def _iter_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "value": content}] if content.strip() else []
    if isinstance(content, list):
        return [
            deepcopy(block)
            for block in content
            if isinstance(block, dict)
        ]
    if not isinstance(content, dict):
        return []
    blocks = content.get("blocks")
    if isinstance(blocks, list):
        return [
            deepcopy(block)
            for block in blocks
            if isinstance(block, dict)
        ]
    return []


def _block_key(block: dict[str, Any]) -> str:
    block_type = str(block.get("type") or "text")
    if block_type == "text":
        value = re.sub(
            r"\s+",
            "",
            str(block.get("value") or ""),
        )
        return f"text:{value}"
    media_ref = (
        str(block.get("media_id") or "").strip()
        or str(block.get("external_url") or "").strip()
    )
    if media_ref:
        return f"{block_type}:{media_ref}"
    return f"{block_type}:{json.dumps(block, ensure_ascii=False, sort_keys=True)}"


def _block_text(block: dict[str, Any]) -> str:
    if str(block.get("type") or "text") != "text":
        return ""
    return str(block.get("value") or "").strip()


def merge_content(
    items: Sequence[Knowledge],
    recommended_reply: str,
) -> dict[str, Any]:
    """按主知识优先、补充场景在后的顺序合并正文。"""

    if not items:
        return {"blocks": [], "recommended_reply": recommended_reply}
    primary = items[0]
    primary_content = (
        deepcopy(primary.content)
        if isinstance(primary.content, dict)
        else {}
    )
    blocks = _iter_blocks(primary.content)
    seen = {_block_key(block) for block in blocks}

    for item in items[1:]:
        item_blocks = _iter_blocks(item.content)
        text_parts: list[str] = []
        other_blocks: list[dict[str, Any]] = []
        for block in item_blocks:
            text = _block_text(block)
            if text:
                if _block_key(block) not in seen:
                    text_parts.append(text)
            else:
                other_blocks.append(block)

        if text_parts:
            merged_text = "\n".join(text_parts)
            key = "text:" + re.sub(r"\s+", "", merged_text)
            if key not in seen:
                blocks.append(
                    {
                        "type": "text",
                        "value": (
                            f"【补充场景：{item.title}】\n{merged_text}"
                        ),
                    }
                )
                seen.add(key)

        for block in other_blocks:
            key = _block_key(block)
            if key in seen:
                continue
            blocks.append(block)
            seen.add(key)

    primary_content["blocks"] = blocks
    primary_content["recommended_reply"] = recommended_reply
    return primary_content


def _reply_of(item: Knowledge) -> str:
    content = item.content
    if not isinstance(content, dict):
        return ""
    return str(content.get("recommended_reply") or "").strip()


def suggest_recommended_reply(
    items: Sequence[Knowledge],
    explicit_reply: str | None = None,
) -> str:
    """只保留一条推荐回复；默认取信息量最大的一条，人工可覆盖。"""

    if explicit_reply is not None:
        return str(explicit_reply).strip()[:4000]
    best = ""
    for item in items:
        reply = _reply_of(item)
        if len(reply) > len(best):
            best = reply
    return best[:4000]


def _merge_values(
    primary_values: Iterable[Any],
    other_values: Iterable[Iterable[Any]],
) -> list[Any]:
    result: list[Any] = []
    seen: set[str] = set()
    for values in [primary_values, *other_values]:
        for value in values or []:
            key = json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(deepcopy(value))
    return result


@dataclass
class ConsolidationPlan:
    primary_id: str
    duplicate_ids: list[str]
    title: str
    subtitles: list[str]
    content: dict[str, Any]
    recommended_reply: str
    applicable_scenes: list[Any] = field(default_factory=list)
    applicable_categories: list[Any] = field(default_factory=list)
    applicable_brands: list[Any] = field(default_factory=list)
    applicable_models: list[Any] = field(default_factory=list)
    related_standard_items: list[Any] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "primary_id": self.primary_id,
            "duplicate_ids": list(self.duplicate_ids),
            "title": self.title,
            "subtitles": list(self.subtitles),
            "content": deepcopy(self.content),
            "recommended_reply": self.recommended_reply,
            "applicable_scenes": deepcopy(self.applicable_scenes),
            "applicable_categories": deepcopy(self.applicable_categories),
            "applicable_brands": deepcopy(self.applicable_brands),
            "applicable_models": deepcopy(self.applicable_models),
            "related_standard_items": deepcopy(
                self.related_standard_items
            ),
        }


def build_plan(
    primary: Knowledge,
    duplicates: Sequence[Knowledge],
    *,
    title: str | None = None,
    subtitles: Sequence[str] | None = None,
    content: Any = None,
    recommended_reply: str | None = None,
) -> ConsolidationPlan:
    items = [primary, *duplicates]
    canonical_title = suggest_title(items, title)
    canonical_reply = suggest_recommended_reply(items, recommended_reply)
    merged_subtitles = suggest_subtitles(
        items,
        canonical_title,
        subtitles,
    )
    merged_content = merge_content(items, canonical_reply)
    if content is not None:
        if isinstance(content, str):
            merged_content = {
                "blocks": [{"type": "text", "value": content}],
                "recommended_reply": canonical_reply,
            }
        elif isinstance(content, dict):
            merged_content = deepcopy(content)
            merged_content["blocks"] = _iter_blocks(content)
            merged_content["recommended_reply"] = canonical_reply

    return ConsolidationPlan(
        primary_id=primary.id,
        duplicate_ids=[item.id for item in duplicates],
        title=canonical_title,
        subtitles=merged_subtitles,
        content=merged_content,
        recommended_reply=canonical_reply,
        applicable_scenes=_merge_values(
            primary.applicable_scenes or [],
            [item.applicable_scenes or [] for item in duplicates],
        ),
        applicable_categories=_merge_values(
            primary.applicable_categories or [],
            [item.applicable_categories or [] for item in duplicates],
        ),
        applicable_brands=_merge_values(
            primary.applicable_brands or [],
            [item.applicable_brands or [] for item in duplicates],
        ),
        applicable_models=_merge_values(
            primary.applicable_models or [],
            [item.applicable_models or [] for item in duplicates],
        ),
        related_standard_items=_merge_values(
            primary.related_standard_items or [],
            [item.related_standard_items or [] for item in duplicates],
        ),
    )


def validate_merge_items(
    primary: Knowledge,
    duplicates: Sequence[Knowledge],
) -> None:
    if not duplicates:
        raise ValueError("请至少选择一条要并入的知识。")
    if len({item.id for item in duplicates}) != len(duplicates):
        raise ValueError("待并入知识存在重复选择。")
    if any(item.id == primary.id for item in duplicates):
        raise ValueError("待并入知识不能包含主知识自身。")
    expected_origin = getattr(primary, "knowledge_origin", "")
    expected_business_type = getattr(primary, "business_type", "")
    # 已发布主知识可以吸收待审核/草稿重复条目；待审核主知识只能吸收
    # 待审核/草稿条目；草稿主知识只能吸收草稿，避免把已发布知识误降级。
    allowed_statuses = {
        KnowledgeStatus.PUBLISHED: {
            KnowledgeStatus.PUBLISHED,
            KnowledgeStatus.REVIEW,
            KnowledgeStatus.DRAFT,
        },
        KnowledgeStatus.REVIEW: {
            KnowledgeStatus.REVIEW,
            KnowledgeStatus.DRAFT,
        },
        KnowledgeStatus.DRAFT: {KnowledgeStatus.DRAFT},
    }.get(primary.status, {primary.status})
    for item in duplicates:
        if getattr(item, "knowledge_origin", "") == "model_configuration":
            raise ValueError("机型配置信息不能参与知识点整合。")
        if getattr(item, "knowledge_origin", "") != expected_origin:
            raise ValueError("只能整合相同知识来源的条目。")
        if getattr(item, "business_type", "") != expected_business_type:
            raise ValueError("只能整合相同业务类型的条目。")
        if item.status not in allowed_statuses:
            raise ValueError(
                "已发布主知识可并入待审核/草稿重复条目；"
                "待审核主知识不能并入已发布条目。"
            )


def _candidate_payload(
    item: Knowledge,
    *,
    similarity: float | None = None,
    match_type: str = "semantic",
) -> dict[str, Any]:
    reply = _reply_of(item)
    return {
        "id": item.id,
        "title": item.title,
        "subtitles": list(getattr(item, "subtitles", None) or []),
        "status": item.status.value,
        "knowledge_origin": getattr(
            item,
            "knowledge_origin",
            "business_accumulation",
        ),
        "business_type": item.business_type,
        "category_id": item.category_id,
        "similarity": similarity,
        "match_type": match_type,
        "recommended_reply": reply[:300],
        "created_at": item.created_at.isoformat()
        if getattr(item, "created_at", None)
        else None,
    }


def find_merge_candidates(
    db: Session,
    primary: Knowledge,
    *,
    keyword: str | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """返回可并入主知识的候选条目。

    有标题向量时按标题语义相似度排序；没有向量或用户主动搜索时退化为
    标题/知识点前缀匹配，保证旧数据也可以使用整合功能。
    """

    if primary.status == KnowledgeStatus.PUBLISHED:
        candidate_statuses = [
            KnowledgeStatus.PUBLISHED,
            KnowledgeStatus.REVIEW,
            KnowledgeStatus.DRAFT,
        ]
    elif primary.status == KnowledgeStatus.REVIEW:
        candidate_statuses = [
            KnowledgeStatus.REVIEW,
            KnowledgeStatus.DRAFT,
        ]
    else:
        candidate_statuses = [primary.status]
    base_filters = [
        Knowledge.id != primary.id,
        Knowledge.status != KnowledgeStatus.DEPRECATED,
        Knowledge.status.in_(candidate_statuses),
        Knowledge.knowledge_origin == primary.knowledge_origin,
        Knowledge.business_type == primary.business_type,
        Knowledge.knowledge_origin != "model_configuration",
    ]
    keyword = str(keyword or "").strip()
    if keyword:
        like = f"%{keyword}%"
        rows = (
            db.query(Knowledge)
            .filter(*base_filters, Knowledge.title.ilike(like))
            .order_by(Knowledge.updated_at.desc())
            .limit(max(1, min(limit, 100)))
            .all()
        )
        return [
            _candidate_payload(
                item,
                match_type="keyword",
            )
            for item in rows
        ]

    embedding = (
        db.query(KnowledgeEmbedding)
        .filter(KnowledgeEmbedding.knowledge_id == primary.id)
        .order_by(
            (KnowledgeEmbedding.embedding_model == settings.EMBEDDING_MODEL).desc(),
            KnowledgeEmbedding.updated_at.desc(),
        )
        .first()
    )
    rows: list[tuple[Knowledge, float | None]] = []
    if (
        embedding is not None
        and embedding.title_embedding_vector is not None
    ):
        distance = KnowledgeEmbedding.title_embedding_vector.cosine_distance(
            embedding.title_embedding_vector
        )
        candidates = (
            db.query(Knowledge, (1 - distance).label("similarity"))
            .join(
                KnowledgeEmbedding,
                KnowledgeEmbedding.knowledge_id == Knowledge.id,
            )
            .filter(
                *base_filters,
                KnowledgeEmbedding.embedding_model
                == embedding.embedding_model,
                KnowledgeEmbedding.title_embedding_vector.isnot(None),
            )
            .order_by(distance)
            .limit(max(1, min(limit, 100)))
            .all()
        )
        rows = [
            (item, float(similarity) if similarity is not None else None)
            for item, similarity in candidates
        ]
    if not rows:
        prefix = knowledge_point_title(primary.title)[:12]
        if prefix:
            candidates = (
                db.query(Knowledge)
                .filter(*base_filters, Knowledge.title.ilike(f"%{prefix}%"))
                .order_by(Knowledge.updated_at.desc())
                .limit(max(1, min(limit, 100)))
                .all()
            )
            rows = [(item, None) for item in candidates]

    seen = {item.id for item, _ in rows}
    # 语义相似度之外，再补充标题前缀命中的条目，避免“漏液/外屏碎裂”这类
    # 描述差异被向量排序挤出候选列表。
    prefix = knowledge_point_title(primary.title)[:12]
    if prefix:
        extra = (
            db.query(Knowledge)
            .filter(*base_filters, Knowledge.title.ilike(f"%{prefix}%"))
            .order_by(Knowledge.updated_at.desc())
            .limit(10)
            .all()
        )
        for item in extra:
            if item.id not in seen:
                rows.append((item, None))
                seen.add(item.id)
    return [
        _candidate_payload(
            item,
            similarity=similarity,
            match_type="semantic" if similarity is not None else "prefix",
        )
        for item, similarity in rows
    ]
