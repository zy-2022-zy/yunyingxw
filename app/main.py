"""FastAPI 应用入口：负责生命周期、路由注册和静态前端挂载。"""

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from fastapi.responses import PlainTextResponse, RedirectResponse

from app.browser import browser_manager
from app.config import settings
from app.core.local_storage import LocalStorageMiddleware
from app.core.operation_log import OperationLogMiddleware, configure_operation_log, log_event
from app.api.health import router as health_router
from app.api.local_storage import router as local_storage_router
from app.api.upload import router as upload_router
from app.api.debug import router as debug_router
from app.api.query import router as query_router
from app.api.beijing_mobile import router as beijing_mobile_router
from app.api.changsha_mobile import router as changsha_mobile_router, gateway_router as changsha_gateway_router
from app.api.hangzhou_telecom import router as hangzhou_telecom_router
from app.api.mobile_yinliu import router as mobile_yinliu_router
from app.api.operator_b import router as operator_b_router
from app.operators.mobile_yinliu import session as mobile_yinliu_session
from app.operators.operator_b.browser import browser_session as shanghai_browser_session
from app.services.beijing_mobile_service import beijing_mobile_task_service
from app.services.changsha_mobile_service import changsha_mobile_service


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 打开应用日志。默认情况下 sh_mobile.* 这些 logger 没有 handler，
    # INFO 级别的过程信息（查了多少条、第几片、导了几行）会被直接丢弃，
    # 出问题只能靠翻数据库和猜。级别可用 YUNYINGXW_LOG_LEVEL 覆盖。
    level = logging.getLevelName(os.environ.get("YUNYINGXW_LOG_LEVEL", "INFO").upper())
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("sh_mobile").setLevel(level if isinstance(level, int) else logging.INFO)
    configure_operation_log(settings.operation_log_dir)
    # 服务启动时只初始化 Playwright，不主动启动或弹出 Chrome。
    await browser_manager.start(
        cdp_url=settings.browser_cdp_url,
        user_data_dir=settings.browser_user_data_dir,
    )
    try:
        yield
    finally:
        try:
            await shanghai_browser_session.stop()
        finally:
            try:
                await beijing_mobile_task_service.close()
            finally:
                try:
                    await changsha_mobile_service.close()
                finally:
                    try:
                        mobile_yinliu_session.detach()
                    finally:
                        await browser_manager.close()


app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=lifespan)
app.add_middleware(LocalStorageMiddleware)
app.add_middleware(OperationLogMiddleware)


@app.exception_handler(Exception)
async def internal_error(request: Request, exc: Exception):
    request_id = getattr(request.state, "operation_request_id", None)
    return PlainTextResponse("Internal Server Error", status_code=500,
                             headers={"X-Request-ID": request_id} if request_id else None)


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    log_event("校验请求参数", outcome="failed", reason="invalid_request", errors=len(exc.errors()))
    return await request_validation_exception_handler(request, exc)


app.include_router(health_router)
app.include_router(local_storage_router)
app.include_router(upload_router)
app.include_router(debug_router)
app.include_router(query_router)
app.include_router(beijing_mobile_router)
app.include_router(changsha_mobile_router)
app.include_router(changsha_gateway_router)
app.include_router(hangzhou_telecom_router)
app.include_router(operator_b_router)
app.include_router(mobile_yinliu_router)

@app.get("/beijing-mobile", include_in_schema=False)
@app.get("/beijing_mobile.html", include_in_schema=False)
async def beijing_mobile_page():
    """将原北京移动入口转到工作台内的北京移动 Tab。"""
    return RedirectResponse("/#beijing-mobile")


@app.get("/changsha-mobile", include_in_schema=False)
async def changsha_mobile_page():
    return RedirectResponse("/#changsha-mobile")


# 静态前端必须在所有 API 路由注册之后挂载。
app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent / "static", html=True), name="frontend")
