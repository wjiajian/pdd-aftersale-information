"""Python 异步托管 ego-browser nodejs 常驻 Bridge 的客户端。"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from pdd_aftersale.config import Settings

READY_PREFIX = "EGO_BRIDGE_READY "
_BENIGN_STDERR_RE = re.compile(r'^\[\d+\s+"[^"]+"\s+closed\]$')


class EgoBridgeError(RuntimeError):
    """ego-browser Bridge RPC 调用异常。"""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class EgoBridgeClient:
    """拉起并复用单个 ego-browser nodejs 本地 HTTP Bridge，支持 6 路并发调用。"""

    def __init__(
        self,
        settings: Settings,
        bridge_script: Path | None = None,
        startup_timeout: float = 20.0,
        rpc_timeout: float = 60.0,
    ) -> None:
        self._settings = settings
        self._bridge_script = bridge_script or (
            Path(__file__).resolve().parents[3] / "bridge" / "ego_bridge.mjs"
        )
        self._startup_timeout = startup_timeout
        self._rpc_timeout = rpc_timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._http: httpx.AsyncClient | None = None
        self._port: int | None = None
        self._token: str | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._stdout_drain_task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None and self._http is not None

    async def start(self) -> dict[str, Any]:
        """以无控制台窗口方式启动 ego-browser nodejs Bridge，并等待就绪握手。"""
        if self.is_running:
            return await self.health()

        ego_bin = self._settings.resolve_ego_browser_bin()
        if not self._bridge_script.is_file():
            raise FileNotFoundError(f"未找到 ego_bridge.mjs: {self._bridge_script}")

        self._settings.runtime_dir.mkdir(parents=True, exist_ok=True)
        ready_file = (
            self._settings.runtime_dir / f"ego_bridge_ready_{uuid.uuid4().hex}.json"
        ).resolve()
        ready_posix = ready_file.as_posix()

        script_url = self._bridge_script.resolve().as_uri()
        eval_code = (
            f"globalThis.__EGO_BRIDGE_READY_FILE = '{ready_posix}'; "
            f"await import('{script_url}');"
        )

        creationflags = 0
        if sys.platform == "win32":
            # 强制不弹出控制台窗口，避免遮挡前台影刀 RPA
            creationflags = subprocess.CREATE_NO_WINDOW

        logger.debug("正在后台启动 ego-browser Bridge: {}", ego_bin)
        self._proc = await asyncio.create_subprocess_exec(
            str(ego_bin),
            "nodejs",
            "-e",
            eval_code,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
        )

        self._stderr_task = asyncio.create_task(self._drain_stderr())

        try:
            ready_info = await asyncio.wait_for(
                self._wait_for_ready_file(ready_file),
                timeout=self._startup_timeout,
            )
        except Exception:
            ready_file.unlink(missing_ok=True)
            await self.close()
            raise
        finally:
            ready_file.unlink(missing_ok=True)

        self._port = int(ready_info["port"])
        self._token = str(ready_info["token"])
        self._stdout_drain_task = asyncio.create_task(self._drain_stdout())
        self._http = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self._port}",
            headers={"X-Bridge-Token": self._token},
            timeout=httpx.Timeout(self._rpc_timeout, connect=10.0),
        )

        health = await self.health()
        logger.debug(
            "ego-browser Bridge 已就绪 (port={}, node={}, pid={})",
            self._port,
            health.get("nodeVersion"),
            health.get("pid"),
        )
        return health

    async def _wait_for_ready_file(self, ready_file: Path) -> dict[str, Any]:
        assert self._proc is not None
        while True:
            if ready_file.is_file():
                content = ready_file.read_text(encoding="utf-8")
                return json.loads(content)
            if self._proc.returncode is not None:
                stdout_text = ""
                if self._proc.stdout is not None:
                    stdout_text = (await self._proc.stdout.read()).decode("utf-8", errors="replace").strip()
                raise EgoBridgeError(
                    f"ego-browser Bridge 在就绪前意外退出，退出码: {self._proc.returncode}; stdout={stdout_text}"
                )
            await asyncio.sleep(0.05)

    async def _drain_stdout(self) -> None:
        if self._proc is None or self._proc.stdout is None:
            return
        try:
            while raw_line := await self._proc.stdout.readline():
                line = raw_line.decode("utf-8", errors="replace").strip()
                if line:
                    logger.debug("[ego-bridge stdout] {}", line)
        except asyncio.CancelledError:
            pass

    @staticmethod
    def _is_benign_stderr(line: str) -> bool:
        """识别 ego-browser 正常关闭 TaskSpace 时输出到 stderr 的状态行，避免误报 WARNING。"""
        return bool(_BENIGN_STDERR_RE.match(line))

    async def _drain_stderr(self) -> None:
        if self._proc is None or self._proc.stderr is None:
            return
        try:
            while raw_line := await self._proc.stderr.readline():
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if self._is_benign_stderr(line):
                    logger.debug("[ego-bridge stderr] {}", line)
                else:
                    logger.warning("[ego-bridge stderr] {}", line)
        except asyncio.CancelledError:
            pass

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """向本地 Bridge 发起一次 JSON-RPC 调用。"""
        if self._http is None:
            raise EgoBridgeError("ego-browser Bridge 尚未启动")
        resp = await self._http.post("/rpc", json={"method": method, "params": params or {}})
        data = resp.json()
        if not data.get("ok"):
            raise EgoBridgeError(data.get("error", f"RPC failed: {method}"), code=data.get("code"))
        return data.get("result")

    async def health(self) -> dict[str, Any]:
        return await self.call("health")

    async def profiles(self) -> list[dict[str, Any]]:
        return await self.call("profiles")

    async def list_task_spaces(self) -> list[dict[str, Any]]:
        return await self.call("listTaskSpaces")

    async def ensure_space(
        self, name: str, profile_id: str | None = None, minimize: bool = False
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"name": name, "minimize": minimize}
        if profile_id:
            params["profileId"] = profile_id
        return await self.call("ensureSpace", params)

    async def minimize_window(self, space: str, page: str = "p1") -> dict[str, Any]:
        return await self.call("minimizeWindow", {"space": space, "page": page})

    async def deny_permissions(
        self,
        space: str,
        origin: str = "https://mms.pinduoduo.com",
        permissions: list[str] | None = None,
        page: str = "p1",
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"space": space, "page": page, "origin": origin}
        if permissions is not None:
            params["permissions"] = permissions
        return await self.call("denyPermissions", params)

    async def finish_space(self, name: str, keep: list[str] | None = None) -> dict[str, Any]:
        return await self.call("finishSpace", {"name": name, "keep": keep or []})

    async def goto(self, space: str, url: str, page: str = "p1", options: dict[str, Any] | None = None) -> Any:
        return await self.call("goto", {"space": space, "page": page, "url": url, "options": options})

    async def title(self, space: str, page: str = "p1") -> str:
        return await self.call("title", {"space": space, "page": page})

    async def url(self, space: str, page: str = "p1") -> str:
        return await self.call("url", {"space": space, "page": page})

    async def snapshot(self, space: str, page: str = "p1", options: dict[str, Any] | None = None) -> str:
        return await self.call("snapshot", {"space": space, "page": page, "options": options})

    async def screenshot(self, space: str, path: str | Path, page: str = "p1") -> str:
        posix_path = Path(path).resolve().as_posix()
        return await self.call("screenshot", {"space": space, "page": page, "path": posix_path})

    async def click(self, space: str, selector: str, page: str = "p1", options: dict[str, Any] | None = None) -> Any:
        return await self.call("click", {"space": space, "page": page, "selector": selector, "options": options})

    async def hover(self, space: str, selector: str, page: str = "p1", options: dict[str, Any] | None = None) -> Any:
        return await self.call("hover", {"space": space, "page": page, "selector": selector, "options": options})

    async def click_and_wait_popup(
        self, space: str, selector: str, page: str = "p1", timeout: int = 15000
    ) -> dict[str, Any]:
        return await self.call(
            "clickAndWaitPopup",
            {"space": space, "page": page, "selector": selector, "timeout": timeout},
        )

    async def close_page(self, space: str, page: str) -> Any:
        return await self.call("closePage", {"space": space, "page": page})

    async def new_page(self, space: str) -> dict[str, Any]:
        return await self.call("newPage", {"space": space})

    async def fill(
        self, space: str, selector: str, value: str, page: str = "p1", options: dict[str, Any] | None = None
    ) -> Any:
        return await self.call(
            "fill", {"space": space, "page": page, "selector": selector, "value": value, "options": options}
        )

    async def evaluate(self, space: str, expression: str, arg: Any = None, page: str = "p1") -> Any:
        params: dict[str, Any] = {"space": space, "page": page, "expression": expression}
        if arg is not None:
            params["arg"] = arg
        return await self.call("evaluate", params)

    async def page_fetch(
        self, space: str, url: str, options: dict[str, Any] | None = None, page: str = "p1"
    ) -> dict[str, Any]:
        return await self.call("fetch", {"space": space, "page": page, "url": url, "options": options})

    async def drag_slider(
        self,
        space: str,
        start_x: float,
        start_y: float,
        track_points: list[dict[str, Any]],
        page: str = "p1",
        label: str = "drag captcha slider",
    ) -> dict[str, Any]:
        return await self.call(
            "dragSlider",
            {
                "space": space,
                "page": page,
                "startX": start_x,
                "startY": start_y,
                "trackPoints": track_points,
                "label": label,
            },
        )

    async def close(self) -> None:
        """通知 Bridge 清理受控 TaskSpace 并优雅退出，超时则强制终止。"""
        if self._http is not None:
            try:
                await self.call("shutdown", {"keep": []})
            except Exception as exc:
                logger.debug("发送 Bridge shutdown 失败（忽略继续清理）: {}", exc)
            finally:
                await self._http.aclose()
                self._http = None

        if self._proc is not None:
            if self._proc.returncode is None:
                try:
                    await asyncio.wait_for(self._proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    self._proc.terminate()
                    try:
                        await asyncio.wait_for(self._proc.wait(), timeout=3.0)
                    except asyncio.TimeoutError:
                        self._proc.kill()
                        await self._proc.wait()
            self._proc = None

        for task in (self._stdout_drain_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        self._stdout_drain_task = None
        self._stderr_task = None
        self._port = None
        self._token = None

    async def __aenter__(self) -> EgoBridgeClient:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()
