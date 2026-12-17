"""点选类验证码（多模态大模型）相关单元测试：坐标解析、量纲换算与点击闭环。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from pdd_aftersale.browser.vision import ClickPoint, VisionClickError, VisionClickSolver
from pdd_aftersale.config import Settings
from pdd_aftersale.scraper.captcha import CaptchaFailedError, CaptchaHandler


def test_parse_point_variants() -> None:
    from pdd_aftersale.browser.vision import _parse_point_payload

    pair, reason = _parse_point_payload('{"point": [372, 830], "reason": "最小的绿色球体"}')
    assert pair == [372.0, 830.0]
    assert "绿色球体" in reason

    # markdown 代码块包裹
    pair, _ = _parse_point_payload('```json\n{"point": [370, 835]}\n```')
    assert pair == [370.0, 835.0]

    # 纯数组 / x-y 字段 / bbox 中心 / 夹带自然语言
    assert _parse_point_payload("[370, 830]")[0] == [370.0, 830.0]
    assert _parse_point_payload('{"x": 0.37, "y": 0.83}')[0] == [0.37, 0.83]
    assert _parse_point_payload('{"bbox_2d": [300, 700, 400, 900]}')[0] == [350.0, 800.0]
    assert _parse_point_payload('结果如下 {"point": [12, 34]} 完毕')[0] == [12.0, 34.0]

    with pytest.raises(VisionClickError):
        _parse_point_payload("我找不到目标")
    with pytest.raises(VisionClickError):
        _parse_point_payload("")


def test_normalize_scales_and_bounds() -> None:
    p1000 = VisionClickSolver._normalize([372, 830], reason="r", raw="")
    assert (p1000.x_ratio, p1000.y_ratio) == pytest.approx((0.372, 0.83))

    p_unit = VisionClickSolver._normalize([0.372, 0.83], reason="r", raw="")
    assert (p_unit.x_ratio, p_unit.y_ratio) == pytest.approx((0.372, 0.83))

    with pytest.raises(VisionClickError):
        VisionClickSolver._normalize([1200, -5], reason="r", raw="")
    with pytest.raises(VisionClickError):
        VisionClickSolver._normalize([372, 1001], reason="r", raw="")


def test_settings_vlm_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VLM_API_KEY", "sk-test")
    monkeypatch.setenv("VLM_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setenv("VLM_MODEL", "deepseek-vl2")
    settings = Settings()
    assert settings.vlm_enabled is True
    solver = VisionClickSolver(settings)
    assert solver.is_configured is True
    assert solver.model == "deepseek-vl2"

    monkeypatch.setenv("VLM_API_KEY", "")
    assert Settings().vlm_enabled is False


class _FakeClient:
    """最小化的 EgoBridgeClient 替身：按脚本顺序返回检测结果并记录点击事件。"""

    def __init__(self, click_detections: list[dict[str, Any]]) -> None:
        self._click_detections = list(click_detections)
        self.cdp_events: list[dict[str, Any]] = []
        self.screenshots: list[Any] = []

    async def evaluate(self, space: str, expression: str, arg: Any = None, page: str = "p1") -> Any:
        # 滑块检测始终返回未命中（present=False），点选检测返回脚本化结果
        if "节点" in expression or "请(?:依次|按顺序)?点击" in expression:
            if not self._click_detections:
                return {"present": False}
            return self._click_detections.pop(0)
        return {"present": False}

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        if method == "cdp":
            self.cdp_events.append(params or {})
        return {"ok": True}

    async def screenshot(self, space: str, path: str | Path, page: str = "p1") -> str:
        self.screenshots.append(path)
        return str(path)


class _StubClickSolver:
    def __init__(self, point: ClickPoint | Exception) -> None:
        self._point = point
        self.calls: list[str] = []
        self.is_configured = True

    async def solve(self, image_bytes: bytes, instruction: str, *, mime: str = "image/png") -> ClickPoint:
        self.calls.append(instruction)
        if isinstance(self._point, Exception):
            raise self._point
        return self._point


def _click_info(instruction: str = "请点击最小绿色球体") -> dict[str, Any]:
    return {
        "present": True,
        "kind": "click",
        "instruction": instruction,
        "image": {
            "tag": "CANVAS",
            "src": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==",
            "x": 314.0,
            "y": 392.0,
            "width": 273.0,
            "height": 136.0,
        },
        "refreshRect": {"x": 308.0, "y": 535.0, "width": 20.0, "height": 20.0},
        "boxText": instruction,
    }


async def test_click_flow_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import pdd_aftersale.scraper.captcha as captcha_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

    # 首次检测（滑块未命中后进入点选）-> 点击后复检弹窗消失
    client = _FakeClient([_click_info()])
    solver = _StubClickSolver(ClickPoint(x_ratio=0.37, y_ratio=0.83, reason="最小绿色球体"))
    handler = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        click_solver=solver,  # type: ignore[arg-type]
        max_attempts=2,
        screenshot_dir=tmp_path,
    )

    ok = await handler.handle_if_present(client, "space", "p1", "test")  # type: ignore[arg-type]
    assert ok is True
    assert solver.calls == ["请点击最小绿色球体"]

    # 一次点击 = mouseMoved + mousePressed + mouseReleased
    types = [e["params"]["type"] for e in client.cdp_events]
    assert types == ["mouseMoved", "mousePressed", "mouseReleased"]
    x = client.cdp_events[0]["params"]["x"]
    y = client.cdp_events[0]["params"]["y"]
    # 落点应落在图片区域内、且靠近归一化坐标对应位置（允许 ±1% 抖动）
    assert 314.0 + 0.37 * 273.0 - 4 <= x <= 314.0 + 0.37 * 273.0 + 4
    assert 392.0 + 0.83 * 136.0 - 3 <= y <= 392.0 + 0.83 * 136.0 + 3
    assert client.screenshots == []


async def test_click_flow_retries_with_refresh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import pdd_aftersale.scraper.captcha as captcha_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

    # 点选检测共 4 次：进入 _solve_click + 点击后复检(仍在) + 刷新后(仍在，但进入下一轮)
    # 第二轮点击后复检消失 => 通过
    client = _FakeClient([_click_info(), _click_info("请点击最大的红色圆锥"), _click_info(), {"present": False}])
    solver = _StubClickSolver(ClickPoint(x_ratio=0.5, y_ratio=0.5, reason="ok"))
    handler = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        click_solver=solver,  # type: ignore[arg-type]
        max_attempts=3,
        screenshot_dir=tmp_path,
    )

    ok = await handler.handle_if_present(client, "space", "p1", "test")  # type: ignore[arg-type]
    assert ok is True
    assert len(solver.calls) == 2
    # 2 次点击 × 3 个鼠标事件 = 6，另加刷新按钮点击 3 个事件
    assert len(client.cdp_events) == 9


async def test_click_flow_fails_after_max_attempts(tmp_path: Path) -> None:
    client = _FakeClient([_click_info() for _ in range(10)])
    solver = _StubClickSolver(VisionClickError("VLM 不可用"))
    handler = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        click_solver=solver,  # type: ignore[arg-type]
        max_attempts=2,
        screenshot_dir=tmp_path,
    )

    with pytest.raises(CaptchaFailedError):
        await handler.handle_if_present(client, "space", "p1", "test")  # type: ignore[arg-type]
    assert len(solver.calls) == 2
    assert len(client.screenshots) == 1


async def test_click_flow_requires_vlm_configuration(tmp_path: Path) -> None:
    client = _FakeClient([_click_info()])
    handler = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        settings=Settings(VLM_API_KEY="", VLM_MAX_RETRIES=1),
        max_attempts=1,
        screenshot_dir=tmp_path,
    )

    with pytest.raises(CaptchaFailedError, match="未配置多模态大模型"):
        await handler.handle_if_present(client, "space", "p1", "test")  # type: ignore[arg-type]
    assert len(client.screenshots) == 1


async def test_vision_solver_http_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 OpenAI 兼容 /chat/completions 请求体与响应解析链路（不发真实网络请求）。"""
    import httpx

    captured: dict[str, Any] = {}

    class _FakeResponse:
        status_code = 200
        text = ""

        def json(self) -> dict[str, Any]:
            return {
                "choices": [
                    {
                        "message": {
                            "content": '{"point": [370, 830], "reason": "最小绿色球体"}',
                        }
                    }
                ]
            }

    class _FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            captured["client_kwargs"] = kwargs

        async def __aenter__(self) -> "_FakeAsyncClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any]) -> _FakeResponse:
            captured["url"] = url
            captured["headers"] = headers
            captured["payload"] = json
            return _FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    solver = VisionClickSolver(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-test",
        model="qwen-vl-max",
        timeout=30.0,
        max_retries=1,
    )
    point = await solver.solve(b"\x89PNG fake", "请点击最小绿色球体")

    assert (point.x_ratio, point.y_ratio) == pytest.approx((0.37, 0.83))
    assert point.reason == "最小绿色球体"
    assert captured["url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    payload = captured["payload"]
    assert payload["model"] == "qwen-vl-max"
    user_content = payload["messages"][1]["content"]
    assert user_content[0]["type"] == "image_url"
    assert user_content[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "请点击最小绿色球体" in user_content[1]["text"]
