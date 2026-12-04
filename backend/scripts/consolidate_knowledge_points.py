"""扫描/执行知识点整合。

默认只扫描并输出报告，不修改数据库。确认某个知识点的条目后，可用
``--primary`` 和 ``--duplicates`` 精确执行整合。

示例：

    python backend/scripts/consolidate_knowledge_points.py --scan
    python backend/scripts/consolidate_knowledge_points.py \
        --primary A-24130 --duplicates A-22440 A-24651 A-24880 --apply
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace


BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _load_database_url() -> None:
    """允许在仓库根目录直接运行脚本。"""

    if os.environ.get("DATABASE_URL"):
        return
    env_path = BACKEND_DIR.parent / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        if line.strip().startswith("DATABASE_URL="):
            os.environ["DATABASE_URL"] = line.split("=", 1)[1].strip()
            return


_load_database_url()

from app.core.database import SessionLocal  # noqa: E402
from app.models.knowledge import Knowledge, KnowledgeStatus  # noqa: E402
from app.routes.knowledge import (  # noqa: E402
    _apply_consolidation_plan,
    _merge_rows,
)
from app.services.knowledge_consolidation import (  # noqa: E402
    build_plan,
    knowledge_point_title,
    suggest_title,
    validate_merge_items,
)


@dataclass
class Group:
    key: str
    title: str
    primary_id: str
    primary_title: str
    item_ids: list[str]
    items: list[dict]


def _alias_key(value: str) -> str:
    return re.sub(r"[\s\W_]+", "", str(value or ""), flags=re.UNICODE).lower()


def _load_scan_items(db) -> list[SimpleNamespace]:
    """只读取分组需要的字段，避免把正文和媒体全部加载进内存。"""

    rows = (
        db.query(
            Knowledge.id,
            Knowledge.title,
            Knowledge.subtitles,
            Knowledge.knowledge_origin,
            Knowledge.business_type,
            Knowledge.status,
            Knowledge.category_id,
            Knowledge.created_at,
            Knowledge.updated_at,
        )
        .filter(
            Knowledge.knowledge_origin.in_(
                ["business_accumulation", "headquarters_standard"]
            ),
            Knowledge.knowledge_origin != "model_configuration",
            Knowledge.status.in_(
                [
                    KnowledgeStatus.PUBLISHED,
                    KnowledgeStatus.REVIEW,
                    KnowledgeStatus.DRAFT,
                ]
            ),
        )
        .all()
    )
    return [
        SimpleNamespace(
            id=row.id,
            title=row.title,
            subtitles=row.subtitles,
            knowledge_origin=row.knowledge_origin,
            business_type=row.business_type,
            status=row.status,
            category_id=row.category_id,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )
        for row in rows
    ]


def scan_groups(
    items: list[Knowledge],
    *,
    min_title_length: int = 6,
) -> list[Group]:
    buckets: dict[tuple[str, str], list[Knowledge]] = defaultdict(list)
    for item in items:
        buckets[
            (item.knowledge_origin, item.business_type)
        ].append(item)

    groups: list[Group] = []
    for bucket in buckets.values():
        normalized = {
            item.id: knowledge_point_title(item.title) for item in bucket
        }
        by_key: dict[str, list[Knowledge]] = defaultdict(list)
        for item in bucket:
            by_key[normalized[item.id]].append(item)

        candidates: dict[tuple[str, ...], Group] = {}
        for canonical, exact_items in by_key.items():
            covered = list(exact_items)
            if len(canonical) >= min_title_length:
                for item in bucket:
                    key = normalized[item.id]
                    if (
                        key != canonical
                        and key.startswith(canonical)
                        and len(key) > len(canonical) + 1
                    ):
                        covered.append(item)
            if len(covered) < 2:
                continue
            deduped = {item.id: item for item in covered}
            status_rank = {
                KnowledgeStatus.PUBLISHED: 0,
                KnowledgeStatus.REVIEW: 1,
                KnowledgeStatus.DRAFT: 2,
            }
            ordered = sorted(
                deduped.values(),
                key=lambda item: (
                    status_rank.get(item.status, 9),
                    len(knowledge_point_title(item.title)),
                    item.created_at or item.updated_at or item.id,
                ),
            )
            item_ids = tuple(sorted(deduped))
            group = Group(
                key=canonical,
                title=suggest_title(ordered),
                primary_id=ordered[0].id,
                primary_title=ordered[0].title,
                item_ids=list(item_ids),
                items=[
                    {
                        "id": item.id,
                        "title": item.title,
                        "status": item.status.value,
                        "category_id": item.category_id,
                        "subtitles": list(item.subtitles or []),
                    }
                    for item in ordered
                ],
            )
            existing = candidates.get(item_ids)
            if existing is None or len(group.key) > len(existing.key):
                candidates[item_ids] = group

        ordered_candidates = sorted(
            candidates.values(),
            key=lambda group: (-len(group.item_ids), group.key),
        )
        kept: list[Group] = []
        for group in ordered_candidates:
            ids = set(group.item_ids)
            if any(ids <= set(other.item_ids) for other in kept):
                continue
            kept.append(group)
        groups.extend(kept)
    return sorted(groups, key=lambda group: (-len(group.item_ids), group.key))


def _print_groups(groups: list[Group], *, limit: int) -> None:
    total_items = sum(len(group.item_ids) for group in groups)
    print(
        f"发现 {len(groups)} 组可整合知识点，涉及 {total_items} 条知识。",
        flush=True,
    )
    for index, group in enumerate(groups[:limit], start=1):
        print(
            f"\n[{index}] {group.title}  ({len(group.item_ids)} 条)",
            flush=True,
        )
        print(
            f"    建议主知识：{group.primary_id} · {group.primary_title}",
            flush=True,
        )
        for item in group.items:
            marker = "*" if item["id"] == group.primary_id else "-"
            print(
                f"    {marker} {item['id']} · {item['status']} · {item['title']}",
                flush=True,
            )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="扫描或执行知识点整合，默认只扫描。"
    )
    parser.add_argument("--scan", action="store_true", help="扫描重复知识点")
    parser.add_argument("--apply", action="store_true", help="执行整合")
    parser.add_argument(
        "--apply-exact-groups",
        action="store_true",
        help="自动整合标题归一化后完全相同的知识组（要求状态一致）",
    )
    parser.add_argument("--primary", help="主知识 ID")
    parser.add_argument(
        "--duplicates",
        nargs="+",
        default=[],
        help="要并入主知识的知识 ID",
    )
    parser.add_argument("--title", help="整合后的主标题")
    parser.add_argument(
        "--recommended-reply",
        help="整合后保留的唯一推荐回复",
    )
    parser.add_argument("--actor", default="consolidation-script")
    parser.add_argument("--limit", type=int, default=60)
    parser.add_argument(
        "--min-title-length",
        type=int,
        default=6,
        help="按共同前缀聚合时，知识点标题的最短长度",
    )
    parser.add_argument(
        "--json-out",
        default="outputs/knowledge-consolidation-scan.json",
        help="扫描报告输出路径；传空字符串不写文件",
    )
    args = parser.parse_args()

    db = SessionLocal()
    try:
        if args.apply_exact_groups:
            items = _load_scan_items(db)
            groups = scan_groups(
                items,
                min_title_length=args.min_title_length,
            )
            applied_groups = 0
            applied_items = 0
            for group in groups:
                normalized = {
                    _alias_key(item["title"]) for item in group.items
                }
                if len(normalized) != 1:
                    continue
                primary, duplicates = _merge_rows(
                    db,
                    group.primary_id,
                    [
                        item_id
                        for item_id in group.item_ids
                        if item_id != group.primary_id
                    ],
                    lock=True,
                )
                try:
                    validate_merge_items(primary, duplicates)
                except ValueError as exc:
                    print(
                        f"跳过：{group.title}（{exc}）",
                        flush=True,
                    )
                    continue
                plan = build_plan(primary, duplicates)
                _apply_consolidation_plan(
                    db,
                    primary,
                    duplicates,
                    plan,
                    actor=args.actor,
                )
                db.commit()
                applied_groups += 1
                applied_items += len(group.item_ids)
                print(
                    f"已整合：{plan.title}（{len(group.item_ids)} 条）",
                    flush=True,
                )
            print(
                f"完成：{applied_groups} 组，{applied_items} 条知识。",
                flush=True,
            )
            return 0

        if args.primary:
            if not args.duplicates:
                parser.error("--primary 必须配合 --duplicates 使用")
            if not args.apply:
                parser.error("精确整合需要同时传入 --apply")
            primary, duplicates = _merge_rows(
                db,
                args.primary,
                args.duplicates,
                lock=True,
            )
            validate_merge_items(primary, duplicates)
            plan = build_plan(
                primary,
                duplicates,
                title=args.title,
                recommended_reply=args.recommended_reply,
            )
            print(f"主知识：{primary.id} · {primary.title}", flush=True)
            print(f"整合标题：{plan.title}", flush=True)
            print(f"副标题：{len(plan.subtitles)} 条", flush=True)
            print(
                f"待并入：{'、'.join(item.id for item in duplicates)}",
                flush=True,
            )
            _apply_consolidation_plan(
                db,
                primary,
                duplicates,
                plan,
                actor=args.actor,
            )
            db.commit()
            print("整合完成。", flush=True)
            return 0

        items = _load_scan_items(db)
        groups = scan_groups(
            items,
            min_title_length=args.min_title_length,
        )
        _print_groups(groups, limit=max(1, args.limit))
        if args.json_out:
            output = Path(args.json_out)
            if not output.is_absolute():
                output = BACKEND_DIR.parent / output
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps(
                    [asdict(group) for group in groups],
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            print(f"\n扫描报告：{output}", flush=True)
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
