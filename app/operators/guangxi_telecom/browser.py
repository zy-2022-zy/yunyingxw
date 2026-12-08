"""广西电信：浏览器会话。

与上海移动（operator_b）同样的设计取向
----------------------------------------
站点登录要短信验证码，程序做不了，所以走「人工登录 + 程序接管」。
但**用户不该手动去起浏览器**——点一次就该一路跑完，因此：

  · 连不上 CDP 时**由服务自动把 Chrome 唤起来**（profile 损坏则换目录重试）
  · 任务结束后**绝不关闭浏览器**——关掉登录态就没了
  · Chrome 用 DETACHED_PROCESS 启动，**切断与父进程的生命周期关系**：
    服务重启、CLI 退出都不会把浏览器一起带走

为什么以前每次都要重新交代「开一个常驻浏览器」
----------------------------------------------
早先这个模块只做「接管」、连不上就报错让用户自己开，而每次开出来的
Chrome 又挂在启动它的那个命令行会话上——会话一收，整棵进程树被回收，
于是「刚开好的浏览器转头又没了」。

真正的解法不是找一个「更稳的启动命令」，而是让 **Chrome 的父进程不是
任何命令行会话**。DETACHED_PROCESS + CREATE_NEW_PROCESS_GROUP 就是干这个的：
进程直接挂到系统上，谁的命令行退出都带不走它。

窗口为什么还要专门摆位
----------------------
Chrome 会记住上次窗口在第几块屏、有没有最小化。实测踩过：窗口被恢复到
副屏或最小化，浏览器明明开着，用户屏幕上却什么都看不到，
只能对着空桌面等登录。所以启动后强制摆到主屏并取消最小化。

端口和 profile 必须和其他运营商分开
------------------------------------
上海移动用 9223 / ChromeSHMobile，这里用 9224 / ChromeGXTelecom。
端口撞了 → 两家抢同一个 Chrome，互相把对方页面导航走；
profile 撞了 → 登录态串号。
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import subprocess
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import (
    Browser,
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Playwright,
    async_playwright,
)

from app.core.browser import browser_manager
from app.operators.guangxi_telecom import config as cfg

logger = logging.getLogger("gx_telecom.browser")

#: Chrome 启动后等待 CDP 就绪的最长秒数。
CHROME_START_TIMEOUT = 30

#: profile 损坏导致 Chrome 秒退时，换目录重试的次数上限。
#: 每换一个目录就换一个独立 profile，不污染原有登录态。
PROFILE_RETRY_LIMIT = 3

#: Win32 窗口层级常量。
HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOMOVE = 0x0001
SWP_NOSIZE = 0x0002
SWP_SHOWWINDOW = 0x0040

#: 调试浏览器的窗口标题。
#: 用醒目标识——用户屏幕上常开着好几个浏览器（Edge、企微等），
#: 标题叫「公信云短信上云平台」根本认不出是哪个。
WINDOW_TITLE = "广西电信报备 · 请在此完成登录"


# ── Chrome 查找与 CDP 探测 ──────────────────────────────────────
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
        import json

        with urllib.request.urlopen(f"{cdp_url}/json/version", timeout=timeout) as resp:
            return json.load(resp)
    except Exception:
        return None


def _port_in_use(host: str, port: int) -> bool:
    """端口是否已被占用。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        return sock.connect_ex((host, port)) == 0


def _chrome_creation_flags() -> int:
    """启动 Chrome 的进程标志 —— **这是「常驻」的关键**。

    CREATE_NEW_PROCESS_GROUP：让 Chrome 不被 Ctrl+C 之类的信号打断。
    DETACHED_PROCESS：切断与父进程的生命周期关系——服务重启、CLI 退出、
    甚至启动它的那个命令行会话被关闭时，Chrome 都不会被一起回收，
    用户刚做完的人工登录也就不会白费。
    """
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
    return flags


# ── 窗口摆位 ────────────────────────────────────────────────────
def primary_screen_position() -> tuple[int, int]:
    """主显示器的左上角坐标。

    多显示器机器上 Chrome 会把窗口恢复到**上次关闭时所在的那块屏**。
    实测踩过：窗口被恢复到副屏（x=1912），而主屏是 (0,0,1920,1080)，
    窗口整个落在主屏可视区之外——浏览器明明开着，用户却完全看不到。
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
        return (0, 0)


def _chrome_pids_on_cdp_port() -> set[int]:
    """找出挂在本 CDP 调试端口上的 Chrome 进程 PID。

    只认这个端口，避免把用户自己开的浏览器也一并拉起来。
    """
    try:
        import psutil
    except ImportError:
        return set()

    try:
        _host, port = cdp_host_port(cfg.CDP_URL)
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


def _force_to_front(hwnd, keep_topmost: bool = False) -> bool:
    """强行把窗口提到前台，绕开 Windows 的前台锁定。

    光靠 SetForegroundWindow 不行——前台锁定会拒绝非前台进程抢焦点。
    正规做法是 AttachThreadInput：把自己的线程临时挂到前台线程的
    输入队列上，再置前就合法了。
    """
    try:
        import ctypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        current_thread = kernel32.GetCurrentThreadId()
        foreground = user32.GetForegroundWindow()
        fg_thread = (
            user32.GetWindowThreadProcessId(foreground, None) if foreground else None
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


def restore_chrome_window(keep_topmost: bool = False) -> bool:
    """把最小化 / 被盖住的 Chrome 窗口恢复出来并提到最前。

    「浏览器开着但用户看不到」实测有两种形态：
    1. **最小化**：坐标 (-32000,-32000)，尺寸被压成 160x28。
    2. **被盖住**：窗口正常显示，但 z 序压在别的程序下面——
       IsWindowVisible 是 True，看起来一切正常，用户屏幕上却什么都看不到。
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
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

        proc_t = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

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
            # Chrome 顶层窗口类名固定是 Chrome_WidgetWin_1；弹窗/气泡不摆位。
            if cls.value != "Chrome_WidgetWin_1":
                return True
            # 无标题的是 Chrome 内部小控件窗口，摆位只会留下杂点。
            if user32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.MoveWindow(hwnd, pos_x, pos_y, 1400, 900, True)
            user32.SetWindowTextW(hwnd, WINDOW_TITLE)
            _force_to_front(hwnd, keep_topmost=keep_topmost)
            restored = True
            return True

        user32.EnumWindows(proc_t(_cb), 0)
        return restored
    except Exception:
        return False


def unpin_chrome_window() -> bool:
    """撤掉调试窗口的置顶状态，免得它一直压着用户的其它程序。"""
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        target_pids = _chrome_pids_on_cdp_port()
        if not target_pids:
            return False

        unpinned = False
        proc_t = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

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


def dismiss_chrome_restore_bubble() -> bool:
    """关掉 Chrome 的「要恢复页面吗？」气泡。

    上次异常退出后 Chrome 会弹这个恢复气泡，它是原生 UI、Playwright 操作不到，
    但会**挡住页面左上角**——人工登录要点的按钮可能正好被盖住。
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

        proc_t = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows(proc_t(_cb), 0)
        closed = False
        for hwnd in targets:
            if user32.PostMessageW(hwnd, 0x0010, 0, 0):  # WM_CLOSE
                closed = True
        return closed
    except Exception:
        return False


async def bring_window_to_front(context) -> bool:
    """用 CDP 把浏览器窗口挪到主屏并从最小化恢复。

    命令行参数（--window-position/--window-size）只解决位置，解决不了
    「最小化」——Chrome 仍会用 profile 里保存下来的状态。所以连上之后
    再用 CDP 摆一次。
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


async def bring_page_to_front(context) -> bool:
    """标签页置前（Playwright 官方手段）。"""
    try:
        pages = context.pages
        if not pages:
            return False
        await pages[0].bring_to_front()
        return True
    except Exception:
        return False


async def ensure_window_visible(context) -> bool:
    """保证浏览器窗口真的在用户屏幕上看得见。

    做四件事：
      · CDP 摆位（位置 + 取消最小化），摆两次，中间等 Chrome 恢复完
      · Win32 兜底（取消最小化 + 摆到主屏 + 提到最前）
      · Page.bring_to_front() —— Playwright 官方置前手段
      · 关掉「要恢复页面吗？」气泡
    """
    ok = await bring_window_to_front(context)
    # 等 Chrome 把 profile 里的窗口状态恢复完，再摆一次。
    await asyncio.sleep(1.5)
    ok = await bring_window_to_front(context) or ok
    ok = restore_chrome_window() or ok
    ok = await bring_page_to_front(context) or ok
    dismiss_chrome_restore_bubble()
    return ok


# ── 会话 ────────────────────────────────────────────────────────
class LoginTimeout(RuntimeError):
    """等人工登录等超时了。"""


class Session:
    """一条指向 9224 的 CDP 连接。全局用下面那个 `session` 单例。"""

    def __init__(self) -> None:
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._lock = asyncio.Lock()
        #: 由本服务启动的 Chrome 进程句柄。**不主动终止它**——
        #: 人工登录态要保留，下次任务直接复用。
        self._chrome_process: subprocess.Popen | None = None

    async def connect(self) -> BrowserContext:
        """连接调试浏览器；连不上就自动把 Chrome 唤起来。

        流程：
          1. 已有可用连接 → 直接复用（顺便把窗口摆到主屏）
          2. CDP 端口已有浏览器 → 直接接管
          3. 都没有 → 启动一个带调试端口的 Chrome，等它就绪后接管
        """
        async with self._lock:
            if (
                self._browser is not None
                and self._browser.is_connected()
                and self._context is not None
            ):
                logger.info("复用已有浏览器连接，把窗口摆到主屏")
                await ensure_window_visible(self._context)
                return self._context

            if self._pw is None:
                # 优先复用服务启动时 browser_manager 已经初始化好的 Playwright 实例。
                #
                # 为什么必须复用：实测在服务进程里**再起一个** async_playwright()
                # 会稳定失败，报 `Connection closed while reading from the driver`，
                # 而独立进程里完全正常 —— 因为 main.py 的 browser_manager.start()
                # 在启动时已经初始化过一个驱动，占住了通道。
                # 直接复用它既省一次进程创建，也绕开这个冲突。
                shared = getattr(browser_manager, "_playwright", None)
                if shared is not None:
                    self._pw = shared
                    logger.info("复用 browser_manager 的 Playwright 实例")
                else:
                    try:
                        self._pw = await async_playwright().start()
                    except Exception as exc:
                        # 驱动起不来时，Playwright 可能已经拉起了 node.exe 但管道断了。
                        # 必须把残留清干净，否则这个全局单例会一直持有半死状态，
                        # 后面每次请求都复用它、每次都失败。
                        self._pw = None
                        logger.error("Playwright 驱动启动失败：%s", exc)
                        raise RuntimeError(
                            f"Playwright 驱动启动失败：{type(exc).__name__}: {exc}"
                        ) from exc

            if await self._connect_cdp():
                logger.info("已接管 CDP 上的浏览器：%s", cfg.CDP_URL)
                return self._context

            logger.info("CDP 上没有浏览器，开始唤起 Chrome：%s", cfg.CDP_URL)
            await self._launch_chrome()
            logger.info("Chrome 已唤起并接管")
            return self._context

    async def _connect_cdp(self) -> bool:
        """尝试连接已存在的 CDP 端点。"""
        try:
            self._browser = await self._pw.chromium.connect_over_cdp(
                cfg.CDP_URL, timeout=5_000
            )
        except PlaywrightError:
            self._browser = None
            return False

        contexts = self._browser.contexts
        if not contexts:
            self._browser = None
            raise RuntimeError("已连接浏览器，但没有可用的浏览器上下文。")
        self._context = contexts[0]
        await ensure_window_visible(self._context)
        return True

    async def _launch_chrome(self) -> None:
        """启动一个带调试端口的 Chrome 并接管它。

        两个坑都要处理：
        1. profile 目录损坏时 Chrome 会秒退（CDP 刚握手就退出），
           遇到这种情况换一个目录重试——换的是独立 profile，不影响原有登录态。
        2. 进程必须脱离父进程（见 :func:`_chrome_creation_flags`），
           否则服务重启 / CLI 退出就会把浏览器带走。
        """
        chrome_path = find_chrome()
        host, port = cdp_host_port(cfg.CDP_URL)
        base_profile = Path(cfg.CDP_PROFILE_DIR)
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
                    # 「要恢复页面吗？」气泡，挡住页面左上角。
                    "--hide-crash-restore-bubble",
                    # 窗口落在主屏；不最大化——最大化时 Chrome 仍可能选副屏。
                    f"--window-position={pos_x},{pos_y}",
                    "--window-size=1400,900",
                    # 防止后台降级：没人操作时 Chrome 不会自己把进程降级或回收。
                    "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding",
                    "--disable-backgrounding-occluded-windows",
                    cfg.HOME_URL or cfg.LOGIN_URL or "about:blank",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_chrome_creation_flags(),
            )

            deadline = asyncio.get_event_loop().time() + CHROME_START_TIMEOUT
            while asyncio.get_event_loop().time() < deadline:
                if process.poll() is not None:
                    last_error = (
                        f"Chrome 启动后立即退出（退出码 {process.returncode}）。"
                        f"profile 目录：{profile_dir}"
                    )
                    logger.warning("Chrome 秒退：%s", last_error)
                    if _port_in_use(host, port):
                        raise RuntimeError(
                            f"端口 {port} 已被其他程序占用，Chrome 无法用该调试端口启动。"
                            "请关掉占用该端口的程序，或用环境变量 GX_TELECOM_CDP_URL 换一个端口。"
                        )
                    break
                if await self._connect_cdp():
                    self._chrome_process = process
                    logger.info("Chrome 就绪，profile=%s", profile_dir)
                    # Chrome 启动后会从 profile 恢复上次的窗口状态
                    # （实测会把刚摆好的窗口又改回最小化），所以就绪后再摆一次。
                    await ensure_window_visible(self._context)
                    return
                await asyncio.sleep(0.5)
            else:
                last_error = f"Chrome 启动后 {CHROME_START_TIMEOUT} 秒内 CDP 未就绪。"
                logger.warning(last_error)

            # 这次尝试失败了：把进程收掉再换目录重试。
            if process.poll() is None:
                process.terminate()
                try:
                    await asyncio.to_thread(process.wait, 5)
                except subprocess.TimeoutExpired:
                    process.kill()

        raise RuntimeError(
            f"无法唤起调试浏览器 {cfg.CDP_URL}：{last_error}"
            f"已尝试 {PROFILE_RETRY_LIMIT} 个 profile 目录。"
            "请确认已安装 Chrome。"
        )

    async def pages(self) -> list[Page]:
        context = await self.connect()
        return list(context.pages)

    async def detach(self) -> None:
        """断开 CDP 连接，**不关闭浏览器**。

        CDP 模式下 Browser.close() 只断连接、不终止浏览器进程（实测确认），
        但为免万一，这里直接不用 close()——CDP 连接本来就没有「关闭浏览器」
        的语义，主动断开即可。浏览器进程留着，人工登录态不丢。
        """
        self._browser = None
        self._context = None

    async def close(self) -> None:
        """断开连接并释放 Playwright。浏览器进程刻意留着不杀。

        **共享实例不能停**：如果 self._pw 是复用 browser_manager 的那个，
        stop() 会把广东移动/北京移动正在用的驱动一起停掉。
        所以只有自己起的实例才停。
        """
        await self.detach()
        if self._pw is not None:
            shared = getattr(browser_manager, "_playwright", None)
            if self._pw is shared:
                logger.info("Playwright 是共享实例，只断开自己的连接，不 stop()")
            else:
                try:
                    await self._pw.stop()
                except Exception:
                    pass
            self._pw = None

    #: 兼容旧调用名。
    stop = close

    def status(self) -> dict:
        connected = bool(
            self._browser and self._browser.is_connected() and self._context
        )
        return {
            "browser_connected": connected,
            "cdp_url": cfg.CDP_URL,
            "chrome_owned": bool(
                self._chrome_process and self._chrome_process.poll() is None
            ),
            "cdp_ready": probe_cdp(cfg.CDP_URL, timeout=1.0) is not None,
        }


#: 全局单例：整个进程共用一个 CDP 连接。
session = Session()


# ── 页面查找与登录等待 ──────────────────────────────────────────
async def find_business_page(context: BrowserContext) -> Page | None:
    """在已打开的页面里找业务页。

    判定依据是 URL 里的关键词（config.BUSINESS_URL_KEYWORD），
    **不要用页面标题**——标题会随「未读消息数」这类东西变化。

    **广西电信特例**：业务页不在顶层 URL 上，而在 iframe 里 ——
    外层永远停在 `/index`，点菜单只是让 iframe 跳到 `/linghang/minorport`。
    所以顶层和所有 iframe 的 URL 都要查，只看 page.url 会永远找不到。
    """
    keyword = cfg.BUSINESS_URL_KEYWORD
    if not keyword:
        return None
    for page in context.pages:
        if keyword in (page.url or ""):
            return page
        try:
            for frame in page.frames:
                if frame != page.main_frame and keyword in (frame.url or ""):
                    return page
        except Exception:
            # frame 列表拿不到（页面正在跳转）就当没找到，下一轮再试
            continue
    return None


async def find_login_page(context: BrowserContext) -> Page | None:
    """找登录页（还没登录时用）。"""
    if not cfg.LOGIN_URL:
        return None
    origin = cfg.LOGIN_URL.split("/")[2] if "//" in cfg.LOGIN_URL else ""
    for page in context.pages:
        if origin and origin in (page.url or ""):
            return page
    return None


async def wait_login(context: BrowserContext, timeout: int | None = None) -> Page:
    """等人工登录完成，返回业务页。

    每轮都先看「业务页是不是已经开着」——用户可能早就登录好、页面也开着了，
    这时候再傻等 900 秒就是纯浪费（上海移动踩过这个坑，一次请求卡了 906 秒）。
    """
    deadline = asyncio.get_event_loop().time() + (timeout or cfg.LOGIN_WAIT_SECONDS)
    hint = cfg.LOGIN_SUCCESS_TEXT

    while asyncio.get_event_loop().time() < deadline:
        business = await find_business_page(context)
        if business is not None:
            return business

        if hint:
            for page in context.pages:
                try:
                    if await page.locator(f"text={hint}").count():
                        return page
                except PlaywrightError:
                    continue
        await asyncio.sleep(2)

    raise LoginTimeout(
        "等待人工登录超时。请在浏览器里完成登录，并打开业务页面后重试。"
    )
