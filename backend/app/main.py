"""FastAPI factory with explicit lifespan, stable public errors and DB readiness."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import assets, builds, ideas, management, providers, releases, reports, tasks
from app.api.dependencies import local_browser
from app.config import Settings, get_settings
from app.db.connection import BACKEND, build_engine, session_factory
from app.errors import AppError
from app.harness.preview import PreviewPool
from app.health import inspect_readiness
from app.logging_setup import configure_logging, request_id_var
from app.middleware import RequestContextMiddleware

logger = logging.getLogger("app")
_HTTP_MESSAGES = {
    400: "请求格式无效",
    401: "请先完成身份验证",
    403: "没有权限执行此操作",
    404: "请求的资源不存在",
    405: "请求方法不受支持",
    409: "请求与当前资源状态冲突",
    413: "请求内容超过允许大小",
    415: "请求内容格式不受支持",
    422: "请求参数无效",
    429: "请求过于频繁",
}


def create_app(*, settings: Settings | None = None, engine=None) -> FastAPI:
    config = settings if settings is not None else get_settings()
    owns_engine = engine is None

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        configure_logging(config.log_level)
        active_engine = engine
        if owns_engine:
            try:
                active_engine = build_engine(config.sqlalchemy_url)
            except (ValueError, SQLAlchemyError):
                # Keep liveness available on an unconfigured install. Readiness explains the issue.
                logger.error("database configuration is missing or invalid")
        application.state.engine = active_engine
        application.state.preview_host = PreviewPool()
        application.state.sessions = (
            session_factory(active_engine) if active_engine is not None else None
        )
        logger.info("application started", extra={"environment": config.app_environment})
        try:
            yield
        finally:
            application.state.preview_host.close()
            if owns_engine and active_engine is not None:
                active_engine.dispose()
            logger.info("application stopped")

    application = FastAPI(
        title=config.app_name,
        version="0.1.0",
        lifespan=lifespan,
        separate_input_output_schemas=True,
    )
    application.state.engine = engine
    application.state.settings = config
    application.add_middleware(RequestContextMiddleware)

    def request_id(request: Request) -> str:
        return getattr(request.state, "request_id", None) or request_id_var.get() or "unavailable"

    def error_response(
        request: Request,
        status_code: int,
        code: str,
        message: str,
        details: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> JSONResponse:
        error = {"code": code, "message": message, "request_id": request_id(request)}
        if details:
            error["details"] = details
        return JSONResponse({"error": error}, status_code=status_code, headers=headers)

    @application.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        logger.info(
            "request rejected", extra={"error_code": exc.code, "status_code": exc.status_code}
        )
        return error_response(request, exc.status_code, exc.code, exc.message, exc.details)

    @application.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        status_code = exc.status_code if 400 <= exc.status_code <= 599 else 500
        message = _HTTP_MESSAGES.get(status_code, "请求无法完成")
        headers = {
            key: value
            for key, value in (exc.headers or {}).items()
            if key.casefold() in {"retry-after", "www-authenticate", "allow"}
        }
        return error_response(request, status_code, f"http_{status_code}", message, headers=headers)

    @application.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        if request.url.path.startswith("/api/system/providers"):
            # Unknown field names may themselves contain pasted credentials.
            return error_response(
                request,
                422,
                "validation_error",
                "请核对供应商名称、模型、回执相对路径、单价和超时设置",
            )
        fields = [{"location": list(item["loc"]), "type": item["type"]} for item in exc.errors()]
        return error_response(request, 422, "validation_error", "请求参数无效", {"fields": fields})

    @application.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        return error_response(
            request,
            500,
            "internal_error",
            "服务器暂时无法处理该请求",
            headers={"x-request-id": request_id(request)},
        )

    @application.get("/health/live", tags=["health"])
    def live() -> dict[str, str]:
        return {"status": "live"}

    @application.get("/health/ready", tags=["health"])
    def ready(request: Request) -> dict[str, object]:
        active_engine = request.app.state.engine
        if active_engine is None:
            raise AppError(503, "database_unavailable", "数据库配置尚未完成")
        database = inspect_readiness(active_engine)
        return {"status": "ready", "database": database}

    api = APIRouter(prefix="/api", dependencies=[Depends(local_browser)])
    api.add_api_route("/system/health", ready, methods=["GET"])
    api.include_router(tasks.router)
    api.include_router(management.router)
    api.include_router(providers.router)
    api.include_router(ideas.router)
    api.include_router(assets.router)
    api.include_router(builds.router)
    api.include_router(reports.router)
    api.include_router(releases.router)
    application.include_router(api)
    frontend = BACKEND.parent / "frontend" / "dist"
    if (frontend / "index.html").is_file():
        application.mount(
            "/assets", StaticFiles(directory=frontend / "assets"), name="studio-assets"
        )

        @application.get("/", include_in_schema=False)
        def workbench():
            return FileResponse(
                frontend / "index.html",
                headers={"Cache-Control": "no-cache", "X-Frame-Options": "DENY"},
            )

        @application.get("/island.svg", include_in_schema=False)
        def island():
            return FileResponse(frontend / "island.svg")

    return application


app = create_app()
