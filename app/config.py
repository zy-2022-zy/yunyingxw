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
    mobile_yinliu_browser_user_data_dir: Path = Path(_default_profile).with_name("ChromeAutomationMobileYinliu")
    mobile_yinliu_upload_history_dir: Path = Path(_default_profile).parent / "yunyingxw" / "mobile_yinliu_uploads"
    hangzhou_telecom_base_url: str = ""
    hangzhou_telecom_app_id: SecretStr = SecretStr("")
    hangzhou_telecom_app_key: SecretStr = SecretStr("")
    hangzhou_telecom_secret: SecretStr = SecretStr("")
    hangzhou_telecom_platform_public_key: str = ""
    hangzhou_telecom_client_private_key: str = ""
    hangzhou_telecom_openssl: str = "openssl"
    hangzhou_telecom_sm2_order: Literal["c1c3c2", "c1c2c3"] = "c1c3c2"
    hangzhou_telecom_sign_data: Literal["ciphertext", "plaintext"] = "ciphertext"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
