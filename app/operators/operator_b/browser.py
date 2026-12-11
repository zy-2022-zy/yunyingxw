"""上海移动：浏览器会话。

与 app/core/browser.py 的区别
-----------------------------
全局 BrowserManager 面向「服务端自己启动 Chrome、任务结束就关闭」的场景。
上海移动的要求不同：

  · 人工登录要一直保留，所以**任务结束后绝不关闭浏览器**——
    关掉登录态就没了，而入口页的 JKToken 是一次性的，
    关掉业务页就得重新走完两段登录。
  · 用户不该手动去起浏览器。点一次「开始查询」就该一路跑完，
    所以连不上时**由服务自动把 Chrome 唤起来**。

因此这里单独维护一条指向 9223 端口的 CDP 连接，
并且在连不上时自动启动 Chrome（profile 损坏则换个目录重试）。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Browser, BrowserContext, Error as PlaywrightError
from playwright.async_api import Page, Playwright, async_playwright

from app.config import settings
from app.operators.operator_b.config import (
    CDP_PROFILE_DIR,
    CDP_URL,
    STEP1_PORTAL_URL,
)

#: 浏览器相关的排查日志。唤起 Chrome 失败时（比如秒退、CDP 起不来），
#: 光看「没弹浏览器」很难判断原因，这里把关键节点打出来。
import logging  # noqa: E402

logger = logging.getLogger("sh_mobile.browser")

#: Chrome 启动后等待 CDP 就绪的最长秒数。
CHROME_START_TIMEOUT = 30

#: profile 损坏导致 Chrome 秒退时，换目录重试的次数上限。
#: 每换一个目录就换一个独立 profile，不污染原有登录态。
PROFILE_RETRY_LIMIT = 3

#: Win32 窗口层级常量。
#: HWND_TOPMOST = -1，HWND_NOTOPMOST = -2。
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
#: SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW = 0x0001 | 0x0002 | 0x0040
SWP_NOMOVE = 0x0001
SWP_NOSIZE = 0x0002
SWP_SHOWWINDOW = 0x0040

#: 调试浏览器的窗口标题。
#: 用醒目标识，用户屏幕上开着好几个浏览器时一眼能认出是哪个。
#: （实测页面标题是「政企网厅首页_上海移动政企网厅」，
#:   跟用户自己的 Edge 混在一起根本认不出来。）
WINDOW_TITLE = "上海移动报备 · 请在此完成登录"


def find_chrome() -> str:
    """在常见安装位置查找 Google Chrome。"""
    candidates = [
        Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise FileNotFoundError(
        "没有找到 Google Chrome。请确认已安装 Chrome，或检查安装路径。"
    )


def cdp_host_port(cdp_url: str) -> tuple[str, int]:
    """从 CDP URL 里取出监听地址与端口。"""
    parsed = urlsplit(cdp_url)
    host = parsed.hostname or "127.0.0.1"
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("Chrome CDP 只能监听本机地址，不能暴露到局域网或公网。")
    return host, parsed.port or 9222


def probe_cdp(cdp_url: str, timeout: float = 2.0) -> dict | None:
    """探测 CDP 是否就绪；未就绪返回 None。"""
    try:
        with urllib.request.urlopen(
            f"{cdp_url}/json/version", timeout=timeout
        ) as resp:
            import json

            return json.load(resp)
    except Exception:
        return None


def _port_in_use(host: str, port: int) -> bool:
    """端口是否已被占用。"""
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex((host, port)) == 0


def _chrome_creation_flags() -> int:
    """启动 Chrome 的进程标志。

    CREATE_NEW_PROCESS_GROUP：让 Chrome 不被 Ctrl+C 之类的信号打断。
    DETACHED_PROCESS：切断与父进程的生命周期关系——
    服务重启或 CLI 退出时，Chrome 不会被一起回收，
    用户刚做完的人工登录也就不会白费。
    """
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
    return flags


def primary_screen_position() -> tuple[int, int]:
    """主显示器的左上角坐标。

    为什么需要它
    ------------
    多显示器机器上，Chrome 会把窗口恢复到**上次关闭时所在的那块屏**。
    实测踩过：窗口被恢复到副屏（x=1912），而主屏是 (0,0,1920,1080)，
    窗口整个落在主屏可视区之外——浏览器明明开着，用户却完全看不到，
    只能对着一个空窗口等登录。

    所以启动时强制指定位置：落在主屏工作区左上角，
    并且不最大化（最大化时 Chrome 仍会挑一块屏）。
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32

        class _MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        monitors: list[tuple] = []

        def _cb(hmon, _lparam):
            info = _MONITORINFO()
            info.cbSize = ctypes.sizeof(_MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                monitors.append((info.rcMonitor, info.rcWork, info.dwFlags))
            return True

        proc_t = ctypes.WINFUNCTYPE(
            ctypes.c_bool, wintypes.HMONITOR, wintypes.LPARAM
        )
        user32.EnumDisplayMonitors(None, None, proc_t(_cb), 0)
        if not monitors:
            return (0, 0)
        # dwFlags 的 MONITORINFOF_PRIMARY 位表示主显示器。
        for mon, _work, flags in monitors:
            if flags & 1:
                return (mon.left, mon.top)
        return (monitors[0][0].left, monitors[0][0].top)
    except Exception:
        # 拿不到就退回 (0,0)，总比落在屏幕外好。
        return (0, 0)


#: 各阶段对应的「要人做什么」。
#: 人工登录要填三样：账号、图片验证码、短信验证码，
#: 只说「请完成登录」用户往往不知道要填哪几项，
#: 页面上图片验证码还得肉眼识别，脚本代替不了。
STAGE_HINTS = {
    "等待第一段登录（政企网厅）": (
        "请在浏览器「政企网厅」页完成短信验证码登录。"
    ),
    "等待第二段登录（合作伙伴自维护系统）": (
        "请在浏览器「合作伙伴自维护系统」页填写登录账号、"
        "图片验证码，点「获取验证码」后填入短信验证码，再点登录。"
    ),
    "等待两段人工登录": (
        "请在浏览器依次完成两段登录：政企网厅 → 合作伙伴自维护系统。"
    ),
    "业务页就绪": "已到达业务页，正在继续。",
    "查询完成": "查询完成。",
    "两段登录完成": "登录已完成，正在进入业务页。",
    "临时查询完成": "临时查询完成。",
    "导出结果": "正在导出查询结果，请稍候。",
}


def stage_hint(stage: str) -> str:
    """阶段对应的操作提示；查询中给出具体端口号。

    **必须永远返回非空**（除了「空闲」）。
    前端只在 ``hint`` 非空时才刷新提示框（见 static/shanghai-mobile.js 的
    轮询逻辑），一旦这里返回空串，屏幕上那条旧提示就再也不动了——
    用户明明已经登录成功，界面却一直挂着「请填写登录账号、验证码」，
    只能以为系统卡死，于是反复点查询（实测连点 5 次、排队 20 分钟）。
    所以未登记的阶段直接回显阶段名，宁可措辞朴素，也不能让提示停住。
    """
    if not stage or stage == "空闲":
        return ""
    if stage.startswith("查询端口"):
        return f"正在查询 {stage[len('查询端口 '):]}，请稍候。"
    if stage.startswith("导出「"):
        return stage + "，数据量大时需要等一会儿。"
    known = STAGE_HINTS.get(stage)
    if known:
        return known
    return f"正在{stage}，请稍候。"


def restore_chrome_window(keep_topmost: bool = False) -> bool:
    """把最小化 / 被盖住的 Chrome 窗口恢复出来并提到最前。

    为什么需要
    ----------
    「浏览器开着但用户看不到」实测有两种形态：

    1. **最小化**：窗口状态 minimized，坐标 ``(-32000,-32000)``、
       尺寸被压成 ``160x28``。CDP 的 ``setWindowBounds`` 有时能救，
       但 Chrome 启动后会从 profile 恢复上次状态把它改回去。
    2. **被盖住**：窗口正常显示，但 z 序压在一堆程序下面
       （实测这台机器上有向日葵、企业微信、Edge 等占着前台）。
       这种情况 ``IsWindowVisible`` 是 True，看起来一切正常，
       用户屏幕上却什么都看不到。

    对付第 2 种光靠 ``SetForegroundWindow`` 不行——
    Windows 的**前台锁定**会拒绝非前台进程抢焦点。
    正规做法是 ``AttachThreadInput``：把自己的线程临时挂到
    前台线程的输入队列上，再置前就合法了。

    ``keep_topmost=True`` 会让窗口**一直置顶**。
    短暂置顶再撤掉是不够的——用户的 Edge 会在一两秒内抢回前台，
    调试窗口又被盖回去（表现为「时好时坏」）。
    唤醒场景要保持置顶，等用户登录完再撤（见 :func:`unpin_chrome_window`）。

    只处理**属于本 CDP 调试端口**的 Chrome 窗口，不碰用户自己的浏览器。
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32

        # 只认挂在本调试端口上的 Chrome 进程，
        # 免得把用户自己的浏览器也一并拉起来。
        target_pids = _chrome_pids_on_cdp_port()
        if not target_pids:
            return False

        pos_x, pos_y = primary_screen_position()
        restored = False

        class _RECT(ctypes.Structure):
            _fields_ = [
                ("left", wintypes.LONG),
                ("top", wintypes.LONG),
                ("right", wintypes.LONG),
                ("bottom", wintypes.LONG),
            ]

        proc_t = ctypes.WINFUNCTYPE(
            ctypes.c_bool, wintypes.HWND, wintypes.LPARAM
        )

        def _cb(hwnd, _lparam):
            nonlocal restored
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in target_pids:
                return True
            if not user32.IsWindowVisible(hwnd):
                return True
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            # Chrome 的顶层窗口类名固定是 Chrome_WidgetWin_1；
            # 其它类名（弹窗、气泡）不摆位。
            if cls.value != "Chrome_WidgetWin_1":
                return True
            # 无标题的是 Chrome 内部的小控件窗口（类名相同但不是浏览器窗口），
            # 摆位它只会把它挪到屏幕角落留下杂点，直接跳过。
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            rect = _RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            # 最小化的窗口坐标是 (-32000,-32000)，尺寸 160x28。
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.MoveWindow(hwnd, pos_x, pos_y, 1400, 900, True)
            # 改窗口标题，做醒目标识。
            # 用户屏幕上可能开着好几个浏览器（实测还有 Edge 占满整屏），
            # 标题叫「政企网厅首页_…」根本认不出来是哪一个。
            user32.SetWindowTextW(hwnd, WINDOW_TITLE)
            _force_to_front(hwnd, keep_topmost=keep_topmost)
            restored = True
            return True

        user32.EnumWindows(proc_t(_cb), 0)
        return restored
    except Exception:
        return False


def _force_to_front(hwnd, keep_topmost: bool = False) -> bool:
    """强行把窗口提到前台，绕开 Windows 的前台锁定。

    做法
    ----
    1. 拿到当前前台窗口的所属线程
    2. ``AttachThreadInput`` 把自己的线程挂到那个线程的输入队列上
       ——此时抢焦点是合法的
    3. ``SetForegroundWindow`` + ``BringWindowToTop`` 置前
    4. 摘掉输入队列的关联

    关于 TOPMOST
    -----------
    短暂置一次 TOPMOST 再撤掉，只能保证**那一瞬间**在最上层。
    实测这样不稳：用户的 Edge 会在一两秒内抢回前台，调试窗口
    又被盖回去（表现为「时好时坏」）。

    所以 ``keep_topmost=True`` 时**保持置顶不撤**——用户切过去就能操作，
    不会被抢回去。调用方负责稍后调 :func:`unpin_chrome_window` 撤掉。

    ``keep_topmost=False`` 用于「只想推一把、不想影响用户」的场合。
    """
    try:
        import ctypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        current_thread = kernel32.GetCurrentThreadId()
        foreground = user32.GetForegroundWindow()
        fg_thread = (
            user32.GetWindowThreadProcessId(foreground, None)
            if foreground else None
        )

        attached = False
        if fg_thread and fg_thread != current_thread:
            attached = bool(user32.AttachThreadInput(current_thread, fg_thread, True))
        try:
            user32.SetWindowPos(
                hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW,
            )
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            if not keep_topmost:
                user32.SetWindowPos(
                    hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW,
                )
        finally:
            if attached:
                user32.AttachThreadInput(current_thread, fg_thread, False)
        return True
    except Exception:
        return False


def unpin_chrome_window() -> bool:
    """撤掉调试窗口的置顶状态。

    置顶是为了让用户切得过去、看得见。用完要撤，
    否则这个窗口会一直压着用户的其它程序。
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        target_pids = _chrome_pids_on_cdp_port()
        if not target_pids:
            return False

        unpinned = False
        proc_t = ctypes.WINFUNCTYPE(
            ctypes.c_bool, wintypes.HWND, wintypes.LPARAM
        )

        def _cb(hwnd, _lparam):
            nonlocal unpinned
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in target_pids:
                return True
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            if cls.value != "Chrome_WidgetWin_1":
                return True
            if user32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            user32.SetWindowPos(
                hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW,
            )
            unpinned = True
            return True

        user32.EnumWindows(proc_t(_cb), 0)
        return unpinned
    except Exception:
        return False


def _chrome_pids_on_cdp_port() -> set[int]:
    """找出挂在本 CDP 调试端口上的 Chrome 进程 PID 集合。

    做法：遍历本机 chrome.exe 进程，命令行里带
    ``--remote-debugging-port=<port>`` 的就是它。
    只认这个端口，避免把用户自己开的浏览器也拉起来。
    """
    try:
        import psutil
    except ImportError:
        return set()

    try:
        _host, port = cdp_host_port(CDP_URL)
    except Exception:
        return set()
    marker = f"--remote-debugging-port={port}"

    pids: set[int] = set()
    try:
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if (proc.info["name"] or "").lower() != "chrome.exe":
                    continue
                cmdline = proc.info["cmdline"] or []
                if any(marker in part for part in cmdline):
                    pids.add(proc.info["pid"])
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
    except Exception:
        return set()
    return pids


def dismiss_chrome_restore_bubble() -> bool:
    """关掉 Chrome 的「要恢复页面吗？」气泡。

    为什么需要
    ----------
    Chrome 上次异常退出（比如被强杀）后，下次启动会弹一个
    「要恢复页面吗？」的恢复气泡。它是 Chrome 的原生 UI，
    Playwright 操作不到，但它会**挡住页面左上角**——
    人工登录时点的「获取验证码」可能正好被它盖住。

    这个气泡是独立顶层窗口，标题固定为「要恢复页面吗？」，
    按窗口标题找到后关掉即可。
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        targets: list[int] = []

        def _cb(hwnd, _lparam):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if buf.value.strip() == "要恢复页面吗？":
                    targets.append(hwnd)
            return True

        proc_t = ctypes.WINFUNCTYPE(
            ctypes.c_bool, wintypes.HWND, wintypes.LPARAM
        )
        user32.EnumWindows(proc_t(_cb), 0)
        closed = False
        for hwnd in targets:
            # 发送 WM_CLOSE，等价于点那个「×」。
            if user32.PostMessageW(hwnd, 0x0010, 0, 0):
                closed = True
        return closed
    except Exception:
        return False


async def bring_window_to_front(context) -> bool:
    """把浏览器窗口挪到主屏并从最小化状态恢复。

    为什么需要
    ----------
    Chrome 会记住上次窗口的状态：位置在第几块屏、有没有最小化。
    实测踩过两种情况：

      · 多显示器机器上，窗口被恢复到**副屏**（x=1912），
        整个落在主屏可视区外——浏览器明明开着，用户却完全看不到；
      · 窗口被**最小化**（状态 minimized），连在主屏上也看不见。

    命令行参数（--window-position / --window-size）只解决位置，
    解决不了「最小化」——Chrome 仍会用保存下来的状态。
    所以连上之后用 CDP 直接把窗口摆到主屏、恢复成 normal。

    位置取主屏左上角，大小固定 1400x900。
    """
    try:
        pages = context.pages
        if not pages:
            return False
        session = await context.new_cdp_session(pages[0])
        try:
            info = await session.send("Browser.getWindowForTarget")
            window_id = info["windowId"]
            pos_x, pos_y = primary_screen_position()
            await session.send(
                "Browser.setWindowBounds",
                {
                    "windowId": window_id,
                    "bounds": {
                        "left": pos_x,
                        "top": pos_y,
                        "width": 1400,
                        "height": 900,
                        # normal = 取消最小化并显示出来
                        "windowState": "normal",
                    },
                },
            )
            return True
        finally:
            await session.detach()
    except Exception:
        return False


async def ensure_window_visible(context) -> bool:
    """保证浏览器窗口真的在用户屏幕上看得见。

    为什么需要
    ----------
    单靠 CDP 的 ``setWindowBounds`` 不够。实测踩到的三个问题：

      1. Chrome 启动 → CDP 握手成功（这时摆一次窗口是有效的）
      2. Chrome 随后从 profile 里**恢复上次窗口状态**，
         把窗口又改回「最小化」
      3. 窗口正常显示，但**被别的程序整个盖住**——
         实测这台机器上 Edge 占满整块主屏（1920x1080），
         调试 Chrome 就在它下面，屏幕上一点都看不见

    所以这里做四件事：
      · CDP 摆位（位置 + 取消最小化），摆两次，中间等 Chrome 恢复完
      · Win32 兜底（取消最小化 + 摆到主屏 + 提到最前）
      · ``Page.bring_to_front()`` —— Playwright 官方置前手段
      · 改窗口标题成醒目标识（「上海移动报备 · 请在此完成登录」），
        用户屏幕上开着好几个浏览器时一眼能认出是哪个
    """
    ok = await bring_window_to_front(context)
    # 等 Chrome 把 profile 里的窗口状态恢复完，再摆一次。
    await asyncio.sleep(1.5)
    ok = await bring_window_to_front(context) or ok
    # Win32 兜底：取消最小化 + 摆到主屏 + 提到最前。
    ok = restore_chrome_window() or ok
    # 标签页置前：让浏览器窗口整体出现在前台。
    ok = await bring_page_to_front(context) or ok
    dismiss_chrome_restore_bubble()
    return ok


async def bring_page_to_front(context) -> bool:
    """把当前标签页提到前面，浏览器窗口随之显示到用户眼前。

    Playwright 的 ``Page.bring_to_front()`` 会走 CDP 的
    ``Page.bringToFront``，实测能越过其它程序的遮挡，
    把调试窗口顶到前台。

    只提**有内容的**页——``about:blank`` 那种占位空页提了也没意义，
    反而会让窗口标题变成「about:blank - Google Chrome」，用户认不出来。
    """
    pages = list(context.pages)
    if not pages:
        return False
    # 业务页优先，其次登录页，其次其它有内容的页。
    # about:blank 排最后——它只是启动时的占位页。
    def _rank(page) -> int:
        url = page.url or ""
        if "agentIndustrySMSPort" in url:
            return 0
        if "10086.cn" in url:
            return 1
        if url and url != "about:blank":
            return 2
        return 3

    pages.sort(key=_rank)
    # 只提第一个够用的（有内容的那个），别把空页也提上来。
    target = pages[0]
    if _rank(target) == 3 and len(pages) > 1:
        target = pages[1] if _rank(pages[1]) < 3 else target
    try:
        await target.bring_to_front()
        return True
    except Exception:
        return False


async def pop_window_to_user(context) -> bool:
    """把浏览器窗口「弹」到用户眼前——这是唤醒动作的最后一步。

    前面几步解决的是「窗口在不在正确位置、最小没最小化」，
    这一步解决的是「用户能不能立刻看到它」：

      · ``Page.bring_to_front()`` —— 把标签页提到前面
      · 改窗口标题成醒目标识 —— 用户屏幕上开着好几个浏览器时能认出来
      · 再次置前 —— 改完标题后窗口可能被压回底层

    实测：用户 Edge 占满整块主屏时，调试 Chrome 原本完全被盖住，
    走完这几步后窗口就到了前台。
    """
    ok = await bring_page_to_front(context)
    # 改标题（Win32 改窗口标题比改页面标题可靠，即时生效）。
    ok = rename_chrome_window() or ok
    # 摆位 + **保持置顶**。短暂置顶会被用户的 Edge 抢回去，
    # 保持置顶用户才能稳稳切过去操作。
    ok = restore_chrome_window(keep_topmost=True) or ok
    # 最后统一置前：这一下之后窗口在 z 序最上层。
    ok = await bring_page_to_front(context) or ok
    # Chrome 会用当前页面的标题当窗口标题，所以最后再改一次。
    # 这一步必须排在最后，否则标题会被 Chrome 改回去。
    ok = rename_chrome_window() or ok
    return ok


def rename_chrome_window() -> bool:
    """把调试 Chrome 的窗口标题改成醒目标识。

    为什么需要
    ----------
    窗口标题默认是当前页面标题（「政企网厅首页_上海移动政企网厅」，
    或是空白页的「about:blank - Google Chrome」）。用户屏幕上同时
    开着 Edge、Firefox、微信、企微，标题压根认不出来是哪个浏览器。

    改成「上海移动报备 · 请在此完成登录」后，一眼就知道该点哪个。
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        target_pids = _chrome_pids_on_cdp_port()
        if not target_pids:
            return False

        renamed = False
        proc_t = ctypes.WINFUNCTYPE(
            ctypes.c_bool, wintypes.HWND, wintypes.LPARAM
        )

        def _cb(hwnd, _lparam):
            nonlocal renamed
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value not in target_pids:
                return True
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            if cls.value != "Chrome_WidgetWin_1":
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            user32.SetWindowTextW(hwnd, WINDOW_TITLE)
            renamed = True
            return True

        user32.EnumWindows(proc_t(_cb), 0)
        return renamed
    except Exception:
        return False


class BrowserSession:
    """上海移动专用浏览器会话：自动唤起、只接管、不关闭。"""

    def __init__(self, cdp_url: str = CDP_URL) -> None:
        self._cdp_url = cdp_url
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._lock = asyncio.Lock()
        #: 由本服务启动的 Chrome 进程句柄。不主动终止它——
        #: 人工登录态要保留，下次任务直接复用。
        self._chrome_process: subprocess.Popen | None = None
        #: 当前正在做什么（空闲 / 等第一段登录 / 等第二段登录 / 查页面上）。
        #: 用户在浏览器前操作时需要知道系统在等哪一步，
        #: 否则只能对着一个开着的窗口猜。
        self._stage: str = "空闲"
        #: 当前有任务在跑吗。任务结束后必须复位，
        #: 否则前端会一直显示上一次的阶段提示。
        self._busy: bool = False

    async def connect(self) -> BrowserContext:
        """连接调试浏览器；连不上就自动把 Chrome 唤起来。

        流程：
          1. 已有可用连接 → 直接复用
          2. CDP 端口已有别的浏览器 → 直接接管
          3. 都没有 → 启动一个带调试端口的 Chrome，等它就绪后接管
        """
        if cdp_host_port(self._cdp_url)[1] == cdp_host_port(settings.browser_cdp_url)[1]:
            raise ValueError("上海移动与广东移动必须使用不同的 Chrome 调试端口。")
        if Path(CDP_PROFILE_DIR).resolve() in {
            Path(settings.browser_user_data_dir).expanduser().resolve(),
            settings.beijing_mobile_browser_user_data_dir.expanduser().resolve(),
        }:
            raise ValueError("上海移动必须使用独立的 Chrome 用户资料目录。")
        async with self._lock:
            if (
                self._browser is not None
                and self._browser.is_connected()
                and self._context is not None
            ):
                # 复用已有连接时也要把窗口摆到主屏——
                # 用户可能自己把窗口拖到副屏或最小化了，
                # 下次任务继续用这个浏览器，不能让人找不到窗口。
                logger.info("复用已有浏览器连接，把窗口摆到主屏")
                await ensure_window_visible(self._context)
                return self._context

            if self._playwright is None:
                self._playwright = await async_playwright().start()

            if await self._connect_cdp():
                logger.info("已接管 CDP 上的浏览器：%s", self._cdp_url)
                return self._context

            logger.info("CDP 上没有浏览器，开始唤起 Chrome：%s", self._cdp_url)
            await self._launch_chrome()
            logger.info("Chrome 已唤起并接管")
            return self._context

    async def _connect_cdp(self) -> bool:
        """尝试连接已存在的 CDP 端点。"""
        try:
            self._browser = await self._playwright.chromium.connect_over_cdp(
                self._cdp_url, timeout=5_000
            )
        except PlaywrightError:
            self._browser = None
            return False

        contexts = self._browser.contexts
        if not contexts:
            self._browser = None
            raise RuntimeError("已连接浏览器，但没有可用的浏览器上下文。")
        self._context = contexts[0]
        # Chrome 会记住上次窗口在第几块屏、有没有最小化，
        # 结果可能是「浏览器开着但用户看不到」。
        # 摆到主屏、取消最小化、显示出来。
        await ensure_window_visible(self._context)
        return True

    async def _launch_chrome(self) -> None:
        """启动一个带调试端口的 Chrome 并接管它。

        两个坑都要处理：

        1. profile 目录损坏时 Chrome 会秒退（CDP 刚握手就退出），
           遇到这种情况换一个目录重试——换的是独立 profile，
           不会影响原有目录里的登录态。
        2. 进程要脱离父进程。服务重启 / CLI 退出时如果把 Chrome 一起带走，
           用户刚做完的人工登录就白费了，所以用 DETACHED_PROCESS 切断关系。
        """
        chrome_path = find_chrome()
        host, port = cdp_host_port(self._cdp_url)
        base_profile = Path(CDP_PROFILE_DIR)
        # 强制把窗口放在主屏上——否则多显示器机器上 Chrome 会恢复上次的位置，
        # 可能整个落在可视区外，用户看不到窗口还以为服务没唤起浏览器。
        pos_x, pos_y = primary_screen_position()

        last_error = ""
        for attempt in range(PROFILE_RETRY_LIMIT):
            profile_dir = base_profile if attempt == 0 else (
                base_profile.parent / f"{base_profile.name}_alt{attempt}"
            )
            profile_dir.mkdir(parents=True, exist_ok=True)

            process = subprocess.Popen(
                [
                    chrome_path,
                    f"--remote-debugging-address={host}",
                    f"--remote-debugging-port={port}",
                    f"--user-data-dir={profile_dir}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    # 不做会话恢复：上次异常退出后 Chrome 会弹
                    # 「要恢复页面吗？」气泡，挡住页面左上角（登录按钮就在那儿）。
                    "--hide-crash-restore-bubble",
                    # 窗口落在主屏；不最大化——最大化时 Chrome 仍可能选到副屏。
                    f"--window-position={pos_x},{pos_y}",
                    "--window-size=1400,900",
                    "about:blank",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_chrome_creation_flags(),
            )

            deadline = asyncio.get_event_loop().time() + CHROME_START_TIMEOUT
            while asyncio.get_event_loop().time() < deadline:
                if process.poll() is not None:
                    # 秒退最常见的原因是 profile 损坏，其次是端口被占用。
                    # 端口占用换 profile 也没用，得单独提示。
                    last_error = (
                        f"Chrome 启动后立即退出（退出码 {process.returncode}）。"
                        f"profile 目录：{profile_dir}"
                    )
                    logger.warning("Chrome 秒退：%s", last_error)
                    if _port_in_use(host, port):
                        raise RuntimeError(
                            f"端口 {port} 已被其他程序占用，Chrome 无法用该调试端口启动。"
                            "请关掉占用该端口的程序，或用环境变量 SH_MOBILE_CDP_URL "
                            "换一个端口。"
                        )
                    break
                if await self._connect_cdp():
                    self._chrome_process = process
                    logger.info("Chrome 就绪，profile=%s", profile_dir)
                    # Chrome 启动后会从 profile 恢复上次的窗口状态
                    # （实测会把刚摆好的窗口又改回最小化），
                    # 所以就绪后再摆一次，确保用户真的看得见。
                    await ensure_window_visible(self._context)
                    return
                await asyncio.sleep(0.5)
            else:
                last_error = f"Chrome 启动后 {CHROME_START_TIMEOUT} 秒内 CDP 未就绪。"
                logger.warning(last_error)

            # 到这一步说明这次尝试失败了：把进程收掉再换目录重试。
            if process.poll() is None:
                process.terminate()
                try:
                    await asyncio.to_thread(process.wait, 5)
                except subprocess.TimeoutExpired:
                    process.kill()

        raise RuntimeError(
            f"无法唤起调试浏览器 {self._cdp_url}：{last_error}"
            f"已尝试 {PROFILE_RETRY_LIMIT} 个 profile 目录。"
            "请确认已安装 Chrome，或手动启动：python tools/launch_chrome_host.py"
        )

    async def detach(self) -> None:
        """断开 CDP 连接，不关闭浏览器。

        CDP 模式下 Browser.close() 只断连接、不终止浏览器进程（实测确认），
        但为免万一，这里直接不用 close()——CDP 连接本来就没有「关闭浏览器」
        的语义，主动断开即可。浏览器进程留着，人工登录态不丢。
        """
        self._browser = None
        self._context = None

    async def stop(self) -> None:
        """彻底释放 Playwright（服务退出时调用）。

        浏览器进程刻意留着不杀——人工登录态要保留。
        """
        await self.detach()
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    def status(self) -> dict:
        connected = bool(
            self._browser and self._browser.is_connected() and self._context
        )
        # 只有当前真有任务在跑时，阶段提示才有意义。
        # 上一次任务结束后 stage 若不复位，前端会一直显示旧提示
        # （比如「请完成登录」），让人误以为这次已经唤起浏览器了。
        stage = self._stage if self._busy else "空闲"
        return {
            "browser_connected": connected,
            "cdp_url": self._cdp_url,
            # 由本服务唤起的浏览器：提示用户可以直接用，不必手动启动。
            "chrome_started_by_service": bool(
                self._chrome_process and self._chrome_process.poll() is None
            ),
            # 当前有任务在跑吗（前端据此决定要不要显示阶段提示）。
            "busy": self._busy,
            # 当前正在等什么——用户在浏览器前操作时需要这个提示。
            "stage": stage,
            # 这一步具体要人做什么。人工登录要填账号、图片验证码、短信验证码，
            # 只说「请完成登录」用户往往不知道要填哪几项。
            "hint": stage_hint(stage),
        }

    def set_stage(self, stage: str) -> None:
        """记录当前阶段，供 status 接口对外报出。"""
        self._stage = stage or "空闲"
        self._busy = True

    def mark_idle(self) -> None:
        """任务结束（或异常退出）后复位阶段。

        不复位的话，前端会一直显示上一次的提示——
        用户看到「请完成登录」但浏览器根本没唤起，就是这么来的。
        """
        self._stage = "空闲"
        self._busy = False


browser_session = BrowserSession()


async def find_business_page(context: BrowserContext) -> Page | None:
    """查找已打开的上海移动业务页。"""
    for p in context.pages:
        if "agentIndustrySMSPort" in (p.url or ""):
            return p
    return None


async def ensure_login_page_open(context) -> bool:
    """确保第一段登录页（政企网厅）已经打开。

    唤醒浏览器时用户看到的是 about:blank 空白页，
    不知道要做什么。把登录页摆出来，用户一眼就知道该点哪里。

    已经打开过登录页就不重复打开——重复打开会丢掉用户已输入的验证码。
    """
    for p in context.pages:
        if "/powerNew/service/index.html" in (p.url or ""):
            return True
    try:
        page = await context.new_page()
        await page.goto(
            STEP1_PORTAL_URL, wait_until="domcontentloaded", timeout=60_000
        )
        return True
    except Exception:
        logger.warning("打不开第一段登录页", exc_info=True)
        return False
