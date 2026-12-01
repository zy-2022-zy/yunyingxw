"""北京移动网页自动化入口占位。

后续在确认客户系统页面结构后实现登录、导航、上传和结果查询。
本模块不依赖 FastAPI 路由或前端页面。
"""

from typing import Any


async def execute_task(task: dict[str, Any]) -> dict[str, Any]:
    """执行北京移动自动化任务（待实现）。

    这里保留稳定的服务层调用接口，避免任务调度层依赖具体页面操作。
    """
    raise NotImplementedError("北京移动网页自动化流程尚未实现。")
