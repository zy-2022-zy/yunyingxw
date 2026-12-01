"""上传相关 HTTP 路由。"""

from fastapi import APIRouter

from app.services.upload_service import receive_batch_import_task

router = APIRouter()
router.add_api_route("/api/product-order/batch-import", receive_batch_import_task, methods=["POST"])
