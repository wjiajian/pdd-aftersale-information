"""基础模块单元测试：滑块识别与轨迹、SSH 严格公钥校验、飞书告警去重与签名。"""

from __future__ import annotations

import io
from pathlib import Path

import asyncssh
import pytest
from PIL import Image, ImageDraw

from pdd_aftersale.browser.slider import SliderSolver
from pdd_aftersale.config import Settings, ShopConfig
from pdd_aftersale.db.repository import ScrapedAftersaleData
from pdd_aftersale.db.tunnel import _load_trusted_host_keys
from pdd_aftersale.notify.feishu import FeishuNotifier
from pdd_aftersale.scraper.pdd_pages import (
    PageElementCheckError,
    PddShopScraper,
    SilentRateLimitError,
    clean_aftersale_text,
    filter_aftersale_images,
    parse_aftersale_ssr_html,
    parse_aftersale_tab_dom_payload,
    parse_hover_codes,
)


def _make_synthetic_slider_pair(gap_x: int = 135) -> tuple[bytes, bytes]:
    """构造带明显独特拼图轮廓的滑块图与背景缺口图，验证 ddddocr.slide_match 精度。"""
    bg = Image.new("RGB", (320, 160), (240, 244, 248))
    draw = ImageDraw.Draw(bg)

    gap_y = 48
    # 独特拼图多边形（带凸耳）
    poly_rel = [
        (0, 10),
        (16, 10),
        (20, 0),
        (32, 0),
        (36, 10),
        (48, 10),
        (48, 22),
        (56, 26),
        (56, 38),
        (48, 42),
        (48, 54),
        (0, 54),
    ]
    poly_bg = [(gap_x + x, gap_y + y) for x, y in poly_rel]
    draw.polygon(poly_bg, fill=(45, 50, 60), outline=(10, 10, 10))

    slider = Image.new("RGB", (58, 56), (240, 244, 248))
    s_draw = ImageDraw.Draw(slider)
    s_draw.polygon(poly_rel, fill=(45, 50, 60), outline=(10, 10, 10))

    bg_buf = io.BytesIO()
    bg.save(bg_buf, format="PNG")
    slider_buf = io.BytesIO()
    slider.save(slider_buf, format="PNG")
    return slider_buf.getvalue(), bg_buf.getvalue()


def test_slider_solver_match_and_track() -> None:
    solver = SliderSolver()
    slider_bytes, bg_bytes = _make_synthetic_slider_pair(gap_x=135)

    offset_raw = solver.match_offset(slider_bytes, bg_bytes, simple_target=True)
    assert 120 <= offset_raw <= 150

    # 验证 CSS 缩放换算（自然宽 320px，页面渲染宽 160px -> 偏移减半）
    offset_css = solver.match_offset(
        slider_bytes, bg_bytes, rendered_bg_width=160.0, simple_target=True
    )
    assert abs(offset_css - offset_raw * 0.5) < 0.01

    track = solver.build_human_track(start_x=20.0, start_y=50.0, distance_x=offset_css)
    assert len(track) >= 18
    assert abs(track[-1].x - (20.0 + offset_css)) < 0.5
    assert all(pt.delay_ms >= 8 for pt in track)


def _make_pdd_dual_notch_rgba_pair(
    *,
    bg_size: tuple[int, int] = (320, 160),
    real_gap: tuple[int, int] = (148, 86),
    decoy_gap: tuple[int, int] = (232, 22),
    vertical_strip: bool = False,
    add_low_alpha_noise: bool = False,
    slider_scale: float = 1.0,
) -> tuple[bytes, bytes, tuple[int, int]]:
    """构造贴近拼多多真实双缺口的 RGBA 滑块与带自然纹理+异高度假缺口+左侧强干扰的背景图。"""
    import numpy as np

    w, h = bg_size
    rng = np.random.default_rng(42)
    # 模拟自然风景渐变 + 中频纹理（森林/波浪）
    yy, xx = np.mgrid[0:h, 0:w]
    base = np.stack(
        [
            np.clip(75 + (yy / h) * 110 + 18 * np.sin(xx / 11.0), 0, 255),
            np.clip(115 + (xx / w) * 65 + 16 * np.cos(yy / 9.0), 0, 255),
            np.clip(95 + ((w - xx) / w) * 90 + 14 * np.sin((xx + yy) / 13.0), 0, 255),
        ],
        axis=-1,
    )
    noise = rng.integers(-12, 13, size=(h, w, 3))
    bg_arr = np.clip(base + noise, 0, 255).astype(np.uint8)
    bg = Image.fromarray(bg_arr, mode="RGB")

    # 独特拼图轮廓（带顶部凸耳和右侧凸耳）
    piece_w, piece_h = 56, 56
    poly = [
        (4, 12),
        (18, 12),
        (22, 2),
        (34, 2),
        (38, 12),
        (46, 12),
        (46, 22),
        (54, 26),
        (54, 38),
        (46, 42),
        (46, 52),
        (4, 52),
    ]
    mask = Image.new("L", (piece_w, piece_h), 0)
    ImageDraw.Draw(mask).polygon(poly, fill=255)

    # 先从背景真缺口位置裁出原图做成滑块拼图块（带白色描边模拟真实拼块）
    rx, ry = real_gap
    cutout_rgb = bg.crop((rx, ry, rx + piece_w, ry + piece_h))
    cutout_rgba = cutout_rgb.convert("RGBA")
    cutout_rgba.putalpha(mask)

    # 在背景上绘制左侧强边缘干扰（模拟容易导致 offset=11px 误匹配的左侧噪块）
    bg_draw = ImageDraw.Draw(bg)
    bg_draw.rectangle((10, ry + 4, 48, ry + 48), outline=(255, 255, 255), width=2)

    # 在背景真缺口处叠加半透明暗罩 + 亮边轮廓
    bg_rgba = bg.convert("RGBA")
    dark_patch = Image.new("RGBA", (piece_w, piece_h), (0, 0, 0, 0))
    ImageDraw.Draw(dark_patch).polygon(poly, fill=(10, 10, 10, 145), outline=(245, 245, 245, 235))
    bg_rgba.alpha_composite(dark_patch, dest=(rx, ry))

    # 在不同高度绘制拼多多式右上角假缺口干扰（更亮、反差也很强）
    dx, dy = decoy_gap
    decoy_patch = Image.new("RGBA", (piece_w, piece_h), (0, 0, 0, 0))
    ImageDraw.Draw(decoy_patch).polygon(poly, fill=(20, 20, 20, 175), outline=(255, 255, 255, 255))
    bg_rgba.alpha_composite(decoy_patch, dest=(dx, dy))

    if vertical_strip:
        slider_img = Image.new("RGBA", (piece_w + 8, h), (0, 0, 0, 0))
        slider_img.paste(cutout_rgba, (4, ry), cutout_rgba)
        if add_low_alpha_noise:
            # 模拟 1~10 的微弱透明边缘噪点，测试阈值裁剪不被破坏
            slider_img.putpixel((0, 0), (0, 0, 0, 5))
            slider_img.putpixel((piece_w + 7, h - 1), (0, 0, 0, 8))
    else:
        slider_img = cutout_rgba
        if slider_scale != 1.0:
            slider_img = slider_img.resize(
                (int(round(piece_w * slider_scale)), int(round(piece_h * slider_scale))),
                Image.Resampling.LANCZOS,
            )

    bg_buf = io.BytesIO()
    bg_rgba.convert("RGB").save(bg_buf, format="PNG")
    s_buf = io.BytesIO()
    slider_img.save(s_buf, format="PNG")
    return s_buf.getvalue(), bg_buf.getvalue(), (piece_w, piece_h)


def test_slider_solver_dual_notch_y_band_and_scale_alignment() -> None:
    """验证 Alpha 轮廓+精确 Y 条带+左侧禁区可稳定排除拼多多异高度假缺口与最左侧误匹配。"""
    solver = SliderSolver()

    # 1. 小图 CSS 定位滑块（非整高竖条）+ 异高度假缺口 + 左侧干扰框
    slider_bytes, bg_bytes, (pw, ph) = _make_pdd_dual_notch_rgba_pair(
        real_gap=(148, 86), decoy_gap=(232, 22), vertical_strip=False
    )
    offset_css = solver.match_offset(
        slider_bytes=slider_bytes,
        background_bytes=bg_bytes,
        rendered_bg_width=280.0,
        rendered_bg_height=140.0,
        rendered_slider_width=pw * (280.0 / 320.0),
        rendered_slider_height=ph * (140.0 / 160.0),
        slider_x_offset_css=8.0,
        slider_y_offset_css=86.0 * (140.0 / 160.0),
        strategy="auto",
    )
    expected_css = 148.0 * (280.0 / 320.0)
    assert abs(offset_css - expected_css) <= 3.5

    # 2. 整高透明竖条滑块 + 微弱 alpha 噪点 + 双缺口干扰
    strip_bytes, bg_bytes2, _ = _make_pdd_dual_notch_rgba_pair(
        real_gap=(162, 78),
        decoy_gap=(228, 16),
        vertical_strip=True,
        add_low_alpha_noise=True,
    )
    # 竖条内 piece 粘贴在 x=4（crop_left=4），有效右移自然像素应接近 162 - 4 = 158
    offset_nat = solver.match_offset(strip_bytes, bg_bytes2, strategy="auto")
    assert abs(offset_nat - (162.0 - 4.0)) <= 4.0

    # 3. 滑块与背景自然分辨率缩放比不一致（滑块 0.5x 自然尺寸，DOM 渲染尺寸正常）
    half_slider_bytes, bg_bytes3, (pw3, ph3) = _make_pdd_dual_notch_rgba_pair(
        real_gap=(174, 80), decoy_gap=(230, 18), vertical_strip=False, slider_scale=0.5
    )
    offset_rescaled = solver.match_offset(
        slider_bytes=half_slider_bytes,
        background_bytes=bg_bytes3,
        rendered_bg_width=320.0,
        rendered_bg_height=160.0,
        rendered_slider_width=float(pw3),
        rendered_slider_height=float(ph3),
        slider_x_offset_css=6.0,
        slider_y_offset_css=80.0,
        strategy="auto",
    )
    assert abs(offset_rescaled - 174.0) <= 4.0


def test_ssh_known_hosts_strict_verification(tmp_path: Path) -> None:
    key = asyncssh.generate_private_key("ssh-ed25519")
    pub_line = key.export_public_key().decode("ascii").strip()
    kh_file = tmp_path / "known_hosts"
    kh_file.write_text(f"14.103.52.197 {pub_line}\n", encoding="utf-8")

    # 匹配的主机与 ssh-ed25519 密钥应成功加载
    matched = _load_trusted_host_keys(str(kh_file), "14.103.52.197", 22, "ssh-ed25519")
    assert len(matched) == 1
    assert matched[0].get_algorithm() == "ssh-ed25519"

    # 未信任主机必须直接报错拒绝
    with pytest.raises(RuntimeError, match="受信任公钥"):
        _load_trusted_host_keys(str(kh_file), "1.2.3.4", 22, "ssh-ed25519")

    # 密钥算法不匹配必须报错拒绝
    with pytest.raises(RuntimeError, match="受信任公钥"):
        _load_trusted_host_keys(str(kh_file), "14.103.52.197", 22, "ssh-rsa")


@pytest.mark.asyncio
async def test_feishu_sign_and_dedup(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(
        FEISHU_WEBHOOK_URL="https://open.feishu.cn/open-apis/bot/v2/hook/test",
        FEISHU_WEBHOOK_SECRET="secret_key",
        FEISHU_ALERT_ENABLED=True,
    )
    notifier = FeishuNotifier(settings)
    sig = notifier._build_sign(1700000000)
    assert isinstance(sig, str) and len(sig) > 20

    sent_payloads: list[dict] = []

    class DummyResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"code": 0}

    class DummyClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            pass

        async def post(self, url: str, json: dict):
            sent_payloads.append(json)
            return DummyResp()

    monkeypatch.setattr("pdd_aftersale.notify.feishu.httpx.AsyncClient", DummyClient)

    ok1 = await notifier.send_alert("登录失效", "店铺1需要扫码", dedup_key="shop_01:login")
    ok2 = await notifier.send_alert("登录失效", "店铺1需要扫码", dedup_key="shop_01:login")
    assert ok1 is True
    assert ok2 is False
    assert len(sent_payloads) == 1
    assert "sign" in sent_payloads[0]


def test_pdd_parsers_and_json_image_serialization() -> None:
    sku, item = parse_hover_codes("规格编码:\n6941716598136 \n商品编码:\nKQ25115")
    assert sku == "6941716598136"
    assert item == "KQ25115"

    # 验证多货号套装（中间含空格）不会被截断
    sku2, item2 = parse_hover_codes("规格编码:\nKK202500961 \n商品编码:\nKQ25087 KQ25124 KQ25125")
    assert sku2 == "KK202500961"
    assert item2 == "KQ25087 KQ25124 KQ25125"

    assert clean_aftersale_text("  不想要了 ") == "不想要了"
    assert clean_aftersale_text("-") == ""
    assert clean_aftersale_text(None) == ""

    imgs = filter_aftersale_images(
        [
            "https://t16img.yangkeduo.com/mms_static/5b7b192fb92926866c53d97ba8cce446.png",
            "https://funimg.pddpic.com/chat_msg/4d0d6bba-7fae-4f58-a8b2-e868e9b298ae.png.slim.png",
            "https://img.pddpic.com/aftersale/proof1.jpg",
            "https://img.pddpic.com/aftersale/proof1.jpg",
            "https://img.pddpic.com/aftersale/chat2.png",
            "https://img.pddpic.com/mms-goods-image/2026-01-06/goods.jpeg",
        ]
    )
    assert imgs == [
        "https://img.pddpic.com/aftersale/proof1.jpg",
        "https://img.pddpic.com/aftersale/chat2.png",
    ]

    data = ScrapedAftersaleData(
        aftersale_information="质量不好",
        aftersale_images=imgs,
        product_name="测试商品",
        product_id=sku,
        item_id=item,
    )
    assert data.aftersale_image_json == '["https://img.pddpic.com/aftersale/proof1.jpg", "https://img.pddpic.com/aftersale/chat2.png"]'


def test_parse_aftersale_ssr_html() -> None:
    import json

    sample_next_data = {
        "props": {
            "pageProps": {
                "mmsNodeData": {
                    "aftersaleDetail": {
                        "id": 24530674908242,
                        "orderSn": "261128-120858908172370",
                        "goodsName": "KK树青少年软壳裤",
                        "questionRemarks": "今天第一次穿 起球太严重了",
                        "images": ["https://pfs.pinduoduo.com/aftersales-media-private/a.jpeg"],
                        "afterSalesFlows": [
                            {
                                "operateType": 0,
                                "operatorRole": 1,
                                "images": ["https://pfs.pinduoduo.com/aftersales-media-private/a.jpeg"],
                                "info": {"问题描述为": "今天第一次穿 起球太严重了"},
                            }
                        ],
                    },
                    "aftersaleImages": {
                        "chatImages": ["https://chat-img.pddugc.com/chat-pic-mall-user-v1/b.jpeg"],
                        "afsApplyImages": None,
                        "flowImages": None,
                    },
                }
            }
        }
    }
    html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(sample_next_data, ensure_ascii=False)}</script></html>'
    res = parse_aftersale_ssr_html(
        html,
        expected_aftersale_id="24530674908242",
        expected_order_id="261128-120858908172370",
    )
    assert res.found is True
    assert res.aftersale_information == "今天第一次穿 起球太严重了"
    assert res.goods_name == "KK树青少年软壳裤"
    assert res.aftersale_images == [
        "https://pfs.pinduoduo.com/aftersales-media-private/a.jpeg",
        "https://chat-img.pddugc.com/chat-pic-mall-user-v1/b.jpeg",
    ]

    # 单号不匹配必须直接抛 PageElementCheckError（拒绝静默串单）
    with pytest.raises(PageElementCheckError, match="单号校验不匹配"):
        parse_aftersale_ssr_html(html, expected_aftersale_id="999999999")

    # 缺失 __NEXT_DATA__ 必须直接抛异常
    with pytest.raises(PageElementCheckError, match="__NEXT_DATA__"):
        parse_aftersale_ssr_html("<html><body>captcha</body></html>")


@pytest.mark.asyncio
async def test_feishu_force_disable_for_debug_mode() -> None:
    settings = Settings(
        FEISHU_WEBHOOK_URL="https://open.feishu.cn/open-apis/bot/v2/hook/test",
        FEISHU_WEBHOOK_SECRET="secret_key",
        FEISHU_ALERT_ENABLED=True,
    )
    notifier = FeishuNotifier(settings, force_disable=True)
    assert notifier.enabled is False
    assert await notifier.send_alert("测试", "debug模式不应发送") is False
    assert await notifier.send_daily_summary(["summary"]) is False


@pytest.mark.asyncio
async def test_sku_cache_hit_skips_order_page_query() -> None:
    shop = ShopConfig(shop_id="663599807", shop_name="官方店", profile_id="Profile 2")
    scraper = PddShopScraper(
        client=None,  # type: ignore[arg-type]
        shop=shop,
        initial_sku_cache={
            ("809282147664", "兔兔奶糖,M码"): ("KK树儿童帽子", "6941716598136", "KQ25115")
        },
    )
    # 命中预加载 SKU 缓存时，完全不调用 client 浏览器订单查询
    res = await scraper.fetch_order_product_info(
        order_id="261216-000000000000001",
        goods_id="809282147664",
        sku_info="兔兔奶糖,M码",
    )
    assert res.product_name == "KK树儿童帽子"
    assert res.product_id == "6941716598136"
    assert res.item_id == "KQ25115"
    assert scraper.sku_cache_hits == 1
    assert scraper.order_page_queries == 0


@pytest.mark.asyncio
async def test_silent_rate_limit_backoff_and_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from datetime import date

    from pdd_aftersale.db.repository import AftersaleTaskRow
    from pdd_aftersale.scraper import runner
    from pdd_aftersale.scraper.pdd_pages import SilentRateLimitError

    settings = Settings(
        SCRAPE_DELAY_MIN=0.0,
        SCRAPE_DELAY_MAX=0.0,
        BATCH_COOLDOWN_EVERY=0,
        RATE_LIMIT_BACKOFF_SCHEDULE="10,20",
        FEISHU_ALERT_ENABLED=False,
    )
    assert settings.parse_rate_limit_backoff_schedule() == [10.0, 20.0]

    slept: list[float] = []

    async def fake_sleep(sec: float) -> None:
        slept.append(sec)

    monkeypatch.setattr(runner.asyncio, "sleep", fake_sleep)

    class DummyBridge:
        def __init__(self, *a, **kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a) -> None:
            pass

    attempts_by_row: dict[int, int] = {}

    class DummyScraper:
        def __init__(self, *a, **kw) -> None:
            self.shop = kw["shop"]
            self.sku_cache_hits = 0
            self.order_page_queries = 0

        async def open(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def scrape_row(self, row: AftersaleTaskRow) -> ScrapedAftersaleData:
            cnt = attempts_by_row.get(row.row_id, 0) + 1
            attempts_by_row[row.row_id] = cnt
            # 第一条第 1 次触发静默频控，冷却后第 2 次恢复正常；第二条正常
            if row.row_id == 1 and cnt == 1:
                raise SilentRateLimitError("rate limited")
            return ScrapedAftersaleData(
                aftersale_information="ok",
                aftersale_images=[],
                product_name="商品",
                product_id="SKU1",
                item_id="KQ1",
            )

    updated_rows: list[int] = []

    class DummyRepo:
        async def load_sku_cache_for_shop(self, shop_id: str) -> dict:
            return {}

        async def update_scraped_result(self, row_id: int, data: ScrapedAftersaleData) -> int:
            updated_rows.append(row_id)
            return 1

    monkeypatch.setattr(runner, "EgoBridgeClient", DummyBridge)
    monkeypatch.setattr(runner, "PddShopScraper", DummyScraper)

    shop = ShopConfig(shop_id="663599807", shop_name="官方店", profile_id="Profile 2")
    rows = [
        AftersaleTaskRow(1, date(2026, 12, 16), "663599807", "官方店", "as1", "ord1"),
        AftersaleTaskRow(2, date(2026, 12, 16), "663599807", "官方店", "as2", "ord2"),
    ]
    stats = await runner._run_single_shop(
        shop=shop,
        rows=rows,
        repo=DummyRepo(),  # type: ignore[arg-type]
        notifier=FeishuNotifier(settings, force_disable=True),
        captcha_handler=None,  # type: ignore[arg-type]
        settings=settings,
        dry_run=False,
        debug=True,
        sem=asyncio.Semaphore(1),
        init_lock=asyncio.Lock(),
    )
    assert stats.succeeded == 2
    assert stats.failed == 0
    assert stats.rate_limit_waits == 1
    assert stats.aborted_reason is None
    assert updated_rows == [1, 2]
    assert any(10.0 <= s <= 11.1 for s in slept)


def test_settings_debug_switch_and_cli_merge(monkeypatch: pytest.MonkeyPatch) -> None:
    import pdd_aftersale.cli as cli_mod

    monkeypatch.setenv("DEBUG", "true")
    assert Settings().debug is True

    monkeypatch.setenv("DEBUG", "false")
    assert Settings().debug is False

    # 验证未传 --debug 时，环境变量 DEBUG=true 同样能激活 CLI debug 模式
    captured: dict[str, bool] = {}

    async def fake_cmd_run(settings: Settings, **kwargs) -> int:
        captured["debug"] = bool(kwargs.get("debug"))
        return 0

    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setattr(cli_mod, "_setup_logging", lambda settings, debug=False: captured.setdefault("log_debug", debug))
    monkeypatch.setattr(cli_mod, "_cmd_run", fake_cmd_run)
    rc = cli_mod.main(["run", "--dry-run"])
    assert rc == 0
    assert captured == {"log_debug": True, "debug": True}


@pytest.mark.asyncio
async def test_click_query_button_recovers_from_overlay_intercept() -> None:
    """模拟「新消息」浮层遮挡查询按钮：先清理浮层重试 click，仍被挡则回退 DOM click。"""
    shop = ShopConfig(shop_id="663599807", shop_name="官方店", profile_id="Profile 2")

    class _StubCaptcha:
        def __init__(self) -> None:
            self.checks = 0

        async def handle_if_present(self, *args, **kwargs) -> bool:
            self.checks += 1
            return False

    class _OverlayClient:
        def __init__(self, fail_times: int) -> None:
            self.fail_times = fail_times
            self.click_calls = 0
            self.eval_scripts: list[str] = []

        async def click(self, space: str, selector: str, page: str = "p1", options=None) -> dict:
            self.click_calls += 1
            if self.click_calls <= self.fail_times:
                raise RuntimeError(
                    'page.click timed out after 3008ms: Locator css=button:has-text("查询") >> nth=0 '
                    "matched 1 elements, but none can receive input; <div> intercepts pointer events"
                )
            return {"ok": True}

        async def evaluate(self, space: str, expression: str, arg=None, page: str = "p1"):
            self.eval_scripts.append(expression)
            if "new_message_notice" in expression:
                return {"clearedCount": 1, "cleared": [{"reason": "new_message_notice"}]}
            if "btn.click()" in expression:
                return True
            return None

    # 场景 1：首次被遮挡 -> 校验验证码 + 清理浮层 -> 二次 click 成功
    c1 = _OverlayClient(fail_times=1)
    cap1 = _StubCaptcha()
    scraper1 = PddShopScraper(client=c1, shop=shop, captcha_handler=cap1)  # type: ignore[arg-type]
    await scraper1._click_query_button("261216-0001")
    assert c1.click_calls == 2
    assert cap1.checks == 1
    assert any("new_message_notice" in s for s in c1.eval_scripts)
    assert not any("btn.click()" in s for s in c1.eval_scripts)

    # 场景 2：清理后仍被遮挡 -> 再次核查验证码并回退 DOM btn.click()
    c2 = _OverlayClient(fail_times=2)
    cap2 = _StubCaptcha()
    scraper2 = PddShopScraper(client=c2, shop=shop, captcha_handler=cap2)  # type: ignore[arg-type]
    await scraper2._click_query_button("261216-0002")
    assert c2.click_calls == 2
    assert cap2.checks == 2
    assert any("btn.click()" in s for s in c2.eval_scripts)

    # 场景 3：非遮挡类异常应原样抛出，不误吞
    class _OtherErrClient(_OverlayClient):
        async def click(self, space: str, selector: str, page: str = "p1", options=None) -> dict:
            raise RuntimeError("Target closed")

    scraper3 = PddShopScraper(client=_OtherErrClient(0), shop=shop, captcha_handler=_StubCaptcha())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="Target closed"):
        await scraper3._click_query_button("261216-0003")


def test_parse_aftersale_tab_dom_payload_strict_checks() -> None:
    res = parse_aftersale_tab_dom_payload(
        {
            "ready": True,
            "aftersaleType": "仅退款",
            "aftersaleId": "24613264432898",
            "hasExpectedId": True,
            "orderId": "261212-614025193800282",
            "explanation": "尺码不合适",
            "images": [
                "https://t16img.yangkeduo.com/mms_static/icon.png",
                "https://pfs.pinduoduo.com/aftersales-media-private/proof.jpeg",
            ],
            "goodsName": "KK树儿童帽子",
        },
        expected_aftersale_id="24613264432898",
        expected_order_id="261212-614025193800282",
    )
    assert res.aftersale_information == "尺码不合适"
    assert res.aftersale_images == ["https://pfs.pinduoduo.com/aftersales-media-private/proof.jpeg"]
    assert res.goods_name == "KK树儿童帽子"

    # 未就绪或单号不匹配必须严格报错，绝不静默写空
    with pytest.raises(PageElementCheckError, match="未渲染完成"):
        parse_aftersale_tab_dom_payload({"ready": False}, "24613264432898")
    with pytest.raises(PageElementCheckError, match="单号校验不匹配"):
        parse_aftersale_tab_dom_payload(
            {"ready": True, "aftersaleId": "999999999", "hasExpectedId": False},
            "24613264432898",
        )
    with pytest.raises(PageElementCheckError, match="订单号校验不匹配"):
        parse_aftersale_tab_dom_payload(
            {
                "ready": True,
                "aftersaleId": "24613264432898",
                "hasExpectedId": True,
                "orderId": "261212-000000000000000",
            },
            "24613264432898",
            "261212-614025193800282",
        )


@pytest.mark.asyncio
async def test_fetch_aftersale_detail_csr_fallback_avoids_false_rate_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 SSR page_fetch 返回空 aftersaleDetail 时，临时页正常渲染不再误报静默频控。"""
    import json
    import pdd_aftersale.scraper.pdd_pages as pages_mod

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(pages_mod.asyncio, "sleep", fake_sleep)

    shop = ShopConfig(shop_id="663599807", shop_name="官方店", profile_id="Profile 2")
    empty_ssr_html = (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        '{"props":{"pageProps":{"mmsNodeData":{"aftersaleDetail":null}}}}'
        "</script></html>"
    )
    full_mms_node = {
        "aftersaleDetail": {
            "id": 24613264432898,
            "orderSn": "261212-614025193800282",
            "goodsName": "苹果圆圆,XS",
            "questionRemarks": "不想买了",
            "images": ["https://pfs.pinduoduo.com/aftersales-media-private/a.jpeg"],
        },
        "aftersaleImages": {"chatImages": []},
    }
    full_ssr_html = (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps({'props': {'pageProps': {'mmsNodeData': full_mms_node}}}, ensure_ascii=False)}"
        "</script></html>"
    )

    class _NoCaptcha:
        async def handle_if_present(self, *args, **kwargs) -> bool:
            return False

    class _TabClient:
        def __init__(self, fetch_bodies: list[str], tab_ready: bool, tab_extract: dict | None) -> None:
            self._fetch_bodies = list(fetch_bodies)
            self._tab_ready = tab_ready
            self._tab_extract = tab_extract
            self.fetch_calls = 0
            self.closed_pages: list[str] = []

        async def page_fetch(self, space: str, path: str, options=None, page: str = "p1") -> dict:
            self.fetch_calls += 1
            body = self._fetch_bodies.pop(0) if self._fetch_bodies else empty_ssr_html
            return {"status": 200, "url": f"https://mms.pinduoduo.com{path}", "body": body}

        async def new_page(self, space: str) -> dict:
            return {"label": "p2"}

        async def goto(self, space: str, url: str, page: str = "p1", options=None) -> dict:
            return {"url": url}

        async def url(self, space: str, page: str = "p1") -> str:
            return "https://mms.pinduoduo.com/aftersales-ssr/detail?id=24613264432898"

        async def evaluate(self, space: str, expression: str, arg=None, page: str = "p1"):
            if "findInFiber" in expression:
                return self._tab_extract
            return self._tab_ready

        async def close_page(self, space: str, page: str) -> dict:
            self.closed_pages.append(page)
            return {"ok": True}

        async def minimize_window(self, space: str, page: str = "p1") -> dict:
            return {"ok": True}

    # 场景 1：临时页通过 React Fiber 直接提取到结构化数据 -> 直接返回，无需二次 fetch，不报静默频控
    c1 = _TabClient(
        fetch_bodies=[empty_ssr_html],
        tab_ready=True,
        tab_extract={"source": "react_fiber", "mmsNode": full_mms_node},
    )
    s1 = PddShopScraper(client=c1, shop=shop, captcha_handler=_NoCaptcha(), debug=True)  # type: ignore[arg-type]
    r1 = await s1.fetch_aftersale_detail("24613264432898", "261212-614025193800282")
    assert r1.aftersale_information == "不想买了"
    assert r1.aftersale_images == ["https://pfs.pinduoduo.com/aftersales-media-private/a.jpeg"]
    assert c1.fetch_calls == 1
    assert c1.closed_pages == ["p2"]

    # 场景 2：两次 SSR fetch 均降级为空，但临时页 CSR 正常渲染（如「仅退款」DOM）-> 回退使用 DOM 兜底结果
    c2 = _TabClient(
        fetch_bodies=[empty_ssr_html, empty_ssr_html],
        tab_ready=True,
        tab_extract={
            "source": "dom",
            "dom": {
                "ready": True,
                "aftersaleType": "仅退款",
                "aftersaleId": "24613264432898",
                "hasExpectedId": True,
                "orderId": "261212-614025193800282",
                "explanation": "拍错了",
                "images": ["https://chat-img.pddugc.com/chat-pic-mall-user-v1/c.jpeg"],
                "goodsName": "",
            },
        },
    )
    s2 = PddShopScraper(client=c2, shop=shop, captcha_handler=_NoCaptcha(), debug=True)  # type: ignore[arg-type]
    r2 = await s2.fetch_aftersale_detail("24613264432898", "261212-614025193800282")
    assert r2.aftersale_information == "拍错了"
    assert r2.aftersale_images == ["https://chat-img.pddugc.com/chat-pic-mall-user-v1/c.jpeg"]
    assert c2.fetch_calls == 2

    # 场景 3：二次 SSR fetch 恢复正常时优先使用精确 SSR JSON
    c3 = _TabClient(
        fetch_bodies=[empty_ssr_html, full_ssr_html],
        tab_ready=True,
        tab_extract={"source": "dom", "dom": {"ready": True, "aftersaleId": "24613264432898", "hasExpectedId": True, "explanation": "", "images": []}},
    )
    s3 = PddShopScraper(client=c3, shop=shop, captcha_handler=_NoCaptcha(), debug=True)  # type: ignore[arg-type]
    r3 = await s3.fetch_aftersale_detail("24613264432898", "261212-614025193800282")
    assert r3.aftersale_information == "不想买了"
    assert c3.fetch_calls == 2

    # 场景 4：临时页既无验证码也未渲染完成（真正静默频控）-> 仍正确抛出 SilentRateLimitError
    now_holder = [0.0]

    def fake_monotonic() -> float:
        now_holder[0] += 5.0
        return now_holder[0]

    monkeypatch.setattr(pages_mod.time, "monotonic", fake_monotonic)
    c4 = _TabClient(fetch_bodies=[empty_ssr_html], tab_ready=False, tab_extract=None)
    s4 = PddShopScraper(client=c4, shop=shop, captcha_handler=_NoCaptcha(), debug=True)  # type: ignore[arg-type]
    with pytest.raises(SilentRateLimitError):
        await s4.fetch_aftersale_detail("24613264432898", "261212-614025193800282")


@pytest.mark.asyncio
async def test_scraped_data_empty_values_remain_null_and_pending_query() -> None:
    """售后内容或图片为空时保持 None(NULL)，不写空格或空列表；未抓取查询不因二者为 NULL 重复抓取。"""
    from datetime import date

    from pdd_aftersale.db.repository import AftersaleRepository

    empty_data = ScrapedAftersaleData(
        aftersale_information="   ",
        aftersale_images=["", "  "],
        product_name="测试商品",
        product_id="SKU001",
        item_id="KQ001",
    )
    assert empty_data.aftersale_information is None
    assert empty_data.aftersale_image_json is None

    empty_data2 = ScrapedAftersaleData(
        aftersale_information="",
        aftersale_images=[],
        product_name="测试商品",
        product_id="SKU001",
        item_id="KQ001",
    )
    assert empty_data2.aftersale_information is None
    assert empty_data2.aftersale_image_json is None

    filled_data = ScrapedAftersaleData(
        aftersale_information="  尺码偏小  ",
        aftersale_images=[" https://img.pddpic.com/a.jpg "],
        product_name="测试商品",
        product_id="SKU001",
        item_id="KQ001",
    )
    assert filled_data.aftersale_information == "尺码偏小"
    assert filled_data.aftersale_image_json == '["https://img.pddpic.com/a.jpg"]'

    executed: list[tuple[str, dict]] = []

    class _FakeResult:
        rowcount = 1

        def mappings(self):
            return self

        def all(self):
            return []

    class _FakeConn:
        def execute(self, stmt, params=None):
            executed.append((str(stmt), dict(params or {})))
            return _FakeResult()

    class _FakeDB:
        async def run_in_tx(self, fn):
            return fn(_FakeConn())

    repo = AftersaleRepository(db=_FakeDB(), settings=Settings())  # type: ignore[arg-type]
    await repo.update_scraped_result(101, empty_data)
    update_sql, update_params = executed[-1]
    assert "UPDATE" in update_sql
    assert update_params["aftersale_information"] is None
    assert update_params["aftersale_image"] is None

    await repo.fetch_pending_for_shop("663599807", target_date=date(2026, 12, 16), include_filled=False)
    select_sql, _ = executed[-1]
    assert "product_name IS NULL" in select_sql
    assert "product_id IS NULL" in select_sql
    assert "item_id IS NULL" in select_sql
    assert "aftersale_information IS NULL" not in select_sql
    assert "aftersale_image IS NULL" not in select_sql


@pytest.mark.asyncio
async def test_production_mode_logs_every_100_rows_per_shop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正式运行模式下单店铺每 100 条仅输出一次进度日志，不逐条刷屏也不输出批次冷却日志。"""
    import asyncio
    from datetime import date

    from loguru import logger

    from pdd_aftersale.db.repository import AftersaleTaskRow
    from pdd_aftersale.scraper import runner

    settings = Settings(
        SCRAPE_DELAY_MIN=0.0,
        SCRAPE_DELAY_MAX=0.0,
        BATCH_COOLDOWN_EVERY=80,
        BATCH_COOLDOWN_MIN=1.0,
        BATCH_COOLDOWN_MAX=1.0,
        FEISHU_ALERT_ENABLED=False,
    )

    async def fake_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(runner.asyncio, "sleep", fake_sleep)

    class _DummyBridge:
        def __init__(self, *a, **kw) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a) -> None:
            pass

    class _DummyScraper:
        def __init__(self, *a, **kw) -> None:
            self.shop = kw["shop"]
            self.sku_cache_hits = 0
            self.order_page_queries = 0

        async def open(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def scrape_row(self, row: AftersaleTaskRow) -> ScrapedAftersaleData:
            return ScrapedAftersaleData(
                aftersale_information=None,
                aftersale_images=[],
                product_name="商品",
                product_id="SKU1",
                item_id="KQ1",
            )

    class _DummyRepo:
        async def load_sku_cache_for_shop(self, shop_id: str) -> dict:
            return {}

        async def update_scraped_result(self, row_id: int, data: ScrapedAftersaleData) -> int:
            return 1

    monkeypatch.setattr(runner, "EgoBridgeClient", _DummyBridge)
    monkeypatch.setattr(runner, "PddShopScraper", _DummyScraper)

    shop = ShopConfig(shop_id="663599807", shop_name="官方店", profile_id="Profile 2")
    rows_250 = [
        AftersaleTaskRow(i, date(2026, 12, 16), "663599807", "官方店", f"as{i}", f"ord{i}")
        for i in range(1, 251)
    ]

    info_messages: list[str] = []
    sink_id = logger.add(lambda msg: info_messages.append(msg.record["message"]), level="INFO")
    try:
        stats = await runner._run_single_shop(
            shop=shop,
            rows=rows_250,
            repo=_DummyRepo(),  # type: ignore[arg-type]
            notifier=FeishuNotifier(settings, force_disable=True),
            captcha_handler=None,  # type: ignore[arg-type]
            settings=settings,
            dry_run=False,
            debug=False,
            sem=asyncio.Semaphore(1),
            init_lock=asyncio.Lock(),
        )
    finally:
        logger.remove(sink_id)

    assert stats.succeeded == 250
    assert len(info_messages) == 3
    assert "抓取进度 (100/250)" in info_messages[0]
    assert "抓取进度 (200/250)" in info_messages[1]
    assert "抓取完成 (250/250)" in info_messages[2]

    # 刚好 100 条时不重复输出进度与完成，仅输出 1 条完成日志
    exact_100_messages: list[str] = []
    sink_id_100 = logger.add(lambda msg: exact_100_messages.append(msg.record["message"]), level="INFO")
    try:
        stats_100 = await runner._run_single_shop(
            shop=shop,
            rows=rows_250[:100],
            repo=_DummyRepo(),  # type: ignore[arg-type]
            notifier=FeishuNotifier(settings, force_disable=True),
            captcha_handler=None,  # type: ignore[arg-type]
            settings=settings,
            dry_run=False,
            debug=False,
            sem=asyncio.Semaphore(1),
            init_lock=asyncio.Lock(),
        )
    finally:
        logger.remove(sink_id_100)
    assert stats_100.succeeded == 100
    assert len(exact_100_messages) == 1
    assert "抓取完成 (100/100)" in exact_100_messages[0]

    # debug 模式保持逐条输出
    debug_messages: list[str] = []
    sink_id2 = logger.add(lambda msg: debug_messages.append(msg.record["message"]), level="INFO")
    try:
        await runner._run_single_shop(
            shop=shop,
            rows=rows_250[:3],
            repo=_DummyRepo(),  # type: ignore[arg-type]
            notifier=FeishuNotifier(settings, force_disable=True),
            captcha_handler=None,  # type: ignore[arg-type]
            settings=settings,
            dry_run=True,
            debug=True,
            sem=asyncio.Semaphore(1),
            init_lock=asyncio.Lock(),
        )
    finally:
        logger.remove(sink_id2)

    completed_lines = [m for m in debug_messages if "完成 aftersale=" in m]
    assert len(completed_lines) == 3


def test_ego_bridge_benign_stderr_classification() -> None:
    from pdd_aftersale.browser.client import EgoBridgeClient

    assert EgoBridgeClient._is_benign_stderr('[3 "pdd-aftersale-799193231" closed]') is True
    assert EgoBridgeClient._is_benign_stderr('[12 "pdd-aftersale-663599807" closed]') is True
    assert EgoBridgeClient._is_benign_stderr("Error: browser process crashed") is False
    assert EgoBridgeClient._is_benign_stderr("WARNING: unexpected disconnect") is False


def test_settings_schedule_time_default_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError

    monkeypatch.delenv("SCHEDULE_TIME", raising=False)
    monkeypatch.delenv("SCHEDULE_TASK_NAME", raising=False)
    default_cfg = Settings(_env_file=None)
    assert default_cfg.schedule_time == "13:00"
    assert default_cfg.schedule_task_name == "PddAftersaleDailyScrape"

    monkeypatch.setenv("SCHEDULE_TIME", "9:05")
    assert Settings(_env_file=None).schedule_time == "09:05"

    monkeypatch.setenv("SCHEDULE_TIME", "15:30")
    assert Settings(_env_file=None).schedule_time == "15:30"

    monkeypatch.setenv("SCHEDULE_TIME", "")
    assert Settings(_env_file=None).schedule_time == "13:00"

    for bad in ("25:00", "13:60", "1pm", "13:00:00"):
        monkeypatch.setenv("SCHEDULE_TIME", bad)
        with pytest.raises(ValidationError):
            Settings(_env_file=None)


def test_setup_logging_file_level_respects_debug(tmp_path: Path) -> None:
    from datetime import date

    from loguru import logger

    from pdd_aftersale.cli import _cleanup_expired_logs, _setup_logging

    settings = Settings(_env_file=None, LOG_DIR=tmp_path)
    today_str = date.today().isoformat()

    log1 = _setup_logging(settings, debug=False)
    logger.debug("hidden_debug_line")
    logger.info("visible_info_line_run1")
    logger.remove()

    log2 = _setup_logging(settings, debug=True)
    logger.debug("visible_debug_line_run2")
    logger.remove()

    assert log1.name == f"app_{today_str}-01.log"
    assert log2.name == f"app_{today_str}-02.log"
    assert log1 != log2

    text1 = log1.read_text(encoding="utf-8")
    assert "hidden_debug_line" not in text1
    assert "visible_info_line_run1" in text1

    text2 = log2.read_text(encoding="utf-8")
    assert "visible_debug_line_run2" in text2
    assert "visible_info_line_run1" not in text2

    # 验证超过 14 天的历史日志（含旧版按天命名与新版按次命名）会被自动清理
    old_legacy = tmp_path / "app_2026-12-01.log"
    old_run = tmp_path / "app_2026-12-05-03.log"
    recent_run = tmp_path / "app_2026-12-10-01.log"
    for p in (old_legacy, old_run, recent_run):
        p.write_text("x", encoding="utf-8")

    removed = _cleanup_expired_logs(tmp_path, retention_days=14, today=date(2026, 12, 22))
    assert removed == 2
    assert not old_legacy.exists()
    assert not old_run.exists()
    assert recent_run.exists()


def test_setup_logging_and_main_under_pythonw_none_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模拟 Windows pythonw.exe 无控制台环境（sys.stderr/sys.stdout 为 None）：日志正常写入且未捕获异常落盘。"""
    import pdd_aftersale.cli as cli_mod

    monkeypatch.setattr(cli_mod.sys, "stderr", None)
    monkeypatch.setattr(cli_mod.sys, "stdout", None)
    monkeypatch.setenv("LOG_DIR", str(tmp_path))

    async def boom(*args, **kwargs) -> int:
        raise RuntimeError("simulated_pythonw_failure")

    monkeypatch.setattr(cli_mod, "_cmd_run", boom)
    rc = cli_mod.main(["run"])
    assert rc == 1

    log_files = list(tmp_path.glob("app_*.log"))
    assert len(log_files) == 1
    content = log_files[0].read_text(encoding="utf-8")
    assert "simulated_pythonw_failure" in content
    assert "命令 run 执行异常退出" in content


@pytest.mark.asyncio
async def test_fetch_order_product_info_falls_back_to_old_orders_and_restores_recent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """近3个月订单页查空时自动切至「3个月前订单」兜底查询，完成后无论成败均切回默认视图。"""
    import pdd_aftersale.scraper.pdd_pages as pages_mod

    shop = ShopConfig(shop_id="343339448", shop_name="kocotree旗舰店", profile_id="Profile 5")

    class _NoCaptcha:
        async def handle_if_present(self, *args, **kwargs) -> bool:
            return False

    class _FakeOrderPageClient:
        def __init__(
            self,
            *,
            old_has_order: bool,
            tab_click_works: bool = True,
            initial_url: str = pages_mod.ORDER_LIST_URL,
            old_initially_empty: bool = False,
            delayed_old_polls: int = 0,
        ) -> None:
            self.current_url = initial_url
            self.old_has_order = old_has_order
            self.tab_click_works = tab_click_works
            self.old_initially_empty = old_initially_empty
            self.delayed_old_polls = delayed_old_polls
            self.input_value = ""
            self.queried_views: list[str] = []
            self.goto_urls: list[str] = []
            self.wait_polls_in_old = 0
            self.minimized_count = 0

        async def url(self, space: str, page: str = "p1") -> str:
            return self.current_url

        async def goto(self, space: str, url: str, page: str = "p1", options=None) -> dict:
            self.goto_urls.append(url)
            self.current_url = url
            self.input_value = ""
            return {"url": url}

        async def call(self, method: str, params: dict) -> dict:
            return {"ok": True}

        async def fill(self, space: str, selector: str, value: str, page: str = "p1", options=None) -> dict:
            self.input_value = value
            return {"ok": True}

        async def click(self, space: str, selector: str, page: str = "p1") -> dict:
            self.queried_views.append(self.current_url)
            return {"ok": True}

        async def minimize_window(self, space: str, page: str = "p1") -> dict:
            self.minimized_count += 1
            return {"ok": True}

        async def evaluate(self, space: str, expression: str, arg=None, page: str = "p1"):
            # Tab 切换点击
            if "3个月前订单" in expression and "TAB_tabItem" in expression:
                if self.tab_click_works:
                    self.current_url = pages_mod.OLD_ORDER_LIST_URL
                    self.input_value = ""
                    return True
                return False
            if "全部订单(近3个月)" in expression and "TAB_tabItem" in expression:
                if self.tab_click_works:
                    self.current_url = pages_mod.ORDER_LIST_URL
                    self.input_value = ""
                    return True
                return False
            # 订单页输入框与查询按钮就绪校验
            if 'b.innerText || \'\').trim() === \'查询\'' in expression:
                return True
            # 校验输入框已填值
            if "?.value || '').trim()" in expression:
                return self.input_value
            # 查询前检测是否为空态
            if "tablesText.includes('暂无数据')" in expression and "const matched =" not in expression:
                return self.old_initially_empty and ("/orders/list/old" in self.current_url)
            # 等待订单列表结果
            if "const matched =" in expression:
                if "/orders/list/old" not in self.current_url:
                    return {"empty": True, "matched": False}
                self.wait_polls_in_old += 1
                if self.old_has_order and self.wait_polls_in_old > self.delayed_old_polls:
                    return {"empty": False, "matched": True}
                return {"empty": True, "matched": False}
            # 提取订单行 DOM / React Fiber 数据
            if "table a._list-goodsName" in expression:
                return {
                    "hasNameEl": True,
                    "productName": "KK树小学生书包",
                    "hasSkuEl": True,
                    "domSkuCode": "6941716529024",
                    "skuRect": None,
                    "fiberMatched": True,
                    "fiberOrderSn": self.input_value,
                    "fiberGoodsName": "KK树小学生书包",
                    "fiberOutSkuSn": "6941716529024",
                    "fiberHasOutGoodsKey": True,
                    "fiberOutGoodsSn": "KQ22253KQ22254KQ24128",
                }
            # 非验证码弹窗清理
            return {"clicked": 0, "hidden": 0, "restoredScroll": False, "details": []}

    async def fast_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(pages_mod.asyncio, "sleep", fast_sleep)

    # 场景 1：近3个月查空 -> 点击 Tab 切到3个月前订单查到 -> 自动切回近3个月并缓存 SKU
    c1 = _FakeOrderPageClient(old_has_order=True, tab_click_works=True)
    s1 = PddShopScraper(client=c1, shop=shop, captcha_handler=_NoCaptcha(), debug=False, enable_watchdog=False)  # type: ignore[arg-type]
    res1 = await s1.fetch_order_product_info(
        "260720-587726865993155",
        goods_id="588628868331",
        sku_info="学士红（送笔袋）,M",
    )
    assert res1.product_name == "KK树小学生书包"
    assert res1.product_id == "6941716529024"
    assert res1.item_id == "KQ22253KQ22254KQ24128"
    assert c1.queried_views == [pages_mod.ORDER_LIST_URL, pages_mod.OLD_ORDER_LIST_URL]
    assert c1.current_url == pages_mod.ORDER_LIST_URL
    assert c1.goto_urls == []
    # 同 SKU 第二次直接命中内存缓存，不再查页
    res1_cached = await s1.fetch_order_product_info(
        "260720-999999999999999",
        goods_id="588628868331",
        sku_info="学士红（送笔袋）,M",
    )
    assert res1_cached == res1
    assert s1.sku_cache_hits == 1
    assert s1.order_page_queries == 1

    # 场景 2：两个视图均查不到 -> 抛出 PageElementCheckError，同时 finally 仍恢复到近3个月视图
    c2 = _FakeOrderPageClient(old_has_order=False, tab_click_works=True)
    s2 = PddShopScraper(client=c2, shop=shop, captcha_handler=_NoCaptcha(), debug=True, enable_watchdog=False)  # type: ignore[arg-type]
    with pytest.raises(PageElementCheckError, match="近3个月与3个月前订单均未找到"):
        await s2.fetch_order_product_info("260101-000000000000000")
    assert c2.queried_views == [pages_mod.ORDER_LIST_URL, pages_mod.OLD_ORDER_LIST_URL]
    assert c2.current_url == pages_mod.ORDER_LIST_URL

    # 场景 3：点击 Tab 未生效时自动回退 goto 对应路由，且上次停留在旧页时自动先切回近3个月
    c3 = _FakeOrderPageClient(
        old_has_order=True,
        tab_click_works=False,
        initial_url=pages_mod.OLD_ORDER_LIST_URL,
    )
    s3 = PddShopScraper(client=c3, shop=shop, captcha_handler=_NoCaptcha(), debug=False, enable_watchdog=False)  # type: ignore[arg-type]
    res3 = await s3.fetch_order_product_info("260424-071114432073198")
    assert res3.item_id == "KQ22253KQ22254KQ24128"
    assert c3.goto_urls == [
        pages_mod.ORDER_LIST_URL,
        pages_mod.OLD_ORDER_LIST_URL,
        pages_mod.ORDER_LIST_URL,
    ]
    assert c3.current_url == pages_mod.ORDER_LIST_URL

    # 场景 4：3个月前订单页初始为空态且后端延迟 2 轮返回数据时，宽限期内不误判为空
    now_box = [100.0]

    def fake_monotonic() -> float:
        now_box[0] += 0.3
        return now_box[0]

    monkeypatch.setattr(pages_mod.time, "monotonic", fake_monotonic)
    c4 = _FakeOrderPageClient(
        old_has_order=True,
        tab_click_works=True,
        old_initially_empty=True,
        delayed_old_polls=2,
    )
    s4 = PddShopScraper(client=c4, shop=shop, captcha_handler=_NoCaptcha(), debug=True, enable_watchdog=False)  # type: ignore[arg-type]
    res4 = await s4.fetch_order_product_info("260720-587726865993155")
    assert res4.product_id == "6941716529024"
    assert c4.wait_polls_in_old == 3
    assert c4.current_url == pages_mod.ORDER_LIST_URL


