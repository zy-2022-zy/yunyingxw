"""业务任务并发控制。

完整任务锁保证上传/查询等任务不会争用同一个浏览器；操作锁保护单次页面操作。
锁的实际持有范围仍由业务流程决定，保持现有执行语义。
"""

import asyncio


class TaskManager:
    def __init__(self) -> None:
        self.task_lock = asyncio.Lock()
        self.operation_lock = asyncio.Lock()

