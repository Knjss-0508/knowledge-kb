"""普通 Sheets 以媒体链接保存富内容，回流沿用本地媒体身份和说明。"""

from copy import deepcopy
import ipaddress
from urllib.parse import quote, unquote, urlsplit

from app.core.config import settings
from app.models.knowledge import KnowledgeMedia
from app.services.knowledge_excel import _export_content
from app.services.knowledge_excel import _is_safe_external_url


def media_base_url():
    value = settings.FEISHU_MEDIA_BASE_URL.strip().rstrip("/")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("历史媒体需要配置 FEISHU_MEDIA_BASE_URL 为可长期访问的中台 HTTPS 地址。")
    if parsed.hostname.lower() in {"localhost", "localhost.localdomain"} or parsed.hostname.lower().endswith(".localhost"):
        raise ValueError("飞书媒体地址不能使用本机地址。")
    try:
        address = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("飞书媒体地址不能使用内部 IP。")
    return value


def export_content(db, content, *, knowledge_id=None):
    if not isinstance(content, dict):
        return _export_content(content)
    converted = deepcopy(content)
    for block in converted.get("blocks", []):
        if not isinstance(block, dict):
            raise ValueError("存在尚未支持的内容块。")
        if block.get("type") not in {"text", "image", "video"}:
            raise ValueError("存在尚未支持的内容块。")
        if block.get("external_url") and not _is_safe_external_url(block["external_url"]):
            raise ValueError("媒体链接不是有效的外部 HTTPS 地址。")
        if block.get("type") not in {"image", "video"} or block.get("external_url"):
            continue
        media_id = str(block.get("media_id") or "").removeprefix("/uploads/")
        query = db.query(KnowledgeMedia).filter(
            (KnowledgeMedia.id == media_id) | (KnowledgeMedia.filename == media_id),
        )
        if knowledge_id:
            query = query.filter(KnowledgeMedia.knowledge_id == knowledge_id)
        matches = query.all()
        if len(matches) != 1 or matches[0].media_type != block["type"]:
            raise ValueError("本地媒体不存在、类型不符或不属于该知识，请先对账。")
        block["external_url"] = media_base_url() + "/uploads/" + quote(matches[0].filename, safe="")
    return _export_content(converted)


def restore_media(db, content, target):
    if not target:
        return content
    originals = {}
    for block in (target.content or {}).get("blocks", []):
        if isinstance(block, dict) and block.get("type") in {"image", "video"} and block.get("media_id"):
            media_id = str(block["media_id"]).removeprefix("/uploads/")
            media = db.query(KnowledgeMedia).filter(
                KnowledgeMedia.knowledge_id == target.id,
                (KnowledgeMedia.id == media_id) | (KnowledgeMedia.filename == media_id),
            ).first()
            if not media:
                raise ValueError("历史媒体身份缺失，不能覆盖原内容。")
            originals[media.filename] = block
    if not originals:
        return content
    base = media_base_url() + "/uploads/"
    result = deepcopy(content)
    retained = set()
    for block in result.get("blocks", []):
        url = block.get("external_url", "")
        if not url.startswith(base):
            continue
        filename = unquote(url[len(base):])
        old = originals.get(filename)
        if old and old["type"] == block["type"]:
            block.clear()
            block.update(deepcopy(old))
            retained.add(filename)
    if not target.feishu_source_id and retained != set(originals):
        raise ValueError("首次接管的正文未包含全部历史媒体，请先核对飞书内容。")
    return result
