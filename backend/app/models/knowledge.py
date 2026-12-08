import enum
from datetime import datetime

from sqlalchemy import (
    Column, String, Text, Enum, Float, Integer, DateTime,
    CheckConstraint, ForeignKey, Index, JSON, LargeBinary, UniqueConstraint,
    text,
)
from sqlalchemy.orm import relationship
from pgvector.sqlalchemy import Vector

from app.core.database import Base
from app.core.config import settings


class KnowledgeStatus(str, enum.Enum):
    DRAFT = "draft"
    REVIEW = "review"
    PUBLISHED = "published"
    DEPRECATED = "deprecated"


class Knowledge(Base):
    __tablename__ = "knowledge_items"

    id = Column(String(64), primary_key=True)
    knowledge_origin = Column(String(32), nullable=False, index=True)
    business_type = Column(String(32), nullable=False, index=True)
    title = Column(String(256), nullable=False, index=True)
    subtitles = Column(JSON, default=list, nullable=True)
    content = Column(JSON, nullable=False, default=dict)
    # content blocks 支持三种类型；媒体可引用本地 media_id，也可使用 HTTPS external_url:
    # {"type":"text", "value":"文本内容"}
    # {"type":"image", "media_id":"media-xxx", "alt":"图片描述", "caption":"图片说明文字"}
    # {"type":"image", "external_url":"https://cdn.example.com/image.png", "alt":"图片描述", "caption":"图片说明文字"}
    # {"type":"video", "media_id":"media-xxx", "alt":"视频描述", "caption":"视频说明文字", "duration":"03:20"}
    # {"type":"video", "external_url":"https://cdn.example.com/demo.mp4", "alt":"视频描述", "caption":"视频说明文字"}
    category_id = Column(String(64), ForeignKey("categories.id"), nullable=False, index=True)
    status = Column(Enum(KnowledgeStatus), default=KnowledgeStatus.DRAFT, index=True)
    source = Column(String(32), default="manual")
    source_session_id = Column(String(128), nullable=True)
    quality_score = Column(Float, default=0.0)
    applicable_scenes = Column(JSON, default=list)
    applicable_categories = Column(JSON, default=list)
    applicable_brands = Column(JSON, default=list)
    applicable_models = Column(JSON, default=list)
    related_standard_items = Column(JSON, default=list)
    # Excel 来源可选标识：与系统生成的 A-xxxxx 知识 ID 绑定，手工录入可为空。
    source_topic_key = Column(String(512), nullable=True, index=True)
    source_record_id = Column(String(256), nullable=True, index=True)
    source_knowledge_key = Column(String(512), nullable=True, index=True)
    # Excel 源表的原始列值，仅用于追溯和导出，不在前端知识表单展示。
    source_fields = Column(JSON, default=dict)
    # 飞书统一知识库托管：来源、知识关联键（不可变）、同步元数据。
    # feishu_record_key 保存草稿表/正式表共用的「知识关联键」（新建 K-00001，旧键沿用），
    # 不是行号、标题或中台 ID；发布/更新/回填均按它定位。
    feishu_source_id = Column(String(64), nullable=True, index=True)
    feishu_record_key = Column(String(256), nullable=True)
    feishu_metadata = Column(JSON, default=dict, nullable=True)
    deduplication_metadata = Column(JSON, default=dict)
    created_by = Column(String(128), nullable=False)
    updated_by = Column(String(128), nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    created_at = Column(DateTime, default=datetime.utcnow)

    category = relationship("Category", back_populates="knowledge_items")
    tags = relationship("KnowledgeTag", back_populates="knowledge_item", cascade="all, delete-orphan")
    usage_stats = relationship("UsageStat", back_populates="knowledge_item", uselist=False, cascade="all, delete-orphan")
    media = relationship("KnowledgeMedia", back_populates="knowledge_item", cascade="all, delete-orphan")
    change_logs = relationship("KnowledgeChangeLog", back_populates="knowledge_item", cascade="all, delete-orphan")
    embeddings = relationship("KnowledgeEmbedding", back_populates="knowledge_item", cascade="all, delete-orphan")
    search_embeddings = relationship("KnowledgeSearchEmbedding", back_populates="knowledge_item", cascade="all, delete-orphan")
    vector_tasks = relationship("KnowledgeVectorTask", back_populates="knowledge_item", cascade="all, delete-orphan")
    deduplication_feedbacks = relationship(
        "KnowledgeDeduplicationFeedback",
        back_populates="knowledge_item",
        foreign_keys="KnowledgeDeduplicationFeedback.knowledge_id",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        UniqueConstraint(
            "feishu_source_id", "feishu_record_key",
            name="uq_knowledge_feishu_record",
        ),
        CheckConstraint(
            "knowledge_origin IN "
            "('headquarters_standard', 'business_accumulation', "
            "'model_configuration')",
            name="ck_knowledge_items_knowledge_origin",
        ),
        CheckConstraint(
            "business_type IN ('self_operated', 'aggregated')",
            name="ck_knowledge_items_business_type",
        ),
        Index(
            "uq_knowledge_items_model_configuration_source_knowledge_key",
            "source_knowledge_key",
            unique=True,
            sqlite_where=text(
                "knowledge_origin = 'model_configuration' "
                "AND source_knowledge_key IS NOT NULL"
            ),
            postgresql_where=text(
                "knowledge_origin = 'model_configuration' "
                "AND source_knowledge_key IS NOT NULL"
            ),
        ),
    )


class KnowledgeChangeLog(Base):
    __tablename__ = "knowledge_change_logs"

    id = Column(String(64), primary_key=True)
    knowledge_id = Column(String(64), ForeignKey("knowledge_items.id"), nullable=False, index=True)
    changed_by = Column(String(128), nullable=False)
    changed_fields = Column(JSON, default=list, nullable=False)
    before_data = Column(JSON, default=dict, nullable=False)
    after_data = Column(JSON, default=dict, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)

    knowledge_item = relationship("Knowledge", back_populates="change_logs")


class KnowledgeEmbedding(Base):
    __tablename__ = "knowledge_embeddings"

    id = Column(String(64), primary_key=True)
    knowledge_id = Column(String(64), ForeignKey("knowledge_items.id"), nullable=False, index=True)
    embedding_model = Column(String(256), nullable=False, index=True)
    embedding_dimension = Column(Integer, nullable=False)
    content_hash = Column(String(64), nullable=False, index=True)
    embedding = Column(JSON, nullable=False)
    embedding_vector = Column(Vector(settings.EMBEDDING_DIMENSIONS), nullable=True)
    title_embedding_vector = Column(Vector(settings.EMBEDDING_DIMENSIONS), nullable=True)
    content_embedding_vector = Column(Vector(settings.EMBEDDING_DIMENSIONS), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    knowledge_item = relationship("Knowledge", back_populates="embeddings")

    __table_args__ = (
        UniqueConstraint("knowledge_id", "embedding_model", name="uq_knowledge_embedding_model"),
    )


class KnowledgeSearchEmbedding(Base):
    """检索专用向量：副标题问法和正文分块与查重向量分开保存。"""

    __tablename__ = "knowledge_search_embeddings"

    id = Column(String(64), primary_key=True)
    knowledge_id = Column(String(64), ForeignKey("knowledge_items.id"), nullable=False, index=True)
    embedding_model = Column(String(256), nullable=False, index=True)
    embedding_kind = Column(String(32), nullable=False, index=True)
    chunk_index = Column(Integer, nullable=False, default=0)
    content_hash = Column(String(64), nullable=False, index=True)
    source_text = Column(Text, nullable=False)
    embedding_dimension = Column(Integer, nullable=False)
    embedding = Column(JSON, nullable=False)
    embedding_vector = Column(Vector(settings.EMBEDDING_DIMENSIONS), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    knowledge_item = relationship("Knowledge", back_populates="search_embeddings")

    __table_args__ = (
        UniqueConstraint(
            "knowledge_id",
            "embedding_model",
            "embedding_kind",
            "chunk_index",
            name="uq_knowledge_search_embedding",
        ),
    )


class KnowledgeVectorTask(Base):
    """持久化人工知识向量/查重任务。

    知识内容先写入主表，再由后台 worker 生成查重和检索向量。任务携带
    提交时的内容哈希，worker 在落库前会再次比对当前知识哈希，避免旧任务
    覆盖后续编辑产生的新内容。
    """

    __tablename__ = "knowledge_vector_tasks"

    id = Column(String(64), primary_key=True)
    knowledge_id = Column(String(64), ForeignKey("knowledge_items.id"), nullable=False, index=True)
    task_type = Column(String(32), nullable=False, default="manual_vectorization")
    content_hash = Column(String(64), nullable=False, index=True)
    status = Column(String(32), nullable=False, default="queued", index=True)
    attempt_count = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    lease_expires_at = Column(DateTime, nullable=True, index=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    error_message = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    knowledge_item = relationship("Knowledge", back_populates="vector_tasks")

    __table_args__ = (
        CheckConstraint(
            "task_type IN ('manual_vectorization')",
            name="ck_knowledge_vector_task_type",
        ),
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'failed', 'superseded')",
            name="ck_knowledge_vector_task_status",
        ),
    )


class KnowledgeDeduplicationFeedback(Base):
    __tablename__ = "knowledge_deduplication_feedback"

    id = Column(String(64), primary_key=True)
    knowledge_id = Column(String(64), ForeignKey("knowledge_items.id"), nullable=False, index=True)
    matched_knowledge_id = Column(String(64), ForeignKey("knowledge_items.id"), nullable=False, index=True)
    verdict = Column(String(32), nullable=False, default="different")
    reason = Column(Text, nullable=False)
    submitted_by = Column(String(128), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    knowledge_item = relationship(
        "Knowledge",
        back_populates="deduplication_feedbacks",
        foreign_keys=[knowledge_id],
    )

    __table_args__ = (
        UniqueConstraint(
            "knowledge_id",
            "matched_knowledge_id",
            "submitted_by",
            name="uq_dedup_feedback_submitter",
        ),
    )


class KnowledgeMedia(Base):
    """知识条目关联的媒体文件(图片/视频)"""
    __tablename__ = "knowledge_media"

    id = Column(String(64), primary_key=True)
    knowledge_id = Column(String(64), ForeignKey("knowledge_items.id"), nullable=False, index=True)
    media_type = Column(String(16), nullable=False)  # image / video
    filename = Column(String(256), nullable=False)
    original_name = Column(String(256), nullable=False)
    file_path = Column(String(512), nullable=False)
    file_size = Column(Integer, default=0)
    mime_type = Column(String(128), default="image/png")
    alt = Column(String(256), default="")
    caption = Column(Text, default="")  # 媒体描述/说明文字
    duration = Column(String(32), default="")  # 视频时长，如 "03:20"
    sort_order = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)

    knowledge_item = relationship("Knowledge", back_populates="media")

    __table_args__ = (
        UniqueConstraint("filename", name="uq_knowledge_media_filename"),
    )


class MediaUploadStaging(Base):
    """已写入对象存储、等待知识事务消费的临时媒体。"""

    __tablename__ = "media_upload_staging"

    id = Column(String(64), primary_key=True)
    username = Column(String(128), nullable=False, index=True)
    storage_backend = Column(String(16), nullable=False)
    storage_key = Column(String(512), nullable=False)
    filename = Column(String(256), nullable=False)
    status = Column(String(16), nullable=False, default="uploading")
    media_type = Column(String(16), nullable=False)
    original_name = Column(String(256), nullable=False)
    file_size = Column(Integer, nullable=False, default=0)
    mime_type = Column(String(128), nullable=False, default="image/png")
    alt = Column(String(256), nullable=False, default="")
    caption = Column(Text, nullable=False, default="")
    expires_at = Column(DateTime, nullable=False, index=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "filename",
            name="uq_media_upload_staging_filename",
        ),
        CheckConstraint(
            "status IN ('uploading', 'ready')",
            name="ck_media_upload_staging_status",
        ),
    )


class MediaDeletionTask(Base):
    """媒体对象删除 outbox，业务事务提交后由后台幂等重试。"""

    __tablename__ = "media_deletion_tasks"

    id = Column(String(64), primary_key=True)
    storage_backend = Column(String(16), nullable=False, index=True)
    storage_key = Column(String(512), nullable=False)
    filename = Column(String(256), nullable=False)
    attempt_count = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    last_error = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class KnowledgeImportTask(Base):
    """持久化 Excel 文件与处理进度，前端断开后仍可由后台继续导入。"""

    __tablename__ = "knowledge_import_tasks"

    id = Column(String(64), primary_key=True)
    import_type = Column(
        String(32),
        nullable=False,
        default="knowledge",
        index=True,
    )
    created_by = Column(String(128), nullable=False, index=True)
    original_filename = Column(String(256), nullable=False)
    file_size = Column(Integer, nullable=False, default=0)
    file_sha256 = Column(String(64), nullable=False, index=True)
    file_content = Column(LargeBinary, nullable=False)
    status = Column(String(32), nullable=False, default="queued", index=True)
    total_rows = Column(Integer, nullable=False, default=0)
    processed_rows = Column(Integer, nullable=False, default=0)
    imported = Column(Integer, nullable=False, default=0)
    review_required = Column(Integer, nullable=False, default=0)
    pending_review = Column(Integer, nullable=False, default=0)
    deprecated = Column(Integer, nullable=False, default=0)
    failed = Column(Integer, nullable=False, default=0)
    created = Column(Integer, nullable=False, default=0)
    updated = Column(Integer, nullable=False, default=0)
    unchanged = Column(Integer, nullable=False, default=0)
    results = Column(JSON, nullable=False, default=list)
    retry_rows = Column(JSON, nullable=False, default=list)
    error_message = Column(Text, nullable=False, default="")
    attempt_count = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    lease_expires_at = Column(DateTime, nullable=True, index=True)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'completed', 'completed_with_errors', 'failed', 'cancelled')",
            name="ck_knowledge_import_task_status",
        ),
        CheckConstraint(
            "import_type IN "
            "('knowledge', 'knowledge_update', 'model_configuration')",
            name="ck_knowledge_import_task_import_type",
        ),
    )


class Category(Base):
    __tablename__ = "categories"

    id = Column(String(64), primary_key=True)
    name = Column(String(128), nullable=False)
    parent_id = Column(String(64), ForeignKey("categories.id"), nullable=True, index=True)
    level = Column(Integer, default=1)
    sort_order = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)

    children = relationship("Category", backref="parent", remote_side="Category.id")
    knowledge_items = relationship("Knowledge", back_populates="category")

    __table_args__ = (
        UniqueConstraint("name", "parent_id", name="uq_category_name_parent"),
    )


class TagDimension(Base):
    __tablename__ = "tag_dimensions"

    id = Column(String(64), primary_key=True)
    name = Column(String(64), nullable=False, unique=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    values = relationship("TagValue", back_populates="dimension", cascade="all, delete-orphan")


class TagValue(Base):
    __tablename__ = "tag_values"

    id = Column(String(64), primary_key=True)
    dimension_id = Column(String(64), ForeignKey("tag_dimensions.id"), nullable=False, index=True)
    value = Column(String(128), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    dimension = relationship("TagDimension", back_populates="values")

    __table_args__ = (
        UniqueConstraint("dimension_id", "value", name="uq_tag_value_per_dim"),
    )


class KnowledgeTag(Base):
    __tablename__ = "knowledge_tags"

    id = Column(String(64), primary_key=True)
    knowledge_id = Column(String(64), ForeignKey("knowledge_items.id"), nullable=False, index=True)
    tag_value_id = Column(String(64), ForeignKey("tag_values.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    knowledge_item = relationship("Knowledge", back_populates="tags")
    tag_value = relationship("TagValue")

    __table_args__ = (
        UniqueConstraint("knowledge_id", "tag_value_id", name="uq_knowledge_tag"),
    )


class UsageStat(Base):
    __tablename__ = "usage_stats"

    id = Column(String(64), primary_key=True)
    knowledge_id = Column(String(64), ForeignKey("knowledge_items.id"), nullable=False, unique=True)
    recommend_count = Column(Integer, default=0)
    click_count = Column(Integer, default=0)
    feedback_score = Column(Float, default=0.0)
    last_used_at = Column(DateTime, nullable=True)

    knowledge_item = relationship("Knowledge", back_populates="usage_stats")
