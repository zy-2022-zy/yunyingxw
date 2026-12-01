"""查询相关 HTTP 路由。"""

from fastapi import APIRouter

from app.services.query_service import (
    query_product_order_applications_by_date,
    query_order_relations_by_date,
    pipeline_report_status,
    query_page_table_by_date,
    query_page_table_failures_by_date,
)

router = APIRouter()
router.add_api_route("/api/page/product-order/query", query_product_order_applications_by_date, methods=["GET"])
router.add_api_route("/api/page/order-relation/query", query_order_relations_by_date, methods=["GET"])
router.add_api_route("/api/pipeline/report-status", pipeline_report_status, methods=["POST"])
router.add_api_route("/api/page/table/query", query_page_table_by_date, methods=["GET"])
router.add_api_route("/api/page/table/query-failures", query_page_table_failures_by_date, methods=["GET"])
