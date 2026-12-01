"""北京移动任务服务层：编排任务仓库与客户内网连通性检测。"""

import uuid
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException

from app.core.vpn import ensure_customer_site_reachable
from app.services.beijing_mobile_task_store import task_store


class BeijingMobileTaskService:
    def create_task(self, *, title: str, system_url: str,
                    payload: dict[str, Any], callback_url: str | None = None) -> dict[str, Any]:
        parsed = urlsplit(system_url.strip())
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise HTTPException(status_code=400, detail="system_url 必须是有效的 http 或 https 地址。")
        return task_store.create({
            "task_id": uuid.uuid4().hex,
            "title": title.strip() or "北京移动自动化任务",
            "system_url": system_url.strip(),
            "callback_url": callback_url,
            "payload": payload,
        })

    def get_task(self, task_id: str) -> dict[str, Any]:
        task = task_store.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="任务不存在。")
        return task

    async def check_vpn(self, task_id: str) -> dict[str, Any]:
        task = self.get_task(task_id)
        await ensure_customer_site_reachable(task["system_url"])
        if task["status"] == "waiting_vpn":
            task_store.update(task_id, status="ready")
        return {
            "task_id": task_id,
            "reachable": True,
            "status": task_store.get(task_id)["status"],
            "message": "北京移动内部网站连接正常，可以进入自动化执行阶段。",
        }


beijing_mobile_task_service = BeijingMobileTaskService()
