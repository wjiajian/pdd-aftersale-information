"""基于 asyncssh 的严格公钥校验 SSH 本地端口转发隧道。"""

from __future__ import annotations

import asyncio
from typing import Any

import asyncssh
from loguru import logger

from pdd_aftersale.config import Settings


def _load_trusted_host_keys(
    known_hosts_path: str,
    host: str,
    port: int,
    key_type: str,
) -> list[asyncssh.SSHKey]:
    """从 known_hosts 加载目标主机的受信任公钥；缺失或算法不匹配时直接拒绝连接。"""
    known_hosts = asyncssh.read_known_hosts(known_hosts_path)
    match_result = known_hosts.match(host, host, port)
    trusted_keys = match_result[0]
    seen_pub: set[bytes] = set()
    matched: list[asyncssh.SSHKey] = []
    for key in trusted_keys:
        if key.get_algorithm() != key_type:
            continue
        pub = key.export_public_key()
        if pub not in seen_pub:
            seen_pub.add(pub)
            matched.append(key)
    if not matched:
        raise RuntimeError(
            f"在 {known_hosts_path} 中未找到主机 {host}:{port} 的 {key_type} 受信任公钥，已拒绝跳过主机身份校验"
        )
    return matched


def _build_strict_known_hosts(
    host: str,
    port: int,
    trusted_keys: list[asyncssh.SSHKey],
) -> asyncssh.SSHKnownHosts:
    """将过滤后的受信任公钥重新构建为严格的 SSHKnownHosts 校验对象。"""
    pattern = host if port == 22 else f"[{host}]:{port}"
    lines = [f"{pattern} {key.export_public_key().decode('ascii').strip()}" for key in trusted_keys]
    return asyncssh.import_known_hosts("\n".join(lines) + "\n")


class SSHTunnelManager:
    """维护单条本地回环 SSH 端口转发隧道（127.0.0.1:0 -> remote_host:remote_port）。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._conn: asyncssh.SSHClientConnection | None = None
        self._listener: asyncssh.SSHListener | None = None
        self._local_port: int | None = None
        self._lock = asyncio.Lock()

    @property
    def local_bind_port(self) -> int:
        if self._local_port is None:
            raise RuntimeError("SSH 隧道尚未启动")
        return self._local_port

    @property
    def is_active(self) -> bool:
        return (
            self._conn is not None
            and not self._conn.is_closed()
            and self._listener is not None
            and self._local_port is not None
        )

    async def start(self) -> int:
        """建立 SSH 连接并开启本地随机空闲端口转发。"""
        async with self._lock:
            if self.is_active:
                return self.local_bind_port

            key_file = self._settings.resolve_ssh_key_path()
            known_hosts_file = self._settings.resolve_known_hosts_path()
            trusted_keys = _load_trusted_host_keys(
                known_hosts_path=str(known_hosts_file),
                host=self._settings.rpa_ssh_host,
                port=self._settings.rpa_ssh_port,
                key_type=self._settings.rpa_ssh_key_type,
            )
            strict_known_hosts = _build_strict_known_hosts(
                host=self._settings.rpa_ssh_host,
                port=self._settings.rpa_ssh_port,
                trusted_keys=trusted_keys,
            )

            logger.info(
                "正在建立 SSH 隧道: {}@{}:{} -> {}:{}",
                self._settings.rpa_ssh_user,
                self._settings.rpa_ssh_host,
                self._settings.rpa_ssh_port,
                self._settings.rpa_db_remote_host,
                self._settings.rpa_db_remote_port,
            )

            conn = await asyncio.wait_for(
                asyncssh.connect(
                    host=self._settings.rpa_ssh_host,
                    port=self._settings.rpa_ssh_port,
                    username=self._settings.rpa_ssh_user,
                    client_keys=[str(key_file)],
                    known_hosts=strict_known_hosts,
                    agent_path=None,  # 等价于 allow_agent=False
                    config=None,  # 等价于 ssh_config_file=None
                    keepalive_interval=self._settings.ssh_keepalive_interval,
                    keepalive_count_max=3,
                ),
                timeout=self._settings.ssh_connect_timeout,
            )

            try:
                listener = await conn.forward_local_port(
                    "127.0.0.1",
                    0,
                    self._settings.rpa_db_remote_host,
                    self._settings.rpa_db_remote_port,
                )
            except Exception:
                conn.close()
                await conn.wait_closed()
                raise

            self._conn = conn
            self._listener = listener
            self._local_port = listener.get_port()
            logger.info("SSH 隧道已就绪，本地回环端口: 127.0.0.1:{}", self._local_port)
            return self._local_port

    async def close(self) -> None:
        """先关闭本地转发监听，再关闭 SSH 连接。"""
        async with self._lock:
            if self._listener is not None:
                self._listener.close()
                await self._listener.wait_closed()
                self._listener = None

            if self._conn is not None:
                self._conn.close()
                await self._conn.wait_closed()
                self._conn = None

            self._local_port = None
            logger.info("SSH 隧道已关闭")

    async def __aenter__(self) -> SSHTunnelManager:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()
