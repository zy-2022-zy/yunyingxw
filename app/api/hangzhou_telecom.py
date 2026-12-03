"""Expose read-only Hangzhou Telecom port lookups to the local workbench."""

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field, StringConstraints

from app.config import settings
from app.core.operation_log import log_step
from app.operators.hangzhou_telecom import HangzhouTelecomClient, PlatformError


router = APIRouter(prefix="/api/hangzhou-telecom", tags=["杭州电信"])
client = HangzhouTelecomClient(settings)
PortNumber = Annotated[str, StringConstraints(strip_whitespace=True, max_length=64, pattern=r"^[0-9]+$")]


class QueryRequest(BaseModel):
    kind: Literal["ports", "failures"] = "ports"
    pport: PortNumber
    cport: PortNumber | None = None
    page: int = Field(default=1, ge=1)
    rows: int = Field(default=10, ge=1, le=50)


class PortRecord(BaseModel):
    pport: str
    cport: str
    company_name: str = ""
    signature: str = ""
    created_at: str = ""
    failure_reason: str | None = None


class QueryResult(BaseModel):
    kind: Literal["ports", "failures"]
    page: int
    rows: int
    records: list[PortRecord]
    possibly_has_more: bool


def _text(record: dict, field: str) -> str:
    value = record.get(field)
    return value.strip() if isinstance(value, str) else ""


def _port(record: dict, field: str) -> str:
    value = record.get(field)
    port = str(value).strip() if isinstance(value, str) or type(value) is int else ""
    if not port.isascii() or not port.isdigit():
        raise PlatformError("杭州电信平台返回了缺失或无效的端口号。")
    return port


@router.post("/query", response_model=QueryResult)
def query(request: QueryRequest, response: Response) -> QueryResult:
    params = request.model_dump(exclude={"kind"}, exclude_none=True)
    failures = request.kind == "failures"
    try:
        with log_step("查询平台端口记录", page=request.page, page_size=request.rows, has_child=request.cport is not None):
            rows = client.query(failures=failures, params=params)
        with log_step("整理杭州电信结果", rows=len(rows)):
            records = [
                PortRecord(
                    pport=_port(row, "pport"),
                    cport=_port(row, "cport"),
                    company_name=_text(row, "sjsykhmc" if failures else "companyName"),
                    signature=_text(row, "cportqm" if failures else "cportsignature"),
                    created_at=_text(row, "createdate"),
                    failure_reason=_text(row, "failureReasonname") if failures else None,
                )
                for row in rows
            ]
    except PlatformError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    response.headers["Cache-Control"] = "no-store"
    return QueryResult(
        kind=request.kind,
        page=request.page,
        rows=request.rows,
        records=records,
        possibly_has_more=len(records) >= request.rows,
    )
