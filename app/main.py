"""FastAPI 应用入口：负责生命周期、路由注册和静态前端挂载。"""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse

from app.browser import browser_manager
from app.config import settings
from app.api.health import router as health_router
from app.api.upload import router as upload_router
from app.api.debug import router as debug_router
from app.api.query import router as query_router
from app.api.beijing_mobile import router as beijing_mobile_router
from app.services.beijing_mobile_service import beijing_mobile_task_service


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 服务启动时只初始化 Playwright，不主动启动或弹出 Chrome。
    await browser_manager.start(
        cdp_url=settings.browser_cdp_url,
        user_data_dir=settings.browser_user_data_dir,
    )
    try:
        yield
    finally:
        try:
            await beijing_mobile_task_service.close()
        finally:
            await browser_manager.close()


app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=lifespan)
app.include_router(health_router)
app.include_router(upload_router)
app.include_router(debug_router)
app.include_router(query_router)
app.include_router(beijing_mobile_router)

@app.get("/beijing-mobile", include_in_schema=False)
async def beijing_mobile_page():
    """北京移动本地任务操作页面；页面仅调用 FastAPI API，不承载业务逻辑。"""
    return FileResponse(Path(__file__).resolve().parent.parent / "static" / "beijing_mobile.html")


# 静态前端必须在所有 API 路由注册之后挂载。
app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent / "static", html=True), name="frontend")
