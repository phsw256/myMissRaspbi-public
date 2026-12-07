"""Own a loopback SSH tunnel to the project's existing Pi model."""
import json
import shlex
import socket
import subprocess
from threading import Lock
from time import monotonic, sleep
from urllib.request import ProxyHandler, build_opener

from archive import PI, read_json

HOST = "phsw@192.168.43.92"
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
       "-o", "StrictHostKeyChecking=yes", "-o", "ServerAliveInterval=5",
       "-o", "ServerAliveCountMax=2"]
WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def healthy(base):
    try:
        with build_opener(ProxyHandler({})).open(base + "/health", timeout=1) as response:
            return json.load(response).get("status") == "ok"
    except (OSError, ValueError, AttributeError):
        return False


class Pi:
    def __init__(self):
        manifest = read_json(PI / "R2-100" / "manifest.json")
        self.model = manifest["model_path"]
        command = shlex.split(manifest["server_process"])[1:]
        self.binary = command[0]
        self.port = int(command[command.index("--port") + 1])
        self.launch = shlex.join(command)
        self.lock = Lock()
        self.process = None
        self.base = None
        self.message = "尚未连接。"
        self.connecting = False
        self.probe_lock = Lock()
        self.last_probe = 0
        self.probe = {}

    def link_status(self):
        with self.probe_lock:
            if monotonic() - self.last_probe > 5 or not self.probe:
                try:
                    result = subprocess.run([*SSH, "-T", HOST,
                        f"curl -s -o /dev/null -w '%{{http_code}}' --max-time 2 http://127.0.0.1:{self.port}/health"],
                        capture_output=True, timeout=8, creationflags=WINDOW)
                    connected = result.returncode != 255
                    model = "就绪" if result.stdout.strip() == b"200" else "未就绪"
                except (OSError, subprocess.TimeoutExpired):
                    connected, model = False, "未知"
                self.probe = {"ssh": "已连接" if connected else "未连接",
                              "model": model if connected else "未知"}
                self.last_probe = monotonic()
            state = self.status()
            return {**state, **self.probe, "tunnel": "可用" if state["ready"] else "未就绪"}

    def status(self):
        if self.connecting:
            return {"ready": False, "message": "正在连接树莓派或等待模型加载…"}
        base = self.base
        if base and self.process and self.process.poll() is None and healthy(base):
            return {"ready": True, "message": "真实树莓派已连接，模型就绪。"}
        return {"ready": False, "message": "树莓派连接已失联，请重新连接。" if base else self.message}

    def connect(self):
        with self.lock:
            state = self.status()
            if state["ready"]:
                return self.base + "/v1/chat/completions"
            self.connecting = True
            try:
                self.ensure_model()
                self.close_tunnel()
                self.open_tunnel()
                deadline = monotonic() + 35
                while monotonic() < deadline and self.process.poll() is None:
                    if healthy(self.base):
                        return self.base + "/v1/chat/completions"
                    sleep(0.5)
                raise ValueError("树莓派模型未就绪或 SSH 转发失败，请检查设备后重试。")
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                self.close_tunnel()
                self.message = str(error)
                raise ValueError(self.message) from error
            finally:
                self.connecting = False

    def ensure_model(self):
        # Recheck under a board-side lock before starting a second process.
        url = f"http://127.0.0.1:{self.port}/health"
        script = f"""
set -eu
exec 9>"$HOME/.workbench-model-start.lock"
flock -w 5 9
code=$(curl -s --max-time 2 -o /dev/null -w '%{{http_code}}' {url}) || true
case "$code" in
  200|503) exit 0 ;;
  000) ;;
  *) echo "模型端口返回 HTTP $code" >&2; exit 1 ;;
esac
if pgrep -f {shlex.quote('^' + self.binary + ' .*--port ' + str(self.port) + '([[:space:]]|$)')} >/dev/null; then
  exit 0
fi
test -x {shlex.quote(self.binary)} || {{ echo "llama-server executable missing" >&2; exit 1; }}
test -r {shlex.quote(self.model)} || {{ echo "GGUF model missing or unreadable" >&2; exit 1; }}
nohup {self.launch} >"$HOME/.workbench-llama-server.log" 2>&1 </dev/null 9>&- &
"""
        try:
            result = subprocess.run([*SSH, "-T", HOST, "sh -s"], input=script.encode("utf-8"),
                                    capture_output=True, timeout=13, creationflags=WINDOW)
        except subprocess.TimeoutExpired as error:
            raise ValueError("SSH 连接树莓派超时。") from error
        if result.returncode:
            detail = result.stderr.decode(errors="replace").strip()
            raise ValueError("树莓派 SSH 或模型启动检查失败。" + (f" {detail}" if detail else ""))

    def open_tunnel(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        self.process = subprocess.Popen(
            [*SSH, "-o", "ExitOnForwardFailure=yes", "-N", "-L",
             f"127.0.0.1:{port}:127.0.0.1:{self.port}", HOST],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=WINDOW,
        )

    def close_tunnel(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process = self.base = None

    def close(self):
        with self.lock:
            self.close_tunnel()
