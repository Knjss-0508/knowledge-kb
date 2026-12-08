from pathlib import Path
from urllib.parse import quote

from pydantic import Field
from pydantic_settings import BaseSettings


# 本地开发时两种启动方式都能读同一份配置：
# - 从仓库根目录启动：读取 <repo>/.env
# - 从 backend/ 启动：优先读取 backend/.env，其次回退 <repo>/.env
_ROOT_ENV = Path(__file__).resolve().parents[3] / ".env"


class Settings(BaseSettings):
    PROJECT_NAME: str = "答疑中台知识库"
    VERSION: str = "0.1.0"
    API_V1_PREFIX: str = "/api/v1"
    AUTO_REVIEW_MIN_CONFIDENCE: float = Field(default=0.85, ge=0, le=1)

    # PostgreSQL
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "knowledge_admin"
    POSTGRES_PASSWORD: str = "knowledge_pass_2026"
    POSTGRES_DB: str = "knowledge_base"
    DATABASE_URL: str = ""
    DB_CONNECT_RETRIES: int = 60
    DB_CONNECT_RETRY_SECONDS: float = 2.0
    DB_CONNECT_TIMEOUT_SECONDS: int = 10
    DB_POOL_RECYCLE_SECONDS: int = 1800

    @property
    def SQLALCHEMY_DATABASE_URL(self) -> str:
        configured_url = self.DATABASE_URL.strip()
        if configured_url:
            if configured_url.startswith("postgres://"):
                return "postgresql://" + configured_url[len("postgres://"):]
            return configured_url
        return (
            f"postgresql://{quote(self.POSTGRES_USER, safe='')}:{quote(self.POSTGRES_PASSWORD, safe='')}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{quote(self.POSTGRES_DB, safe='')}"
        )

    # Optional first-run administrator for a new cloud database.
    INITIAL_ADMIN_USERNAME: str = ""
    INITIAL_ADMIN_PASSWORD: str = ""
    INITIAL_ADMIN_FORCE_RESET: bool = False
    ALLOW_INSECURE_DEFAULT_ADMIN: bool = False

    # Redis
    REDIS_HOST: str = "localhost"
    REDIS_PORT: int = 6379
    REDIS_DB: int = 0

    @property
    def REDIS_URL(self) -> str:
        return f"redis://{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"

    # Manhattan backend API. Put the logged-in browser Cookie in .env as NMHT_COOKIE.
    NMHT_BASE_URL: str = "https://nmht.zhuanspirit.com"
    NMHT_COOKIE: str = ""
    # Fetch models concurrently to finish before the short-lived login expires.
    # The route clamps this value to 1-10 to avoid overloading Manhattan.
    NMHT_MODEL_FETCH_CONCURRENCY: int = 5

    # Feishu unified knowledge base (per-category draft/formal spreadsheets).
    # The app is added as a wiki space member; the backend uses a tenant token.
    FEISHU_SYNC_ENABLED: bool = False
    FEISHU_APP_ID: str = ""
    FEISHU_APP_SECRET: str = ""
    FEISHU_API_BASE_URL: str = "https://open.feishu.cn"
    FEISHU_TIMEOUT_SECONDS: float = 30.0
    FEISHU_SYNC_POLL_SECONDS: float = 60.0
    FEISHU_SYNC_MAX_ROWS: int = 5000
    FEISHU_SYNC_MAX_ATTEMPTS: int = 5
    FEISHU_SYNC_RETRY_BASE_SECONDS: float = 5.0
    FEISHU_SYNC_RETRY_MAX_SECONDS: float = 300.0
    # Technical columns written by the system; never maintained by operators.
    FEISHU_CORRELATION_KEY_COLUMN: str = "知识关联键"
    FEISHU_BASE_VERSION_COLUMN: str = "基准版本"
    # Local-only mock backend for UI/flow rehearsal; never enable in production.
    FEISHU_MOCK_ENABLED: bool = False
    FEISHU_MOCK_DIR: str = "backend/data/feishu_mock"
    # 飞书正文中保留历史媒体链接；使用中台既有 /uploads 路由，无需复制或删除原文件。
    FEISHU_MEDIA_BASE_URL: str = ""

    # Service-to-service authentication for automation ingestion endpoints.
    INTEGRATION_API_KEY: str = ""
    # Narrow key for the QA plugin's published-knowledge retrieval and feedback.
    RETRIEVAL_API_KEY: str = ""
    # Opt-in: retain only catalogue-backed effective scopes on server search events.
    BLIND_REPLAY_SCOPE_CAPTURE_ENABLED: bool = False
    BLIND_REPLAY_SCOPE_CAPTURE_PILOT_BPS: str = "0"
    BLIND_REPLAY_SCOPE_CAPTURE_PILOT_START_UTC: str = ""
    BLIND_REPLAY_SCOPE_CAPTURE_PILOT_END_UTC: str = ""
    # Answer Hub is contacted only by the backend; browser clients never receive this key.
    # Keep the legacy names while deployments migrate to the API-prefixed names.
    ANSWER_HUB_BASE_URL: str = ""
    ANSWER_HUB_TIMEOUT_SECONDS: float = 10.0
    ANSWER_HUB_API_BASE_URL: str = ""
    ANSWER_HUB_API_KEY: str = ""
    ANSWER_HUB_API_TIMEOUT_SECONDS: float = 15.0
    # Second-part read-only reporting source; credentials stay server-side.
    SECOND_PART_API_URL: str = ""
    SECOND_PART_API_TOKEN: str = ""
    SECOND_PART_API_TIMEOUT_SECONDS: float = 30.0
    SECOND_PART_API_QUERY_LIMIT: int = 10000
    HIGH_FREQUENCY_CLASSIFICATION_ENABLED: bool = True
    HIGH_FREQUENCY_CLASSIFICATION_BATCH_SIZE: int = 8
    HIGH_FREQUENCY_CLASSIFICATION_TIMEOUT_SECONDS: float = 120.0
    HIGH_FREQUENCY_CLASSIFICATION_MAX_COMPLETION_TOKENS: int = 4096
    HIGH_FREQUENCY_CLASSIFICATION_CACHE_PATH: str = "/app/data/high_frequency_classifications.json"
    HIGH_FREQUENCY_CLASSIFICATION_MODEL: str = ""
    # Internal OpenAI-compatible endpoint used only for shadow evaluation and
    # draft annotation. Empty defaults prevent accidental production calls.
    DEEPSEEK_BASE_URL: str = ""
    DEEPSEEK_API_KEY: str = ""
    DEEPSEEK_MODEL: str = "deepseek-flash"
    DEEPSEEK_TIMEOUT_SECONDS: float = 60.0
    DEEPSEEK_PROMPT_VERSION: str = "confidence-review-correction-v1"
    GROUP_LLM_BASE_URL: str = ""
    GROUP_LLM_API_KEY: str = ""

    # OpenAI-compatible embedding service, normally the internal Qwen3 service.
    EMBEDDING_PROVIDER: str = "openai_compatible"
    EMBEDDING_BASE_URL: str = "http://embedding-qwen:80/v1"
    EMBEDDING_MODEL: str = "Qwen/Qwen3-Embedding-0.6B"
    EMBEDDING_API_KEY: str = ""
    EMBEDDING_TIMEOUT_SECONDS: float = 30.0
    EMBEDDING_DIMENSIONS: int = 1024
    EMBEDDING_HEALTHCHECK_URL: str = ""
    # Limit one embedding request by both item count and total text length.  This
    # keeps long Excel imports below reverse-proxy and model-server payload limits.
    EMBEDDING_MAX_BATCH_TEXTS: int = 16
    EMBEDDING_MAX_BATCH_CHARS: int = 12000
    # Merge near-simultaneous retrieval cache misses into one model request.
    # A short wait substantially improves CPU throughput without changing the
    # model, vector dimensions, retrieval thresholds, or database ranking logic.
    QUERY_EMBEDDING_BATCH_SIZE: int = 8
    QUERY_EMBEDDING_BATCH_WAIT_MS: int = 20

    # Knowledge deduplication thresholds. Scores are cosine similarities.
    # >= block threshold: reject as a likely duplicate.
    # >= review threshold: create a review item with duplicate evidence attached.
    DEDUP_BLOCK_THRESHOLD: float = 0.96
    DEDUP_REVIEW_THRESHOLD: float = 0.88
    DEDUP_MAX_CANDIDATES: int = 10
    DEDUP_MIN_SEMANTIC_CONTENT_CHARS: int = 8
    DEDUP_MIN_CONTAINMENT_CONTENT_CHARS: int = 12

    # Retrieval chunks are measured in characters because the source knowledge
    # is predominantly Chinese. Overlap preserves context across chunk borders.
    SEARCH_CHUNK_SIZE: int = 800
    SEARCH_CHUNK_OVERLAP: int = 120

    # Outbound GPU runner authentication. The runner polls this backend, so the
    # user's workstation never needs an inbound public port.
    # The global token remains for legacy runners. New LoRA jobs use a
    # short-lived, task-scoped token that is shown only when issued.
    EMBEDDING_TRAINING_RUNNER_TOKEN: str = ""
    EMBEDDING_TRAINING_PUBLIC_BASE_URL: str = ""
    EMBEDDING_TRAINING_TASK_TOKEN_TTL_HOURS: int = 24
    EMBEDDING_TRAINING_JOB_LEASE_SECONDS: int = 300
    EMBEDDING_TRAINING_RUNNER_OFFLINE_SECONDS: int = 90

    # Empty means <backend>/uploads. Containers override this with /app/uploads.
    UPLOAD_DIR: str = ""
    UPLOAD_MAX_BYTES: int = 20 * 1024 * 1024
    MEDIA_STORAGE_BACKEND: str = "local"
    # Remote media mode keeps the media files on the existing server while a
    # second backend reaches them through a private, authenticated HTTP API.
    # The remote service is deliberately configured separately from the public
    # application URL so the browser never receives this endpoint or key.
    REMOTE_MEDIA_BASE_URL: str = ""
    REMOTE_MEDIA_API_KEY: str = ""
    REMOTE_MEDIA_PATH_PREFIX: str = "/internal/media"
    REMOTE_MEDIA_TIMEOUT_SECONDS: float = 60.0
    REMOTE_MEDIA_CONNECT_TIMEOUT_SECONDS: float = 10.0
    REMOTE_MEDIA_READ_TIMEOUT_SECONDS: float = 300.0
    REMOTE_MEDIA_VERIFY_TLS: bool = True
    S3_BUCKET: str = ""
    S3_ENDPOINT_URL: str = ""
    S3_REGION: str = "us-east-1"
    S3_ACCESS_KEY_ID: str = ""
    S3_SECRET_ACCESS_KEY: str = ""
    S3_SESSION_TOKEN: str = ""
    S3_KEY_PREFIX: str = "knowledge-kb/media"
    S3_ADDRESSING_STYLE: str = "auto"
    S3_PUBLIC_BASE_URL: str = ""
    S3_PRESIGN_EXPIRES_SECONDS: int = 900
    MEDIA_UPLOAD_ACTIVE_TTL_SECONDS: int = 3600
    MEDIA_UPLOAD_STAGING_TTL_SECONDS: int = 900
    MEDIA_DELETION_POLL_SECONDS: float = 15.0
    MEDIA_DELETION_BATCH_SIZE: int = 50
    MEDIA_DELETION_RETRY_BASE_SECONDS: int = 5
    MEDIA_DELETION_RETRY_MAX_SECONDS: int = 3600
    # Gateway-only deployments keep the database and local media on this host
    # while another backend serves the application.  They must not start any
    # import, vector, or media-cleanup workers against the shared database.
    BACKGROUND_WORKERS_ENABLED: bool = True
    MEDIA_GATEWAY_ONLY: bool = False
    # High-frequency records are independent durable tasks. A small bounded
    # consumer pool keeps a normal daily sync from becoming a serial model run.
    HIGH_FREQUENCY_WORKER_CONCURRENCY: int = 4
    # Blind-label assignments are a fixed-time reservation. A background
    # worker reclaims unfinished assignments after the configured timeout so
    # work-order slots cannot remain occupied indefinitely.
    BLIND_LABEL_AUTO_RELEASE_ENABLED: bool = True
    BLIND_LABEL_ASSIGNMENT_TIMEOUT_SECONDS: int = 24 * 60 * 60
    BLIND_LABEL_RELEASE_POLL_SECONDS: float = 300.0
    BLIND_LABEL_RELEASE_BATCH_SIZE: int = 100
    # Blind-label work-order numbers are checked against the zzdy reverse-proxy
    # access log instead of the Manhattan API.  The log proves how a number was
    # really used upstream (work-order detail vs chat conversation) without any
    # login cookie, and it survives the short-lived Manhattan session.  The log
    # directory has to be mounted read-only into the container; when the path
    # does not exist the checker simply stays idle.
    WORK_ORDER_LOG_ENABLED: bool = True
    WORK_ORDER_LOG_PATH: str = "/app/nlogs/zzdy.powerzhuan.cn.log"
    # Empty means "<backend>/data/work_order_log_verdicts.json" (the mounted
    # runtime volume in production).
    WORK_ORDER_LOG_STATE_FILE: str = ""
    # 判定 worker 的轮询间隔。新号码从首次出现在访问日志到建单只隔 3~5 秒，
    # 状态文件天生滞后：2026-10-14 线上事故（2110212947606246403）就是建单时
    # 状态文件里还没有这个号码 -> fail-open 放行。因此降到 1 分钟，并把"实时
    # 判定"交给下面的日志尾部窗口（建单前直接读日志尾部）。
    WORK_ORDER_LOG_POLL_SECONDS: float = 60.0
    # 0 disables the per-run read cap. Positive values bound one scan so a huge
    # log can be consumed across several runs.
    WORK_ORDER_LOG_MAX_BYTES_PER_RUN: int = 0
    # 建单前（以及派发前）实时判定用的日志尾部窗口。只做 seek(size-bytes) +
    # read(bytes)，绝不整文件读，所以窗口大小就是一次判定的上界开销。
    # 8 MiB 的依据（2026-10-14 生产实测）：zzdy 日志平均写入约 2.6 KB/s
    # （3 秒约 7.7 KB），8 MiB ≈ 53 分钟流量，1 MiB ≈ 6.5 分钟；而号码从首现
    # 到建单只隔 3~5 秒，余量充足。0 表示关闭实时判定（退回只看状态文件）。
    WORK_ORDER_LOG_TAIL_BYTES: int = 8 * 1024 * 1024
    # How many work-order numbers one backfill UPDATE carries. The backfill is
    # batched so a first full scan (tens of thousands of verdicts) can be written
    # back without one huge transaction. 0 disables the backfill.
    WORK_ORDER_LOG_BACKFILL_LIMIT: int = 500
    # 判定 worker 每轮最多退池（pool_state='retired'）多少条已判定为会话号的
    # 存量工单，并释放它们的在途派发。有界是为了让 worker 一轮的写入可控；
    # 1000 是「一轮就能消化掉 2026-10-14 那 285 条存量」的量级。
    # 0 表示不在 worker 里自动退池（仍可用 backend/scripts 手工清理）。
    WORK_ORDER_LOG_RETIRE_LIMIT: int = 1000
    # Excel imports are persisted before processing, so browser disconnects do
    # not cancel work. A lease enables safe recovery after a backend restart.
    KNOWLEDGE_IMPORT_POLL_SECONDS: float = 1.0
    KNOWLEDGE_IMPORT_LEASE_SECONDS: int = 300
    KNOWLEDGE_IMPORT_MAX_ATTEMPTS: int = 5
    KNOWLEDGE_IMPORT_RETRY_BASE_SECONDS: int = 5
    KNOWLEDGE_IMPORT_RETRY_MAX_SECONDS: int = 300
    # Bound cross-row embedding preparation; text/character limits are still
    # enforced by EMBEDDING_MAX_BATCH_TEXTS and EMBEDDING_MAX_BATCH_CHARS.
    KNOWLEDGE_IMPORT_EMBEDDING_BATCH_ROWS: int = 4
    # CPU embedding can take much longer for imports and background indexing. Keep this
    # separate from the short timeout used by interactive retrieval.
    KNOWLEDGE_IMPORT_EMBEDDING_TIMEOUT_SECONDS: float = 180.0
    # Manual knowledge writes are persisted first; a separate worker performs
    # deduplication and search-vector generation with a recoverable lease.
    KNOWLEDGE_VECTOR_POLL_SECONDS: float = 1.0
    KNOWLEDGE_VECTOR_LEASE_SECONDS: int = 300
    KNOWLEDGE_VECTOR_MAX_ATTEMPTS: int = 5
    KNOWLEDGE_VECTOR_RETRY_BASE_SECONDS: int = 5
    KNOWLEDGE_VECTOR_RETRY_MAX_SECONDS: int = 300
    SESSION_TTL_HOURS: int = 24

    class Config:
        env_file = (str(_ROOT_ENV), ".env")
        # .env 同时被 docker-compose / 部署脚本复用，包含 DEPLOY_*、TEI_*、
        # EMBEDDING_TUNNEL_* 等后端进程不消费的键；不能让它们导致启动失败。
        extra = "ignore"


settings = Settings()
