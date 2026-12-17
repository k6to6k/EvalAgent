"""把 FastAPI 应用跑在后台线程里，给测试/一致性套件一个真实 HTTP 端点。

用真实 socket 而不是 `TestClient`，理由：本轮要验的正是**传输层行为**——超时、502、非法 JSON、
连接复用、header 透传。进程内 TestClient 绕过了这些。
"""
from __future__ import annotations

import socket
import threading
import time
from typing import Any

import uvicorn


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


class ServerThread:
    """`with ServerThread(app) as base_url:` 一行起停。"""

    def __init__(self, app: Any, *, host: str = "127.0.0.1", port: int | None = None,
                 startup_timeout: float = 20.0) -> None:
        self.app = app
        self.host = host
        self.port = port or free_port(host)
        self.startup_timeout = startup_timeout
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> str:
        # lifespan="auto"：让应用自己的 lifespan 生效（代理靠它关闭连接池；
        # 若在别的线程/事件循环里关，asyncio 会报 "Event loop is closed"）
        config = uvicorn.Config(self.app, host=self.host, port=self.port,
                                log_level="error", access_log=False, lifespan="auto")
        server = uvicorn.Server(config)
        # 线程里不能装信号处理器
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        thread = threading.Thread(target=server.run, name=f"uvicorn-{self.port}", daemon=True)
        thread.start()
        deadline = time.time() + self.startup_timeout
        while time.time() < deadline:
            if server.started:
                break
            if not thread.is_alive():
                raise RuntimeError(f"uvicorn 线程提前退出（port={self.port}）")
            time.sleep(0.01)
        else:
            raise TimeoutError(f"uvicorn 未在 {self.startup_timeout}s 内就绪（port={self.port}）")
        self._server, self._thread = server, thread
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)
        self._server, self._thread = None, None

    def __enter__(self) -> str:
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()
