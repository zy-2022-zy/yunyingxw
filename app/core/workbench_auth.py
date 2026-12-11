"""平台侧 API 认证：门户人工登录后由工作台签发 Token，供调用方访问数据网关。

设计要点：

- 门户的会话（cookies / token 请求头）只保存在本机工作进程和认证快照里，
  不对外暴露；对外只提供本平台自己签发的 Bearer Token。
- 静态 ``WORKBENCH_API_TOKEN``（.env 配置）与登录后动态签发的 Token 二者任一
  有效即可，方便既有人值守登录、也有无人值守的机器调用。
- Token 文件只存 SHA-256 摘要，明文只在签发那一次响应里返回。
- 数据接口默认仅允许本机调用，避免把门户会话能力暴露到局域网。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException, Request

from app.config import settings
from app.core.operation_log import log_event


def token_path() -> Path:
    return settings.changsha_mobile_data_dir / "auth" / "platform-token.json"


def _read() -> dict:
    try:
        data = json.loads(token_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(data: dict) -> None:
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)
    try:
        path.chmod(0o600)
    except OSError:  # Windows 上 chmod 语义有限，忽略即可。
        pass


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_token() -> tuple[str, str]:
    """签发并返回 (明文 Token, 签发时间)。明文仅本次返回。"""
    token = secrets.token_urlsafe(32)
    issued_at = datetime.now(timezone.utc).isoformat()
    _write({"version": 1, "digest": _digest(token), "issued_at": issued_at,
            "portal_session": "signed_in"})
    return token, issued_at


def revoke_token() -> None:
    try:
        token_path().unlink()
    except FileNotFoundError:
        pass


def token_issued() -> bool:
    return bool(_read().get("digest"))


def token_issued_at() -> str | None:
    issued_at = _read().get("issued_at")
    return issued_at if isinstance(issued_at, str) else None


def static_token() -> str:
    return settings.workbench_api_token.get_secret_value()


def _provided_token(request: Request) -> str:
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return request.headers.get("x-api-key", "").strip()


async def require_platform_token(request: Request) -> str:
    """数据网关的统一鉴权依赖。"""
    host = request.client.host if request.client else ""
    loopback = {"127.0.0.1", "::1", "localhost", "testclient"}
    if not settings.workbench_api_allow_remote and host not in loopback:
        log_event("校验工作台授权", outcome="failed", reason="remote_access_denied")
        raise HTTPException(
            403, "数据接口默认仅允许本机调用；如需远程访问请设置 "
                 "WORKBENCH_API_ALLOW_REMOTE=true 并配置平台 Token。")

    token = _provided_token(request)
    if not token:
        log_event("校验工作台授权", outcome="failed", reason="platform_token_missing")
        raise HTTPException(
            401, "缺少平台 API Token。请先调用 POST /api/gateway/changsha/auth/login "
                 "完成门户登录并签发 Token，或在 .env 配置 WORKBENCH_API_TOKEN。")

    stored = _read().get("digest")
    configured = static_token()
    valid = (
        isinstance(stored, str) and hmac.compare_digest(_digest(token), stored)
    ) or (
        bool(configured) and hmac.compare_digest(token, configured)
    )
    if not valid:
        log_event("校验工作台授权", outcome="failed", reason="platform_token_invalid")
        raise HTTPException(401, "平台 API Token 无效，请重新调用 /auth/login 签发。")
    return token
