"""点选类验证码（多模态大模型）相关单元测试：坐标解析、量纲换算与点击闭环。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from pdd_aftersale.browser.vision import (
    ClickPoint,
    VisionClickError,
    VisionClickSolver,
    detect_image_mime,
)
from pdd_aftersale.config import Settings
from pdd_aftersale.scraper.captcha import CaptchaFailedError, CaptchaHandler


def test_parse_point_variants() -> None:
    from pdd_aftersale.browser.vision import _extract_message_text, _parse_point_payload

    pair, reason = _parse_point_payload('{"point": [372, 830], "reason": "最小的绿色球体"}')
    assert pair == [372.0, 830.0]
    assert "绿色球体" in reason

    # markdown 代码块包裹
    pair, _ = _parse_point_payload('```json\n{"point": [370, 835]}\n```')
    assert pair == [370.0, 835.0]

    # 纯数组 / x-y 字段 / bbox 中心 / 夹带自然语言 / 多 JSON 片段 / 字符串内含花括号
    assert _parse_point_payload("[370, 830]")[0] == [370.0, 830.0]
    assert _parse_point_payload('{"x": 0.37, "y": 0.83}')[0] == [0.37, 0.83]
    assert _parse_point_payload('{"bbox_2d": [300, 700, 400, 900]}')[0] == [350.0, 800.0]
    assert _parse_point_payload('结果如下 {"point": [12, 34]} 完毕')[0] == [12.0, 34.0]
    assert _parse_point_payload('说明 {"note": "先定位"} 结论 {"point": [210, 420]}')[0] == [210.0, 420.0]
    assert _parse_point_payload('结果：{"point": [150, 250], "reason": "带 { } 符号"} 完毕')[0] == [150.0, 250.0]

    # 畸形结构应统一抛出 VisionClickError（不能透出 IndexError / TypeError）
    for bad in ("我找不到目标", "", "   ", "[]", "[372]", '{"point": [null, 500]}', "[{}]", '{"point": [true, 1]}'):
        with pytest.raises(VisionClickError):
            _parse_point_payload(bad)

    # content 为空串或 None 时可回退到 reasoning_content
    assert (
        _extract_message_text(
            {"choices": [{"message": {"content": "", "reasoning_content": '{"point": [100, 200]}'}}]}
        )
        == '{"point": [100, 200]}'
    )
    assert (
        _extract_message_text(
            {"choices": [{"message": {"content": None, "reasoning_content": '{"point": [100, 200]}'}}]}
        )
        == '{"point": [100, 200]}'
    )


def test_detect_image_mime() -> None:
    assert detect_image_mime(b"\x89PNG\r\n\x1a\nxxxx") == "image/png"
    assert detect_image_mime(b"\xff\xd8\xff\xe0xxxx") == "image/jpeg"
    assert detect_image_mime(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
    assert detect_image_mime(b"GIF89axxxx") == "image/gif"
    assert detect_image_mime(b"unknown", fallback="image/jpeg") == "image/jpeg"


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

    # 显式传入空字符串应生效，且 base_url 尾部的 /chat/completions 会自动去重
    solver_empty = VisionClickSolver(settings, base_url="", model="")
    assert solver_empty.is_configured is False
    solver_dup = VisionClickSolver(
        base_url="https://example.com/v1/chat/completions/",
        api_key="sk-1",
        model="m1",
        max_retries=0,
    )
    assert solver_dup._base_url == "https://example.com/v1"
    assert solver_dup._max_retries == 1


class _FakeClient:
    """最小化的 EgoBridgeClient 替身：按脚本顺序返回点选/滑块检测结果并记录点击事件。"""

    def __init__(
        self,
        click_detections: list[dict[str, Any]],
        slider_detections: list[dict[str, Any]] | None = None,
    ) -> None:
        self._click_detections = list(click_detections)
        self._slider_detections = list(slider_detections or [])
        self.eval_order: list[str] = []
        self.cdp_events: list[dict[str, Any]] = []
        self.screenshots: list[Any] = []

    async def evaluate(self, space: str, expression: str, arg: Any = None, page: str = "p1") -> Any:
        if "fullInstructionRe" in expression or "请(?:依次|按顺序)?点击[^" in expression:
            self.eval_order.append("click")
            if not self._click_detections:
                return {"present": False}
            return self._click_detections.pop(0)
        self.eval_order.append("slider")
        if not self._slider_detections:
            return {"present": False}
        return self._slider_detections.pop(0)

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

    # 首次检测 -> VLM 推理后点击前刷新实时坐标 -> 点击后复检弹窗消失
    client = _FakeClient([_click_info(), _click_info(), {"present": False}])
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
    # 落点应落在图片区域内、且严格贴近归一化坐标对应位置（收窄抖动至 ±1px / ±0.4%）
    assert abs(x - (314.0 + 0.37 * 273.0)) <= 1.05
    assert abs(y - (392.0 + 0.83 * 136.0)) <= 1.05
    assert client.screenshots == []


async def test_click_flow_retries_with_refresh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import pdd_aftersale.scraper.captcha as captcha_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

    # 第 1 轮：首次检测 + 点击前实时坐标 + 点击后复检(仍在) + 刷新后出现新题
    # 第 2 轮：点击前实时坐标 + 点击后复检消失 => 通过
    client = _FakeClient(
        [
            _click_info(),
            _click_info(),
            _click_info(),
            _click_info("请点击最大的红色圆锥"),
            _click_info("请点击最大的红色圆锥"),
            {"present": False},
        ]
    )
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


async def test_click_flow_fails_after_max_attempts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import pdd_aftersale.scraper.captcha as captcha_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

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


async def test_click_not_hijacked_when_slider_box_matches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """即使滑块选择器误命中 .captcha-wrapper，也应优先进入点选求解而非报 unrecognized。"""
    import pdd_aftersale.scraper.captcha as captcha_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

    client = _FakeClient(
        click_detections=[_click_info(), _click_info(), {"present": False}],
        slider_detections=[{"present": False}],
    )
    solver = _StubClickSolver(ClickPoint(x_ratio=0.4, y_ratio=0.6, reason="ok"))
    handler = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        click_solver=solver,  # type: ignore[arg-type]
        max_attempts=2,
        screenshot_dir=tmp_path,
    )

    ok = await handler.handle_if_present(client, "space", "p1", "test")  # type: ignore[arg-type]
    assert ok is True
    assert client.eval_order == ["click", "click", "click", "slider"]
    assert solver.calls == ["请点击最小绿色球体"]

    # 若首次点选未出现、滑块返回残缺元素（bg=None）但随后页面渲染出点选，应转交点选而非报 unrecognized
    client_handoff = _FakeClient(
        click_detections=[{"present": False}, _click_info(), _click_info(), {"present": False}],
        slider_detections=[
            {"present": True, "kind": "pdd_slider", "bg": None, "sliderImg": None, "handleRect": None},
            {"present": False},
        ],
    )
    solver2 = _StubClickSolver(ClickPoint(x_ratio=0.4, y_ratio=0.6, reason="ok"))
    handler2 = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        click_solver=solver2,  # type: ignore[arg-type]
        max_attempts=2,
        screenshot_dir=tmp_path,
    )
    ok2 = await handler2.handle_if_present(client_handoff, "space", "p1", "test")  # type: ignore[arg-type]
    assert ok2 is True
    assert solver2.calls == ["请点击最小绿色球体"]


async def test_click_refresh_slow_reload_does_not_false_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """点刷新后若新题面短暂未加载出来（首次复检 present=False），轮询等待后应继续求解而非误判通过。"""
    import pdd_aftersale.scraper.captcha as captcha_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

    # 第 1 次进入点选 -> 点击前实时坐标 -> 点完仍存在 -> 点刷新后第 1 次轮询未加载完(False) -> 第 2 次轮询出现新题 -> 点击前实时坐标 -> 第 2 轮点完通过
    client = _FakeClient(
        [
            _click_info("请点击最小绿色球体"),
            _click_info("请点击最小绿色球体"),
            _click_info("请点击最小绿色球体"),
            {"present": False},
            _click_info("请点击最大红色球体"),
            _click_info("请点击最大红色球体"),
            {"present": False},
        ]
    )
    solver = _StubClickSolver(ClickPoint(x_ratio=0.5, y_ratio=0.5, reason="ok"))
    handler = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        click_solver=solver,  # type: ignore[arg-type]
        max_attempts=3,
        screenshot_dir=tmp_path,
    )

    ok = await handler.handle_if_present(client, "space", "p1", "test")  # type: ignore[arg-type]
    assert ok is True
    assert solver.calls == ["请点击最小绿色球体", "请点击最大红色球体"]


async def test_click_multiclick_fails_fast_without_calling_vlm(tmp_path: Path) -> None:
    info = _click_info("请依次点击：春 夏 秋")
    info["multiClick"] = True
    client = _FakeClient([info])
    solver = _StubClickSolver(ClickPoint(x_ratio=0.5, y_ratio=0.5, reason="ok"))
    handler = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        click_solver=solver,  # type: ignore[arg-type]
        max_attempts=3,
        screenshot_dir=tmp_path,
    )

    with pytest.raises(CaptchaFailedError, match="多目标依次点选"):
        await handler.handle_if_present(client, "space", "p1", "test")  # type: ignore[arg-type]
    assert solver.calls == []
    assert len(client.screenshots) == 1


async def test_click_non_retryable_vlm_error_fails_fast(tmp_path: Path) -> None:
    client = _FakeClient([_click_info()])
    solver = _StubClickSolver(VisionClickError("VLM HTTP 401: invalid key", retryable=False))
    handler = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        click_solver=solver,  # type: ignore[arg-type]
        max_attempts=5,
        screenshot_dir=tmp_path,
    )

    with pytest.raises(CaptchaFailedError, match="不可重试"):
        await handler.handle_if_present(client, "space", "p1", "test")  # type: ignore[arg-type]
    assert len(solver.calls) == 1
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


async def test_vision_solver_http_401_no_retry_and_500_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx
    import pdd_aftersale.browser.vision as vision_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(vision_mod.asyncio, "sleep", fake_sleep)

    calls: list[int] = []
    status_seq: list[int] = [401]

    class _Resp:
        def __init__(self, code: int) -> None:
            self.status_code = code
            self.text = f"err-{code}"

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"content": '{"point": [500, 500]}'}}]}

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any]) -> _Resp:
            code = status_seq.pop(0)
            calls.append(code)
            return _Resp(code)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    solver = VisionClickSolver(
        base_url="https://example.com/v1",
        api_key="sk-bad",
        model="qwen-vl-max",
        max_retries=3,
    )
    with pytest.raises(VisionClickError) as exc_info:
        await solver.solve(b"\xff\xd8\xff fake jpeg", "请点击目标")
    assert exc_info.value.retryable is False
    assert calls == [401]

    # 500 应重试并最终成功
    calls.clear()
    status_seq[:] = [500, 200]
    pt = await solver.solve(b"\xff\xd8\xff fake jpeg", "请点击目标")
    assert (pt.x_ratio, pt.y_ratio) == pytest.approx((0.5, 0.5))
    assert calls == [500, 200]


async def test_cli_vision_check_crop_validation(tmp_path: Path) -> None:
    from PIL import Image

    from pdd_aftersale.cli import _cmd_vision_check

    img_path = tmp_path / "sample.png"
    Image.new("RGB", (200, 100), color="white").save(img_path, format="PNG")
    settings = Settings(VLM_API_KEY="sk-test", VLM_BASE_URL="https://example.com/v1", VLM_MODEL="m")

    with pytest.raises(ValueError, match="格式应为"):
        await _cmd_vision_check(settings, str(img_path), "请点击", crop="10,20,30")
    with pytest.raises(ValueError, match="必须大于 0"):
        await _cmd_vision_check(settings, str(img_path), "请点击", crop="10,20,0,50")
    with pytest.raises(ValueError, match="超出图片尺寸"):
        await _cmd_vision_check(settings, str(img_path), "请点击", crop="150,10,100,50")


async def test_production_captcha_logs_once_per_encounter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """正式运行模式下每次遇到验证码（含多次尝试/刷新）仅输出 1 条日志。"""
    from loguru import logger
    import pdd_aftersale.scraper.captcha as captcha_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

    # 1. 无验证码时输出 0 条日志
    messages: list[str] = []
    sink_id = logger.add(lambda msg: messages.append(msg.record["message"]), level="INFO")
    try:
        client_none = _FakeClient([{"present": False}], [{"present": False}])
        handler = CaptchaHandler(
            solver=object(),  # type: ignore[arg-type]
            click_solver=_StubClickSolver(ClickPoint(x_ratio=0.5, y_ratio=0.5, reason="ok")),  # type: ignore[arg-type]
            max_attempts=3,
            screenshot_dir=tmp_path,
            debug=False,
        )
        assert (
            await handler.handle_if_present(
                client_none, "space", "p1", "663599807_order_1", shop_name="官方店"  # type: ignore[arg-type]
            )
            is False
        )
        assert messages == []

        # 2. 点选验证码经过 2 轮尝试+刷新才通过，正式模式在检测到时立即且仅输出 1 条日志
        client_retry = _FakeClient(
            [
                _click_info(),
                _click_info(),
                _click_info(),
                _click_info("请点击最大的红色圆锥"),
                _click_info("请点击最大的红色圆锥"),
                {"present": False},
            ]
        )
        assert (
            await handler.handle_if_present(
                client_retry, "space", "p1", "663599807_order_2", shop_name="官方店"  # type: ignore[arg-type]
            )
            is True
        )
        assert len(messages) == 1
        assert "[官方店]" in messages[0]
        assert "点选验证码" in messages[0]
        assert "开始自动处理" in messages[0]

        # 3. 验证码连续失败也仅在检测到时输出 1 条日志（熔断错误由 runner 记录）
        messages.clear()
        client_fail = _FakeClient([_click_info() for _ in range(10)])
        handler_fail = CaptchaHandler(
            solver=object(),  # type: ignore[arg-type]
            click_solver=_StubClickSolver(VisionClickError("VLM 不可用")),  # type: ignore[arg-type]
            max_attempts=2,
            screenshot_dir=tmp_path,
            debug=False,
        )
        with pytest.raises(CaptchaFailedError):
            await handler_fail.handle_if_present(
                client_fail, "space", "p1", "663599807_order_3", shop_name="官方店"  # type: ignore[arg-type]
            )
        assert len(messages) == 1
        assert "[官方店]" in messages[0]
        assert "点选验证码" in messages[0]
    finally:
        logger.remove(sink_id)


async def test_click_live_bbox_refresh_handles_window_resize(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """VLM 推理期间若窗口被还原/最大化，点击前重新读取实时坐标框，不按旧坐标点偏。"""
    import pdd_aftersale.scraper.captcha as captcha_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

    minimized_info = _click_info("请点击与小尺寸多面体颜色相同的几何体")
    maximized_info = _click_info("请点击与小尺寸多面体颜色相同的几何体")
    maximized_info["image"]["x"] = 820.0
    maximized_info["image"]["y"] = 490.0

    client = _FakeClient([minimized_info, maximized_info, {"present": False}])
    solver = _StubClickSolver(ClickPoint(x_ratio=0.5, y_ratio=0.5, reason="ok"))
    handler = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        click_solver=solver,  # type: ignore[arg-type]
        max_attempts=2,
        screenshot_dir=tmp_path,
    )

    ok = await handler.handle_if_present(client, "space", "p1", "test")  # type: ignore[arg-type]
    assert ok is True
    click_x = client.cdp_events[0]["params"]["x"]
    click_y = client.cdp_events[0]["params"]["y"]
    assert abs(click_x - (820.0 + 0.5 * 273.0)) <= 1.2
    assert abs(click_y - (490.0 + 0.5 * 136.0)) <= 1.2


async def test_slider_delayed_escalation_to_click_captcha(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """滑块拖动消失后若二级点选验证码延迟出现（第 2 次轮询才渲染），应自动转交点选求解而不误判通过。"""
    import pdd_aftersale.scraper.captcha as captcha_mod
    from pdd_aftersale.browser.slider import TrackPoint

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

    slider_present = {
        "present": True,
        "kind": "pdd_slider",
        "bg": {"src": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==", "x": 100.0, "y": 200.0, "width": 300.0, "height": 150.0},
        "sliderImg": {"src": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==", "x": 100.0, "y": 230.0, "width": 50.0, "height": 50.0},
        "handleRect": {"x": 100.0, "y": 360.0, "width": 40.0, "height": 40.0},
        "refreshRect": None,
        "boxText": "向右滑动完成拼图",
    }

    class _SliderAndClickClient(_FakeClient):
        def __init__(self, click_detections: list[dict[str, Any]], slider_detections: list[dict[str, Any]]) -> None:
            super().__init__(click_detections, slider_detections)
            self.drag_calls = 0

        async def drag_slider(self, **kwargs: Any) -> dict[str, Any]:
            self.drag_calls += 1
            return {"ok": True}

    class _StubSliderSolver:
        def match_offset(self, **kwargs: Any) -> float:
            return 120.0

        def build_human_track(self, start_x: float, start_y: float, distance_x: float) -> list[TrackPoint]:
            return [TrackPoint(x=start_x + distance_x, y=start_y, delay_ms=10)]

    # click 检测序列：
    # 1. 初始检测 -> False (进入滑块)
    # 2. 拖动后立即检测 -> False
    # 3. 延迟轮询第 1 次 -> False
    # 4. 延迟轮询第 2 次 -> 出现点选验证码！
    # 5. VLM 后点击前实时坐标 -> 仍在
    # 6. 点击后复检 -> False (通过)
    delayed_click = _click_info("请点击与小尺寸多面体颜色相同的几何体")
    client = _SliderAndClickClient(
        click_detections=[
            {"present": False},
            {"present": False},
            {"present": False},
            delayed_click,
            delayed_click,
            {"present": False},
        ],
        slider_detections=[
            slider_present,
            {"present": False},
            {"present": False},
            {"present": False},
        ],
    )
    click_solver = _StubClickSolver(ClickPoint(x_ratio=0.5, y_ratio=0.5, reason="ok"))
    handler = CaptchaHandler(
        solver=_StubSliderSolver(),  # type: ignore[arg-type]
        click_solver=click_solver,  # type: ignore[arg-type]
        max_attempts=3,
        screenshot_dir=tmp_path,
        debug=False,
    )

    ok = await handler.handle_if_present(
        client, "space", "p1", "663599807_as_captcha_1", shop_name="官方店"  # type: ignore[arg-type]
    )
    assert ok is True
    assert client.drag_calls == 1
    assert click_solver.calls == ["请点击与小尺寸多面体颜色相同的几何体"]
    assert len(client.cdp_events) == 3


async def test_watchdog_detects_late_captcha_and_mutex_prevents_collision() -> None:
    """后台异步守卫持续巡检并自动解延迟弹出的验证码，同时互斥锁保证主流程点击不会与解验证码冲突。"""
    import asyncio

    from pdd_aftersale.config import ShopConfig
    from pdd_aftersale.scraper.pdd_pages import PddShopScraper

    timeline: list[str] = []
    captcha_started = asyncio.Event()
    allow_captcha_finish = asyncio.Event()

    class _WatchdogBridge:
        async def ensure_space(self, *args, **kwargs):
            return {"spaceId": "s1"}

        async def deny_permissions(self, *args, **kwargs):
            return []

        async def call(self, method: str, params=None):
            if method == "tabs":
                return [{"label": "p1"}]
            return {"ok": True}

        async def goto(self, *args, **kwargs):
            return {"ok": True}

        async def url(self, *args, **kwargs):
            return "https://mms.pinduoduo.com/orders/list?tab=0"

        async def evaluate(self, space: str, expression: str, arg=None, page: str = "p1"):
            if "new_message_notice" in expression:
                return {"clearedCount": 0, "cleared": []}
            return True

        async def click(self, *args, **kwargs):
            timeline.append("main_click_start")
            await asyncio.sleep(0.01)
            timeline.append("main_click_end")
            return {"ok": True}

        async def minimize_window(self, *args, **kwargs):
            return {"minimized": True}

        async def finish_space(self, *args, **kwargs):
            return {"finished": True}

    class _LateCaptchaHandler:
        def __init__(self) -> None:
            self.trigger_now = False
            self.solved_count = 0

        async def quick_has_captcha(self, client, space_name: str, page_label: str) -> bool:
            return self.trigger_now

        async def handle_if_present(
            self, client, space_name: str, page_label: str, context_tag: str = "", *, shop_name: str = ""
        ) -> bool:
            if not self.trigger_now:
                return False
            self.trigger_now = False
            timeline.append("captcha_start")
            captcha_started.set()
            await allow_captcha_finish.wait()
            timeline.append("captcha_end")
            self.solved_count += 1
            return True

    shop = ShopConfig(shop_id="663599807", shop_name="官方店", profile_id="Profile 2")
    captcha = _LateCaptchaHandler()
    scraper = PddShopScraper(
        client=_WatchdogBridge(),  # type: ignore[arg-type]
        shop=shop,
        captcha_handler=captcha,  # type: ignore[arg-type]
        debug=True,
        watchdog_interval=0.02,
        enable_watchdog=True,
    )
    await scraper.open()
    try:
        # 模拟闲置期间突然延迟弹出验证码
        captcha.trigger_now = True
        await asyncio.wait_for(captcha_started.wait(), timeout=2.0)

        # 验证码正在求解期间，主流程发起点击：必须等待守卫释放互斥锁，不能与解验证码重叠
        click_task = asyncio.create_task(scraper._click_query_button("261216-0001"))
        await asyncio.sleep(0.05)
        assert "main_click_start" not in timeline

        allow_captcha_finish.set()
        await asyncio.wait_for(click_task, timeout=2.0)

        assert captcha.solved_count == 1
        assert timeline == ["captcha_start", "captcha_end", "main_click_start", "main_click_end"]
    finally:
        await scraper.close()
        assert scraper._watchdog_task is None


async def test_watchdog_captcha_failure_propagates_to_main_flow() -> None:
    """后台守卫遇到不可恢复的 CaptchaFailedError 时，主流程下一次检查点立即感知并抛出熔断。"""
    import asyncio
    from datetime import date

    from pdd_aftersale.config import ShopConfig
    from pdd_aftersale.db.repository import AftersaleTaskRow
    from pdd_aftersale.scraper.pdd_pages import PddShopScraper

    failed_once = asyncio.Event()

    class _MinimalBridge:
        async def ensure_space(self, *args, **kwargs):
            return {"spaceId": "s1"}

        async def deny_permissions(self, *args, **kwargs):
            return []

        async def call(self, method: str, params=None):
            return [{"label": "p1"}] if method == "tabs" else {"ok": True}

        async def goto(self, *args, **kwargs):
            return {"ok": True}

        async def url(self, *args, **kwargs):
            return "https://mms.pinduoduo.com/orders/list?tab=0"

        async def evaluate(self, *args, **kwargs):
            return True

        async def minimize_window(self, *args, **kwargs):
            return {"minimized": True}

        async def finish_space(self, *args, **kwargs):
            return {"finished": True}

    class _FailingWatchdogCaptcha:
        def __init__(self) -> None:
            self.arm_failure = False

        async def quick_has_captcha(self, *args, **kwargs) -> bool:
            return self.arm_failure

        async def handle_if_present(self, *args, **kwargs) -> bool:
            if not self.arm_failure:
                return False
            self.arm_failure = False
            failed_once.set()
            raise CaptchaFailedError("后台守卫点选连续失败")

    shop = ShopConfig(shop_id="663599807", shop_name="官方店", profile_id="Profile 2")
    captcha = _FailingWatchdogCaptcha()
    scraper = PddShopScraper(
        client=_MinimalBridge(),  # type: ignore[arg-type]
        shop=shop,
        captcha_handler=captcha,  # type: ignore[arg-type]
        debug=True,
        watchdog_interval=0.02,
        enable_watchdog=True,
    )
    await scraper.open()
    try:
        captcha.arm_failure = True
        await asyncio.wait_for(failed_once.wait(), timeout=2.0)
        await asyncio.sleep(0.03)

        row = AftersaleTaskRow(1, date(2026, 12, 16), "663599807", "官方店", "as1", "ord1")
        with pytest.raises(CaptchaFailedError, match="后台守卫点选连续失败"):
            await scraper.scrape_row(row)
    finally:
        await scraper.close()


def test_settings_vlm_thinking_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VLM_ENABLE_THINKING", "")
    monkeypatch.setenv("VLM_THINKING_BUDGET", "")
    cfg_default = Settings()
    assert cfg_default.vlm_enable_thinking is None
    assert cfg_default.vlm_thinking_budget is None

    monkeypatch.setenv("VLM_ENABLE_THINKING", "false")
    monkeypatch.setenv("VLM_THINKING_BUDGET", "512")
    cfg_set = Settings()
    assert cfg_set.vlm_enable_thinking is False
    assert cfg_set.vlm_thinking_budget == 512

    monkeypatch.setenv("VLM_THINKING_BUDGET", "0")
    with pytest.raises(ValueError):
        Settings()


async def test_vision_solver_dashscope_qwen3_thinking_budget_and_timeout_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DashScope Qwen3 默认注入 thinking_budget；首次 ReadTimeout 后自动降级为 enable_thinking=False。"""
    import httpx
    import pdd_aftersale.browser.vision as vision_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(vision_mod.asyncio, "sleep", fake_sleep)

    sent_payloads: list[dict[str, Any]] = []
    outcome_seq: list[Any] = [httpx.ReadTimeout(""), '{"point": [420, 680], "reason": "数字7"}']

    class _Resp:
        def __init__(self, content: str, status_code: int = 200, text: str = "") -> None:
            self.status_code = status_code
            self.text = text
            self._content = content

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"content": self._content}}]}

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any]) -> _Resp:
            sent_payloads.append(dict(json))
            action = outcome_seq.pop(0)
            if isinstance(action, Exception):
                raise action
            return _Resp(action)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    solver = VisionClickSolver(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-test",
        model="qwen3.8-flash",
        timeout=45.0,
        max_retries=2,
        enable_thinking=None,
        thinking_budget=None,
    )
    pt = await solver.solve(b"\x89PNG fake", "请点击正对着你的数字")
    assert (pt.x_ratio, pt.y_ratio) == pytest.approx((0.42, 0.68))
    assert len(sent_payloads) == 2
    assert sent_payloads[0].get("thinking_budget") == 1024
    assert "enable_thinking" not in sent_payloads[0]
    assert sent_payloads[1].get("enable_thinking") is False
    assert "thinking_budget" not in sent_payloads[1]

    # 两次都空消息 ReadTimeout 时，异常消息不能再为空白，必须包含异常类型与超时秒数
    sent_payloads.clear()
    outcome_seq[:] = [httpx.ReadTimeout(""), httpx.ReadTimeout("")]
    with pytest.raises(VisionClickError, match=r"ReadTimeout \(timeout=45s\)"):
        await solver.solve(b"\x89PNG fake", "请点击正对着你的数字")
    assert len(sent_payloads) == 2

    # 非思考模型遇到 ReadTimeout 不应盲目干等两次完整超时，直接快速交还上层刷新换题
    sent_payloads.clear()
    outcome_seq[:] = [httpx.ReadTimeout(""), httpx.ReadTimeout("")]
    solver_plain = VisionClickSolver(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="deepseek-vl2",
        timeout=30.0,
        max_retries=2,
        enable_thinking=None,
        thinking_budget=None,
    )
    with pytest.raises(VisionClickError, match=r"已尝试 1 次.*ReadTimeout \(timeout=30s\)"):
        await solver_plain.solve(b"\x89PNG fake", "请点击目标")
    assert len(sent_payloads) == 1
    assert "thinking_budget" not in sent_payloads[0]
    assert "enable_thinking" not in sent_payloads[0]


async def test_vision_solver_strips_auto_thinking_param_on_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """若网关对自动注入的 thinking_budget 返回 400，应自动剥离后按纯净参数重发并成功。"""
    import httpx

    sent_payloads: list[dict[str, Any]] = []
    responses = [
        (400, '{"error": "unknown parameter: thinking_budget"}'),
        (200, '{"point": [500, 500], "reason": "ok"}'),
    ]

    class _Resp:
        def __init__(self, code: int, body: str) -> None:
            self.status_code = code
            self.text = body

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"content": self.text}}]}

    class _Client:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, headers: dict[str, str], json: dict[str, Any]) -> _Resp:
            sent_payloads.append(dict(json))
            code, body = responses.pop(0)
            return _Resp(code, body)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    solver = VisionClickSolver(
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key="sk-test",
        model="qwen3-custom",
        timeout=20.0,
        max_retries=1,
        enable_thinking=None,
        thinking_budget=None,
    )
    pt = await solver.solve(b"\x89PNG fake", "请点击目标")
    assert (pt.x_ratio, pt.y_ratio) == pytest.approx((0.5, 0.5))
    assert len(sent_payloads) == 2
    assert "thinking_budget" in sent_payloads[0]
    assert "thinking_budget" not in sent_payloads[1]


async def test_click_refresh_waits_for_image_change_and_propagates_last_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """点刷新后若首次轮询仍是旧图，应继续轮询等待新图就绪（即使题面文案相同）；全部失败应透传最近错误。"""
    import pdd_aftersale.scraper.captcha as captcha_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

    old_info = _click_info("请点击正对着你的数字")
    old_info["image"]["src"] = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg=="
    new_info = _click_info("请点击正对着你的数字")
    new_info["image"]["src"] = "data:image/png;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"

    class _SeqSolver:
        is_configured = True

        def __init__(self) -> None:
            self.calls = 0

        async def solve(self, image_bytes: bytes, instruction: str, *, mime: str = "image/png") -> ClickPoint:
            self.calls += 1
            if self.calls == 1:
                raise VisionClickError("VLM 点选识别失败（已尝试 1 次）: ReadTimeout (timeout=45s)")
            return ClickPoint(x_ratio=0.6, y_ratio=0.4, reason="新图数字")

    # 检测序列：
    # 1. 初始 old_info（第1轮 VLM 超时跳过点击）
    # 2. 第1轮后复检仍在 old_info -> 点击刷新按钮
    # 3. 刷新轮询1：仍返回 old_info（未换图，继续轮询）
    # 4. 刷新轮询2：返回 new_info（同题面但 src 已更新，跳出轮询进入第2轮）
    # 5. 第2轮点击前实时坐标 new_info
    # 6. 第2轮点击后复检消失 -> 通过
    client = _FakeClient([old_info, old_info, old_info, new_info, new_info, {"present": False}])
    solver = _SeqSolver()
    handler = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        click_solver=solver,  # type: ignore[arg-type]
        max_attempts=3,
        screenshot_dir=tmp_path,
    )
    ok = await handler.handle_if_present(client, "space", "p1", "test")  # type: ignore[arg-type]
    assert ok is True
    assert solver.calls == 2
    # 1 次刷新点击(3 events) + 1 次目标点击(3 events) = 6
    assert len(client.cdp_events) == 6

    # 若全部尝试都因 ReadTimeout 失败，最终 CaptchaFailedError 应携带最近错误原因
    client_fail = _FakeClient([old_info for _ in range(10)])
    handler_fail = CaptchaHandler(
        solver=object(),  # type: ignore[arg-type]
        click_solver=_StubClickSolver(VisionClickError("VLM 点选识别失败（已尝试 1 次）: ReadTimeout (timeout=45s)")),  # type: ignore[arg-type]
        max_attempts=2,
        screenshot_dir=tmp_path,
    )
    with pytest.raises(CaptchaFailedError, match=r"ReadTimeout \(timeout=45s\)"):
        await handler_fail.handle_if_present(client_fail, "space", "p1", "test")  # type: ignore[arg-type]


async def test_click_live_image_src_change_recomputes_even_when_instruction_same(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """推理期间题面文案相同但图片 src 已变化时，不应按旧图坐标误点，而应重算新图。"""
    import pdd_aftersale.scraper.captcha as captcha_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

    img_a = _click_info("请点击正对着你的数字")
    img_a["image"]["src"] = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg=="
    img_b = _click_info("请点击正对着你的数字")
    img_b["image"]["src"] = "data:image/png;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"

    client = _FakeClient([img_a, img_b, img_b, {"present": False}])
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
    # 第 1 轮检测到图片变化跳过误点，仅第 2 轮点击一次（3 个鼠标事件）
    assert len(client.cdp_events) == 3


async def test_slider_retry_strategy_skips_redundant_refresh_and_alternates_modes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证滑块重试策略：自动换图时跳过重复点击刷新、未换图时轮询等待刷新、支持可配置次数与策略轮换。"""
    import pdd_aftersale.scraper.captcha as captcha_mod
    from pdd_aftersale.browser.slider import TrackPoint

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(captcha_mod.asyncio, "sleep", fake_sleep)

    def _slider(bg_b64: str) -> dict[str, Any]:
        return {
            "present": True,
            "kind": "pdd_slider",
            "bg": {
                "src": f"data:image/png;base64,{bg_b64}",
                "x": 100.0,
                "y": 200.0,
                "width": 280.0,
                "height": 140.0,
            },
            "sliderImg": {
                "src": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg==",
                "x": 108.0,
                "y": 270.0,
                "width": 48.0,
                "height": 48.0,
            },
            "handleRect": {"x": 100.0, "y": 360.0, "width": 40.0, "height": 40.0},
            "refreshRect": {"x": 350.0, "y": 345.0, "width": 20.0, "height": 20.0},
            "boxText": "请向右滑块完成拼图",
        }

    class _RecordingSliderClient(_FakeClient):
        def __init__(self, click_detections: list[dict[str, Any]], slider_detections: list[dict[str, Any]]) -> None:
            super().__init__(click_detections, slider_detections)
            self.drag_calls: list[dict[str, Any]] = []

        async def drag_slider(self, **kwargs: Any) -> dict[str, Any]:
            self.drag_calls.append(kwargs)
            return {"ok": True}

    class _RecordingSliderSolver:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def match_offset(self, **kwargs: Any) -> float:
            self.calls.append(kwargs)
            return 140.0

        def build_human_track(self, start_x: float, start_y: float, distance_x: float) -> list[TrackPoint]:
            return [TrackPoint(x=start_x + distance_x, y=start_y, delay_ms=10)]

    bg1 = "iVBORw0KGgoAAAANSUhEUg=="
    bg2 = "R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
    bg3 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="

    # 场景过程（slider_max_attempts=6）：
    # Attempt 1 (bg1): 拖动后页面已自动换图成 bg2 -> 不点击刷新按钮
    # Attempt 2 (bg2): 拖动后仍是 bg2 -> 点击刷新按钮 -> 轮询 1 仍是 bg2 -> 轮询 2 变成 bg3
    # Attempt 3 (bg3): 拖动后仍是 bg3 -> 自动换图成 bg1（测试 strategy 轮换到第 4 次 canny）
    # Attempt 4 (bg1): 拖动后通过（弹窗消失）
    client = _RecordingSliderClient(
        click_detections=[{"present": False} for _ in range(15)],
        slider_detections=[
            _slider(bg1),  # handle_if_present 初始检测
            _slider(bg2),  # Attempt 1 拖动后复检 -> 自动换图为 bg2（不点刷新）
            _slider(bg2),  # Attempt 2 拖动后复检 -> 仍是 bg2（点刷新）
            _slider(bg2),  # Attempt 2 刷新轮询 1 -> 仍是 bg2，继续等
            _slider(bg3),  # Attempt 2 刷新轮询 2 -> 换图为 bg3，跳出轮询
            _slider(bg1),  # Attempt 3 拖动后复检 -> 自动换图为 bg1
            {"present": False},  # Attempt 4 拖动后复检 -> 消失
            {"present": False},  # 延迟轮询 1
            {"present": False},  # 延迟轮询 2
            {"present": False},  # 延迟轮询 3 -> 通过
        ],
    )
    solver = _RecordingSliderSolver()
    settings = Settings(SLIDER_MAX_ATTEMPTS=8)
    handler = CaptchaHandler(
        solver=solver,  # type: ignore[arg-type]
        settings=settings,
        screenshot_dir=tmp_path,
        debug=True,
    )
    assert handler._slider_max_attempts == 8

    ok = await handler.handle_if_present(client, "space", "p1", "test_slider")  # type: ignore[arg-type]
    assert ok is True
    assert len(client.drag_calls) == 4
    # 仅 Attempt 2 未自动换图时点了 1 次刷新按钮（3 个 CDP 鼠标事件）
    assert len(client.cdp_events) == 3
    # 验证策略轮换（1~3 为 auto，第 4 次切换为 canny）且传入了完整 DOM 几何参数
    assert [c["strategy"] for c in solver.calls] == ["auto", "auto", "auto", "canny"]
    assert solver.calls[0]["slider_y_offset_css"] == pytest.approx(70.0)
    assert solver.calls[0]["rendered_bg_height"] == pytest.approx(140.0)
    assert solver.calls[0]["slider_x_offset_css"] == pytest.approx(8.0)





