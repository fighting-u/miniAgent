"""在项目的 Python 环境中执行 python watch_miniagent.py，监控更新并重启常驻服务。"""

import logging
import os
import signal
import subprocess
import sys
from pathlib import Path


# Git 操作和 miniAgent 都以脚本所在的仓库根目录为工作目录。
PROJECT_DIR: Path = Path(__file__).resolve().parent
# 两次远程检查之间的间隔，单位为秒。
CHECK_INTERVAL: int = 60
# 记录仓库更新和服务进程的生命周期。
logger: logging.Logger = logging.getLogger("miniagent.watcher")


def git(*args: str) -> str:
    """在项目目录执行 Git 命令，返回标准输出，失败时保留 Git 的错误信息。"""
    result = subprocess.run(
        ["git", *args], cwd=PROJECT_DIR, capture_output=True, text=True,
        errors="replace", check=True, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    return result.stdout.strip()


def pull_update() -> bool:
    """检查当前分支的上游，仅在成功快进到新提交时返回 True。"""
    try:
        git("fetch")
        ahead, behind = map(int, git("rev-list", "--left-right", "--count", "HEAD...@{upstream}").split())
        if not behind:
            return False
        if ahead:
            logger.warning("跳过更新：本地与上游已分叉，本地独有 %d 个提交，上游独有 %d 个提交。", ahead, behind)
            return False

        previous = git("rev-parse", "HEAD")
        git("pull", "--ff-only")
        current = git("rev-parse", "HEAD")
        if current == previous:
            return False
        logger.info("已更新：%s -> %s", previous[:12], current[:12])
        return True
    except subprocess.CalledProcessError as exc:
        logger.warning("Git 操作失败，将在下轮重试：%s", exc.stderr.strip() or exc)
        return False


def start_agent() -> subprocess.Popen:
    """使用当前 Python 解释器启动 miniAgent，返回受监控的进程。"""
    process = subprocess.Popen([sys.executable, "-m", "src"], cwd=PROJECT_DIR)
    logger.info("miniAgent 已启动，PID=%d", process.pid)
    return process


def stop_agent(process: subprocess.Popen) -> None:
    """停止脚本启动的服务，等待旧进程退出后再释放其资源。"""
    if process.poll() is None:
        logger.info("正在停止 miniAgent，PID=%d", process.pid)
        if os.name == "nt":
            process.terminate()
        else:
            process.send_signal(signal.SIGINT)
        process.wait()


def main() -> int:
    """启动服务并定期检查上游。服务自行退出时，监控脚本也随之退出。"""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    process = start_agent()
    try:
        while process.poll() is None:
            if pull_update():
                stop_agent(process)
                process = start_agent()
            try:
                process.wait(timeout=CHECK_INTERVAL)
            except subprocess.TimeoutExpired:
                continue  # 服务仍在运行，到达下一次检查时间。
        logger.info("miniAgent 已退出，退出码=%d", process.returncode)
        return process.returncode
    except KeyboardInterrupt:
        logger.info("收到 Ctrl+C，结束监控。")
        return 0
    finally:
        stop_agent(process)


if __name__ == "__main__":
    sys.exit(main())
