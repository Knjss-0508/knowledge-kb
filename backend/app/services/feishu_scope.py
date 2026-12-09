"""飞书来源范围：自营按品类分表，聚合品类共用一套表。"""

from app.services.applicability import normalize_scope_key, scope_keys
from app.services.candidate_business import business_type_for_products


AGGREGATED_PRODUCT_NAME = "聚合回收"


def is_aggregated_product(product_name):
    return str(product_name or "").strip() == AGGREGATED_PRODUCT_NAME


def is_aggregated_source(source):
    return source.business_type == "aggregated" and is_aggregated_product(source.product_name)


def category_names(values):
    """将本地类目 ID 转为表内可维护的名称；只读缓存，不调用外部接口。"""
    from app.services.candidate_business import categories_from_manhattan

    result = []
    snapshot = None
    for value in values or []:
        name = ""
        if isinstance(value, dict):
            name = next((str(value[k]).strip() for k in (
                "categoryName", "category_name", "name", "label", "title", "text",
            ) if value.get(k)), "")
            identifier = next((value[k] for k in (
                "categoryId", "category_id", "id", "code", "value",
            ) if value.get(k) is not None), "")
        else:
            identifier = value
        if not name:
            text = str(identifier or "").strip()
            if business_type_for_products([text]) is not None:
                name = text
            else:
                if snapshot is None:
                    from app.routes.manhattan import _read_cache
                    snapshot = _read_cache()
                options = categories_from_manhattan([identifier], snapshot)
                if options:
                    option = options[0]
                    name = next((str(option[k]).strip() for k in (
                        "categoryName", "category_name", "name", "label",
                    ) if option.get(k)), "")
        if not name:
            raise ValueError("品类 ID 无法从本地品类缓存还原，请更新缓存并明确实际品类。")
        if name not in result:
            result.append(name)
    return result


def aggregated_category_names(values):
    generic = scope_keys(["聚合回收", "通用", "全部", "所有", "全品类", "*", "all", "any", "待确认", "其他", "不确定"], "category")
    if not values or any(
        isinstance(value, str) and (not normalize_scope_key(value) or normalize_scope_key(value) in generic)
        for value in values
    ):
        raise ValueError("聚合回收的适用范围须填写实际聚合品类，不能留空、填写通用或包含自营 12 品类。")
    names = category_names(values)
    if not names or any(
        name in {"聚合回收", "通用", "全部", "所有", "全品类", "*", "all", "any"}
        or business_type_for_products([name]) != "aggregated"
        for name in names
    ):
        raise ValueError("聚合回收的适用范围须填写实际聚合品类，不能留空、填写通用或包含自营 12 品类。")
    return names


def source_includes_categories(source, values):
    keys = scope_keys(values, "category")
    if not keys:
        return True
    try:
        names = category_names(values)
    except ValueError:
        # 未知 ID 不能绕过聚合来源的接管保护；投递/初始化时再明确阻止。
        return is_aggregated_source(source)
    if is_aggregated_source(source):
        return any(business_type_for_products([name]) != "self_operated" for name in names)
    return bool((keys | scope_keys(names, "category")) & scope_keys([source.product_name], "category"))


def category_keys(values):
    return scope_keys(category_names(values), "category")


def categories_overlap(left, right):
    return not left or not right or bool(category_keys(left) & category_keys(right))
