from fastapi import Request
from sqlalchemy.orm import Session, sessionmaker

from app.errors import AppError


def sessions_for(request: Request) -> sessionmaker[Session]:
    factory = request.app.state.sessions
    if factory is None:
        raise AppError(503, "database_unavailable", "请先配置数据库")
    return factory


def local_browser(request: Request):
    # The preview is a different origin, including when both services use localhost.
    origin = request.headers.get("origin")
    host = request.headers.get("host", "")
    if request.url.hostname not in {
        "127.0.0.1",
        "localhost",
        "::1",
        "testserver",
        request.app.state.settings.server_host,
    }:
        raise AppError(403, "host_denied", "请通过本机工作台访问")
    if origin and origin not in {f"http://{host}", f"https://{host}"}:
        raise AppError(403, "origin_denied", "预览页面不能访问管理接口")
    if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        raise AppError(403, "origin_denied", "不允许跨站访问管理接口")
