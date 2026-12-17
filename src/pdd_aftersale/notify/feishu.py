"""飞书自定义机器人 Webhook 告警与日报卡片客户端（支持加签与去重）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from typing import Any

import httpx
from loguru import logger

from pdd_aftersale.config import Settings


class FeishuNotifier:
    """飞书自定义机器人消息发送器（内置按 key 去重，避免 6 并行刷屏）。"""

    def __init__(self, settings: Settings, timeout: float = 10.0, force_disable: bool = False) -> None:
        self._enabled = (
            (not force_disable)
            and settings.feishu_alert_enabled
            and bool(settings.feishu_webhook_url)
        )
        self._webhook_url = settings.feishu_webhook_url
        self._secret = settings.feishu_webhook_secret
        self._timeout = timeout
        self._sent_dedup_keys: set[str] = set()

    @property
    def enabled(self) -> bool:
        return self._enabled

    def _build_sign(self, timestamp: int) -> str:
        string_to_sign = f"{timestamp}\n{self._secret}".encode("utf-8")
        hmac_code = hmac.new(string_to_sign, digestmod=hashlib.sha256).digest()
        return base64.b64encode(hmac_code).decode("utf-8")

    async def send_card(
        self,
        title: str,
        markdown_lines: list[str],
        template: str = "blue",
        dedup_key: str | None = None,
    ) -> bool:
        """发送飞书交互式卡片消息。"""
        if not self._enabled:
            logger.debug("飞书告警未启用，跳过发送: {}", title)
            return False

        if dedup_key is not None:
            if dedup_key in self._sent_dedup_keys:
                logger.debug("飞书告警已命中去重键 {}，跳过重复推送", dedup_key)
                return False
            self._sent_dedup_keys.add(dedup_key)

        payload: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                    "template": template,
                },
                "elements": [
                    {
                        "tag": "markdown",
                        "content": "\n".join(markdown_lines),
                    }
                ],
            },
        }

        if self._secret:
            ts = int(time.time())
            payload["timestamp"] = str(ts)
            payload["sign"] = self._build_sign(ts)

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(self._webhook_url, json=payload)
            resp.raise_for_status()
            body = resp.json()
            code = body.get("code", body.get("StatusCode", 0))
            if code != 0:
                logger.error("飞书告警发送失败: {}", body)
                return False
            return True

    async def send_alert(self, title: str, detail: str, dedup_key: str | None = None) -> bool:
        return await self.send_card(
            title=f"[告警] {title}",
            markdown_lines=[detail],
            template="red",
            dedup_key=dedup_key,
        )

    async def send_daily_summary(self, summary_lines: list[str], has_error: bool = False) -> bool:
        return await self.send_card(
            title="拼多多售后信息抓取日报",
            markdown_lines=summary_lines,
            template="orange" if has_error else "green",
        )
