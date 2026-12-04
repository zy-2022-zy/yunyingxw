"""北京移动任务 API。路由只负责协议适配，业务逻辑位于 service 层。"""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Body, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, HttpUrl, StringConstraints, model_validator

from app.services.beijing_mobile_task_store import task_store
from app.services.beijing_mobile_service import beijing_mobile_task_service
from app.operators.beijing_mobile.import_portal import CONSENT_PAGE, SIGNATURE_PAGE

router = APIRouter(prefix="/api/beijing-mobile", tags=["北京移动"])


class CreateTaskRequest(BaseModel):
    title: str = Field(default="北京移动自动化任务", max_length=120)
    system_url: HttpUrl
    payload: dict[str, Any] = Field(default_factory=dict)
    callback_url: HttpUrl | None = None


PortNumber = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
EntryMonth = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{3}-(?:0[1-9]|1[0-2])$")]
PortalFilename = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class PortManagementRequest(BaseModel):
    main_port: PortNumber


class PortStatusRequest(BaseModel):
    main_port: PortNumber | None = None
    child_ports: list[PortNumber] = Field(default_factory=list)
    max_rows: int | None = Field(default=None, ge=1)
    entry_month: EntryMonth | None = None
    portal_filename: PortalFilename | None = None

    @model_validator(mode="after")
    def validate_filters(self):
        if self.main_port is None and not self.child_ports and not self.portal_filename:
            raise ValueError("请至少填写主端口号、子端口号或门户文件名。")
        if self.max_rows is not None and (self.main_port is None or self.child_ports):
            raise ValueError("最多查询条数仅适用于按主端口号查询。")
        return self


@router.post("/login")
async def open_portal_login():
    """一键打开北京移动门户，或切回本地已经打开的门户会话。"""
    return await beijing_mobile_task_service.open_portal_login()


@router.post("/tasks")
async def create_task(request: CreateTaskRequest):
    """接收上游业务数据并持久化；当前由本地前端调用，后续可由业务平台调用。"""
    return beijing_mobile_task_service.create_task(
        title=request.title,
        system_url=str(request.system_url),
        payload=request.payload,
        callback_url=str(request.callback_url) if request.callback_url else None,
    )


@router.get("/tasks")
async def list_tasks(limit: int = Query(default=50, ge=1, le=200)):
    items = task_store.list(limit=limit)
    session = task_store.get_browser_session()
    return {"items": items, "count": len(items), "portal_task_id": session[0] if session else None}


@router.get("/port-imports")
async def list_recent_port_imports(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {"items": task_store.recent_port_imports()}


@router.get("/port-workbooks/{workbook_id}")
def download_port_workbook(workbook_id: UUID):
    path = task_store.get_port_workbook(workbook_id)
    if path is None:
        raise HTTPException(404, "未找到这份本地回填文件。")
    return FileResponse(
        path, filename=path.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/tasks/{task_id}")
async def get_task(task_id: str):
    return beijing_mobile_task_service.get_task(task_id)


@router.post("/tasks/{task_id}/vpn-check")
async def check_task_vpn(task_id: str):
    """检测当前电脑是否已连通该任务对应的北京移动内网网站。"""
    return await beijing_mobile_task_service.check_vpn(task_id)


@router.post("/tasks/{task_id}/open-page")
async def open_task_login_page(task_id: str):
    """在专用 Chrome 中打开业务系统，等待业务人员手动登录。"""
    return await beijing_mobile_task_service.open_login_page(task_id)


@router.get("/tasks/{task_id}/pages")
async def list_task_pages(task_id: str, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await beijing_mobile_task_service.list_pages(task_id)


@router.get("/tasks/{task_id}/dom")
async def capture_task_dom(task_id: str, response: Response, page_id: str | None = None):
    response.headers["Cache-Control"] = "no-store"
    return await beijing_mobile_task_service.capture_dom(task_id, page_id)


@router.post("/tasks/{task_id}/port-management")
async def read_port_management(task_id: str, request: PortManagementRequest, response: Response):
    """复用已登录的行业短信实名制页面，按主端口号读取端口管理表。"""
    response.headers["Cache-Control"] = "no-store"
    return await beijing_mobile_task_service.read_port_management(task_id, request.main_port)


@router.post("/tasks/{task_id}/port-status")
@router.post("/tasks/{task_id}/port-status/by-child")
@router.post("/tasks/{task_id}/port-status/search")
@router.post("/tasks/{task_id}/port-status/search/bounded")
@router.post("/tasks/{task_id}/port-status/search/by-month")
@router.post("/tasks/{task_id}/port-status/search/file-history")
async def read_port_status(task_id: str, request: PortStatusRequest, response: Response):
    """按主端口号或多个子端口号查询录入，再核对校验通过的子端口。"""
    response.headers["Cache-Control"] = "no-store"
    return await beijing_mobile_task_service.read_port_status(
        task_id, request.main_port, request.child_ports, max_rows=request.max_rows, entry_month=request.entry_month,
        portal_filename=request.portal_filename,
    )


@router.post("/tasks/{task_id}/end-session")
async def end_task_session(task_id: str):
    return await beijing_mobile_task_service.end_session(task_id)


@router.post("/tasks/{task_id}/port-status/search/by-file")
@router.post("/tasks/{task_id}/port-status/search/by-file-history")
async def read_port_file_status(
    task_id: str, response: Response, port_file: Annotated[UploadFile, File()],
    entry_month: Annotated[EntryMonth | None, Form()] = None,
    portal_filename: Annotated[PortalFilename | None, Form()] = None,
):
    """读取 Excel 的子端口，先查门户文件历史，再按导入状态继续。"""
    response.headers["Cache-Control"] = "no-store"
    return await beijing_mobile_task_service.read_port_file_status(
        task_id, port_file, entry_month=entry_month, portal_filename=portal_filename,
    )


@router.post("/tasks/{task_id}/port-import-status")
@router.post("/tasks/{task_id}/port-import-status/by-month")
@router.post("/tasks/{task_id}/port-import-status/file-history")
async def read_port_import_status(
    task_id: str, response: Response, upload_id: Annotated[int, Body(embed=True, ge=1, le=2**63 - 1)],
    entry_month: Annotated[EntryMonth | None, Body()] = None,
    portal_filename: Annotated[PortalFilename | None, Body()] = None,
):
    """用上传时保存的子端口号执行原有录入与管理查询。"""
    response.headers["Cache-Control"] = "no-store"
    return await beijing_mobile_task_service.read_port_import_status(
        task_id, upload_id, entry_month=entry_month, portal_filename=portal_filename,
    )


@router.post("/tasks/{task_id}/port-import")
async def import_ports(
    task_id: str, response: Response, port_file: Annotated[UploadFile, File()],
    signature_excel: Annotated[UploadFile | None, File()] = None,
    signature_zip: Annotated[UploadFile | None, File()] = None,
    consent_excel: Annotated[UploadFile | None, File()] = None,
    consent_zip: Annotated[UploadFile | None, File()] = None,
):
    """导入选传材料，回填运营商文件名后提交真实发送端口文件。"""
    response.headers["Cache-Control"] = "no-store"
    return await beijing_mobile_task_service.import_ports(
        task_id, port_file, signature_excel, signature_zip, consent_excel, consent_zip,
    )


@router.post("/tasks/{task_id}/material-import/{material}")
async def import_material_files(
    task_id: str, material: Literal["signature", "consent"], response: Response,
    excel: Annotated[UploadFile, File()], archive: Annotated[UploadFile, File()],
):
    response.headers["Cache-Control"] = "no-store"
    kind = SIGNATURE_PAGE if material == "signature" else CONSENT_PAGE
    return await beijing_mobile_task_service.import_material_files(task_id, kind, excel, archive)
