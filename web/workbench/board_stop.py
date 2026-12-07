"""Run on Linux via SSH stdin, inside the selected job directory."""
import hashlib
import os
from pathlib import Path
import select
import signal
import sys


def stop(digest):
    folder = Path.cwd()
    if hashlib.sha256(Path("job.json").read_bytes()).hexdigest() != digest:
        raise ValueError("板端任务指纹不一致")
    if Path("complete").exists() or Path("stopped").exists():
        return
    if not Path("started").exists():
        raise ValueError("板端尚未确认启动，请稍后重试")
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if (proc / "cwd").resolve(strict=True) != folder:
                continue
            fd = os.pidfd_open(int(proc.name))
        except (OSError, RuntimeError):
            continue
        try:
            args = (proc / "cmdline").read_bytes().split(b"\0")
            if (args[-3:] != [b"worker.py", b"run", b""]
                    or (proc / "cwd").resolve(strict=True) != folder):
                continue
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            wait = select.poll()
            wait.register(fd, select.POLLIN)
            if not wait.poll(5000):
                raise ValueError("尚未确认板端工作进程退出，请重试")
        except (FileNotFoundError, ProcessLookupError):
            pass
        finally:
            os.close(fd)
    if not Path("complete").exists():
        Path("stopped").touch()


if __name__ == "__main__":
    stop(sys.argv[1])
