"""兼容旧导入路径；操作节奏实现已迁移至 app.core.action_pacing。"""
from app.core.action_pacing import wait_between_actions

__all__ = ["wait_between_actions"]
