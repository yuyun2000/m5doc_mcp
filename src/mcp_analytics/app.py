from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .analytics import AnalyticsService
from .auth import COOKIE_NAME, AuthService
from .config import PROJECT_ROOT, Settings
from .database import Database
from .geo import GeoResolver
from .mcp_service import create_mcp_server
from .sync import SyncService
from .tls_client import TLSLogClient

LOGGER = logging.getLogger(__name__)
WEB_DIR = PROJECT_ROOT / "web"


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    database = Database(settings.database_path, settings.timezone)
    analytics = AnalyticsService(settings, database)
    tls_client = TLSLogClient(settings)
    sync_service = SyncService(settings, database, tls_client)
    geo_resolver = GeoResolver(settings, database)
    auth = AuthService(settings)
    mcp_server = create_mcp_server(analytics, sync_service)
    mcp_asgi = mcp_server.streamable_http_app()
    scheduler = BackgroundScheduler(timezone=settings.timezone)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        database.initialize()
        scheduler.add_job(
            sync_service.sync_recent,
            "interval",
            seconds=settings.sync_interval_seconds,
            id="recent-log-sync",
            max_instances=1,
            coalesce=True,
        )
        if settings.ip_geo_enabled:
            scheduler.add_job(
                geo_resolver.resolve_pending,
                "interval",
                minutes=15,
                id="ip-geolocation",
                max_instances=1,
                coalesce=True,
            )
        scheduler.start()
        if settings.sync_on_startup:
            sync_service.start_initial_sync()
        async with mcp_asgi.router.lifespan_context(mcp_asgi):
            yield
        scheduler.shutdown(wait=False)

    app = FastAPI(
        title="MCP Log Analytics",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.database = database
    app.state.analytics = analytics
    app.state.sync_service = sync_service

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        path = request.url.path
        if path.startswith("/mcp"):
            if not auth.validate_bearer(request.headers.get("Authorization", ""), mcp=True):
                return JSONResponse(
                    {"detail": "Unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
        elif path.startswith("/api/") and not path.startswith(
            ("/api/auth/", "/api/health/")
        ):
            session_valid = auth.validate_session(request.cookies.get(COOKIE_NAME, ""))
            bearer_valid = auth.validate_bearer(request.headers.get("Authorization", ""))
            if not session_valid and not bearer_valid:
                return JSONResponse({"detail": "Unauthorized"}, status_code=401)
        response = await call_next(request)
        if path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.post("/api/auth/login")
    async def login(request: Request):
        payload = await request.json()
        if not auth.password_matches(str(payload.get("password", ""))):
            raise HTTPException(status_code=401, detail="密码错误")
        response = JSONResponse({"authenticated": True})
        if not settings.auth_disabled:
            response.set_cookie(
                COOKIE_NAME,
                auth.create_session(),
                max_age=settings.session_ttl_hours * 3600,
                httponly=True,
                samesite="strict",
                secure=request.url.scheme == "https",
                path="/",
            )
        return response

    @app.post("/api/auth/logout")
    def logout():
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(COOKIE_NAME, path="/")
        return response

    @app.get("/api/auth/me")
    def auth_me(request: Request):
        authenticated = settings.auth_disabled or auth.validate_session(
            request.cookies.get(COOKIE_NAME, "")
        )
        return {"authenticated": authenticated, "auth_disabled": settings.auth_disabled}

    @app.get("/api/health/live")
    def health_live():
        return {"status": "ok", "service": "mcp-log-analytics"}

    @app.get("/api/health/ready")
    def health_ready():
        database_ready = database.ping()
        status_code = 200 if database_ready else 503
        return JSONResponse(
            {
                "status": "ready" if database_ready else "not_ready",
                "database": database_ready,
                "tls_configured": tls_client.configured,
            },
            status_code=status_code,
        )

    @app.get("/api/stats/overview")
    def stats_overview(
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
    ):
        try:
            result = analytics.overview(start_date, end_date)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        result["sync"] = sync_service.status()
        return result

    @app.get("/api/feedback")
    def feedback_list(
        start_date: str | None = Query(default=None),
        end_date: str | None = Query(default=None),
        q: str | None = Query(default=None, max_length=500),
        category: str | None = Query(default=None, max_length=200),
        priority: str | None = Query(default=None, max_length=100),
        severity: str | None = Query(default=None, max_length=100),
        source_origin: str | None = Query(default=None, max_length=100),
        processing_status: str | None = Query(default=None, max_length=30),
        include_noise: bool = Query(default=False),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=30, ge=1, le=100),
    ):
        try:
            return analytics.list_feedback(
                start_date=start_date,
                end_date=end_date,
                query=q,
                category=category,
                priority=priority,
                severity=severity,
                source_origin=source_origin,
                processing_status=processing_status,
                include_noise=include_noise,
                page=page,
                page_size=page_size,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/feedback/{feedback_id}")
    def feedback_detail(feedback_id: str):
        item = analytics.get_feedback(feedback_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Feedback not found")
        return item

    @app.patch("/api/feedback/{feedback_id}/processing")
    async def update_feedback_processing(feedback_id: str, request: Request):
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
        try:
            item = analytics.update_feedback_processing(
                feedback_id,
                status=str(payload.get("status", "")),
                result=str(payload.get("result", "")),
                reason=str(payload.get("reason", "")),
                operator=str(payload.get("operator", "")),
                source="web",
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="Feedback not found")
        return item

    @app.get("/api/sync/status")
    def sync_status():
        return sync_service.status()

    @app.post("/api/admin/sync", status_code=202)
    async def start_sync(request: Request):
        payload: dict[str, Any] = await request.json()
        try:
            start = date.fromisoformat(
                str(payload.get("start_date") or settings.analytics_start_date)
            )
            today = datetime.now(ZoneInfo(settings.timezone)).date()
            end = date.fromisoformat(str(payload.get("end_date") or today.isoformat()))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="日期必须使用 YYYY-MM-DD") from exc
        if start > end:
            raise HTTPException(status_code=400, detail="开始日期不能晚于结束日期")
        try:
            started = sync_service.start_range_sync(
                start, end, force=bool(payload.get("force", False))
            )
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if not started:
            raise HTTPException(status_code=409, detail="已有同步任务正在运行")
        return {"started": True, "start_date": start, "end_date": end}

    @app.get("/")
    def dashboard_page():
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/feedback")
    def feedback_page():
        return FileResponse(WEB_DIR / "feedback.html")

    app.mount("/assets", StaticFiles(directory=WEB_DIR / "assets"), name="assets")
    app.mount("/mcp", mcp_asgi, name="mcp")
    return app
