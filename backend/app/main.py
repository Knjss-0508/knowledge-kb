import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.core.config import settings
from app.core.database import engine
from app.routes import (
    answer_hub,
    automation_monitor,
    auth,
    blind_labeling,
    business_type,
    category,
    confidence_training,
    embedding_admin,
    feishu_knowledge,
    integration,
    high_frequency,
    knowledge,
    knowledge_origin,
    manhattan,
    media,
    tag,
)
from app.services.embedding import close_embedding_client
from app.services.blind_label_auto_release_worker import run_blind_label_auto_release_worker
from app.services.knowledge_import_worker import run_knowledge_import_worker
from app.services.candidate_model_tasks import run_candidate_model_worker
from app.services.knowledge_vector_worker import run_knowledge_vector_worker
from app.services.media_deletion import run_media_deletion_worker
from app.services.media_storage import _normalize_remote_media_path_prefix
from app.services.model_connection import refresh_model_config_cache
from app.services.high_frequency_pipeline import run_high_frequency_worker
from app.services.feishu_sync_worker import run_feishu_sync_worker
from app.services.work_order_log_verdicts import run_work_order_log_verdict_worker


logger = logging.getLogger(__name__)
BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent
FRONTEND_DIR = PROJECT_ROOT / "frontend"
# HTML 入口必须每次回源校验（no-cache），但不能再用 no-store：no-store 会让浏览器
# 连条件请求都不发，重复访问只能整份重下 750KB 的 index.html。改成 no-cache 后配合
# ETag/Last-Modified 条件请求，命中时只回 304（几十字节）。
HTML_NO_CACHE_HEADERS = {
    "Cache-Control": "no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


def _background_workers_should_start() -> bool:
    """Return whether this process may consume shared background task tables."""

    return bool(settings.BACKGROUND_WORKERS_ENABLED and not settings.MEDIA_GATEWAY_ONLY)


def _high_frequency_worker_count() -> int:
    """Bound concurrent model consumers so a bad setting cannot stampede the gateway."""

    return max(1, min(int(settings.HIGH_FREQUENCY_WORKER_CONCURRENCY), 8))


def _gateway_path_allowed(path: str) -> bool:
    """Keep a gateway-only instance limited to health and private media routes."""

    media_prefix = _normalize_remote_media_path_prefix(settings.REMOTE_MEDIA_PATH_PREFIX)
    return path in {"/health", "/ready", media_prefix} or path.startswith(
        media_prefix + "/"
    )


@asynccontextmanager
async def lifespan(_: FastAPI):
    stop_event = asyncio.Event()
    workers: list[asyncio.Task] = []
    try:
        refresh_model_config_cache()
    except Exception:
        # A missing override record (or a database that is still starting) must
        # never block startup: model calls then fall back to the environment.
        logger.exception("Failed to load the saved model connection overrides.")
    if _background_workers_should_start():
        workers = [
            asyncio.create_task(run_candidate_model_worker(stop_event)),
            asyncio.create_task(run_media_deletion_worker(stop_event)),
            asyncio.create_task(
                run_knowledge_import_worker(
                    stop_event,
                    knowledge.process_next_knowledge_import_task,
                )
            ),
            asyncio.create_task(
                run_knowledge_vector_worker(
                    stop_event,
                    knowledge.process_next_knowledge_vector_task,
                )
            ),
            asyncio.create_task(
                confidence_training.run_confidence_shadow_rerun_worker(stop_event)
            ),
            *[
                asyncio.create_task(run_high_frequency_worker(stop_event))
                for _ in range(_high_frequency_worker_count())
            ],
        ]
        if settings.BLIND_LABEL_AUTO_RELEASE_ENABLED:
            workers.append(asyncio.create_task(run_blind_label_auto_release_worker(stop_event)))
        if settings.WORK_ORDER_LOG_ENABLED:
            # Judge blind-label work-order numbers against the zzdy access log so
            # the gate keeps working while the Manhattan cookie is unavailable.
            workers.append(asyncio.create_task(run_work_order_log_verdict_worker(stop_event)))
        if settings.FEISHU_SYNC_ENABLED or settings.FEISHU_MOCK_ENABLED or (settings.FEISHU_APP_ID and settings.FEISHU_APP_SECRET):
            workers.append(asyncio.create_task(run_feishu_sync_worker(stop_event)))
    try:
        yield
    finally:
        try:
            if workers:
                stop_event.set()
                await asyncio.gather(*workers)
        finally:
            close_embedding_client()


app = FastAPI(
    title="答疑中台 - 知识库管理",
    description="知识运营与标注模块后端 API，提供知识条目 CRUD、审核流程、分类管理、标签管理、检索和反馈接口。",
    version=settings.VERSION,
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def add_security_headers(request, call_next):
    if settings.MEDIA_GATEWAY_ONLY and not _gateway_path_allowed(request.url.path):
        response = JSONResponse(status_code=404, content={"detail": "Not Found"})
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    return response


app.include_router(knowledge.router, prefix=settings.API_V1_PREFIX)
app.include_router(feishu_knowledge.router, prefix=settings.API_V1_PREFIX)
app.include_router(business_type.router, prefix=settings.API_V1_PREFIX)
app.include_router(knowledge_origin.router, prefix=settings.API_V1_PREFIX)
app.include_router(category.router, prefix=settings.API_V1_PREFIX)
app.include_router(tag.router, prefix=settings.API_V1_PREFIX)
app.include_router(manhattan.router, prefix=settings.API_V1_PREFIX)
app.include_router(auth.router, prefix=settings.API_V1_PREFIX)
app.include_router(blind_labeling.router, prefix=settings.API_V1_PREFIX)
app.include_router(answer_hub.router, prefix=settings.API_V1_PREFIX)
app.include_router(automation_monitor.router, prefix=settings.API_V1_PREFIX)
app.include_router(integration.router, prefix=settings.API_V1_PREFIX)
app.include_router(high_frequency.router, prefix=settings.API_V1_PREFIX)
app.include_router(confidence_training.router, prefix=settings.API_V1_PREFIX)
app.include_router(embedding_admin.router, prefix=settings.API_V1_PREFIX)
app.include_router(media.router)

app.mount("/lib", StaticFiles(directory=str(FRONTEND_DIR / "lib")), name="lib")
app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIR / "assets")), name="assets")


def _if_none_match_hits(header: str, etag: str) -> bool:
    """按 RFC 9110 的弱比较语义判断 If-None-Match 是否命中当前 ETag。"""
    value = (header or "").strip()
    if not value:
        return False
    if value == "*":
        return True
    target = etag[2:] if etag.startswith("W/") else etag
    for candidate in value.split(","):
        item = candidate.strip()
        if item.startswith("W/"):
            item = item[2:]
        if item and item == target:
            return True
    return False


def _if_modified_since_hits(header: str, mtime: float) -> bool:
    """按秒级精度判断 If-Modified-Since 是否命中（Last-Modified 只到秒）。"""
    value = (header or "").strip()
    if not value:
        return False
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return False
    if parsed is None:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp()) >= int(mtime)


def _html_file_response(path: Path, request: Request | None = None) -> Response:
    """返回 HTML 文件响应，并自行实现条件请求：命中时返回 304（无 body）。

    Starlette 0.38 的 FileResponse 只会通过 set_stat_headers 写入 ETag /
    Last-Modified，完全不处理 If-None-Match / If-Modified-Since（实测带
    If-None-Match 请求仍然回 200 加整份文件），所以 304 分支必须自己写。
    """
    response = FileResponse(path, headers=HTML_NO_CACHE_HEADERS)
    if request is None:
        return response
    try:
        stat_result = path.stat()
        # set_stat_headers 用的是 setdefault，提前调用与 FileResponse 内部调用等价。
        response.set_stat_headers(stat_result)
    except (AttributeError, OSError):
        return response

    etag = response.headers.get("etag", "")
    if_none_match = request.headers.get("if-none-match", "")
    if if_none_match:
        # 按 RFC 9110：带 If-None-Match 时忽略 If-Modified-Since。
        hit = bool(etag) and _if_none_match_hits(if_none_match, etag)
    else:
        hit = _if_modified_since_hits(
            request.headers.get("if-modified-since", ""),
            stat_result.st_mtime,
        )
    if not hit:
        return response

    # 返回 Response 实例时 FastAPI 会丢弃 FileResponse 上的头，304 需要自带
    # ETag / Last-Modified（X-Content-Type-Options 由中间件统一补）。
    headers = dict(HTML_NO_CACHE_HEADERS)
    if etag:
        headers["ETag"] = etag
    last_modified = response.headers.get("last-modified", "")
    if last_modified:
        headers["Last-Modified"] = last_modified
    return Response(status_code=304, headers=headers)


@app.get("/app")
def serve_frontend(request: Request = None):
    return _html_file_response(FRONTEND_DIR / "index.html", request)


@app.get("/knowledge-pitfall/confidence-training")
def serve_confidence_training_page(request: Request = None):
    return _html_file_response(FRONTEND_DIR / "index.html", request)


@app.get("/")
def serve_root(request: Request = None):
    return _html_file_response(FRONTEND_DIR / "auth.html", request)


@app.get("/login")
def serve_login(request: Request = None):
    return _html_file_response(FRONTEND_DIR / "auth.html", request)


@app.get("/feedback-records")
def serve_feedback_records(request: Request = None):
    return _html_file_response(FRONTEND_DIR / "feedback-records.html", request)


@app.get("/feishu-knowledge")
def serve_feishu_knowledge(request: Request = None):
    return _html_file_response(FRONTEND_DIR / "feishu-knowledge.html", request)


@app.get("/health")
def health():
    return {"status": "ok", "service": "答疑中台知识库", "version": settings.VERSION}


@app.get("/ready")
def ready():
    """Readiness probe for Docker and upstream traffic routing."""
    errors: dict[str, str] = {}
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception:
        logger.exception("Database readiness check failed.")
        errors["database"] = "unavailable"

    # A gateway-only host has no embedding service by design.  It still checks
    # the shared database so load balancers do not route to a stale gateway.
    if settings.MEDIA_GATEWAY_ONLY:
        if errors:
            raise HTTPException(status_code=503, detail={"status": "not_ready", "errors": errors})
        return {"status": "ready"}

    health_url = settings.EMBEDDING_HEALTHCHECK_URL.strip()
    if not health_url:
        base_url = settings.EMBEDDING_BASE_URL.rstrip("/")
        if base_url.endswith("/v1"):
            base_url = base_url[:-3]
        health_url = f"{base_url}/health"
    try:
        response = httpx.get(health_url, timeout=3.0)
        response.raise_for_status()
    except httpx.HTTPError:
        logger.exception("Embedding readiness check failed.")
        errors["embedding"] = "unavailable"

    if errors:
        raise HTTPException(status_code=503, detail={"status": "not_ready", "errors": errors})
    return {"status": "ready"}
