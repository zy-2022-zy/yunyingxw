"""起运营商报备助手服务，进程脱离当前命令行会话。

为什么需要这个
==============
直接 `python run.py` 起服务，进程树挂在启动它的那个命令行会话上。
会话一结束（AI 的工具调用收尾、终端窗口关闭），Windows 会把整棵进程树回收，
服务就没了 —— 用户打开页面直接连不上，表现为「我项目怎么没起来」。

DETACHED_PROCESS 切断父子生命周期关系，服务交给系统托管，
谁的命令行退出都带不走它。日志落到 service.log，窗口关掉也不丢。

用法：
    python start_service_detached.py            # 起服务
    python start_service_detached.py --stop     # 停服务
    python start_service_detached.py --status   # 看状态
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "yunyingxw" / "logs"
LOG_FILE = LOG_DIR / "service.log"
PID_FILE = LOG_DIR / "service.pid"
HOST = "127.0.0.1"
PORT = 8000


def find_python() -> str:
    """优先用当前解释器（它一定装了依赖），但要排除 managed 3.13（无 playwright）。"""
    current = sys.executable
    try:
        probe = subprocess.run(
            [current, "-c", "import fastapi, uvicorn, playwright, xlrd"],
            capture_output=True, timeout=60,
        )
        if probe.returncode == 0:
            return current
    except Exception:
        pass

    candidates = [
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Programs/Python/Python312/python.exe",
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Programs/Python/Python311/python.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return current


def is_up(timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://{HOST}:{PORT}/", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def read_pid() -> int | None:
    try:
        return int(PID_FILE.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def pid_alive(pid: int) -> bool:
    try:
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True, text=True, timeout=15,
        )
        return str(pid) in (out.stdout or "")
    except Exception:
        return False


def start() -> int:
    if is_up():
        print(f"[已在运行] http://{HOST}:{PORT}/ 正常响应，无需重复启动。")
        return 0

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    python = find_python()
    print(f"解释器  : {python}")
    print(f"工作目录: {ROOT}")
    print(f"日志    : {LOG_FILE}")

    log = open(LOG_FILE, "a", encoding="utf-8", errors="replace")
    log.write(f"\n===== 服务启动 {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
    log.flush()

    # 不能用 DETACHED_PROCESS：那个标志会让进程**没有控制台**，
    # 而 Playwright 的驱动进程（node.exe）启动时会因缺少控制台而直接断开，
    # 表现为浏览器接口报 500，日志里是
    # `Exception: Connection closed while reading from the driver`。
    #
    # CREATE_NEW_PROCESS_GROUP 已经足够脱离：进程不再受启动它的命令行会话
    # 的 Ctrl+C / 关闭影响，父进程退出也不会带走它（Windows 不做进程组回收）。
    # CREATE_NO_WINDOW 给它一个自己的隐藏控制台，Playwright 驱动能正常起。
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)

    process = subprocess.Popen(
        [python, "run.py"],
        cwd=str(ROOT),
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=flags,
    )
    PID_FILE.write_text(str(process.pid), encoding="utf-8")
    print(f"进程 PID: {process.pid}（已脱离命令行会话）")

    for i in range(60):
        time.sleep(1)
        if process.poll() is not None:
            print(f"\n[失败] 服务启动后立刻退出（退出码 {process.returncode}）")
            print(f"        看日志尾部：{LOG_FILE}")
            print("        " + "\n        ".join(tail(LOG_FILE, 15)))
            return 1
        if is_up():
            print(f"\n[已启动] http://{HOST}:{PORT}/  等待 {i + 1} 秒")
            print(f"         广西电信页面：http://{HOST}:{PORT}/#guangxi-telecom")
            return 0

    print(f"\n[失败] 60 秒内服务没起来。日志尾部：")
    print("        " + "\n        ".join(tail(LOG_FILE, 20)))
    return 1


def tail(path: Path, lines: int) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    except Exception:
        return ["(读不到日志)"]


def stop() -> int:
    pid = read_pid()
    if pid is None:
        print("[提示] 没有 PID 记录，服务可能不是用本脚本起的。")
    elif pid_alive(pid):
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, timeout=30)
        print(f"[已停止] PID {pid}")
    else:
        print(f"[提示] PID {pid} 已不在运行。")

    for _ in range(10):
        if not is_up(timeout=1.5):
            print("[确认] 8000 端口已无响应。")
            return 0
        time.sleep(1)
    print("[警告] 8000 端口仍在响应，可能有别的实例在跑。")
    return 1


def status() -> int:
    up = is_up()
    pid = read_pid()
    print(f"服务端口 {PORT}: {'正常响应' if up else '无响应'}")
    print(f"记录的 PID: {pid if pid else '(无)'}  "
          f"{'存活' if pid and pid_alive(pid) else '不在'}")
    if up:
        print(f"页面: http://{HOST}:{PORT}/")
        print(f"广西电信: http://{HOST}:{PORT}/#guangxi-telecom")
    return 0 if up else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="起/停运营商报备助手服务（脱离会话）")
    parser.add_argument("--stop", action="store_true", help="停服务")
    parser.add_argument("--status", action="store_true", help="看状态")
    args = parser.parse_args()

    if args.stop:
        return stop()
    if args.status:
        return status()
    return start()


if __name__ == "__main__":
    sys.exit(main())
