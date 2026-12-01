"""客户 VPN / 内网连通性检测。"""

import asyncio
from urllib.parse import urlsplit

from fastapi import HTTPException

async def ensure_customer_site_reachable(url: str, timeout_seconds: float = 5.0) -> None:
    """在启动 Chrome 前探测客户系统 URL 对应的主机端口是否可达。"""
    try:
        parsed_url = urlsplit(url.strip())
        if parsed_url.scheme not in ("http", "https") or not parsed_url.hostname:
            raise ValueError("URL 必须是有效的 http 或 https 地址。")
        port = parsed_url.port or (443 if parsed_url.scheme == "https" else 80)
        host = parsed_url.hostname
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    writer = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout_seconds,
        )
    except (OSError, asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if isinstance(exc, asyncio.CancelledError):
            raise
        safe_target = f"{host}:{port}"
        raise HTTPException(
            status_code=503,
            detail=(
                f"暂时无法连接客户系统（{safe_target}）。"
                "请先连接对应客户的 VPN，确认内网可访问后再重试。"
            ),
        ) from exc
    finally:
        if writer is not None:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except (OSError, asyncio.TimeoutError):
                pass
