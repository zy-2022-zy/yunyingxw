"""Read-only client for the Hangzhou Telecom port platform protocol."""

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from time import monotonic

import httpx

from app.config import Settings
from app.core.operation_log import log_event, log_step
from app.operators.hangzhou_telecom_crypto import CryptoError, PlatformCrypto


PORT_LIST = "cportInfoExt/list.action"
FAILURE_LIST = "cportQmFailExt/list.action"
TOKEN = "sysUserExt/getaccessToken.action"
CHINA_TIME = timezone(timedelta(hours=8))


class PlatformError(Exception):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


class _TokenExpired(Exception):
    pass


class HangzhouTelecomClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = Lock()
        self._token = ""
        self._refresh_at = 0.0

    def _connection(self) -> tuple[str, PlatformCrypto]:
        settings = self.settings
        base = settings.hangzhou_telecom_base_url.strip().rstrip("/")
        try:
            url = httpx.URL(base)
        except httpx.InvalidURL as exc:
            raise PlatformError("杭州电信平台地址配置无效。", 503) from exc
        if not base:
            raise PlatformError("杭州电信查询尚未配置，请联系管理员填写平台地址和接口凭证。", 503)
        if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
            raise PlatformError("杭州电信平台地址配置无效。", 503)
        if not all(secret.get_secret_value() for secret in (
            settings.hangzhou_telecom_app_id,
            settings.hangzhou_telecom_app_key,
            settings.hangzhou_telecom_secret,
        )):
            raise PlatformError("杭州电信接口凭证未配置，请联系管理员。", 503)
        public_key = settings.hangzhou_telecom_platform_public_key
        private_key = settings.hangzhou_telecom_client_private_key
        if not public_key or not private_key or not Path(public_key).is_file() or not Path(private_key).is_file():
            raise PlatformError("杭州电信 SM2 密钥文件未配置或不存在。", 503)
        executable = shutil.which(settings.hangzhou_telecom_openssl)
        if not executable:
            raise PlatformError("杭州电信查询需要支持 SM2 的 OpenSSL，请联系管理员配置。", 503)
        return base, PlatformCrypto(executable, public_key, private_key, settings.hangzhou_telecom_sm2_order)

    def query(self, *, failures: bool, params: dict) -> list[dict]:
        with log_step("校验杭州电信接口配置", failures_only=failures):
            base, crypto = self._connection()
        action = FAILURE_LIST if failures else PORT_LIST
        try:
            with httpx.Client(timeout=15.0, follow_redirects=False, trust_env=False) as http:
                token = self._access_token(http, base, crypto)
                try:
                    result = self._request(http, base, crypto, action, params, token)
                except _TokenExpired:
                    log_event("刷新平台凭证并重试", reason="token_expired")
                    token = self._access_token(http, base, crypto, rejected_token=token)
                    result = self._request(http, base, crypto, action, params, token)
        except _TokenExpired as exc:
            raise PlatformError("杭州电信平台拒绝了接口凭证。") from exc
        except httpx.TimeoutException as exc:
            raise PlatformError("等待杭州电信平台响应超时，请稍后重试。", 504) from exc
        except httpx.RequestError as exc:
            raise PlatformError("无法连接杭州电信平台，请检查平台地址和网络。") from exc
        except CryptoError as exc:
            raise PlatformError(str(exc)) from exc
        if not isinstance(result, list) or any(not isinstance(row, dict) for row in result):
            raise PlatformError("杭州电信平台没有返回预期的记录列表。")
        return result

    def _access_token(self, http, base, crypto, rejected_token=None) -> str:
        with self._lock:
            if self._token and monotonic() < self._refresh_at and self._token != rejected_token:
                log_event("复用缓存凭证")
                return self._token
            self._token = ""
            with log_step("获取平台凭证"):
                data = self._request(http, base, crypto, TOKEN, {
                    "appId": self.settings.hangzhou_telecom_app_id.get_secret_value(),
                    "appKey": self.settings.hangzhou_telecom_app_key.get_secret_value(),
                })
                token = data.get("accessToken") if isinstance(data, dict) else None
                if not isinstance(token, str) or not token.strip():
                    raise PlatformError("杭州电信平台没有返回有效的 accessToken。")
            try:
                expires = int(data.get("expires", data.get(" expires", 0)))
            except (TypeError, ValueError, OverflowError):
                expires = 0
            self._token = token
            self._refresh_at = monotonic() + max(0, min(expires, 86400) - 30)
            return token

    def _request(self, http, base, crypto, action, params, token=None):
        with log_step("加密并签名请求"):
            plaintext = json.dumps(params, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ciphertext = crypto.encrypt(plaintext)
            timestamp = datetime.now(CHINA_TIME).strftime("%Y%m%d%H%M%S")
            secret = self.settings.hangzhou_telecom_secret.get_secret_value().encode("utf-8")
            signed_data = plaintext if self.settings.hangzhou_telecom_sign_data == "plaintext" else ciphertext.encode("ascii")
            body = {
                "sign": crypto.sign(secret + signed_data + timestamp.encode("ascii") + secret),
                "timestamp": timestamp,
                "data": ciphertext,
            }
            if token is not None:
                body["accessToken"] = token

        with log_step("发送请求并检查平台响应") as step:
            response = http.post(base + "/" + action, json=body)
            step["status"] = response.status_code
            if response.status_code == 401:
                raise _TokenExpired()
            if not response.is_success:
                raise PlatformError(f"杭州电信平台返回 HTTP {response.status_code}。")
        with log_step("解析并解密响应") as step:
            try:
                envelope = response.json()
            except ValueError as exc:
                raise PlatformError("杭州电信平台返回的内容不是 JSON。") from exc
            if not isinstance(envelope, dict):
                raise PlatformError("杭州电信平台响应格式异常。")
            success = envelope.get("success")
            if success is not True and not (isinstance(success, str) and success.lower() == "true"):
                code = envelope.get("errorCode")
                step["operator_error_code"] = code
                suffix = f"（错误码 {code}）" if type(code) is int else ""
                operation = "取凭证" if action == TOKEN else "查询"
                raise PlatformError(f"杭州电信平台{operation}失败{suffix}。")
            ciphertext = envelope.get("data")
            if not isinstance(ciphertext, str):
                raise PlatformError("杭州电信平台响应缺少加密的 data 字段。")
            try:
                return json.loads(crypto.decrypt(ciphertext).decode("utf-8"))
            except (UnicodeError, ValueError) as exc:
                raise PlatformError("杭州电信平台 data 解密后不是 UTF-8 JSON。") from exc
