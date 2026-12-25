"""在桌面端后台线程中内嵌本地 Web 工作台，或复用已在监听的同一端口。"""

from __future__ import annotations

import socket
import threading
import time
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


class EmbeddedWebServer:
    """按需在守护线程中启动 Uvicorn，并在退出时优雅设置 ``should_exit``。

    延迟导入 FastAPI/Uvicorn：即使桌面运行环境没有安装 Web 依赖，模块本身和
    Tkinter 背单词主程序仍可正常导入与离线使用。
    """

    def __init__(
        self,
        app: Any = None,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        *,
        probe_timeout: float = 0.25,
        startup_timeout: float = 10.0,
        join_timeout: float = 3.0,
    ) -> None:
        self.app = app
        self.host = host
        self.port = int(port)
        self._probe_timeout = float(probe_timeout)
        self._startup_timeout = float(startup_timeout)
        self._join_timeout = float(join_timeout)
        self._lock = threading.RLock()
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self._reused = False
        self._state = "stopped"
        self._message = "本地 Web 工作台未启动"
        self._error: str | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def message(self) -> str:
        with self._lock:
            return self._message

    @property
    def error(self) -> str | None:
        with self._lock:
            return self._error

    @property
    def reused(self) -> bool:
        with self._lock:
            return self._reused

    def is_listening(self) -> bool:
        """探测 ``host:port`` 是否已有 TCP 服务监听。"""

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(self._probe_timeout)
                return probe.connect_ex((self.host, self.port)) == 0
        except OSError:
            return False

    def start(self) -> bool:
        """非阻塞启动内嵌服务；已有服务或端口已监听时不会重复启动。"""

        with self._lock:
            thread = self._thread
            if thread is not None and thread.is_alive():
                if self._state in {"error", "unavailable", "stopping"}:
                    return False
                return True
            if self._state == "reused" and self.is_listening():
                return True

            # 先做纯 socket 探测，避免在已有 run_web.py 运行时再次导入/绑定 uvicorn。
            if self.is_listening():
                self._server = None
                self._thread = None
                self._reused = True
                self._error = None
                self._state = "reused"
                self._message = "检测到已有本地 Web 工作台，直接复用"
                return True

            self._reused = False
            target_app = self.app
            try:
                if target_app is None:
                    from web.server import app as target_app
                import uvicorn
            except ImportError as exc:
                self._state = "unavailable"
                self._message = "缺少 fastapi/uvicorn，本地 Web 工作台不可用；桌面弹窗仍可独立运行"
                self._error = str(exc)
                return False
            except Exception as exc:  # 导入模块时的其他环境错误也不能拖垮桌面端。
                self._state = "unavailable"
                self._message = f"本地 Web 工作台依赖初始化失败：{exc}"
                self._error = str(exc)
                return False

            try:
                config = uvicorn.Config(
                    target_app,
                    host=self.host,
                    port=self.port,
                    log_config=None,
                )
                server = uvicorn.Server(config)
                # Uvicorn 默认在 run() 中注册进程信号处理器；非主线程会抛 ValueError。
                server.install_signal_handlers = lambda: None
            except Exception as exc:
                self._state = "error"
                self._message = f"本地 Web 工作台启动失败：{exc}"
                self._error = str(exc)
                return False

            worker = threading.Thread(
                target=self._run_server,
                args=(server,),
                name="embedded-vocabulary-web",
                daemon=True,
            )
            self._server = server
            self._thread = worker
            self._error = None
            self._state = "starting"
            self._message = "本地 Web 工作台正在启动…"
            try:
                worker.start()
            except Exception as exc:
                self._server = None
                self._thread = None
                self._state = "error"
                self._message = f"本地 Web 工作台启动失败：{exc}"
                self._error = str(exc)
                return False
            return True

    def _run_server(self, server: Any) -> None:
        failure: Exception | None = None
        try:
            server.run()
        except Exception as exc:
            failure = exc

        with self._lock:
            if self._server is not server:
                return
            self._server = None
            self._thread = None
            if failure is not None:
                if self.is_listening():
                    # 极小概率的端口抢占：此时已有服务可用，按复用处理。
                    self._reused = True
                    self._state = "reused"
                    self._message = "检测到已有本地 Web 工作台，直接复用"
                    self._error = None
                else:
                    self._reused = False
                    self._state = "error"
                    self._message = f"本地 Web 工作台启动失败：{failure}"
                    self._error = str(failure)
            else:
                self._reused = False
                self._state = "stopped"
                self._message = "本地 Web 工作台已停止"

    def is_ready(self) -> bool:
        """是否已有可访问的本地 Web 工作台（自有线程或外部实例）。"""

        with self._lock:
            if self._state in {"unavailable", "error", "stopped", "stopping"}:
                return False
        if not self.is_listening():
            return False
        with self._lock:
            if self._state == "starting":
                self._state = "running"
                self._message = "本地 Web 工作台已就绪"
            elif self._state == "reused":
                self._message = "已复用正在运行的本地 Web 工作台"
        return True

    def wait_until_ready(self, timeout: float | None = None) -> bool:
        """轮询等待端口可用，超时或失败时返回 False。"""

        wait_seconds = self._startup_timeout if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + wait_seconds
        while True:
            if self.is_ready():
                return True
            with self._lock:
                if self._state in {"unavailable", "error", "stopped", "stopping"}:
                    return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(0.05, remaining))

    def stop(self) -> None:
        """请求 Uvicorn 退出并等待其线程收尾；不会关闭外部复用的服务。"""

        with self._lock:
            server = self._server
            thread = self._thread
            if server is None:
                self._reused = False
                self._state = "stopped"
                self._message = "本地 Web 工作台未启动"
                return
            server.should_exit = True

        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=self._join_timeout)

        with self._lock:
            if self._server is server:
                alive = thread is not None and thread.is_alive()
                if alive:
                    self._state = "stopping"
                    self._message = "正在停止本地 Web 工作台…"
                else:
                    self._server = None
                    self._thread = None
                    self._reused = False
                    self._state = "stopped"
                    self._message = "本地 Web 工作台已停止"


__all__ = ["DEFAULT_HOST", "DEFAULT_PORT", "EmbeddedWebServer"]
