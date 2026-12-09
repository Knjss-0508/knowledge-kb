from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.knowledge import BusinessType
from app.services.candidate_business import business_type_for_products
from app.services.feishu_scope import AGGREGATED_PRODUCT_NAME


ChangeType = Literal["新增", "修改", "融合", "停用", "恢复"]


class FeishuSourceWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    business_type: BusinessType
    product_name: str = Field(min_length=1, max_length=128)
    draft_url: str = Field(max_length=2048)
    draft_sheet: str = Field(default="Sheet1", min_length=1, max_length=128)
    formal_url: str = Field(max_length=2048)
    formal_sheet: str = Field(default="知识库主表", min_length=1, max_length=128)
    nonstandard_sheet: str = Field(default="", max_length=128, deprecated=True,
                                   description="仅保留既有历史正文表的同步对账绑定，不再作为发布落点")
    inactive_sheet: str = Field(default="", max_length=128)
    active_status: str = Field(default="生效中", min_length=1, max_length=32)
    inactive_status: str = Field(default="已停用", min_length=1, max_length=32)
    pending_status: str = Field(default="待审核", min_length=1, max_length=32)
    approval_status: str = Field(default="已审核", min_length=1, max_length=32)
    enabled: bool = True
    publish_enabled: bool = False
    takeover_enabled: bool = False

    @field_validator("*", mode="before")
    @classmethod
    def strip_strings(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("draft_url", "formal_url")
    @classmethod
    def validate_feishu_url(cls, value: str) -> str:
        url = urlsplit(value)
        host = url.hostname or ""
        if (url.scheme != "https" or not host.endswith(".feishu.cn")
                or url.username or url.password or url.port
                or not url.path.startswith(("/wiki/", "/sheets/"))):
            raise ValueError("请填写飞书知识库或电子表格的 HTTPS 链接")
        return value

    @model_validator(mode="after")
    def distinct_states(self):
        names = [self.formal_sheet, self.nonstandard_sheet, self.inactive_sheet]
        names = [name for name in names if name]
        if len(names) != len(set(names)):
            raise ValueError("知识库主表、历史正文表、已禁用工作表不能重复绑定")
        if set(names) & {"个性化配置信息", "机型配置信息", "品牌ID", "变更记录", "基本定义"}:
            raise ValueError("机型配置、字典及辅助工作表不能作为知识正文工作表")
        if self.enabled and self.business_type == "aggregated" and self.product_name != AGGREGATED_PRODUCT_NAME:
            raise ValueError("所有聚合品类共用一个来源，来源品类请填写“聚合回收”，实际品类写在表内“适用范围”。")
        if self.enabled and self.business_type == "self_operated" and business_type_for_products([self.product_name]) != "self_operated":
            raise ValueError("自营回收仅支持既定 12 品类，其余品类请使用“聚合回收”来源。")
        if self.active_status == self.inactive_status:
            raise ValueError("生效与失效状态不能相同")
        if self.pending_status == self.approval_status:
            raise ValueError("待审核与已审核状态不能相同")
        return self


class FeishuDraftCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_id: str = Field(min_length=1, max_length=64)
    target_knowledge_id: str | None = Field(default=None, max_length=64)
    base_version: str = Field(default="", max_length=64)
    change_type: ChangeType
    correlation_key: str | None = Field(default=None, max_length=64)
    request_id: str | None = Field(default=None, max_length=128)
    fields: dict[str, str]
    deliver: bool = Field(
        default=False, description="创建后是否立即投递飞书草稿箱",
    )

    @model_validator(mode="after")
    def target_required(self):
        if self.change_type != "新增" and not self.target_knowledge_id:
            raise ValueError("修改/融合/停用/恢复必须指定原知识")
        if self.change_type == "新增" and self.target_knowledge_id:
            raise ValueError("新增草稿不能绑定原知识")
        if self.change_type in {"修改", "融合", "停用", "恢复"} and not self.base_version:
            raise ValueError("修订类草稿必须提供目标知识的基准版本")
        return self


class FeishuScheduleWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    frequency: Literal["daily", "weekly", "monthly"] = "daily"
    time: str = Field(default="22:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    weekday: int = Field(default=1, ge=1, le=7)
    monthday: int = Field(default=1, ge=1, le=31)
    month_end: bool = False
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"


class BaselineConfirm(BaseModel):
    digest: str = Field(min_length=64, max_length=64)


class PendingDraftTransfer(BaseModel):
    knowledge_ids: list[str] = Field(min_length=1, max_length=100)
