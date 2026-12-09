"""广西电信引流报备 HTTP 路由。

路径前缀 /api/gx/drainage，和集团实名的 /api/gx/port 并列。

功能
----
· /api/gx/drainage/batch-import   —— 引流上传：导入站点并登记引流台账
· /api/gx/drainage/sync-status    —— 引流查询：查状态并回填引流台账
· /api/gx/drainage/ledger         —— 读取引流台账
· /api/gx/drainage/ledger/file    —— 删除引流台账里的一个文件

浏览器不在这边开 —— 和集团实名共用同一个 Chrome（9224 / ChromeGXTelecom），
唤起和状态查询都走 ``/api/gx/port/browser-*``。
"""

from __future__ import annotations

from fastapi import APIRouter

from app.services.guangxi_drainage_service import (
    gxd_batch_import,
    gxd_delete_ledger_file,
    gxd_get_ledger,
    gxd_sync_status,
)

router = APIRouter()

router.add_api_route(
    "/api/gx/drainage/batch-import",
    gxd_batch_import,
    methods=["POST"],
)

router.add_api_route(
    "/api/gx/drainage/sync-status",
    gxd_sync_status,
    methods=["GET"],
)

router.add_api_route(
    "/api/gx/drainage/ledger",
    gxd_get_ledger,
    methods=["GET"],
)

router.add_api_route(
    "/api/gx/drainage/ledger/file",
    gxd_delete_ledger_file,
    methods=["DELETE"],
)
