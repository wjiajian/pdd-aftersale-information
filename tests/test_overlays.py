"""通用非验证码弹窗与悬浮窗清理模块离线单元测试。"""

from __future__ import annotations

from typing import Any

import pytest

import pdd_aftersale.scraper.overlays as overlays_mod
from pdd_aftersale.scraper.overlays import (
    OverlayDismissReport,
    build_dismiss_overlays_js,
    dismiss_non_captcha_overlays,
)


def test_build_dismiss_overlays_js_phases_and_protections() -> None:
    js_click = build_dismiss_overlays_js(
        phase="click_close",
        target_selectors=("#usernameId",),
        target_button_texts=("登录",),
    )
    assert '"phase": "click_close"' in js_click
    assert '"#usernameId"' in js_click
    assert '"登录"' in js_click
    # 确认核心白名单保护与各类弹窗特征均存在
    assert "captcha-wrapper" in js_click
    assert "商品编码" in js_click
    assert "规格编码" in js_click
    assert "短信验证" in js_click
    assert "new_message_notice" in js_click
    assert "floating_widget" in js_click
    assert "fullscreen_mask" in js_click
    assert "non_captcha_modal" in js_click

    js_neutralize = build_dismiss_overlays_js(
        phase="neutralize",
        had_prior_actions=True,
    )
    assert '"phase": "neutralize"' in js_neutralize
    assert '"hadPriorActions": true' in js_neutralize

    with pytest.raises(ValueError, match="不支持的清理阶段"):
        build_dismiss_overlays_js(phase="invalid")


@pytest.mark.asyncio
async def test_dismiss_non_captcha_overlays_two_pass_and_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []

    async def fake_sleep(sec: float) -> None:
        slept.append(sec)

    monkeypatch.setattr(overlays_mod.asyncio, "sleep", fake_sleep)

    class _StubClient:
        def __init__(self) -> None:
            self.scripts: list[str] = []

        async def evaluate(self, space: str, expression: str, arg: Any = None, page: str = "p1") -> dict:
            self.scripts.append(expression)
            if '"phase": "click_close"' in expression:
                return {
                    "clickedCount": 1,
                    "clearedCount": 1,
                    "scrollRestored": False,
                    "cleared": [{"reason": "non_captcha_modal_click_close", "tag": "DIV", "cls": "MDL"}],
                }
            return {
                "clickedCount": 0,
                "clearedCount": 2,
                "scrollRestored": True,
                "cleared": [
                    {"reason": "fullscreen_mask", "tag": "DIV", "cls": "MDL_mask"},
                    {"reason": "floating_widget", "tag": "DIV", "cls": "kefu"},
                ],
            }

    client = _StubClient()
    report = await dismiss_non_captcha_overlays(
        client,  # type: ignore[arg-type]
        "space-1",
        page_label="p1",
        shop_name="官方店",
        debug=True,
        settle_delay=0.15,
    )
    assert isinstance(report, OverlayDismissReport)
    assert len(client.scripts) == 2
    assert '"phase": "click_close"' in client.scripts[0]
    assert '"phase": "neutralize"' in client.scripts[1]
    assert '"hadPriorActions": true' in client.scripts[1]
    assert slept == [0.15]
    assert report.clicked_count == 1
    assert report.cleared_count == 2
    assert report.scroll_restored is True
    assert report.total_actions == 3
    assert len(report.cleared) == 3


@pytest.mark.asyncio
async def test_dismiss_non_captcha_overlays_skips_sleep_when_nothing_clicked_and_handles_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []

    async def fake_sleep(sec: float) -> None:
        slept.append(sec)

    monkeypatch.setattr(overlays_mod.asyncio, "sleep", fake_sleep)

    class _NoClickClient:
        async def evaluate(self, space: str, expression: str, arg: Any = None, page: str = "p1") -> dict:
            return {"clickedCount": 0, "clearedCount": 0, "scrollRestored": False, "cleared": []}

    report = await dismiss_non_captcha_overlays(_NoClickClient(), "space-1")  # type: ignore[arg-type]
    assert slept == []
    assert report.total_actions == 0

    # 异常时安静降级为空报告，不阻断主流程
    class _BrokenClient:
        async def evaluate(self, space: str, expression: str, arg: Any = None, page: str = "p1") -> dict:
            raise RuntimeError("page navigated")

    fallback = await dismiss_non_captcha_overlays(_BrokenClient(), "space-1")  # type: ignore[arg-type]
    assert fallback.total_actions == 0
    assert fallback.cleared == []
