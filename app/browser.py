"""兼容旧导入路径；浏览器管理器实现已迁移至 app.core.browser。"""
from app.core.browser import BrowserManager, browser_manager

__all__ = ["BrowserManager", "browser_manager"]
