from fastapi import APIRouter

from app.operators.operator_a.automation import *  # noqa: F401,F403

router = APIRouter()

@router.get("/api/health")
async def health():
    """接口用途：供部署平台或上游 Agent 检查 FastAPI 服务是否正常运行。"""
    return {"ok": True, "service": settings.app_name}

@router.get("/api/browser/status")
async def get_browser_status():
    """接口用途：查看专用 Chrome/CDP 连接状态；不会主动启动浏览器。"""
    return browser_manager.status()
