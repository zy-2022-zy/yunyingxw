"""FastAPI 应用入口：负责生命周期、路由注册和静态前端挂载。"""

from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.browser import browser_manager
from app.config import settings
from app.api.health import router as health_router
from app.api.upload import router as upload_router
from app.api.debug import router as debug_router
from app.api.query import router as query_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 服务启动时只初始化 Playwright，不主动启动或弹出 Chrome。
    await browser_manager.start(
        cdp_url=settings.browser_cdp_url,
        user_data_dir=settings.browser_user_data_dir,
    )
    yield
    await browser_manager.close()


app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=lifespan)
app.include_router(health_router)
app.include_router(upload_router)
app.include_router(debug_router)
app.include_router(query_router)

# 静态前端必须在所有 API 路由注册之后挂载。
app.mount("/", StaticFiles(directory=Path(__file__).resolve().parent.parent / "static", html=True), name="frontend")
