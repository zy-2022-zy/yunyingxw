"""服务守护：盯着 8000 端口，没了就自动重起。

为什么需要
==========
实测这台机器上，服务进程会**没有任何日志、没有任何崩溃记录地消失**：
日志里只有「启动」没有「关闭」，系统应用日志也没有崩溃事件。
进程既不是自己退出（那会写 shutdown 日志），也不是崩溃（有崩溃事件），
只能是被外部强制杀掉。

根因排查没定论（无管理员权限，看不到安全日志的进程终止审计）。
但不管是谁杀的，用户要的是「服务别动不动就没」。

没有管理员权限装不了 Windows 服务，所以用守护进程：
一个独立进程每隔几秒探一次 8000，没响应就把服务重起来。
守护进程自己也用脱离会话的方式起，不受命令行会话影响。

用法：
    python service_guard.py              # 起守护（含服务本身）
    python service_guard.py --stop       # 停守护和服务
    python service_guard.py --status     # 看状态
    python service_guard.py --once       # 只探一次，不守护（给计划任务用）
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "yunyingxw" / "logs"
LOG_FILE = LOG_DIR / "guard.log"
PID_FILE = LOG_DIR / "guard.pid"

HOST = "127.0.0.1"
PORT = 8000

#: 探测间隔（秒）。
POLL_SECONDS = 10
#: 连续几次探测失败才重启，避免瞬时抖动导致无谓重启。
FAIL_THRESHOLD = 2
#: 两次重启之间的最小间隔（秒），防止反复重启刷爆日志。
RESTART_COOLDOWN = 20


def log(message: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(line + "\n")
    except Exception:
        pass


def is_up(timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://{HOST}:{PORT}/", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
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


def start_service() -> int:
    """起服务。

    为什么不能在这里调 start_service_detached.py
    -------------------------------------------
    守护进程本身已经是 CREATE_NEW_PROCESS_GROUP + CREATE_NO_WINDOW 起的，
    在它里面再嵌套一层同样的标志去起服务，实测稳定拿到**退出码 5（拒绝访问）**，
    服务永远起不来 —— 守护等于形同虚设。

    所以这里直接起 uvicorn，标志只加 CREATE_NEW_PROCESS_GROUP（不再叠
    CREATE_NO_WINDOW），避免嵌套冲突。日志照样落 service.log。
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    service_log = LOG_DIR / "service.log"

    try:
        with open(service_log, "a", encoding="utf-8", errors="replace") as log:
            log.write(f"\n===== 守护拉起服务 {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
            log.flush()
            # 只加进程组标志：脱离 Ctrl+C / 父命令行会话。
            # 不加 CREATE_NO_WINDOW —— 与守护自身叠加会失败（退出码 5）。
            flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            process = subprocess.Popen(
                [sys.executable, "run.py"],
                cwd=str(ROOT),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                creationflags=flags,
            )
    except Exception as exc:
        log(f"起服务时抛异常：{type(exc).__name__}: {exc}")
        return 1

    # 等它真正起来
    for _ in range(40):
        time.sleep(1)
        if is_up():
            log(f"服务已启动，PID {process.pid}")
            return 0
        if process.poll() is not None:
            log(f"服务进程提前退出（退出码 {process.returncode}）")
            return 1

    log("服务 40 秒内没起来")
    return 1


def guard() -> int:
    """守护主循环。"""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")
    log(f"守护启动，PID {os.getpid()}，每 {POLL_SECONDS} 秒探一次 {PORT}")

    if not is_up():
        log("服务不在运行，先起一次")
        start_service()

    fails = 0
    last_restart = 0.0
    while True:
        time.sleep(POLL_SECONDS)
        if is_up():
            if fails:
                log("服务已恢复响应")
            fails = 0
            continue

        fails += 1
        log(f"探测失败（{fails}/{FAIL_THRESHOLD}）")
        if fails < FAIL_THRESHOLD:
            continue

        now = time.time()
        if now - last_restart < RESTART_COOLDOWN:
            log(f"距上次重启不足 {RESTART_COOLDOWN} 秒，先不重试")
            fails = 0
            continue

        log("服务无响应，重启")
        start_service()
        last_restart = now
        fails = 0


def stop() -> int:
    guard_pid = read_pid(PID_FILE)
    if guard_pid and pid_alive(guard_pid):
        subprocess.run(["taskkill", "/PID", str(guard_pid), "/T", "/F"],
                       capture_output=True, timeout=30)
        print(f"[已停止] 守护 PID {guard_pid}")
    else:
        print("[提示] 守护进程没在运行。")

    result = subprocess.run(
        [sys.executable, str(ROOT / "start_service_detached.py"), "--stop"],
        cwd=str(ROOT), capture_output=True, text=True, timeout=120,
    )
    print(result.stdout.strip() or "[提示] 服务停止无输出")
    return 0


def status() -> int:
    guard_pid = read_pid(PID_FILE)
    up = is_up()
    print(f"服务 {PORT}    : {'正常响应' if up else '无响应'}")
    print(f"守护进程      : "
          f"{'PID ' + str(guard_pid) + ' 存活' if guard_pid and pid_alive(guard_pid) else '未运行'}")
    print(f"守护日志      : {LOG_FILE}")
    if up:
        print(f"页面          : http://{HOST}:{PORT}/")
        print(f"广西电信      : http://{HOST}:{PORT}/#guangxi-telecom")
    return 0 if up else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="服务守护：服务没了自动重起")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--once", action="store_true",
                        help="只探一次，没起就起（不进入守护循环）")
    args = parser.parse_args()

    if args.stop:
        return stop()
    if args.status:
        return status()
    if args.once:
        if is_up():
            print("[正常] 服务在运行。")
            return 0
        print("[启动] 服务没在运行，重起一次…")
        return start_service()
    return guard()


if __name__ == "__main__":
    sys.exit(main())
