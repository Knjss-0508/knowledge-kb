from __future__ import annotations

import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any


_FIELD_KEYS = {
    "category": (
        "categoryId",
        "category_id",
        "id",
        "code",
        "value",
        "categoryName",
        "category_name",
        "name",
        "label",
        "title",
        "text",
    ),
    "brand": (
        "brandId",
        "brand_id",
        "id",
        "code",
        "value",
        "brandName",
        "brand_name",
        "name",
        "label",
        "title",
        "text",
    ),
    "model": (
        "modelId",
        "model_id",
        "id",
        "code",
        "value",
        "modelName",
        "model_name",
        "name",
        "label",
        "title",
        "text",
    ),
}
_EMPTY_SCOPE_KEYS = {
    "",
    "无",
    "未知",
    "暂无",
    "none",
    "null",
    "na",
}
_UNIVERSAL_SCOPE_KEYS = {
    "*",
    "all",
    "any",
    "全部",
    "所有",
    "通用",
    "全品类",
    "全品牌",
    "全机型",
}
_CATEGORY_ALIAS_GROUPS = (
    ("平板", "平板电脑"),
    ("笔记本", "笔记本电脑"),
)
SELF_OPERATED_CATEGORY_NAMES = frozenset(
    {
        "手机",
        "平板电脑",
        "耳机/耳麦",
        "笔记本",
        "游戏机",
        "游戏卡带",
        "单电/微单机身",
        "单反机身",
        "相机镜头",
        "手写笔",
        "学习机",
        "智能手表",
    }
)


_NORMALIZE_SCOPE_KEY_CACHE_MAXSIZE = 131072


@lru_cache(maxsize=_NORMALIZE_SCOPE_KEY_CACHE_MAXSIZE)
def _normalize_scope_key_cached(raw_value: str) -> str:
    """Pure string transform, memoized because it sits on a very hot path."""
    normalized = unicodedata.normalize("NFKC", raw_value).casefold().strip()
    compact = "".join(character for character in normalized if character.isalnum())
    return "" if compact in _EMPTY_SCOPE_KEYS else compact


def normalize_scope_key(value: Any) -> str:
    raw_value = "" if value is None else str(value)
    return _normalize_scope_key_cached(raw_value)


# 别名组是模块常量，归一化结果不会变化，因此在导入时预计算一次。
# 原实现每次调用 scope_keys 都重新归一化全部别名组，而 scope_keys 在
# resolve_applicability_scope 里按车型逐个调用，导致同一个常量被反复计算。
_NORMALIZED_CATEGORY_ALIAS_GROUPS: tuple[frozenset[str], ...] = tuple(
    frozenset(normalize_scope_key(alias) for alias in aliases)
    for aliases in _CATEGORY_ALIAS_GROUPS
)


def _iter_values(value: Any) -> Iterable[Any]:
    if value is None:
        return ()
    if isinstance(value, (list, tuple, set)):
        return value
    return (value,)


def scope_keys(values: Any, kind: str) -> set[str]:
    keys: set[str] = set()
    field_keys = _FIELD_KEYS[kind]
    for value in _iter_values(values):
        if isinstance(value, dict):
            nested_values = [value.get(key) for key in field_keys if key in value]
            keys.update(scope_keys(nested_values, kind))
            continue
        normalized = normalize_scope_key(value)
        if normalized:
            keys.add(normalized)
    if kind == "category" and keys:
        for normalized_aliases in _NORMALIZED_CATEGORY_ALIAS_GROUPS:
            if keys.intersection(normalized_aliases):
                keys.update(normalized_aliases)
    return keys


def _business_type_for_category(category: dict[str, Any]) -> str | None:
    category_ids = scope_keys(
        [
            category.get("categoryId"),
            category.get("category_id"),
            category.get("id"),
            category.get("code"),
            category.get("value"),
        ],
        "category",
    )
    category_name = next(
        (
            str(category.get(key) or "").strip()
            for key in (
                "categoryName",
                "category_name",
                "name",
                "label",
                "title",
                "text",
            )
            if str(category.get(key) or "").strip()
        ),
        "",
    )
    if not category_ids or not category_name:
        return None
    if category_name in SELF_OPERATED_CATEGORY_NAMES:
        return "self_operated"
    return "aggregated"


def _cache_group(cache: dict[str, Any], business_type: str) -> dict[str, Any]:
    grouped_options = cache.get("options_by_business_type")
    if isinstance(grouped_options, dict) and business_type in grouped_options:
        stored = grouped_options.get(business_type)
        stored = stored if isinstance(stored, dict) else {}
        return {
            "applicable_categories": list(
                stored.get("applicable_categories") or []
            ),
            "brands_by_category": dict(
                stored.get("brands_by_category") or {}
            ),
            "models": list(stored.get("models") or []),
        }

    raw_categories = [
        category
        for category in cache.get("applicable_categories") or []
        if isinstance(category, dict)
        and _business_type_for_category(category) == business_type
    ]
    categories = list(raw_categories)
    category_ids = {
        value
        for category in categories
        for value in scope_keys(
            [
                category.get("categoryId"),
                category.get("category_id"),
                category.get("id"),
            ],
            "category",
        )
    }

    raw_brands_by_category = cache.get("brands_by_category") or {}
    brands_by_category = {
        category_id: brands
        for category_id, brands in raw_brands_by_category.items()
        if not category_ids or normalize_scope_key(category_id) in category_ids
    }
    models = list(cache.get("models") or [])
    return {
        "applicable_categories": categories,
        "brands_by_category": brands_by_category,
        "models": models,
    }


def _matching_options(
    options: Iterable[Any],
    requested_keys: set[str],
    kind: str,
) -> list[dict[str, Any]]:
    if not requested_keys:
        return []
    return [
        option
        for option in options
        if isinstance(option, dict)
        and not scope_keys(option, kind).isdisjoint(requested_keys)
    ]


def _identifier_keys(option: dict[str, Any], kind: str) -> set[str]:
    prefix = {
        "category": "category",
        "brand": "brand",
        "model": "model",
    }[kind]
    return scope_keys(
        [
            option.get(f"{prefix}Id"),
            option.get(f"{prefix}_id"),
            option.get("id"),
        ],
        kind,
    )


def _option_identifier(option: dict[str, Any], kind: str) -> str:
    prefix = {
        "category": "category",
        "brand": "brand",
        "model": "model",
    }[kind]
    for key in (f"{prefix}Id", f"{prefix}_id", "id", "code", "value"):
        value = option.get(key)
        if value not in (None, ""):
            return str(value).strip()
    return ""


def _scope_value_text(value: Any, kind: str) -> str:
    if isinstance(value, dict):
        for key in _FIELD_KEYS[kind]:
            nested = value.get(key)
            if nested not in (None, ""):
                return str(nested).strip()
        return ""
    return "" if value is None else str(value).strip()


@dataclass(frozen=True)
class _CanonicalOption:
    identifier: str
    category_ids: frozenset[str] = frozenset()
    brand_ids: frozenset[str] = frozenset()


def _parent_identifiers(option: dict[str, Any], keys: tuple[str, ...]) -> set[str]:
    return {
        str(option.get(key)).strip()
        for key in keys
        if option.get(key) not in (None, "")
    }


def _index_option(
    index: dict[str, list[_CanonicalOption]],
    option: dict[str, Any],
    kind: str,
    *,
    category_ids: set[str] | None = None,
    brand_ids: set[str] | None = None,
) -> None:
    identifier = _option_identifier(option, kind)
    if not identifier:
        return
    candidate = _CanonicalOption(
        identifier=identifier,
        category_ids=frozenset(category_ids or ()),
        brand_ids=frozenset(brand_ids or ()),
    )
    for key in scope_keys(option, kind):
        index.setdefault(key, []).append(candidate)


def _canonicalize_indexed_values(
    values: Any,
    index: dict[str, list[_CanonicalOption]],
    kind: str,
    *,
    category_ids: set[str] | None = None,
    brand_ids: set[str] | None = None,
) -> tuple[list[str], set[str]]:
    canonical: list[str] = []
    seen: set[str] = set()
    matched_identifiers: set[str] = set()
    for value in _iter_values(values):
        raw_value = _scope_value_text(value, kind)
        if not raw_value:
            continue
        requested_key = normalize_scope_key(raw_value)
        identifiers = {
            candidate.identifier
            for candidate in index.get(requested_key, ())
            if (
                not category_ids
                or not candidate.category_ids
                or not candidate.category_ids.isdisjoint(category_ids)
            )
            if (
                not brand_ids
                or not candidate.brand_ids
                or not candidate.brand_ids.isdisjoint(brand_ids)
            )
        }
        if len(identifiers) == 1:
            resolved_value = next(iter(identifiers))
            matched_identifiers.add(resolved_value)
        else:
            resolved_value = raw_value
        if resolved_value in seen:
            continue
        seen.add(resolved_value)
        canonical.append(resolved_value)
    return canonical, matched_identifiers


class ApplicabilityCanonicalizer:
    """按业务缓存预建索引，供批量导入逐行复用。"""

    def __init__(self, cache: dict[str, Any], business_type: str):
        group = _cache_group(cache, business_type)
        self._category_index: dict[str, list[_CanonicalOption]] = {}
        self._brand_index: dict[str, list[_CanonicalOption]] = {}
        self._model_index: dict[str, list[_CanonicalOption]] = {}

        for category in group["applicable_categories"]:
            if isinstance(category, dict):
                _index_option(
                    self._category_index,
                    category,
                    "category",
                )

        for category_id, brands in (group["brands_by_category"] or {}).items():
            group_category_ids = {str(category_id).strip()}
            for brand in brands or []:
                if not isinstance(brand, dict):
                    continue
                category_ids = group_category_ids | _parent_identifiers(
                    brand,
                    ("categoryId", "category_id"),
                )
                _index_option(
                    self._brand_index,
                    brand,
                    "brand",
                    category_ids=category_ids,
                )

        for model in group["models"]:
            if not isinstance(model, dict):
                continue
            _index_option(
                self._model_index,
                model,
                "model",
                category_ids=_parent_identifiers(
                    model,
                    ("categoryId", "category_id"),
                ),
                brand_ids=_parent_identifiers(
                    model,
                    ("brandId", "brand_id"),
                ),
            )

    def canonicalize(
        self,
        *,
        category_values: Any = None,
        brand_values: Any = None,
        model_values: Any = None,
    ) -> dict[str, list[str]]:
        categories, category_ids = _canonicalize_indexed_values(
            category_values,
            self._category_index,
            "category",
        )
        requested_category_keys = scope_keys(category_values, "category")
        requested_brand_keys = scope_keys(brand_values, "brand")

        can_resolve_brands = not requested_category_keys or bool(category_ids)
        brands, brand_ids = _canonicalize_indexed_values(
            brand_values,
            self._brand_index if can_resolve_brands else {},
            "brand",
            category_ids=category_ids,
        )

        can_resolve_models = (
            can_resolve_brands
            and (not requested_brand_keys or bool(brand_ids))
        )
        models, _ = _canonicalize_indexed_values(
            model_values,
            self._model_index if can_resolve_models else {},
            "model",
            category_ids=category_ids,
            brand_ids=brand_ids,
        )

        return {
            "categories": categories,
            "brands": brands,
            "models": models,
        }


def build_applicability_canonicalizer(
    cache: dict[str, Any],
    business_type: str,
) -> ApplicabilityCanonicalizer:
    return ApplicabilityCanonicalizer(cache, business_type)


def canonicalize_applicability_values(
    cache: dict[str, Any],
    business_type: str,
    *,
    category_values: Any = None,
    brand_values: Any = None,
    model_values: Any = None,
) -> dict[str, list[str]]:
    """将唯一可识别的名称规范成 Manhattan ID，未知或歧义值原样保留。"""
    return build_applicability_canonicalizer(
        cache,
        business_type,
    ).canonicalize(
        category_values=category_values,
        brand_values=brand_values,
        model_values=model_values,
    )


_MODEL_POSITION_INDEX_MEMO: dict[str, Any] = {
    "cache": None,
    "business_type": None,
    "index": None,
}
_CAPTURE_MODEL_INDEX_MEMO: dict[str, Any] = {
    "cache": None,
    "business_type": None,
    "index": None,
}


def _model_position_index(
    cache: Any,
    business_type: str,
    models: list[Any],
    *,
    verification_only: bool = False,
) -> dict[str, list[int]]:
    """归一化车型键 -> 该车型在 models 中的位置，按缓存快照记忆一次。

    原实现每个请求都遍历全部车型（生产环境实测 31,321 个），每个车型调用
    scope_keys 三次，一次检索因此在应用层花掉约 122 ms。

    失效判定用**对象身份**：manhattan.py 的 _read_cache() 按
    (路径, mtime_ns, size) 记忆，缓存文件未变时返回的是同一个 dict 对象，
    文件变更时返回新的对象。这里同时持有 cache 的强引用，使 is 判断在
    条目存活期间始终可靠（dict 不支持弱引用，故不能用 WeakKeyDictionary）。
    """
    memo = _CAPTURE_MODEL_INDEX_MEMO if verification_only else _MODEL_POSITION_INDEX_MEMO
    if memo["cache"] is cache and memo["business_type"] == business_type and memo["index"] is not None:
        return memo["index"]

    index: dict[str, list[int]] = {}
    for position, model in enumerate(models):
        if not isinstance(model, dict):
            continue
        for model_key in scope_keys(model, "model"):
            index.setdefault(model_key, []).append(position)

    # 只保留一份，内存占用与缓存快照同量级
    memo.update(cache=cache, business_type=business_type, index=index)
    return index


def _verify_ungrouped_model_keys(
    cache: dict[str, Any], business_type: str, requested: set[str],
    category_ids: set[str], brand_ids: set[str],
) -> set[str]:
    """Use the root catalogue as evidence only, never to expand retrieval scope."""
    models = cache.get("models")
    if not requested or not category_ids or not brand_ids or not isinstance(models, list):
        return set()
    positions = _model_position_index(cache, business_type, models, verification_only=True)
    verified = set()
    for key in requested:
        for position in positions.get(key, ()):
            row = models[position]
            row_categories = scope_keys([row.get("categoryId"), row.get("category_id")], "category")
            row_brands = scope_keys([row.get("brandId"), row.get("brand_id")], "brand")
            if row_categories & category_ids and row_brands & brand_ids:
                verified.add(key)
                break
    return verified


def resolve_applicability_scope(
    cache: dict[str, Any],
    business_type: str,
    *,
    category_values: Any = None,
    brand_values: Any = None,
    model_values: Any = None,
    trusted_keys_out: dict[str, set[str]] | None = None,
) -> dict[str, set[str]]:
    """Resolve request keys; optionally report matched catalogue keys separately."""
    group = _cache_group(cache, business_type)

    requested_categories = scope_keys(category_values, "category")
    matching_categories = _matching_options(
        group["applicable_categories"],
        requested_categories,
        "category",
    )
    category_keys = set(requested_categories)
    category_ids: set[str] = set()
    for category in matching_categories:
        category_keys.update(scope_keys(category, "category"))
        category_ids.update(_identifier_keys(category, "category"))

    brand_options: list[dict[str, Any]] = []
    for category_id, brands in (group["brands_by_category"] or {}).items():
        normalized_category_id = normalize_scope_key(category_id)
        if category_ids and normalized_category_id not in category_ids:
            continue
        brand_options.extend(
            brand for brand in brands or [] if isinstance(brand, dict)
        )
    requested_brands = scope_keys(brand_values, "brand")
    matching_brands = _matching_options(
        brand_options,
        requested_brands,
        "brand",
    )
    brand_keys = set(requested_brands)
    brand_ids: set[str] = set()
    for brand in matching_brands:
        brand_keys.update(scope_keys(brand, "brand"))
        brand_ids.update(_identifier_keys(brand, "brand"))

    requested_models = scope_keys(model_values, "model")
    for brand_key in requested_brands:
        if brand_key.isdigit():
            continue
        for model_key in tuple(requested_models):
            if model_key.startswith(brand_key) and len(model_key) > len(brand_key):
                requested_models.add(model_key[len(brand_key) :])

    matching_models: list[dict[str, Any]] = []
    if requested_models:
        # 用车型索引直接取出候选，不再遍历全部车型。索引给出的候选集恰好是
        # 原实现中通过第三个判断（scope_keys(model, "model") 与 requested_models
        # 有交集）的那些车型；requested_models 为空时结果必然为空，整个循环可跳过。
        # sorted 保证 matching_models 的顺序与原实现一致。
        models = group["models"]
        position_index = _model_position_index(cache, business_type, models)
        matched_positions: set[int] = set()
        for model_key in requested_models:
            positions = position_index.get(model_key)
            if positions:
                matched_positions.update(positions)
        for position in sorted(matched_positions):
            model = models[position]
            model_category_ids = scope_keys(
                [model.get("categoryId"), model.get("category_id")],
                "category",
            )
            if category_ids and model_category_ids and model_category_ids.isdisjoint(category_ids):
                continue
            model_brand_ids = scope_keys(
                [model.get("brandId"), model.get("brand_id")],
                "brand",
            )
            if brand_ids and model_brand_ids and model_brand_ids.isdisjoint(brand_ids):
                continue
            matching_models.append(model)

    model_keys = set(requested_models)
    for model in matching_models:
        model_keys.update(scope_keys(model, "model"))

    if trusted_keys_out is not None:
        for layer, kind, matches in (
            ("categories", "category", matching_categories),
            ("brands", "brand", matching_brands),
            ("models", "model", matching_models),
        ):
            trusted_keys_out[layer] = {
                key for option in matches for key in scope_keys(option, kind)
            }
        if not group["models"]:
            trusted_keys_out["models"].update(_verify_ungrouped_model_keys(
                cache, business_type, model_keys, category_ids, brand_ids,
            ))

    return {
        "categories": category_keys,
        "brands": brand_keys,
        "models": model_keys,
    }


def applicability_layer_matches(
    stored_values: Any,
    requested_keys: set[str] | None,
    kind: str,
) -> bool:
    if not requested_keys:
        return True
    stored_keys = scope_keys(stored_values, kind)
    if not stored_keys or stored_keys.intersection(_UNIVERSAL_SCOPE_KEYS):
        return True
    return not stored_keys.isdisjoint(requested_keys)


def filter_applicable_rows(
    rows: Iterable[Any],
    *,
    category_keys: set[str] | None = None,
    brand_keys: set[str] | None = None,
    model_keys: set[str] | None = None,
) -> list[Any]:
    """Apply category -> brand -> model as an ordered applicability funnel."""
    filtered = list(rows)
    for attribute, requested_keys, kind in (
        ("applicable_categories", category_keys, "category"),
        ("applicable_brands", brand_keys, "brand"),
        ("applicable_models", model_keys, "model"),
    ):
        if not requested_keys:
            continue
        filtered = [
            row
            for row in filtered
            if applicability_layer_matches(
                getattr(row, attribute, None),
                requested_keys,
                kind,
            )
        ]
        if not filtered:
            break
    return filtered
