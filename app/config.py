import os
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


_default_profile = str(
    Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ChromeAutomationTest"
)


class Settings(BaseSettings):
    app_name: str = "运营商报备自动化助手"
    app_host: str = "127.0.0.1"
    app_port: int = 8000
    operation_log_dir: Path = Path(_default_profile).parent / "yunyingxw" / "logs"
    workbench_download_dir: Path = Path(_default_profile).parent / "yunyingxw" / "downloads"
    browser_timeout_ms: int = 20_000
    browser_cdp_url: str = "http://127.0.0.1:9222"
    browser_user_data_dir: str = _default_profile
    beijing_mobile_browser_user_data_dir: Path = Path(_default_profile).with_name("ChromeAutomationBeijingMobile")
    changsha_mobile_data_dir: Path = Path(_default_profile).parent / "yunyingxw" / "changsha-mobile"
    changsha_mobile_browser: Literal["chrome", "msedge"] = "chrome"
    changsha_mobile_node: str = ""
    # 长沙移动门户基址。留空时沿用工作进程内置地址（/ismsports/）；
    # 门户实际部署在 /temps/ 等其它路径时，在这里显式指定。
    changsha_mobile_portal_base_url: str = ""
    # 门户网关层 HMAC-SHA256 签名密钥。默认使用前端 JS 内置值；
    # 门户前端改版换密钥时，在这里覆盖即可，无需改代码。
    changsha_mobile_sign_key: str = ""
    # 平台数据网关的调用凭证。静态 Token 可在 .env 直接配置；
    # 不配置时由 POST /api/gateway/changsha/auth/login 在门户人工登录后动态签发。
    workbench_api_token: SecretStr = SecretStr("")
    # 是否允许非本机地址调用数据网关接口（默认仅 127.0.0.1）。
    workbench_api_allow_remote: bool = False
    mobile_yinliu_browser_user_data_dir: Path = Path(_default_profile).with_name("ChromeAutomationMobileYinliu")
    mobile_yinliu_upload_history_dir: Path = Path(_default_profile).parent / "yunyingxw" / "mobile_yinliu_uploads"
    hangzhou_telecom_base_url: str = ""
    hangzhou_telecom_app_id: SecretStr = SecretStr("")
    hangzhou_telecom_app_key: SecretStr = SecretStr("")
    hangzhou_telecom_secret: SecretStr = SecretStr("")
    hangzhou_telecom_platform_public_key: str = ""
    hangzhou_telecom_client_private_key: SecretStr = SecretStr("")
    hangzhou_telecom_openssl: str = "openssl"
    hangzhou_telecom_sm2_order: Literal["c1c3c2", "c1c2c3"] = "c1c3c2"
    hangzhou_telecom_sign_data: Literal["ciphertext", "plaintext"] = "ciphertext"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
